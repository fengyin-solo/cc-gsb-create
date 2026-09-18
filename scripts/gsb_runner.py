#!/usr/bin/env python3
"""跑 A / B 两侧：铺工作区、起容器、跑首轮、收轨迹、提交推送。

子命令：
  status   看现状（跑过没有、跳过没有、缺什么）；--watch 实时刷新
  seed     铺工作区并校验基线
  run      滚动窗口跑题：一轮一提交，失败侧排队尾，全局同时跑的容器不超过 --parallel
  collect  收轨迹、校验、提交推送
  pipeline 跑题 + 收轨迹 + 推送 + 录屏 + 事实卡，谁先跑完先走完自己那一条
  resume   把 deferred / failed / no_changes 的侧重新排一遍
  cleanup  收掉容器
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import threading
import time
import uuid
from collections import deque
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import gsb_common as C  # noqa: E402


# 默认预算：一轮跑不完就重排队，别让一条卡住占着槽位不放
DEFAULT_FIRST_TIMEOUT = 45 * 60          # 每侧第 1 轮硬上限
DEFAULT_RETRY_TIMEOUT = 25 * 60          # 第 2 轮起的硬上限
DEFAULT_STALL_MINUTES = 8                # 这么久没有干活事件就判卡住
DEFAULT_RETRY_BUDGET = 15                # 单轮累计这么多次 api_retry 就判网关不可用
DEFAULT_SIDE_BUDGET_MINUTES = 75         # 单侧累计墙钟预算，超了转 deferred
DEFAULT_BATCH_BUDGET_MINUTES = 360       # 整批墙钟预算，到点只收尾不开新轮
INFRA_PAUSE_MAX_SECONDS = 2 * 60 * 60    # 基础设施故障最多等这么久恢复
INFRA_PROBE_SECONDS = 5 * 60             # 等待期间的探活间隔
MAX_INFRA_ROUNDS = 3                     # 同一侧反复撞基础设施故障就转 deferred
MAX_INFRA_PAUSES = 12                    # 整批最多暂停这么多次，防止探活-失败来回打转
HEARTBEAT_SECONDS = 30                   # 心跳落盘间隔
PAUSE_POLL_SECONDS = 5                   # 暂停期间的轮询间隔
MAX_SAME_FAILURE = 2                     # 同类失败连续这么多次就熔断这一侧
MAX_PUSH_RETRIES = 4                     # 推送反复失败就停手，别无限重推

# 这些字样指向网关 / 网络 / 镜像，不是模型的锅，不按模型失败烧重试次数
INFRA_MARKERS = (
    "ssl_error", "libressl", "tls", "401", "403", "authentication_failed",
    "connection refused", "could not resolve host", "no such host", "i/o timeout",
    "dial tcp", "unexpected eof", "502 bad gateway", "503 service", "504 gateway",
    "manifest unknown", "no such image", "tls handshake timeout",
)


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
        "attempts_log": runs / "attempts.jsonl",
    }


def append_attempt_log(parent: Path, folder: str, side: str, record: dict) -> None:
    """每轮追加一行历史。state.json 只留当前真相，这里留全部经过。"""
    path = side_paths(parent, folder, side)["attempts_log"]
    path.parent.mkdir(parents=True, exist_ok=True)
    entry = dict(record)
    entry.setdefault("at", C.now_iso())
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(entry, ensure_ascii=False, default=str) + "\n")


def load_attempts(parent: Path, folder: str, side: str) -> list[dict]:
    path = side_paths(parent, folder, side)["attempts_log"]
    if not path.exists():
        # 旧数据只有 state.json 里的 attempts，读出来当历史，别显示成 0 轮
        legacy = load_side_state(parent, folder, side).get("attempts") or []
        if isinstance(legacy, int):
            # 更旧的一版把 attempts 写成一个计数，没有明细，按次数还原成占位记录
            return [{"attempt": index + 1, "legacy": True} for index in range(legacy)]
        if not isinstance(legacy, list):
            return []
        return [item for item in legacy if isinstance(item, dict)]
    records = []
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            records.append(json.loads(line))
        except Exception:
            continue
    return records


class ProgressBoard:
    """在跑的侧各自报进度，心跳与 status --watch 都读它。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._items: dict[str, dict] = {}

    def set(self, folder: str, side: str, data: dict) -> None:
        with self._lock:
            self._items[f"{folder}-{side}"] = {"folder": folder, "side": side, **data}

    def patch(self, folder: str, side: str, data: dict) -> None:
        with self._lock:
            key = f"{folder}-{side}"
            item = dict(self._items.get(key, {}))
            item.update(data)
            self._items[key] = item

    def drop(self, folder: str, side: str) -> None:
        with self._lock:
            self._items.pop(f"{folder}-{side}", None)

    def snapshot(self) -> list[dict]:
        with self._lock:
            return [dict(item) for item in self._items.values()]


def heartbeat_path(parent: Path) -> Path:
    return Path(parent) / "runs" / "heartbeat.json"


