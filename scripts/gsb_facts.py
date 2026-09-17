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


def summarize_trace(path: Path) -> dict:
    """数本轮切片里的工具调用与失败调用，并取回前几条失败原文。"""
    counts: dict[str, int] = {}
    failures: list[dict] = []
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
    }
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
