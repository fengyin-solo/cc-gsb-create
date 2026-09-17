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


def trace_literal_prompt(path: Path) -> str:
    """取轨迹 jsonl 里第一条 user 消息的正文。

    `-p` 的 stream-json 不回显提示词，所以逐字比对要看收下来的轨迹，
    别拿流式输出做判据（那样永远是空，会误报不一致）。
    """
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
            texts = [str(item.get("text") or "") for item in content
                     if isinstance(item, dict) and item.get("type") == "text"]
            if texts:
                return "".join(texts)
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
    return {"folder": folder, "side": side, "container": container, "started": True,
            "launched_at": time.time()}


class StreamWatcher:
    """按字节增量扫流式输出，判断这一轮还在不在往前走。

    只用来判活：真正干活的事件（assistant / tool_use / thinking_tokens / result）
    多久没出现过，以及这一轮累计重试了多少次。
    """

    PROGRESS_TOKENS = ('"type":"assistant"', '"type":"tool_use"',
                       '"type":"thinking_tokens"', '"type":"result"')

    def __init__(self, path: Path) -> None:
        self.path = path
        self.offset = 0
        self.last_progress = time.time()
        self.tool_uses = 0
        self.retries = 0
        self.bytes = 0

    def poll(self) -> None:
        try:
            size = self.path.stat().st_size
        except OSError:
            return
        if size < self.offset:  # 文件被换掉或截断，从头看
            self.offset = 0
        if size <= self.offset:
            return
        try:
            with self.path.open("rb") as handle:
                handle.seek(self.offset)
                chunk = handle.read(size - self.offset)
        except OSError:
            return
        self.offset = size
        self.bytes += len(chunk)
        text = chunk.decode("utf-8", "replace")
        self.tool_uses += text.count('"type":"tool_use"')
        self.retries += text.count('"subtype":"api_retry"')
        if any(token in text for token in self.PROGRESS_TOKENS):
            self.last_progress = time.time()

    def snapshot(self, started: float) -> dict:
        now = time.time()
        return {"elapsed": round(now - started, 1), "idle": round(now - self.last_progress, 1),
                "tool_uses": self.tool_uses, "retries": self.retries, "stream_bytes": self.bytes}


def wait_side(parent: Path, task: dict, side: str, *, timeout: int, since: float | None = None,
              stall_seconds: int = 0, retry_budget: int = 0) -> dict:
    """等这一侧跑完。

    `since` 是本次启动的时间戳：比它旧的 round-1.exitcode 属于上一轮残留的进程，
    不能拿来当作本轮已结束的证据。
    `stall_seconds` 是判死线：这么久没有任何干活事件就认为这一轮卡住了；
    `retry_budget` 是重试预算：一轮里累计这么多 api_retry 就认为网关这会儿不可用，
    两种都提前结束，不等满 timeout。
    """
    folder = task["子文件夹名称"]
    paths = side_paths(parent, folder, side)
    started = time.time()
    deadline = started + timeout
    watcher = StreamWatcher(paths["stream"])
    while time.time() < deadline:
        watcher.poll()
        if paths["exitcode"].exists() and (since is None or paths["exitcode"].stat().st_mtime >= since):
            text = paths["exitcode"].read_text(encoding="utf-8").strip() or "-1"
            return {"folder": folder, "side": side, "exit_code": int(text),
                    "progress": watcher.snapshot(started)}
        if stall_seconds and time.time() - watcher.last_progress > stall_seconds:
            return {"folder": folder, "side": side, "exit_code": None, "stalled": True,
                    "progress": watcher.snapshot(started)}
        if retry_budget and watcher.retries >= retry_budget:
            return {"folder": folder, "side": side, "exit_code": None, "gateway_degraded": True,
                    "progress": watcher.snapshot(started)}
        time.sleep(5)
    return {"folder": folder, "side": side, "exit_code": None, "timeout": True,
            "progress": watcher.snapshot(started)}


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


