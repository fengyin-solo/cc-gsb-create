#!/usr/bin/env python3
"""SOLO-QA GSB（pair-wise）提交客户端。

平台给 GSB 数据单开了一套路由，登录与会话沿用旧标注项目的那一套：
凭据 ~/.codex/coding-agent-satisfaction/solo-qa.json，会话 solo-qa-session.json，
写操作带 X-CSRF-Token。接口清单与字段口径见 references/solo-qa-gsb-submit-api.md。

用法（默认全部 dry-run，只有加 --execute --confirm 才写平台）：

  python3 scripts/gsb_submit.py login
  python3 scripts/gsb_submit.py probe
  python3 scripts/gsb_submit.py preview --parent <P> --range 1-5
  python3 scripts/gsb_submit.py submit  --parent <P> --range 1-5
  python3 scripts/gsb_submit.py submit  --parent <P> --range 1-5 --execute --confirm SUBMIT
  python3 scripts/gsb_submit.py sync-status --parent <P> --execute
  python3 scripts/gsb_submit.py fix --parent <P> --range 3 --execute --confirm FIX
"""

from __future__ import annotations

import argparse
import http.cookiejar
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import gsb_common as C  # noqa: E402
import gsb_result as R  # noqa: E402

HOME = Path(os.environ.get("CODING_AGENT_SATISFACTION_HOME", "~/.codex/coding-agent-satisfaction")).expanduser()
CRED_FILE = HOME / "solo-qa.json"
SESSION_FILE = HOME / "solo-qa-session.json"
CSRF_COOKIE = "solo_qa_csrf"
CSRF_HEADER = "X-CSRF-Token"

SCHEMA_PATH = "/gsb/form-schema"
COLLECTION_PATH = "/gsb/submissions"
UPLOAD_PATH = "/submissions/upload"
JOURNAL_NAME = "gsb-qa-submit-journal.jsonl"
STATUS_COLUMN = "提交状态"

# 本地工作簿的写法 → 平台 GSB 枚举。GSB 表单里是小写 feature迭代，别抄旧表单的 Feature迭代。
GSB_TASK_TYPE_MAP = {
    "代码生成": "0-1代码生成",
    "0-1代码生成": "0-1代码生成",
    "0-1 代码生成": "0-1代码生成",
    "功能迭代": "feature迭代",
    "Feature迭代": "feature迭代",
    "feature迭代": "feature迭代",
    "缺陷修复": "Bug修复",
    "Bug 修复": "Bug修复",
    "Bug修复": "Bug修复",
    "代码重构": "代码重构",
    "工程化": "工程化",
    "代码测试": "代码测试",
    "代码理解": "代码理解",
}

COMMIT_RE = re.compile(r"^https://github\.com/[^/\s]+/[^/\s]+/commit/[0-9a-fA-F]{40}/?$")
ATTACHMENT_KEYS = ("a_trace_file", "b_trace_file")
VIDEO_KEYS = ("a_screencast", "b_screencast")
SNAPSHOT_KEYS = ("env_snapshot", "a_artifact_snapshot", "b_artifact_snapshot")
LOCKED_ON_FIX = ("user_prompt", "harness", "harness_version", "os_platform", "a_session_id", "b_session_id")
REASON_MIN_CHARS = 60

TERMINAL_STATUSES = {"QC_PASSED", "PENDING_FIX", "REJECTED", "REJECT", "QC_FAILED", "FAILED", "CANCELLED", "DISCARDED"}
FIXABLE_STATUSES = {"PENDING_FIX", "REJECTED", "REJECT"}
RETRY_METHODS = {"GET", "PUT", "DELETE"}
RETRY_STATUSES = {408, 429, 500, 502, 503, 504}
# 网关实测抖动明显（约一半请求直接 SSL EOF），只读请求多给几次重试；
# 建单这类 POST 仍然只发一次，靠本地 提交状态 与平台已有记录续跑。
MAX_ATTEMPTS = 5


# ---------------------------------------------------------------- 会话

class GsbSubmitError(RuntimeError):
    """流程级硬错误：带它停下并报给用户，不继续猜。"""


