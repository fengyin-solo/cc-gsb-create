#!/usr/bin/env python3
"""整批交付看门狗：只要还有没交付的数据，就把 flow 拉起来接着跑。

为什么要有它（2026-10-02 现场）：

* flow 在 02:56 因为「连续多轮没有可落地的进展」退出（当时的口径就是退出、交回作者）；
* 唯一会重启它的 agent 那一轮，在 04:01 被
  `stream disconnected before completion: idle timeout waiting for SSE` 掐断；
* 于是 02:56 → 07:28 整批空转，靠人早上重新发消息才拉回来。

看门狗把「谁来看住 flow」这件事从对话轮次里拿出来。它只做一件事：**还有没交付的数据、
而 flow 不在跑，就按 `runs/flow/flow-args.json` 记的原命令行把它拉起来**。跑题、复核、
落表、提交仍由 flow 自己负责，看门狗不碰数据、不写平台。

用法（配 cron 或 Codex automation，每 10~20 分钟叫一次；`--once` 跑一轮就退出）：

    python3 scripts/gsb_watchdog.py status --parent "$PARENT"
    python3 scripts/gsb_watchdog.py run --parent "$PARENT" --once \
      --execute --confirm WATCHDOG
    # 常驻模式（自己不退出，直到整批交付或到 --max-hours）
    python3 scripts/gsb_watchdog.py run --parent "$PARENT" --loop --interval 600 \
      --execute --confirm WATCHDOG

它只报不做的事：`等作者` 非空时说明理由与完整性描述还没人写——那是作者的活（需要 agent
或人动手），看门狗不会代写，只会一直把机器保持在位，等作者写完由 flow 接手。

**被判废弃的记录不算「没交付」**（2026-10-02 甲方口径）：平台上判废弃（不可返修 /
`DISCARDED` / 已废弃）的是终态，结果表里 `数据状态=废弃` 那一行留着就行，不换题、不重新
出提示词、不重跑模型。看门狗按 `delivery_snapshot()` 判活，这类记录已经算交付，所以不会
因为它们把 flow 拉起来再跑一遍；输出里的 `废弃` 字段能直接看到是哪几条。
"""

from __future__ import annotations

import argparse
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import gsb_common as C  # noqa: E402
import gsb_flow as F  # noqa: E402

WATCHDOG_NAME = "watchdog.json"
WATCHDOG_LOG = "watchdog.log"
LOCK_NAME = "watchdog.lock"
PAUSE_NAME = "watchdog.pause"


def watchdog_path(parent: Path) -> Path:
    return F.flow_root(parent) / WATCHDOG_NAME


def watchdog_log_path(parent: Path) -> Path:
    return F.flow_root(parent) / WATCHDOG_LOG


def watchdog_lock_path(parent: Path) -> Path:
    return F.flow_root(parent) / LOCK_NAME


def pause_path(parent: Path) -> Path:
    """暂停哨兵：存在时看门狗只报不动手（想彻底停一批就用它）。"""
    return F.flow_root(parent) / PAUSE_NAME


def log(parent: Path, text: str) -> None:
    path = watchdog_log_path(parent)
    path.parent.mkdir(parents=True, exist_ok=True)
    line = f"[{C.now_iso()}] {text}"
    with path.open("a", encoding="utf-8") as handle:
        handle.write(line + "\n")
    print(line, flush=True)


def _read_watchdog(parent: Path) -> dict:
    return C.read_json(watchdog_path(parent), {}) or {}


def _write_watchdog(parent: Path, payload: dict) -> dict:
    record = {**_read_watchdog(parent), **payload, "updated_at": C.now_iso()}
    C.write_json(watchdog_path(parent), record)
    return record


def last_activity_ts(parent: Path) -> float:
    """最近一次「有东西在动」的时间戳：flow 状态、journal、心跳、产线日志、等待文件。

    flow 空转等作者时会每个轮询周期刷一次 `waiting.json`，所以这个值贴着当前时间；
    flow 被杀掉或卡死时它就停在原地，看门狗据此判断"活着但不动了"。
    """
    candidates = [
        F.state_path(parent),
        F.journal_path(parent),
        F.waiting_path(parent),
        F.producer_path(parent),
        parent / "runs" / "heartbeat.json",
        parent / "runs" / "gsb-flow-producer.log",
    ]
    stamps = []
    for path in candidates:
        try:
            stamps.append(path.stat().st_mtime)
        except OSError:
            continue
    return max(stamps) if stamps else 0.0


