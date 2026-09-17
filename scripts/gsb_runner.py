#!/usr/bin/env python3
"""跑 A / B 两侧：铺工作区、起容器、跑首轮、收轨迹、提交推送。

子命令：
  status   看现状（跑过没有、跳过没有、缺什么）
  seed     铺工作区并校验基线
  run      滑动窗口跑题（全局同时跑 claude 的容器数不超过 --parallel）
  collect  收轨迹、校验、提交推送
  pipeline seed + run + collect 串起来，谁先跑完先收先推
  cleanup  收掉容器
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import gsb_common as C  # noqa: E402


# ---------------------------------------------------------------- 状态

def state_path(parent: Path, folder: str, side: str) -> Path:
    return C.side_dir(parent, folder, side, "runs") / "state.json"


def load_side_state(parent: Path, folder: str, side: str) -> dict:
    return C.read_json(state_path(parent, folder, side), {}) or {}


def save_side_state(parent: Path, folder: str, side: str, patch: dict) -> dict:
    state = load_side_state(parent, folder, side)
    state.update(patch)
    state["updated_at"] = C.now_iso()
    C.write_json(state_path(parent, folder, side), state)
    return state


def side_paths(parent: Path, folder: str, side: str) -> dict:
    runs = C.side_dir(parent, folder, side, "runs")
    return {
        "runs": runs,
        "prompt": runs / "round-1.prompt",
        "stream": runs / "round-1.stream.jsonl",
        "stderr": runs / "round-1.stderr.log",
        "exitcode": runs / "round-1.exitcode",
        "script": runs / "round-1.sh",
        "session_id": runs / "session_id",
        "trace": C.side_dir(parent, folder, side, "traces") / "round-1.jsonl",
        "attempts": runs / "attempts",
    }


# ---------------------------------------------------------------- 流式输出

def summarize_stream(path: Path) -> dict:
    summary = {
        "events": 0, "result_events": 0, "is_error": None, "session_id": "",
        "error_text": "", "num_turns": None, "tool_uses": 0,
    }
    if not path.exists():
        return summary
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        summary["events"] += 1
        try:
            event = __import__("json").loads(line)
        except Exception:
            continue
        if isinstance(event, dict):
            if event.get("session_id") and not summary["session_id"]:
                summary["session_id"] = event["session_id"]
            if event.get("type") == "result" or event.get("subtype") == "success":
                summary["result_events"] += 1
                summary["is_error"] = bool(event.get("is_error"))
                summary["num_turns"] = event.get("num_turns")
                if event.get("result") and event.get("is_error"):
                    summary["error_text"] = str(event.get("result"))[:400]
            message = event.get("message")
            if isinstance(message, dict) and isinstance(message.get("content"), list):
                for item in message["content"]:
                    if isinstance(item, dict) and item.get("type") == "tool_use":
                        summary["tool_uses"] += 1
    return summary


def stream_literal_prompt(path: Path) -> str:
    """取流式输出里第一条 user 消息的正文，用于和提示词逐字比对。"""
    import json

    if not path.exists():
        return ""
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            event = json.loads(line)
        except Exception:
            continue
        if not isinstance(event, dict) or event.get("type") != "user":
            continue
        message = event.get("message") or {}
        content = message.get("content")
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            for item in content:
                if isinstance(item, dict) and item.get("type") == "text":
                    return str(item.get("text") or "")
    return ""


# ---------------------------------------------------------------- 跑一轮

def launch_side(parent: Path, task: dict, side: str, *, image: str, key_file: Path) -> dict:
    folder = task["子文件夹名称"]
    paths = side_paths(parent, folder, side)
    paths["runs"].mkdir(parents=True, exist_ok=True)
    workspace = C.task_paths(parent, folder)[f"workspace{side}"]
    container = C.container_name(folder, side)

    prompt = C.prompt_for_side(task)
    paths["prompt"].write_text(prompt, encoding="utf-8")
    for stale in (paths["exitcode"], paths["stream"], paths["stderr"]):
        if stale.exists():
            stale.unlink()

    C.ensure_container(container, workspace, key_file, image)

    flags = " ".join(_q(item) for item in C.CLAUDE_FLAGS)
    prints = " ".join(C.PRINT_FLAGS)
    script = f"""#!/bin/bash