def settle_previous_attempt(parent: Path, folder: str, side: str, *, timeout: float = 20.0) -> dict:
    """上一轮留下的 claude 先停掉，再等它把退出码写完，然后才允许开下一轮。"""
    killed = C.kill_side_claude(C.container_name(folder, side))
    paths = side_paths(parent, folder, side)
    deadline = time.time() + timeout
    while time.time() < deadline:
        if paths["exitcode"].exists():
            break
        time.sleep(0.5)
    return {"killed": killed, "exitcode_present": paths["exitcode"].exists()}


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

    literal = trace_literal_prompt(paths["trace"]) or stream_literal_prompt(paths["stream"])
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
            settled = settle_previous_attempt(parent, folder, side)
            archived = archive_attempt(parent, folder, side)
        else:
            settled = {}
            archived = ""
        C.seed_workspace(paths[f"origin{side}"], paths[f"workspace{side}"], base_commit, repo_url)
        save_side_state(parent, folder, side, {
            "folder": folder, "side": side, "number": task["编号"], "status": "seeded",
            "seeded_at": C.now_iso(), "attempt": attempt,
        })
        record = {"attempt": attempt, "archived": archived, "settled": settled}
        launch = launch_side(parent, task, side, image=args.image, key_file=key_file)
        record.update(launch)
        print(f"[{folder}-{side}] 第 {attempt} 轮起跑 {C.now_iso()}", flush=True)
        finished = wait_side(parent, task, side, timeout=args.timeout,
                             since=launch.get("launched_at"),
                             stall_seconds=max(0, args.stall_minutes) * 60,
                             retry_budget=max(0, args.retry_budget))
        record.update(finished)
        attempts.append(record)

        if finished.get("exit_code") is None:
            record["leftover_kill"] = C.kill_side_claude(C.container_name(folder, side))
            if finished.get("stalled"):
                record["verdict"] = "stalled"
            elif finished.get("gateway_degraded"):
                record["verdict"] = "gateway_degraded"
            else:
                record["verdict"] = "timeout"
            print(f"[{folder}-{side}] 第 {attempt} 轮中止：{record['verdict']} "
                  f"{finished.get('progress')}", flush=True)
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

    C.kill_side_claude(C.container_name(folder, side))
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
    preflight = {"ok": True, "skipped": True} if args.skip_preflight else preflight_gateway(args)
    if not preflight.get("ok"):
        C.print_json({"parent": str(parent), "units": len(units), "preflight": preflight})
        C.die(f"开跑前探活没过：{preflight.get('reason')} {preflight.get('detail', '')}".strip())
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
                  "preflight": preflight,
                  "failed": [r for r in results if not r.get("ok")],
                  "results": results})


def preflight_gateway(args) -> dict:
    """起容器之前先问一句网关，key 失效 / 网关不可达都直接停。"""
    try:
        key_file = C.require_key_file(args.key_file)
    except C.GsbError as exc:
        return {"ok": False, "reason": "key 文件有问题", "detail": str(exc)}
    # 网关忙的时候一次 1 token 的调用也可能要几十秒，给两次机会，别把“慢”误判成“不可达”
    result = {"ok": False, "reason": "网关不可达", "detail": "没有尝试"}
    for attempt in (1, 2):
        result = C.check_gateway(key_file, args.image, timeout=150)
        result["attempt"] = attempt
        print(f"[preflight] {result}", flush=True)
        if result.get("ok") or result.get("status") in (401, 403):
            break
        time.sleep(5)
    return result


def _detach_self(args) -> None:
    argv = [sys.executable, os.path.abspath(__file__), "pipeline" if args.post else "run"]
    for key in ("parent", "range", "image", "key_file", "timeout", "stall_minutes", "retry_budget"):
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
        p.add_argument("--timeout", type=int, default=3600, help="单侧单轮的硬上限秒数")
        p.add_argument("--stall-minutes", type=int, default=12,
                       help="这么久没有任何干活事件就判这一轮卡住")
        p.add_argument("--retry-budget", type=int, default=25,
                       help="单轮累计这么多次 api_retry 就判网关这会儿不可用")
        p.add_argument("--skip-preflight", action="store_true", help="跳过开跑前的网关探活")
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