class Heartbeat:
    """每 30 秒把在跑进度落一次盘，卡住的时候不用去猜。"""

    def __init__(self, parent: Path, board: ProgressBoard, state_fn) -> None:
        self.parent = parent
        self.board = board
        self.state_fn = state_fn
        self.started_at = time.time()
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._loop, daemon=True)

    def start(self) -> None:
        self.write()
        self._thread.start()

    def stop(self, final: dict | None = None) -> None:
        self._stop.set()
        self._thread.join(timeout=5)
        self.write(final)

    def write(self, final: dict | None = None) -> None:
        payload = {
            "updated_at": C.now_iso(),
            "pid": os.getpid(),
            "elapsed": round(time.time() - self.started_at, 1),
            "skill_fingerprint": C.skill_fingerprint(),
            "running": self.board.snapshot(),
        }
        payload.update(self.state_fn())
        if final is not None:
            payload.update(final)
        C.write_json(heartbeat_path(self.parent), payload)

    def _loop(self) -> None:
        while not self._stop.wait(HEARTBEAT_SECONDS):
            self.write()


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
        self.last_tool_progress = time.time()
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
        # thinking 一直刷但没有任何落地动作，是另一种卡住
        if any(token in text for token in ('"type":"assistant"', '"type":"tool_use"',
                                           '"type":"result"')):
            self.last_tool_progress = time.time()

    def snapshot(self, started: float) -> dict:
        now = time.time()
        return {"elapsed": round(now - started, 1), "idle": round(now - self.last_progress, 1),
                "idle_tool": round(now - self.last_tool_progress, 1),
                "tool_uses": self.tool_uses, "retries": self.retries, "stream_bytes": self.bytes}


def wait_side(parent: Path, task: dict, side: str, *, timeout: int, since: float | None = None,
              stall_seconds: int = 0, retry_budget: int = 0,
              tool_stall_seconds: int = 0, progress_hook=None) -> dict:
    """等这一侧跑完。

    `since` 是本次启动的时间戳：比它旧的 round-1.exitcode 属于上一轮残留的进程，
    不能拿来当作本轮已结束的证据。
    `stall_seconds` 是判死线：这么久没有任何干活事件就认为这一轮卡住了；
    `retry_budget` 是重试预算：一轮里累计这么多 api_retry 就认为网关这会儿不可用，
    两种都提前结束，不等满 timeout。
    `tool_stall_seconds` 是另一种卡住：thinking 一直在刷，但这么久没有一次
    assistant / tool_use / result 落地动作。
    `progress_hook` 每轮 poll 都会被调一次，用来把进度写进心跳。
    """
    folder = task["子文件夹名称"]
    paths = side_paths(parent, folder, side)
    started = time.time()
    deadline = started + timeout
    watcher = StreamWatcher(paths["stream"])
    while time.time() < deadline:
        watcher.poll()
        if progress_hook:
            progress_hook(watcher.snapshot(started))
        if paths["exitcode"].exists() and (since is None or paths["exitcode"].stat().st_mtime >= since):
            text = paths["exitcode"].read_text(encoding="utf-8").strip() or "-1"
            return {"folder": folder, "side": side, "exit_code": int(text),
                   "progress": watcher.snapshot(started)}
        if stall_seconds and time.time() - watcher.last_progress > stall_seconds:
            return {"folder": folder, "side": side, "exit_code": None, "stalled": True,
                    "progress": watcher.snapshot(started)}
        if tool_stall_seconds and time.time() - watcher.last_tool_progress > tool_stall_seconds:
            return {"folder": folder, "side": side, "exit_code": None, "stalled": True,
                    "stall_reason": "thinking_only", "progress": watcher.snapshot(started)}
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


# ---------------------------------------------------------------- 失败分类

def stream_tail(path: Path, limit: int = 40000) -> str:
    """取流式输出尾部，用来认网关 / 网络类故障。"""
    try:
        with path.open("rb") as handle:
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            handle.seek(max(0, size - limit))
            return handle.read().decode("utf-8", "replace").lower()
    except OSError:
        return ""


def infra_marker(text: str) -> str:
    lowered = (text or "").lower()
    for marker in INFRA_MARKERS:
        if marker in lowered:
            return marker
    return ""


