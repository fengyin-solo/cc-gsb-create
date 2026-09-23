#!/usr/bin/env python3
"""录屏：终端启动段 + 页面功能段，合成 720p、90 秒以内的单文件。

三段式（见 references/recording.md）：
  1. PTY 录制启动命令与真实输出（默认不打开终端窗口；可切回旧窗口录制）
  2. 无头浏览器录制页面功能演示（不占用用户桌面）
  3. ffmpeg 统一到 1280x720 并拼接

用法：
  python3 scripts/gsb_recorder.py plan  --parent <P> --range 1-21
  python3 scripts/gsb_recorder.py run   --parent <P> --range 1-21 --side both --execute
  python3 scripts/gsb_recorder.py check --parent <P> --range 1-21
"""

from __future__ import annotations

import argparse
import html
import json
import os
import plistlib
import pty
import re
import select
import signal
import shutil
import shlex
import socket
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import gsb_common as C  # noqa: E402

TERMINAL_SECONDS = 14             # 固定录制模式的时长，也是启动段的最短时长
TERMINAL_MIN_SECONDS = 10         # 自适应录制时至少录这么久，避免只有一闪而过
TERMINAL_MAX_SECONDS = 50         # 启动段压完以后的上限，给页面段留够时间
PAGE_SEGMENT_MIN = 8
PAGE_SEGMENT_MAX = 70
TOTAL_MAX = 90
TARGET_W, TARGET_H = 1280, 720
DEFAULT_SETUP_TIMEOUT = 600       # 装依赖 / 起服务最多给 10 分钟
DEFAULT_RECORD_TIMEOUT = 900      # 单侧录屏总墙钟上限，超了记失败继续下一个
STARTUP_WAIT_SECONDS = 150        # 启动复核最多等这么久，还不起就判启动失败
MIN_TERMINAL_SEGMENT = 8          # 收上来的启动段短于这个数就不算合格
SETUP_FAILED_TERMINAL_SECONDS = TERMINAL_SECONDS  # setup 没过就别再等 150 秒启动
MAX_AUTO_RECORD_ATTEMPTS = 3      # 同一侧自动重录到这个次数就停手，交人工判断
HEADLESS_SCREEN_LINES = 400       # 无窗口终端只保留最近这么多行，避免长日志撑爆页面

ANSI_RE = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07]*(?:\x07|\x1b\\)|[@-_])")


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


def _descendants(root: int) -> set[int]:
    """按父子关系收集某个进程的全部后代，不碰它自己和祖先。"""
    found: set[int] = set()
    frontier = [root]
    while frontier:
        parent = frontier.pop()
        listing = C.run_command(["pgrep", "-P", str(parent)])
        for token in listing.stdout.split():
            if not token.strip().isdigit():
                continue
            pid = int(token)
            if pid in found:
                continue
            found.add(pid)
            frontier.append(pid)
    return found


def stop_service(tty: str, port: int, *, timeout: float = 10.0, shell_pid: int = 0) -> dict:
    """停掉本次录制起的服务，按终端会话停，不是按端口杀。

    录屏的启动命令可能拉起多个进程（例如前端 vite + 后端 node），它们都挂在录制窗口的
    tty 上。只停这个 tty 下的进程，既能全部收干净，也不会碰到用户自己的进程。

    传了 `shell_pid` 就只停这个 shell 的后代（外加后端 pid 文件里那个），
    把 shell 留着让它走到 exit 0，窗口随干净退出自动关闭。
    """
    import signal

    if not tty:
        return {"stopped": [], "note": "拿不到终端 tty，跳过停服务"}
    if shell_pid:
        pids = sorted(_descendants(shell_pid))
        backend_pid_file = Path(f"/tmp/gsb-api-{port}.pid")
        if backend_pid_file.exists():
            try:
                backend_pid = int(backend_pid_file.read_text().strip())
            except ValueError:
                backend_pid = 0
            if backend_pid and _pid_alive(backend_pid) and backend_pid not in pids:
                pids.append(backend_pid)
    else:
        listing = C.run_command(["ps", "-t", tty, "-o", "pid="])
        pids = [int(x) for x in listing.stdout.split() if x.strip().isdigit()]
    if not pids:
        return {"stopped": [], "note": f"tty {tty} 下没有要停的进程", "shell_kept": shell_pid}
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
    # 第一遍杀完还会剩新拉起的子进程（例如 vite 起完再拉 esbuild），再按同一限定范围收一遍。
    # 传了 shell_pid 就只收它的后代，别把 shell 一起杀了，那个窗口要随干净退出自己关。
    for _ in range(3):
        if shell_pid:
            rest = sorted(pid for pid in _descendants(shell_pid) if _pid_alive(pid))
        else:
            rest = [int(x) for x in C.run_command(["ps", "-t", tty, "-o", "pid="]).stdout.split()
                    if x.strip().isdigit()]
        if not rest:
            break
        for pid in rest:
            try:
                os.kill(pid, signal.SIGKILL)
                forced.append(pid)
            except ProcessLookupError:
                pass
        time.sleep(0.5)
    if shell_pid:
        leftovers = sorted(pid for pid in _descendants(shell_pid) if _pid_alive(pid))
    else:
        leftovers = [int(x) for x in C.run_command(["ps", "-t", tty, "-o", "pid="]).stdout.split()
                     if x.strip().isdigit()]
    return {"stopped": pids, "forced": forced, "tty": tty, "shell_kept": shell_pid,
            "leftovers": leftovers, "port_released": not port_in_use(port)}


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


def process_group_pids(pgid: int) -> list[int]:
    """列出一个进程组里的进程；headless 模式用它核对服务是否收干净。"""
    result = C.run_command(["ps", "-axo", "pid=,pgid="], timeout=20)
    pids = []
    for line in (result.stdout or "").splitlines():
        parts = line.split()
        if len(parts) != 2 or not all(part.isdigit() for part in parts):
            continue
        pid, group = (int(part) for part in parts)
        if group == pgid:
            pids.append(pid)
    return sorted(pids)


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


def screen_locked() -> bool:
    """锁屏时 screencapture 会一直挂着，先问清楚。"""
    try:
        import Quartz
    except ImportError:
        return False
    session = Quartz.CGSessionCopyCurrentDictionary() or {}
    return bool(session.get("CGSSessionScreenIsLocked"))