def load_credentials() -> dict:
    if not CRED_FILE.exists():
        raise GsbSubmitError(f"缺少平台凭据: {CRED_FILE}（内容形如 {{\"base_url\",\"username\",\"password\"}}，权限 600）")
    data = json.loads(CRED_FILE.read_text(encoding="utf-8"))
    if not data.get("base_url") or not data.get("username") or not data.get("password"):
        raise GsbSubmitError(f"{CRED_FILE} 里缺 base_url / username / password")
    return data


def session_from_disk() -> http.cookiejar.CookieJar:
    jar = http.cookiejar.CookieJar()
    if SESSION_FILE.exists():
        for cookie in json.loads(SESSION_FILE.read_text(encoding="utf-8")).get("cookies", []):
            jar.set_cookie(http.cookiejar.Cookie(
                version=0, name=cookie["name"], value=cookie["value"], port=None, port_specified=False,
                domain=cookie.get("domain", "solo2.jzxhnh.com"), domain_specified=True, domain_initial_dot=False,
                path=cookie.get("path", "/"), path_specified=True, secure=True, expires=None, discard=False,
                comment=None, comment_url=None, rest={}, rfc2109=False,
            ))
    return jar


def save_session(jar: http.cookiejar.CookieJar) -> None:
    SESSION_FILE.parent.mkdir(parents=True, exist_ok=True)
    cookies = [{"name": c.name, "value": c.value, "domain": c.domain, "path": c.path} for c in jar]
    fd = os.open(str(SESSION_FILE), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as handle:
        json.dump({"cookies": cookies}, handle, ensure_ascii=False, indent=2)
    os.chmod(SESSION_FILE, 0o600)


def csrf_token(jar: http.cookiejar.CookieJar) -> str:
    return next((c.value for c in jar if c.name == CSRF_COOKIE), "")


class Api:
    """薄封装：GET / PUT / DELETE 断网或 5xx 重试，POST 只发一次。"""

    def __init__(self, base_url: str, jar: http.cookiejar.CookieJar):
        self.base_url = base_url.rstrip("/")
        self.jar = jar
        self.opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))

    def request(self, method: str, path: str, *, json_body=None, multipart=None, tries=None):
        url = f"{self.base_url}/api/v1{path}"
        headers = {"Accept": "application/json"}
        data = None
        if multipart is not None:
            parts, files = multipart
            boundary = "----gsbqa" + uuid.uuid4().hex
            body = bytearray()
            for name, value in parts:
                body += f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'.encode()
            for field, file_path in files:
                body += f'--{boundary}\r\nContent-Disposition: form-data; name="{field}"; filename="{file_path.name}"\r\n'.encode()
                body += b"Content-Type: application/octet-stream\r\n\r\n"
                body += file_path.read_bytes()
                body += b"\r\n"
            body += f"--{boundary}--\r\n".encode()
            data = bytes(body)
            headers["Content-Type"] = f"multipart/form-data; boundary={boundary}"
        elif json_body is not None:
            data = json.dumps(json_body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        if method.upper() in {"POST", "PUT", "PATCH", "DELETE"}:
            token = csrf_token(self.jar)
            if token:
                headers[CSRF_HEADER] = token
        attempts = tries or (MAX_ATTEMPTS if method.upper() in RETRY_METHODS else 1)
        last = (599, {"detail": "network"})
        for attempt in range(1, attempts + 1):
            request = urllib.request.Request(url, data=data, headers=headers, method=method.upper())
            try:
                with self.opener.open(request, timeout=180) as response:
                    return response.status, decode(response.read())
            except urllib.error.HTTPError as exc:
                payload = decode(exc.read())
                last = (exc.code, payload)
                if exc.code not in RETRY_STATUSES or attempt == attempts:
                    return last
            except Exception as exc:  # 断网、SSL EOF 之类
                last = (599, {"detail": f"{type(exc).__name__}: {exc}"})
                if attempt == attempts:
                    return last
            time.sleep(2 * attempt)
        return last


def decode(payload: bytes):
    try:
        return json.loads(payload.decode("utf-8"))
    except Exception:
        return {"raw": payload.decode("utf-8", "replace")[:400]}


def field_errors(payload: dict) -> list[str]:
    errors = payload.get("errors") or []
    out = [f"{item.get('field')}: {item.get('message')}" for item in errors if isinstance(item, dict)]
    if out:
        return out
    detail = payload.get("detail")
    if isinstance(detail, list):
        return [f"{'/'.join(str(x) for x in (item.get('loc') or []))}: {item.get('msg')}" for item in detail if isinstance(item, dict)]
    return [str(detail)] if detail else []


def connect(*, need_login=False) -> tuple[Api, dict]:
    """拿一个可用会话；本地会话过期时用保存的账号密码重新登录一次。"""
    cred = load_credentials()
    jar = session_from_disk()
    api = Api(cred["base_url"], jar)
    if not need_login:
        status, payload = api.request("GET", "/auth/me")
        if status == 200:
            return api, payload
    # 网关会抖（实测 SSL EOF），登录是幂等的，这里给它退避重试；建单那类 POST 仍然只发一次
    status, payload = api.request("POST", "/auth/login", json_body={
        "username": cred["username"], "password": cred["password"],
    }, tries=5)
    if status != 200:
        raise GsbSubmitError(f"登录失败: HTTP {status} {field_errors(payload)}")
    save_session(jar)
    status, me = api.request("GET", "/auth/me")
    return api, me if status == 200 else payload.get("user", payload)


def form_schema(api: Api, path: str = SCHEMA_PATH) -> dict:
    status, payload = api.request("GET", path)
    if status != 200:
        raise GsbSubmitError(f"取表单 schema 失败: HTTP {status} {field_errors(payload)}")
    return payload


# ---------------------------------------------------------------- 结果表

def ensure_status_column(parent: Path) -> None:
    """提交状态是本地列：第一次提交时补在表头最右侧，不动已有列顺序。"""
    import openpyxl

    path = Path(parent) / C.RESULT_NAME
    if not path.exists():
        raise GsbSubmitError(f"找不到结果表 {path}，先跑 gsb_result.py append")
    workbook = openpyxl.load_workbook(path)
    sheet = workbook[C.RESULT_SHEET] if C.RESULT_SHEET in workbook.sheetnames else workbook.worksheets[0]
    header = [str(cell.value).strip() if cell.value is not None else "" for cell in sheet[1]]
    if STATUS_COLUMN in header:
        return
    sheet.cell(row=1, column=len(header) + 1, value=STATUS_COLUMN)
    workbook.save(path)


def set_status(parent: Path, number, value: str) -> None:
    import openpyxl

    path = Path(parent) / C.RESULT_NAME
    workbook = openpyxl.load_workbook(path)
    sheet = workbook[C.RESULT_SHEET] if C.RESULT_SHEET in workbook.sheetnames else workbook.worksheets[0]
    header = [str(cell.value).strip() if cell.value is not None else "" for cell in sheet[1]]
    if STATUS_COLUMN not in header:
        sheet.cell(row=1, column=len(header) + 1, value=STATUS_COLUMN)
        header.append(STATUS_COLUMN)
    number_col = header.index("编号") + 1
    status_col = header.index(STATUS_COLUMN) + 1
    for row in range(2, sheet.max_row + 1):
        if str(sheet.cell(row=row, column=number_col).value).strip() == str(number).strip():
            sheet.cell(row=row, column=status_col, value=value)
            workbook.save(path)
            return
    raise GsbSubmitError(f"结果表里找不到编号 {number}")


def rows_for(parent: Path, numbers: list[int]) -> list[dict]:
    rows = R.load_rows(parent)
    by_number = {int(float(r["编号"])): r for r in rows if str(r.get("编号", "")).strip() not in ("", "None")}
    chosen = []
    for number in numbers:
        if number not in by_number:
            raise GsbSubmitError(f"结果表里没有编号 {number}")
        chosen.append(by_number[number])
    return chosen


def append_journal(parent: Path, entry: dict) -> None:
    path = Path(parent) / JOURNAL_NAME
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(entry, ensure_ascii=False) + "\n")


