#!/usr/bin/env python3
"""SOLO-QA GSB（pair-wise）提交客户端。

平台给 GSB 数据单开了一套路由，登录与会话沿用旧标注项目的那一套：
凭据 ~/.codex/coding-agent-satisfaction/solo-qa.json，账号会话 solo-qa-sessions/<username>.json，
写操作带 X-CSRF-Token。接口清单与字段口径见 references/solo-qa-gsb-submit-api.md。

用法（默认全部 dry-run，只有加 --execute --confirm 才写平台）：

  python3 scripts/gsb_submit.py login
  python3 scripts/gsb_submit.py probe
  python3 scripts/gsb_submit.py preview --parent <P> --range 1-5
  python3 scripts/gsb_submit.py submit  --parent <P> --range 1-5
  python3 scripts/gsb_submit.py submit  --parent <P> --range 1-5 --execute --confirm SUBMIT
  python3 scripts/gsb_submit.py submit  --parent <P> --range 1-5 \
      --mode drain --no-settle --no-repair --execute --confirm SUBMIT
  python3 scripts/gsb_submit.py watch --parent <P> --interval 300 --execute
  python3 scripts/gsb_submit.py sync-status --parent <P> --execute
  python3 scripts/gsb_submit.py fix --parent <P> --range 3 --execute --confirm FIX

提交模式：

- strict：保留账号级 QC 背压；
- drain：只完成建单，平台待质检/超龄/停滞不阻塞后续建单，QC 由 watch/audit 异步跟进；
- guarded：先建单，终态样本达到 10 条且打回率超过 50% 才停。

strict 的批量节拍（平台对建单有并发限流）：

1. 账号级调度：同时在途质检默认最多 5 条，最近 300 秒最多启动 10 条；
2. 先提一条探路，等它离开在途质检；探路失败或长时间不推进就直接停下；
3. 每提交一条前重新检查全账号 QC 状态；达到在途或时间窗上限时停止建单，
   等在途降到 2 条以内再继续。单条无状态变化 600 秒或待质检超过 1800 秒就停止新增；
4. 每累计 10 条仍跟进一次平台质检，明确打回超过 50% 立即停止并告警；
5. 整批提完再统一收口：等结论（--settle-timeout，默认 900 秒）→ 统一核查这一批
   （通过 / 可返修 / 不可返修 / 未出结论，写回 提交状态）→ 统一处理返修：
   可返修的自动走 fix，返修完再核查一遍；规则 A / C / P1 / P3 / T2 / T3 与已废弃的
   不可返修，只报出来（判废弃的是终态：不换题、不重新出提示词、不重跑模型）。
   不想自动返修加 --no-repair，多轮返修用 --repair-rounds。
   只有这一批还没提完就退出来时，事后用 `audit` 再补一次核查与返修。

待质检恢复只跟进已有记录，不再建单：
  python3 scripts/gsb_submit.py qc-status
  python3 scripts/gsb_submit.py resume-qc --parent <P> --execute
"""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import http.cookiejar
import json
import os
import re
import sys
import time
import types
import urllib.error
import urllib.request
import uuid
from datetime import datetime
from difflib import SequenceMatcher
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import gsb_common as C  # noqa: E402
import gsb_reason as G  # noqa: E402
import gsb_result as R  # noqa: E402

HOME = Path(os.environ.get("CODING_AGENT_SATISFACTION_HOME", "~/.codex/coding-agent-satisfaction")).expanduser()
CRED_FILE = HOME / "solo-qa.json"
SESSION_FILE = HOME / "solo-qa-session.json"
ACCOUNTS_FILE = HOME / "solo-qa-accounts.json"
ACCOUNT_DIR = HOME / "solo-qa-accounts"
SESSION_DIR = HOME / "solo-qa-sessions"
CSRF_COOKIE = "solo_qa_csrf"
CSRF_HEADER = "X-CSRF-Token"
ACCOUNT_NAME_RE = re.compile(r"^[A-Za-z0-9._-]+$")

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
LOCKED_ON_FIX = ("user_prompt", "harness", "os_platform", "a_session_id", "b_session_id")
REASON_MIN_CHARS = 60

TERMINAL_STATUSES = {"QC_PASSED", "PENDING_FIX", "REJECTED", "REJECT", "QC_FAILED", "FAILED", "CANCELLED", "DISCARDED"}
FIXABLE_STATUSES = {"PENDING_FIX", "REJECTED", "REJECT"}
PASSED_STATUSES = {"QC_PASSED"}
DISCARDED_STATUSES = {"DISCARDED", "CANCELLED", "QC_FAILED", "FAILED"}
# 质检规则码与可返修性（平台前端文案，见 references/solo-qa-gsb-submit-api.md）。
# 不可返修的规则自动 fix 没有意义：改哪几列都过不了。平台上被判废弃（含规则 A 这种
# 「题目与已有数据雷同」）的是终态——不换题、不重新出提示词、不重跑模型，只记下来。
# 边界要挤掉下划线：qc_risk_flag 里的 MEMORY_CHEAT 不能被当成规则 C
RULE_RE = re.compile(r"(?<![A-Za-z0-9_])(A|C|P[1-3]|G(?:1[0-2]|[1-9])|T[1-5])(?![0-9A-Za-z_])")
UNFIXABLE_RULES = {"A", "C", "P1", "P2", "P3", "T2", "T3"}
FIXABLE_RULES = {"G1", "G2", "G3", "G4", "G5", "G6", "G7", "G8", "G9", "G10", "G11", "G12",
                 "T1", "T4", "T5"}
RETRY_METHODS = {"GET", "PUT", "DELETE"}
RETRY_STATUSES = {408, 429, 500, 502, 503, 504}
# 网关实测抖动明显（约一半请求直接 SSL EOF），只读请求多给几次重试；
# 建单这类 POST 仍然只发一次，靠本地 提交状态 与平台已有记录续跑。
MAX_ATTEMPTS = 5

# 平台对建单和质检都有并发/窗口限流。首条探路打通链路；后续改为账号级 QC 背压，
# 建单最小间隔只是第二道保护，不再靠固定间隔把整批一次性推完。
SUBMIT_INTERVAL = 10.0           # 两条建单之间的最小间隔（秒），用 --interval 调
PROBE_FAILURES = 3               # 首条之后连续失败到这个数就停下报用户
QC_FOLLOWUP_MIN = 10             # 一批达到这个条数后，提交中就开始跟进平台质检
QC_FOLLOWUP_EVERY = 10           # 之后每多提这么多条再跟进一次
QC_FOLLOWUP_TIMEOUT = 300.0      # 单次跟进最多等平台出结论的秒数
QC_FOLLOWUP_INTERVAL = 20.0      # 单次跟进轮询间隔
QC_FIRST_BATCH = 10              # 第一批固定只提交 10 条，等结论后再继续
QC_FIRST_REJECT_LIMIT = 5        # 第一批超过 5 条打回就停止
QC_REJECT_LIMIT = 0.5            # 打回超过这个比例立即停止继续提交并告警

# 账号级 QC 背压：平台存在在途质检数量和时间窗配额，不能只靠建单间隔。
QC_ACTIVE_STATUSES = {"SUBMITTED", "QC_WAITING", "QC_RUNNING"}
QC_WINDOW_SECONDS = 300.0        # 滚动时间窗
QC_WINDOW_LIMIT = 10             # 时间窗内最多启动多少条质检
QC_MAX_ACTIVE = 5                # 账号级在途质检上限
QC_LOW_WATERMARK = 2             # 在途降到这个值以下才恢复建单
QC_POLL_INTERVAL = 20.0          # 被背压挡住时的平台状态轮询间隔
QC_STALL_TIMEOUT = 600.0         # 单条状态超过这么久没变化就停止新增
QC_MAX_PENDING_AGE = 1800.0      # 单条待质检超过这么久仍未终态就报平台阻塞
QC_PROBE_WAIT = 300.0            # 探路记录等待离开在途质检的上限
SUBMIT_MODES = ("strict", "drain", "guarded")
QC_GUARD_MIN_SETTLED = 10        # guarded：至少这么多条终态后才判断打回率
QC_GUARD_REJECT_LIMIT = 0.5      # guarded：终态样本打回超过一半才停
QC_LOCK_WAIT = 0.0               # 账号提交锁默认不等待，占用时直接报给用户

# 2026-09-21 实测：对象存储上传大约每几条就抖一次 599（SSL UNEXPECTED_EOF），
# 一次失败就整批停的话，46 条要人工重试四轮。上传是幂等的（重传只会多一个对象），
# 所以这里做有界重试，把传输抖动挡在统计之外。
UPLOAD_TRIES = 4
UPLOAD_BACKOFF = (5, 15, 30)
# 探路那条也一样：599 是传输层抖动，不是平台拒绝，先重试几次再决定要不要停批
PROBE_TRANSPORT_TRIES = 3
PROBE_TRANSPORT_BACKOFF = (10, 30, 60)
# 收口阶段「还没出结论」的记录再等几轮，别全丢给人工 sync-status
SETTLE_RETRY_ROUNDS = 3
SETTLE_RETRY_INTERVAL = 60.0
SETTLE_TIMEOUT = 900.0           # 整批提完后等质检结论的上限（秒）
SETTLE_INTERVAL = 20.0           # 等结论时的轮询间隔（秒）
RATE_LIMIT_BACKOFF = (15, 30, 45)  # 建单撞 429 时的退避（秒）


# ---------------------------------------------------------------- 会话

class GsbSubmitError(RuntimeError):
    """流程级硬错误：带它停下并报给用户，不继续猜。"""


def _validate_credentials(data: dict, path: Path) -> dict:
    if not data.get("base_url") or not data.get("username") or not data.get("password"):
        raise GsbSubmitError(f"{path} 里缺 base_url / username / password")
    return data


def _read_credentials_file(path: Path) -> dict:
    if not path.exists():
        raise GsbSubmitError(
            f"缺少平台凭据: {path}（内容形如 {{\"base_url\",\"username\",\"password\"}}，权限 600）"
        )
    return _validate_credentials(json.loads(path.read_text(encoding="utf-8")), path)