def wake_display(seconds: int) -> dict:
    """录屏前把屏幕叫醒并按住，不然窗口录制会挂死。"""
    before = display_asleep()
    subprocess.Popen(["caffeinate", "-u", "-t", str(max(seconds, 30))],
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    time.sleep(2.0)
    return {"asleep_before": before, "asleep_after": display_asleep()}


class ScreenBuffer:
    """把 PTY 字节流收成一个可显示的文本屏；支持常见的回车、换行与退格。"""

    def __init__(self, limit: int = HEADLESS_SCREEN_LINES) -> None:
        self.lines: list[str] = []
        self.current = ""
        self.limit = limit
        self.pending_cr = False
        self.lock = threading.Lock()

    def feed(self, chunk: bytes) -> None:
        text = ANSI_RE.sub("", chunk.decode("utf-8", errors="replace"))
        with self.lock:
            for char in text:
                if self.pending_cr:
                    self.pending_cr = False
                    if char == "\n":
                        self.lines.append(self.current.rstrip())
                        self.current = ""
                        continue
                    self.current = ""
                if char == "\r":
                    self.pending_cr = True
                elif char == "\n":
                    self.lines.append(self.current.rstrip())
                    self.current = ""
                elif char == "\b":
                    self.current = self.current[:-1]
                elif char >= " " or char == "\t":
                    self.current += char
            self.lines = self.lines[-self.limit:]

    def snapshot(self) -> str:
        with self.lock:
            rows = self.lines + ([self.current] if self.current else [])
            return "\n".join(rows).rstrip()


class HeadlessTerminalSession:
    """PTY 启动的进程与输出读取线程；录制结束后由页面段继续使用。"""

    def __init__(self, proc: subprocess.Popen, master: int, screen: ScreenBuffer,
                 raw_handle, reader: threading.Thread, raw_path: Path) -> None:
        self.proc = proc
        self.master = master
        self.screen = screen
        self.raw_handle = raw_handle
        self.reader = reader
        self.raw_path = raw_path
        self.closed = False


def _drain_headless_pty(master: int, proc: subprocess.Popen, screen: ScreenBuffer,
                        raw_handle) -> None:
    try:
        while True:
            readable, _, _ = select.select([master], [], [], 0.25)
            if readable:
                try:
                    chunk = os.read(master, 65536)
                except OSError:
                    break
                if chunk:
                    raw_handle.write(chunk)
                    raw_handle.flush()
                    screen.feed(chunk)
                elif proc.poll() is not None:
                    break
            elif proc.poll() is not None:
                break
    finally:
        try:
            raw_handle.close()
        except OSError:
            pass


def start_headless_terminal(command: str, work: Path) -> HeadlessTerminalSession:
    """在 PTY 中启动真实命令，持续捕获终端字节但不打开任何窗口。"""
    work.mkdir(parents=True, exist_ok=True)
    master, slave = pty.openpty()
    env = os.environ.copy()
    env.update({
        "TERM": "xterm-256color",
        "COLORTERM": env.get("COLORTERM", "truecolor"),
        "LANG": env.get("LANG", "en_US.UTF-8"),
    })
    try:
        proc = subprocess.Popen(
            ["bash", "-lc", command],
            cwd=work,
            stdin=slave,
            stdout=slave,
            stderr=slave,
            env=env,
            preexec_fn=os.setsid,
        )
    except BaseException:
        os.close(master)
        os.close(slave)
        raise
    os.close(slave)
    os.set_blocking(master, False)
    raw_path = work / "terminal.raw.log"
    raw_handle = raw_path.open("wb", buffering=0)
    screen = ScreenBuffer()
    reader = threading.Thread(
        target=_drain_headless_pty,
        args=(master, proc, screen, raw_handle),
        daemon=True,
        name="gsb-headless-pty",
    )
    reader.start()
    return HeadlessTerminalSession(proc, master, screen, raw_handle, reader, raw_path)


def stop_headless_terminal(session: HeadlessTerminalSession, port: int,
                           *, timeout: float = 10.0) -> dict:
    """按进程组停掉 PTY 启动的服务，并等待输出线程退出。"""
    pgid = int(session.proc.pid)
    pids = process_group_pids(pgid)
    if pids:
        try:
            os.killpg(pgid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                session.proc.wait(timeout=0.05)
            except subprocess.TimeoutExpired:
                pass
            if not process_group_pids(pgid):
                break
            time.sleep(0.25)
    forced = process_group_pids(pgid)
    if forced:
        try:
            os.killpg(pgid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    try:
        session.proc.wait(timeout=3)
    except subprocess.TimeoutExpired:
        pass
    session.reader.join(timeout=3)
    if not session.closed:
        try:
            os.close(session.master)
        except OSError:
            pass
        session.closed = True
    deadline = time.time() + 5
    while time.time() < deadline and port_in_use(port):
        time.sleep(0.25)
    leftovers = process_group_pids(pgid)
    return {"stopped": pids, "forced": forced, "mode": "headless",
            "leftovers": leftovers, "port_released": not port_in_use(port)}


# ---------------------------------------------------------------- 录制

def record_terminal(command: str, out_path: Path, seconds: int = TERMINAL_SECONDS,
                    *, stop_when=None, min_seconds: int | None = None,
                    max_seconds: int | None = None, mode: str = "auto",
                    window: str = "auto") -> dict:
    """开一个终端窗口跑启动命令，同时用窗口录制拍下启动过程。

    两种录法：
    - 传了 `stop_when`：一直录到它返回 True（端口起来）或 `max_seconds` 到点，
      这样启动成功的就绪日志与启动失败的报错都在画面里，不会只录到前半截。
    - 没传 `stop_when` 或 `mode="fixed"`：按 `seconds` 定时录制。

    两种开窗方式（`window`）：
    - `applescript`：用 do script 开窗并设标题，再用 CGWindowID 录；
    - `document`：写一个 .terminal 文档用 `open -a Terminal` 打开，不需要 Apple 事件授权，
      这台机器缺自动化权限时就走这条；
    - `auto`：先试 applescript，不行自动退回 document。
    """
    min_seconds = int(min_seconds if min_seconds is not None else seconds)
    max_seconds = int(max_seconds if max_seconds is not None else seconds)
    if screen_locked():
        raise C.GsbError("屏幕处于锁定状态，screencapture 会一直挂住；先解锁再录屏")
    if window == "document":
        return _record_terminal_document(command, out_path, seconds=seconds, stop_when=stop_when,
                                         min_seconds=min_seconds, max_seconds=max_seconds,
                                         mode=mode)
    try:
        return _record_terminal_applescript(command, out_path, seconds=seconds, stop_when=stop_when,
                                            min_seconds=min_seconds, max_seconds=max_seconds,
                                            mode=mode)
    except C.GsbError as exc:
        if window != "auto":
            raise
        print(f"[recorder] Apple 事件开窗失败，改用 .terminal 文档方式：{str(exc)[:160]}", flush=True)
    return _record_terminal_document(command, out_path, seconds=seconds, stop_when=stop_when,
                                     min_seconds=min_seconds, max_seconds=max_seconds, mode=mode)


def _headless_terminal_html(title: str, command: str, port: int) -> str:
    return f"""<!doctype html>
<meta charset="utf-8">
<style>
  * {{ box-sizing: border-box; }}
  html, body {{ margin: 0; width: 1280px; height: 720px; overflow: hidden;
                background: #0d1117; }}
  body {{ padding: 26px 34px; font-family: -apple-system, BlinkMacSystemFont,
          "PingFang SC", sans-serif; }}
  .window {{ height: 668px; border: 1px solid #30363d; border-radius: 14px;
             overflow: hidden; background: #0b0f14;
             box-shadow: 0 18px 55px rgba(0,0,0,.42); }}
  .bar {{ height: 50px; display: flex; align-items: center; gap: 10px;
          padding: 0 18px; background: #161b22; border-bottom: 1px solid #30363d;
          color: #c9d1d9; }}
  .dot {{ width: 12px; height: 12px; border-radius: 50%; background: #ff5f57; }}
  .dot:nth-child(2) {{ background: #febc2e; }}
  .dot:nth-child(3) {{ background: #28c840; }}
  .title {{ margin-left: 10px; font-size: 15px; font-weight: 600;
            white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }}
  .ready {{ margin-left: auto; color: #8b949e; font-size: 14px; white-space: nowrap; }}
  .body {{ height: 618px; padding: 18px 22px; overflow: hidden; color: #d8dee9;
           display: flex; flex-direction: column;
           font: 18px/25px "SFMono-Regular", Menlo, Monaco, Consolas, monospace; }}
  .command {{ color: #8cc8ff; white-space: pre-wrap; word-break: break-word; }}
  .output {{ flex: 1; min-height: 0; margin-top: 12px; overflow: hidden;
             white-space: pre-wrap; word-break: break-word; }}
</style>
<div class="window">
  <div class="bar">
    <span class="dot"></span><span class="dot"></span><span class="dot"></span>
    <span class="title">Headless PTY · {html.escape(title)}</span>
    <span class="ready" id="ready">端口 {port}：等待启动</span>
  </div>
  <div class="body">
    <div class="command">$ {html.escape(command)}</div>
    <div class="output" id="output"></div>
  </div>
</div>"""


def record_terminal_headless(command: str, out_path: Path,
                             seconds: int = TERMINAL_SECONDS, *,
                             stop_when=None, min_seconds: int | None = None,
                             max_seconds: int | None = None, mode: str = "auto",
                             title: str = "", port: int = 0) -> dict:
    """用 PTY 启动真实命令，并把真实输出渲染成终端启动段。

    与窗口录制的关键区别：这里不打开 Terminal.app，也不需要屏幕录制权限。
    函数结束时会故意保留服务进程，供后面的页面录制继续访问，调用方必须用
    `stop_headless_terminal()` 收尾。
    """
    from playwright.sync_api import sync_playwright

    adaptive = stop_when is not None and mode != "fixed"
    min_seconds = int(min_seconds if min_seconds is not None else seconds)
    max_seconds = int(max_seconds if max_seconds is not None else seconds)
    limit = max_seconds if adaptive else seconds
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.unlink(missing_ok=True)
    video_dir = Path(tempfile.mkdtemp(prefix="gsb-terminal-video-",
                                      dir=str(out_path.parent)))
    session: HeadlessTerminalSession | None = None
    completed = False
    try:
        with sync_playwright() as play:
            browser = play.chromium.launch(headless=True)
            context = browser.new_context(
                viewport={"width": TARGET_W, "height": TARGET_H},
                record_video_dir=str(video_dir),
                record_video_size={"width": TARGET_W, "height": TARGET_H},
            )
            page = context.new_page()
            page.set_content(_headless_terminal_html(title or out_path.parent.name,
                                                     command, port))
            page.wait_for_timeout(250)
            session = start_headless_terminal(command, out_path.parent)
            started = time.time()
            deadline = started + limit
            ready_seconds = None
            last_paint = 0.0
            while True:
                now = time.time()
                if ready_seconds is None and stop_when and stop_when():
                    ready_seconds = round(now - started, 2)
                    page.evaluate(
                        "(text) => { document.getElementById('ready').textContent = text; }",
                        f"命令已就绪：{ready_seconds} 秒",
                    )
                if now - last_paint >= 0.10 or ready_seconds is not None:
                    page.evaluate(
                        "(text) => { const el = document.getElementById('output');"
                        " el.textContent = text; el.scrollTop = el.scrollHeight; }",
                        session.screen.snapshot(),
                    )
                    last_paint = now
                if ready_seconds is not None and now - started >= max(
                        min_seconds, ready_seconds + 2.0):
                    break
                if not adaptive and now - started >= seconds:
                    break
                if session.proc.poll() is not None:
                    page.wait_for_timeout(500)
                    break
                if now >= deadline:
                    break
                time.sleep(0.05)
            page.wait_for_timeout(800)
            video = Path(page.video.path())
            context.close()
            browser.close()
        shutil.move(video, out_path)
        completed = True
        return {
            "capture": "headless",
            "window_mode": "none",
            "mode": "pty-adaptive" if adaptive else "pty-fixed",
            "seconds": round(time.time() - started, 2),
            "ready_seconds": ready_seconds,
            "listening": bool(ready_seconds is not None) if adaptive else None,
            "timed_out": adaptive and ready_seconds is None,
            "session": session,
            "raw_log": str(session.raw_path),
        }
    finally:
        if not completed and session is not None:
            stop_headless_terminal(session, 0)
        shutil.rmtree(video_dir, ignore_errors=True)


def record_terminal_capture(command: str, out_path: Path, *,
                            capture: str = "headless",
                            seconds: int = TERMINAL_SECONDS,
                            stop_when=None, min_seconds: int | None = None,
                            max_seconds: int | None = None, mode: str = "auto",
                            window: str = "auto", title: str = "",
                            port: int = 0) -> dict:
    """按配置选择无窗口 PTY 或旧 Terminal 窗口录制。"""
    if capture == "window":
        return record_terminal(command, out_path, seconds=seconds,
                               stop_when=stop_when, min_seconds=min_seconds,
                               max_seconds=max_seconds, mode=mode, window=window)
    return record_terminal_headless(command, out_path, seconds=seconds,
                                    stop_when=stop_when, min_seconds=min_seconds,
                                    max_seconds=max_seconds, mode=mode,
                                    title=title, port=port)


def stop_terminal_capture(terminal: dict, port: int) -> dict:
    """按终端采集方式停止服务；窗口模式沿用 tty，headless 模式停进程组。"""
    if terminal.get("capture") == "headless":
        session = terminal.get("session")
        if not isinstance(session, HeadlessTerminalSession):
            return {"stopped": [], "mode": "headless",
                    "note": "缺少 headless PTY 会话，跳过停服务",
                    "port_released": not port_in_use(port)}
        return stop_headless_terminal(session, port)
    return stop_service(terminal.get("tty", ""), port,
                        shell_pid=int(terminal.get("shell_pid") or 0))


def _capture_window(out_path: Path, wid: int, launch, *, seconds: int, adaptive: bool,
                    stop_when, min_seconds: int, max_seconds: int) -> dict:
    """窗口已开好，开始录：adaptive 模式录到 stop_when 为真或超时，否则定时录制。"""
    limit = max_seconds if adaptive else seconds
    capture_cmd = ["screencapture", "-x", "-o", "-v"]
    if not adaptive:
        capture_cmd += ["-V", str(seconds)]
    capture_cmd += ["-l", str(wid), str(out_path)]
    recorder = subprocess.Popen(capture_cmd)
    time.sleep(1.0)
    launch()
    started = time.time()
    ready_seconds = None
    listening = None
    if adaptive:
        try:
            while time.time() - started < limit:
                if stop_when():
                    ready_seconds = round(time.time() - started, 2)
                    break
                time.sleep(0.5)
            if ready_seconds is not None:
                # 至少录满 min_seconds，就绪日志再多留 2 秒
                hold = min(limit, max(min_seconds, ready_seconds + 2.0))
                while time.time() - started < hold:
                    time.sleep(0.2)
            listening = ready_seconds is not None
            recorded = round(time.time() - started, 2)
            try:
                recorder.send_signal(signal.SIGINT)
            except ProcessLookupError:
                pass
            try:
                recorder.wait(timeout=20)
            except subprocess.TimeoutExpired:
                recorder.terminate()
                try:
                    recorder.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    recorder.kill()
        except Exception:
            recorder.kill()
            raise
    else:
        try:
            recorder.wait(timeout=seconds + 45)
        except subprocess.TimeoutExpired:
            recorder.kill()
            raise C.GsbError(
                f"窗口录制没有在 {seconds + 45} 秒内结束（屏幕睡眠时 screencapture 会一直挂着）"
            )
        recorded = round(time.time() - started, 2)
    usable = out_path.exists() and out_path.stat().st_size > 1024
    if not usable:
        raise C.GsbError(
            f"screencapture 退出码 {recorder.returncode}，没有拿到可用的 {out_path.name}；"
            "自适应录制收不到文件时可以加 --terminal-mode fixed 退回定时录制"
        )
    return {"seconds": recorded, "mode": "adaptive" if adaptive else "fixed",
            "ready_seconds": ready_seconds, "listening": listening,
            "timed_out": adaptive and ready_seconds is None}


def _record_terminal_applescript(command: str, out_path: Path, *, seconds: int, stop_when,
                                 min_seconds: int, max_seconds: int, mode: str) -> dict:
    adaptive = stop_when is not None and mode != "fixed"
    screen = wake_display((max_seconds if adaptive else seconds) + 40)
    terminal_app = os.environ.get("GSB_TERMINAL_APP", "Terminal")
    token = f"GSB-REC-{os.getpid()}-{int(time.time())}-{uuid.uuid4().hex[:6]}"
    osascript(f'tell application "{terminal_app}" to activate')
    opened = osascript(f'tell application "{terminal_app}" to do script ""')
    as_id = parse_window_id(opened)
    if not as_id:
        hint = ""
        if "-1743" in opened or "未获得授权" in opened or "not allowed" in opened.lower():
            hint = "；没有把 Apple 事件发给终端的权限"
        raise C.GsbError(f"拿不到新终端窗口的 AppleScript 窗口号{hint}（osascript 返回: {opened[:160]}）")
    osascript(f'tell application "{terminal_app}" to set custom title of tab 1 of '
              f'window id {as_id} to "{token}"')
    time.sleep(1.0)
    pid = terminal_pid()
    wid = find_window_by_title(pid, token) if pid else None
    if not wid:
        close_terminal_window(as_id, token=token)
        raise C.GsbError(f"找不到标题是 {token} 的终端窗口，无法做窗口录制")
    try:
        captured = _capture_window(
            out_path, wid,
            lambda: osascript(f'tell application "{terminal_app}" to do script '
                              f'{apple_script_string(command)} in tab 1 of window id {as_id}'),
            seconds=seconds, adaptive=adaptive, stop_when=stop_when,
            min_seconds=min_seconds, max_seconds=max_seconds)
    except Exception:
        close_terminal_window(as_id, token=token)
        raise
    return {**captured, "window_id": wid, "as_window_id": as_id, "title_token": token,
            "tty": tab_tty(as_id), "shell_pid": 0, "window_mode": "applescript",
            "screen": screen}


def _record_terminal_document(command: str, out_path: Path, *, seconds: int, stop_when,
                              min_seconds: int, max_seconds: int, mode: str) -> dict:
    """用 .terminal 文档 + LaunchServices 开窗，不依赖 Apple 事件授权。"""
    adaptive = stop_when is not None and mode != "fixed"
    screen = wake_display((max_seconds if adaptive else seconds) + 40)
    work = Path(out_path).parent
    work.mkdir(parents=True, exist_ok=True)
    token = f"GSB-REC-{os.getpid()}-{int(time.time())}-{uuid.uuid4().hex[:6]}"
    tty_file = work / "tty.txt"
    pid_file = work / "shell.pid"
    cmd_file = work / "serve-command.txt"
    term_file = work / "gsb-run.terminal"
    cmd_file.write_text(command + "\n", encoding="utf-8")
    for stale in (tty_file, pid_file):
        stale.unlink(missing_ok=True)
    script = " ".join([
        "clear;",
        f"printf '\\033]0;{token}\\007';",
        f"tty > {shlex.quote(str(tty_file))};",
        f"echo $$ > {shlex.quote(str(pid_file))};",
        "( sleep 4; printf '\\033]0;启动本地服务\\007' ) >/dev/null 2>&1 &",
        "sleep 2;",
        f"printf '$ '; cat {shlex.quote(str(cmd_file))};",
        f"{command}; exit 0",
    ])
    term_file.write_bytes(plistlib.dumps({
        "name": "GSB", "type": "Window Settings", "ProfileCurrentVersion": 2.09,
        "shellExitAction": 0, "CommandString": script,
    }))
    opened = C.run_command(["open", "-a", os.environ.get("GSB_TERMINAL_APP", "Terminal"),
                            str(term_file)])
    if opened.returncode != 0:
        raise C.GsbError(f"打开 Terminal 文档失败: {(opened.stderr or opened.stdout).strip()[:200]}")
    wid = 0
    deadline = time.time() + 20
    while time.time() < deadline:
        pid = terminal_pid()
        wid = find_window_by_title(pid, token) if pid else None
        if wid:
            break
        time.sleep(0.4)
    if not wid:
        raise C.GsbError("打开 Terminal 文档后找不到带标记的窗口")
    try:
        captured = _capture_window(out_path, wid, lambda: None, seconds=seconds,
                                   adaptive=adaptive, stop_when=stop_when,
                                   min_seconds=min_seconds, max_seconds=max_seconds)
    except Exception:
        raise
    tty = tty_file.read_text().strip() if tty_file.exists() else ""
    shell_pid = int(pid_file.read_text().strip()) if pid_file.exists() else 0
    return {**captured, "window_id": wid, "as_window_id": None, "title_token": token,
            "tty": tty, "shell_pid": shell_pid, "window_mode": "document", "screen": screen}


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
        # 窗口里还有进程在跑时，Terminal 会弹「要终止正在运行的进程吗」的 sheet，
        # close 就一直挂着不生效；把它点掉，窗口才会真的关。
        dismiss_close_sheet(terminal_app)
        deadline = time.time() + 5
        while time.time() < deadline:
            if target not in apple_window_ids(terminal_app):
                return True
            time.sleep(0.5)
    return False


def dismiss_close_sheet(app_name: str) -> int:
    """点掉 Terminal 关窗口时弹出的「终止正在运行的进程」确认 sheet。"""
    script = f'''
tell application "System Events" to tell process "{app_name}"
  set hits to 0
  repeat with w in windows
    try
      if exists sheet 1 of w then
        try
          click button "终止" of sheet 1 of w
          set hits to hits + 1
        on error
          try
            click button "Terminate" of sheet 1 of w
            set hits to hits + 1
          on error
            try
              click button 2 of sheet 1 of w
              set hits to hits + 1
            end try
          end try
        end try
      end if
    end try
  end repeat
  return hits
end tell'''
    raw = osascript(script)
    try:
        return int(raw)
    except ValueError:
        return 0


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
            # 标了 optional 的步骤失败只跳过这一步，不把整段页面录像丢掉：
            # 方案里常写多套选择器兜底 A/B 两种实现，命中不了的那套本来就该跳过。
            try:
                _run_step(page, step)
            except Exception:
                if not step.get("optional"):
                    raise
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


def _run_step(page, step: dict) -> None:
    action = step.get("action")
    if action == "click":
        # modifiers 用来做 Ctrl / Shift 组合点击（画布类产物的多选全靠它）
        page.click(step["selector"], timeout=15000,
                   modifiers=step.get("modifiers") or None)
    elif action == "dblclick":
        # 画布类产物常用双击进入就地编辑（文字元件改内容），单击进不去
        page.dblclick(step["selector"], timeout=15000)
    elif action == "hover":
        page.hover(step["selector"], timeout=15000)
    elif action == "drag":
        # HTML5 拖放：元件库里 draggable 的项拖到画布上才算把元件放上去。
        # Playwright 的 drag_and_drop 走真实鼠标输入，Chromium 会据此生成
        # dragstart / dragover / drop，产物里用 dataTransfer 传数据也收得到。
        # 非 draggable 的目标（例如画布上的元件本身）不会触发 HTML5 拖放，
        # 这时它就是一次 mousedown -> move -> up，正好用来演示拖动已有元件。
        # 落点默认是目标中心，需要贴边/贴角时用 target_position 给相对坐标。
        source = step["selector"]
        target = step.get("target") or step.get("to")
        if not target:
            raise KeyError("drag 步骤需要 target（拖放目标选择器）")
        kwargs: dict = {"timeout": 20000}
        if step.get("target_position"):
            kwargs["target_position"] = step["target_position"]
        if step.get("source_position"):
            kwargs["source_position"] = step["source_position"]
        page.drag_and_drop(source, target, **kwargs)
    elif action == "scroll":
        # 长文档类产物靠滚轮翻页（页码、懒加载、回收都靠滚动触发）
        if step.get("selector"):
            page.hover(step["selector"], timeout=15000)
        page.mouse.wheel(int(step.get("x", 0)), int(step.get("y", 600)))
    elif action == "fill":
        page.fill(step["selector"], step.get("text", ""), timeout=15000)
    elif action in ("set_files", "upload"):
        files = step.get("files") or step.get("path") or step.get("text") or ""
        if isinstance(files, str):
            files = [files]
        page.set_input_files(step["selector"], files, timeout=15000)
    elif action == "press":
        page.press(step.get("selector", "body"), step.get("key", "Enter"))
    elif action == "reload":
        # 单页应用里有些状态只在首屏加载时取（例如房间详情），刷新一下才能走到完整页面
        page.reload(wait_until=step.get("wait_until", "load"),
                    timeout=int(step.get("timeout", 30000)))
    elif action == "goto":
        page.goto(step.get("url") or step["path"], wait_until=step.get("wait_until", "load"),
                  timeout=int(step.get("timeout", 30000)))
    elif action == "wait":
        page.wait_for_timeout(int(step.get("ms", 1000)))
    elif action == "wait_for":
        page.wait_for_selector(step["selector"], timeout=int(step.get("timeout", 20000)))


def normalize(source: Path, target: Path, max_seconds: float | None = None,
              *, speedup: bool = False) -> dict:
    ffmpeg = C.ffmpeg_path()
    cmd = [
        ffmpeg, "-y",
    ]
    if max_seconds:
        cmd += ["-t", str(max_seconds)]
    filters = []
    if speedup and max_seconds:
        # 启动慢的项目把整段快放，ready 那一刻仍然留在画面里，只是走得快一点
        info = probe_mp4(Path(source))
        duration = float(info.get("duration") or 0)
        if duration > max_seconds:
            filters.append(f"setpts=PTS/{duration / float(max_seconds):.4f}")
    filters.append(f"scale={TARGET_W}:{TARGET_H}:force_original_aspect_ratio=decrease,"
                   f"pad={TARGET_W}:{TARGET_H}:-1:-1")
    cmd += [
        "-i", str(source),
        "-vf", ",".join(filters),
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


def prepare_side(parent: Path, task: dict, side: str, plan: dict, *,
                 setup_timeout: int = DEFAULT_SETUP_TIMEOUT,
                 execute: bool = True) -> dict:
    """只跑 `setup_cmd`（装依赖 / 造演示数据 / 构建），完全不碰屏幕。

    拆出来的原因：这一段实测占一条录屏的绝大部分时间——`0205126-engineering-26-B`
    整条录屏 382.5 秒，屏上的素材只有 30 秒，其余都在 docker compose down -v
    与重建后端镜像。它跟屏幕无关，于是可以在录制之前先把 A / B 两侧**并行**准备好，
    真正需要串行执行的只剩录终端与录页面那几十秒。

    方案里写 `"prepare_parallel": false` 可以关掉并行准备（两侧共用一个 compose
    项目名或共享数据卷的项目必须关）。
    """
    folder = task["子文件夹名称"]
    setup_cmd = str(plan.get("setup_cmd", "")).strip()
    prepared: dict = {"cmd": setup_cmd, "rc": 0, "tail": "", "seconds": 0.0, "failed": ""}
    if not setup_cmd or not execute:
        return prepared
    workspace = C.task_paths(parent, folder)[f"workspace{side}"]
    started = time.time()
    result = C.run_command(["bash", "-lc", setup_cmd], cwd=workspace, timeout=setup_timeout)
    prepared.update({"rc": result.returncode,
                     "tail": (result.stdout or result.stderr)[-400:],
                     "seconds": round(time.time() - started, 1)})
    if result.returncode != 0:
        prepared["failed"] = (f"setup_cmd 退出码 {result.returncode}: "
                              f"{prepared['tail'][-200:]}")
    return prepared


def record_side(parent: Path, task: dict, side: str, *, execute: bool,
                setup_timeout: int = DEFAULT_SETUP_TIMEOUT,
                total_timeout: int = DEFAULT_RECORD_TIMEOUT,
                terminal_mode: str = "auto", window_mode: str = "auto",
                terminal_capture: str = "headless",
                force: bool = False, prepared: dict | None = None) -> dict:
    folder = task["子文件夹名称"]
    records = C.side_dir(parent, folder, side, "records")
    records.mkdir(parents=True, exist_ok=True)
    target = records / "recording.mp4"
    plan = load_plan(parent, folder)
    port = free_port(C.SIDE_PORT_BASE[side] + task["编号"])
    serve_cmd = str(plan.get("serve_cmd", "")).replace("{port}", str(port))
    url = str(plan.get("url", f"http://127.0.0.1:{port}/")).replace("{port}", str(port))
    entry = {"folder": folder, "side": side, "port": port, "url": url, "target": str(target),
             "terminal_capture": terminal_capture}
    if not execute:
        entry["dry_run"] = True
        entry["serve_cmd"] = serve_cmd
        return entry
    if not serve_cmd:
        raise C.GsbError(f"{folder} 的录制方案里没有 serve_cmd")
    # 窗口录制锁屏时 screencapture 会一直挂住；headless PTY 不依赖屏幕，可以直接跑。
    if terminal_capture == "window" and screen_locked():
        raise C.GsbError("屏幕处于锁定状态，screencapture 会一直挂住；先解锁再录屏")

    # 新的一版先录到临时文件，成了才替换正式录屏；失败不覆盖已有的有效证据
    staging = records / "recording.new.mp4"
    staging.unlink(missing_ok=True)
    attempts = records / "attempts"
    attempts.mkdir(exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    entry["target"] = str(target)
    started = time.time()
    try:
        result = _record_side_body(parent, task, side, plan, entry, records, staging,
                                   serve_cmd, url, port, setup_timeout, total_timeout,
                                   terminal_mode, window_mode, terminal_capture,
                                   prepared=prepared)
    except Exception as exc:  # noqa: BLE001 - 失败要落盘，别把整批带停
        entry.setdefault("failed_reason", str(exc)[:400])
        entry["seconds"] = round(time.time() - started, 1)
        entry["ok"] = False
        if staging.exists():
            shutil.move(str(staging), str(attempts / f"{stamp}.mp4"))
        _save_attempt(records, attempts, stamp, entry)
        raise
    # 录到东西就算这一版可用；产物起不来本身也是要写进理由的事实，不算录屏失败
    usable = staging.exists() and bool((result.get("recording") or {}).get("duration"))
    result["attempt_ok"] = usable
    result["staged"] = str(staging)
    had_recording = target.exists()
    old_log = C.read_json(records / "recording.json", {}) or {}
    old_healthy = had_recording and not old_log.get("startup_failed")
    # 已有合格录屏时，这一版又没起来（多半是环境抖动）：保留旧录屏，别把好证据换掉
    adopt = usable and (force or not had_recording
                        or not (result.get("startup_failed") and old_healthy))
    result["adopted"] = adopt
    # setup 没过的那一版只当现场证据留着，不算"这一侧录好了"：
    # 否则守护脚本与批量入口都会以为不用补录了。
    result["ok"] = adopt and not setup_failed_flag(result)
    _save_attempt(records, attempts, stamp, result)
    if adopt:
        shutil.move(str(staging), str(target))
        C.write_json(records / "recording.json", result)
    else:
        # 这一版没录到东西，或者已有更早的合格录屏：留下 attempt 记录，正式录屏原样不动
        if staging.exists():
            shutil.move(str(staging), str(attempts / f"{stamp}.mp4"))
    return result


def _save_attempt(records: Path, attempts: Path, stamp: str, entry: dict) -> None:
    """一次录制的现场归档：单次记录 + 最新一次，正式 recording.json 由调用方决定。"""
    C.write_json(attempts / f"{stamp}.json", entry)
    C.write_json(attempts / "latest.json", entry)
    if not (records / "recording.json").exists():
        # 从来没有成功过：把失败现场写成正式记录，check 才能看见
        C.write_json(records / "recording.json", entry)


def note_failed_attempt(parent: Path, folder: str, side: str, reason: str,
                        *, extra: dict | None = None) -> dict:
    """外部（例如 runner 下游）录屏失败时统一落档，不碰已有的合格录屏与元数据。"""
    records = C.side_dir(parent, folder, side, "records")
    records.mkdir(parents=True, exist_ok=True)
    attempts = records / "attempts"
    attempts.mkdir(exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    entry = {"folder": folder, "side": side, "failed_reason": str(reason)[:400], "ok": False}
    entry.update(extra or {})
    _save_attempt(records, attempts, stamp, entry)
    return entry


def _record_side_body(parent: Path, task: dict, side: str, plan: dict, entry: dict,
                      records: Path, target: Path, serve_cmd: str, url: str, port: int,
                      setup_timeout: int, total_timeout: int,
                      terminal_mode: str = "auto", window_mode: str = "auto",
                      terminal_capture: str = "headless",
                      prepared: dict | None = None) -> dict:
    started = time.time()
    folder = task["子文件夹名称"]
    workspace = C.task_paths(parent, folder)[f"workspace{side}"]
    setup_cmd = str(plan.get("setup_cmd", "")).strip()
    setup_failed = ""
    if prepared is not None:
        # 录制之前已经（可以并行地）准备过了：直接用结论，不再跑第二遍
        entry["setup"] = {"cmd": prepared.get("cmd", setup_cmd), "rc": prepared.get("rc", 0),
                          "tail": prepared.get("tail", ""), "seconds": prepared.get("seconds")}
        setup_failed = str(prepared.get("failed") or "")
        if setup_failed:
            entry["startup_failed"] = setup_failed
            entry["setup_failed"] = True
            print(f"[{folder}-{side}] 预准备阶段 setup 没过，录一段现场：{setup_failed[:160]}",
                  flush=True)
    elif setup_cmd:
        ran = C.run_command(["bash", "-lc", setup_cmd], cwd=workspace, timeout=setup_timeout)
        entry["setup"] = {"cmd": setup_cmd, "rc": ran.returncode,
                          "tail": (ran.stdout or ran.stderr)[-400:]}
        if ran.returncode != 0:
            # 装依赖失败也照样把启动失败录下来，但不修代码、不重来
            setup_failed = f"setup_cmd 退出码 {ran.returncode}: {entry['setup']['tail'][-200:]}"
            entry["startup_failed"] = setup_failed
            # setup 没过和"产物起不来"是两件事：前者是环境/我们的锅，按无效轮重跑；
            # 后者是产物的事实，要照实写进理由。下面用这个标记区分，别再混在一起。
            entry["setup_failed"] = True
            print(f"[{folder}-{side}] setup_cmd 失败，直接录启动失败片段：{setup_failed[:160]}",
                  flush=True)
    command = f"cd {shlex.quote(str(workspace))} && {serve_cmd}"
    work = records / "segments"
    work.mkdir(exist_ok=True)
    # screencapture 不肯覆盖已存在的目标文件（实测 rc=1，Failed to save to final location），
    # 所以每次录之前先把上一轮的分段清掉。
    for stale in ("start.mov", "start.webm", "terminal.raw.log",
                  "page.webm", "start-720p.mp4", "page-720p.mp4"):
        (work / stale).unlink(missing_ok=True)
    start_seg = work / ("start.webm" if terminal_capture == "headless" else "start.mov")
    # 启动段一直录到端口起来（或等到超时），ready 日志与失败报错都要在画面里
    try:
        if setup_failed:
            # setup 都没过就别再等 150 秒：服务不可能起来，画面里只要有报错即可。
            # 2026-09-19 实测，这里每条白等 150 秒（4 条共 10 分钟）。
            terminal = record_terminal_capture(
                command, start_seg, capture=terminal_capture,
                seconds=SETUP_FAILED_TERMINAL_SECONDS, mode="fixed",
                window=window_mode, title=f"{folder}-{side}", port=port)
            terminal["listening"] = False
        else:
            terminal = record_terminal_capture(
                command, start_seg, capture=terminal_capture,
                stop_when=lambda: port_in_use(port),
                min_seconds=TERMINAL_MIN_SECONDS,
                max_seconds=STARTUP_WAIT_SECONDS, mode=terminal_mode,
                window=window_mode, title=f"{folder}-{side}", port=port)
    except C.GsbError as exc:
        if terminal_mode != "auto" or terminal_capture != "window":
            raise
        # 自适应录制拿不到文件（个别环境 screencapture -v 收尾异常）时退回定时录制，
        # 换个端口避免上一次拉起的服务还占着
        print(f"[{folder}-{side}] 自适应录制没拿到文件，退回定时录制：{str(exc)[:160]}", flush=True)
        new_port = free_port(port + 1)
        command = command.replace(str(port), str(new_port))
        url = url.replace(str(port), str(new_port))
        port = new_port
        entry.update({"port": port, "url": url, "terminal_fallback": "fixed"})
        start_seg.unlink(missing_ok=True)
        terminal = record_terminal_capture(
            command, start_seg, capture="window", seconds=TERMINAL_SECONDS,
            mode="fixed", window=window_mode, title=f"{folder}-{side}", port=port)
    if terminal.get("listening") is None:
        # 定时录制不知道端口什么时候起来的，录完再补一次端口复核
        terminal["listening"] = wait_for_port(port, timeout=STARTUP_WAIT_SECONDS)
    listening = bool(terminal.get("listening"))
    entry["startup"] = {"port": port, "listening": listening,
                        "wait_seconds": STARTUP_WAIT_SECONDS,
                        "ready_seconds": terminal.get("ready_seconds"),
                        "terminal_mode": terminal.get("mode", terminal_mode),
                        "terminal_capture": terminal.get("capture", terminal_capture),
                        "window_mode": terminal.get("window_mode", window_mode),
                        "raw_log": terminal.get("raw_log", "")}
    if not listening and not setup_failed:
        entry["startup_failed"] = (f"启动命令等了 {STARTUP_WAIT_SECONDS} 秒，"
                                   f"{port} 端口没有监听，服务没起来")
    page_seg = None
    if not listening:
        entry.setdefault("startup_failed", "服务没起来，跳过页面段")
    else:
        try:
            page_seg = record_page(url, work, plan.get("steps", []))
        except Exception as exc:  # noqa: BLE001 - 页面打不开也要留下证据
            entry["page_error"] = str(exc)[:300]
            page_seg = None

    try:
        # 启动段压到上限以内（慢启动快放），页面段永远保留，绝不在超时时把页面段丢掉
        start_info = normalize(start_seg, work / "start-720p.mp4",
                               max_seconds=TERMINAL_MAX_SECONDS, speedup=True)
        parts = [start_info]
        page_info = None
        if page_seg:
            budget = max(PAGE_SEGMENT_MIN, TOTAL_MAX - float(start_info.get("duration") or 0) - 0.5)
            page_info = normalize(page_seg, work / "page-720p.mp4",
                                  max_seconds=min(PAGE_SEGMENT_MAX, budget))
            parts.append(page_info)
        concat([work / "start-720p.mp4"] + ([work / "page-720p.mp4"] if page_seg else []), target)
        info = probe_mp4(target)
        ready_seconds = terminal.get("ready_seconds")
        covers: bool | None
        if listening and ready_seconds is None:
            covers = None      # 定时录制看不出就绪时刻，不假装知道
        else:
            covers = bool(listening and ready_seconds is not None
                          and float(terminal.get("seconds") or 0) + 0.5 >= float(ready_seconds))
        entry["segments"] = {
            "terminal_seconds": start_info.get("duration"),
            "page_seconds": (page_info or {}).get("duration"),
            "has_page": bool(page_seg),
            "ready_seconds": ready_seconds,
            # 慢启动会快放压缩，所以这里比的是源录制时长有没有覆盖到就绪那一刻
            "terminal_covers_ready": covers,
            "source_terminal_seconds": terminal.get("seconds"),
            "terminal_capture": terminal.get("capture", terminal_capture),
        }
        entry.update({"recording": info, "over_limit": info["duration"] > TOTAL_MAX,
                      "size_ok": (info["width"], info["height"]) == (TARGET_W, TARGET_H)})
    finally:
        try:
            entry["service"] = stop_terminal_capture(terminal, port)
        finally:
            if terminal.get("capture") == "headless":
                entry["window_closed"] = "not_applicable"
            elif terminal.get("window_mode") == "document":
                # 文档方式的窗口随 shell 退出自己关，不需要（也没有）Apple 事件权限
                entry["window_closed"] = "auto"
            else:
                entry["window_closed"] = close_terminal_window(
                    terminal.get("as_window_id"), token=terminal.get("title_token", ""))
    entry["seconds"] = round(time.time() - started, 1)
    if entry.get("startup_failed"):
        entry["failed_reason"] = entry["startup_failed"]
        print(f"[{folder}-{side}] 启动失败已录下，不再重试也不改代码："
              f"{str(entry['startup_failed'])[:160]}", flush=True)
    if entry["seconds"] > total_timeout:
        entry["failed_reason"] = f"单侧录屏用了 {entry['seconds']} 秒，超过上限 {total_timeout} 秒"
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


def other_recorder_pids() -> list[int]:
    """除了自己，还有没有别的 recorder 在跑。

    锁文件只能挡住"新版"进程；老版本进程不会上锁，所以再用 pgrep 兜一层，
    免得升级过程中两个 recorder 同时抢服务与浏览器资源。
    """
    result = C.run_command(["pgrep", "-f", "gsb_recorder.py run"], timeout=20)
    pids: list[int] = []
    for line in (result.stdout or "").splitlines():
        text = line.strip()
        if not text.isdigit():
            continue
        pid = int(text)
        if pid != os.getpid():
            pids.append(pid)
    return pids


def cmd_run(args) -> None:
    parent = Path(args.parent).expanduser().resolve()
    lock_path = parent / "runs" / "recorder.lock"
    lock_held = False
    if args.execute and not getattr(args, "allow_concurrent", False):
        busy = other_recorder_pids()
        if busy:
            C.die(f"已经有一个录屏进程在跑（pid {busy}）：录屏会占用服务与浏览器资源，"
                  "等它跑完再来；确认要并行再加 --allow-concurrent")
        lock = C.acquire_lock(lock_path, label=f"gsb_recorder --range {args.range or '全部'}")
        if not lock["ok"]:
            C.die(f"已经有一个录屏进程在跑（pid {lock['pid']}"
                  f"{'，' + lock['label'] if lock.get('label') else ''}"
                  f"，起于 {lock.get('started_at', '?')}）：录屏会占用服务与浏览器资源，"
                  "等它跑完再来；确认要并行再加 --allow-concurrent")
        lock_held = True
    try:
        return _cmd_run_locked(args, parent)
    finally:
        if lock_held:
            C.release_lock(lock_path)


def _cmd_run_locked(args, parent: Path) -> None:
    if args.execute and not getattr(args, "skip_doctor", False):
        report = doctor_report(getattr(args, "terminal_capture", "headless"))
        if not report["ok"]:
            C.die("录屏体检没过，先解决这些再开跑： " + "；".join(
                f"{c['check']}: {c['detail']}" for c in report["checks"]
                if c["blocking"] and c["ok"] is False))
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
                               total_timeout=args.total_timeout,
                               terminal_mode=getattr(args, "terminal_mode", "auto"),
                               window_mode=getattr(args, "window_mode", "auto"),
                               terminal_capture=getattr(args, "terminal_capture", "headless"),
                               force=getattr(args, "force", False))
        except Exception as exc:  # noqa: BLE001 - 一侧录屏失败不拖累下一侧
            return {"编号": task["编号"], "folder": task["子文件夹名称"], "side": side,
                    "error": str(exc)[:300], "ok": False}

    def prepare_pair(task: dict, pair_sides: tuple[str, ...]) -> dict:
        """A / B 的 setup 并行做——它不碰屏幕，只有录制那段才需要独占。"""
        plan = load_plan(parent, task["子文件夹名称"])
        if not str(plan.get("setup_cmd", "")).strip() or plan.get("prepare_parallel") is False:
            # 不并行准备：交回给 record_side 自己跑（传 None 才是"没准备过"）
            return {side: None for side in pair_sides}
        from concurrent.futures import ThreadPoolExecutor

        with ThreadPoolExecutor(max_workers=len(pair_sides)) as pool:
            futures = {side: pool.submit(prepare_side, parent, task, side, plan,
                                         setup_timeout=args.setup_timeout)
                       for side in pair_sides}
            return {side: future.result() for side, future in futures.items()}

    def run_paired(task: dict, pair_sides: tuple[str, ...]) -> list[dict]:
        prepared = prepare_pair(task, pair_sides)
        out = []
        for side in pair_sides:
            try:
                out.append(record_side(parent, task, side, execute=args.execute,
                                       setup_timeout=args.setup_timeout,
                                       total_timeout=args.total_timeout,
                                       terminal_mode=getattr(args, "terminal_mode", "auto"),
                                       window_mode=getattr(args, "window_mode", "auto"),
                                       terminal_capture=getattr(
                                           args, "terminal_capture", "headless"),
                                       force=getattr(args, "force", False),
                                       prepared=prepared[side]))
            except Exception as exc:  # noqa: BLE001 - 一侧录屏失败不拖累另一侧
                out.append({"编号": task["编号"], "folder": task["子文件夹名称"], "side": side,
                            "error": str(exc)[:300], "ok": False})
        return out

    results: list[dict] = []
    if args.execute and args.parallel > 1:
        from concurrent.futures import ThreadPoolExecutor

        with ThreadPoolExecutor(max_workers=args.parallel) as pool:
            for entry in pool.map(lambda unit: run_one(*unit), units):
                results.append(entry)
                print(f"录屏 {len(results)}: {entry}", flush=True)
    else:
        # 串行录制：A / B 的 setup 先并行准备好，再一条条录——
        # 装依赖与构建可以并行，真正的启动采集和浏览器演示按侧串行。
        by_task: dict[str, tuple[dict, list[str]]] = {}
        for task, side in units:
            key = task["子文件夹名称"]
            if key not in by_task:
                by_task[key] = (task, [])
            by_task[key][1].append(side)
        for task, pair_sides in by_task.values():
            if len(pair_sides) > 1:
                entries = run_paired(task, tuple(pair_sides))
            else:
                entries = [run_one(task, pair_sides[0])]
            for entry in entries:
                results.append(entry)
                print(f"录屏 {len(results)}: {entry}", flush=True)
    C.print_json({"parent": str(parent), "execute": args.execute,
                  "parallel": args.parallel if args.execute else 1,
                  "planned": len(units), "results": results,
                  "bad": [r for r in results if r.get("ok") is False or r.get("error")]})


def setup_failed_flag(log: dict) -> bool:
    """这一版录屏是不是"setup 没过"。

    新记录直接看 `setup_failed` 标记；2026-09-19 之前写的记录没有这个字段，
    按 `startup_failed` 的写法认（存量项目里已经有 4 条这样的记录）。
    """
    if log.get("setup_failed"):
        return True
    text = str(log.get("startup_failed") or "")
    return "setup_cmd 退出码" in text or "setup_cmd 失败" in text


def recording_attempt_count(parent: Path, folder: str, side: str) -> int:
    """这一侧录过几次（含失败）：attempts/ 下除 latest.json 之外的记录数。"""
    attempts = C.side_dir(parent, folder, side, "records") / "attempts"
    if not attempts.exists():
        return 0
    files = list(attempts.glob("*.json"))
    return max(0, len(files) - (1 if (attempts / "latest.json").exists() else 0))


def recording_state(parent: Path, folder: str, side: str) -> dict:
    """这一侧的录屏算不算有效证据：守护脚本与批量入口拿它决定要不要补录。

    与 `check` 的分工：这里不 probe 文件（一次批量几十条 ffprobe 太慢），
    只读 `recording.json` 里已经落下的 probe 结果；`check` 仍然逐条真 probe。
    口径分三种，别混：

    - 缺文件 / 老格式（没有两段记录）：缺文件要补，老格式文件在就算有；
    - `setup_failed`：我们的准备步骤没过（装依赖超时、构建失败），**不是有效录屏**，
      按无效轮重跑，自动补录（有次数上限）；
    - `startup_failed`（setup 正常但服务起不来）：产物的事实，照实写进理由即可，
      不算缺录屏，也不自动补录（修好再录就换了产物）。
    """
    records = C.side_dir(parent, folder, side, "records")
    target = records / "recording.mp4"
    log = C.read_json(records / "recording.json", {}) or {}
    attempts = recording_attempt_count(parent, folder, side)
    retryable = attempts < MAX_AUTO_RECORD_ATTEMPTS
    if not target.exists():
        return {"ok": False, "reason": "缺录屏", "attempts": attempts, "retryable": retryable}
    if setup_failed_flag(log):
        return {"ok": False, "reason": "setup 没过（按无效轮重跑）",
                "attempts": attempts, "retryable": retryable}
    segments = log.get("segments") or {}
    info = log.get("recording") or {}
    if not segments or not info:
        return {"ok": True, "reason": "老格式录屏", "attempts": attempts, "retryable": False}
    problems = recording_problems(info, log)
    return {"ok": not problems, "reason": "；".join(problems[:2]), "attempts": attempts,
            "retryable": bool(problems) and retryable}


def _wanted(parent: Path, task: dict, side: str, args) -> bool:
    """--only-missing 只补缺的；--retry-failed 只补缺的与上次失败的。

    启动失败（startup_failed）算产物事实，默认不自动补录：修好再录就换了产物。
    确实要重录得显式加 --retry-startup-failed。
    setup 没过是另一回事：那是环境问题，按无效轮重跑，自动补录（有次数上限）。
    """
    if C.is_frozen(parent, task["子文件夹名称"]) and not getattr(args, "force", False):
        # 已提交记录冻结：重录会换掉平台上那份证据，要重录得显式 --force
        return False
    if not (getattr(args, "only_missing", False) or getattr(args, "retry_failed", False)):
        return True
    folder = task["子文件夹名称"]
    records = C.side_dir(parent, folder, side, "records")
    target = records / "recording.mp4"
    if not target.exists():
        return True
    info = C.read_json(records / "recording.json", {}) or {}
    segments = info.get("segments") or {}
    listening = (info.get("startup") or {}).get("listening")
    if setup_failed_flag(info):
        return recording_attempt_count(parent, folder, side) < MAX_AUTO_RECORD_ATTEMPTS
    if info.get("startup_failed") and not getattr(args, "retry_startup_failed", False):
        # 产物起不来算产物事实，默认不自动补录：修好再录就换了产物
        return False
    if listening is True and (not segments.get("has_page")
                              or segments.get("terminal_covers_ready") is False):
        # 已有录屏缺页面段或没录到就绪时刻，按缺的补
        return True
    if getattr(args, "retry_failed", False):
        return bool(info.get("failed_reason"))
    return False


def recording_problems(info: dict, log: dict) -> list[str]:
    """一段录屏合不合格：两段齐全、时长分辨率达标、启动段录到了就绪那一刻。"""
    problems: list[str] = []
    if setup_failed_flag(log):
        # setup 没过 = 我们的准备步骤没跑通（装依赖超时、构建失败），
        # 不是"产物起不来"那种要照实写进理由的事实。2026-09-19 实测有 4 条这样的
        # 录屏被标成 ok、check 也不报，结果被当成已交付不再补录。
        problems.append("setup 没过（装依赖/初始化没跑通），这条按无效轮重跑，不算有效录屏")
    if info.get("duration", 0) > TOTAL_MAX:
        problems.append(f"时长 {info.get('duration')} 秒超过 {TOTAL_MAX} 秒")
    if (info.get("width"), info.get("height")) != (TARGET_W, TARGET_H):
        problems.append(f"分辨率 {info.get('width')}x{info.get('height')} 不是 1280x720")
    if log.get("failed_reason") and not log.get("startup_failed"):
        problems.append(f"录屏本身失败: {log.get('failed_reason')}")
    segments = log.get("segments") or {}
    listening = (log.get("startup") or {}).get("listening")
    terminal_seconds = segments.get("terminal_seconds") or 0
    if terminal_seconds and float(terminal_seconds) < MIN_TERMINAL_SEGMENT:
        problems.append(f"启动段只有 {terminal_seconds} 秒，太短")
    if listening is True and not segments.get("has_page"):
        problems.append("服务起得来却没有页面演示段，录屏不完整")
    if listening is True and segments.get("terminal_covers_ready") is False:
        problems.append("启动段没录到服务就绪那一刻，只有启动前半截")
    return problems


def terminal_automation_ok(*, probe_window: bool = False) -> tuple[bool, str]:
    """能不能给 Terminal 发 Apple 事件（窗口录制要用）。

    `get version` 这类只读查询不需要自动化授权就能过，所以体检要真开一次窗口：
    `do script` 拿到窗口号再立刻关掉，才是录制时真正走的路径。
    """
    def denied(text: str) -> bool:
        return "-1743" in text or "not allowed" in text.lower() or "未获得授权" in text

    hint = ("没有把 Apple 事件发给 Terminal 的权限：系统设置 → 隐私与安全性 → "
            "自动化 里给运行脚本的终端勾上控制 Terminal")
    if not probe_window:
        result = C.run_command(["osascript", "-e", 'tell application "Terminal" to get version'])
        text = (result.stdout or result.stderr).strip()
        if result.returncode == 0 and text:
            return True, f"{text.splitlines()[0][:20]}（未试 do script）"
        return False, hint if denied(text) else (text[:200] or "osascript 返回空")
    opened = osascript('tell application "Terminal" to do script ""')
    if denied(opened):
        return False, hint
    window_id = parse_window_id(opened)
    if not window_id:
        return False, f"do script 没返回窗口号: {opened[:160]}"
    close_terminal_window(window_id)
    return True, f"能开终端窗口（窗口号 {window_id}）"


def screen_recording_ok() -> tuple[bool | None, str]:
    """屏幕录制权限。拿不到检测接口就返回未知，交给真正录制时兜底。"""
    try:
        import Quartz
    except ImportError:
        return None, "没有 pyobjc，跳过检测"
    checker = getattr(Quartz, "CGPreflightScreenCaptureAccess", None)
    if checker is None:
        return None, "系统没有提供检测接口，跳过"
    try:
        allowed = bool(checker())
    except Exception as exc:  # noqa: BLE001
        return None, f"检测失败: {exc}"
    return allowed, "已授权" if allowed else "未授权，窗口录制拿不到画面"


def document_window_ok() -> tuple[bool, str]:
    """没有 Apple 事件授权时，.terminal 文档这条路能不能走。"""
    if not shutil.which("open"):
        return False, "找不到 open 命令"
    terminals = ["/System/Applications/Utilities/Terminal.app",
                 "/Applications/Utilities/Terminal.app"]
    if not any(Path(path).exists() for path in terminals):
        return False, "找不到 Terminal.app"
    try:
        import Quartz  # noqa: F401 - 用来按窗口标题反查 CGWindowID
    except ImportError:
        return False, "没有 pyobjc（Quartz），拿不到窗口号"
    return True, "可以开 .terminal 文档并按窗口标题录"


def doctor_report(terminal_capture: str = "headless") -> dict:
    """录屏前的体检：缺什么一次性说清，别让整批跑到一半才发现。"""
    checks = []

    def add(name: str, ok: bool | None, detail: str, *, blocking: bool = True) -> None:
        checks.append({"check": name, "ok": ok, "blocking": blocking, "detail": detail})

    try:
        ffmpeg = C.ffmpeg_path()
        add("ffmpeg", True, ffmpeg)
    except Exception as exc:  # noqa: BLE001
        add("ffmpeg", False, str(exc))
    try:
        import playwright  # noqa: F401

        add("playwright", True, "已安装")
    except ImportError as exc:
        add("playwright", False, f"没装: {exc}")
    if terminal_capture == "headless":
        add("终端采集", True, "headless PTY：不打开 Terminal，不依赖屏幕录制权限")
        add("屏幕录制权限", None, "headless 模式不依赖屏幕录制", blocking=False)
    else:
        ok, detail = terminal_automation_ok(probe_window=True)
        if ok:
            add("终端开窗", True, f"Apple 事件可用（{detail}）")
        else:
            doc_ok, doc_detail = document_window_ok()
            add("终端开窗", doc_ok,
                f"Apple 事件不可用（{detail}）；改用 .terminal 文档方式：{doc_detail}",
                blocking=not doc_ok)
        screen_ok, screen_detail = screen_recording_ok()
        add("屏幕录制权限", screen_ok, screen_detail)
        if shutil.which("caffeinate"):
            add("caffeinate", True, shutil.which("caffeinate") or "")
        else:
            add("caffeinate", False, "找不到 caffeinate，屏幕睡着时窗口录制会挂死")
        asleep = display_asleep()
        add("屏幕状态", None if asleep is None else (not asleep),
            "屏幕睡着了，录屏前会被唤醒" if asleep else "屏幕醒着", blocking=False)
    blocking_bad = [c for c in checks if c["blocking"] and c["ok"] is False]
    return {"ok": not blocking_bad, "checks": checks,
            "blocking": [c["check"] for c in blocking_bad]}


def cmd_doctor(args) -> None:
    report = doctor_report(getattr(args, "terminal_capture", "headless"))
    C.print_json(report)
    if not report["ok"]:
        C.die("录屏体检没过： " + "；".join(
            f"{c['check']}: {c['detail']}" for c in report["checks"]
            if c["blocking"] and c["ok"] is False))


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
            latest = C.read_json(records / "attempts" / "latest.json", {}) or {}
            if not path.exists():
                rows.append({"folder": folder, "side": side, "missing": True,
                             "failed_reason": log.get("failed_reason", ""),
                             "last_attempt": latest.get("failed_reason", "")})
                continue
            info = probe_mp4(path)
            segments = log.get("segments") or {}
            listening = (log.get("startup") or {}).get("listening")
            problems = recording_problems(info, log)
            old_format = not segments
            notes = []
            if log.get("startup_failed"):
                notes.append("产物起不来，按事实写进理由，不要修好再补录")
            if old_format:
                notes.append("老格式录屏，没有两段与就绪记录，必要时用 --force 重录")
            if log.get("terminal_fallback"):
                notes.append("这一版是退回定时录制的，不保证录到就绪时刻")
            elif listening is True and segments.get("terminal_covers_ready") is None:
                notes.append("看不出是否录到就绪时刻，必要时重录")
            rows.append({
                "folder": folder, "side": side, "duration": info["duration"],
                "size": f"{info['width']}x{info['height']}",
                "failed_reason": log.get("failed_reason", ""),
                "startup_failed": log.get("startup_failed", ""),
                "segments": segments,
                "old_format": old_format,
                "last_attempt": latest.get("failed_reason", ""),
                "note": "；".join(notes),
                "problems": problems,
                "ok": not problems,
            })
    C.print_json({"parent": str(parent), "results": rows,
                  "bad": [r for r in rows if r.get("missing") or not r.get("ok")]})


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="CC GSB 录屏")
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("plan", "run", "check", "doctor"):
        p = sub.add_parser(name)
        p.add_argument("--parent", default="." if name == "doctor" else None,
                       required=name != "doctor")
        p.add_argument("--range", default="")
        if name == "run":
            p.add_argument("--skip-doctor", action="store_true",
                           help="跳过开跑前的录屏体检（不推荐）")
            p.add_argument("--side", choices=["A", "B", "both"], default="both")
            p.add_argument("--parallel", type=int, default=1,
                           help="并发录制数，默认 1（串行，最稳）")
            p.add_argument("--allow-concurrent", action="store_true",
                           help="允许第二个录屏进程同时跑（默认拒绝，服务与浏览器会互抢资源）")
            p.add_argument("--only-missing", action="store_true", help="只补缺录屏的侧")
            p.add_argument("--retry-failed", action="store_true", help="只补缺的与上次失败的")
            p.add_argument("--retry-startup-failed", action="store_true",
                           help="连产物起不来的也重录（默认不重录，按事实写进理由）")
            p.add_argument("--setup-timeout", type=int, default=DEFAULT_SETUP_TIMEOUT,
                           help="setup_cmd 的秒级上限")
            p.add_argument("--total-timeout", type=int, default=DEFAULT_RECORD_TIMEOUT,
                           help="单侧录屏的总墙钟上限")
            p.add_argument("--terminal-mode", choices=["auto", "fixed"], default="auto",
                           help="auto 一直录到服务就绪；fixed 退回按固定秒数定时录制")
            p.add_argument("--window-mode", choices=["auto", "applescript", "document"],
                           default="auto",
                           help="--terminal-capture window 时的开窗方式；无权限时自动用 document")
            p.add_argument("--force", action="store_true",
                           help="已有合格录屏时也重新录，默认失败不覆盖旧录屏")
            p.add_argument("--execute", action="store_true")
            p.add_argument("--confirm", default="")
        if name in ("run", "doctor"):
            p.add_argument("--terminal-capture", choices=["headless", "window"],
                           default="headless",
                           help="启动段采集方式：默认 headless PTY，不弹终端；window 保留旧窗口录制")
    return parser


def main() -> None:
    args = build_parser().parse_args()
    if args.command == "run" and args.execute and args.confirm != "RECORD":
        C.die("录屏 --execute 需要 --confirm RECORD")
    handler = {"plan": cmd_plan, "run": cmd_run, "check": cmd_check,
               "doctor": cmd_doctor}[args.command]
    try:
        handler(args)
    except C.GsbError as exc:
        C.die(str(exc))


if __name__ == "__main__":
    main()