# ---------------------------------------------------------------- 组装

def build_payload(row: dict, fields: list[dict]) -> tuple[dict, list[str], list[dict]]:
    """结果表一行 → GSB payload，同时给出本地校验问题与要上传的文件清单。"""
    by_key = {f.get("field_key"): f for f in fields}
    require = {key for key, field in by_key.items() if field.get("is_required")}
    data: dict = {}
    problems: list[str] = []
    uploads: list[dict] = []

    def put(key: str, value, *, required=True):
        text = "" if value is None else str(value).strip()
        if key in by_key:
            data[key] = text
        if required and not text:
            problems.append(f"缺 {by_key.get(key, {}).get('label', key)}")

    task_type = str(row.get("任务类型", "")).strip()
    mapped_type = GSB_TASK_TYPE_MAP.get(task_type)
    if mapped_type is None:
        problems.append(f"任务类型无法映射到平台枚举: {task_type!r}")
    put("question_type", mapped_type or "")
    put("difficulty", row.get("任务难度"))
    put("languages", row.get("语言/框架"))
    put("harness", row.get("Harness"))
    put("harness_version", row.get("Harness 版本"))
    put("os_platform", row.get("操作系统"))
    put("repro_level", row.get("环境可复现等级"))
    put("user_prompt", row.get("User Prompt"))
    put("gsb_verdict", row.get("GSB 结论"))
    put("gsb_reason", row.get("GSB 理由"))
    # 备注只在本地结果表留档，建单不带这个字段
    data.pop("remark", None)

    # 枚举与长度按平台 schema 复核一遍，别等 422 回来才发现
    for key, value in list(data.items()):
        field = by_key.get(key, {})
        options = field.get("options") or []
        if options and value and value not in options:
            problems.append(f"{field.get('label', key)} 取值不在平台枚举里: {value}（可选 {'/'.join(map(str, options))}）")
        max_length = field.get("max_length") or 0
        if max_length and len(value) > max_length:
            problems.append(f"{field.get('label', key)} 超过 {max_length} 字")

    reason = str(row.get("GSB 理由", ""))
    if len(re.sub(r"\s", "", reason)) < REASON_MIN_CHARS:
        problems.append(f"GSB 理由去空白后不足 {REASON_MIN_CHARS} 字")

    for key in SNAPSHOT_KEYS:
        value = str(row.get(SOURCES[key], "")).strip()
        data[key] = value
        if not value:
            problems.append(f"缺 {SOURCES[key]}")
        elif not COMMIT_RE.match(value):
            problems.append(f"{SOURCES[key]} 不是 40 位 SHA 的 commit permalink: {value}")

    for key in ("a_session_id", "b_session_id"):
        put(key, row.get(SOURCES[key]))
    if data.get("a_session_id") and data.get("a_session_id") == data.get("b_session_id"):
        problems.append("A、B 的 SessionID 相同")
    if data.get("a_artifact_snapshot") and data.get("a_artifact_snapshot") == data.get("b_artifact_snapshot"):
        problems.append("A、B 的产物快照是同一个 commit")

    for key in ATTACHMENT_KEYS + VIDEO_KEYS:
        source = Path(str(row.get(SOURCES[key], "")))
        if not str(source) or str(source) in ("", "."):
            problems.append(f"缺 {SOURCES[key]}")
            continue
        if key in VIDEO_KEYS:
            data[key] = ""
        else:
            data[key] = []
        if not source.exists():
            problems.append(f"{SOURCES[key]} 文件不存在: {source}")
            continue
        kind = "video" if key in VIDEO_KEYS else "attachment"
        uploads.append({"field_key": key, "kind": kind, "path": source, "label": SOURCES[key]})

    missing = sorted(require - set(data))
    if missing:
        problems.extend(f"schema 要求但没组装: {key}" for key in missing)
    return data, problems, uploads


