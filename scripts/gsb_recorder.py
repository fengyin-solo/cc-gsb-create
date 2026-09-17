#!/usr/bin/env python3
"""录屏：终端启动段 + 页面功能段，合成 720p、90 秒以内的单文件。

三段式（见 references/recording.md）：
  1. 终端窗口录制启动命令（窗口录制，被其他窗口遮挡也能录到窗口自身内容）
  2. 无头浏览器录制页面功能演示（不占用用户桌面）
  3. ffmpeg 统一到 1280x720 并拼接

用法：
  python3 scripts/gsb_recorder.py plan  --parent <P> --range 1-21
  python3 scripts/gsb_recorder.py run   --parent <P> --range 1-21 --side both --execute
  python3 scripts/gsb_recorder.py check --parent <P> --range 1-21
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import shlex
import socket
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import gsb_common as C  # noqa: E402

TERMINAL_SECONDS = 14
PAGE_SEGMENT_MIN = 8
PAGE_SEGMENT_MAX = 70
TOTAL_MAX = 90
TARGET_W, TARGET_H = 1280, 720
DEFAULT_SETUP_TIMEOUT = 600       # 装依赖 / 起服务最多给 10 分钟
DEFAULT_RECORD_TIMEOUT = 900      # 单侧录屏总墙钟上限，超了记失败继续下一个
STARTUP_WAIT_SECONDS = 90         # 启动复核最多等这么久，还不起就判启动失败


# ---------------------------------------------------------------- 工具

def free_port(start: int) -> int:
    port = start
    while port < start + 200:
        with socket.socket() as sock:
            try:
                sock.bind(("127.0.0.1", port))
                return port
            except OSError:
                port += 1
    raise C.GsbError(f"从 {start} 起找不到空闲端口")


def probe_mp4(path: Path) -> dict:
    """读 mp4/mov 的 tkhd 与 mvhd，拿分辨率和时长。"""
    import struct

    data = path.read_bytes()
    info = {"width": 0, "height": 0, "duration": 0.0}

    def walk(buf: bytes, start: int, end: int) -> None:
        i = start
        while i + 8 <= end:
            size = struct.unpack(">I", buf[i:i + 4])[0]
            typ = buf[i + 4:i + 8].decode("latin-1")
            header = 8
            if size == 1:
                size = struct.unpack(">Q", buf[i + 8:i + 16])[0]
                header = 16
            if size < header or i + size > end:
                return
            if typ in ("moov", "trak", "mdia"):
                walk(buf, i + header, i + size)
            elif typ == "mvhd":
                p = i + header
                version = buf[p]
                if version == 0:
                    timescale, duration = struct.unpack(">II", buf[p + 12:p + 20])
                else:
                    timescale, duration = struct.unpack(">IQ", buf[p + 20:p + 32])
                if timescale:
                    info["duration"] = round(duration / timescale, 2)
            elif typ == "tkhd":
                width = struct.unpack(">I", buf[i + size - 8:i + size - 4])[0] / 65536
                height = struct.unpack(">I", buf[i + size - 4:i + size])[0] / 65536
                if width and height:
                    info["width"], info["height"] = int(width), int(height)
            i += size

    walk(data, 0, len(data))
    return info


def terminal_pid() -> int | None:
    """Terminal 的进程号。用进程号而不是进程名找窗口，中文系统里进程名是「终端」。"""
    result = C.run_command(["pgrep", "-x", "Terminal"])
    if result.returncode != 0:
        return None
    parts = result.stdout.split()
    return int(parts[0]) if parts else None


def find_window_by_title(pid: int, token: str) -> int | None:
    """按自定义标题反查 CGWindowID，这是 screencapture -l 要的那套编号。"""
    try:
        import Quartz
    except ImportError:
        return None
    windows = Quartz.CGWindowListCopyWindowInfo(Quartz.kCGWindowListOptionAll, Quartz.kCGNullWindowID)
    for window in windows:
        if window.get("kCGWindowOwnerPID") != pid:
            continue
        if token in str(window.get("kCGWindowName") or ""):
            return int(window.get("kCGWindowNumber"))
    return None


def parse_window_id(text: str) -> str:
    match = re.search(r"window id (\d+)", str(text))
    return match.group(1) if match else ""


def apple_window_ids(app_name: str) -> set[int]:
    return {int(x) for x in re.findall(r"\d+", osascript(f'tell application "{app_name}" to get id of every window'))}


def tab_tty(as_window_id: str) -> str:
    app = os.environ.get("GSB_TERMINAL_APP", "Terminal")
    return osascript(f'tell application "{app}" to get tty of tab 1 of window id {int(as_window_id)}').strip()


def stop_service(tty: str, port: int, *, timeout: float = 10.0) -> dict:
    """停掉本次录制起的服务，按终端会话停，不是按端口杀。

    录屏的启动命令可能拉起多个进程（例如前端 vite + 后端 node），它们都挂在录制窗口的
    tty 上。只停这个 tty 下的进程，既能全部收干净，也不会碰到用户自己的进程。
    """
    import signal

    if not tty:
        return {"stopped": [], "note": "拿不到终端 tty，跳过停服务"}
    listing = C.run_command(["ps", "-t", tty, "-o", "pid="])
    pids = [int(x) for x in listing.stdout.split() if x.strip().isdigit()]
    if not pids:
        return {"stopped": [], "note": f"tty {tty} 下没有进程"}
    for pid in pids:
        try:
            os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
    deadline = time.time() + timeout
    while time.time() < deadline:
        alive = [pid for pid in pids if _pid_alive(pid)]
        if not alive:
            break
        time.sleep(0.5)
    forced = []
    for pid in pids:
        if _pid_alive(pid):
            try:
                os.kill(pid, signal.SIGKILL)
                forced.append(pid)
            except ProcessLookupError:
                pass
    return {"stopped": pids, "forced": forced, "tty": tty,
            "port_released": not port_in_use(port)}


def port_in_use(port: int) -> bool:
    with socket.socket() as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind(("127.0.0.1", port))
            return False
        except OSError:
            return True


def wait_for_port(port: int, timeout: int = STARTUP_WAIT_SECONDS, interval: float = 2.0) -> bool:
    """等端口起来。起不来就返回 False，调用方负责把失败录下来，不做任何修复。"""
    deadline = time.time() + max(0, timeout)
    while time.time() < deadline:
        if port_in_use(port):
            return True
        time.sleep(interval)
    return port_in_use(port)


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except (ProcessLookupError, PermissionError):
        return False


def osascript(script: str) -> str:
    result = C.run_command(["osascript", "-e", script])
    return (result.stdout or result.stderr).strip()


def apple_script_string(text: str) -> str:
    """把一段文本安全地塞进 AppleScript 字符串字面量。

    不能用 json.dumps：AppleScript 不认 \\uXXXX 转义，中文路径会被原样当成
    反斜杠加 u 数字，`cd` 直接失败（实测过）。
    """
    return '"' + str(text).replace("\\", "\\\\").replace('"', '\\"') + '"'


def display_asleep() -> bool | None:
    """屏幕是不是睡着了。睡着时 screencapture 的视频模式会一直挂着，还不落文件。"""
    try:
        import Quartz
    except ImportError:
        return None
    try:
        return bool(Quartz.CGDisplayIsAsleep(Quartz.CGMainDisplayID()))
    except Exception:
        return None


def wake_display(seconds: int) -> dict:
    """录屏前把屏幕叫醒并按住，不然窗口录制会挂死。"""
    before = display_asleep()
    subprocess.Popen(["caffeinate", "-u", "-t", str(max(seconds, 30))],
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    time.sleep(2.0)
    return {"asleep_before": before, "asleep_after": display_asleep()}


# ---------------------------------------------------------------- 录制

def record_terminal(command: str, out_path: Path, seconds: int = TERMINAL_SECONDS) -> dict:
    """开一个终端窗口跑启动命令，同时用窗口录制拍下启动过程。

    只动自己开的那个窗口：do script 的返回值里带 AppleScript 窗口 id，
    再给这个窗口设一个唯一标题，用它反查 CGWindowID 做窗口录制；
    录完按 AppleScript 窗口 id 关掉，不会碰用户原有的终端窗口。
    """
    screen = wake_display(seconds + 30)
    terminal_app = os.environ.get("GSB_TERMINAL_APP", "Terminal")
    # 带上随机后缀：并发录制时两个窗口的标题不能撞
    token = f"GSB-REC-{os.getpid()}-{int(time.time())}-{uuid.uuid4().hex[:6]}"
    osascript(f'tell application "{terminal_app}" to activate')
    as_id = parse_window_id(osascript(f'tell application "{terminal_app}" to do script ""'))
    if not as_id:
        raise C.GsbError("拿不到新终端窗口的 AppleScript 窗口号")
    osascript(f'tell application "{terminal_app}" to set custom title of tab 1 of '
              f'window id {as_id} to "{token}"')
    time.sleep(1.0)
    pid = terminal_pid()
    wid = find_window_by_title(pid, token) if pid else None
    if not wid:
        close_terminal_window(as_id, token=token)
        raise C.GsbError(f"找不到标题是 {token} 的终端窗口，无法做窗口录制")
    recorder = subprocess.Popen([
        "screencapture", "-x", "-o", "-v", "-V", str(seconds), "-l", str(wid), str(out_path),
    ])
    time.sleep(1.0)
    osascript(f'tell application "{terminal_app}" to do script {apple_script_string(command)} '
              f'in tab 1 of window id {as_id}')
    tty = tab_tty(as_id)
    try:
        recorder.wait(timeout=seconds + 45)
    except subprocess.TimeoutExpired:
        recorder.kill()
        close_terminal_window(as_id, token=token)
        raise C.GsbError(
            f"窗口录制没有在 {seconds + 45} 秒内结束（屏幕睡眠时 screencapture 会一直挂着）"
        )
    if recorder.returncode != 0 or not out_path.exists():
        close_terminal_window(as_id, token=token)
        raise C.GsbError(f"screencapture 退出码 {recorder.returncode}，没有拿到 {out_path.name}")
    return {"window_id": wid, "as_window_id": as_id, "title_token": token,
            "tty": tty, "seconds": seconds, "screen": screen}


def close_terminal_window(as_window_id: str | None, *, token: str = "", attempts: int = 3) -> bool:
    """只关自己开的那一个终端窗口，绝不动用户原有的窗口。

    Terminal 的 close 是异步生效的，这里每关一次都回读窗口列表确认；
    关之前先给该 tab 发 exit，让 shell 先退出，避免卡在"进程仍在运行"的确认上。
    屏幕睡着的时候窗口根本不在桌面上，按窗口号关会静默失败，这时退回按自定义标题关，
    所以要把 token 一起传进来。
    """
    if not as_window_id:
        return False
    terminal_app = os.environ.get("GSB_TERMINAL_APP", "Terminal")
    target = int(as_window_id)
    refs = [f"(first window whose id is {target})"]
    if token:
        refs.append(f'(first window whose name contains "{token}")')
    for _ in range(attempts):
        osascript(f'tell application "{terminal_app}" to activate')
        for ref in refs:
            osascript(f'tell application "{terminal_app}" to try\n'
                      f'  do script "exit" in tab 1 of {ref}\n'
                      "end try")
            osascript(f'tell application "{terminal_app}" to try\n'
                      f'  close {ref} saving no\n'
                      "end try")
        deadline = time.time() + 5
        while time.time() < deadline:
            if target not in apple_window_ids(terminal_app):
                return True
            time.sleep(0.5)
    return False


def record_page(url: str, out_dir: Path, steps: list[dict]) -> Path:
    from playwright.sync_api import sync_playwright

    out_dir.mkdir(parents=True, exist_ok=True)
    started = time.time()
    with sync_playwright() as play:
        browser = play.chromium.launch(headless=True)
        context = browser.new_context(
            viewport={"width": TARGET_W, "height": TARGET_H},
            record_video_dir=str(out_dir),
            record_video_size={"width": TARGET_W, "height": TARGET_H},
        )
        page = context.new_page()
        page.goto(url, wait_until="load", timeout=60000)
        page.wait_for_timeout(1200)
        for step in steps or []:
            action = step.get("action")
            if action == "click":
                page.click(step["selector"], timeout=15000)
            elif action == "fill":
                page.fill(step["selector"], step.get("text", ""), timeout=15000)
            elif action in ("set_files", "upload"):
                files = step.get("files") or step.get("path") or step.get("text") or ""
                if isinstance(files, str):
                    files = [files]
                page.set_input_files(step["selector"], files, timeout=15000)
            elif action == "press":
                page.press(step.get("selector", "body"), step.get("key", "Enter"))
            elif action == "wait":
                page.wait_for_timeout(int(step.get("ms", 1000)))
            elif action == "wait_for":
                page.wait_for_selector(step["selector"], timeout=int(step.get("timeout", 20000)))
            page.wait_for_timeout(600)
        page.wait_for_timeout(1200)
        elapsed = time.time() - started
        if elapsed < PAGE_SEGMENT_MIN:
            page.wait_for_timeout(int((PAGE_SEGMENT_MIN - elapsed) * 1000))
        video = page.video.path()
        context.close()
        browser.close()
    target = out_dir / "page.webm"
    shutil.move(video, target)
    return target


def normalize(source: Path, target: Path, max_seconds: float | None = None) -> dict:
    ffmpeg = C.ffmpeg_path()
    cmd = [
        ffmpeg, "-y",
    ]
    if max_seconds:
        cmd += ["-t", str(max_seconds)]
    cmd += [
        "-i", str(source),
        "-vf", f"scale={TARGET_W}:{TARGET_H}:force_original_aspect_ratio=decrease,"
               f"pad={TARGET_W}:{TARGET_H}:-1:-1",
        "-r", "30", "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p",
        "-an", str(target),
    ]
    result = C.run_command(cmd)
    if result.returncode != 0:
        raise C.GsbError(f"转码失败: {(result.stderr or result.stdout).strip()[-300:]}")
    return probe_mp4(target)


def concat(parts: list[Path], target: Path) -> dict:
    ffmpeg = C.ffmpeg_path()
    with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False, encoding="utf-8") as handle:
        for part in parts:
            handle.write(f"file '{part}'\n")
        list_file = handle.name
    try:
        result = C.run_command([
            ffmpeg, "-y", "-f", "concat", "-safe", "0", "-i", list_file,
            "-c", "copy", str(target),
        ])
        if result.returncode != 0:
            raise C.GsbError(f"拼接失败: {(result.stderr or result.stdout).strip()[-300:]}")
    finally:
        os.unlink(list_file)
    return probe_mp4(target)


def load_plan(parent: Path, folder: str) -> dict:
    path = C.task_paths(parent, folder)["verify"] / "recording-plan.json"
    if not path.exists():
        raise C.GsbError(f"缺少录制方案 {path}（需要 serve_cmd 与 url）")
    return C.read_json(path, {}) or {}


def record_side(parent: Path, task: dict, side: str, *, execute: bool,
                setup_timeout: int = DEFAULT_SETUP_TIMEOUT,
                total_timeout: int = DEFAULT_RECORD_TIMEOUT) -> dict:
    folder = task["子文件夹名称"]
    records = C.side_dir(parent, folder, side, "records")
    records.mkdir(parents=True, exist_ok=True)
    target = records / "recording.mp4"
    plan = load_plan(parent, folder)
    port = free_port(C.SIDE_PORT_BASE[side] + task["编号"])
    serve_cmd = str(plan.get("serve_cmd", "")).replace("{port}", str(port))
    url = str(plan.get("url", f"http://127.0.0.1:{port}/")).replace("{port}", str(port))
    entry = {"folder": folder, "side": side, "port": port, "url": url, "target": str(target)}
    if not execute:
        entry["dry_run"] = True
        entry["serve_cmd"] = serve_cmd
        return entry
    if not serve_cmd:
        raise C.GsbError(f"{folder} 的录制方案里没有 serve_cmd")

    started = time.time()
    try:
        return _record_side_body(parent, task, side, plan, entry, records, target,
                                 serve_cmd, url, port, setup_timeout, total_timeout)
    except Exception as exc:  # noqa: BLE001 - 失败要落盘，别把整批带停
        entry.setdefault("failed_reason", str(exc)[:400])
        entry["seconds"] = round(time.time() - started, 1)
        C.write_json(records / "recording.json", entry)
        raise


def _record_side_body(parent: Path, task: dict, side: str, plan: dict, entry: dict,
                      records: Path, target: Path, serve_cmd: str, url: str, port: int,
                      setup_timeout: int, total_timeout: int) -> dict:
    started = time.time()
    folder = task["子文件夹名称"]
    workspace = C.task_paths(parent, folder)[f"workspace{side}"]
    setup_cmd = str(plan.get("setup_cmd", "")).strip()
    setup_failed = ""
    if setup_cmd:
        prepared = C.run_command(["bash", "-lc", setup_cmd], cwd=workspace, timeout=setup_timeout)
        entry["setup"] = {"cmd": setup_cmd, "rc": prepared.returncode,
                          "tail": (prepared.stdout or prepared.stderr)[-400:]}
        if prepared.returncode != 0:
            # 装依赖失败也照样把启动失败录下来，但不修代码、不重来
            setup_failed = f"setup_cmd 退出码 {prepared.returncode}: {entry['setup']['tail'][-200:]}"
            entry["startup_failed"] = setup_failed
            print(f"[{folder}-{side}] setup_cmd 失败，直接录启动失败片段：{setup_failed[:160]}",
                  flush=True)
    command = f"cd {shlex.quote(str(workspace))} && {serve_cmd}"
    work = records / "segments"
    work.mkdir(exist_ok=True)
    # screencapture 不肯覆盖已存在的目标文件（实测 rc=1，Failed to save to final location），
    # 所以每次录之前先把上一轮的分段清掉。
    for stale in ("start.mov", "page.webm", "start-720p.mp4", "page-720p.mp4"):
        (work / stale).unlink(missing_ok=True)
    start_seg = work / "start.mov"
    terminal = record_terminal(command, start_seg)
    # 启动复核：端口没起来就到此为止，不修代码也不重来，录到的就是失败现场
    listening = wait_for_port(port)
    entry["startup"] = {"port": port, "listening": listening, "wait_seconds": STARTUP_WAIT_SECONDS}
    if not listening and not setup_failed:
        entry["startup_failed"] = f"启动命令跑完，{port} 端口没有监听，服务没起来"
    page_seg = None
    if not listening:
        entry.setdefault("startup_failed", "服务没起来，跳过页面段")
    else:
        try:
            page_seg = record_page(url, work, plan.get("steps", []))
        except Exception as exc:  # noqa: BLE001 - 页面打不开也要留下证据
            entry["page_error"] = str(exc)[:300]
            page_seg = None

    parts = [normalize(start_seg, work / "start-720p.mp4")]
    if page_seg:
        parts.append(normalize(page_seg, work / "page-720p.mp4", max_seconds=PAGE_SEGMENT_MAX))
    total = parts[0]["duration"] + (parts[1]["duration"] if len(parts) > 1 else 0)
    if total > TOTAL_MAX and page_seg:
        parts = parts[:1]
    concat([work / "start-720p.mp4"] + ([work / "page-720p.mp4"] if page_seg else []), target)
    info = probe_mp4(target)
    entry.update({"recording": info, "over_limit": info["duration"] > TOTAL_MAX,
                  "size_ok": (info["width"], info["height"]) == (TARGET_W, TARGET_H)})
    try:
        entry["service"] = stop_service(terminal.get("tty", ""), port)
    finally:
        entry["window_closed"] = close_terminal_window(
            terminal.get("as_window_id"), token=terminal.get("title_token", ""))
    entry["seconds"] = round(time.time() - started, 1)
    if entry.get("startup_failed"):
        entry["failed_reason"] = entry["startup_failed"]
        print(f"[{folder}-{side}] 启动失败已录下，不再重试也不改代码："
              f"{str(entry['startup_failed'])[:160]}", flush=True)
    if entry["seconds"] > total_timeout:
        entry["failed_reason"] = f"单侧录屏用了 {entry['seconds']} 秒，超过上限 {total_timeout} 秒"
    C.write_json(records / "recording.json", entry)
    return entry


# ---------------------------------------------------------------- 子命令

def cmd_plan(args) -> None:
    parent = Path(args.parent).expanduser().resolve()
    tasks = C.select_tasks(parent, C.parse_range(args.range) if args.range else None)
    rows = []
    for task in tasks:
        if C.is_skipped(task):
            continue
        folder = task["子文件夹名称"]
        plan_path = C.task_paths(parent, folder)["verify"] / "recording-plan.json"
        rows.append({"编号": task["编号"], "folder": folder, "plan_exists": plan_path.exists()})
    C.print_json({"parent": str(parent), "tasks": rows,
                  "missing": [r["编号"] for r in rows if not r["plan_exists"]]})


def cmd_run(args) -> None:
    parent = Path(args.parent).expanduser().resolve()
    tasks = C.select_tasks(parent, C.parse_range(args.range) if args.range else None)
    sides = C.SIDES if args.side == "both" else (args.side,)
    units = []
    for task in tasks:
        if C.is_skipped(task):
            continue
        for side in sides:
            if not _wanted(parent, task, side, args):
                continue
            units.append((task, side))

    def run_one(task: dict, side: str) -> dict:
        try:
            return record_side(parent, task, side, execute=args.execute,
                               setup_timeout=args.setup_timeout,
                               total_timeout=args.total_timeout)
        except Exception as exc:  # noqa: BLE001 - 一侧录屏失败不拖累下一侧
            return {"编号": task["编号"], "folder": task["子文件夹名称"], "side": side,
                    "error": str(exc)[:300], "ok": False}

    results: list[dict] = []
    if args.execute and args.parallel > 1:
        from concurrent.futures import ThreadPoolExecutor

        with ThreadPoolExecutor(max_workers=args.parallel) as pool:
            for entry in pool.map(lambda unit: run_one(*unit), units):
                results.append(entry)
                print(f"录屏 {len(results)}: {entry}", flush=True)
    else:
        for task, side in units:
            entry = run_one(task, side)
            results.append(entry)
            print(f"录屏 {len(results)}: {entry}", flush=True)
    C.print_json({"parent": str(parent), "execute": args.execute,
                  "parallel": args.parallel if args.execute else 1,
                  "planned": len(units), "results": results,
                  "bad": [r for r in results if r.get("ok") is False or r.get("error")]})


def _wanted(parent: Path, task: dict, side: str, args) -> bool:
    """--only-missing 只补缺的；--retry-failed 只补缺的与上次失败的。

    启动失败（startup_failed）算产物事实，默认不自动补录：修好再录就换了产物。
    确实要重录得显式加 --retry-startup-failed。
    """
    if not (getattr(args, "only_missing", False) or getattr(args, "retry_failed", False)):
        return True
    folder = task["子文件夹名称"]
    records = C.side_dir(parent, folder, side, "records")
    target = records / "recording.mp4"
    if not target.exists():
        return True
    if getattr(args, "retry_failed", False):
        info = C.read_json(records / "recording.json", {}) or {}
        if info.get("startup_failed") and not getattr(args, "retry_startup_failed", False):
            return False
        return bool(info.get("failed_reason"))
    return False


def cmd_check(args) -> None:
    parent = Path(args.parent).expanduser().resolve()
    tasks = C.select_tasks(parent, C.parse_range(args.range) if args.range else None)
    rows = []
    for task in tasks:
        if C.is_skipped(task):
            continue
        folder = task["子文件夹名称"]
        for side in C.SIDES:
            records = C.side_dir(parent, folder, side, "records")
            path = records / "recording.mp4"
            log = C.read_json(records / "recording.json", {}) or {}
            if not path.exists():
                rows.append({"folder": folder, "side": side, "missing": True,
                             "failed_reason": log.get("failed_reason", "")})
                continue
            info = probe_mp4(path)
            rows.append({
                "folder": folder, "side": side, "duration": info["duration"],
                "size": f"{info['width']}x{info['height']}",
                "failed_reason": log.get("failed_reason", ""),
                "startup_failed": log.get("startup_failed", ""),
                "note": ("产物起不来，按事实写进理由，不要修好再补录"
                         if log.get("startup_failed") else ""),
                "ok": (info["duration"] <= TOTAL_MAX
                       and (info["width"], info["height"]) == (TARGET_W, TARGET_H)
                       and not log.get("failed_reason")),
            })
    C.print_json({"parent": str(parent), "results": rows,
                  "bad": [r for r in rows if r.get("missing") or not r.get("ok")]})


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="CC GSB 录屏")
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("plan", "run", "check"):
        p = sub.add_parser(name)
        p.add_argument("--parent", required=True)
        p.add_argument("--range", default="")
        if name == "run":
            p.add_argument("--side", choices=["A", "B", "both"], default="both")
            p.add_argument("--parallel", type=int, default=1,
                           help="并发录制数，默认 1（串行，最稳）")
            p.add_argument("--only-missing", action="store_true", help="只补缺录屏的侧")
            p.add_argument("--retry-failed", action="store_true", help="只补缺的与上次失败的")
            p.add_argument("--retry-startup-failed", action="store_true",
                           help="连产物起不来的也重录（默认不重录，按事实写进理由）")
            p.add_argument("--setup-timeout", type=int, default=DEFAULT_SETUP_TIMEOUT,
                           help="setup_cmd 的秒级上限")
            p.add_argument("--total-timeout", type=int, default=DEFAULT_RECORD_TIMEOUT,
                           help="单侧录屏的总墙钟上限")
            p.add_argument("--execute", action="store_true")
            p.add_argument("--confirm", default="")
    return parser


def main() -> None:
    args = build_parser().parse_args()
    if args.command == "run" and args.execute and args.confirm != "RECORD":
        C.die("录屏 --execute 需要 --confirm RECORD")
    handler = {"plan": cmd_plan, "run": cmd_run, "check": cmd_check}[args.command]
    try:
        handler(args)
    except C.GsbError as exc:
        C.die(str(exc))


if __name__ == "__main__":
    main()
