#!/usr/bin/env python3
"""交付完整性验收：先按提示词逐点对代码，代码定不了或看不出问题才起服务按点验。

甲方 2026-09-24 定的口径：
  * 完整性评的是「提示词要的功能，这一侧交付得完不完整」，先拿本地代码逐条对；
  * 代码层已经能判断的（例如某条需求在这一侧根本没有对应实现），直接出结论，不起服务；
  * 代码层看不出问题的，再起服务，用无头浏览器按点走一遍，默不作声地验；
  * 每侧跑完就能做这一侧的验收，不必等另一侧。

两份产物都只给我们自己看，平台只收 round-1.integrity.json 里的描述：
  verify/round-1.audit-SIDE.json       需求点 × 代码核对
  verify/round-1.acceptance-SIDE.json  页面验收（跑过才有）

用法：
  python3 scripts/gsb_acceptance.py audit  --parent <P> --range 1-3 --side A --execute
  python3 scripts/gsb_acceptance.py accept --parent <P> --range 1-3 --side A --execute
"""

from __future__ import annotations

import argparse
import os
import re
import shlex
import signal
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import gsb_common as C  # noqa: E402

AUDIT_NAME = "round-1.audit-{side}.json"
ACCEPT_NAME = "round-1.acceptance-{side}.json"

# 需求点里出现这些词说明不了实现，别拿去做关键词
STOP_WORDS = {
    "我们", "你们", "他们", "用户", "需要", "可以", "应该", "希望", "支持", "以及", "并且",
    "或者", "如果", "这个", "那个", "一个", "一下", "之后", "之前", "上面", "下面", "里面",
    "什么", "怎么", "是否", "不能", "不要", "不是", "就是", "还有", "已经", "现在", "目前",
    "页面", "界面", "效果", "内容", "情况", "时候", "地方", "东西", "功能", "需求", "问题",
    "请把", "请在", "要让", "要求", "保证", "确保", "尽量", "最好", "同时", "另外", "而且",
}
SOURCE_SUFFIX = (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".vue", ".py", ".go", ".java",
                 ".css", ".scss", ".html", ".json", ".yml", ".yaml", ".sh", ".sql")
SKIP_DIRS = {"node_modules", ".git", "dist", "build", "coverage", ".vite", "__pycache__"}
TRAILING_WORDS = re.compile(r"[的了和与及或在地得着]")
# 需求点的「要求语气」：不带这些词的多半是背景交代，不参与判定
REQUEST_MARKERS = ("请在", "请把", "请补", "请加", "请让", "需要", "要能", "要让", "要给出",
                   "要保持", "要在", "要按", "要能", "给出", "保持", "不能", "不要", "应该",
                   "应当", "支持", "允许", "说明", "提示", "校验", "挡住", "拦住", "退回",
                   "恢复", "同步", "区分", "改成", "补上", "加上", "新增")


def audit_path(parent: Path, folder: str, side: str) -> Path:
    return C.task_paths(parent, folder)["verify"] / AUDIT_NAME.format(side=side)


def accept_path(parent: Path, folder: str, side: str) -> Path:
    return C.task_paths(parent, folder)["verify"] / ACCEPT_NAME.format(side=side)


def prompt_points(prompt: str) -> list[str]:
    """把提示词拆成可逐条判定的需求点。"""
    raw = [part.strip() for part in re.split(r"[。；\n]", str(prompt or "")) if part.strip()]
    points = []
    for part in raw:
        part = re.sub(r"^(请|请在|烦请|麻烦|需要|要)", "", part).strip()
        if len(part) >= 8:
            points.append(part)
    return points


def keywords(point: str, limit: int = 16) -> list[str]:
    """从需求点里挑能做检索的词：优先英文标识与界面原文，再补中文词组。"""
    words: list[str] = [token for token in re.findall(r"[A-Za-z][A-Za-z0-9_]{2,}", point)]
    words += [token.strip() for token in re.findall(r"[「『\"“]([^」』\"”]{2,12})[」』\"”]", point)]
    per_chunk: list[list[str]] = []
    for chunk in re.split(r"[，,、（）()：:\s]+", point):
        chunk = chunk.strip()
        if not chunk:
            continue
        candidates: list[str] = []
        if 2 <= len(chunk) <= 6 and chunk not in STOP_WORDS:
            candidates.append(chunk)
        # 中文术语多是两三个字（仰角、底色、空态、防抖），先切 2 字再切 3、4 字
        for size in (2, 3, 4):
            for index in range(0, max(len(chunk) - size + 1, 0)):
                piece = chunk[index:index + size]
                if piece not in STOP_WORDS and not TRAILING_WORDS.search(piece):
                    candidates.append(piece)
        if candidates:
            per_chunk.append(candidates)
    # 每个分句轮流贡献候选，免得第一个长句把名额占满
    for rank in range(max((len(items) for items in per_chunk), default=0)):
        for items in per_chunk:
            if rank < len(items):
                words.append(items[rank])
    seen, out = set(), []
    for word in words:
        key = word.lower()
        if key in seen or word in STOP_WORDS:
            continue
        seen.add(key)
        out.append(word)
        if len(out) >= limit:
            break
    return out