SOURCES = {
    "question_type": "任务类型",
    "difficulty": "任务难度",
    "languages": "语言/框架",
    "harness": "Harness",
    "harness_version": "Harness 版本",
    "os_platform": "操作系统",
    "repro_level": "环境可复现等级",
    "user_prompt": "User Prompt",
    "gsb_verdict": "GSB 结论",
    # 注意：备注不在这里。备注只在本地结果表留档，建单不带它，别再加回来
    "env_snapshot": "初始环境快照",
    "a_session_id": "A-SessionID",
    "b_session_id": "B-SessionID",
    "a_trace_file": "A-轨迹文件",
    "b_trace_file": "B-轨迹文件",
    "a_artifact_snapshot": "A-产物快照",
    "b_artifact_snapshot": "B-产物快照",
    "a_screencast": "A-运行录屏",
    "b_screencast": "B-运行录屏",
}


def is_discarded(row: dict) -> bool:
    return "废弃" in str(row.get("数据状态") or "")


def local_status(row: dict) -> str:
    """空单元格在 openpyxl 里读出来是 None，别把它当成有值。"""
    return str(row.get(STATUS_COLUMN) or "").strip()


def upload_file(api: Api, item: dict) -> tuple[int, dict]:
    path: Path = item["path"]
    if item["kind"] == "video":
        return api.request("POST", UPLOAD_PATH, multipart=((("kind", "video"),), (("file", path),)))
    return api.request("POST", UPLOAD_PATH, multipart=((), (("file", path),)))