def _spawn_flow(parent: Path, options: list[str], extra: list[str] | None = None) -> dict:
    """按 flow-args.json 记的原口径把 flow 重新拉起来（独立会话，脱离本进程）。"""
    log_path = parent / "runs" / "flow-run.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    cmd = [sys.executable, str(F.SCRIPTS / "gsb_flow.py"), "resume",
           "--parent", str(parent)]
    cmd += [str(item) for item in options]
    cmd += [str(item) for item in (extra or [])]
    cmd += ["--execute", "--confirm", "FLOW"]
    printable = " ".join(cmd)
    with log_path.open("a", encoding="utf-8") as handle:
        handle.write(f"[watchdog] {C.now_iso()} 复活 flow：{printable}\n")
        process = subprocess.Popen(
            cmd,
            cwd=str(parent),
            stdin=subprocess.DEVNULL,
            stdout=handle,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
    return {"ok": True, "pid": process.pid, "command": printable, "log": str(log_path)}


def spawn_watchdog(parent: Path, *, interval: int = 600, max_hours: float = 72.0,
                   range_text: str = "", extra: list[str] | None = None) -> dict:
    """把一个**常驻**看门狗挂到后台：flow 起跑时自动调用，整批交付完它自己退出。

    2026-10-02：以前「挂看门狗」是 SKILL.md 里给作者的一条要求，靠跑 skill 的模型记得；
    改成 flow 自己带，跑任何项目都不再依赖谁记得。
    """
    log_path = parent / "runs" / "flow" / "watchdog-stdout.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    cmd = [sys.executable, str(Path(__file__).resolve()), "run",
           "--parent", str(parent),
           "--loop",
           "--interval", str(max(60, int(interval))),
           "--max-hours", str(max(1.0, float(max_hours)))]
    if range_text:
        cmd += ["--range", str(range_text)]
    cmd += [str(item) for item in (extra or [])]
    cmd += ["--execute", "--confirm", "WATCHDOG"]
    printable = " ".join(cmd)
    with log_path.open("a", encoding="utf-8") as handle:
        handle.write(f"[flow] {C.now_iso()} 自动挂看门狗：{printable}\n")
        process = subprocess.Popen(
            cmd,
            cwd=str(parent),
            stdin=subprocess.DEVNULL,
            stdout=handle,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
    return {"ok": True, "pid": process.pid, "command": printable, "log": str(log_path)}


def _kill_stalled_flow(pid: int, *, wait_seconds: float = 10.0) -> dict:
    """把卡死的 flow 收掉，好让看门狗把它重新拉起来。只在 --restart-stalled 下调用。"""
    result = {"pid": pid, "term": False, "kill": False}
    if not pid:
        return result
    try:
        os.kill(pid, signal.SIGTERM)
        result["term"] = True
    except OSError:
        return result
    deadline = time.time() + max(1.0, wait_seconds)
    while time.time() < deadline:
        if not C.pid_alive(pid):
            return result
        time.sleep(0.5)
    try:
        os.kill(pid, signal.SIGKILL)
        result["kill"] = True
    except OSError:
        pass
    for _ in range(20):
        if not C.pid_alive(pid):
            break
        time.sleep(0.5)
    return result


def check_once(parent: Path, args, *, spawner=_spawn_flow, alive=C.pid_alive) -> dict:
    """一个检查周期：交付完了就收工；flow 不在跑就拉起来；活着就不动它。"""
    numbers = C.parse_range(args.range) if args.range else None
    snapshot = F.delivery_snapshot(parent, numbers, execute=False)
    lock = C.read_json(F.lock_path(parent), {}) or {}
    flow_pid = int(lock.get("pid") or 0)
    flow_alive = bool(flow_pid and alive(flow_pid))
    producer = C.read_json(F.producer_path(parent), {}) or {}
    producer_pid = int(producer.get("pid") or 0)
    producer_alive = bool(producer_pid and producer.get("state") != "finished"
                          and alive(producer_pid))
    waiting = C.read_json(F.waiting_path(parent), {}) or {}
    stop = C.read_json(F.stop_path(parent), {}) or {}
    activity = last_activity_ts(parent)
    quiet = max(0.0, time.time() - activity) if activity else None
    base = {
        "parent": str(parent),
        "range": str(args.range or ""),
        "total": snapshot["total"],
        "未交付": snapshot["outstanding"],
        "废弃": snapshot.get("discarded") or [],
        "等作者": snapshot["waiting_author"],
        "flow_pid": flow_pid or None,
        "flow_alive": flow_alive,
        "producer_pid": producer_pid or None,
        "producer_alive": producer_alive,
        "quiet_seconds": round(quiet, 1) if quiet is not None else None,
        "waiting": waiting,
        "last_stop": stop,
    }

    if snapshot["done"]:
        base.update(action="done",
                    reason="整批交付完成（全部建过单或落到终态；被判废弃的算终态，不重跑）")
        return base

    if pause_path(parent).exists():
        base.update(action="paused",
                    reason="存在 runs/flow/watchdog.pause，看门狗只报不动手；"
                           "要它继续守着就删掉这个文件（gsb_watchdog.py resume）")
        return base

    stale_limit = max(60.0, float(args.stale_minutes) * 60)
    record = _read_watchdog(parent)

    if flow_alive:
        if quiet is not None and quiet > stale_limit and not producer_alive:
            if getattr(args, "restart_stalled", False) and args.execute:
                killed = _kill_stalled_flow(flow_pid)
                try:
                    F.lock_path(parent).unlink()
                except OSError:
                    pass
                log(parent, f"flow pid={flow_pid} 已 {quiet:.0f} 秒没有任何活动，收掉它准备重启")
                base.update(action="restart-stalled", quiet_seconds=round(quiet, 1),
                            killed=killed)
                flow_alive = False
            else:
                base.update(action="flow-stalled",
                            reason=f"flow 进程还活着，但已经 {quiet / 60:.1f} 分钟没有任何活动；"
                                   "加 --restart-stalled 可以让看门狗收掉它再拉起来")
                return base
        else:
            base.update(action="flow-running",
                        reason="flow 在跑" + ("，产线也在跑" if producer_alive
                                               else "，当前没有在跑的生产侧"))
            return base

    info = C.read_json(F.args_path(parent), {}) or {}
    options = [str(item) for item in (info.get("options") or [])]
    if not options and args.range:
        options = ["--range", str(args.range)]
    revives = int(record.get("revives") or 0)
    last_ts = float(record.get("last_revive_ts") or 0)
    now = time.time()
    if revives >= max(0, int(args.max_revives)):
        base.update(action="give-up",
                    reason=f"已经复活 {revives} 次，达到 --max-revives 上限，停下来等人看")
        return base
    if now - last_ts < max(0.0, float(args.cooldown_seconds)):
        base.update(action="cooldown",
                    reason=f"距上次复活只过了 {now - last_ts:.0f} 秒，按 --cooldown-seconds 先等一等")
        return base

    if not args.execute:
        base.update(action="would-revive",
                    reason="还有没交付的数据而 flow 不在跑；加 --execute --confirm WATCHDOG 就会拉起来",
                    command=["resume", "--parent", str(parent), *options])
        return base

    extra = ["--range", str(args.range)] if (args.range and "--range" not in options) else None
    spawned = spawner(parent, options, extra)
    if spawned.get("ok"):
        revives += 1
        _write_watchdog(parent, {
            "revives": revives,
            "last_revive_ts": now,
            "last_revive_at": C.now_iso(),
            "last_revive_pid": spawned.get("pid"),
            "last_revive_command": spawned.get("command"),
            "last_stop_seen": stop.get("stopped", ""),
            "reason": stop.get("stopped", "") or "flow 不在跑但还有未交付数据",
        })
        F.append_journal(parent, {"event": "watchdog", "action": "revive",
                                  "pid": spawned.get("pid"),
                                  "reason": stop.get("stopped", ""),
                                  "未交付": snapshot["outstanding"]})
        log(parent, f"还有 {len(snapshot['outstanding'])} 条没交付、flow 不在跑，"
                    f"已按原口径拉起 flow（pid={spawned.get('pid')}，第 {revives} 次）")
        base.update(action="revived", revives=revives, spawned=spawned)
        return base

    base.update(action="revive-failed", reason="拉起 flow 失败", spawned=spawned)
    return base


def _watch_loop(parent: Path, args) -> int:
    deadline = time.time() + max(0.1, float(args.max_hours)) * 3600
    while True:
        result = check_once(parent, args)
        C.print_json(result)
        if result.get("action") == "done":
            log(parent, "整批交付完成，看门狗收工")
            return 0
        if args.once:
            return 0 if result.get("action") != "give-up" else 3
        if time.time() >= deadline:
            log(parent, f"看门狗到 --max-hours 上限，还剩 {len(result.get('未交付') or [])} 条未交付")
            return 2
        time.sleep(max(5.0, float(args.interval)))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="整批交付看门狗：还有没交付的数据就把 flow 拉起来，直到全部交付")
    sub = parser.add_subparsers(dest="command", required=True)

    def common(p):
        p.add_argument("--parent", required=True)
        p.add_argument("--range", default="",
                       help="可选：只盯这一段编号（默认按 flow-args.json 里记的原范围）")
        p.add_argument("--execute", action="store_true")

    def options(p):
        p.add_argument("--loop", action="store_true",
                       help="常驻循环（默认只跑一轮；automation/cron 用默认的单次模式）")
        p.add_argument("--once", action="store_true",
                       help="本轮检查完就退出（等价于默认行为，显式写更清楚）")
        p.add_argument("--interval", type=int, default=600,
                       help="--loop 模式下的检查间隔，默认 600 秒")
        p.add_argument("--max-hours", type=float, default=48.0,
                       help="--loop 模式最多看这么久，默认 48 小时")
        p.add_argument("--max-revives", type=int, default=50,
                       help="最多复活 flow 多少次，默认 50")
        p.add_argument("--cooldown-seconds", type=int, default=60,
                       help="两次复活之间的最小间隔，默认 60 秒")
        p.add_argument("--stale-minutes", type=int, default=45,
                       help="flow 活着但多久没动静算卡住，默认 45 分钟")
        p.add_argument("--restart-stalled", action="store_true",
                       help="flow 卡住时收掉它再拉起来（默认只报不动手）")
        p.add_argument("--confirm", default="")

    status = sub.add_parser("status")
    common(status)
    options(status)

    run = sub.add_parser("run")
    common(run)
    options(run)

    pause = sub.add_parser("pause", help="暂停看门狗：只报不动手（想彻底停一批用这个）")
    common(pause)

    resume = sub.add_parser("resume", help="恢复看门狗")
    common(resume)
    return parser