def iter_source_files(workspace: Path, limit: int = 4000):
    count = 0
    for path in workspace.rglob("*"):
        if count >= limit:
            return
        if not path.is_file() or path.suffix.lower() not in SOURCE_SUFFIX:
            continue
        if SKIP_DIRS & set(path.parts):
            continue
        count += 1
        yield path


def scan_workspace(workspace: Path, words: list[str]) -> dict[str, list[str]]:
    """把关键词在这一侧源码里扫一遍，返回「文件 → 命中的词」。"""
    hits: dict[str, list[str]] = {}
    if not workspace.exists():
        return hits
    for path in iter_source_files(workspace):
        try:
            text = path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        if not text:
            continue
        matched = [word for word in words if word in text]
        if not matched:
            continue
        try:
            rel = str(path.relative_to(workspace))
        except ValueError:
            rel = str(path)
        hits[rel] = matched
    return hits


def audit_side(parent: Path, task: dict, side: str) -> dict:
    """一条题的一侧：按需求点逐条对代码，给出能不能从代码下结论。"""
    folder = task["子文件夹名称"]
    workspace = C.task_paths(parent, folder)[f"workspace{side}"]
    facts = C.read_json(C.task_paths(parent, folder)["verify"] / "round-1.facts.json", {}) or {}
    changed = [str(item.get("path") or "")
               for item in (facts.get(side, {}).get("diff") or {}).get("files", [])]
    changed_names = {Path(name).name for name in changed}
    points = []
    for point in prompt_points(C.prompt_for_side(task)):
        words = keywords(point)
        hits = scan_workspace(workspace, words)
        in_changed = {name: words for name, words in hits.items() if Path(name).name in changed_names}
        if not any(marker in point for marker in REQUEST_MARKERS):
            verdict = "背景交代，不参与判定"
            evidence = []
            need_page = False
            background = True
        elif in_changed:
            verdict = "代码里有对应实现，效果待页面确认"
            evidence = sorted(in_changed)[:3]
            need_page = True
            background = False
        elif hits:
            verdict = "只在没改动的文件里命中，可能沿用原有实现，效果待页面确认"
            evidence = sorted(hits)[:3]
            need_page = True
            background = False
        else:
            verdict = "这一侧的改动里没有命中，要看一眼是不是漏做"
            evidence = []
            need_page = False
            background = False
        points.append({"需求点": point, "关键词": words, "判定": verdict,
                       "代码证据": evidence, "待页面确认": need_page, "背景": background})
    return {"编号": task["编号"], "folder": folder, "side": side,
            "改动过的文件": sorted(changed_names), "需求点": points}


def cmd_audit(args) -> None:
    parent = Path(args.parent).expanduser().resolve()
    tasks = [t for t in C.select_tasks(parent, C.parse_range(args.range) if args.range else None)
             if not C.is_skipped(t)]
    sides = C.SIDES if args.side == "both" else (args.side,)
    rows = []
    for task in tasks:
        for side in sides:
            payload = audit_side(parent, task, side)
            if args.execute:
                C.write_json(audit_path(parent, task["子文件夹名称"], side), payload)
            todo = [p for p in payload["需求点"] if p["待页面确认"]]
            suspect = [p for p in payload["需求点"]
                       if not p["背景"] and not p["待页面确认"]]
            rows.append({"编号": task["编号"], "folder": task["子文件夹名称"], "side": side,
                         "需求点": len(payload["需求点"]), "要看页面": len(todo),
                         "代码层可疑": len(suspect)})
            print(f"[audit] {task['子文件夹名称']}-{side} 需求点 {len(payload['需求点'])}；"
                  f"待页面确认 {len(todo)}；代码层可疑 {len(suspect)}", flush=True)
    C.print_json({"parent": str(parent), "execute": bool(args.execute), "rows": rows})


def _snapshot(page) -> dict:
    body = re.sub(r"\s+", " ", page.inner_text("body") or "")[:600]
    try:
        storage = page.evaluate("() => Object.keys(window.localStorage || {})")
    except Exception:  # noqa: BLE001
        storage = []
    return {"可见文字": body, "本地存储": storage}