def apply_upload(data: dict, item: dict, payload: dict) -> None:
    if item["kind"] == "video":
        url = str(payload.get("url") or "")
        if not url:
            raise GsbSubmitError(f"上传录屏 {item['path'].name} 没有返回链接: {field_errors(payload)}")
        data[item["field_key"]] = url
    else:
        path = str(payload.get("path") or "")
        if not path:
            raise GsbSubmitError(f"上传轨迹 {item['path'].name} 没有返回 path: {field_errors(payload)}")
        data[item["field_key"]] = [{
            "name": payload.get("name") or item["path"].name,
            "path": path,
            "size": payload.get("size") or item["path"].stat().st_size,
        }]


# ---------------------------------------------------------------- 平台侧查询

def platform_records(api: Api, page_size: int = 100) -> list[dict]:
    items, page = [], 1
    while True:
        status, payload = api.request("GET", f"{COLLECTION_PATH}?page={page}&page_size={page_size}")
        if status != 200:
            raise GsbSubmitError(f"拉平台记录失败: HTTP {status} {field_errors(payload)}")
        items.extend(payload.get("items") or [])
        meta = payload.get("meta") or {}
        if page >= int(meta.get("total_pages") or 1):
            return items
        page += 1


def record_key(record: dict) -> tuple[str, str]:
    return str(record.get("a_session_id") or ""), str(record.get("b_session_id") or "")


def status_text(record: dict) -> str:
    label = record.get("status_label") or record.get("status") or ""
    return f"已提交 #{record.get('id')}（{label}）"


def poll_detail(api: Api, record_id: int, *, timeout: float = 900, interval: float = 20) -> dict:
    deadline = time.time() + timeout
    while True:
        status, payload = api.request("GET", f"{COLLECTION_PATH}/{record_id}")
        if status != 200:
            raise GsbSubmitError(f"读提交详情失败: HTTP {status} {field_errors(payload)}")
        if payload.get("status") in TERMINAL_STATUSES or time.time() >= deadline:
            return payload
        time.sleep(interval)


# ---------------------------------------------------------------- 子命令

def do_login() -> tuple[Api, int, dict]:
    """登录并存会话。POST 只在网络层失败时重试，不重复建单。"""
    cred = load_credentials()
    api = Api(cred["base_url"], http.cookiejar.CookieJar())
    status, payload = api.request("POST", "/auth/login", json_body={
        "username": cred["username"], "password": cred["password"],
    }, tries=5)
    return api, status, payload


def cmd_login(args) -> None:
    api, status, payload = do_login()
    if status != 200:
        raise GsbSubmitError(f"登录失败: HTTP {status} {field_errors(payload)}")
    save_session(api.jar)
    C.print_json({"ok": True, "base_url": api.base_url, "user": payload.get("user", {}).get("username"),
                  "role": payload.get("user", {}).get("role"), "session_file": str(SESSION_FILE)})


def cmd_probe(args) -> None:
    api, me = connect()
    schema = form_schema(api)
    required = [f["field_key"] for f in schema.get("fields", []) if f.get("is_required")]
    status, listing = api.request("GET", f"{COLLECTION_PATH}?page=1&page_size=1")
    upload_status, upload_body = api.request("POST", UPLOAD_PATH, multipart=((), ()), tries=2)
    C.print_json({
        "ok": True,
        "base_url": api.base_url,
        "user": {"username": me.get("username"), "role": me.get("role"), "team": me.get("team")},
        "submit_page": f"{api.base_url}/app/gsb/submit",
        "schema": {"dataset": schema.get("dataset"), "fingerprint": schema.get("fingerprint"),
                   "fields": len(schema.get("fields", [])), "required": required,
                   "attachment_max_mb": schema.get("attachment_max_mb"), "video_max_mb": schema.get("video_max_mb")},
        "platform_records": (listing.get("meta") or {}).get("total") if status == 200 else f"HTTP {status}",
        # 上传闸的只读体检：不带 file 必然 422，看到 missing file 就说明接口在、会话在、CSRF 在
        "upload_gate": {"status": upload_status, "detail": field_errors(upload_body)[:2]},
    })