def main() -> None:
    args = build_parser().parse_args()
    parent = Path(args.parent).expanduser().resolve()
    if args.command in ("pause", "resume"):
        path = pause_path(parent)
        if args.command == "pause":
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(f"paused at {C.now_iso()}\n", encoding="utf-8")
            C.print_json({"parent": str(parent), "action": "paused", "path": str(path),
                          "hint": "看门狗还在跑，但不再自动拉起 flow；要恢复执行 "
                                  "gsb_watchdog.py resume --parent <父目录>"})
        else:
            try:
                path.unlink()
            except OSError:
                pass
            C.print_json({"parent": str(parent), "action": "resumed",
                          "path": str(path), "exists": path.exists()})
        return
    if args.command == "status":
        args.execute = False
        result = check_once(parent, args)
        C.print_json(result)
        return
    if args.execute and args.confirm != "WATCHDOG":
        C.die("run --execute 需要 --confirm WATCHDOG（它会在 flow 不在跑时把整批拉起来）")
    if args.loop:
        acquired = C.acquire_lock(watchdog_lock_path(parent), label="gsb-watchdog")
        if not acquired.get("ok"):
            C.die(f"已有看门狗在运行: pid={acquired.get('pid')} "
                  f"label={acquired.get('label')}")
        try:
            sys.exit(_watch_loop(parent, args))
        finally:
            C.release_lock(watchdog_lock_path(parent))
    else:
        args.once = True
        sys.exit(_watch_loop(parent, args))


if __name__ == "__main__":
    main()