def _serve(parent: Path, task: dict, side: str) -> tuple[subprocess.Popen | None, str, str]:
    """按录制方案起这一侧的服务，返回进程、URL 与错误。"""
    import gsb_recorder as REC

    folder = task["子文件夹名称"]
    plan = REC.load_plan(parent, folder)
    serve_cmd = str(plan.get("serve_cmd") or "").strip()
    if not serve_cmd:
        return None, "", "没有录制方案，起不了服务"
    workspace = C.task_paths(parent, folder)[f"workspace{side}"]
    port = REC.free_port(C.SIDE_PORT_BASE[side] + int(task["编号"]) + 40)
    url = str(plan.get("url") or f"http://127.0.0.1:{port}/").replace("{port}", str(port))
    command = f"cd {shlex.quote(str(workspace))} && {serve_cmd.replace('{port}', str(port))}"
    process = subprocess.Popen(["bash", "-lc", command], cwd=str(workspace),
                               stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT,
                               start_new_session=True)
    if not REC.wait_for_port(port, timeout=150):
        try:
            os.killpg(os.getpgid(process.pid), signal.SIGTERM)
        except Exception:  # noqa: BLE001
            pass
        return None, url, "服务没起来（端口没监听）"
    return process, url, ""


def cmd_accept(args) -> None:
    parent = Path(args.parent).expanduser().resolve()
    tasks = [t for t in C.select_tasks(parent, C.parse_range(args.range) if args.range else None)
             if not C.is_skipped(t)]
    sides = C.SIDES if args.side == "both" else (args.side,)
    if not args.execute:
        C.print_json({"parent": str(parent), "execute": False,
                      "rows": [{"编号": t["编号"], "folder": t["子文件夹名称"]} for t in tasks]})
        return
    import gsb_recorder as REC

    rows = []
    for task in tasks:
        folder = task["子文件夹名称"]
        plan = REC.load_plan(parent, folder)
        for side in sides:
            entry: dict = {"编号": task["编号"], "folder": folder, "side": side}
            process, url, error = _serve(parent, task, side)
            if error:
                entry["error"] = error
                C.write_json(accept_path(parent, folder, side), entry)
                rows.append({"编号": task["编号"], "folder": folder, "side": side, "error": error})
                print(f"[accept] {folder}-{side} {error}", flush=True)
                continue
            entry["url"] = url
            try:
                from playwright.sync_api import sync_playwright

                console: list[str] = []
                steps_seen: list[dict] = []
                with sync_playwright() as play:
                    browser = play.chromium.launch(headless=True)
                    context = browser.new_context(viewport={"width": 1280, "height": 720})
                    page = context.new_page()
                    page.on("console", lambda m: console.append(f"{m.type}: {m.text[:120]}")
                            if m.type == "error" else None)
                    page.on("pageerror", lambda e: console.append(f"pageerror: {str(e)[:120]}"))
                    page.goto(url, wait_until="load", timeout=60000)
                    page.wait_for_timeout(1500)
                    entry["首屏"] = _snapshot(page)
                    for step in (plan.get("steps") or []):
                        try:
                            REC._run_step(page, step)
                        except Exception as exc:  # noqa: BLE001 - 一步失败不影响其余
                            steps_seen.append({"步骤": step.get("note") or step,
                                               "异常": str(exc)[:120]})
                            continue
                        page.wait_for_timeout(600)
                        steps_seen.append({"步骤": step.get("note") or step,
                                           "观察": _snapshot(page)})
                    context.close()
                    browser.close()
                entry["步骤观察"] = steps_seen
                entry["控制台报错"] = console[:10]
            except Exception as exc:  # noqa: BLE001
                entry["error"] = str(exc)[:200]
            finally:
                if process is not None:
                    try:
                        os.killpg(os.getpgid(process.pid), signal.SIGTERM)
                    except Exception:  # noqa: BLE001
                        pass
                    time.sleep(1)
            C.write_json(accept_path(parent, folder, side), entry)
            rows.append({"编号": task["编号"], "folder": folder, "side": side,
                         "error": entry.get("error", "")})
            note = "已记录页面观察" if not entry.get("error") else f"失败：{entry['error']}"
            print(f"[accept] {folder}-{side} {note}", flush=True)
    C.print_json({"parent": str(parent), "execute": True, "rows": rows,
                  "ok": all(not row.get("error") for row in rows)})


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="交付完整性验收：代码优先，页面兜底")
    sub = parser.add_subparsers(dest="command", required=True)
    audit = sub.add_parser("audit")
    audit.add_argument("--parent", required=True)
    audit.add_argument("--range", default="")
    audit.add_argument("--side", choices=("A", "B", "both"), default="both")
    audit.add_argument("--execute", action="store_true")
    accept = sub.add_parser("accept")
    accept.add_argument("--parent", required=True)
    accept.add_argument("--range", default="")
    accept.add_argument("--side", choices=("A", "B", "both"), default="both")
    accept.add_argument("--execute", action="store_true")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    {"audit": cmd_audit, "accept": cmd_accept}[args.command](args)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