def select_rows(parent: Path, args) -> list[dict]:
    numbers = C.parse_range(args.range) if args.range else None
    rows = R.load_rows(parent)
    if numbers:
        rows = rows_for(parent, numbers)
    return rows


def cmd_preview(args) -> None:
    parent = Path(args.parent).expanduser().resolve()
    api, _ = connect()
    schema = form_schema(api)
    fields = schema.get("fields", [])
    existing = platform_records(api)
    keys = {record_key(r) for r in existing if any(record_key(r))}
    report = []
    for row in select_rows(parent, args):
        number = row.get("编号")
        if is_discarded(row):
            report.append({"编号": number, "跳过": "数据状态是废弃"})
            continue
        data, problems, uploads = build_payload(row, fields)
        record_problems = R.validate_row(parent, row, require_review=not getattr(args, "skip_review", False))
        if local_status(row):
            record_problems.append(f"本地已记提交状态: {local_status(row)}")
        if (data.get("a_session_id"), data.get("b_session_id")) in keys:
            record_problems.append("平台上已有同 Session 的记录")
        report.append({
            "编号": number,
            "子文件夹名称": row.get("子文件夹名称"),
            "will_submit": not (problems or record_problems),
            "组装问题": problems,
            "本地问题": record_problems,
            "上传清单": [{"field_key": u["field_key"], "kind": u["kind"], "file": str(u["path"]),
                          "size_mb": round(u["path"].stat().st_size / 1048576, 2)} for u in uploads],
            "payload_preview": {k: (f"<{len(v)} 字节>" if isinstance(v, str) and len(v) > 120 else v) for k, v in data.items()},
        })
    C.print_json({"parent": str(parent), "execute": bool(args.execute),
                  "schema_fingerprint": schema.get("fingerprint"),
                  "platform_records": len(existing), "rows": report})


def submit_one(api: Api, parent: Path, row: dict, fields: list[dict], fingerprint: str, schema: dict,
               *, execute: bool, poll: bool, require_review: bool = True) -> dict:
    number = row.get("编号")
    data, problems, uploads = build_payload(row, fields)
    problems.extend(R.validate_row(parent, row, require_review=require_review))
    if problems:
        return {"编号": number, "ok": False, "stage": "local-check", "problems": problems}
    if local_status(row):
        return {"编号": number, "ok": True, "skipped": f"本地已记提交状态 {local_status(row)}"}

    entry = {"编号": number, "子文件夹名称": row.get("子文件夹名称"),
             "uploads": [f"{u['kind']}:{u['path'].name}" for u in uploads]}
    if not execute:
        return {**entry, "ok": True, "dry_run": True, "payload": data}

    for item in uploads:
        status, payload = upload_file(api, item)
        if status != 200:
            return {**entry, "ok": False, "stage": "upload", "status": status, "detail": field_errors(payload)}
        apply_upload(data, item, payload)
    status, payload = api.request("POST", COLLECTION_PATH, json_body={"data": data, "schema_fingerprint": fingerprint})
    if status not in (200, 201):
        append_journal(parent, {**entry, "stage": "create", "status": status, "detail": field_errors(payload)})
        return {**entry, "ok": False, "stage": "create", "status": status, "detail": field_errors(payload)}
    record_id = payload.get("id")
    set_status(parent, number, f"已提交 #{record_id}（{payload.get('status_label') or '已提交'}）")
    result = {**entry, "ok": True, "id": record_id, "status": payload.get("status"),
              "message": payload.get("message")}
    if poll and record_id:
        detail = poll_detail(api, record_id, timeout=args_poll_timeout())
        result["final_status"] = detail.get("status")
        result["final_status_label"] = detail.get("status_label")
        set_status(parent, number, status_text(detail))
    append_journal(parent, {**entry, "stage": "create", "id": record_id,
                            "status": payload.get("status"), "final_status": result.get("final_status")})
    return result


_POLL_TIMEOUT = 900


def args_poll_timeout() -> float:
    return _POLL_TIMEOUT


