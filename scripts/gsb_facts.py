#!/usr/bin/env python3
"""机械取证：把两次跑的轨迹与产物事实落成事实卡，供写 GSB 理由时逐句核对。

事实卡只放能复算的东西：改动清单、增删行数、工具调用与失败调用数、退出码、
录屏参数。判断与结论不在这里写。

`recording` 段只给验收人核对录屏用，`gsb_reason.py brief` 不会带它进素材，
写 GSB 理由与备注时也不许引用，见 references/gsb-reason.md 的禁写清单。
`startup` 段是启动复核结果（用的哪条启动命令、有没有监听、报了什么），
可以写进理由，但要写成产物的性质，不能写成录制或验收时发生的事。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import gsb_common as C  # noqa: E402


ANCHOR_DIFF_FILES = 60
ANCHOR_TRACE_TARGETS = 120
ANCHOR_FAILURES = 8


def summarize_trace(path: Path) -> dict:
    """数本轮切片里的工具调用与失败调用，并取回前几条失败原文。

    `targets` 是行为线索（在哪个文件上做了什么），给证据锚点用；
    计数只给验收人看，写理由时不许抄。
    """
    counts: dict[str, int] = {}
    failures: list[dict] = []
    targets: list[str] = []
    events = 0
    failed_ids: set[str] = set()
    tool_use_ids: dict[str, str] = {}
    if not path.exists():
        return {"missing": True}
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        events += 1
        try:
            event = json.loads(line)
        except Exception:
            continue
        if not isinstance(event, dict):
            continue
        message = event.get("message")
        if not isinstance(message, dict):
            continue
        content = message.get("content")
        if not isinstance(content, list):
            continue
        for item in content:
            if not isinstance(item, dict):
                continue
            if item.get("type") == "tool_use":
                name = str(item.get("name") or "?")
                counts[name] = counts.get(name, 0) + 1
                tool_use_ids[str(item.get("id"))] = name
                target = ""
                payload = item.get("input") or {}
                if isinstance(payload, dict):
                    target = str(payload.get("file_path") or payload.get("command") or payload.get("pattern") or "")
                if target:
                    tool_use_ids[str(item.get("id"))] = f"{name}: {target[:120]}"
                    if len(targets) < ANCHOR_TRACE_TARGETS:
                        targets.append(f"{name}: {target[:160]}")
            elif item.get("type") == "tool_result" and item.get("is_error"):
                failed_ids.add(str(item.get("tool_use_id")))
                text = item.get("content")
                if isinstance(text, list):
                    text = " ".join(str(x.get("text", "")) for x in text if isinstance(x, dict))
                failures.append({
                    "tool_use_id": str(item.get("tool_use_id")),
                    "error": str(text)[:200],
                })
    return {
        "events": events,
        "tool_calls": sum(counts.values()),
        "tool_counts": counts,
        "failed_calls": len(failed_ids),
        "failures": failures[:5],
        "targets": targets,
    }


def anchor_block(side: str, data: dict) -> dict:
    """把这一侧可写进理由的素材整理成带编号的锚点。

    只有三处能当素材：产物 diff、这轮轨迹里的行为线索、启动复核结果。
    录屏相关的字段一律不进锚点，写理由时也就引用不到。
    """
    diff = data.get("diff") or {}
    files = diff.get("files") or []
    diff_text = "；".join(f"{item.get('change')} {item.get('path')}"
                        for item in files[:ANCHOR_DIFF_FILES])
    if diff.get("shortstat"):
        diff_text = f"{diff_text}；{diff['shortstat']}" if diff_text else str(diff["shortstat"])

    summary = data.get("trace_summary") or {}
    targets = [str(item) for item in summary.get("targets") or []]
    trace_text = "；".join(targets)
    failures = summary.get("failures") or []
    if failures:
        trace_text += ("；" if trace_text else "") + "失败原文：" + "；".join(
            str(item.get("error", ""))[:200] for item in failures[:ANCHOR_FAILURES])

    startup = data.get("startup") or {}
    parts = []
    if startup.get("command"):
        parts.append(f"启动命令 {startup['command']}")
    if startup.get("listening") is not None:
        parts.append(f"监听 {startup['listening']}")
    if startup.get("startup_failed"):
        parts.append(f"启动失败 {startup['startup_failed']}")
    if startup.get("page_error"):
        parts.append(f"页面报错 {startup['page_error']}")
    if startup.get("setup_rc") is not None:
        parts.append(f"装依赖与初始化退出码 {startup['setup_rc']}")
    if startup.get("detail"):
        parts.append(f"明细 {startup['detail']}")
    startup_text = "；".join(parts)

    return {
        f"{side}.diff": {"kind": "diff", "text": diff_text[:6000]},
        f"{side}.trace": {"kind": "trace", "text": trace_text[:9000]},
        f"{side}.startup": {"kind": "startup", "text": startup_text[:3000]},
    }


def diff_summary(workspace: Path, base_commit: str) -> dict:
    if not (workspace / ".git").exists():
        return {"missing": True}
    name_status = C.git(workspace, "diff", "--name-status", f"{base_commit}", "HEAD", check=False)
    shortstat = C.git(workspace, "diff", "--shortstat", f"{base_commit}", "HEAD", check=False)
    files = [line.split("\t", 1) for line in name_status.splitlines() if line.strip()]
    return {
        "files": [{"change": parts[0], "path": parts[1] if len(parts) > 1 else ""} for parts in files],
        "file_count": len(files),
        "shortstat": shortstat.strip(),
    }


def startup_summary(parent: Path, folder: str, side: str) -> dict:
    """启动复核：这一侧的产物按录制方案里的启动命令能不能起来。

    素材来自录制阶段记下的现场，但口径是产物的性质，写理由时不许提录制或验收。
    """
    plan = C.read_json(C.task_paths(parent, folder)["verify"] / "recording-plan.json", {}) or {}
    log = C.read_json(C.side_dir(parent, folder, side, "records") / "recording.json", {}) or {}
    startup = log.get("startup") or {}
    port = log.get("port")
    command = str(plan.get("serve_cmd", ""))
    url = str(log.get("url") or plan.get("url", ""))
    if port:
        command = command.replace("{port}", str(port))
        url = url.replace("{port}", str(port))
    return {
        "command": command,
        "url": url,
        "listening": startup.get("listening"),
        "startup_failed": log.get("startup_failed", ""),
        "page_error": log.get("page_error", ""),
        "setup_rc": (log.get("setup") or {}).get("rc"),
        "detail": log.get("failed_reason", ""),
    }


def build_facts(parent: Path, task: dict) -> dict:
    folder = task["子文件夹名称"]
    manifest = C.load_manifest(parent)
    base_commit = manifest.get("base_commit", "")
    paths = C.task_paths(parent, folder)
    record: dict = {
        "编号": task["编号"],
        "folder": folder,
        "任务类型": task["任务类型"],
        "prompt": C.prompt_for_side(task),
        "base_commit": base_commit,
        "初始环境快照": C.commit_permalink(manifest, folder, base_commit),
        "recording_usage": "仅验收取证，禁止写进 GSB 理由与备注",
        "startup_usage": "启动复核结果，可以写成产物的性质，不许写成录制或验收时发生的事",
        "anchor_usage": "写理由时只能引用这里的锚点，reason.json 的 依据 字段要列出用到的锚点编号",
    }
    anchors: dict = {}
    for side in C.SIDES:
        runs = C.side_dir(parent, folder, side, "runs")
        traces = C.side_dir(parent, folder, side, "traces")
        workspace = paths[f"workspace{side}"]
        state = C.read_json(runs / "state.json", {}) or {}
        exit_file = runs / "round-1.exitcode"
        record[side] = {
            "session_id": state.get("session_id", ""),
            "exit_code": int(exit_file.read_text().strip()) if exit_file.exists() else None,
            "commit": state.get("commit", ""),
            "permalink": state.get("permalink", ""),
            "trace": str(traces / "round-1.jsonl"),
            "trace_summary": summarize_trace(traces / "round-1.jsonl"),
            "diff": diff_summary(workspace, base_commit),
            "recording": C.read_json(C.side_dir(parent, folder, side, "records") / "recording.json", {}) or {},
            "startup": startup_summary(parent, folder, side),
        }
        anchors.update(anchor_block(side, record[side]))
    record["anchors"] = anchors
    return record


def cmd_run(args) -> None:
    parent = Path(args.parent).expanduser().resolve()
    tasks = C.select_tasks(parent, C.parse_range(args.range) if args.range else None)
    results = []
    for task in tasks:
        if C.is_skipped(task):
            continue
        facts = build_facts(parent, task)
        if args.execute:
            C.write_json(C.task_paths(parent, task["子文件夹名称"])["verify"] / "round-1.facts.json", facts)
        results.append({"编号": task["编号"], "folder": task["子文件夹名称"],
                        "A_tools": facts["A"]["trace_summary"].get("tool_calls"),
                        "B_tools": facts["B"]["trace_summary"].get("tool_calls"),
                        "A_files": facts["A"]["diff"].get("file_count"),
                        "B_files": facts["B"]["diff"].get("file_count")})
    C.print_json({"parent": str(parent), "execute": args.execute, "results": results})


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="CC GSB 事实卡")
    parser.add_argument("--parent", required=True)
    parser.add_argument("--range", default="")
    parser.add_argument("--execute", action="store_true")
    return parser


def main() -> None:
    args = build_parser().parse_args()
    try:
        cmd_run(args)
    except C.GsbError as exc:
        C.die(str(exc))


if __name__ == "__main__":
    main()