set -uo pipefail
{C.docker_binary()} exec -i -w /workspace -e HOME=/home/node {_q(container)} \\
  claude {flags} {prints} \\
  < {_q(str(paths['prompt']))} \\
  > {_q(str(paths['stream']))} 2> {_q(str(paths['stderr']))}
echo $? > {_q(str(paths['exitcode']))}
"""
    paths["script"].write_text(script, encoding="utf-8")
    paths["script"].chmod(0o755)
    subprocess.Popen(
        ["bash", str(paths["script"])],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL,
        start_new_session=True,
    )
    save_side_state(parent, folder, side, {
        "folder": folder, "side": side, "number": task["编号"], "container": container,
        "status": "running", "started_at": C.now_iso(), "image": image,
    })
    return {"folder": folder, "side": side, "container": container, "started": True}


def wait_side(parent: Path, task: dict, side: str, *, timeout: int) -> dict:
    folder = task["子文件夹名称"]
    paths = side_paths(parent, folder, side)
    deadline = time.time() + timeout
    while time.time() < deadline:
        if paths["exitcode"].exists():
            text = paths["exitcode"].read_text(encoding="utf-8").strip() or "-1"
            return {"folder": folder, "side": side, "exit_code": int(text)}
        time.sleep(5)
    return {"folder": folder, "side": side, "exit_code": None, "timeout": True}


def workspace_changed(parent: Path, folder: str, side: str) -> bool:
    workspace = C.task_paths(parent, folder)[f"workspace{side}"]
    return bool(C.git_status(workspace))


def archive_attempt(parent: Path, folder: str, side: str) -> str:
    paths = side_paths(parent, folder, side)
    index = 1
    while (paths["attempts"] / f"try-{index}").exists():
        index += 1
    target = paths["attempts"] / f"try-{index}"
    target.mkdir(parents=True, exist_ok=True)
    for key in ("stream", "stderr", "exitcode", "session_id", "trace"):
        source = paths[key]
        if source.exists():
            source.replace(target / source.name)
    return str(target)


# ---------------------------------------------------------------- 收轨迹

def collect_side(parent: Path, task: dict, side: str, *, execute: bool) -> dict:
    folder = task["子文件夹名称"]
    paths = side_paths(parent, folder, side)
    entry: dict = {"folder": folder, "side": side, "ok": False}
    if not paths["exitcode"].exists():
        entry["error"] = "这一侧还没有跑完"
        return entry
    exit_code = int(paths["exitcode"].read_text(encoding="utf-8").strip() or "-1")
    summary = summarize_stream(paths["stream"])
    entry.update({"exit_code": exit_code, "stream": summary})
    if not execute:
        entry["dry_run"] = True
        return entry

    container = C.container_name(folder, side)
    trace_dir = paths["trace"].parent
    trace_dir.mkdir(parents=True, exist_ok=True)
    copied = C.run_command([
        C.docker_binary(), "cp",
        f"{container}:/home/node/.claude/projects/-workspace/.",
        str(paths["runs"] / "container-traces"),
    ])
    if copied.returncode != 0:
        entry["error"] = f"导出轨迹失败: {(copied.stderr or copied.stdout).strip()[:200]}"
        return entry

    session_id = summary.get("session_id", "")
    source = paths["runs"] / "container-traces" / f"{session_id}.jsonl"
    if not source.exists():
        candidates = sorted((paths["runs"] / "container-traces").glob("*.jsonl"))
        if len(candidates) == 1:
            source = candidates[0]
            session_id = session_id or source.stem
        else:
            entry["error"] = f"容器里找不到与会话 {session_id or '(空)'} 对应的轨迹"
            return entry
    source.replace(paths["trace"])
    paths["session_id"].write_text(session_id, encoding="utf-8")
    entry["session_id"] = session_id
    entry["trace"] = str(paths["trace"])

    literal = stream_literal_prompt(paths["stream"])
    expected = C.prompt_for_side(task).strip()
    entry["prompt_matches"] = (literal.strip() == expected)
    save_side_state(parent, folder, side, {
        "status": "collected", "exit_code": exit_code, "session_id": session_id,
        "trace": str(paths["trace"]), "collected_at": C.now_iso(),
    })
    entry["ok"] = True
    return entry


# ---------------------------------------------------------------- 提交推送

def commit_and_push(parent: Path, task: dict, side: str, *, execute: bool) -> dict:
    folder = task["子文件夹名称"]
    manifest = C.load_manifest(parent)
    repo_entry = next((t for t in manifest.get("tasks", []) if t.get("folder") == folder), {})
    branch = manifest.get(f"branch_{side.lower()}") or side
    base_commit = manifest.get("base_commit", "")
    workspace = C.task_paths(parent, folder)[f"workspace{side}"]
    out: dict = {"folder": folder, "side": side, "branch": branch, "ok": False}

    status = C.git_status(workspace)
    if not status:
        out["error"] = "没有任何代码变更，属于无效轮，应重跑"
        out["invalid_round"] = "no_changes"
        return out
    suspicious = [line for line in status.splitlines()
                  if any(token in line for token in C.ARTIFACT_PATH_BLACKLIST)]
    out["suspicious_paths"] = suspicious
    if not execute:
        out["dry_run"] = True
        out["plan"] = f"git add -A → commit → push origin HEAD:{branch} → 回读校验"
        return out

    C.git(workspace, "add", "-A")
    staged = C.git(workspace, "diff", "--cached", "--name-only")
    blocked = [path for path in staged.splitlines()
               if any(token in path for token in C.ARTIFACT_PATH_BLACKLIST)]
    if blocked:
        for path in blocked:
            C.run_command(["git", "-C", str(workspace), "reset", "-q", "--", path])
        staged = C.git(workspace, "diff", "--cached", "--name-only")
        out["excluded_artifacts"] = blocked
    if not staged:
        out["error"] = "暂存区为空，属于无效轮，应重跑"
        out["invalid_round"] = "no_changes"
        out["note"] = "排除构建产物后没有剩下任何改动" if blocked else ""
        return out
    session_id = (side_paths(parent, folder, side)["session_id"].read_text(encoding="utf-8").strip()
                  if side_paths(parent, folder, side)["session_id"].exists() else "")
    C.git(workspace, "commit", "-m", f"{side}: {folder} {session_id}".strip())
    sha = C.git_head(workspace)
    parent_sha = C.git_parent(sha, workspace)
    out.update({"commit": sha, "parent": parent_sha, "files": staged.splitlines()})
    if base_commit and parent_sha != base_commit:
        out["error"] = f"产物快照的父提交 {parent_sha} 不等于基准提交 {base_commit}"
        return out

    dry = C.run_command(["git", "-C", str(workspace), "push", "--dry-run", "origin", f"HEAD:{branch}"])
    if dry.returncode != 0:
        out["error"] = f"push 预检失败: {(dry.stderr or dry.stdout).strip()[:300]}"
        return out

    last_error = ""
    for attempt, delay in enumerate((3, 6, 12), start=1):
        pushed = C.run_command(["git", "-C", str(workspace), "push", "origin", f"HEAD:{branch}"])
        if pushed.returncode == 0:
            break
        last_error = (pushed.stderr or pushed.stdout).strip()[:300]
        time.sleep(delay)
    else:
        out["error"] = f"push 失败（重试 3 次）: {last_error}"
        return out

    remote = C.run_command(["git", "-C", str(workspace), "ls-remote", "origin", f"refs/heads/{branch}"])
    remote_sha = remote.stdout.strip().split()[0] if remote.stdout.strip() else ""
    if remote_sha != sha:
        out["error"] = f"回读校验失败：远端 {remote_sha or '(空)'} 与本地 {sha} 不一致"
        return out
    repo_url = repo_entry.get("repo_url", "").rstrip("/")
    out.update({
        "remote_sha": remote_sha,
        "permalink": f"{repo_url}/commit/{sha}" if repo_url else "",
        "ok": True,
    })
    save_side_state(parent, folder, side, {
        "status": "pushed", "commit": sha, "branch": branch,
        "permalink": out["permalink"], "pushed_at": C.now_iso(),
    })
    return out


# ---------------------------------------------------------------- 子命令

def _side_units(tasks: list[dict], sides: tuple[str, ...]) -> list[tuple[dict, str]]:
    return [(task, side) for task in tasks for side in sides]


def _q(text: str) -> str:
    return "'" + str(text).replace("'", "'\\''") + "'"


def cmd_status(args) -> None:
    parent = Path(args.parent).expanduser().resolve()
    tasks = C.select_tasks(parent, C.parse_range(args.range) if args.range else None)
    report = []
    for task in tasks:
        folder = task["子文件夹名称"]
        paths = C.task_paths(parent, folder)
        item = {
            "编号": task["编号"], "folder": folder, "任务类型": task["任务类型"],
            "跳过": C.is_skipped(task),
        }
        for side in C.SIDES:
            side_state = load_side_state(parent, folder, side)
            sp = side_paths(parent, folder, side)
            item[f"{side}_status"] = side_state.get("status", "未跑")
            item[f"{side}_exit"] = (int(sp["exitcode"].read_text().strip())
                                    if sp["exitcode"].exists() else None)
            item[f"{side}_session"] = side_state.get("session_id", "")
            item[f"{side}_commit"] = side_state.get("commit", "")
            item[f"{side}_recording"] = (C.side_dir(parent, folder, side, "records") / "recording.mp4").exists()
        report.append(item)
    ready, version = C.docker_ready()
    C.print_json({
        "parent": str(parent),
        "docker_ready": ready,
        "docker_server": version,
        "image": args.image,
        "max_parallel": args.parallel,
        "tasks": report,
        "skipped": [r["编号"] for r in report if r["跳过"]],
    })


def cmd_seed(args) -> None:
    parent = Path(args.parent).expanduser().resolve()
    manifest = C.load_manifest(parent)
    base_commit = manifest.get("base_commit", "")
    tasks = C.select_tasks(parent, C.parse_range(args.range) if args.range else None)
    results = []
    for task in tasks:
        folder = task["子文件夹名称"]
        if C.is_skipped(task):
            results.append({"编号": task["编号"], "folder": folder, "skipped": True})
            continue
        paths = C.task_paths(parent, folder)
        entry = {"编号": task["编号"], "folder": folder}
        try:
            for side in C.SIDES:
                if not args.execute:
                    entry[side] = f"将把 origin{side} 铺到 workspace{side} 并校验 {base_commit[:12]}"
                    continue
                info = C.seed_workspace(
                    paths[f"origin{side}"], paths[f"workspace{side}"], base_commit,
                    _repo_url(manifest, folder),
                )
                save_side_state(parent, folder, side, {"status": "seeded", "seeded_at": C.now_iso()})
                entry[side] = info["head"][:12]
        except C.GsbError as exc:
            entry["error"] = str(exc)
        results.append(entry)
    C.print_json({"parent": str(parent), "execute": args.execute, "results": results})


def _repo_url(manifest: dict, folder: str) -> str:
    entry = next((t for t in manifest.get("tasks", []) if t.get("folder") == folder), {})
    return entry.get("repo_url", "")


def _run_one(parent: Path, task: dict, side: str, args, *, post: bool) -> dict:
    """跑一侧。工程故障与零改动都按无效轮重跑，各自有上限。"""
    folder = task["子文件夹名称"]
    key_file = C.require_key_file(args.key_file)
    paths = C.task_paths(parent, folder)
    manifest = C.load_manifest(parent)
    base_commit = manifest.get("base_commit", "")
    repo_url = _repo_url(manifest, folder)

    attempts: list[dict] = []
    no_change_rounds = 0
    for attempt in range(1, C.MAX_ATTEMPTS_PER_SIDE + 1):
        if attempt > 1:
            archived = archive_attempt(parent, folder, side)
        else:
            archived = ""
        C.seed_workspace(paths[f"origin{side}"], paths[f"workspace{side}"], base_commit, repo_url)
        save_side_state(parent, folder, side, {
            "folder": folder, "side": side, "number": task["编号"], "status": "seeded",
            "seeded_at": C.now_iso(), "attempt": attempt,
        })
        record = {"attempt": attempt, "archived": archived}
        launch = launch_side(parent, task, side, image=args.image, key_file=key_file)
        record.update(launch)
        finished = wait_side(parent, task, side, timeout=args.timeout)
        record.update(finished)
        attempts.append(record)

        if finished.get("exit_code") is None:
            record["verdict"] = "timeout"
            continue
        if finished.get("exit_code") != 0:
            record["verdict"] = "environment_failed"
            continue
        if not post:
            return {"folder": folder, "side": side, "attempts": attempts, "ok": True}

        collected = collect_side(parent, task, side, execute=True)
        record["collect"] = collected
        if not collected.get("ok"):
            record["verdict"] = "collect_failed"
            continue
        pushed = commit_and_push(parent, task, side, execute=True)
        record["push"] = pushed
        if pushed.get("ok"):
            record["verdict"] = "pushed"
            return {"folder": folder, "side": side, "attempts": attempts, "ok": True,
                    "commit": pushed.get("commit"), "permalink": pushed.get("permalink")}
        if pushed.get("invalid_round") == "no_changes":
            no_change_rounds += 1
            record["verdict"] = "no_changes"
            save_side_state(parent, folder, side, {
                "status": "no_changes", "attempt": attempt, "attempts": attempts,
            })
            if no_change_rounds >= C.MAX_NOCHANGE_ATTEMPTS:
                return {"folder": folder, "side": side, "attempts": attempts, "ok": False,
                        "error": f"连续 {no_change_rounds} 次没有任何代码变更，按异常报出"}
            continue
        record["verdict"] = "push_failed"
        break

    save_side_state(parent, folder, side, {"status": "failed", "attempts": attempts})
    return {"folder": folder, "side": side, "attempts": attempts, "ok": False,
            "error": attempts[-1].get("verdict", "unknown") if attempts else "no attempts"}


def cmd_run(args) -> None:
    parent = Path(args.parent).expanduser().resolve()
    # --detach 只有和 --execute 一起才真的起后台；单独给 --detach 仍然只出计划
    if args.detach and args.execute:
        return _detach_self(args)
    tasks = [t for t in C.select_tasks(parent, C.parse_range(args.range) if args.range else None)
             if not C.is_skipped(t)]
    units, already = [], []
    for task, side in _side_units(tasks, C.SIDES):
        state = load_side_state(parent, task["子文件夹名称"], side)
        if state.get("status") == "pushed" and not args.rerun:
            already.append(f"{task['子文件夹名称']}-{side}")
            continue
        units.append((task, side))
    if not args.execute:
        C.print_json({"parent": str(parent), "dry_run": True, "units": len(units),
                      "parallel": args.parallel,
                      "plan": [f"{t['子文件夹名称']}-{s}" for t, s in units],
                      "already_pushed": already})
        return
    if not units:
        C.print_json({"parent": str(parent), "units": 0, "already_pushed": already,
                      "note": "范围内两侧都已经推送过了；要重跑加 --rerun"})
        return
    results = []
    with ThreadPoolExecutor(max_workers=max(1, args.parallel)) as pool:
        futures = {pool.submit(_run_one, parent, task, side, args, post=args.post): (task, side)
                   for task, side in units}
        for future in as_completed(futures):
            task, side = futures[future]
            try:
                results.append(future.result())
            except Exception as exc:  # noqa: BLE001
                results.append({"folder": task["子文件夹名称"], "side": side, "error": str(exc)[:300]})
            print(f"[{len(results)}/{len(units)}] {results[-1]}", flush=True)
    C.print_json({"parent": str(parent), "already_pushed": already,
                  "failed": [r for r in results if not r.get("ok")],
                  "results": results})


def _detach_self(args) -> None:
    argv = [sys.executable, os.path.abspath(__file__), "pipeline" if args.post else "run"]
    for key in ("parent", "range", "image", "key_file", "timeout"):
        value = getattr(args, key, None)
        if value:
            argv += [f"--{key.replace('_', '-')}", str(value)]
    argv += ["--parallel", str(args.parallel), "--execute",
             "--confirm", "PIPELINE" if getattr(args, "post", False) else "RUN"]
    if getattr(args, "rerun", False):
        argv.append("--rerun")
    parent = Path(args.parent).expanduser().resolve()
    log = parent / "runs" / "gsb-runner.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    with log.open("a", encoding="utf-8") as handle:
        process = subprocess.Popen(argv, stdout=handle, stderr=subprocess.STDOUT,
                                   stdin=subprocess.DEVNULL, start_new_session=True)
    C.print_json({"detached": True, "pid": process.pid, "log": str(log), "argv": argv})


def cmd_collect(args) -> None:
    parent = Path(args.parent).expanduser().resolve()
    tasks = C.select_tasks(parent, C.parse_range(args.range) if args.range else None)
    results = []
    for task in tasks:
        if C.is_skipped(task):
            continue
        for side in C.SIDES:
            entry = collect_side(parent, task, side, execute=args.execute)
            if entry.get("ok") and args.execute and not args.skip_push:
                entry["push"] = commit_and_push(parent, task, side, execute=True)
            results.append(entry)
    C.print_json({"parent": str(parent), "execute": args.execute, "results": results})


def cmd_cleanup(args) -> None:
    parent = Path(args.parent).expanduser().resolve()
    tasks = C.select_tasks(parent, C.parse_range(args.range) if args.range else None)
    removed = []
    for task in tasks:
        folder = task["子文件夹名称"]
        for side in C.SIDES:
            name = C.container_name(folder, side)
            if C.container_exists(name):
                if args.execute:
                    C.remove_container(name)
                removed.append(name)
    C.print_json({"parent": str(parent), "execute": args.execute, "containers": removed})


def cmd_pipeline(args) -> None:
    args.post = True
    cmd_run(args)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="CC GSB 跑题与产物推送")
    sub = parser.add_subparsers(dest="command", required=True)

    def common(p):
        p.add_argument("--parent", required=True)
        p.add_argument("--range", default="")
        p.add_argument("--image", default=C.DEFAULT_IMAGE)
        p.add_argument("--key-file", default=C.DEFAULT_KEY_FILE)
        p.add_argument("--parallel", type=int, default=6)
        p.add_argument("--timeout", type=int, default=5400)
        p.add_argument("--execute", action="store_true")
        p.add_argument("--confirm", default="")
        p.add_argument("--detach", action="store_true")

    for name in ("status", "seed", "run", "collect", "cleanup", "pipeline"):
        p = sub.add_parser(name)
        common(p)
        if name in ("run", "pipeline"):
            p.add_argument("--post", action="store_true", help="跑完就地收轨迹并推送")
            p.add_argument("--rerun", action="store_true", help="已经推送过的也重跑")
        if name == "collect":
            p.add_argument("--skip-push", action="store_true")
    return parser


def main() -> None:
    args = build_parser().parse_args()
    command = args.command
    if command in ("run", "collect", "pipeline", "cleanup") and args.execute:
        expected = {"run": "RUN", "pipeline": "PIPELINE", "collect": "COLLECT",
                    "cleanup": "CLEANUP"}[command]
        if args.confirm != expected:
            C.die(f"{command} --execute 需要 --confirm {expected}")
    handler = {
        "status": cmd_status, "seed": cmd_seed, "run": cmd_run, "collect": cmd_collect,
        "cleanup": cmd_cleanup, "pipeline": cmd_pipeline,
    }[command]
    try:
        handler(args)
    except C.GsbError as exc:
        C.die(str(exc))


if __name__ == "__main__":
    main()
