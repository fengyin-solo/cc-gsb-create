#!/usr/bin/env python3
"""多项目批量：在项目父级目录（例如 ccGsb/）把多个子项目挨着跑完。

一层叫法先对齐：脚本里的 `--parent` 指的是**一个项目**（里面有
`solo-create-prompts.xlsx`、`gsb-task-repos.json` 和一堆任务目录），
这个入口里的 `--root` 指的是**项目的父级目录**（例如 `/…/ccGsb`，里面是
`cc-01642/`、`cc-02051/` 这些项目目录）。

单项目本地生产继续用 `gsb_supervise.py`，要滚动提交平台用 `gsb_flow.py`；
一次排队跑好几个项目用这个入口，它自己不改任何跑题逻辑，只是把每个项目的
守护 / 滚动编排脚本排好序、管住全局单实例和共享额度。

并发怎么分（2026-09-21 起）：

1. `--parallel` 是**整个批次共享**的网关额度（默认 5；账号级
   `max_parallel_requests=6`，保留 1 路余量后整机按 5 收口）。
   单项目内部不再按侧拆额度（两侧同模型），多项目时每个项目不超过自己的份额；
2. 项目之间默认**按额度叠着跑**：下一个项目在还有剩余额度时就起，
   每个项目的额度 = 剩余额度 - 在跑项目已经可能占用的部分；
3. 在跑项目的"可能占用"按 `min(它拿到的额度, 它还剩多少侧)` 算——只剩 1 侧在重试的
   项目再怎么也不会超过 1 个槽，剩下的额度立刻让给下一个项目，
   不会再出现"一个侧卡住、整批干等"；
4. 录屏仍然是项目内的单实例锁，构建缓存与 Chromium 的互抢由额度上限兜着；
5. 想回到老口径（一个项目整条走完再起下一个）用 `--no-overlap`。

项目内部默认是 `gsb_supervise.py` 的多轮滚动调度；加 `--auto-submit` 后改为
`gsb_flow.py`，生产、验收和平台提交在同一条状态机里推进（默认验收无误一条就立刻建单，
平台会拒收产出很久才提交的数据）。

用法：

  python3 scripts/gsb_batch.py status --root <父级目录>
  python3 scripts/gsb_batch.py plan   --root <父级目录> --projects cc-01642,cc-02051
  python3 scripts/gsb_batch.py run    --root <父级目录> --projects all \
      --parallel 5 --execute --confirm BATCH         # 加 --detach 后台跑
  python3 scripts/gsb_batch.py run    --root <父级目录> --projects all \
      --parallel 5 --rolling-local --execute --confirm BATCH
      # 本地滚动验收但不提交平台；跑完仍由用户手动发起提交
  python3 scripts/gsb_batch.py run    --root <父级目录> --projects all \
      --parallel 5 --auto-submit --submit-mode drain \
      --execute --confirm BATCH                      # 多项目滚动提交
      # 默认即时提交：验收无误一条就建单（平台会拒收产出很久才提交的数据）；
      # 要回旧口径（探路批次 + 账号级窗口）加 --submit-policy windowed

每个项目自己的编号范围用 `--range-map` 指定，分号分隔、内部可以带逗号：

  --range-map "cc-01642=1-10;cc-02051=1,3-5"

不写 `--range-map`（也不写全局 `--range`）就是每个项目按自己工作簿里的
全部主提示词跑；全局 `--range` 会套到所有项目上，编号对不上就直接报错。
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import gsb_common as C  # noqa: E402
import gsb_supervise as SUP  # noqa: E402

SKILL_DIR = Path(__file__).resolve().parent.parent
SUPERVISE = SKILL_DIR / "scripts" / "gsb_supervise.py"
FLOW = SKILL_DIR / "scripts" / "gsb_flow.py"

PROJECT_LOCKS = (
    "supervise.lock",
    "recorder.lock",
    "flow/flow.lock",
    "flow/producer.json",
)


# ---------------------------------------------------------------- 项目发现

def is_project(path: Path) -> bool:
    """一个目录算不算项目：有提示词工作簿 + 任务仓库清单。"""
    return (path / C.WORKBOOK_NAME).exists() and (path / C.REPO_MANIFEST).exists()


def discover_projects(root: Path) -> list[Path]:
    if not root.exists():
        C.die(f"父级目录不存在: {root}")
    return sorted((p for p in root.iterdir() if p.is_dir() and is_project(p)),
                  key=lambda p: p.name)


def select_projects(root: Path, spec: str) -> list[Path]:
    """`all` 或逗号分隔的项目目录名；顺序按用户给的顺序来。"""
    wanted = str(spec or "all").strip()
    if wanted in ("", "all", "*"):
        projects = discover_projects(root)
        if not projects:
            C.die(f"{root} 下面没找到项目目录（要有 {C.WORKBOOK_NAME} 与 {C.REPO_MANIFEST}）")
        return projects
    projects, missing = [], []
    for name in [x.strip() for x in wanted.split(",") if x.strip()]:
        path = root / name
        if not is_project(path):
            missing.append(name)
            continue
        projects.append(path)
    if missing:
        C.die(f"这些目录不是项目（缺 {C.WORKBOOK_NAME} 或 {C.REPO_MANIFEST}）: {missing}")
    return projects


def parse_range_map(text: str) -> dict[str, str]:
    """`项目=范围;项目=范围`：分号分隔条目，范围内部照旧可以用逗号。"""
    out: dict[str, str] = {}
    for chunk in str(text or "").split(";"):
        chunk = chunk.strip()
        if not chunk:
            continue
        if "=" not in chunk:
            C.die(f"--range-map 的条目要写成 项目=范围，收到 {chunk!r}")
        name, value = chunk.split("=", 1)
        out[name.strip()] = value.strip()
    return out


def numbers_for(project: Path, args, range_map: dict[str, str]) -> list[int] | None:
    text = range_map.get(project.name) or args.range or ""
    return C.parse_range(text) if text.strip() else None


def check_ranges(projects: list[Path], args, range_map: dict[str, str]) -> None:
    """先把"编号对不上"报清楚。

    全局 `--range` 会套到每个项目上，而各项目的编号集合并不一样；
    以前是跑到那个项目才由 `select_tasks` 抛错，多项目批量里看不出是谁的问题。
    """
    problems: list[str] = []
    for project in projects:
        text = range_map.get(project.name) or args.range or ""
        if not text.strip():
            continue
        try:
            rows = C.load_workbook_rows(project)
        except Exception as exc:  # noqa: BLE001 - 读不了工作簿就直说
            problems.append(f"{project.name}: 读不了提示词工作簿（{str(exc)[:120]}）")
            continue
        have = {row["编号"] for row in rows
                if str(row.get("提示词类型") or "").strip() in ("", "主提示词")}
        missing = [n for n in C.parse_range(text) if n not in have]
        if missing:
            problems.append(f"{project.name}: 工作簿里没有编号 {missing}"
                            f"（它有 {min(have) if have else 0}-{max(have) if have else 0}）")
    if problems:
        C.die("--range / --range-map 的编号对不上：\n  - " + "\n  - ".join(problems))


# ---------------------------------------------------------------- 现状

def live_lock(project: Path) -> dict | None:
    """这个项目上有没有活着的守护/录屏进程（按项目级锁文件判定）。"""
    for name in PROJECT_LOCKS:
        path = project / "runs" / name
        data = C.read_json(path, {}) or {}
        if name == "flow/producer.json" and data.get("state") == "finished":
            continue
        pid = int(data.get("pid") or 0)
        if pid and C._pid_alive(pid):
            return {"project": project.name, "lock": name, "pid": pid,
                    "label": data.get("label", ""), "started_at": data.get("started_at", "")}
    return None


def project_state(project: Path, numbers: list[int] | None,
                  *, require_submit: bool = False) -> dict:
    """一个项目的机器侧进度：待交付的侧、缺的录屏、缺的录屏方案、理由待办、结果表行数。"""
    tasks = SUP.selected_tasks(project, numbers)
    pending = SUP.pending_sides(project, tasks)
    missing_recordings = SUP.missing_recordings(project, tasks)
    plans_missing = [t["子文件夹名称"] for t in tasks
                     if not (project / t["子文件夹名称"] / "verify"
                             / "recording-plan.json").exists()]
    # 已交代完的记录 = 建过单的（任何结论）+ 本地标了废弃的。被判废弃的是终态，
    # 不重跑、不重新出题，所以它不该让整个项目一直算「还没交付」。
    terminal = C.terminal_folders(project)
    submitted_rows = sum(1 for task in tasks
                         if task["子文件夹名称"] in terminal)
    submission_done = submitted_rows >= len(tasks)
    state = {
        "project": project.name,
        "path": str(project),
        "tasks": len(tasks),
        "pushed_sides": len(tasks) * 2 - len(pending),
        "pending_sides": pending,
        "missing_recordings": missing_recordings,
        "plans_missing": plans_missing,
        "live_lock": live_lock(project),
        "submitted_rows": submitted_rows,
        "submission_done": submission_done,
        "done": (not pending and not missing_recordings
                 and (submission_done or not require_submit)),
    }
    state.update(reason_state(project, tasks))
    state["result_rows"] = result_rows(project)
    return state


def reason_state(project: Path, tasks: list[dict]) -> dict:
    """理由待办：缺 / 事实卡过期 / 被闸门拦下。写不出原因时只报错不炸批次。"""
    try:
        import gsb_reason as R

        payload = R.scan_reason_status(project, tasks)
        return {"reason_todo": {key: [item["folder"] for item in payload.get(key) or []]
                                for key in ("missing", "stale", "blocked")}}
    except Exception as exc:  # noqa: BLE001 - 理由扫描失败不能拖垮批量
        return {"reason_todo": {}, "reason_error": str(exc)[:200]}


def reason_gate_state(project: Path) -> dict:
    """收口体检（守护每轮写 runs/reason-gate.json）：没绑定 / 模板腔 / 骨架雷同的条数。

    2026-09-23 加：批量报告里要能直接看到"理由没写完"的项目，别只看跑题与录屏。
    """
    payload = C.read_json(project / "runs" / "reason-gate.json", {}) or {}
    if not payload:
        return {}
    return {"ok": bool(payload.get("ok")),
            "未过条数": len(payload.get("bad") or []),
            "批级问题": len(payload.get("batch") or []),
            "分类": payload.get("counts") or {},
            "updated_at": payload.get("updated_at") or ""}


def result_rows(project: Path) -> int:
    try:
        import gsb_result as RES

        return len(RES.load_rows(project))
    except Exception:  # noqa: BLE001 - 结果表读不了按 0 行算
        return 0


def collision_check(projects: list[Path]) -> None:
    """跨项目的任务目录名不能撞：容器名就是 `<任务目录名>-A/B`。"""
    seen: dict[str, str] = {}
    clashes: list[str] = []
    for project in projects:
        for task in SUP.selected_tasks(project, None):
            folder = task["子文件夹名称"]
            if folder in seen and seen[folder] != project.name:
                clashes.append(f"{folder} 同时出现在 {seen[folder]} 与 {project.name}")
            seen.setdefault(folder, project.name)
    if clashes:
        C.die("任务目录重名会让容器名互撞，先改名再跑：\n  - " + "\n  - ".join(clashes))


# ---------------------------------------------------------------- 跑

def project_command(project: Path, args, numbers: list[int] | None, share: int) -> list[str]:
    """构造单项目命令；滚动模式改用 gsb_flow，否则沿用 supervise。"""
    rolling = (getattr(args, "auto_submit", False)
               or getattr(args, "rolling_local", False))
    if rolling:
        cmd = [
            sys.executable, str(FLOW), "run",
            "--parent", str(project),
            "--parallel", str(max(1, share)),
            "--submit-mode", args.submit_mode,
            "--review-window", str(args.review_window),
            "--poll-seconds", str(args.flow_poll_seconds),
            "--max-hours", str(args.flow_max_hours),
            # 2026-10-02：整批没交付完之前不许收工。以前这里把 --max-stall-rounds 当
            # "没进展就退出"的阈值传给 flow，多项目夜里没人看时等于自己停表；现在只留
            # 复活额度，没进展时 flow 保持在线（等作者/等平台），由看门狗兜底。
            "--idle-exit-cycles", "0",
            "--producer-revives", str(max(1, args.max_rounds)),
            "--production-rounds", str(args.max_rounds),
            "--probe-timeout", str(args.probe_timeout),
            "--machine-parallel", str(args.parallel),
            "--parallel-ceiling", str(max(1, share)),
        ]
        # 提交通道口径透传：不写就按 gsb_flow 的默认（即时提交）。
        if getattr(args, "submit_policy", ""):
            cmd += ["--submit-policy", str(args.submit_policy)]
        if getattr(args, "submit_window", None) is not None:
            cmd += ["--submit-window", str(args.submit_window)]
        if getattr(args, "probe_count", None) is not None:
            cmd += ["--probe-count", str(args.probe_count)]
        if getattr(args, "auto_submit", False):
            cmd.append("--auto-submit")
        if numbers:
            cmd += ["--range", ",".join(str(n) for n in numbers)]
        cmd.append("--auto-parallel" if getattr(args, "auto_parallel", True)
                   else "--no-auto-parallel")
        for key in SUP.BUDGET_DEFAULTS:
            value = getattr(args, key, None)
            if value:
                cmd += [f"--{key.replace('_', '-')}", str(value)]
        # 晚间收尾避让（平台提交时效 G15）：批次只透传口径，调度在 runner 侧
        cmd += C.evening_guard_args(args)
        cmd += ["--execute", "--confirm", "FLOW"]
        return cmd

    cmd = [sys.executable, str(SUPERVISE), "--parent", str(project)]
    if numbers:
        cmd += ["--range", ",".join(str(n) for n in numbers)]
    cmd += ["--parallel", str(max(1, share)),
            "--max-rounds", str(args.max_rounds),
            "--max-stall-rounds", str(args.max_stall_rounds)]
    # 批次的 --parallel 就是这台机器的整机额度：显式告诉子进程，
    # 免得第一个起来的项目拿自己那份较小的份额（例如 3）把整机基准写小。
    cmd += ["--machine-parallel", str(args.parallel)]
    cmd.append("--auto-parallel" if getattr(args, "auto_parallel", True)
               else "--no-auto-parallel")
    cmd += ["--parallel-ceiling", str(max(1, share))]
    for key in SUP.BUDGET_DEFAULTS:
        value = getattr(args, key, None)
        if value:
            cmd += [f"--{key.replace('_', '-')}", str(value)]
    if getattr(args, "allow_project_concurrent", False):
        cmd.append("--allow-concurrent")
    cmd += ["--execute", "--confirm", "SUPERVISE"]
    return cmd


def run_project(project: Path, args, numbers: list[int] | None,
                log_path: Path | None) -> int:
    """前台跑一个项目的守护脚本，输出同时进终端与 <root>/runs/gsb-batch.log。

    `--detach` 起来的那个进程，stdout 本身就是 gsb-batch.log，所以传 None 让它
    只 echo，不然同一行会被写两遍。
    """
    cmd = project_command(project, args, numbers, args.parallel)
    return tee(cmd, cwd=project, log_path=log_path)


def tee(cmd: list[str], *, cwd: Path, log_path: Path | None) -> int:
    if log_path is None:
        return int(subprocess.call(cmd, cwd=str(cwd)))
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with log_path.open("a", encoding="utf-8") as handle:
        handle.write(f"\n===== {' '.join(cmd)} @ {C.now_iso()} =====\n")
        handle.flush()
        proc = subprocess.Popen(cmd, cwd=str(cwd), stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, text=True, bufsize=1)
        assert proc.stdout is not None
        for line in proc.stdout:
            handle.write(line)
            handle.flush()
            sys.stdout.write(line)
            sys.stdout.flush()
        return int(proc.wait())


def free_slots(active: dict, ceiling: int) -> int:
    """还能给下一个项目多少并发额度。

    在跑项目实际最多占用 `min(它拿到的额度, 它还剩多少侧)`：只剩一两侧在重试的
    项目不会再吃满额度，剩下的立刻可以分给后面的项目。
    """
    used = 0
    for entry in active.values():
        share = int(entry.get("share") or 0)
        pending = max(0, int(entry.get("pending") or 0))
        used += min(share, pending)
    return max(0, ceiling - used)


def spawn_project(project: Path, args, numbers: list[int] | None, share: int,
                  log_path: Path | None) -> tuple[subprocess.Popen, object]:
    """后台起一个项目的守护脚本，返回 (句柄, 日志句柄)；输出进批次日志。"""
    cmd = project_command(project, args, numbers, share)

    if log_path is None:
        proc = subprocess.Popen(cmd, cwd=str(project), stdout=subprocess.DEVNULL,
                                stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                                start_new_session=True)
        return proc, None
    log_path.parent.mkdir(parents=True, exist_ok=True)
    handle = log_path.open("a", encoding="utf-8")
    handle.write(f"\n===== {' '.join(cmd)} @ {C.now_iso()} =====\n")
    handle.flush()
    proc = subprocess.Popen(cmd, cwd=str(project), stdout=handle,
                            stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                            start_new_session=True)
    return proc, handle


def overlap_batch(projects: list[Path], range_map: dict[str, str], args,
                  log_path: Path | None, summary: dict, summary_path: Path) -> int:
    """按共享额度叠着跑：谁还有额度就起下一个项目，不让整批干等。

    返回 0 表示这一批正常跑完；非 0 是 `--stop-on-error` 命中的那个退出码
    （命中时不再起新项目，但已经在跑的项目会跑完，不半路砍掉）。
    """
    ceiling = max(1, args.parallel)
    queue = list(projects)
    active: dict[str, dict] = {}
    lock_notice: dict[str, float] = {}
    failure = 0
    stop_launching = False
    poll_seconds = max(0.05, float(getattr(args, "poll_seconds", 15) or 15))

    def finish(name: str, entry: dict, code: int) -> None:
        handle = entry.get("handle")
        if handle is not None:
            try:
                handle.close()
            except OSError:
                pass
        final = project_state(
            entry["project"], entry["numbers"],
            require_submit=bool(getattr(args, "auto_submit", False)),
        )
        record = {
            "project": name,
            "exit_code": code,
            "minutes": round((time.time() - entry["started"]) / 60, 1),
            "share": entry["share"],
            "overlapped": entry["overlapped"],
            "pending_sides": len(final["pending_sides"]),
            "missing_recordings": len(final["missing_recordings"]),
            "reason_todo": final.get("reason_todo", {}),
            "reason_gate": reason_gate_state(entry["project"]),
            "result_rows": final["result_rows"],
            "submitted_rows": final["submitted_rows"],
            "submission_done": final["submission_done"],
        }
        summary["projects"].append(record)
        C.write_json(summary_path, summary)
        print(f"[batch] {name} 这一轮结束：exit={code}，并发额度 {entry['share']}，"
              f"剩 {record['pending_sides']} 侧未交付、缺录屏 {record['missing_recordings']} 条",
              flush=True)

    try:
        while queue or active:
            for name, entry in list(active.items()):
                # 每个项目还剩多少侧要实时刷：额度就是按这个算的，
                # 项目从"还剩 30 侧"掉到"只剩 1 侧"时，剩下的额度要立刻让出来。
                entry["pending"] = len(project_state(
                    entry["project"], entry["numbers"],
                    require_submit=bool(getattr(args, "auto_submit", False)),
                )["pending_sides"])
                code = entry["proc"].poll()
                if code is None:
                    continue
                finish(name, entry, int(code))
                del active[name]
                if int(code) != 0 and args.stop_on_error and not failure:
                    failure = int(code)
                    stop_launching = True
                    print(f"[batch] {name} 退出码 {code}，--stop-on-error 生效："
                          "不再起新项目，等已起的项目跑完", flush=True)

            # 只要还有额度就起下一个项目；额度按在跑项目的剩余侧数实时算
            while queue and not stop_launching:
                project = queue[0]
                numbers = numbers_for(project, args, range_map)
                state = project_state(
                    project, numbers,
                    require_submit=bool(getattr(args, "auto_submit", False)),
                )
                if args.skip_done and state["done"]:
                    print(f"[batch] {project.name} 两侧都已交付，跳过"
                          f"（理由待办 {len(state['reason_todo'].get('missing') or [])} 条）",
                          flush=True)
                    summary["skipped"].append({"project": project.name, "reason": "已交付"})
                    queue.pop(0)
                    continue
                slot = free_slots(active, ceiling)
                if slot < 1:
                    break
                lock = live_lock(project)
                if lock:
                    now = time.time()
                    if now - lock_notice.get(project.name, 0) >= 60:
                        message = (f"[batch] {project.name} 上有别的守护在跑"
                                   f"（{lock['lock']} pid {lock['pid']}），等它结束再排")
                        print(message, flush=True)
                        lock_notice[project.name] = now
                    break
                overlapped = bool(active)
                share = min(ceiling, slot)
                print(f"[batch] 开始 {project.name}：待交付 {len(state['pending_sides'])} 侧、"
                      f"缺录屏 {len(state['missing_recordings'])} 条，"
                      f"并发额度 {share}{'（与在跑项目并行）' if overlapped else ''}", flush=True)
                proc, handle = spawn_project(project, args, numbers, share, log_path)
                active[project.name] = {
                    "project": project, "numbers": numbers, "share": share,
                    "overlapped": overlapped, "proc": proc, "handle": handle,
                    "pending": len(state["pending_sides"]), "started": time.time(),
                }
                queue.pop(0)

            if not queue and not active:
                break
            time.sleep(poll_seconds)
    finally:
        for entry in active.values():
            handle = entry.get("handle")
            if handle is not None:
                try:
                    handle.close()
                except OSError:
                    pass
    return failure


def wait_for_live_locks(projects: list[Path], root: Path, *, wait_minutes: int,
                        log_path: Path) -> None:
    """跑之前先确认这些项目上没有别的批次在跑：同一把 key 同时只能有一个批次。"""
    deadline = time.time() + max(0, wait_minutes) * 60
    while True:
        busy = [lock for lock in (live_lock(p) for p in projects) if lock]
        if not busy:
            return
        detail = "；".join(f"{b['project']} 的 {b['lock']}（pid {b['pid']}）" for b in busy)
        if time.time() >= deadline:
            C.die(f"这些项目上已经有批次在跑：{detail}。等它跑完再来，"
                  "或者加 --wait-live-minutes 让它排队等（别加 --allow-concurrent 硬上）。")
        message = f"[batch] 等待在跑的批次结束：{detail}"
        print(message, flush=True)
        with log_path.open("a", encoding="utf-8") as handle:
            handle.write(f"{C.now_iso()} {message}\n")
        time.sleep(60)


def dry_run_plan(root: Path, projects: list[Path], range_map: dict[str, str], args) -> dict:
    planned = []
    for project in projects:
        numbers = numbers_for(project, args, range_map)
        state = project_state(
            project, numbers,
            require_submit=bool(getattr(args, "auto_submit", False)),
        )
        planned.append({
            "project": project.name,
            "range": ",".join(str(n) for n in numbers) if numbers else "全部",
            "tasks": state["tasks"],
            "pending_sides": len(state["pending_sides"]),
            "missing_recordings": len(state["missing_recordings"]),
            "plans_missing": state["plans_missing"],
            "live_lock": state["live_lock"],
            "done": state["done"],
            "submitted_rows": state["submitted_rows"],
            "submission_done": state["submission_done"],
            "auto_submit": bool(getattr(args, "auto_submit", False)),
        })
    return {"root": str(root), "dry_run": True, "projects": planned,
            "skipped_done": [p["project"] for p in planned if p["done"]],
            "order": [p["project"] for p in planned],
            "overlap": not getattr(args, "no_overlap", False)}


def batch(args) -> dict:
    root = Path(args.root).expanduser().resolve()
    if getattr(args, "auto_submit", False) and getattr(args, "rolling_local", False):
        C.die("--auto-submit 与 --rolling-local 只能选一个")
    projects = select_projects(root, args.projects)
    range_map = parse_range_map(args.range_map)
    unknown = sorted(set(range_map) - {p.name for p in projects})
    if unknown:
        C.die(f"--range-map 里的项目不在这次选择里: {unknown}")
    collision_check(projects)

    log_path: Path | None = None if args.already_logged else root / "runs" / "gsb-batch.log"
    summary_path = root / "runs" / "gsb-batch-summary.json"
    mode = ("flow-submit" if getattr(args, "auto_submit", False)
            else "flow-local" if getattr(args, "rolling_local", False)
            else "supervise")
    summary: dict = {"root": str(root), "started_at": C.now_iso(),
                     "parallel": args.parallel,
                     "mode": mode,
                     "projects": [], "skipped": []}

    lock_path = root / "runs" / "gsb-batch.lock"
    lock_held = False
    if not args.allow_concurrent:
        lock = C.acquire_lock(lock_path, label=f"gsb_batch --projects {args.projects}")
        if not lock["ok"]:
            C.die(f"已经有一个多项目批次在跑（pid {lock['pid']}，"
                  f"起于 {lock.get('started_at', '?')}）；同一把 key 同时只能跑一个批次。")
        lock_held = True
    try:
        wait_for_live_locks(projects, root, wait_minutes=args.wait_live_minutes,
                            log_path=root / "runs" / "gsb-batch.log")
        if not getattr(args, "no_overlap", False) and len(projects) > 1:
            # 默认叠着跑：谁还有额度就起下一个项目，不让"某个项目只剩一两侧在重试"
            # 把整批的额度空着（2026-09-21 实测：cc-01685 只剩 1 侧，5 个槽位空转）。
            failure = overlap_batch(projects, range_map, args, log_path, summary, summary_path)
            if failure:
                C.die(f"有项目退出码 {failure}，--stop-on-error 要求就此停下")
            summary["finished_at"] = C.now_iso()
            summary["remaining"] = {
                p.name: len(project_state(
                    p, numbers_for(p, args, range_map),
                    require_submit=bool(getattr(args, "auto_submit", False)),
                )["pending_sides"])
                for p in projects}
            C.write_json(summary_path, summary)
            return summary
        for project in projects:
            numbers = numbers_for(project, args, range_map)
            state = project_state(
                project, numbers,
                require_submit=bool(getattr(args, "auto_submit", False)),
            )
            if args.skip_done and state["done"]:
                message = (f"[batch] {project.name} 两侧都已交付，跳过"
                           f"（理由待办 {len(state['reason_todo'].get('missing') or [])} 条）")
                print(message, flush=True)
                summary["skipped"].append({"project": project.name, "reason": "已交付"})
                continue
            if state["plans_missing"]:
                print(f"[batch] 注意：{project.name} 有 {len(state['plans_missing'])} 条缺 "
                      "verify/recording-plan.json，录屏会录不成，先补方案再排录屏",
                      flush=True)
            print(f"[batch] 开始 {project.name}：待交付 {len(state['pending_sides'])} 侧、"
                  f"缺录屏 {len(state['missing_recordings'])} 条", flush=True)
            started = time.time()
            code = run_project(project, args, numbers, log_path)
            final = project_state(
                project, numbers,
                require_submit=bool(getattr(args, "auto_submit", False)),
            )
            entry = {
                "project": project.name,
                "exit_code": code,
                "minutes": round((time.time() - started) / 60, 1),
                "pending_sides": len(final["pending_sides"]),
                "missing_recordings": len(final["missing_recordings"]),
                "reason_todo": final.get("reason_todo", {}),
                "reason_gate": reason_gate_state(project),
                "result_rows": final["result_rows"],
                "submitted_rows": final["submitted_rows"],
                "submission_done": final["submission_done"],
            }
            summary["projects"].append(entry)
            print(f"[batch] {project.name} 这一轮结束：exit={code}，"
                  f"剩 {entry['pending_sides']} 侧未交付、缺录屏 {entry['missing_recordings']} 条",
                  flush=True)
            C.write_json(summary_path, summary)
            if code != 0 and args.stop_on_error:
                C.die(f"{project.name} 退出码 {code}，--stop-on-error 要求就此停下")
            if project != projects[-1]:
                time.sleep(args.gap_seconds)
    finally:
        if lock_held:
            C.release_lock(lock_path)

    summary["finished_at"] = C.now_iso()
    summary["remaining"] = {
        p.name: len(project_state(
            p, numbers_for(p, args, range_map),
            require_submit=bool(getattr(args, "auto_submit", False)),
        )["pending_sides"])
        for p in projects}
    C.write_json(summary_path, summary)
    return summary


# ---------------------------------------------------------------- 命令

def cmd_status(args) -> None:
    root = Path(args.root).expanduser().resolve()
    projects = select_projects(root, args.projects)
    range_map = parse_range_map(args.range_map)
    payload = {"root": str(root), "batch_live": None, "projects": []}
    lock = C.read_json(root / "runs" / "gsb-batch.lock", {}) or {}
    if int(lock.get("pid") or 0) and C._pid_alive(int(lock["pid"])):
        payload["batch_live"] = {"pid": int(lock["pid"]), "started_at": lock.get("started_at", "")}
    for project in projects:
        state = project_state(project, numbers_for(project, args, range_map))
        payload["projects"].append(state)
    C.print_json(payload)


def cmd_plan(args) -> None:
    root = Path(args.root).expanduser().resolve()
    projects = select_projects(root, args.projects)
    check_ranges(projects, args, parse_range_map(args.range_map))
    collision_check(projects)
    C.print_json(dry_run_plan(root, projects, parse_range_map(args.range_map), args))


def cmd_run(args) -> None:
    root = Path(args.root).expanduser().resolve()
    projects = select_projects(root, args.projects)
    check_ranges(projects, args, parse_range_map(args.range_map))
    if not args.execute:
        C.print_json(dry_run_plan(root, projects, parse_range_map(args.range_map), args))
        return
    if args.confirm != "BATCH":
        C.die("确认口令不对：--execute 要配 --confirm BATCH")
    if args.detach:
        log_path = root / "runs" / "gsb-batch.log"
        argv = [sys.executable, os.path.abspath(__file__), "run",
                "--root", str(root), "--projects", args.projects,
                "--parallel", str(args.parallel),
                "--max-rounds", str(args.max_rounds),
                "--max-stall-rounds", str(args.max_stall_rounds),
                "--wait-live-minutes", str(args.wait_live_minutes),
                "--gap-seconds", str(args.gap_seconds)]
        argv.append("--auto-parallel" if getattr(args, "auto_parallel", True)
                    else "--no-auto-parallel")
        if getattr(args, "auto_submit", False):
            argv += [
                "--auto-submit",
                "--submit-mode", args.submit_mode,
                "--review-window", str(args.review_window),
                "--flow-poll-seconds", str(args.flow_poll_seconds),
                "--flow-max-hours", str(args.flow_max_hours),
                "--probe-timeout", str(args.probe_timeout),
            ]
            if getattr(args, "submit_policy", ""):
                argv += ["--submit-policy", str(args.submit_policy)]
            if getattr(args, "submit_window", None) is not None:
                argv += ["--submit-window", str(args.submit_window)]
            if getattr(args, "probe_count", None) is not None:
                argv += ["--probe-count", str(args.probe_count)]
        elif getattr(args, "rolling_local", False):
            argv += [
                "--rolling-local",
                "--review-window", str(args.review_window),
                "--flow-poll-seconds", str(args.flow_poll_seconds),
                "--flow-max-hours", str(args.flow_max_hours),
            ]
        if getattr(args, "parallel_ceiling", 0):
            argv += ["--parallel-ceiling", str(args.parallel_ceiling)]
        if args.range:
            argv += ["--range", args.range]
        if args.range_map:
            argv += ["--range-map", args.range_map]
        if args.skip_done:
            argv.append("--skip-done")
        if args.stop_on_error:
            argv.append("--stop-on-error")
        if args.allow_concurrent:
            argv.append("--allow-concurrent")
        if args.allow_project_concurrent:
            argv.append("--allow-project-concurrent")
        if args.no_overlap:
            argv.append("--no-overlap")
        argv += ["--poll-seconds", str(args.poll_seconds)]
        argv.append("--already-logged")
        for key in SUP.BUDGET_DEFAULTS:
            value = getattr(args, key, None)
            if value:
                argv += [f"--{key.replace('_', '-')}", str(value)]
        # 子进程必须带上 --execute --confirm，否则会退回 dry-run 立刻退出
        argv += ["--execute", "--confirm", "BATCH"]
        log_path.parent.mkdir(parents=True, exist_ok=True)
        with log_path.open("a", encoding="utf-8") as handle:
            proc = subprocess.Popen(argv, stdout=handle, stderr=subprocess.STDOUT,
                                    stdin=subprocess.DEVNULL, start_new_session=True)
        C.print_json({"detached": True, "pid": proc.pid, "log": str(log_path),
                      "summary": str(root / "runs" / "gsb-batch-summary.json"),
                      "argv": argv})
        return
    C.print_json(batch(args))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="CC GSB 多项目批量：把父级目录下的多个项目挨着跑完")
    subs = parser.add_subparsers(dest="command", required=True)

    for name, help_text in (("status", "只读看每个项目的进度"),
                            ("plan", "dry-run：看清这次会跑哪些项目、各跑多少条"),
                            ("run", "按顺序把项目挨着跑完")):
        p = subs.add_parser(name, help=help_text)
        p.add_argument("--root", required=True, help="项目父级目录，例如 /…/ccGsb")
        p.add_argument("--projects", default="all",
                       help="逗号分隔的项目目录名，或 all（默认）")
        p.add_argument("--range", default="", help="套到所有项目上的编号范围")
        p.add_argument("--range-map", default="",
                       help='每个项目自己的范围，如 "cc-01642=1-10;cc-02051=1,3-5"')
        if name == "status":
            continue
        p.add_argument("--parallel", type=int, default=C.DEFAULT_PARALLEL)
        p.add_argument("--auto-parallel", action="store_true", default=True,
                       help="默认从 5 起跑；整机最高 5，不按侧拆额度，多项目共享额度")
        p.add_argument("--no-auto-parallel", action="store_false", dest="auto_parallel",
                       help="固定使用 --parallel，不自动向上探档")
        p.add_argument("--parallel-ceiling", type=int, default=0,
                       help="auto 模式总上限；0=各项目按批次额度/份额计算")
        p.add_argument("--no-overlap", action="store_true",
                       help="回到老口径：一个项目整条走完再起下一个（默认是共享额度叠着跑）")
        p.add_argument("--poll-seconds", type=float, default=15,
                       help="叠着跑时多久检查一次额度与项目进度（默认 15 秒）")
        p.add_argument("--max-rounds", type=int, default=12)
        p.add_argument("--max-stall-rounds", type=int, default=2)
        p.add_argument("--wait-live-minutes", type=int, default=10,
                       help="发现已有批次在跑时最多等这么久（0 = 不等，直接报错）")
        p.add_argument("--gap-seconds", type=int, default=30,
                       help="两个项目之间歇多久，让容器与网关喘口气")
        p.add_argument("--skip-done", action="store_true", default=True,
                       help="已经全部交付的项目直接跳过（默认开）")
        p.add_argument("--no-skip-done", dest="skip_done", action="store_false")
        p.add_argument("--stop-on-error", action="store_true",
                       help="某个项目退出码非 0 就停下，不再跑后面的项目")
        p.add_argument("--allow-concurrent", action="store_true",
                       help="允许多项目批次并存（默认拒绝，别在共享 key 上这么干）")
        p.add_argument("--allow-project-concurrent", action="store_true",
                       help="透传给 gsb_supervise.py 的 --allow-concurrent")
        p.add_argument("--already-logged", action="store_true",
                       help="内部用：--detach 子进程的 stdout 已经指向 gsb-batch.log，"
                            "不要再写一遍")
        for key, default in SUP.BUDGET_DEFAULTS.items():
            p.add_argument(f"--{key.replace('_', '-')}", type=int, default=None,
                           help=f"覆盖 runner 的默认预算（默认 {default}，放大就会告警）")
        p.add_argument("--auto-submit", action="store_true",
                       help="项目内部改用 gsb_flow.py：边生产边验收，验收过一条就立刻提交平台")
        C.add_evening_guard_options(p)
        p.add_argument("--rolling-local", action="store_true",
                       help="项目内部改用 gsb_flow.py：边生产边验收，但不提交平台")
        p.add_argument("--submit-policy", choices=("immediate", "windowed"), default="",
                       help="immediate=验收过一条立刻建单（默认）；"
                            "windowed=旧口径，探路批次 + 账号级待质检窗口")
        p.add_argument("--submit-window", type=int, default=None,
                       help="windowed 口径的账号级待质检窗口，默认 5")
        p.add_argument("--probe-count", type=int, default=None,
                       help="windowed 口径的探路候选数，默认 10")
        p.add_argument("--submit-mode", choices=("guarded", "drain", "strict"),
                       default="drain", help="gsb_submit.py 的提交模式")
        p.add_argument("--review-window", type=int, default=10,
                       help="每个项目每轮最多自动复核多少条")
        p.add_argument("--flow-poll-seconds", type=int, default=30,
                       help="滚动编排检查生产与提交状态的间隔")
        p.add_argument("--flow-max-hours", type=float, default=12.0,
                       help="单个项目滚动编排的墙钟上限")
        p.add_argument("--probe-timeout", type=int, default=1800,
                       help="探路等待质检结论的秒数上限")
        # 2026-09-29 起：网关模型只用于跑 A/B 提示词，理由与完整性由作者手写，
        # 逐句复核固定走规则模式，这两个开关保留只为兼容旧命令行。
        p.add_argument("--flow-no-llm-review", action="store_true",
                       help="已废弃：逐句复核固定走规则模式")
        p.add_argument("--no-auto-author", dest="auto_author", action="store_false",
                       default=False,
                       help="已废弃：不再有自动草稿")
        if name == "run":
            p.add_argument("--execute", action="store_true")
            p.add_argument("--confirm", default="")
            p.add_argument("--detach", action="store_true")
    return parser


def main() -> None:
    args = build_parser().parse_args()
    try:
        if args.command == "status":
            cmd_status(args)
        elif args.command == "plan":
            cmd_plan(args)
        else:
            cmd_run(args)
    except C.GsbError as exc:
        C.die(str(exc))


if __name__ == "__main__":
    main()