def cmd_submit(args) -> None:
    global _POLL_TIMEOUT
    _POLL_TIMEOUT = args.poll_timeout
    parent = Path(args.parent).expanduser().resolve()
    api, _ = connect()
    schema = form_schema(api)
    fields = schema.get("fields", [])
    fingerprint = schema.get("fingerprint")
    if args.execute:
        ensure_status_column(parent)
        existing = platform_records(api)
        keys = {record_key(r) for r in existing if any(record_key(r))}
    else:
        existing, keys = [], set()

    # 默认不等质检：一条接一条往下提，提完统一 sync-status 看结论。
    # 只有显式 --poll 才在每条之后等平台质检出结果。
    poll = bool(getattr(args, "poll", False)) and not getattr(args, "no_poll", False)
    delay = max(0.0, float(getattr(args, "delay", 0.0) or 0.0))
    rows = list(select_rows(parent, args))
    results = []
    for index, row in enumerate(rows):
        if is_discarded(row):
            results.append({"编号": row.get("编号"), "ok": True, "skipped": "数据状态是废弃，永不提交"})
            continue
        data, payload_problems, _ = build_payload(row, fields)
        # 提交前再过一遍本地闸门：风格、事实卡过期、与证据核对、数字出处
        gate_problems = R.validate_row(parent, row) + payload_problems
        if gate_problems:
            results.append({"编号": row.get("编号"), "ok": False,
                            "skipped": "本地闸门没过，先修再提交",
                            "问题": gate_problems[:10]})
            print(json.dumps(results[-1], ensure_ascii=False), flush=True)
            continue
        if (data.get("a_session_id"), data.get("b_session_id")) in keys:
            results.append({"编号": row.get("编号"), "ok": True, "skipped": "平台上已有同 Session 的记录"})
            continue
        result = submit_one(api, parent, row, fields, fingerprint, schema, execute=args.execute,
                            poll=poll,
                            require_review=not getattr(args, "skip_review", False))
        results.append(result)
        print(json.dumps(result, ensure_ascii=False), flush=True)
        delivered = bool(result.get("ok")) and not result.get("skipped") and not result.get("dry_run")
        if args.execute and delivered and delay and index + 1 < len(rows):
            time.sleep(delay)
    C.print_json({"parent": str(parent), "execute": bool(args.execute),
                  "will_submit": [r.get("编号") for r in results if r.get("ok") and not r.get("skipped") and not r.get("dry_run")],
                  "dry_run_rows": [r.get("编号") for r in results if r.get("dry_run")],
                  "skipped": [r for r in results if r.get("skipped")],
                  "failed": [r for r in results if not r.get("ok")]})


def cmd_sync_status(args) -> None:
    parent = Path(args.parent).expanduser().resolve()
    api, _ = connect()
    records = platform_records(api)
    by_key = {record_key(r): r for r in records if any(record_key(r))}
    updates, unmatched = [], []
    for row in select_rows(parent, args):
        key = (str(row.get("A-SessionID") or ""), str(row.get("B-SessionID") or ""))
        record = by_key.get(key)
        if not record:
            unmatched.append(row.get("编号"))
            continue
        text = status_text(record)
        if local_status(row) == text:
            continue
        if args.execute:
            ensure_status_column(parent)
            set_status(parent, row.get("编号"), text)
        updates.append({"编号": row.get("编号"), "提交状态": text})
    C.print_json({"parent": str(parent), "execute": bool(args.execute),
                  "platform_records": len(records), "updates": updates, "not_on_platform": unmatched})