def classify_failure(record: dict, finished: dict, tail: str) -> tuple[str, str]:
    """把一轮失败分成三类：infra（等网关）/ push（只重推）/ model（重跑模型）。

    返回 (kind, fingerprint)。infra 不计入模型失败次数，push 也不重跑模型。
    """
    verdict = str(record.get("verdict") or "unknown")
    marker = infra_marker(tail)
    progress = finished.get("progress") or {}
    retries = int(progress.get("retries") or 0)
    tool_uses = int(progress.get("tool_uses") or 0)
    exit_code = finished.get("exit_code")
    # 交接网络的失败：推送预检 / 回读 / 进度里全是重试
    if verdict == "push_failed":
        return "push", f"push|{marker or 'network'}"
    if marker or verdict == "gateway_degraded":
        return "infra", f"infra|{marker or 'gateway_degraded'}"
    if verdict == "environment_failed" and tool_uses == 0 and retries >= 5:
        return "infra", f"infra|no_tool_use_retries={retries}"
    if verdict == "stalled" and retries >= DEFAULT_RETRY_BUDGET:
        return "infra", f"infra|stalled_retries={retries}"
    return "model", f"model|{verdict}|exit={exit_code}"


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
    ], timeout=300)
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

    pushed = push_head(workspace, branch, sha)
    if not pushed.get("ok"):
        out["error"] = pushed["error"]
        return out
    repo_url = repo_entry.get("repo_url", "").rstrip("/")
    out.update({
        "remote_sha": pushed["remote_sha"],
        "permalink": f"{repo_url}/commit/{sha}" if repo_url else "",
        "ok": True,
    })
    save_side_state(parent, folder, side, {
        "status": "pushed", "commit": sha, "branch": branch,
        "permalink": out["permalink"], "pushed_at": C.now_iso(),
    })
    return out


def push_head(workspace: Path, branch: str, sha: str) -> dict:
    """push + 回读比对远端 SHA，失败只返回错误，不抛。"""
    dry = C.run_command(["git", "-C", str(workspace), "push", "--dry-run", "origin", f"HEAD:{branch}"],
                        timeout=180)
    if dry.returncode != 0:
        return {"ok": False, "error": f"push 预检失败: {(dry.stderr or dry.stdout).strip()[:300]}"}

    last_error = ""
    for delay in (3, 6, 12):
        pushed = C.run_command(["git", "-C", str(workspace), "push", "origin", f"HEAD:{branch}"],
                               timeout=180)
        if pushed.returncode == 0:
            break
        last_error = (pushed.stderr or pushed.stdout).strip()[:300]
        time.sleep(delay)
    else:
        return {"ok": False, "error": f"push 失败（重试 3 次）: {last_error}"}

    remote = C.run_command(["git", "-C", str(workspace), "ls-remote", "origin", f"refs/heads/{branch}"],
                           timeout=120)
    remote_sha = remote.stdout.strip().split()[0] if remote.stdout.strip() else ""
    if remote_sha != sha:
        return {"ok": False,
                "error": f"回读校验失败：远端 {remote_sha or '(空)'} 与本地 {sha} 不一致"}
    return {"ok": True, "remote_sha": remote_sha}