def _write_secret_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(path.suffix + ".tmp")
    fd = os.open(str(temp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as handle:
        json.dump(data, handle, ensure_ascii=False, indent=2)
    os.chmod(temp, 0o600)
    temp.replace(path)
    os.chmod(path, 0o600)


def account_path(username: str) -> Path:
    username = str(username or "").strip()
    if not username or not ACCOUNT_NAME_RE.fullmatch(username):
        raise GsbSubmitError("账号名只能包含字母、数字、点、下划线和连字符")
    return ACCOUNT_DIR / f"{username}.json"


def session_path(username: str) -> Path:
    username = str(username or "").strip()
    if not username or not ACCOUNT_NAME_RE.fullmatch(username):
        raise GsbSubmitError("账号名只能包含字母、数字、点、下划线和连字符")
    return SESSION_DIR / f"{username}.json"


def saved_account_names() -> list[str]:
    if not ACCOUNT_DIR.exists():
        return []
    return sorted(path.stem for path in ACCOUNT_DIR.glob("*.json") if path.is_file())


def active_account_name() -> str:
    if ACCOUNTS_FILE.exists():
        data = json.loads(ACCOUNTS_FILE.read_text(encoding="utf-8"))
        username = str(data.get("active") or "").strip()
        if username:
            return username
    if CRED_FILE.exists():
        return str(json.loads(CRED_FILE.read_text(encoding="utf-8")).get("username") or "").strip()
    return ""


def load_credentials(account: str = "") -> dict:
    requested = str(account or os.environ.get("SOLO_QA_ACCOUNT") or "").strip()
    if requested:
        path = account_path(requested)
        return _read_credentials_file(path)
    active = active_account_name()
    if active:
        path = account_path(active)
        if path.exists():
            return _read_credentials_file(path)
    return _read_credentials_file(CRED_FILE)


def save_account_credentials(data: dict, *, activate: bool = True) -> dict:
    username = str(data.get("username") or "").strip()
    cred = _validate_credentials(dict(data), account_path(username))
    username = str(cred["username"])
    _write_secret_json(account_path(username), cred)
    if activate:
        switch_account(username)
    return cred


def switch_account(username: str) -> dict:
    path = account_path(username)
    cred = _read_credentials_file(path)
    if str(cred["username"]) != username:
        raise GsbSubmitError(f"账号档案 {path} 里的用户名 {cred['username']!r} 与文件名不一致")
    _write_secret_json(CRED_FILE, cred)
    _write_secret_json(
        ACCOUNTS_FILE,
        {"active": str(cred["username"]), "accounts": saved_account_names()},
    )
    return cred


def submit_runtime_dir() -> Path:
    return HOME / "runtime" / "gsb-submit"


def queue_state_path(username: str) -> Path:
    return submit_runtime_dir() / f"{username}.json"


def account_lock_path(username: str) -> Path:
    return submit_runtime_dir() / f"{username}.lock"


def load_queue_state(username: str) -> dict:
    if not username:
        return {"records": {}}
    data = C.read_json(queue_state_path(username), {}) or {}
    data.setdefault("account", username)
    data.setdefault("records", {})
    return data


def save_queue_state(username: str, state: dict) -> None:
    if not username:
        return
    path = queue_state_path(username)
    path.parent.mkdir(parents=True, exist_ok=True)
    C.write_json(path, state)


@contextlib.contextmanager
def account_submit_lock(username: str, *, wait: float = 0.0):
    """账号级提交锁：同一账号同一时间只允许一个提交/返修调度器写平台。"""
    if not username:
        yield
        return
    path = account_lock_path(username)
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = path.open("a+")
    deadline = time.monotonic() + max(float(wait or 0), 0.0)
    try:
        while True:
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError as exc:
                if time.monotonic() >= deadline:
                    raise GsbSubmitError(
                        f"账号 {username} 已有提交调度器在运行；等待 {int(wait)} 秒后仍未释放"
                    ) from exc
                time.sleep(0.5)
        handle.seek(0)
        handle.truncate()
        handle.write(json.dumps({"pid": os.getpid(), "started_at": C.now_iso()},
                                ensure_ascii=False))
        handle.flush()
        yield
    finally:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        handle.close()


@contextlib.contextmanager
def result_workbook_lock(parent: Path):
    """结果表本地写锁：允许 submit 与 watch 同时运行而不互相覆盖状态列。"""
    path = Path(parent) / "runs" / "result-workbook.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def qc_value(args, name: str, default):
    value = getattr(args, name, default)
    return default if value is None else value


def submit_mode(args, override: str = "") -> str:
    mode = str(override or getattr(args, "submit_mode", "strict") or "strict").strip().lower()
    return mode if mode in SUBMIT_MODES else "strict"


def _record_time(record: dict, *keys: str) -> float:
    for key in keys:
        text = str(record.get(key) or "").strip()
        if not text:
            continue
        try:
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            continue
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=datetime.now().astimezone().tzinfo)
        return parsed.timestamp()
    return 0.0


def _record_stage(record: dict) -> str:
    return str(record.get("stage") or record.get("status") or "").strip().upper()


def refresh_qc_snapshot(api: Api, username: str = "", *, state: dict | None = None) -> dict:
    """刷新账号级 QC 状态；状态文件只用于判断“多久没有变化”。"""
    records = platform_records(api)
    now = time.time()
    state = state if state is not None else load_queue_state(username)
    tracked = state.setdefault("records", {})
    for record in records:
        record_id = str(record.get("id") or "").strip()
        if not record_id:
            continue
        stage = _record_stage(record)
        status = str(record.get("status") or "").strip().upper()
        marker = f"{status}|{stage}|{record.get('status_label') or ''}"
        item = tracked.setdefault(record_id, {})
        submitted_at = _record_time(record, "submitted_at") or float(item.get("first_seen_at") or now)
        item.update({
            "id": int(record["id"]) if str(record.get("id") or "").isdigit() else record_id,
            "a_session_id": record.get("a_session_id"),
            "b_session_id": record.get("b_session_id"),
            "repo_id": record.get("repo_id"),
            "status": status,
            "stage": stage,
            "status_label": record.get("status_label"),
            "submitted_at": submitted_at,
            "first_seen_at": float(item.get("first_seen_at") or now),
            "last_poll_at": now,
            "poll_count": int(item.get("poll_count") or 0) + 1,
        })
        if item.get("state_marker") != marker:
            item["state_marker"] = marker
            item["last_changed_at"] = now
    state["updated_at"] = C.now_iso()
    if username:
        save_queue_state(username, state)
    active = [item for item in tracked.values() if str(item.get("status") or "") in QC_ACTIVE_STATUSES]
    now_window = now - max(float(qc_value_from_state(state, "window_seconds", QC_WINDOW_SECONDS)), 0.0)
    recent = [item for item in tracked.values()
              if float(item.get("submitted_at") or 0) >= now_window]
    stale = [item for item in active
             if now - float(item.get("submitted_at") or now) >= qc_value_from_state(
                 state, "max_pending_age", QC_MAX_PENDING_AGE)]
    stalled = [item for item in active
               if now - float(item.get("last_changed_at") or now) >= qc_value_from_state(
                   state, "stall_timeout", QC_STALL_TIMEOUT)]
    return {
        "records": tracked,
        "active": active,
        "recent": recent,
        "stale": stale,
        "stalled": stalled,
        "checked_at": now,
    }


def qc_value_from_state(state: dict, key: str, default):
    value = (state.get("limits") or {}).get(key)
    return default if value is None else value


def set_qc_limits(state: dict, args) -> dict:
    max_active = max(1, int(qc_value(args, "qc_max_active", QC_MAX_ACTIVE)))
    low_watermark = max(0, int(qc_value(args, "qc_low_watermark", QC_LOW_WATERMARK)))
    if low_watermark >= max_active:
        low_watermark = max(0, max_active - 1)
    state["limits"] = {
        "window_seconds": max(1.0, float(qc_value(args, "qc_window", QC_WINDOW_SECONDS))),
        "window_limit": max(0, int(qc_value(args, "qc_window_limit", QC_WINDOW_LIMIT))),
        "max_active": max_active,
        "low_watermark": low_watermark,
        "poll_interval": max(0.1, float(qc_value(args, "qc_poll_interval", QC_POLL_INTERVAL))),
        "stall_timeout": max(0.1, float(qc_value(args, "qc_stall_timeout", QC_STALL_TIMEOUT))),
        "max_pending_age": max(0.1, float(qc_value(args, "qc_max_pending_age", QC_MAX_PENDING_AGE))),
    }
    return state


def qc_policy(snapshot: dict, args, *, waiting_for_slot: bool = False,
              mode: str = "") -> dict:
    """判断现在能不能建单；stop 表示用户侧/平台侧阻塞，blocked 表示只需等待。"""
    mode = submit_mode(args, mode)
    limits = {
        "window_seconds": float(qc_value(args, "qc_window", QC_WINDOW_SECONDS)),
        "window_limit": int(qc_value(args, "qc_window_limit", QC_WINDOW_LIMIT)),
        "max_active": int(qc_value(args, "qc_max_active", QC_MAX_ACTIVE)),
        "low_watermark": int(qc_value(args, "qc_low_watermark", QC_LOW_WATERMARK)),
        "stall_timeout": float(qc_value(args, "qc_stall_timeout", QC_STALL_TIMEOUT)),
        "max_pending_age": float(qc_value(args, "qc_max_pending_age", QC_MAX_PENDING_AGE)),
    }
    active = list(snapshot.get("active") or [])
    stale = list(snapshot.get("stale") or [])
    stalled = list(snapshot.get("stalled") or [])
    recent = list(snapshot.get("recent") or [])
    snapshot["limits"] = limits
    if mode in ("drain", "guarded"):
        return {
            "stop": False,
            "blocked": False,
            "reason": "qc_backlog",
            "limits": limits,
            "backlog": max(len(active), len(stale), len(stalled)),
            "message": f"{mode} 模式继续建单：在途 {len(active)} 条、"
                       f"超龄 {len(stale)} 条、停滞 {len(stalled)} 条，QC 异步跟进",
        }
    if stale:
        sample = ", ".join(f"#{item.get('id')}" for item in stale[:5])
        return {"stop": True, "blocked": True, "reason": "stale", "limits": limits,
                "message": f"账号下有 {len(stale)} 条待质检超过 "
                           f"{int(limits['max_pending_age'])} 秒仍未终态（{sample}），"
                           "停止新建记录，先处理平台阻塞"}
    if stalled:
        sample = ", ".join(f"#{item.get('id')}" for item in stalled[:5])
        return {"stop": True, "blocked": True, "reason": "stalled", "limits": limits,
                "message": f"账号下有 {len(stalled)} 条待质检连续 "
                           f"{int(limits['stall_timeout'])} 秒没有状态变化（{sample}），"
                           "停止新建记录"}
    if len(active) >= limits["max_active"]:
        return {"stop": False, "blocked": True, "reason": "active_cap", "limits": limits,
                "message": f"在途质检 {len(active)}/{limits['max_active']}，等待降到 "
                           f"{limits['low_watermark']} 条以内"}
    if waiting_for_slot and len(active) > limits["low_watermark"]:
        return {"stop": False, "blocked": True, "reason": "active_low_watermark", "limits": limits,
                "message": f"在途质检 {len(active)}/{limits['max_active']}，等待降到 "
                           f"{limits['low_watermark']} 条以内"}
    if limits["window_limit"] > 0 and len(recent) >= limits["window_limit"]:
        return {"stop": False, "blocked": True, "reason": "window_cap", "limits": limits,
                "message": f"最近 {int(limits['window_seconds'])} 秒已启动 "
                           f"{len(recent)}/{limits['window_limit']} 条质检，等待时间窗释放"}
    return {"stop": False, "blocked": False, "reason": "ok", "limits": limits,
            "message": f"在途质检 {len(active)}/{limits['max_active']}，"
                       f"时间窗 {len(recent)}/{limits['window_limit']}"}


def wait_for_qc_capacity(api: Api, username: str, state: dict, args,
                         *, phase: str = "submit", mode: str = "") -> dict:
    """等到账号级 QC 有额度；发现 stale/stalled 时返回 stop，不继续建单。"""
    mode = submit_mode(args, mode)
    if mode in ("drain", "guarded"):
        return {
            "stop": False,
            "blocked": False,
            "reason": "qc_backlog",
            "message": f"{mode} 模式跳过逐条 QC 查询，建单接口会直接反馈 429/5xx",
            "snapshot": None,
        }
    waiting_for_slot = False
    while True:
        snapshot = refresh_qc_snapshot(api, username, state=state)
        policy = qc_policy(snapshot, args, waiting_for_slot=waiting_for_slot, mode=mode)
        if policy.get("reason") == "active_cap":
            waiting_for_slot = True
        if policy.get("stop") or not policy.get("blocked"):
            policy["snapshot"] = snapshot
            return policy
        print(json.dumps({"QC背压": {"阶段": phase, **{
            k: policy[k] for k in ("reason", "message") if k in policy
        }}}, ensure_ascii=False), flush=True)
        time.sleep(float(qc_value(args, "qc_poll_interval", QC_POLL_INTERVAL)))


def wait_for_probe(api: Api, username: str, state: dict, args, record_id: int,
                   mode: str = "") -> dict:
    """探路记录先离开在途质检；平台已明显阻塞时直接停止后续建单。"""
    mode = submit_mode(args, mode)
    if mode in ("drain", "guarded"):
        return {"stop": False, "blocked": False, "reason": "probe_created",
                "message": f"{mode} 模式只验证建单成功，不等质检结论"}
    limit = float(qc_value(args, "qc_probe_wait", QC_PROBE_WAIT))
    deadline = time.monotonic() + max(limit, 0.0)
    while True:
        snapshot = refresh_qc_snapshot(api, username, state=state)
        policy = qc_policy(snapshot, args)
        if policy.get("stop"):
            policy["snapshot"] = snapshot
            return policy
        active_ids = {int(item.get("id")) for item in snapshot.get("active") or []
                      if str(item.get("id") or "").isdigit()}
        if record_id not in active_ids:
            return {"stop": False, "blocked": False, "reason": "probe_settled",
                    "snapshot": snapshot}
        if time.monotonic() >= deadline:
            return {"stop": True, "blocked": True, "reason": "probe_timeout",
                    "message": f"探路记录 #{record_id} 在 {int(limit)} 秒内仍未离开待质检，"
                               "停止后续建单",
                    "snapshot": snapshot}
        time.sleep(float(qc_value(args, "qc_poll_interval", QC_POLL_INTERVAL)))


def session_from_disk(username: str = "") -> http.cookiejar.CookieJar:
    jar = http.cookiejar.CookieJar()
    candidates = [session_path(username), SESSION_FILE] if username else [SESSION_FILE]
    for path in candidates:
        if not path.exists():
            continue
        data = json.loads(path.read_text(encoding="utf-8"))
        if username and str(data.get("username") or "") != username:
            continue
        for cookie in data.get("cookies", []):
            jar.set_cookie(http.cookiejar.Cookie(
                version=0, name=cookie["name"], value=cookie["value"], port=None, port_specified=False,
                domain=cookie.get("domain", "solo2.jzxhnh.com"), domain_specified=True, domain_initial_dot=False,
                path=cookie.get("path", "/"), path_specified=True, secure=True, expires=None, discard=False,
                comment=None, comment_url=None, rest={}, rfc2109=False,
            ))
        break
    return jar


def save_session(jar: http.cookiejar.CookieJar, username: str = "") -> None:
    cookies = [{"name": c.name, "value": c.value, "domain": c.domain, "path": c.path} for c in jar]
    path = session_path(username) if username else SESSION_FILE
    _write_secret_json(path, {"username": username, "cookies": cookies})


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


def response_username(payload: dict) -> str:
    if not isinstance(payload, dict):
        return ""
    user = payload.get("user")
    if isinstance(user, dict) and user.get("username"):
        return str(user["username"])
    return str(payload.get("username") or "")


def require_expected_user(payload: dict, expected: str, action: str) -> None:
    actual = response_username(payload)
    if actual != expected:
        raise GsbSubmitError(
            f"{action}返回账号 {actual or '未知'}，与当前账号 {expected} 不一致，已停止继续操作"
        )


def connect(*, need_login=False) -> tuple[Api, dict]:
    """拿一个可用会话；本地会话过期时用保存的账号密码重新登录一次。"""
    cred = load_credentials()
    jar = session_from_disk(cred["username"])
    api = Api(cred["base_url"], jar)
    if not need_login:
        status, payload = api.request("GET", "/auth/me")
        if status == 200 and response_username(payload) == cred["username"]:
            return api, payload
    # 旧会话缺失、失效或属于另一个账号时都从空 cookie 重新登录，避免残留会话混入。
    jar = http.cookiejar.CookieJar()
    api = Api(cred["base_url"], jar)
    # 网关会抖（实测 SSL EOF），登录是幂等的，这里给它退避重试；建单那类 POST 仍然只发一次
    status, payload = api.request("POST", "/auth/login", json_body={
        "username": cred["username"], "password": cred["password"],
    }, tries=5)
    if status != 200:
        raise GsbSubmitError(f"登录失败: HTTP {status} {field_errors(payload)}")
    require_expected_user(payload, cred["username"], "登录")
    save_session(jar, cred["username"])
    status, me = api.request("GET", "/auth/me")
    if status == 200:
        require_expected_user(me, cred["username"], "会话校验")
        return api, me
    return api, payload.get("user", payload)


def form_schema(api: Api, path: str = SCHEMA_PATH) -> dict:
    status, payload = api.request("GET", path)
    if status != 200:
        raise GsbSubmitError(f"取表单 schema 失败: HTTP {status} {field_errors(payload)}")
    return payload


# ---------------------------------------------------------------- 结果表

def ensure_status_column(parent: Path) -> None:
    """提交状态是本地列：第一次提交时补在表头最右侧，不动已有列顺序。"""
    import openpyxl

    with result_workbook_lock(parent):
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

    with result_workbook_lock(parent):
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
    put("harness_version", R.normalize_harness_version(row.get("Harness 版本")))
    put("x_a_model_name", row.get("A-模型名称"))
    put("x_b_model_name", row.get("B-模型名称"))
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

    # 交付完整性：甲方 2026-09-23 新增，A / B 各一份打分与描述。
    # 平台字段名要先 probe 确认，这里按候选名逐个找，找不到就明确报出来，绝不猜一个就发。
    for column, candidates in INTEGRITY_FIELDS.items():
        key = next((name for name in candidates if name in by_key), None)
        if key is None:
            problems.append(f"平台 schema 里没有「{column}」对应的字段（候选名 "
                            f"{'/'.join(candidates)}），先跑 probe 确认平台字段名再提交")
            continue
        put(key, row.get(column))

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
    "x_a_model_name": "A-模型名称",
    "x_b_model_name": "B-模型名称",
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

# 交付完整性四列 → 平台上可能出现的 field_key（按顺序取第一个真存在的）。
# 任何一条都必须在 probe 出来的 form-schema 里对上，找不到就地报错，不硬猜。
INTEGRITY_FIELDS = {
    # 2026-09-23 平台实测（probe：dataset=gsb、23 字段、fingerprint 954e9db2d25afeb4）用的是
    # *_score_delivery / *_desc_delivery 这套名字，前面这几个就是真实字段；后面几条是各批
    # 平台配置可能改名的兜底候选，按候选顺序取第一个在 schema 里存在的。
    "A-完整性打分": ("a_score_delivery", "a_completeness_score", "a_integrity_score",
                     "a_completion_score", "a_delivery_score", "a_completeness_rating"),
    "A-完整性描述": ("a_desc_delivery", "a_completeness_comment", "a_completeness_desc",
                     "a_integrity_comment", "a_completeness_description", "a_delivery_comment"),
    "B-完整性打分": ("b_score_delivery", "b_completeness_score", "b_integrity_score",
                     "b_completion_score", "b_delivery_score", "b_completeness_rating"),
    "B-完整性描述": ("b_desc_delivery", "b_completeness_comment", "b_completeness_desc",
                     "b_integrity_comment", "b_completeness_description", "b_delivery_comment"),
}


def is_discarded(row: dict) -> bool:
    return "废弃" in str(row.get("数据状态") or "")


def local_status(row: dict) -> str:
    """空单元格在 openpyxl 里读出来是 None，别把它当成有值。"""
    return str(row.get(STATUS_COLUMN) or "").strip()


def upload_file(api: Api, item: dict) -> tuple[int, dict, int]:
    """上传轨迹或录屏，带传输层重试。

    2026-09-21 实测：网关/对象存储会间歇性回 599（SSL EOF），同一条记录重传即可成功；
    上传是幂等的，重传只会多一个对象，不影响记录指向的那一份。
    平台明确拒绝（4xx 之类）不重试，直接返回让上层报错。
    返回 (状态码, 响应, 用了几次)；重传次数会落进提交日志，事后能算链路健康度。
    """
    path: Path = item["path"]
    last: tuple[int, dict] = (599, {"detail": "network"})
    for attempt in range(1, max(1, UPLOAD_TRIES) + 1):
        if item["kind"] == "video":
            last = api.request("POST", UPLOAD_PATH,
                               multipart=((("kind", "video"),), (("file", path),)))
        else:
            last = api.request("POST", UPLOAD_PATH, multipart=((), (("file", path),)))
        status = last[0]
        if status == 200 or (status != 599 and status not in RETRY_STATUSES):
            return last[0], last[1], attempt
        if attempt < UPLOAD_TRIES:
            time.sleep(UPLOAD_BACKOFF[min(attempt - 1, len(UPLOAD_BACKOFF) - 1)])
    return last[0], last[1], max(1, UPLOAD_TRIES)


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


PLATFORM_INDEX_VERSION = 1
PLATFORM_INDEX_TTL_SECONDS = 6 * 3600  # 只影响详情缓存；列表每次提交都会重拉


def platform_index_path(username: str) -> Path:
    safe = re.sub(r"[^A-Za-z0-9_.-]+", "_", str(username or "account"))
    return submit_runtime_dir() / f"platform-index-{safe}.json"


def _index_entry(record: dict, detail: dict | None = None) -> dict:
    data = detail or record or {}
    return {
        "id": data.get("id") or record.get("id"),
        "repo_id": data.get("repo_id") or record.get("repo_id"),
        "question_type": data.get("question_type") or record.get("question_type"),
        "status": data.get("status") or record.get("status"),
        "current_version": data.get("current_version") or record.get("current_version") or 1,
        "a_session_id": str(data.get("a_session_id") or ""),
        "b_session_id": str(data.get("b_session_id") or ""),
        "user_prompt": str(data.get("user_prompt") or ""),
        "gsb_reason": str(data.get("gsb_reason") or ""),
        "a_desc_delivery": str(data.get("a_desc_delivery") or ""),
        "b_desc_delivery": str(data.get("b_desc_delivery") or ""),
        "submitted_at": str(data.get("submitted_at") or record.get("submitted_at") or ""),
        "fetched_at": C.now_iso(),
    }


def refresh_platform_text_index(api: Api, username: str, *,
                                force: bool = False,
                                ttl: float = PLATFORM_INDEX_TTL_SECONDS) -> tuple[list[dict], dict]:
    """缓存当前账号已交付/在途记录文本，供提交前 G10/G12/规则 A 预检。

    列表每次调用都重拉（新记录必须立刻可见）；详情只在 current_version / status
    变化或缓存超过 ttl 时重拉，`force=True` 时全部重拉。
    """
    path = platform_index_path(username)
    cached = C.read_json(path, {}) or {}
    now = time.time()
    # 2026-10-05（ft10060 实测）：以前 TTL 命中就直接返回旧缓存，连列表都不重拉。
    # 滚动提交是一条条建单，几分钟前刚交付的同批记录根本不在索引里，于是
    # G10 / G12 / 规则 A 的预检全是盲的——那一批 10 条被打回的数据里有 8 条都是
    # 「与已交付数据重复」，本地本可拦住。现在列表每次都重拉（分页列表很便宜），
    # TTL 只用来决定要不要把某些记录的详情也重拉一遍。
    detail_ttl = 0.0 if force else max(0.0, ttl)
    cached_at = float(cached.get("fetched_at") or 0)

    records = platform_records(api)
    previous = {str(item.get("id")): item for item in cached.get("items") or []}
    items: list[dict] = []
    refreshed = 0
    reused = 0
    failed = 0
    for record in records:
        record_id = str(record.get("id") or "")
        old = previous.get(record_id)
        same_version = (
            old
            and str(old.get("current_version") or "") == str(record.get("current_version") or "")
            and str(old.get("status") or "") == str(record.get("status") or "")
        )
        entry_age = now - (_record_time(old or {}, "fetched_at") or cached_at)
        if same_version and entry_age < detail_ttl:
            items.append(old)
            reused += 1
            continue
        status, detail = api.request("GET", f"{COLLECTION_PATH}/{record.get('id')}")
        if status == 200 and isinstance(detail, dict):
            items.append(_index_entry(record, detail))
            refreshed += 1
        elif old:
            items.append(old)
            failed += 1
        else:
            items.append(_index_entry(record))
            failed += 1
    payload = {
        "version": PLATFORM_INDEX_VERSION,
        "username": username,
        "fetched_at": now,
        "items": items,
    }
    C.write_json(path, payload)
    return items, {
        "cache": "refresh", "listing": "always", "path": str(path), "records": len(items),
        "refreshed": refreshed, "reused": reused, "failed": failed,
    }


def _text_similarity(left: str, right: str) -> tuple[float, int, str]:
    a, b = str(left or ""), str(right or "")
    if not a or not b:
        return 0.0, 0, ""
    matcher = SequenceMatcher(None, a, b)
    match = matcher.find_longest_match()
    block = a[match.a:match.a + match.size]
    return matcher.ratio(), match.size, block


def _han_count(text: str) -> int:
    return sum(1 for char in str(text or "") if "\u4e00" <= char <= "\u9fff")


# 提交前的平台既有文本查重口径：(本地列, 平台索引键, 相似度阈值, 公共块长度, 公共块汉字数, 规则)。
# 2026-10-05（ft10060 实测）阈值对齐平台的真实触发点，比实测值再紧一档：
#   · 题面：两条题面共用一段 45 字样板句（「必须同源。要求同时改到两个技术面……」），
#     平台按规则 A-5 判「题目重复、整条作废」，相似度才 13.4%——原来的 45% 形同虚设；
#     而且那一项原来把索引键写成了展示名 User Prompt，ref.get 永远是空串，等于没查。
#   · 理由：平台在 7.7% 相似度、13 字公共块上就按 G10 打回，原来 10% / 16 字拦不住。
#   · 描述：平台在 12.7% 就按 G12 打回，原来 18% / 16 字拦不住。
# 本地拦下只是让作者重写一句；放过去要浪费一整轮返修，还可能被判作废。
PLATFORM_DEDUP_FIELDS = (
    ("User Prompt", "user_prompt", 0.18, 12, 8, "规则 A / C"),
    ("GSB 理由", "gsb_reason", 0.07, 12, 8, "规则 G10"),
    ("A-完整性描述", "a_desc_delivery", 0.12, 12, 6, "规则 G12"),
    ("B-完整性描述", "b_desc_delivery", 0.12, 12, 6, "规则 G12"),
)


def platform_similarity_problems(row: dict, index: list[dict]) -> list[str]:
    """把新行和平台既有记录比对，提前发现 G10 / G12 的高风险文本。

    只拦**改得动**的两段（GSB 理由、A/B 完整性描述）。题面不能改——G4 要求它和
    轨迹逐字一致——所以题面的规则 A 风险走 `platform_prompt_similarity_warnings`，
    只预警不拦提交（拦了也没有可执行的补救动作）。
    """
    problems: list[str] = []
    for local_key, rule, ratio, block_len, block, ref in _platform_dedup_hits(row, index):
        if local_key == "User Prompt":
            continue
        problems.append(
            f"{rule} 风险：{local_key} 与平台记录 #{ref.get('id')} "
            f"相似度 {ratio:.1%}，公共块「{block[:32]}」；先按这一条自己的产物重写"
        )
    return problems


def platform_prompt_similarity_warnings(row: dict, index: list[dict]) -> list[str]:
    """题面与已交付数据高度相似：平台按 A-5「题目重复」会整条作废。

    2026-10-05 ft10060 #32 就是这么被 `QC_DISCARD` 的（与 #24 共用一段 45 字收尾
    样板，本地口径相似度 20.6%）。题面不能改写，所以这里只能预警：提醒作者盯结果，
    并且下一批出题时不要再让同一段样板句出现在两条题面里。
    """
    warnings: list[str] = []
    for local_key, rule, ratio, block_len, block, ref in _platform_dedup_hits(row, index):
        if local_key != "User Prompt":
            continue
        warnings.append(
            f"{rule} 预警：User Prompt 与平台记录 #{ref.get('id')} 相似度 {ratio:.1%}，"
            f"公共块「{block[:32]}」——平台可能按 A-5「题目重复」整条作废，"
            "而题面改不了（要与轨迹逐字一致）；下一批出题别再用同一段样板句"
        )
    return warnings


def _platform_dedup_hits(row: dict, index: list[dict]) -> list[tuple[str, str, float, int, str, dict]]:
    """逐个字段找平台既有记录里最像的那条，返回 (本地列, 规则, 相似度, 块长, 块, 参照记录)。"""
    hits: list[tuple[str, str, float, int, str, dict]] = []
    sessions = (
        str(row.get("A-SessionID") or ""),
        str(row.get("B-SessionID") or ""),
    )
    for local_key, remote_key, ratio_limit, block_limit, han_limit, rule in PLATFORM_DEDUP_FIELDS:
        text = str(row.get(local_key) or "")
        if not text:
            continue
        best: tuple[float, int, str, dict] | None = None
        for ref in index:
            if (str(ref.get("a_session_id") or ""), str(ref.get("b_session_id") or "")) == sessions:
                continue
            reference = str(ref.get(remote_key) or ref.get(local_key) or "")
            ratio, block_len, block = _text_similarity(text, reference)
            if block_len < block_limit or _han_count(block) < han_limit:
                continue
            if ratio < ratio_limit:
                continue
            if best is None or ratio > best[0] or (ratio == best[0] and block_len > best[1]):
                best = (ratio, block_len, block, ref)
        if best:
            ratio, block_len, block, ref = best
            hits.append((local_key, rule, ratio, block_len, block, ref))
    return hits


def record_key(record: dict) -> tuple[str, str]:
    return str(record.get("a_session_id") or ""), str(record.get("b_session_id") or "")


def status_text(record: dict) -> str:
    label = record.get("status_label") or record.get("status") or ""
    return f"已提交 #{record.get('id')}（{label}）"


def rule_codes(record: dict) -> list[str]:
    """平台这条记录命中的质检规则码（`qc_hit_rule` 形如 G5、T2，可能是组合）。"""
    text = " ".join(str(record.get(key) or "")
                    for key in ("qc_hit_rule", "qc_hit_rule_label", "qc_risk_flag"))
    return sorted(set(RULE_RE.findall(text)))


def record_category(record: dict | None) -> str:
    """平台一条记录归到哪一类：通过 / 可返修 / 不可返修 / 未出结论 / 还没提交。"""
    if not record:
        return "还没提交"
    status = str(record.get("status") or "")
    if status in PASSED_STATUSES:
        return "通过"
    rule_hit = rule_codes(record)
    if status in FIXABLE_STATUSES:
        # 规则 A / C / P1 / P3 / T2 / T3 判下来就是不能改的，改哪几列都过不了
        return "不可返修" if any(code in UNFIXABLE_RULES for code in rule_hit) else "可返修"
    if status in DISCARDED_STATUSES:
        return "不可返修"
    return "未出结论"


# 2026-09-21 实测（cc-01685/cc-01709 三个返修记录）：
# - G5「过程与产物未同时覆盖」是**覆盖度模型**判的，同一条文案会翻转：
#   记录 4881 文案一字未改被拒 2 次、第 3 次原样通过；4887 文案也未改、重提即过。
#   → 这条打回先"原样重提"，不要为了它大改文案（改多了还会掉进 AI 化打分）。
# - G6「理由与轨迹对应不上」是**证据判断**：5013 每条拒绝都点名轨迹里的具体位置
#   （第 #16 步 Exit code 1、之后又改了 6 次），同一文案连提 4 次全挂，改写才过。
#   → 这条必须改文案，重提没有意义。
COVERAGE_REJECT_MARK = "过程与产物未同时覆盖"
# 平台写这条时两种措辞都用过："理由与轨迹对应不上：…" 与 "这条与轨迹对不上：…"
TRAJECTORY_REJECT_MARKS = ("轨迹对应不上", "与轨迹对不上", "和轨迹对不上")
COVERAGE_REJECT_LIMIT = 1        # 同一条文案被这条规则拒到第 2 次，才要求改写
REWRITE_REASON = "同一条文案已经被这条规则拒过多次，改写才有用"


def reject_logs(record: dict | None, detail: dict | None = None) -> list[dict]:
    """平台把每次质检结论都记在 review_logs 里（QC_REJECT 才是打回）。"""
    source = detail if (detail or {}).get("review_logs") else (record or {})
    logs = (source or {}).get("review_logs") or []
    return [log for log in logs if str((log or {}).get("action") or "") == "QC_REJECT"]


def reject_count(record: dict | None, detail: dict | None, marks) -> int:
    """按打回原话里的关键片段数次数；marks 可以是单个片段或一组。"""
    wanted = (marks,) if isinstance(marks, str) else tuple(marks)
    return sum(1 for log in reject_logs(record, detail)
               if any(mark in str(log.get("comment") or "") for mark in wanted))


def repair_route(record: dict | None, detail: dict | None = None) -> dict:
    """这条记录该怎么返修：改写文案，还是原样重提一次就够。"""
    coverage = reject_count(record, detail, COVERAGE_REJECT_MARK)
    trajectory = reject_count(record, detail, TRAJECTORY_REJECT_MARKS)
    if trajectory:
        return {"方式": "改写",
                "原因": f"平台按「理由与轨迹对不上」拒过 {trajectory} 次，每次都点名轨迹里的"
                        "具体位置（实测 cc-01709 #12 连提 4 次全挂），重提没用",
                "怎么写": "按平台原话里的轨迹位置逐条核对，改成与轨迹一致的写法"}
    codes = set(rule_codes(record or {})) | set(rule_codes(detail or {}))
    if "G12" in codes:
        return {"方式": "改写",
                "原因": "平台按 G12 判交付完整性描述重复；原样重提不会改变与已有数据的相似度",
                "怎么写": "按 gsb_integrity.py 的同批或近似题查重结果，重写被点名的 A/B "
                          "完整性描述，只写这条自己的用户结果、边界和实测值"}
    if coverage >= COVERAGE_REJECT_LIMIT + 1:
        return {"方式": "改写",
                "原因": f"同一条文案被「过程与产物未同时覆盖」拒过 {coverage} 次，"
                        f"{REWRITE_REASON}",
                "怎么写": "按 gsb_reason.py brief 的「过程素材」补一句当时撞了什么、后来怎么过，"
                          "并让一侧有一处「这么做的后果」"}
    if coverage or "G5" in set(rule_codes(record or {})):
        return {"方式": "原样重提",
                "原因": "这条是覆盖度模型判的，同一条文案会被翻转（实测 4881 原样拒两次后通过、"
                        "4887 原样重提即过），先原样重提一次"}
    return {"方式": "按表行重提", "原因": "其余可返修规则按结果表当前文案重提"}


def failing_checks(api: Api, record_id: int, *, limit: int = 8) -> list[dict]:
    """平台详情里没过的那几条检查：核查报告要给出"到底哪一条不符"。"""
    status, detail = api.request("GET", f"{COLLECTION_PATH}/{record_id}")
    if status != 200:
        return []
    return failing_checks_in(detail, limit=limit)


def record_detail(api: Api, record_id: int) -> dict:
    """读平台一条记录的详情（核查报告要拿 review_logs 判返修方式）。"""
    status, detail = api.request("GET", f"{COLLECTION_PATH}/{record_id}")
    return detail if status == 200 and isinstance(detail, dict) else {}


def failing_checks_in(detail: dict, *, limit: int = 8) -> list[dict]:
    checks = (detail or {}).get("qc_checks") or []
    out = []
    for check in checks:
        if check.get("passed") or str(check.get("conclusion") or "").upper() in ("", "PASS"):
            continue
        out.append({"检查": check.get("check_name") or check.get("check_key"),
                    "侧": check.get("side_label") or check.get("side") or "",
                    "结论": check.get("conclusion"),
                    "说明": check.get("summary") or check.get("detail") or ""})
    if len(out) > limit:
        out = out[:limit] + [{"检查": f"…还有 {len(out) - limit} 条", "侧": "", "结论": "", "说明": ""}]
    return out


def audit_report(by_key: dict, rows: list[dict], *, write_status: bool = False,
                 parent: Path | None = None, api: Api | None = None) -> dict:
    """统一核查这一批：按平台结论把每条归类，附规则码与平台小结。

    本地标了「废弃」的记录不参与返修，但照样列出来（平台上可能还挂着待返修），
    这样核对时不会以为整批都干净。没过质检的记录再读一次详情，把不符的具体检查项
    列出来（平台是按这些分项判的，光看一个规则码不知道要改哪）。
    """
    items = []
    for row in rows:
        key = (str(row.get("A-SessionID") or ""), str(row.get("B-SessionID") or ""))
        record = by_key.get(key)
        discarded = is_discarded(row)
        item = {"编号": row.get("编号"), "folder": str(row.get("子文件夹名称") or ""),
                "分类": "本地废弃" if discarded else record_category(record)}
        if record:
            item.update({
                "id": record.get("id"), "平台状态": record.get("status_label") or record.get("status"),
                "规则": "、".join(rule_codes(record)) or "无",
                "规则说明": record.get("qc_hit_rule_label") or "",
                "质检小结": record.get("qc_summary") or "",
                "需人工复核": bool(record.get("qc_needs_review")),
                "git 核验": record.get("git_check_state") or "",
                "版本": record.get("current_version"),
            })
            if write_status and parent is not None and not discarded:
                set_status(parent, row.get("编号"), status_text(record))
            if api is not None and item["分类"] in ("可返修", "不可返修", "本地废弃"):
                detail = record_detail(api, record["id"])
                item["不符项"] = failing_checks_in(detail)
                if item["分类"] == "可返修":
                    # 返修前先说清这条该怎么返修：改文案还是原样重提（口径见 repair_route）
                    item["返修方式"] = repair_route(record, detail)
        if discarded:
            item["废弃原因"] = str(row.get("数据状态") or "")
        items.append(item)
    groups = {name: [item for item in items if item["分类"] == name]
              for name in ("通过", "可返修", "不可返修", "未出结论", "本地废弃", "还没提交")}
    return {"合计": len(items), "分类计数": {k: len(v) for k, v in groups.items() if v},
            "明细": items, "分类": groups}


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

def do_login() -> tuple[Api, int, dict, dict]:
    """登录并存会话。POST 只在网络层失败时重试，不重复建单。"""
    cred = load_credentials()
    api = Api(cred["base_url"], http.cookiejar.CookieJar())
    status, payload = api.request("POST", "/auth/login", json_body={
        "username": cred["username"], "password": cred["password"],
    }, tries=5)
    return api, status, payload, cred


def cmd_login(args) -> None:
    api, status, payload, cred = do_login()
    if status != 200:
        raise GsbSubmitError(f"登录失败: HTTP {status} {field_errors(payload)}")
    require_expected_user(payload, cred["username"], "登录")
    save_session(api.jar, cred["username"])
    C.print_json({"ok": True, "base_url": api.base_url, "user": payload.get("user", {}).get("username"),
                  "role": payload.get("user", {}).get("role"),
                  "session_file": str(session_path(cred["username"]))})


def cmd_accounts(args) -> None:
    if getattr(args, "use", ""):
        cred = switch_account(args.use)
    else:
        cred = load_credentials()
    C.print_json({
        "active": cred["username"],
        "base_url": cred["base_url"],
        "accounts": saved_account_names(),
        "credential_file": str(CRED_FILE),
        "accounts_file": str(ACCOUNTS_FILE),
        "session_dir": str(SESSION_DIR),
        "active_session_file": str(session_path(cred["username"])),
    })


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


def cmd_dedup_index(args) -> None:
    api, _ = connect()
    account = active_account_name()
    items, meta = refresh_platform_text_index(api, account, force=args.refresh)
    C.print_json({
        "account": account,
        "index": meta,
        "sample": [{"id": item.get("id"), "repo_id": item.get("repo_id"),
                    "status": item.get("status")} for item in items[:10]],
    })


def select_rows(parent: Path, args) -> list[dict]:
    numbers = C.parse_range(args.range) if args.range else None
    rows = R.load_rows(parent)
    if numbers:
        rows = rows_for(parent, numbers)
    return rows


DEADLINE_BUFFER_MINUTES = 15   # 离截止只剩这么久的记录：赶得上，但要报出来催


def deadline_info(parent: Path, row: dict, *, urgent_seconds: int | None = None) -> dict:
    """这条记录的产出时间与提交截止（平台 G15）。"""
    folder = str(row.get("子文件夹名称") or "")
    if not folder:
        return {"产出时间": "", "提交截止": "", "剩余秒": None, "状态": "unknown"}
    kwargs = {} if urgent_seconds is None else {"urgent_seconds": urgent_seconds}
    return C.deadline_for_task(parent, folder, **kwargs)


def deadline_problems(parent: Path, row: dict, args) -> tuple[list[str], dict]:
    """提交时效闸门：超时的拦住不提交（提交必废），临期的报出来但不拦。

    平台口径（2026-10-01 实测）：产出时间取 A / B 两侧轨迹较晚的收尾时间，产出在
    20:00 前当天 20:00 前必须提交、20:00 起顺延次日 14:00，超时直接废弃（G15）。
    超时的那条提交上去只会进平台查重库、连坐后面的重跑，所以默认直接拦下。
    """
    buffer_seconds = max(0, int(getattr(args, "deadline_buffer_minutes",
                                        DEADLINE_BUFFER_MINUTES) or 0)) * 60
    info = deadline_info(parent, row, urgent_seconds=buffer_seconds or 900)
    problems: list[str] = []
    if info["状态"] == "missed" and not bool(getattr(args, "allow_late_submit", False)):
        problems.append(
            f"已超提交截止（平台 G15）：产出 {info['产出时间']}，截止 {info['提交截止']}，"
            f"现在提交会被判废弃；标废弃重跑，别浪费这一单")
    return problems, info


def same_batch_gate(parent: Path, rows: list[dict]) -> tuple[list[str], list[str]]:
    """提交前的批级 Same 闸门：和 gsb_reason.py check / gsb_result.py validate 同一套口径。

    单条闸门（四角度核查 + 独立复核）在 validate_row 里逐条拦；这里补的是整批占比：
    Same 超过一半直接拦（这一批先别提，回去按四个角度复核改判），三到五成给提示。
    """
    items = [{"folder": str(row.get("子文件夹名称", "")),
              "理由": str(row.get("GSB 理由", "")),
              "verdict": str(row.get("GSB 结论", "")),
              "group": C.project_group(parent)}
             for row in rows if not is_discarded(row)]
    return G.same_ratio_problems(items), G.same_ratio_warnings(items)


def cmd_preview(args) -> None:
    parent = Path(args.parent).expanduser().resolve()
    api, _ = connect()
    schema = form_schema(api)
    fields = schema.get("fields", [])
    existing = platform_records(api)
    keys = {record_key(r) for r in existing if any(record_key(r))}
    platform_index: list[dict] = []
    platform_index_meta: dict = {"cache": "skipped", "records": 0}
    if not getattr(args, "skip_platform_dedup", False):
        platform_index, platform_index_meta = refresh_platform_text_index(
            api, active_account_name())
    rows = select_rows(parent, args)
    batch_same, batch_same_warnings = same_batch_gate(parent, rows)
    report = []
    for row in rows:
        number = row.get("编号")
        if is_discarded(row):
            report.append({"编号": number, "跳过": "数据状态是废弃"})
            continue
        data, problems, uploads = build_payload(row, fields)
        record_problems = R.validate_row(parent, row, require_review=not getattr(args, "skip_review", False))
        deadline_issues, deadline = deadline_problems(parent, row, args)
        record_problems.extend(deadline_issues)
        if batch_same and str(row.get("GSB 结论", "")) == "Same":
            record_problems.extend(batch_same)
        if local_status(row):
            record_problems.append(f"本地已记提交状态: {local_status(row)}")
        if (data.get("a_session_id"), data.get("b_session_id")) in keys:
            record_problems.append("平台上已有同 Session 的记录")
        record_problems.extend(platform_similarity_problems(row, platform_index))
        # 题面改不了（要与轨迹逐字一致），只在报告里预警、不拦提交。
        prompt_warnings = platform_prompt_similarity_warnings(row, platform_index)
        report.append({
            "编号": number,
            "子文件夹名称": row.get("子文件夹名称"),
            "will_submit": not (problems or record_problems),
            "组装问题": problems,
            "本地问题": record_problems,
            "平台查重预警": prompt_warnings,
            "产出时间": deadline["产出时间"],
            "提交截止": deadline["提交截止"],
            "剩余": C.humanize_seconds(deadline["剩余秒"]),
            "时效": deadline["状态"],
            "上传清单": [{"field_key": u["field_key"], "kind": u["kind"], "file": str(u["path"]),
                          "size_mb": round(u["path"].stat().st_size / 1048576, 2)} for u in uploads],
            "payload_preview": {k: (f"<{len(v)} 字节>" if isinstance(v, str) and len(v) > 120 else v) for k, v in data.items()},
        })
    C.print_json({"parent": str(parent), "execute": bool(args.execute),
                  "schema_fingerprint": schema.get("fingerprint"),
                  "platform_records": len(existing),
                  "platform_index": platform_index_meta,
                  "批级问题": batch_same, "批级提示": batch_same_warnings,
                  "rows": report})


def create_record(api: Api, body: dict, *, tries: int = 3) -> tuple[int, dict]:
    """建单：POST 不自动重试，只有平台明确回 429（限流）才退避重投。

    同一份 body 重投是安全的：回 429 表示这一单没建上，重投不会产生重复记录。
    """
    status, payload = 599, {"detail": "network"}
    for attempt in range(1, tries + 1):
        status, payload = api.request("POST", COLLECTION_PATH, json_body=body)
        if status != 429 or attempt == tries:
            return status, payload
        time.sleep(RATE_LIMIT_BACKOFF[min(attempt - 1, len(RATE_LIMIT_BACKOFF) - 1)])
    return status, payload


def submit_one(api: Api, parent: Path, row: dict, fields: list[dict], fingerprint: str,
               *, execute: bool, poll: bool = False, poll_timeout: float = SETTLE_TIMEOUT,
               require_review: bool = True,
               deadline_buffer_minutes: int = DEADLINE_BUFFER_MINUTES,
               allow_late_submit: bool = False) -> dict:
    number = row.get("编号")
    data, problems, uploads = build_payload(row, fields)
    problems.extend(R.validate_row(parent, row, require_review=require_review))
    # 建单前再核一次时效：队列排队期间截止可能已经过了，超时的那条提上去就是废数据
    deadline_issues, deadline = deadline_problems(
        parent, row, types.SimpleNamespace(
            deadline_buffer_minutes=deadline_buffer_minutes,
            allow_late_submit=allow_late_submit))
    problems.extend(deadline_issues)
    if problems:
        return {"编号": number, "ok": False, "stage": "local-check", "problems": problems,
                "产出时间": deadline["产出时间"], "提交截止": deadline["提交截止"]}
    if local_status(row):
        return {"编号": number, "ok": True, "skipped": f"本地已记提交状态 {local_status(row)}"}

    entry = {"编号": number, "子文件夹名称": row.get("子文件夹名称"),
             "uploads": [f"{u['kind']}:{u['path'].name}" for u in uploads]}
    if not execute:
        return {**entry, "ok": True, "dry_run": True, "payload": data}

    retried: list[dict] = []
    for item in uploads:
        status, payload, tries = upload_file(api, item)
        if tries > 1:
            retried.append({"上传": f"{item['kind']}:{item['path'].name}", "重传次数": tries - 1})
        if status != 200:
            append_journal(parent, {**entry, "stage": "upload", "status": status,
                                    "重传": retried, "detail": field_errors(payload)})
            return {**entry, "ok": False, "stage": "upload", "status": status, "重传": retried,
                    "detail": field_errors(payload)}
        apply_upload(data, item, payload)
    if retried:
        entry["上传重传"] = retried
        print(json.dumps({"编号": number, "上传重传": retried}, ensure_ascii=False), flush=True)
    status, payload = create_record(api, {"data": data, "schema_fingerprint": fingerprint})
    if status not in (200, 201):
        append_journal(parent, {**entry, "stage": "create", "status": status, "detail": field_errors(payload)})
        return {**entry, "ok": False, "stage": "create", "status": status, "detail": field_errors(payload)}
    record_id = payload.get("id")
    set_status(parent, number, f"已提交 #{record_id}（{payload.get('status_label') or '已提交'}）")
    result = {**entry, "ok": True, "id": record_id, "status": payload.get("status"),
              "message": payload.get("message")}
    if poll and record_id:
        detail = poll_detail(api, record_id, timeout=poll_timeout)
        result["final_status"] = detail.get("status")
        result["final_status_label"] = detail.get("status_label")
        set_status(parent, number, status_text(detail))
    append_journal(parent, {**entry, "stage": "create", "id": record_id,
                            "status": payload.get("status"), "final_status": result.get("final_status")})
    return result


def settle_submissions(api: Api, parent: Path, submitted: list[dict], *,
                       timeout: float = SETTLE_TIMEOUT, interval: float = SETTLE_INTERVAL) -> list[dict]:
    """整批提交完再统一等质检结论：轮询到全部终态或超时，顺手回写本地 提交状态。

    这一步在提交节拍之外，读详情抖动只是这一轮跳过，不把整批带崩，
    最后没出结论的按「还没出结论」收口，交给 sync-status 再补。
    """
    pending = {item["id"]: item for item in submitted if item.get("id")}
    settled: list[dict] = []
    deadline = time.time() + max(float(timeout or 0), 0)

    def poll_once() -> None:
        for record_id in list(pending):
            status, payload = api.request("GET", f"{COLLECTION_PATH}/{record_id}")
            if status != 200:
                continue
            if payload.get("status") in TERMINAL_STATUSES:
                item = pending.pop(record_id)
                set_status(parent, item["编号"], status_text({**payload, "id": record_id}))
                settled.append({"编号": item["编号"], "id": record_id,
                                "status": payload.get("status"),
                                "status_label": payload.get("status_label")})

    while pending:
        poll_once()
        if not pending or time.time() >= deadline:
            break
        time.sleep(interval)
    # 还没出结论的多等几轮：平台那边 AI 打分偶尔会漏一轮（实测出现过"模型返回的维度结构
    # 不完整"）。timeout=0 表示调用方明确不想等，比如 drain，不要再偷偷多等三分钟。
    if timeout > 0:
        for round_index in range(1, max(0, SETTLE_RETRY_ROUNDS) + 1):
            if not pending:
                break
            print(f"[submit] 还有 {len(pending)} 条没出结论，{int(SETTLE_RETRY_INTERVAL)} 秒后"
                  f"再收一轮（{round_index}/{SETTLE_RETRY_ROUNDS}）", flush=True)
            time.sleep(SETTLE_RETRY_INTERVAL)
            poll_once()
    settled.extend({"编号": item["编号"], "id": item["id"], "status": "NOT_SETTLED",
                    "status_label": "质检还没出结论"} for item in pending.values())
    return settled


def qc_followup(api: Api, submitted: list[dict], *, timeout: float = QC_FOLLOWUP_TIMEOUT,
                interval: float = QC_FOLLOWUP_INTERVAL, first_batch: bool = False,
                mode: str = "strict") -> dict:
    """批量提交中的质检止损：按已建单记录核查打回比例。

    平台质检有延迟，所以这里只按“已经明确打回的条数”判断，不把未出结论算作通过；
    一旦打回数超过本次检查批次的 50%，立即返回 stop=true。
    """
    mode = mode if mode in SUBMIT_MODES else "strict"
    expected = len(submitted)
    deadline = time.time() + max(float(timeout or 0), 0)
    latest: dict[int, dict] = {}
    if mode in ("drain", "guarded"):
        records = {int(record["id"]): record for record in platform_records(api)
                   if str(record.get("id", "")).isdigit()}
        latest = {item["id"]: records.get(int(item["id"]), {})
                  for item in submitted if item.get("id")}
        rejected = sum(1 for record in latest.values()
                       if str(record.get("status") or "").upper()
                       in FIXABLE_STATUSES | DISCARDED_STATUSES)
        passed = sum(1 for record in latest.values()
                     if str(record.get("status") or "").upper() in PASSED_STATUSES)
        settled = rejected + passed
        rate = rejected / expected if expected else 0.0
        if (mode == "guarded"
                and settled >= QC_GUARD_MIN_SETTLED
                and rate > QC_GUARD_REJECT_LIMIT):
            return {
                "检查条数": expected, "已出结论": settled, "通过": passed, "打回": rejected,
                "打回比例": rate, "停止": True,
                "警告": (f"guarded 模式：已有 {settled} 条终态，明确打回 {rejected} 条"
                         f"（{rate:.0%}），超过 {QC_GUARD_REJECT_LIMIT:.0%}，停止继续建单。"),
            }
        return {
            "检查条数": expected, "已出结论": settled, "通过": passed, "打回": rejected,
            "打回比例": rate, "停止": False,
            "说明": f"{mode} 模式不等待质检结论；已出终态 {settled} 条，"
                    f"待质检 {expected - settled} 条由 watch/audit 异步跟进",
        }
    while True:
        records = {int(record["id"]): record for record in platform_records(api)
                   if str(record.get("id", "")).isdigit()}
        latest = {item["id"]: records.get(int(item["id"]), {}) for item in submitted if item.get("id")}
        rejected = sum(1 for record in latest.values()
                       if str(record.get("status") or "").upper() in FIXABLE_STATUSES | DISCARDED_STATUSES)
        passed = sum(1 for record in latest.values()
                     if str(record.get("status") or "").upper() in PASSED_STATUSES)
        settled = rejected + passed
        rate = rejected / expected if expected else 0.0
        blocked = (
            rejected > QC_FIRST_REJECT_LIMIT
            if first_batch
            else rejected > expected * QC_REJECT_LIMIT
        )
        if blocked:
            limit_text = (
                f"超过首批上限 {QC_FIRST_REJECT_LIMIT} 条"
                if first_batch else f"超过 {QC_REJECT_LIMIT:.0%}"
            )
            return {
                "检查条数": expected, "已出结论": settled, "通过": passed, "打回": rejected,
                "打回比例": rate, "停止": True,
                "警告": (f"批量提交质检预警：本次已检查 {expected} 条，明确打回 {rejected} 条"
                         f"（{rate:.0%}），{limit_text}。已立即停止继续提交，"
                         "请先整改并返修已有记录。"),
            }
        if settled >= expected:
            return {
                "检查条数": expected, "已出结论": settled, "通过": passed, "打回": rejected,
                "打回比例": rate, "停止": False, "说明": "本批质检均已出结论，未超过打回阈值",
            }
        if time.time() >= deadline:
            if first_batch:
                return {
                    "检查条数": expected, "已出结论": settled, "通过": passed, "打回": rejected,
                    "打回比例": rate, "停止": True,
                    "警告": (f"首批 {expected} 条在 {int(timeout)} 秒内只出结论 {settled} 条，"
                             "无法确认打回率。为避免继续生成大批问题数据，已停止提交，"
                             "请等结论出来后先核查再继续。"),
                }
            return {
                "检查条数": expected, "已出结论": settled, "通过": passed, "打回": rejected,
                "打回比例": rate, "停止": False,
                "说明": f"跟进 {int(timeout)} 秒后已出结论 {settled} 条，未超过打回阈值",
            }
        time.sleep(max(float(interval or 0), 0))


def run_submit_queue(api: Api, parent: Path, fields: list[dict], fingerprint: str,
                     queue: list[dict], args, results: list[dict],
                     *, account: str = "",
                     queue_state: dict | None = None) -> tuple[list[dict], str, dict | None]:
    """首条探路 + 账号级 QC 背压调度，达到 10 条后分批跟进质检。

    首条建单成功就说明链路是通的；在途质检接近上限或滚动时间窗配额用完时，
    暂停建单等待平台消化。每累计 10 条检查一次平台打回率，超过 50% 立刻停下并告警；
    首条失败（上传或建单）直接停下报用户，不再往下拿记录试。
    """
    if not queue:
        return [], "", None
    require_review = not getattr(args, "skip_review", False)
    deadline_kwargs = {
        "deadline_buffer_minutes": max(0, int(getattr(
            args, "deadline_buffer_minutes", DEADLINE_BUFFER_MINUTES) or 0)),
        "allow_late_submit": bool(getattr(args, "allow_late_submit", False)),
    }
    if not args.execute:
        for row in queue:
            result = submit_one(api, parent, row, fields, fingerprint, execute=False,
                                require_review=require_review, **deadline_kwargs)
            results.append(result)
            print(json.dumps(result, ensure_ascii=False), flush=True)
        return [], "", None

    interval = max(float(getattr(args, "interval", SUBMIT_INTERVAL) or 0), 0)
    mode = submit_mode(args)
    scheduler = bool(args.execute) and not bool(getattr(args, "legacy_fast_submit", False))
    state = queue_state if queue_state is not None else (
        load_queue_state(account) if account else {"records": {}})
    set_qc_limits(state, args)
    # --poll 退回旧口径：每条建单后等质检出结论再提下一条
    per_row_poll = bool(getattr(args, "poll", False)) and not getattr(args, "no_poll", False)
    poll_timeout = float(getattr(args, "poll_timeout", SETTLE_TIMEOUT) or SETTLE_TIMEOUT)
    submitted: list[dict] = []
    if scheduler:
        capacity = wait_for_qc_capacity(api, account, state, args, phase="probe", mode=mode)
        if capacity.get("stop"):
            return [], capacity.get("message") or "QC 调度发现平台阻塞，停止提交", {
                "停止": True, "QC调度": capacity}
    probe = submit_one(api, parent, queue[0], fields, fingerprint, execute=True,
                       poll=per_row_poll, poll_timeout=poll_timeout,
                       require_review=require_review, **deadline_kwargs)
    # 599 是传输层抖动，不是平台拒绝：重试几次再决定要不要停批
    transport_retries = 0
    while (not probe.get("ok") and probe.get("status") == 599
           and transport_retries < PROBE_TRANSPORT_TRIES):
        transport_retries += 1
        wait = PROBE_TRANSPORT_BACKOFF[min(transport_retries - 1, len(PROBE_TRANSPORT_BACKOFF) - 1)]
        print(f"[submit] 探路撞上传输抖动（status 599），{wait} 秒后重试第 "
              f"{transport_retries}/{PROBE_TRANSPORT_TRIES} 次", flush=True)
        time.sleep(wait)
        probe = submit_one(api, parent, queue[0], fields, fingerprint, execute=True,
                           poll=per_row_poll, poll_timeout=poll_timeout,
                           require_review=require_review, **deadline_kwargs)
    if transport_retries:
        probe["transport_retries"] = transport_retries
    probe["probe"] = True
    results.append(probe)
    print(json.dumps(probe, ensure_ascii=False), flush=True)
    if not probe.get("ok"):
        return [], (f"首条探路失败（stage={probe.get('stage')}"
                    f"{'，传输抖动重试 ' + str(transport_retries) + ' 次仍失败' if transport_retries else ''}），"
                    "已停下，后面的记录一条都没提"), None
    submitted.append(probe)
    if scheduler and probe.get("id") and not per_row_poll:
        probe_wait = wait_for_probe(api, account, state, args, int(probe["id"]), mode=mode)
        if probe_wait.get("stop"):
            return submitted, probe_wait.get("message") or "探路记录未通过质检，停止提交", {
                "停止": True, "QC调度": probe_wait}
    last_create = time.monotonic()
    failures = 0
    next_qc_check = QC_FOLLOWUP_MIN
    for row in queue[1:]:
        if scheduler:
            capacity = wait_for_qc_capacity(api, account, state, args,
                                            phase="submit", mode=mode)
            if capacity.get("stop"):
                return submitted, capacity.get("message") or "QC 调度发现平台阻塞，停止提交", {
                    "停止": True, "QC调度": capacity}
        wait = interval - (time.monotonic() - last_create)
        if wait > 0:
            time.sleep(wait)
        result = submit_one(api, parent, row, fields, fingerprint, execute=True,
                            poll=per_row_poll, poll_timeout=poll_timeout,
                            require_review=require_review, **deadline_kwargs)
        last_create = time.monotonic()
        results.append(result)
        print(json.dumps(result, ensure_ascii=False), flush=True)
        if result.get("ok"):
            submitted.append(result)
            failures = 0
            if len(submitted) >= next_qc_check:
                warning = qc_followup(api, submitted,
                                      first_batch=len(submitted) == QC_FIRST_BATCH,
                                      mode=mode)
                print(json.dumps({"质检跟进": warning}, ensure_ascii=False), flush=True)
                if warning.get("停止"):
                    return submitted, warning["警告"], warning
                next_qc_check += QC_FOLLOWUP_EVERY
            continue
        failures += 1
        if failures >= PROBE_FAILURES:
            return submitted, f"连续 {failures} 条没建上，已停下报用户", None
    return submitted, "", None


def repair_rounds(api: Api, parent: Path, fields: list[dict], fingerprint: str,
                  rows: list[dict], report: dict, args, *, account: str = "",
                  queue_state: dict | None = None) -> tuple[list[dict], list[dict]]:
    """统一处理返修：可返修的走一遍 fix，返修完再核查一遍，还打回就再来一轮。

    不可返修的（规则 A / C / P1 / P3 / T2 / T3、已废弃）不试 fix，原样留给人处理；
    判废弃的是终态，不换题、不重新出提示词、不重跑模型。
    """
    rounds = max(0, int(getattr(args, "repair_rounds", 1) or 0))
    per_row_poll = bool(getattr(args, "poll", False)) and not getattr(args, "no_poll", False)
    skip_settle = (getattr(args, "no_settle", False) or getattr(args, "no_poll", False)
                   or per_row_poll)
    # 返修后等不等新结论：跟整批收口同一套开关，逐条等过的用 --poll-timeout
    poll_timeout = float(getattr(args, "poll_timeout", SETTLE_TIMEOUT) or 0) if per_row_poll \
        else (0.0 if skip_settle else float(getattr(args, "settle_timeout", SETTLE_TIMEOUT) or 0))
    require_review = not getattr(args, "skip_review", False)
    outcomes: list[dict] = []
    history: list[dict] = []
    scheduler = bool(args.execute) and not bool(getattr(args, "legacy_fast_submit", False))
    mode = submit_mode(args)
    state = queue_state if queue_state is not None else (
        load_queue_state(account) if account else {"records": {}})
    set_qc_limits(state, args)
    for round_no in range(1, rounds + 1):
        queue = report["分类"]["可返修"]
        if not queue:
            break
        numbers = {item["编号"] for item in queue}
        by_key = {record_key(r): r for r in platform_records(api) if any(record_key(r))}
        print(json.dumps({"返修轮次": round_no, "返修编号": sorted(numbers)}, ensure_ascii=False),
              flush=True)
        blocked = False
        for row in rows:
            if row.get("编号") not in numbers:
                continue
            if scheduler:
                capacity = wait_for_qc_capacity(api, account, state, args,
                                                phase="repair", mode=mode)
                if capacity.get("stop"):
                    outcomes.append({"编号": row.get("编号"), "ok": False,
                                     "stage": "qc-backpressure",
                                     "返修方式": {"方式": "暂停",
                                                  "原因": capacity.get("message", "")},
                                     "轮次": round_no})
                    blocked = True
                    break
            key = (str(row.get("A-SessionID") or ""), str(row.get("B-SessionID") or ""))
            outcome = fix_one(api, parent, row, fields, fingerprint, execute=True,
                              poll_timeout=poll_timeout, require_review=require_review,
                              reupload=getattr(args, "reupload", False),
                              record=by_key.get(key))
            outcome["轮次"] = round_no
            outcomes.append(outcome)
            print(json.dumps(outcome, ensure_ascii=False), flush=True)
        if blocked:
            break
        # 返修是写操作，一轮整批走完再核查，不在两轮中间穿插
        by_key = {record_key(r): r for r in platform_records(api) if any(record_key(r))}
        report = audit_report(by_key, rows, write_status=True, parent=parent, api=api)
        history.append({"轮次": round_no, "分类计数": report["分类计数"]})
    return outcomes, history


def settle_and_report(api: Api, parent: Path, fields: list[dict], fingerprint: str,
                      queue: list[dict], submitted: list[dict], args, *,
                      rows: list[dict] | None = None, account: str = "",
                      queue_state: dict | None = None) -> dict:
    """整批提交完的统一收口：等结论 → 统一核查 → 统一处理返修 → 再核查。

    核查范围是这一批的全部记录（`rows`），不只是这次刚建的单：结论晚到的、
    之前提过没管的老记录一起看，才不会漏掉要返修的那几条。
    """
    rows = list(rows if rows is not None else queue)
    empty = {"rows": [], "repair_queue": [], "repair_results": [], "repair_command": "",
             "核查": {"合计": 0, "分类计数": {}, "明细": [], "分类": {}}, "返修轮次": [],
             "需要人工处理": [], "本地废弃": []}
    if not args.execute or not (submitted or rows):
        return empty
    fresh = [r for r in submitted if r.get("id")]
    per_row_poll = bool(getattr(args, "poll", False)) and not getattr(args, "no_poll", False)
    skip_settle = (getattr(args, "no_settle", False) or getattr(args, "no_poll", False)
                   or per_row_poll)  # 逐条等过了就不用再整批等一遍
    timeout = 0.0 if skip_settle else float(getattr(args, "settle_timeout", SETTLE_TIMEOUT) or 0)
    if fresh:
        if per_row_poll:
            # 旧口径：结论在每条提完之后就拿到了，直接收编，不再多读一轮详情
            settled = [{"编号": r.get("编号"), "id": r.get("id"), "status": r.get("final_status"),
                        "status_label": r.get("final_status_label")} for r in fresh]
        else:
            settled = settle_submissions(
                api, parent, fresh, timeout=timeout,
                interval=float(getattr(args, "settle_interval", SETTLE_INTERVAL) or SETTLE_INTERVAL))
    else:
        settled = []
    # 统一核查：按平台结论把这一批归到 通过 / 可返修 / 不可返修 / 未出结论
    by_key = {record_key(r): r for r in platform_records(api) if any(record_key(r))}
    report = audit_report(by_key, rows, write_status=True, parent=parent, api=api)
    outcomes, history = [], []
    if not getattr(args, "no_repair", False):
        outcomes, history = repair_rounds(
            api, parent, fields, fingerprint, rows, report, args,
            account=account, queue_state=queue_state)
        if outcomes:
            by_key = {record_key(r): r for r in platform_records(api) if any(record_key(r))}
            report = audit_report(by_key, rows, write_status=True, parent=parent, api=api)
    repair_numbers = [item["编号"] for item in report["分类"]["可返修"]]
    command = ""
    if repair_numbers:
        command = (f"python3 scripts/gsb_submit.py fix --parent {parent} "
                   f"--range {','.join(str(n) for n in repair_numbers)} --execute --confirm FIX")
    return {"rows": settled,
            "repair_queue": [{"编号": item["编号"], "平台状态": item.get("平台状态"),
                              "规则": item.get("规则"), "规则说明": item.get("规则说明")}
                             for item in report["分类"]["可返修"]],
            "repair_results": outcomes, "repair_command": command,
            "核查": {"合计": report["合计"], "分类计数": report["分类计数"],
                     "明细": report["明细"]},
            "需要人工处理": report["分类"]["不可返修"] + report["分类"]["未出结论"],
            "本地废弃": report["分类"]["本地废弃"],
            "返修轮次": history}


def _cmd_submit(args, account: str) -> None:
    parent = Path(args.parent).expanduser().resolve()
    mode = submit_mode(args)
    if mode in ("drain", "guarded"):
        # 这两个模式先完成建单；质检由 watch / sync-status / audit 异步跟进。
        args.no_settle = True
        args.no_repair = True
    queue_state = load_queue_state(account) if account else {"records": {}}
    set_qc_limits(queue_state, args)
    api, _ = connect()
    schema = form_schema(api)
    fields = schema.get("fields", [])
    fingerprint = schema.get("fingerprint")
    # 要往平台写就先停掉这一批的预览服务（页面上是旧快照，留着既占端口又误导）
    preview_stop = stop_preview_before_submit(parent, keep=getattr(args, "keep_preview", False)) \
        if args.execute else {"stopped": False, "note": "dry-run 不停预览服务"}
    rows = select_rows(parent, args)
    batch_same, batch_same_warnings = same_batch_gate(parent, rows)
    if batch_same:
        # 整批 Same 偏多时先别提：回去按四个角度复核，有可证差异就改判再提交
        C.print_json({"parent": str(parent), "execute": bool(args.execute),
                      "ok": False, "预览服务": preview_stop,
                      "批级问题": batch_same, "批级提示": batch_same_warnings,
                      "提示": "Same 只做兜底，先把上面这些记录按四个角度复核（或 confirm-same 人工放行）再提交",
                      "will_submit": [], "skipped": [], "failed": []})
        return
    if args.execute:
        ensure_status_column(parent)
        existing = platform_records(api)
        keys = {record_key(r) for r in existing if any(record_key(r))}
    else:
        existing, keys = [], set()
    platform_index: list[dict] = []
    platform_index_meta: dict = {"cache": "skipped", "records": 0}
    if not getattr(args, "skip_platform_dedup", False):
        platform_index, platform_index_meta = refresh_platform_text_index(api, account)

    # 默认不等质检：先探路，再按节拍一条接一条往下提，整批提完才统一看结论。
    # 只有显式 --poll 才退回"提一条等一条"的旧口径。
    results: list[dict] = []
    queue: list[dict] = []
    for row in rows:
        if is_discarded(row):
            results.append({"编号": row.get("编号"), "ok": True, "skipped": "数据状态是废弃，永不提交"})
            continue
        data, payload_problems, _ = build_payload(row, fields)
        # 提交前再过一遍本地闸门：风格、事实卡过期、与证据核对、数字出处
        gate_problems = (
            R.validate_row(parent, row)
            + payload_problems
            + platform_similarity_problems(row, platform_index)
        )
        # 题面不能改（G4 要求与轨迹逐字一致）：命中规则 A 的风险只预警，不拦提交，
        # 提醒作者盯结果、并且下一批出题换掉这段样板句。
        for item in platform_prompt_similarity_warnings(row, platform_index):
            print(json.dumps({"编号": row.get("编号"), "平台查重预警": item},
                             ensure_ascii=False), flush=True)
        deadline_issues, deadline = deadline_problems(parent, row, args)
        if deadline["状态"] == "urgent":
            print(json.dumps({"编号": row.get("编号"),
                              "提示": f"临期：{C.humanize_seconds(deadline['剩余秒'])}后到 "
                                      f"{deadline['提交截止']}，优先建单"},
                             ensure_ascii=False), flush=True)
        gate_problems.extend(deadline_issues)
        if gate_problems:
            results.append({"编号": row.get("编号"), "ok": False,
                            "skipped": "本地闸门没过，先修再提交",
                            "产出时间": deadline["产出时间"], "提交截止": deadline["提交截止"],
                            "问题": gate_problems[:10]})
            print(json.dumps(results[-1], ensure_ascii=False), flush=True)
            continue
        if (data.get("a_session_id"), data.get("b_session_id")) in keys:
            results.append({"编号": row.get("编号"), "ok": True, "skipped": "平台上已有同 Session 的记录"})
            continue
        if local_status(row):
            # 已提交的记录冻结，不该占探路那一条
            results.append({"编号": row.get("编号"), "ok": True,
                            "skipped": f"本地已记提交状态 {local_status(row)}"})
            continue
        queue.append({**row, "_remaining": deadline["剩余秒"]})
    # 最早截止优先：探路那一条也会是队列里最急的，别让临期的记录排在后面等到过期
    queue.sort(key=lambda item: (0, item["_remaining"])
               if isinstance(item.get("_remaining"), int) else (1, 0))
    submitted, stopped, qc_warning = run_submit_queue(
        api, parent, fields, fingerprint, queue, args, results,
        account=account, queue_state=queue_state)
    # 打回率超过阈值时只报警并冻结队列，不再自动返修写入平台
    if qc_warning and qc_warning.get("停止"):
        settle = {"rows": [], "repair_queue": [], "repair_results": [], "repair_command": "",
                  "核查": {"合计": len(submitted), "分类计数": {}, "明细": []},
                  "需要人工处理": [], "本地废弃": [], "返修轮次": []}
    else:
        # 统一收口在整批提交完之后：核查整批结论，再统一处理需要返修的那几条
        settle = settle_and_report(api, parent, fields, fingerprint, queue, submitted, args,
                                   rows=rows, account=account, queue_state=queue_state)
    probe = next((r for r in results if r.get("probe")), None)
    C.print_json({"parent": str(parent), "execute": bool(args.execute),
                  "提交模式": mode,
                  "interval": getattr(args, "interval", SUBMIT_INTERVAL),
                  "预览服务": preview_stop,
                  "平台索引": platform_index_meta,
                  "will_submit": [r.get("编号") for r in results if r.get("ok") and not r.get("skipped") and not r.get("dry_run")],
                  "dry_run_rows": [r.get("编号") for r in results if r.get("dry_run")],
                  "skipped": [r for r in results if r.get("skipped")],
                  "failed": [r for r in results if not r.get("ok")],
                  "probe": {k: probe.get(k) for k in ("编号", "ok", "id", "stage")} if probe else None,
                  "stopped": stopped,
                  "质检预警": qc_warning,
                  "settle": settle["rows"],
                  "核查": settle["核查"],
                  "repair_queue": settle["repair_queue"],
                  "repair_results": settle["repair_results"],
                  "返修轮次": settle["返修轮次"],
                  "需要人工处理": settle["需要人工处理"],
                  "本地废弃": settle.get("本地废弃", []),
                  "repair_command": settle["repair_command"]})


def cmd_sync_status(args) -> None:
    parent = Path(args.parent).expanduser().resolve()
    api, _ = connect()
    records = platform_records(api)
    by_key = {record_key(r): r for r in records if any(record_key(r))}
    updates, unmatched = [], []
    rows = select_rows(parent, args)
    if args.execute:
        ensure_status_column(parent)
    for row in rows:
        key = (str(row.get("A-SessionID") or ""), str(row.get("B-SessionID") or ""))
        record = by_key.get(key)
        if not record:
            unmatched.append(row.get("编号"))
            continue
        text = status_text(record)
        if local_status(row) == text:
            continue
        if args.execute:
            set_status(parent, row.get("编号"), text)
        updates.append({"编号": row.get("编号"), "提交状态": text})
    report = audit_report(by_key, rows, write_status=False, api=api)
    C.print_json({"parent": str(parent), "execute": bool(args.execute),
                  "platform_records": len(records), "updates": updates, "not_on_platform": unmatched,
                  "核查": {"合计": report["合计"], "分类计数": report["分类计数"]},
                  "可返修": [{"编号": item["编号"], "规则": item.get("规则"),
                              "规则说明": item.get("规则说明")}
                             for item in report["分类"]["可返修"]],
                  "不可返修": report["分类"]["不可返修"],
                  "未出结论": [item["编号"] for item in report["分类"]["未出结论"]]})


def cmd_watch(args) -> None:
    """只读轮询平台状态；建单与 QC 解耦后的异步跟进入口。"""
    parent = Path(args.parent).expanduser().resolve()
    api, _ = connect()
    rows = select_rows(parent, args)
    deadline = time.time() + max(float(args.timeout or 0), 0.0)
    sweeps: list[dict] = []
    while True:
        records = platform_records(api)
        by_key = {record_key(record): record for record in records if any(record_key(record))}
        counts: dict[str, int] = {}
        active: list[dict] = []
        updates: list[dict] = []
        if args.execute:
            ensure_status_column(parent)
        for row in rows:
            key = (str(row.get("A-SessionID") or ""), str(row.get("B-SessionID") or ""))
            record = by_key.get(key)
            if not record:
                counts["不在平台上"] = counts.get("不在平台上", 0) + 1
                continue
            status = str(record.get("status") or "")
            counts[status or "未知"] = counts.get(status or "未知", 0) + 1
            if status in QC_ACTIVE_STATUSES:
                active.append({
                    "编号": row.get("编号"),
                    "id": record.get("id"),
                    "状态": record.get("status_label") or status,
                })
            text = status_text(record)
            if local_status(row) != text:
                if args.execute:
                    set_status(parent, row.get("编号"), text)
                updates.append({"编号": row.get("编号"), "提交状态": text})
        snapshot = {"轮次": len(sweeps) + 1, "状态计数": counts,
                    "仍在质检": len(active), "在途示例": active[:8],
                    "本地回写": len(updates)}
        sweeps.append(snapshot)
        print(json.dumps({"watch": snapshot}, ensure_ascii=False), flush=True)
        if not active or (deadline and time.time() >= deadline):
            break
        time.sleep(max(float(args.interval or 0), 1.0))
    C.print_json({"parent": str(parent), "execute": bool(args.execute),
                  "interval": args.interval, "sweeps": sweeps[-20:],
                  "说明": "只读平台质检状态并可选回写本地提交状态，不建单、不返修"})


def stop_preview_before_submit(parent: Path, *, keep: bool = False) -> dict:
    """往平台写之前先把这一批的预览服务停掉。

    预览服务是常驻进程，页面上那份数据是渲染当时的快照：一边提交一边留着它，
    既占着端口、又容易让人对着旧页面核对。停掉后要再看，用 `gsb_preview.py run`
    重新起一份就行。`--keep-preview` 是留给"我就想开着看"的例外。
    """
    if keep:
        return {"stopped": False, "note": "按 --keep-preview 保留预览服务"}
    import gsb_preview as PREVIEW

    info = PREVIEW.stop(parent)
    if info.get("stopped"):
        result = {"stopped": True, "pid": info.get("pid"), "port": info.get("port")}
        print(json.dumps({"预览服务": result}, ensure_ascii=False), flush=True)
        return result
    return {"stopped": False, "note": info.get("note") or "没有记录在跑的预览服务"}


def _cmd_audit(args, account: str) -> None:
    """统一核查并处理这一批需要返修的数据。

    整批提交完之后跑一次（`submit` 也会在末尾自动走同一套）：把平台结论收下来分成
    通过 / 可返修 / 不可返修 / 未出结论，可返修的统一走 fix，返修完再核查一遍；
    不可返修的（规则 A / C / P1 / P3 / T2 / T3、已废弃）只报出来：判废弃的是终态，
    不换题、不重新出提示词、不重跑模型（确实要补这一条时由用户明确决定）。
    默认 dry-run，加 --execute --confirm AUDIT 才写平台与本地 提交状态。
    """
    parent = Path(args.parent).expanduser().resolve()
    queue_state = load_queue_state(account) if account else {"records": {}}
    set_qc_limits(queue_state, args)
    api, _ = connect()
    # 要往平台写就先停掉这一批的预览服务（页面上是旧快照，留着既占端口又误导）
    preview_stop = stop_preview_before_submit(parent, keep=getattr(args, "keep_preview", False)) \
        if args.execute else {"stopped": False, "note": "dry-run 不停预览服务"}
    rows = select_rows(parent, args)
    if not rows:
        C.print_json({"parent": str(parent), "execute": bool(args.execute), "rows": 0,
                      "提示": "结果表是空的，先写表再核查"})
        return
    by_key = {record_key(r): r for r in platform_records(api) if any(record_key(r))}
    report = audit_report(by_key, rows, write_status=bool(args.execute), parent=parent, api=api)
    fixable_rows = [row for row in rows if not is_discarded(row)]
    outcomes, history = [], []
    if args.execute and not args.no_repair:
        schema = form_schema(api)
        fields = schema.get("fields", [])
        fingerprint = schema.get("fingerprint")
        # 返修只在未废弃的记录里走：判废弃的是终态（平台判废弃的记录不换题、不重新出
        # 提示词、不重跑），不再动平台上的那份
        outcomes, history = repair_rounds(api, parent, fields, fingerprint, fixable_rows,
                                          report, args, account=account,
                                          queue_state=queue_state)
        if outcomes:
            by_key = {record_key(r): r for r in platform_records(api) if any(record_key(r))}
            report = audit_report(by_key, rows, write_status=True, parent=parent, api=api)
    repair_numbers = [item["编号"] for item in report["分类"]["可返修"]]
    C.print_json({"parent": str(parent), "execute": bool(args.execute),
                  "预览服务": preview_stop,
                  "核查": {"合计": report["合计"], "分类计数": report["分类计数"],
                           "明细": report["明细"]},
                  "返修结果": outcomes, "返修轮次": history,
                  "可返修": repair_numbers,
                  "不可返修（人工处理）": report["分类"]["不可返修"],
                  "本地废弃": report["分类"]["本地废弃"],
                  "未出结论": [item["编号"] for item in report["分类"]["未出结论"]],
                  "还没提交": [item["编号"] for item in report["分类"]["还没提交"]],
                  "fix_command": (f"python3 scripts/gsb_submit.py fix --parent {parent} "
                                  f"--range {','.join(str(n) for n in repair_numbers)} "
                                  "--execute --confirm FIX") if repair_numbers else "",
                  "说明": "判废弃（不可返修 / DISCARDED / 已废弃）的是终态：不换题、"
                          "不重新出提示词、不重跑模型，只在结果表里留一行；看门狗与 flow "
                          "把它算作已交付，不会再因为它拉起生产"})


def fix_one(api: Api, parent: Path, row: dict, fields: list[dict], fingerprint: str, *,
            execute: bool, poll_timeout: float = SETTLE_TIMEOUT, reupload: bool = False,
            require_review: bool = True, record: dict | None = None) -> dict:
    """返修一条：锁字段原样回填，轨迹与录屏默认沿用平台上已有的那份。"""
    number = row.get("编号")
    # 2026-09-21 踩到：改了 verify/round-1.reason.json 后直接 fix，PUT 出去的是结果表里的旧文案，
    # 平台按旧文案判、照样打回。这里在返修前先把表行跟文件对齐一遍，并把改了哪几列报出来。
    sync = sync_row_from_reason(parent, row)
    if record is None:
        by_key = {record_key(r): r for r in platform_records(api) if any(record_key(r))}
        key = (str(row.get("A-SessionID") or ""), str(row.get("B-SessionID") or ""))
        record = by_key.get(key)
    if not record:
        return {"编号": number, "ok": False, "stage": "locate", "detail": "平台上找不到这条记录"}
    target_harness = R.normalize_harness_version(row.get("Harness 版本"))
    harness_needs_fix = str(record.get("harness_version") or "").strip() != target_harness
    if record.get("status") not in FIXABLE_STATUSES and not harness_needs_fix:
        return {"编号": number, "ok": True,
                "skipped": f"平台状态是 {record.get('status_label') or record.get('status')}"}
    status, detail = api.request("GET", f"{COLLECTION_PATH}/{record['id']}")
    if status != 200:
        return {"编号": number, "ok": False, "stage": "detail", "detail": field_errors(detail)}
    route = repair_route(record, detail)
    # 「改写」类（G6 与轨迹对不上、G12 描述重复、同文案被覆盖度规则拒过多次）
    # 不许原样重提：
    # 表里文案和平台上那份一字不差的话，PUT 出去还是同样的内容，平台照样拒。
    if route["方式"] == "改写":
        # 2026-09-23：平台也会按 G12 / G13 打回**交付完整性描述**，那种情况只改描述、理由没动，
        # 原来的"只看理由"守卫会把人挡在门外。这里改成比对我们真会提交的那几段文字：
        # 只要有一处跟平台上被拒的那版不同，就允许 PUT。
        pairs = [("理由", "gsb_reason", "GSB 理由"), ("结论", "gsb_verdict", "GSB 结论")]
        for column in ("A-完整性描述", "B-完整性描述", "A-完整性打分", "B-完整性打分"):
            for key in INTEGRITY_FIELDS[column]:
                pairs.append((column, key, column))
        changed_fields = []
        comparable = 0
        for label, key, column in pairs:
            if key not in detail:
                continue
            comparable += 1
            submitted = str(detail.get(key) or "").strip()
            current = str(row.get(column) or "").strip()
            if submitted != current:
                changed_fields.append(label)
        if comparable and not changed_fields:
            return {"编号": number, "id": record["id"], "ok": False, "stage": "need-rewrite",
                    "返修方式": route,
                    "detail": "表里这份文案和平台上被拒的那份（理由与两侧完整性描述）一字不差，"
                              "改写后再返修"}
        if changed_fields:
            print(json.dumps({"编号": number, "改动字段": changed_fields}, ensure_ascii=False),
                  flush=True)
    data, problems, uploads = build_payload(row, fields)
    problems.extend(R.validate_row(parent, row, require_review=require_review))
    if problems:
        return {"编号": number, "ok": False, "stage": "local-check", "problems": problems}
    for key_name in LOCKED_ON_FIX:
        if key_name in detail:
            data[key_name] = detail[key_name]
    for key_name in ATTACHMENT_KEYS + VIDEO_KEYS:
        if not reupload and detail.get(key_name):
            data[key_name] = detail[key_name]
            uploads = [u for u in uploads if u["field_key"] != key_name]
    entry = {"编号": number, "id": record["id"], "返修方式": route,
             "reupload": [u["field_key"] for u in uploads]}
    if sync.get("changed"):
        entry["同步表行"] = sync
        print(json.dumps({"编号": number, "同步表行": sync}, ensure_ascii=False), flush=True)
    if not execute:
        return {**entry, "ok": True, "dry_run": True, "payload": data}
    retried: list[dict] = []
    for item in uploads:
        up_status, payload, tries = upload_file(api, item)
        if tries > 1:
            retried.append({"上传": f"{item['kind']}:{item['path'].name}", "重传次数": tries - 1})
        if up_status != 200:
            append_journal(parent, {**entry, "stage": "upload", "status": up_status,
                                    "重传": retried, "detail": field_errors(payload)})
            return {**entry, "ok": False, "stage": "upload", "status": up_status, "重传": retried,
                    "detail": field_errors(payload)}
        apply_upload(data, item, payload)
    if retried:
        entry["上传重传"] = retried
    up_status, payload = api.request("PUT", f"{COLLECTION_PATH}/{record['id']}",
                                     json_body={"data": data, "schema_fingerprint": fingerprint})
    if up_status != 200:
        append_journal(parent, {**entry, "stage": "fix", "status": up_status})
        return {**entry, "ok": False, "stage": "fix", "status": up_status,
                "detail": field_errors(payload)}
    updated = poll_detail(api, record["id"], timeout=poll_timeout) if poll_timeout else payload
    set_status(parent, number, status_text({**updated, "id": record["id"]}))
    append_journal(parent, {**entry, "stage": "fix", "id": record["id"], "status": updated.get("status")})
    return {**entry, "ok": True, "status": updated.get("status"),
            "status_label": updated.get("status_label")}


def sync_row_from_reason(parent: Path, row: dict) -> dict:
    """把结果表里这一行按 verify/round-1.reason.json 覆盖，返回改了哪几列。

    返修时平台读的是结果表那一行（提交脚本从表里组装 payload），
    所以改完 reason.json 必须先覆盖表行，否则 PUT 出去还是旧文案。
    """
    folder = str(row.get("子文件夹名称") or "")
    if not folder:
        return {"changed": False, "说明": "表行没有子文件夹名称，跳过同步"}
    reason_path = C.task_paths(parent, folder)["verify"] / "round-1.reason.json"
    reason = C.read_json(reason_path, {}) or {}
    if not reason:
        return {"changed": False, "说明": "没有 reason.json，按表里的值走"}
    pairs = (("GSB 结论", "结论"), ("GSB 理由", "理由"), ("备注", "备注"))
    changed = [column for column, key in pairs
               if str(row.get(column, "") or "") != str(reason.get(key, "") or "")]
    if not changed:
        return {"changed": False}
    number = row.get("编号")
    outcome = R.append_ready(parent, [int(number)], execute=True, overwrite=True)
    if int(number) not in [int(item) for item in outcome.get("appended", [])]:
        return {"changed": False, "覆盖失败": outcome.get("skipped", []),
                "说明": "reason.json 没能过写表闸门，先修好再返修"}
    fresh = next((item for item in R.load_rows(parent)
                  if str(item.get("编号")) == str(number)), None)
    if fresh:
        row.update(fresh)
    return {"changed": True, "覆盖的列": changed,
            "说明": "表里原来是旧文案，已按 reason.json 覆盖"}


def _cmd_fix(args, account: str) -> None:
    parent = Path(args.parent).expanduser().resolve()
    queue_state = load_queue_state(account) if account else {"records": {}}
    set_qc_limits(queue_state, args)
    api, _ = connect()
    # 返修也是往平台写：先把预览服务停掉
    preview_stop = stop_preview_before_submit(parent, keep=getattr(args, "keep_preview", False)) \
        if args.execute else {"stopped": False, "note": "dry-run 不停预览服务"}
    schema = form_schema(api)
    fields = schema.get("fields", [])
    fingerprint = schema.get("fingerprint")
    by_key = {record_key(r): r for r in platform_records(api) if any(record_key(r))}
    poll_timeout = 0.0 if args.no_poll else float(args.poll_timeout or 0)
    interval = max(float(getattr(args, "interval", 0.0) or 0.0), 0.0)
    rows = list(select_rows(parent, args))
    results = []
    scheduler = bool(args.execute) and not bool(getattr(args, "legacy_fast_submit", False))
    for index, row in enumerate(rows):
        key = (str(row.get("A-SessionID") or ""), str(row.get("B-SessionID") or ""))
        if scheduler:
            capacity = wait_for_qc_capacity(api, account, queue_state, args, phase="fix")
            if capacity.get("stop"):
                results.append({"编号": row.get("编号"), "ok": False,
                                "stage": "qc-backpressure",
                                "detail": capacity.get("message", "")})
                break
        result = fix_one(api, parent, row, fields, fingerprint, execute=args.execute,
                         poll_timeout=poll_timeout, reupload=getattr(args, "reupload", False),
                         require_review=not getattr(args, "skip_review", False),
                         record=by_key.get(key))
        results.append(result)
        print(json.dumps(result, ensure_ascii=False), flush=True)
        # 返修也是写操作，同样按节拍走，别并发猛提
        if args.execute and interval and index + 1 < len(rows):
            time.sleep(interval)
    C.print_json({"parent": str(parent), "execute": bool(args.execute),
                  "预览服务": preview_stop, "results": results})


def _run_account_locked(args, runner) -> None:
    account = active_account_name()
    enabled = bool(getattr(args, "execute", False)) and not bool(
        getattr(args, "no_account_lock", False))
    cm = account_submit_lock(
        account, wait=float(getattr(args, "lock_wait", QC_LOCK_WAIT) or 0)
    ) if enabled else contextlib.nullcontext()
    with cm:
        runner(args, account)


def cmd_submit(args) -> None:
    _run_account_locked(args, _cmd_submit)


def cmd_fix(args) -> None:
    _run_account_locked(args, _cmd_fix)


def cmd_audit(args) -> None:
    _run_account_locked(args, _cmd_audit)


def cmd_qc_status(args) -> None:
    api, _ = connect()
    account = active_account_name()
    state = load_queue_state(account) if account else {"records": {}}
    set_qc_limits(state, args)
    snapshot = refresh_qc_snapshot(api, account, state=state)
    policy = qc_policy(snapshot, args)
    now = float(snapshot.get("checked_at") or time.time())
    active = sorted(snapshot.get("active") or [],
                    key=lambda item: float(item.get("submitted_at") or now))
    C.print_json({
        "account": account,
        "在途质检": len(active),
        "在途上限": policy["limits"]["max_active"],
        "低水位": policy["limits"]["low_watermark"],
        "最近时间窗": int(policy["limits"]["window_seconds"]),
        "时间窗已启动": len(snapshot.get("recent") or []),
        "时间窗上限": policy["limits"]["window_limit"],
        "最老在途秒数": round(now - float(active[0].get("submitted_at") or now), 1)
                         if active else 0.0,
        "当前调度": policy,
        "在途明细": [{
            "id": item.get("id"), "status": item.get("status"),
            "status_label": item.get("status_label"),
            "repo_id": item.get("repo_id"),
            "age_seconds": round(now - float(item.get("submitted_at") or now), 1),
            "idle_seconds": round(now - float(item.get("last_changed_at") or now), 1),
        } for item in active[:50]],
    })


def cmd_resume_qc(args) -> None:
    """只跟进已存在的待质检记录；绝不重复建单。"""
    parent = Path(args.parent).expanduser().resolve()
    api, _ = connect()
    rows = select_rows(parent, args)
    by_key = {record_key(record): record for record in platform_records(api)
              if any(record_key(record))}
    pending = []
    for row in rows:
        key = (str(row.get("A-SessionID") or ""), str(row.get("B-SessionID") or ""))
        record = by_key.get(key)
        if not record:
            continue
        if _record_stage(record) in QC_ACTIVE_STATUSES:
            pending.append({"编号": row.get("编号"), "id": record.get("id"),
                            "status": record.get("status"),
                            "status_label": record.get("status_label")})
    if not args.execute:
        C.print_json({"parent": str(parent), "execute": False,
                      "待跟进": pending, "说明": "dry-run 只列出待质检记录，不写平台也不改状态"})
        return
    if not pending:
        C.print_json({"parent": str(parent), "execute": True,
                      "待跟进": [], "说明": "这一批没有待质检记录"})
        return
    settled = settle_submissions(
        api, parent, pending, timeout=float(args.timeout or 0),
        interval=float(args.interval or SETTLE_INTERVAL))
    by_key = {record_key(record): record for record in platform_records(api)
              if any(record_key(record))}
    report = audit_report(by_key, rows, write_status=True, parent=parent, api=api)
    C.print_json({
        "parent": str(parent), "execute": True, "待跟进": pending,
        "跟进结果": settled, "分类计数": report["分类计数"],
        "未出结论": [item["编号"] for item in report["分类"]["未出结论"]],
        "说明": "本轮只跟进平台状态，没有新建或重复提交记录",
    })


# ---------------------------------------------------------------- CLI

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="SOLO-QA GSB 提交（默认 dry-run）")
    sub = parser.add_subparsers(dest="command", required=True)

    def add_qc_args(p) -> None:
        p.add_argument("--qc-window", type=float, default=QC_WINDOW_SECONDS,
                       help=f"账号级 QC 滚动时间窗秒数，默认 {int(QC_WINDOW_SECONDS)}")
        p.add_argument("--qc-window-limit", type=int, default=QC_WINDOW_LIMIT,
                       help=f"时间窗内最多启动多少条质检，默认 {QC_WINDOW_LIMIT}")
        p.add_argument("--qc-max-active", type=int, default=QC_MAX_ACTIVE,
                       help=f"账号级同时在途质检上限，默认 {QC_MAX_ACTIVE}")
        p.add_argument("--qc-low-watermark", type=int, default=QC_LOW_WATERMARK,
                       help=f"在途降到多少条以内恢复建单，默认 {QC_LOW_WATERMARK}")
        p.add_argument("--qc-poll-interval", type=float, default=QC_POLL_INTERVAL,
                       help=f"QC 背压轮询间隔秒数，默认 {int(QC_POLL_INTERVAL)}")
        p.add_argument("--qc-stall-timeout", type=float, default=QC_STALL_TIMEOUT,
                       help=f"待质检多久无状态变化就停止新增，默认 {int(QC_STALL_TIMEOUT)} 秒")
        p.add_argument("--qc-max-pending-age", type=float, default=QC_MAX_PENDING_AGE,
                       help=f"待质检超过多久仍未终态就报平台阻塞，默认 {int(QC_MAX_PENDING_AGE)} 秒")
        p.add_argument("--qc-probe-wait", type=float, default=QC_PROBE_WAIT,
                       help=f"探路记录等待离开在途质检的上限，默认 {int(QC_PROBE_WAIT)} 秒")
        p.add_argument("--legacy-fast-submit", action="store_true",
                       help="退回旧的固定间隔提交；不推荐，可能再次堆积待质检")
        p.add_argument("--no-account-lock", action="store_true",
                       help="不获取账号级提交锁；多个调度器并行会互相抢平台额度")
        p.add_argument("--lock-wait", type=float, default=QC_LOCK_WAIT,
                       help=f"账号提交锁等待秒数，默认 {int(QC_LOCK_WAIT)}")

    sub.add_parser("login")
    sub.add_parser("probe")
    dedup_index = sub.add_parser("dedup-index")
    dedup_index.add_argument("--refresh", action="store_true",
                             help="忽略缓存，逐条刷新当前账号的平台文本索引")
    accounts = sub.add_parser("accounts")
    accounts.add_argument("--use", default="", help="切换到已保存的账号")
    qc_status = sub.add_parser("qc-status")
    add_qc_args(qc_status)
    watch = sub.add_parser("watch")
    watch.add_argument("--parent", required=True)
    watch.add_argument("--range", default="")
    watch.add_argument("--execute", action="store_true",
                       help="把平台状态回写本地提交状态；不写平台")
    watch.add_argument("--interval", type=float, default=300.0,
                       help="平台状态轮询间隔秒数，默认 300")
    watch.add_argument("--timeout", type=float, default=1800.0,
                       help="本轮 watcher 最长运行秒数，默认 1800")
    resume_qc = sub.add_parser("resume-qc")
    resume_qc.add_argument("--parent", required=True)
    resume_qc.add_argument("--range", default="")
    resume_qc.add_argument("--execute", action="store_true")
    resume_qc.add_argument("--timeout", type=float, default=1800.0,
                           help="本轮最多跟进多少秒，默认 1800")
    resume_qc.add_argument("--interval", type=float, default=SETTLE_INTERVAL,
                           help=f"状态轮询间隔秒数，默认 {int(SETTLE_INTERVAL)}")

    for name in ("preview", "submit", "sync-status", "fix", "audit"):
        p = sub.add_parser(name)
        p.add_argument("--parent", required=True)
        p.add_argument("--range", default="")
        p.add_argument("--execute", action="store_true")
        p.add_argument("--confirm", default="")
        p.add_argument("--poll-timeout", type=float, default=900)
        p.add_argument("--interval", "--delay", dest="interval", type=float, default=SUBMIT_INTERVAL,
                       help=f"两条建单之间的最小间隔秒数，默认 {int(SUBMIT_INTERVAL)} 秒"
                            "（--delay 是旧叫法）")
        p.add_argument("--poll", action="store_true",
                       help="退回提一条等一条：每条建单后等平台质检出结论再提下一条；默认不等，整批提完统一收口")
        p.add_argument("--no-poll", action="store_true",
                       help="兼容旧参数；现在默认就不等质检")
        if name in ("preview", "submit", "fix", "audit"):
            p.add_argument("--skip-review", action="store_true",
                           help="跳过 GSB 理由逐句复核闸门，只在复核跑不动时用")
        if name in ("preview", "submit"):
            p.add_argument("--skip-platform-dedup", action="store_true",
                           help="跳过平台既有数据的 G10/G12 预检；只在离线排查时用")
            p.add_argument("--deadline-buffer-minutes", type=int,
                           default=DEADLINE_BUFFER_MINUTES,
                           help="离提交截止只剩这么多分钟的记录按临期报出来（只提示、不拦），"
                                f"默认 {DEADLINE_BUFFER_MINUTES}")
            p.add_argument("--allow-late-submit", action="store_true",
                           help="已超提交截止（平台 G15）的记录也照提；默认拦下不提交")
        if name in ("submit", "audit"):
            p.add_argument("--settle-timeout", type=float, default=SETTLE_TIMEOUT,
                           help="整批提完后等质检结论的上限秒数，默认 900")
        if name in ("submit", "fix", "audit"):
            add_qc_args(p)
            p.add_argument("--keep-preview", action="store_true",
                           help="往平台写之前不停掉数据预览服务（默认会停：页面上是旧快照）")
            p.add_argument("--settle-interval", type=float, default=SETTLE_INTERVAL,
                           help="等质检结论的轮询间隔秒数，默认 20")
            p.add_argument("--no-repair", action="store_true",
                           help="只核查不返修：可返修的列出来，之后自己跑 fix")
            p.add_argument("--repair-rounds", type=int, default=1,
                           help="统一返修最多走几轮（每轮返修完再核查一遍），默认 1")
        if name == "submit":
            p.add_argument("--mode", dest="submit_mode", choices=SUBMIT_MODES, default="strict",
                           help="strict=原 QC 背压；drain=只建单、QC 异步；"
                                "guarded=建单但终态打回过半时停")
            p.add_argument("--no-settle", action="store_true",
                           help="提交完不等质检结论，直接结束，之后用 sync-status 回写")
            p.add_argument("--repair", action="store_true",
                           help="兼容旧参数：整批提交完统一处理返修现在默认就做，"
                                "要关掉用 --no-repair")
        if name == "fix":
            p.add_argument("--reupload", action="store_true", help="轨迹与录屏也从本地文件重传")
    return parser


def main() -> None:
    args = build_parser().parse_args()
    if getattr(args, "execute", False):
        expect = {"submit": "SUBMIT", "fix": "FIX", "audit": "AUDIT"}.get(args.command)
        if expect and args.confirm != expect:
            C.die(f"{args.command} --execute 需要 --confirm {expect}")
    try:
        handlers = {"login": cmd_login, "probe": cmd_probe, "accounts": cmd_accounts,
                    "dedup-index": cmd_dedup_index,
                    "preview": cmd_preview, "qc-status": cmd_qc_status,
                    "watch": cmd_watch,
                    "resume-qc": cmd_resume_qc,
                    "submit": cmd_submit, "sync-status": cmd_sync_status, "fix": cmd_fix,
                    "audit": cmd_audit}
        handlers[args.command](args)
    except GsbSubmitError as exc:
        C.die(str(exc))


if __name__ == "__main__":
    main()