def cmd_fix(args) -> None:
    parent = Path(args.parent).expanduser().resolve()
    api, _ = connect()
    schema = form_schema(api)
    fields = schema.get("fields", [])
    fingerprint = schema.get("fingerprint")
    records = platform_records(api)
    by_key = {record_key(r): r for r in records if any(record_key(r))}
    rows = list(select_rows(parent, args))
    delay = max(0.0, float(getattr(args, "delay", 0.0) or 0.0))
    results = []
    for index, row in enumerate(rows):
        number = row.get("编号")
        key = (str(row.get("A-SessionID") or ""), str(row.get("B-SessionID") or ""))
        record = by_key.get(key)
        if not record:
            results.append({"编号": number, "ok": False, "stage": "locate", "detail": "平台上找不到这条记录"})
            continue
        if record.get("status") not in FIXABLE_STATUSES:
            results.append({"编号": number, "ok": True, "skipped": f"平台状态是 {record.get('status_label') or record.get('status')}"})
            continue
        status, detail = api.request("GET", f"{COLLECTION_PATH}/{record['id']}")
        if status != 200:
            results.append({"编号": number, "ok": False, "stage": "detail", "detail": field_errors(detail)})
            continue
        data, problems, uploads = build_payload(row, fields)
        problems.extend(R.validate_row(parent, row,
                                       require_review=not getattr(args, "skip_review", False)))
        if problems:
            results.append({"编号": number, "ok": False, "stage": "local-check", "problems": problems})
            continue
        # 锁字段原样回填；轨迹与录屏默认沿用平台上已有的那份，除非显式 --reupload
        for key_name in LOCKED_ON_FIX:
            if key_name in detail:
                data[key_name] = detail[key_name]
        for key_name in ATTACHMENT_KEYS + VIDEO_KEYS:
            if not args.reupload and detail.get(key_name):
                data[key_name] = detail[key_name]
                uploads = [u for u in uploads if u["field_key"] != key_name]
        entry = {"编号": number, "id": record["id"], "reupload": [u["field_key"] for u in uploads]}
        if not args.execute:
            results.append({**entry, "ok": True, "dry_run": True, "payload": data})
            continue
        for item in uploads:
            up_status, payload = upload_file(api, item)
            if up_status != 200:
                results.append({**entry, "ok": False, "stage": "upload", "detail": field_errors(payload)})
                break
            apply_upload(data, item, payload)
        else:
            up_status, payload = api.request("PUT", f"{COLLECTION_PATH}/{record['id']}",
                                             json_body={"data": data, "schema_fingerprint": fingerprint})
            if up_status != 200:
                results.append({**entry, "ok": False, "stage": "fix", "status": up_status,
                                "detail": field_errors(payload)})
                append_journal(parent, {**entry, "stage": "fix", "status": up_status})
            else:
                updated = poll_detail(api, record["id"], timeout=args.poll_timeout) if not args.no_poll else payload
                set_status(parent, number, status_text({**updated, "id": record["id"]}))
                results.append({**entry, "ok": True, "status": updated.get("status"),
                                "status_label": updated.get("status_label")})
                append_journal(parent, {**entry, "stage": "fix", "id": record["id"], "status": updated.get("status")})
        if args.execute and delay and index + 1 < len(rows):
            time.sleep(delay)
    C.print_json({"parent": str(parent), "execute": bool(args.execute), "results": results})


# ---------------------------------------------------------------- CLI

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="SOLO-QA GSB 提交（默认 dry-run）")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("login")
    sub.add_parser("probe")

    for name in ("preview", "submit", "sync-status", "fix"):
        p = sub.add_parser(name)
        p.add_argument("--parent", required=True)
        p.add_argument("--range", default="")
        p.add_argument("--execute", action="store_true")
        p.add_argument("--confirm", default="")
        p.add_argument("--poll-timeout", type=float, default=900)
        p.add_argument("--poll", action="store_true",
                       help="提交后等平台质检出结论再提下一条；默认不等，提完统一 sync-status")
        p.add_argument("--no-poll", action="store_true",
                       help="兼容旧参数；现在默认就不等质检")
        p.add_argument("--delay", type=float, default=5.0,
                       help="两条提交之间的间隔秒数，默认 5 秒")
        if name in ("preview", "submit", "fix"):
            p.add_argument("--skip-review", action="store_true",
                           help="跳过 GSB 理由逐句复核闸门，只在复核跑不动时用")
        if name == "fix":
            p.add_argument("--reupload", action="store_true", help="轨迹与录屏也从本地文件重传")
    return parser


def main() -> None:
    args = build_parser().parse_args()
    if getattr(args, "execute", False):
        expect = {"submit": "SUBMIT", "fix": "FIX"}.get(args.command)
        if expect and args.confirm != expect:
            C.die(f"{args.command} --execute 需要 --confirm {expect}")
    try:
        handlers = {"login": cmd_login, "probe": cmd_probe, "preview": cmd_preview,
                    "submit": cmd_submit, "sync-status": cmd_sync_status, "fix": cmd_fix}
        handlers[args.command](args)
    except GsbSubmitError as exc:
        C.die(str(exc))


if __name__ == "__main__":
    main()