def push_only(parent: Path, task: dict, side: str, *, execute: bool = True) -> dict:
    """模型那一轮已经跑完并且提交过，只把推送重做一遍，不重跑模型。"""
    folder = task["子文件夹名称"]
    manifest = C.load_manifest(parent)
    branch = manifest.get(f"branch_{side.lower()}") or side
    base_commit = manifest.get("base_commit", "")
    workspace = C.task_paths(parent, folder)[f"workspace{side}"]
    out: dict = {"folder": folder, "side": side, "branch": branch, "ok": False}
    head = C.git_head(workspace) if (workspace / ".git").exists() else ""
    if not head or head == base_commit:
        out["error"] = "工作区里没有可推送的提交，属于无效轮，应重跑"
        out["invalid_round"] = "no_changes"
        return out
    if not execute:
        out.update({"dry_run": True, "commit": head, "plan": "重推已有提交并回读校验"})
        return out
    pushed = push_head(workspace, branch, head)
    if not pushed.get("ok"):
        out["error"] = pushed["error"]
        return out
    repo_url = _repo_url(manifest, folder).rstrip("/")
    out.update({"commit": head, "remote_sha": pushed["remote_sha"], "ok": True,
                "permalink": f"{repo_url}/commit/{head}" if repo_url else ""})
    save_side_state(parent, folder, side, {
        "status": "pushed", "commit": head, "branch": branch,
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
    if getattr(args, "watch", False):
        return watch_status(parent, args)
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
            item[f"{side}_attempts"] = len(load_attempts(parent, folder, side))
            item[f"{side}_minutes"] = round(
                sum(float(rec.get("seconds") or 0.0)
                    for rec in load_attempts(parent, folder, side)) / 60, 1)
            item[f"{side}_reason"] = side_state.get("reason", "")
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


def status_line(parent: Path, task: dict, hb_running: dict[str, dict]) -> str:
    """一行一个侧：状态、第几轮、跑了多久、空闲多久。"""
    folder = task["子文件夹名称"]
    cells = []
    for side in C.SIDES:
        key = unit_key(task, side)
        state = load_side_state(parent, folder, side)
        status = state.get("status", "未跑")
        live = hb_running.get(key) or {}
        if live:
            status = f"running(第{live.get('attempt', '?')}轮)"
        extra = ""
        if live:
            extra = f"{live.get('elapsed', 0)}s/空闲{live.get('idle', 0)}s"
        elif state.get("reason"):
            extra = str(state["reason"])[:28]
        cells.append(f"{side}:{status}{(' ' + extra) if extra else ''}")
    return f"{task['编号']:>3} {folder:<26} " + " | ".join(cells)


def watch_status(parent: Path, args) -> None:
    """终端里盯着看：谁在跑、跑到哪、谁被 defer 了。Ctrl-C 退出。"""
    interval = max(5, int(getattr(args, "interval", 20) or 20))
    print(f"[status --watch] {parent}，每 {interval} 秒刷新一次，Ctrl-C 退出", flush=True)
    try:
        while True:
            tasks = [t for t in C.select_tasks(parent, C.parse_range(args.range) if args.range else None)
                     if not C.is_skipped(t)]
            heartbeat = C.read_json(heartbeat_path(parent), {}) or {}
            running = {item.get("folder", "") + "-" + item.get("side", ""): item
                       for item in (heartbeat.get("running") or [])}
            if sys.stdout.isatty():
                print("\033[2J\033[H", end="")
            print(f"== {C.now_iso()} 在跑 {len(running)} 侧 "
                  f"已用 {heartbeat.get('elapsed', 0)}s "
                  f"deferred {len(heartbeat.get('deferred') or [])} ==", flush=True)
            for task in tasks:
                print(status_line(parent, task, running), flush=True)
            if heartbeat.get("deferred"):
                print(f"deferred: {heartbeat['deferred']}", flush=True)
            reason_todo = C.read_json(Path(parent) / "runs" / "reason-todo.json", {}) or {}
            if reason_todo.get("pending"):
                print(f"待写理由: {[item['folder'] for item in reason_todo['pending']]}", flush=True)
            time.sleep(interval)
    except KeyboardInterrupt:
        print("[status --watch] 退出", flush=True)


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


def unit_key(task: dict, side: str) -> str:
    return f"{task['子文件夹名称']}-{side}"


def run_attempt(parent: Path, task: dict, side: str, args, attempt: int, *, post: bool,
                timeout: int, board: ProgressBoard | None = None, mode: str = "run") -> dict:
    """跑一轮，不负责重试也不负责排队。

    mode="run" 正常跑一轮 claude；mode="push" 只把已有的提交重推一遍，不重跑模型。
    返回里的 ok / verdict / seconds / kind / fingerprint 是调度器的判据。
    """
    folder = task["子文件夹名称"]
    started = time.time()
    if mode == "push":
        pushed = push_only(parent, task, side, execute=True)
        record = {"attempt": attempt, "mode": "push", "push": pushed,
                  "seconds": round(time.time() - started, 1), "ok": bool(pushed.get("ok")),
                  "verdict": "pushed" if pushed.get("ok") else "push_failed"}
        if not record["ok"]:
            kind, fingerprint = classify_failure(record, {}, "")
            record.update({"kind": kind, "fingerprint": fingerprint,
                           "error": pushed.get("error", "")})
        return record

    key_file = C.require_key_file(args.key_file)
    paths = C.task_paths(parent, folder)
    manifest = C.load_manifest(parent)
    base_commit = manifest.get("base_commit", "")
    repo_url = _repo_url(manifest, folder)

    settled, archived = {}, ""
    if attempt > 1:
        settled = settle_previous_attempt(parent, folder, side)
        archived = archive_attempt(parent, folder, side)
    C.seed_workspace(paths[f"origin{side}"], paths[f"workspace{side}"], base_commit, repo_url)
    save_side_state(parent, folder, side, {
        "folder": folder, "side": side, "number": task["编号"], "status": "seeded",
        "seeded_at": C.now_iso(), "attempt": attempt,
    })
    record: dict = {"attempt": attempt, "mode": "run", "archived": archived, "settled": settled}
    launch = launch_side(parent, task, side, image=args.image, key_file=key_file)
    record.update(launch)
    print(f"[{folder}-{side}] 第 {attempt} 轮起跑 {C.now_iso()}", flush=True)

    hook = None
    if board:
        board.set(folder, side, {"attempt": attempt, "phase": "running", "started_at": C.now_iso(),
                                 "elapsed": 0, "idle": 0, "tool_uses": 0, "retries": 0})

        def hook(snapshot: dict, _folder: str = folder, _side: str = side,
                 _attempt: int = attempt) -> None:
            board.patch(_folder, _side, {"phase": "running", "attempt": _attempt, **snapshot})

    finished = wait_side(parent, task, side, timeout=timeout,
                         since=launch.get("launched_at"),
                         stall_seconds=max(0, args.stall_minutes) * 60,
                         tool_stall_seconds=max(0, args.stall_minutes) * 60 * 2,
                         retry_budget=max(0, args.retry_budget), progress_hook=hook)
    record.update(finished)
    record["seconds"] = round(time.time() - started, 1)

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
    elif finished.get("exit_code") != 0:
        record["verdict"] = "environment_failed"
    elif not post:
        record.update({"verdict": "ran", "ok": True})
    else:
        collected = collect_side(parent, task, side, execute=True)
        record["collect"] = collected
        if not collected.get("ok"):
            record["verdict"] = "collect_failed"
        else:
            pushed = commit_and_push(parent, task, side, execute=True)
            record["push"] = pushed
            if pushed.get("ok"):
                record.update({"verdict": "pushed", "ok": True,
                               "commit": pushed.get("commit"),
                               "permalink": pushed.get("permalink")})
            elif pushed.get("invalid_round") == "no_changes":
                record["verdict"] = "no_changes"
                save_side_state(parent, folder, side,
                                {"status": "no_changes", "attempt": attempt})
            else:
                record["verdict"] = "push_failed"

    if not record.get("ok"):
        # stream 在侧目录下，不在 task_paths 里；直接用 task_paths 取会 KeyError，
        # 把每一次失败都误判成 crashed|KeyError。
        kind, fingerprint = classify_failure(
            record, finished, stream_tail(side_paths(parent, folder, side)["stream"])
        )
        record.update({"kind": kind, "fingerprint": fingerprint})
    if board:
        board.drop(folder, side)
    return record


def probe_gateway_quick(args) -> dict:
    """暂停期间的探活：一次 1 token 调用，别拿两次长超时堵住调度。"""
    try:
        key_file = C.require_key_file(args.key_file)
    except C.GsbError as exc:
        return {"ok": False, "reason": "key 文件有问题", "detail": str(exc)}
    return C.check_gateway(key_file, args.image, timeout=60)


class DownstreamRunner:
    """推送完成后滚动执行：录屏 → 事实卡 → 待写清单。

    跑在自己的线程里、串行执行，不跟 claude 抢并发（录屏本来就要求串行）。
    一侧录屏失败只记下来继续下一个，不让整批停在半路。
    """

    def __init__(self, parent: Path, tasks: dict, args) -> None:
        self.parent = parent
        self.tasks = tasks
        self.args = args
        self.ready: list[str] = []
        self.results: list[dict] = []
        self.reason_ready: list[dict] = []
        self._pushed: dict[str, set[str]] = {}
        self._queued: set[str] = set()
        self._queue: deque[str] = deque()
        self._lock = threading.Lock()
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._loop, daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self, timeout: float = 1800.0) -> None:
        self._stop.set()
        self._wake.set()
        self._thread.join(timeout=timeout)

    def note_pushed(self, folder: str, side: str) -> None:
        with self._lock:
            self._pushed.setdefault(folder, set()).add(side)
            if self._pushed[folder] >= set(C.SIDES) and folder not in self._queued:
                self._queued.add(folder)
                self._queue.append(folder)
        self._wake.set()

    def pending_reason(self) -> list[dict]:
        return list(self.reason_ready)

    def _loop(self) -> None:
        while True:
            with self._lock:
                folder = self._queue.popleft() if self._queue else None
            if folder is None:
                if self._stop.is_set():
                    return
                self._wake.wait(5)
                self._wake.clear()
                continue
            try:
                self._process(folder)
            except Exception as exc:  # noqa: BLE001 - 下游失败不能拖垮整批
                self.results.append({"folder": folder, "error": str(exc)[:300]})
                print(f"[downstream] {folder} 处理失败：{str(exc)[:200]}", flush=True)

    def _process(self, folder: str) -> None:
        import gsb_facts as FACTS
        import gsb_recorder as REC

        task = self.tasks[folder]
        started = time.time()
        entry: dict = {"folder": folder, "recording": {}, "facts": ""}
        for side in C.SIDES:
            target = C.side_dir(self.parent, folder, side, "records") / "recording.mp4"
            if target.exists() and not self.args.rerun:
                entry["recording"][side] = "已有"
                continue
            try:
                info = REC.record_side(self.parent, task, side, execute=True)
                entry["recording"][side] = {
                    "ok": bool(info.get("recording")),
                    "duration": (info.get("recording") or {}).get("duration"),
                    "size_ok": info.get("size_ok"),
                    "page_error": info.get("page_error", ""),
                }
            except Exception as exc:  # noqa: BLE001 - 这一侧录屏失败不影响下一侧
                entry["recording"][side] = f"failed: {str(exc)[:200]}"
                # 录屏失败只留 attempt，不覆盖已有的合格 recording.json 与 mp4
                REC.note_failed_attempt(self.parent, folder, side, str(exc))
                print(f"[downstream] {folder}-{side} 录屏失败：{str(exc)[:160]}", flush=True)
        try:
            facts = FACTS.build_facts(self.parent, task)
            C.write_json(C.task_paths(self.parent, folder)["verify"] / "round-1.facts.json", facts)
            entry["facts"] = "ok"
            self.reason_ready.append({"编号": task["编号"], "folder": folder})
            self._write_reason_todo()
        except Exception as exc:  # noqa: BLE001
            entry["facts"] = f"failed: {str(exc)[:200]}"
        entry["seconds"] = round(time.time() - started, 1)
        self.results.append(entry)
        print(f"[downstream] {folder} 完成：{entry['recording']} {entry['facts']}", flush=True)

    def _write_reason_todo(self) -> None:
        """三类都列出来：缺理由 / 事实卡过期 / 被闸门拦下。"""
        import gsb_reason as R

        try:
            R.write_reason_todo(Path(self.parent), list(self.tasks.values()))
        except Exception as exc:  # noqa: BLE001 - 清单写不出来不能拖垮批次
            C.write_json(Path(self.parent) / "runs" / "reason-todo.json", {
                "updated_at": C.now_iso(),
                "pending": sorted(self.pending_reason(), key=lambda item: item["编号"]),
                "error": str(exc)[:200],
            })


def run_batch(parent: Path, units: list[tuple[dict, str]], args, *, post: bool,
              downstream: bool = False) -> dict:
    """滚动调度：一轮一提交，失败侧排队尾，重推不重跑模型。"""
    started = time.time()
    deadline = started + max(0, args.batch_budget_minutes) * 60
    board = ProgressBoard()
    tasks_by_folder = {task["子文件夹名称"]: task for task, _ in units}
    results: dict[str, dict] = {}
    deferred: dict[str, str] = {}
    side_seconds: dict[str, float] = {}
    attempts_used: dict[str, int] = {}
    no_change_rounds: dict[str, int] = {}
    fingerprints: dict[str, list[str]] = {}
    infra_rounds: dict[str, int] = {}
    push_retries: dict[str, int] = {}
    pause_count = {"value": 0}
    pause = {"active": False, "until": 0.0, "last_probe": 0.0}
    queue: deque[tuple[dict, str, int, str]] = deque(
        (task, side, 1, "run") for task, side in units)
    running: dict = {}
    downstream_runner = (DownstreamRunner(parent, tasks_by_folder, args)
                         if downstream else None)

    def state_snapshot() -> dict:
        return {
            "phase": "running",
            "queued": len(queue),
            "running_count": len(running),
            "paused": pause["active"],
            "done": sorted(results),
            "deferred": sorted(deferred),
            "batch_deadline": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(deadline)),
        }

    heartbeat = Heartbeat(parent, board, state_snapshot)
    heartbeat.start()
    if downstream_runner:
        downstream_runner.start()

    def defer(task: dict, side: str, reason: str) -> None:
        key = unit_key(task, side)
        deferred[key] = reason
        C.kill_side_claude(C.container_name(task["子文件夹名称"], side))
        save_side_state(parent, task["子文件夹名称"], side,
                        {"status": "deferred", "reason": reason, "deferred_at": C.now_iso()})
        print(f"[{key}] 转 deferred：{reason}", flush=True)

    def try_resume() -> bool:
        now = time.time()
        if now < pause["last_probe"] + INFRA_PROBE_SECONDS:
            return False
        pause["last_probe"] = now
        probe = probe_gateway_quick(args)
        print(f"[pause] 探活: {probe}", flush=True)
        if probe.get("ok"):
            pause["active"] = False
            print("[pause] 网关已恢复，继续排队", flush=True)
            return True
        if now > pause["until"]:
            while queue:
                task, side, _attempt, _mode = queue.popleft()
                defer(task, side, "等网关恢复超过 2 小时")
        return False

    pool = ThreadPoolExecutor(max_workers=max(1, args.parallel))
    try:
        while queue or running:
            while queue and len(running) < max(1, args.parallel):
                if time.time() >= deadline:
                    while queue:
                        task, side, _attempt, _mode = queue.popleft()
                        defer(task, side, "整批预算到点，未启动")
                    break
                if pause["active"]:
                    break
                task, side, attempt, mode = queue.popleft()
                key = unit_key(task, side)
                used = side_seconds.get(key, 0.0)
                if used >= max(0, args.side_budget_minutes) * 60:
                    defer(task, side, f"单侧预算 {args.side_budget_minutes} 分钟用尽")
                    continue
                timeout = args.timeout if attempt == 1 else args.retry_timeout
                future = pool.submit(run_attempt, parent, task, side, args, attempt,
                                     post=post, timeout=timeout, board=board, mode=mode)
                running[future] = {"task": task, "side": side, "attempt": attempt,
                                   "mode": mode, "key": key}

            if not running:
                if not queue:
                    break
                if pause["active"]:
                    try_resume()
                    time.sleep(PAUSE_POLL_SECONDS)
                    continue
                # 兜底：不该出现"没在跑又没暂停"还排着队的情况，真出现就歇一下重试
                time.sleep(0.2)
                continue
            done, _ = wait(list(running), timeout=30, return_when=FIRST_COMPLETED)
            if not done:
                if pause["active"]:
                    try_resume()
                continue
            for future in done:
                info = running.pop(future)
                key, task, side = info["key"], info["task"], info["side"]
                try:
                    record = future.result()
                except Exception as exc:  # noqa: BLE001
                    record = {"attempt": info["attempt"], "mode": info["mode"], "seconds": 0.0,
                              "verdict": "crashed", "error": str(exc)[:300], "ok": False,
                              "kind": "model", "fingerprint": f"crashed|{type(exc).__name__}"}
                append_attempt_log(parent, task["子文件夹名称"], side, record)
                side_seconds[key] = side_seconds.get(key, 0.0) + float(record.get("seconds") or 0.0)
                if record.get("mode") != "push":
                    attempts_used[key] = attempts_used.get(key, 0) + 1
                print(f"[{key}] 第 {info['attempt']} 轮结束：{record.get('verdict')} "
                      f"{record.get('seconds')}s", flush=True)

                if record.get("ok"):
                    results[key] = record
                    if downstream_runner:
                        downstream_runner.note_pushed(task["子文件夹名称"], side)
                    continue

                kind = record.get("kind", "model")
                if kind == "push":
                    push_retries[key] = push_retries.get(key, 0) + 1
                    if push_retries[key] >= MAX_PUSH_RETRIES:
                        defer(task, side, f"推送连续失败 {push_retries[key]} 次")
                        continue
                    queue.append((task, side, info["attempt"] + 1, "push"))
                    continue
                if kind == "infra":
                    infra_rounds[key] = infra_rounds.get(key, 0) + 1
                    if infra_rounds[key] >= MAX_INFRA_ROUNDS:
                        defer(task, side,
                              f"连续 {infra_rounds[key]} 次撞上基础设施故障，先搁下等环境稳定")
                        continue
                    pause.update({"active": True, "until": time.time() + INFRA_PAUSE_MAX_SECONDS,
                                  "last_probe": time.time()})
                    pause_count["value"] += 1
                    if pause_count["value"] >= MAX_INFRA_PAUSES:
                        print("[pause] 整批暂停次数达到上限，剩余侧转 deferred", flush=True)
                        for queued_task, queued_side, _attempt, _mode in list(queue):
                            defer(queued_task, queued_side, "整批暂停次数达到上限")
                        queue.clear()
                        defer(task, side, "整批暂停次数达到上限")
                        continue
                    print(f"[{key}] 判定为基础设施故障，暂停开新轮，等网关恢复", flush=True)
                    queue.append((task, side, info["attempt"], "run"))
                    continue

                # 模型侧失败：同类连续多次就熔断，零改动另算
                seen = fingerprints.setdefault(key, [])
                seen.append(str(record.get("fingerprint") or "?"))
                if record.get("verdict") == "no_changes":
                    no_change_rounds[key] = no_change_rounds.get(key, 0) + 1
                    if no_change_rounds[key] >= C.MAX_NOCHANGE_ATTEMPTS:
                        defer(task, side, f"连续 {no_change_rounds[key]} 次没有任何代码变更")
                        continue
                elif len(seen) >= MAX_SAME_FAILURE and seen[-1] == seen[-2]:
                    defer(task, side, f"连续 {MAX_SAME_FAILURE} 次同类失败：{seen[-1]}")
                    continue
                if attempts_used.get(key, 0) >= C.MAX_ATTEMPTS_PER_SIDE:
                    defer(task, side, f"同一侧尝试次数达到上限 {C.MAX_ATTEMPTS_PER_SIDE}")
                    continue
                queue.append((task, side, info["attempt"] + 1, "run"))
    finally:
        pool.shutdown(wait=True)
        if downstream_runner:
            downstream_runner.stop()
        heartbeat.stop({"phase": "finished", "done": sorted(results), "deferred": sorted(deferred)})

    return {
        "skill_fingerprint": C.skill_fingerprint(),
        "results": results,
        "deferred": deferred,
        "downstream": downstream_runner.results if downstream_runner else [],
        "reason_todo": downstream_runner.pending_reason() if downstream_runner else [],
        "seconds": round(time.time() - started, 1),
    }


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
            already.append(unit_key(task, side))
            continue
        units.append((task, side))
    if not args.execute:
        C.print_json({"parent": str(parent), "dry_run": True, "units": len(units),
                      "parallel": args.parallel, "post": args.post,
                      "downstream": bool(getattr(args, "downstream", False)
                                         or getattr(args, "with_downstream", False)),
                      "timeout": args.timeout, "retry_timeout": args.retry_timeout,
                      "stall_minutes": args.stall_minutes,
                      "retry_budget": args.retry_budget,
                      "side_budget_minutes": args.side_budget_minutes,
                      "batch_budget_minutes": args.batch_budget_minutes,
                      "plan": [unit_key(t, s) for t, s in units],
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
    batch = run_batch(parent, units, args, post=args.post,
                      downstream=bool(getattr(args, "downstream", False)
                                      or getattr(args, "with_downstream", False)))
    results = list(batch["results"].values())
    C.print_json({"parent": str(parent), "already_pushed": already,
                  "preflight": preflight,
                  "elapsed_seconds": batch["seconds"],
                  "delivered": sorted(batch["results"]),
                  "deferred": batch["deferred"],
                  "downstream": batch["downstream"],
                  "reason_todo": batch["reason_todo"],
                  "failed": [r for r in results if not r.get("ok")],
                  "results": results})


def cmd_resume(args) -> None:
    """只把没交付的侧重新排一遍：deferred / failed / no_changes 都会被捡回来。"""
    parent = Path(args.parent).expanduser().resolve()
    tasks = [t for t in C.select_tasks(parent, C.parse_range(args.range) if args.range else None)
             if not C.is_skipped(t)]
    pending = []
    for task, side in _side_units(tasks, C.SIDES):
        state = load_side_state(parent, task["子文件夹名称"], side)
        if state.get("status") != "pushed":
            pending.append({"unit": unit_key(task, side),
                            "status": state.get("status", "未跑"),
                            "reason": state.get("reason", "")})
    args.resume = True
    if not args.execute:
        C.print_json({"parent": str(parent), "dry_run": True, "pending": pending})
        return
    print(f"[resume] 待补 {len(pending)} 侧：{[item['unit'] for item in pending]}", flush=True)
    cmd_run(args)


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
    # 子进程跑同一个子命令；只有 pipeline 自带下游（录屏 + 事实卡）
    command = args.command
    argv = [sys.executable, os.path.abspath(__file__), command]
    for key in ("parent", "range", "image", "key_file", "timeout", "retry_timeout",
                "stall_minutes", "retry_budget", "side_budget_minutes",
                "batch_budget_minutes"):
        value = getattr(args, key, None)
        if value:
            argv += [f"--{key.replace('_', '-')}", str(value)]
    if getattr(args, "post", False) and command != "pipeline":
        argv.append("--post")
    if getattr(args, "with_downstream", False) and command != "pipeline":
        argv.append("--with-downstream")
    argv += ["--parallel", str(args.parallel), "--execute",
             "--confirm", "PIPELINE" if command == "pipeline" else "RUN"]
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
    args.downstream = True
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
        p.add_argument("--timeout", type=int, default=DEFAULT_FIRST_TIMEOUT,
                       help="单侧第 1 轮的硬上限秒数")
        p.add_argument("--retry-timeout", type=int, default=DEFAULT_RETRY_TIMEOUT,
                       help="单侧第 2 轮起的硬上限秒数")
        p.add_argument("--stall-minutes", type=int, default=DEFAULT_STALL_MINUTES,
                       help="这么久没有任何干活事件就判这一轮卡住")
        p.add_argument("--retry-budget", type=int, default=DEFAULT_RETRY_BUDGET,
                       help="单轮累计这么多次 api_retry 就判网关这会儿不可用")
        p.add_argument("--side-budget-minutes", type=int, default=DEFAULT_SIDE_BUDGET_MINUTES,
                       help="单侧累计墙钟预算，超了转 deferred")
        p.add_argument("--batch-budget-minutes", type=int, default=DEFAULT_BATCH_BUDGET_MINUTES,
                       help="整批墙钟预算，到点不再开新轮")
        p.add_argument("--skip-preflight", action="store_true", help="跳过开跑前的网关探活")
        p.add_argument("--execute", action="store_true")
        p.add_argument("--confirm", default="")
        p.add_argument("--detach", action="store_true")

    for name in ("status", "seed", "run", "collect", "cleanup", "pipeline", "resume"):
        p = sub.add_parser(name)
        common(p)
        if name in ("run", "pipeline", "resume"):
            p.add_argument("--post", action="store_true", help="跑完就地收轨迹并推送")
            p.add_argument("--with-downstream", action="store_true",
                           help="推送完接着录屏 + 生成事实卡（pipeline 默认开）")
            p.add_argument("--rerun", action="store_true", help="已经推送过的也重跑")
        if name == "collect":
            p.add_argument("--skip-push", action="store_true")
        if name == "status":
            p.add_argument("--watch", action="store_true", help="持续刷新在跑进度")
            p.add_argument("--interval", type=int, default=20, help="--watch 的刷新间隔秒数")
    return parser


def main() -> None:
    args = build_parser().parse_args()
    command = args.command
    if getattr(args, "execute", False):
        # 跑的是哪一版脚本留个痕：改了脚本之后在跑的批次不会互相误判
        print(f"[skill] 脚本指纹 {C.skill_fingerprint()}（scripts/*.py）", flush=True)
    if command in ("run", "collect", "pipeline", "cleanup", "resume") and args.execute:
        expected = {"run": "RUN", "pipeline": "PIPELINE", "collect": "COLLECT",
                    "cleanup": "CLEANUP", "resume": "RUN"}[command]
        if args.confirm != expected:
            C.die(f"{command} --execute 需要 --confirm {expected}")
    handler = {
        "status": cmd_status, "seed": cmd_seed, "run": cmd_run, "collect": cmd_collect,
        "cleanup": cmd_cleanup, "pipeline": cmd_pipeline, "resume": cmd_resume,
    }[command]
    try:
        handler(args)
    except C.GsbError as exc:
        C.die(str(exc))


if __name__ == "__main__":
    main()
