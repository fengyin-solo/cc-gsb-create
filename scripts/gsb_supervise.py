#!/usr/bin/env python3
"""批量守护：把「跑题 → 录屏 → 事实卡」一直推到全部交付，不用手写外壳脚本。

为什么要有它：2026-09-19 实测，项目里手写的 supervisor 用
`--timeout 7200 --stall-minutes 30 --batch-budget-minutes 1080` 覆盖默认预算跑了一整晚，
一条卡住的侧能占住一个槽位两小时，整批墙钟从预期的 8 小时拉到 25 小时。
这里按 skill 默认预算一轮一轮往下推，并在检测到预算被放大时明确告警。

用法：
  python3 scripts/gsb_supervise.py --parent <父目录> --range 1-26 \
      --parallel 5 --execute --confirm SUPERVISE
  # 后台跑：加 --detach，日志落在 <父目录>/runs/gsb-supervise.log

每一轮的节拍：
  1) 还有没推送的侧 → 起一轮 `gsb_runner.py pipeline`（默认预算），跑完等它退出；
  2) 两侧都推送了但缺录屏的编号 → `gsb_recorder.py run --only-missing`（单实例）；
  3) 重跑事实卡 `gsb_facts.py --execute`；
  4) 待交付数没往下走就累计一次「没进展」，连续两次就停下来报给用户，不再空转。
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import gsb_common as C  # noqa: E402

SKILL_DIR = Path(__file__).resolve().parent.parent
RUNNER = SKILL_DIR / "scripts" / "gsb_runner.py"
RECORDER = SKILL_DIR / "scripts" / "gsb_recorder.py"
FACTS = SKILL_DIR / "scripts" / "gsb_facts.py"
RESULT = SKILL_DIR / "scripts" / "gsb_result.py"
REASON = SKILL_DIR / "scripts" / "gsb_reason.py"
INTEGRITY = SKILL_DIR / "scripts" / "gsb_integrity.py"

REC = None  # 录屏模块按需加载：它带着 playwright / Quartz 这些重依赖

# 这几项放大默认值就会显著拉长墙钟，显式告警而不是默默照做
BUDGET_DEFAULTS = {
    # 必须与 gsb_runner.py 的 DEFAULT_* 保持一致，否则告警阈值算错
    "timeout": 60,
    "retry_timeout": 60,
    "stall_minutes": 8,
    "side_budget_minutes": 75,
    "batch_budget_minutes": 420,
}


def log(parent: Path, text: str) -> None:
    line = f"[supervise] {text}"
    print(line, flush=True)
    path = parent / "runs" / "gsb-supervise.log"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(f"{C.now_iso()} {line}\n")


def selected_tasks(parent: Path, numbers: list[int] | None) -> list[dict]:
    return [t for t in C.select_tasks(parent, numbers) if not C.is_skipped(t)]


def pending_sides(parent: Path, tasks: list[dict]) -> list[str]:
    """还没跑完的侧。

    `ready`（本地已提交、等对侧一起推）算跑完了：它的模型不再需要跑，
    真正推送由 runner 收尾的 flush 负责。

    `数据状态=废弃` 的记录整条跳过：平台判废弃的是终态，不换题、不重新出提示词、
    不重跑模型——把它算成「待交付」只会让守护一直空转着等它。
    """
    dropped = C.discarded_folders(parent)
    pending = []
    for task in tasks:
        folder = task["子文件夹名称"]
        if folder in dropped:
            continue
        for side in C.SIDES:
            state = C.read_json(C.side_dir(parent, folder, side, "runs") / "state.json", {}) or {}
            if state.get("status") not in ("pushed", "ready"):
                pending.append(f"{folder}-{side}")
    return sorted(pending)


def missing_recordings(parent: Path, tasks: list[dict]) -> list[int]:
    """只挑「两侧都推送完、录屏还缺或还无效」的编号：没跑完的侧不能录，否则录到半成品。

    「无效」指的是 setup 没过这类我们自己的准备步骤没跑通的情况（补录有次数上限）；
    「产物起不来」不算缺——那是要写进理由的产物事实，修好再录就换了产物。
    """
    dropped = C.discarded_folders(parent)
    need = []
    for task in tasks:
        folder = task["子文件夹名称"]
        if folder in dropped:
            # 判废弃的记录不重录：录屏换了，平台那份就对不上了。
            continue
        pushed, states = [], {}
        for side in C.SIDES:
            state = C.read_json(C.side_dir(parent, folder, side, "runs") / "state.json", {}) or {}
            pushed.append(state.get("status") == "pushed")
            states[side] = recording_state(parent, folder, side)
        if not all(pushed) or C.is_frozen(parent, folder):
            continue
        bad = [side for side in C.SIDES if not states[side]["ok"]]
        if bad and all(states[side]["retryable"] for side in bad):
            need.append(task["编号"])
    return need


def stuck_recordings(parent: Path, tasks: list[dict]) -> list[dict]:
    """录屏补了多次还是不行、已经停手等人工的侧：报出来，别默默卡着。"""
    stuck = []
    for task in tasks:
        folder = task["子文件夹名称"]
        for side in C.SIDES:
            state = recording_state(parent, folder, side)
            if not state["ok"] and not state["retryable"]:
                stuck.append({"编号": task["编号"], "unit": f"{folder}-{side}",
                              "原因": state["reason"], "尝试次数": state["attempts"]})
    return stuck


def waiting_push(parent: Path, tasks: list[dict]) -> list[dict]:
    """一侧已落地（ready）、另一侧迟迟没跑完的条目。

    延迟推送之下这种条目既不算"待交付"、又不满足"两侧都推送"，如果不在报告里点名，
    它会凭空消失：既不录屏、也不进结果表，用户还以为整批跑完了。
    """
    waiting = []
    for task in tasks:
        folder = task["子文件夹名称"]
        states = {}
        for side in C.SIDES:
            state = C.read_json(C.side_dir(parent, folder, side, "runs") / "state.json", {}) or {}
            states[side] = state.get("status", "未跑")
        if "ready" in states.values() and not all(v == "pushed" for v in states.values()):
            waiting.append({"编号": task["编号"], "folder": folder, "states": states})
    return waiting


def recording_state(parent: Path, folder: str, side: str) -> dict:
    """录屏状态：这里才 import gsb_recorder（它带着 playwright / Quartz 这些重依赖）。"""
    global REC
    if REC is None:
        import gsb_recorder as _recorder

        REC = _recorder
    return REC.recording_state(parent, folder, side)


REASON_GATE_LABELS = (
    ("未绑定轨迹", "还没有绑定原始轨迹事件"),
    ("模板腔", "批量套模板"),
    ("骨架雷同", "骨架雷同"),
    ("与轨迹不符", "过程句写了失败或没通过"),
    ("查重与长度", "重复"),
    ("其他", ""),
)


def reason_gate(parent: Path, args) -> dict:
    """收口体检：跑一遍严格档的理由闸门，把没绑定 / 模板腔 / 骨架雷同列出来。

    2026-09-23 加：以前守护只管跑题、录屏、事实卡，理由写没写好要靠人自己想起来跑
    `gsb_reason.py check`。cc-01798 那批就是这么漏的——44 条理由全是 schema v1（没有
    过程依据）、里面还大量是"改完 X 才让那条验证命令通过"的模板句，整批却看着"跑完了"。
    现在每轮和收口都体检一次，并把这些算进待办，不让整批在理由没写好时收工。
    """
    cmd = [sys.executable, str(REASON), "check", "--parent", str(parent)]
    if getattr(args, "range", ""):
        cmd += ["--range", args.range]
    try:
        result = C.run_command(cmd, cwd=parent, timeout=900)
    except Exception as exc:  # noqa: BLE001 - 体检本身失败不该拖垮守护
        return {"ok": False, "error": str(exc)[:200], "bad": [], "batch": [], "counts": {}}
    try:
        data = json.loads(result.stdout or "{}")
    except json.JSONDecodeError:
        return {"ok": False,
                "error": (result.stderr or result.stdout or "")[-300:],
                "bad": [], "batch": [], "counts": {}}
    bad: list[dict] = []
    counts: dict[str, int] = {}
    for row in data.get("rows") or []:
        problems = row.get("problems") or []
        if not problems:
            continue
        label = next((name for name, needle in REASON_GATE_LABELS
                      if needle and any(needle in item for item in problems)), "其他")
        counts[label] = counts.get(label, 0) + 1
        bad.append({"folder": row.get("folder"), "编号": row.get("编号"),
                    "类": label, "问题": problems[:2]})
    batch = data.get("batch_problems") or []
    for text in batch:
        label = next((name for name, needle in REASON_GATE_LABELS
                      if needle and needle in text), "其他")
        counts[label] = counts.get(label, 0) + 1
    gate = {"ok": bool(data.get("ok")) and not bad and not batch,
            "bad": bad, "batch": batch, "counts": counts,
            "updated_at": C.now_iso()}
    C.write_json(parent / "runs" / "reason-gate.json", gate)
    return gate


INTEGRITY_GATE_LABELS = (
    ("缺完整性", "完整性缺失"),
    ("打分不合法", "打分不合法"),
    ("反例不足", "必须先做反例"),
    ("缺四要素", "却不是 5 分，但没有写"),
    ("照抄理由", "与 GSB 理由有"),
    ("两侧撞车", "完整性描述有"),
    ("查重与长度", "雷同"),
    ("其他", ""),
)


def integrity_gate(parent: Path, args) -> dict:
    """收口体检：A / B 两侧的交付完整性打分与描述是否齐全、合规。

    甲方 2026-09-23 新增这两个字段，写在 `<任务目录>/verify/round-1.integrity.json`。
    跟理由体检同一个道理：不知道哪几条没写，整批就会看着"跑完了"。
    """
    cmd = [sys.executable, str(INTEGRITY), "check", "--parent", str(parent)]
    if getattr(args, "range", ""):
        cmd += ["--range", args.range]
    try:
        result = C.run_command(cmd, cwd=parent, timeout=900)
    except Exception as exc:  # noqa: BLE001 - 体检本身失败不该拖垮守护
        return {"ok": False, "error": str(exc)[:200], "bad": [], "batch": [], "counts": {}}
    try:
        data = json.loads(result.stdout or "{}")
    except json.JSONDecodeError:
        return {"ok": False, "error": (result.stderr or result.stdout or "")[-300:],
                "bad": [], "batch": [], "counts": {}}
    bad: list[dict] = []
    counts: dict[str, int] = {}
    for row in data.get("rows") or []:
        problems = row.get("问题") or []
        if not problems:
            continue
        label = next((name for name, needle in INTEGRITY_GATE_LABELS
                      if needle and any(needle in item for item in problems)), "其他")
        counts[label] = counts.get(label, 0) + 1
        bad.append({"folder": row.get("folder"), "编号": row.get("编号"),
                    "类": label, "问题": problems[:2]})
    batch = data.get("batch_problems") or []
    for text in batch:
        label = next((name for name, needle in INTEGRITY_GATE_LABELS
                      if needle and needle in text), "其他")
        counts[label] = counts.get(label, 0) + 1
    gate = {"ok": bool(data.get("ok")) and not bad and not batch,
            "bad": bad, "batch": batch, "counts": counts, "updated_at": C.now_iso()}
    C.write_json(parent / "runs" / "integrity-gate.json", gate)
    return gate


def report_integrity_gate(parent: Path, gate: dict, *, first: bool = False) -> None:
    if gate.get("error"):
        log(parent, f"完整性体检没能跑起来：{gate['error'][:160]}")
        return
    counts = gate.get("counts") or {}
    if gate.get("ok"):
        if first:
            log(parent, "完整性体检通过：A / B 两侧的打分与描述都齐、都合规")
        return
    detail = "、".join(f"{name} {count} 条" for name, count in counts.items()) or "无"
    log(parent, f"完整性体检：{len(gate.get('bad') or [])} 条不合格、批级问题 "
                f"{len(gate.get('batch') or [])} 条（{detail}）")
    for item in (gate.get("bad") or [])[:5]:
        log(parent, f"  {item.get('编号')} {item.get('folder')}：{item.get('类')} —— "
                    f"{(item.get('问题') or [''])[0][:90]}")
    log(parent, "完整性还没到可交付状态：先 `gsb_integrity.py digest` 看这一条两侧的"
                "产物与验证事件，写 `verify/round-1.integrity.json`（5 分要先做反例），"
                "再 `gsb_integrity.py review --execute` 与 `gsb_integrity.py check` 复检")


def reason_gate_line(gate: dict) -> str:
    if gate.get("error"):
        return f"理由体检没能跑起来：{gate['error'][:160]}"
    counts = gate.get("counts") or {}
    detail = "、".join(f"{name} {count} 条" for name, count in counts.items()) or "无"
    return (f"理由体检：{len(gate.get('bad') or [])} 条不合格、批级问题 "
            f"{len(gate.get('batch') or [])} 条（{detail}）")


def report_reason_gate(parent: Path, gate: dict, *, first: bool = False) -> None:
    """理由体检不合格时点名，并给出下一步该跑哪条命令。"""
    if gate.get("ok"):
        if first:
            log(parent, "理由体检通过：已写进表的理由都绑定了原始轨迹、没有模板腔")
        return
    log(parent, reason_gate_line(gate))
    for item in (gate.get("bad") or [])[:5]:
        log(parent, f"  {item.get('编号')} {item.get('folder')}：{item.get('类')} —— "
                    f"{(item.get('问题') or [''])[0][:90]}")
    for text in (gate.get("batch") or [])[:3]:
        log(parent, f"  批级：{text[:100]}")
    log(parent, "理由还没到可交付状态：先 `gsb_reason.py digest` 看这一条的原始事件，"
                "按它写过程句，再 `gsb_reason.py bind-process --execute` 绑定、"
                "`gsb_reason.py check` 复检；没绑定或模板腔的记录不算交付完成")


def run_step(argv: list[str], parent: Path) -> int:
    log(parent, "执行：" + " ".join(argv))
    proc = subprocess.run(argv, cwd=str(parent))
    return int(proc.returncode)


def warn_budgets(parent: Path, args) -> None:
    for key, default in BUDGET_DEFAULTS.items():
        value = getattr(args, key, None)
        if value and value > default * 1.5:
            log(parent, f"警告：{key}={value} 是默认 {default} 的 {value / default:.1f} 倍，"
                        "会显著拉长墙钟时间；确认是有意为之再继续")


def supervise(args) -> dict:
    parent = Path(args.parent).expanduser().resolve()
    numbers = C.parse_range(args.range) if args.range else None
    tasks = selected_tasks(parent, numbers)
    warn_budgets(parent, args)
    rounds, no_progress, last_pending = 0, 0, None
    last_gate_signature = None
    last_integrity_signature = None
    history: list[dict] = []
    while rounds < max(1, args.max_rounds):
        rounds += 1
        pending = pending_sides(parent, tasks)
        if not pending:
            waiting = waiting_push(parent, tasks)
            if waiting:
                log(parent, "这些条目卡在「一侧已落地、等对侧一起推」，不处理的话不会录屏也不会进结果表："
                            + "；".join(f"{item['folder']}{item['states']}" for item in waiting)
                            + "。对侧已经废掉不会再产出时，用 "
                              "gsb_runner.py push --parent <父目录> --range <编号> "
                              "--execute --confirm PUSH 显式放行")
            break
        if last_pending is not None and len(pending) >= last_pending:
            no_progress += 1
            log(parent, f"第 {rounds} 轮：待交付 {len(pending)} 侧，比上一轮没减少，"
                        f"没进展计数 {no_progress}/{args.max_stall_rounds}")
            if no_progress >= max(1, args.max_stall_rounds):
                log(parent, "连续多轮没有推进，停下来报用户，不再空转")
                break
        else:
            no_progress = 0
        last_pending = len(pending)
        log(parent, f"第 {rounds} 轮开始：待交付 {len(pending)} 侧 {pending[:8]}"
                    f"{'…' if len(pending) > 8 else ''}")
        cmd = [sys.executable, str(RUNNER), "pipeline", "--parent", str(parent),
               "--parallel", str(args.parallel)]
        if args.range:
            cmd += ["--range", args.range]
        if getattr(args, "machine_parallel", 0):
            cmd += ["--machine-parallel", str(args.machine_parallel)]
        cmd.append("--auto-parallel" if getattr(args, "auto_parallel", True)
                   else "--no-auto-parallel")
        if getattr(args, "parallel_ceiling", 0):
            cmd += ["--parallel-ceiling", str(args.parallel_ceiling)]
        if getattr(args, "no_machine_lease", False):
            cmd.append("--no-machine-lease")
        for key in BUDGET_DEFAULTS:
            value = getattr(args, key, None)
            if value:
                cmd += [f"--{key.replace('_', '-')}", str(value)]
        # 晚间收尾避让（平台提交时效 G15）默认开：参数在守护侧解析、在这里透传给 runner
        cmd += C.evening_guard_args(args)
        cmd += ["--execute", "--confirm", "PIPELINE"]
        run_step(cmd, parent)

        missing = missing_recordings(parent, tasks)
        if missing:
            log(parent, f"第 {rounds} 轮补录屏：{missing}")
            run_step([sys.executable, str(RECORDER), "run", "--parent", str(parent),
                      "--range", ",".join(str(n) for n in missing), "--side", "both",
                      "--only-missing", "--execute", "--confirm", "RECORD"], parent)
        stuck = stuck_recordings(parent, tasks)
        if stuck:
            log(parent, "这些侧的录屏补了多次还是不行，已停手等人工处理："
                        + "；".join(f"{item['unit']}（{item['原因']}，试过 {item['尝试次数']} 次）"
                                    for item in stuck))
        # 每轮都刷事实卡：录屏失败重录、或者外部手动补录，都会让证据指纹变化，
        # 不刷的话 `gsb_reason.py check` 会报"事实卡过期"，而操作者看不出为什么。
        facts_cmd = [sys.executable, str(FACTS), "--parent", str(parent)]
        if args.range:
            facts_cmd += ["--range", args.range]
        run_step(facts_cmd + ["--execute"], parent)
        # 每轮兜底补写结果表：理由写完并通过复核的记录不该在表外等着——
        # 主路径是 `gsb_reason.py review` 通过时当场落表，这里补的是
        # 「理由早就写好、复核也过了，但那一刻还没接上自动落表」的历史记录。
        append_cmd = [sys.executable, str(RESULT), "append", "--parent", str(parent)]
        if args.range:
            append_cmd += ["--range", args.range]
        run_step(append_cmd + ["--execute", "--confirm", "APPEND"], parent)
        # 每轮体检一次理由：没绑定轨迹、模板腔、骨架雷同都不算交付完成，
        # 早一轮发现，就少一批要返工的文案。计数变了才刷屏，避免每轮重复打印。
        gate = reason_gate(parent, args)
        gate_signature = json.dumps(gate.get("counts") or {}, ensure_ascii=False, sort_keys=True)
        if gate_signature != last_gate_signature:
            last_gate_signature = gate_signature
            report_reason_gate(parent, gate)
        integrity = integrity_gate(parent, args)
        integrity_signature = json.dumps(integrity.get("counts") or {}, ensure_ascii=False,
                                        sort_keys=True)
        if integrity_signature != last_integrity_signature:
            last_integrity_signature = integrity_signature
            report_integrity_gate(parent, integrity)
        history.append({"round": rounds, "pending": len(pending)})
        time.sleep(10)

    pending = pending_sides(parent, tasks)
    missing = missing_recordings(parent, tasks)
    stuck = stuck_recordings(parent, tasks)
    waiting = waiting_push(parent, tasks)
    gate = reason_gate(parent, args)
    report_reason_gate(parent, gate, first=True)
    integrity = integrity_gate(parent, args)
    report_integrity_gate(parent, integrity, first=True)
    summary = {"parent": str(parent), "rounds": rounds, "pending_sides": pending,
               "missing_recordings": missing, "stuck_recordings": stuck,
               "waiting_push": waiting, "reason_gate": gate,
               "integrity_gate": integrity, "history": history}
    log(parent, f"结束：还剩 {len(pending)} 侧未交付，缺录屏 {len(missing)} 条，"
                f"人工待处理录屏 {len(stuck)} 条，等对侧一起推 {len(waiting)} 条，"
                f"理由未过 {len(gate.get('bad') or [])} 条，"
                f"完整性未过 {len(integrity.get('bad') or [])} 条")
    C.print_json(summary)
    return summary


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="CC GSB 批量守护：一直推到全部交付")
    parser.add_argument("--parent", required=True)
    parser.add_argument("--range", default="")
    parser.add_argument("--parallel", type=int, default=C.DEFAULT_PARALLEL)
    parser.add_argument("--max-rounds", type=int, default=12, help="最多推这么多轮")
    parser.add_argument("--max-stall-rounds", type=int, default=2,
                        help="连续这么多轮待交付数没减少就停下来报用户")
    parser.add_argument("--machine-parallel", type=int, default=0,
                        help="整机共享的网关并发额度（透传给 pipeline；0=沿用整机档位文件里的）")
    parser.add_argument("--auto-parallel", action="store_true", default=True,
                        help="默认从 5 起跑；整机最高 5，不再按侧拆额度（默认开）")
    parser.add_argument("--no-auto-parallel", action="store_false", dest="auto_parallel",
                        help="固定使用 --parallel，不自动向上探档")
    parser.add_argument("--parallel-ceiling", type=int, default=0,
                        help="auto 模式上限；0=硬上限 5。多项目共享时传本项目份额")
    parser.add_argument("--no-machine-lease", action="store_true",
                        help="不参与整机槽位占位（只在排查时用）")
    for key, default in BUDGET_DEFAULTS.items():
        parser.add_argument(f"--{key.replace('_', '-')}", type=int, default=None,
                            help=f"覆盖 runner 的默认预算（默认 {default}，放大就会告警）")
    C.add_evening_guard_options(parser)
    parser.add_argument("--allow-concurrent", action="store_true",
                        help="允许第二个守护进程同时跑（默认拒绝）")
    parser.add_argument("--detach", action="store_true")
    parser.add_argument("--execute", action="store_true")
    parser.add_argument("--confirm", default="")
    return parser


def main() -> None:
    args = build_parser().parse_args()
    parent = Path(args.parent).expanduser().resolve()
    argv = [sys.executable, os.path.abspath(__file__), "--parent", str(parent)]
    if args.range:
        argv += ["--range", args.range]
    argv += ["--parallel", str(args.parallel), "--max-rounds", str(args.max_rounds),
             "--max-stall-rounds", str(args.max_stall_rounds)]
    if args.machine_parallel:
        argv += ["--machine-parallel", str(args.machine_parallel)]
    if args.parallel_ceiling:
        argv += ["--parallel-ceiling", str(args.parallel_ceiling)]
    if args.no_machine_lease:
        argv.append("--no-machine-lease")
    for key in BUDGET_DEFAULTS:
        value = getattr(args, key, None)
        if value:
            argv += [f"--{key.replace('_', '-')}", str(value)]
    argv += C.evening_guard_args(args)
    if not args.execute:
        argv.append("--dry-run")
    C.print_json({"parent": str(parent), "dry_run": not args.execute,
                  "pending_sides": pending_sides(parent, selected_tasks(
                      parent, C.parse_range(args.range) if args.range else None)),
                  "parallel": args.parallel, "argv": argv})
    if not args.execute:
        return
    if args.confirm != "SUPERVISE":
        C.die("确认口令不对：--execute 要配 --confirm SUPERVISE")
    if args.detach:
        log_path = parent / "runs" / "gsb-supervise.log"
        log_path.parent.mkdir(parents=True, exist_ok=True)
        # 子进程必须带上 --execute --confirm，否则它会退回 dry-run 立刻退出
        # （2026-09-19 实测：不加这两项，--detach 起来的守护进程打完一份计划 JSON 就没了）。
        child_argv = argv + ["--execute", "--confirm", "SUPERVISE"]
        with log_path.open("a", encoding="utf-8") as handle:
            proc = subprocess.Popen(child_argv, stdout=handle, stderr=subprocess.STDOUT,
                                    stdin=subprocess.DEVNULL, start_new_session=True)
        C.print_json({"detached": True, "pid": proc.pid, "log": str(log_path),
                      "argv": child_argv})
        return
    lock_path = parent / "runs" / "supervise.lock"
    lock_held = False
    if not args.allow_concurrent:
        lock = C.acquire_lock(lock_path, label="gsb_supervise")
        if not lock["ok"]:
            C.die(f"已经有一个守护进程在跑（pid {lock['pid']}，起于 {lock.get('started_at', '?')}）；"
                  "确认要并行再加 --allow-concurrent")
        lock_held = True
    try:
        supervise(args)
    finally:
        if lock_held:
            C.release_lock(lock_path)


if __name__ == "__main__":
    main()
