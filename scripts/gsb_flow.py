#!/usr/bin/env python3
"""GSB 滚动编排：生产、验收、结果落表和平台提交由一条状态机串起来。

这个脚本不替代 gsb_runner / gsb_recorder / gsb_reason / gsb_integrity /
gsb_result / gsb_submit，只负责三件事：

1. 从各工具已经落盘的证据推导每条数据的当前阶段；
2. 每次只推进“已经满足前置条件”的下一步；
3. 只有显式加 --auto-submit 时才写平台；写平台时默认是**即时提交**：验收过一条、
   本地闸门全过就立刻建单，不再等窗口凑批（平台对“产出很久还没提交”的数据会拒收）。
   旧口径的账号级窗口 + 探路批次仍在，用 --submit-policy windowed 显式开。

最重要的边界没有变：某条数据只有 A/B 两侧都推送、录屏和事实卡齐全、理由与完整性
复核都为 0 可疑句、结果表校验通过以后，才会进入提交队列。证据不全时只会在
本地阻塞，不会提前写平台。默认工作流仍是整批完成后由用户明确要求再提交。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import time
from collections import Counter
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import gsb_common as C  # noqa: E402

SKILL_DIR = Path(__file__).resolve().parent.parent
SCRIPTS = SKILL_DIR / "scripts"
RUNNER = SCRIPTS / "gsb_runner.py"
RECORDER = SCRIPTS / "gsb_recorder.py"
FACTS = SCRIPTS / "gsb_facts.py"
ACCEPTANCE = SCRIPTS / "gsb_acceptance.py"
REASON = SCRIPTS / "gsb_reason.py"
INTEGRITY = SCRIPTS / "gsb_integrity.py"
RESULT = SCRIPTS / "gsb_result.py"
SUBMIT = SCRIPTS / "gsb_submit.py"

FLOW_ROOT = "runs/flow"
STATE_NAME = "state.json"
JOURNAL_NAME = "journal.jsonl"
LOCK_NAME = "flow.lock"
PRODUCER_NAME = "producer.json"
SUBMIT_ORDER_NAME = "submit-order.json"
# 长跑不要"看着像跑完了"：flow 在想停的时候把「我为什么停 / 还差什么」落盘，
# 等作者手写理由时把「在等谁写什么」落盘。两个文件都是给人和看门狗看的。
WAITING_NAME = "waiting.json"
STOP_NAME = "stop.json"
ARGS_NAME = "flow-args.json"

PHASES = (
    "superseded",
    "skipped",
    "production",
    "evidence",
    "local_review",
    "ready_submit",
    "submit_queued",
    "qc_pending",
    "qc_repairable",
    "qc_passed",
    "abandoned",
    "blocked_author",
    "blocked_platform",
    "blocked_infra",
)
TERMINAL_PHASES = {"superseded", "skipped", "qc_passed", "abandoned"}
FORCED_PHASES = {"superseded", "skipped"}
SUBMITTED_PHASES = {"submit_queued", "qc_pending", "qc_repairable", "qc_passed", "abandoned"}
ABANDONED_MARKERS = ("不可返修", "已废弃", "本地废弃", "平台废弃")

# 提交通道口径：
#   immediate（默认）：验收过一条就立刻建单，不看账号窗口容量、不等探路批次出结论；
#   windowed（旧口径）：探路批次 + 账号级待质检窗口，攒够一批再滚动开窗。
SUBMIT_POLICIES = ("immediate", "windowed")
DEFAULT_SUBMIT_WINDOW = 5
DEFAULT_PROBE_COUNT = 10
QC_BRAKE_MIN_SETTLED = 10      # 即时提交的止损线：至少这么多条终态后才看打回率
# 止损给临期数据让路的时间窗（分钟）：离提交截止只剩这么久的记录照提不误。
# 2026-10-01 甲方口径：产出在 20:00 前的数据当天 20:00 前提不上去就直接废弃，
# 所以「打回率高先别提」在截止窗口里是错的——不提交是必废，提交还有机会。
QC_BRAKE_HOLDOFF_MINUTES = 90
# 重跑单侧解套的默认参数：新轨迹要离下一次截止留出这么久，才值得现在就跑。
RESCUE_MIN_RUNWAY_MINUTES = 90
RESCUE_ESTIMATE_MINUTES = C.EVENING_ESTIMATE_MINUTES
RESCUE_MAX_WAIT_MINUTES = 240


def _read_json(path: Path, default=None):
    return C.read_json(path, default)


def _write_json(path: Path, payload) -> None:
    C.write_json(path, payload)


def flow_root(parent: Path) -> Path:
    return Path(parent) / FLOW_ROOT


def state_path(parent: Path) -> Path:
    return flow_root(parent) / STATE_NAME


def journal_path(parent: Path) -> Path:
    return flow_root(parent) / JOURNAL_NAME


def lock_path(parent: Path) -> Path:
    return flow_root(parent) / LOCK_NAME


def producer_path(parent: Path) -> Path:
    return flow_root(parent) / PRODUCER_NAME


def submit_order_path(parent: Path) -> Path:
    return flow_root(parent) / SUBMIT_ORDER_NAME


def waiting_path(parent: Path) -> Path:
    """flow 还活着但推不动时写这里：在等谁写什么、还差几条。"""
    return flow_root(parent) / WAITING_NAME


def stop_path(parent: Path) -> Path:
    """flow 停下时写这里：停止原因、停止时间、还剩多少条没交付。"""
    return flow_root(parent) / STOP_NAME


def args_path(parent: Path) -> Path:
    """这次 flow 的启动参数：看门狗重启它时照着这条命令行复现。"""
    return flow_root(parent) / ARGS_NAME


def task_state_path(parent: Path, folder: str) -> Path:
    safe = folder.replace("/", "_").replace("\\", "_")
    return flow_root(parent) / "tasks" / f"{safe}.json"


def clear_waiting(parent: Path) -> None:
    try:
        waiting_path(parent).unlink()
    except OSError:
        pass


def write_waiting(parent: Path, payload: dict) -> dict:
    record = {"at": C.now_iso(), "pid": os.getpid(), **payload}
    _write_json(waiting_path(parent), record)
    return record


def clear_stop(parent: Path) -> None:
    try:
        stop_path(parent).unlink()
    except OSError:
        pass


def write_stop(parent: Path, payload: dict) -> dict:
    record = {"at": C.now_iso(), "pid": os.getpid(), **payload}
    _write_json(stop_path(parent), record)
    return record


def persist_args(parent: Path, argv: list[str], *, command: str = "resume") -> dict:
    """把这次 flow 的启动参数落盘，供看门狗/人工按原口径重启。

    2026-10-02：flow 停掉之后只能靠人翻 flow-run.log 才知道当初是怎么起的，重启口径
    全靠记忆。这里把「去掉子命令、--parent、--execute、--confirm 之后的那串选项」存下来，
    看门狗就能用 `resume` 原样复现。
    """
    drop_value = {"--parent", "--confirm"}
    drop_flag = {"--execute"}
    options: list[str] = []
    index = 0
    tokens = [str(token) for token in argv]
    if tokens and tokens[0] in ("run", "resume"):
        index = 1
    while index < len(tokens):
        token = tokens[index]
        if token in drop_value:
            index += 2
            continue
        if token in drop_flag:
            index += 1
            continue
        options.append(token)
        index += 1
    record = {
        "parent": str(parent),
        "command": command,
        "options": options,
        "argv": tokens,
        "updated_at": C.now_iso(),
    }
    _write_json(args_path(parent), record)
    return record


DELIVERED_PHASES = {"qc_passed", "abandoned", "skipped", "superseded"}


def delivery_snapshot(parent: Path, numbers: list[int] | None = None, *,
                      plan: dict | None = None, execute: bool = False) -> dict:
    """整批交付进度：建过单或落到终态的算交付，其余都算还没交付。

    2026-10-02 起 flow 用这个判断"能不能收工"，不再用"连续几轮没进展"——没进展只是
    在等作者手写理由，不是收工条件。
    """
    if plan is None:
        plan = plan_actions(parent, numbers, execute=execute)
    tasks = plan["state"]["tasks"]
    actions = plan["actions"]
    delivered: list[int] = []
    outstanding: list[int] = []
    discarded: list[int] = []
    for item in tasks:
        number = int(item["编号"])
        submitted = str(item.get("submitted_status") or "").strip()
        phase = str(item.get("phase"))
        if phase == "abandoned":
            # 被判废弃的是终态：算已交付，看门狗不因它拉起 flow、也不重出题重跑。
            discarded.append(number)
        if submitted or phase in DELIVERED_PHASES:
            delivered.append(number)
        else:
            outstanding.append(number)
    return {
        "parent": str(parent),
        "total": len(tasks),
        "delivered": sorted(delivered),
        "discarded": sorted(discarded),
        "outstanding": sorted(outstanding),
        "waiting_author": sorted(int(number) for number in actions["blocked_author"]),
        "actions": actions,
        "plan": plan,
        "done": not outstanding,
        "at": C.now_iso(),
    }


def append_journal(parent: Path, event: dict) -> None:
    path = journal_path(parent)
    path.parent.mkdir(parents=True, exist_ok=True)
    row = {"at": C.now_iso(), **event}
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(row, ensure_ascii=False, default=str) + "\n")


def _hash_text(*parts: str) -> str:
    digest = hashlib.sha256()
    for part in parts:
        digest.update(str(part or "").encode("utf-8"))
        digest.update(b"\0")
    return digest.hexdigest()[:16]


def generation_for(parent: Path, task: dict) -> str:
    manifest = C.read_json(Path(parent) / C.REPO_MANIFEST, {}) or {}
    entry = C.task_repo(manifest, task["子文件夹名称"])
    return _hash_text(task.get("提示词", ""), entry.get("base_commit", ""),
                      entry.get("repo", ""))


def _review_clean(path: Path) -> bool:
    record = _read_json(path, {}) or {}
    if not record:
        return False
    rows = record.get("句子") or record.get("可疑句") or []
    if isinstance(rows, list):
        return not any(str((item or {}).get("判定") or "").strip() == "可疑"
                       for item in rows if isinstance(item, dict))
    return int(record.get("可疑句数") or 0) == 0


def _status_category(status: str) -> str:
    """把本地提交状态归到四个互斥类，避免“未通过”被当成“通过”。"""
    text = str(status or "").strip()
    if not text:
        return ""
    labels = [item.strip() for item in re.findall(r"[（(]([^（）()]*)[）)]", text)]
    subject = "；".join(labels) or text
    code = subject.strip().upper()
    if code in {"QC_PASSED"}:
        return "passed"
    if code in {"PENDING_FIX", "REJECTED", "REJECT"}:
        return "repairable"
    if code in {"DISCARDED", "CANCELLED", "QC_FAILED", "FAILED"}:
        return "abandoned"
    if code in {"SUBMITTED", "QC_WAITING", "QC_RUNNING"}:
        return "pending"
    # "未通过"只是一句否定，不能被下面的"通过"子串吃掉。
    clean = subject.replace("未通过", "")
    if any(marker in clean for marker in ABANDONED_MARKERS):
        return "abandoned"
    if "可返修" in clean:
        return "repairable"
    if "质检通过" in clean or "通过" in clean:
        return "passed"
    return "pending"


def _side_state(parent: Path, folder: str, side: str) -> dict:
    return _read_json(C.side_dir(parent, folder, side, "runs") / "state.json", {}) or {}


def _submitted_status(parent: Path) -> dict[str, str]:
    return C.submitted_status(parent)


def _discarded_folders(parent: Path) -> set[str]:
    """结果表里本地标了废弃的文件夹：平台判废弃的记录也走这条路。"""
    return C.discarded_folders(parent)


def local_evidence(parent: Path, task: dict) -> dict:
    folder = task["子文件夹名称"]
    paths = C.task_paths(parent, folder)
    verify = paths["verify"]
    missing: list[str] = []
    for side in C.SIDES:
        if not (paths["records"] / side / "recording.mp4").exists():
            missing.append(f"{side}.recording")
        if not (verify / f"round-1.acceptance-{side}.json").exists():
            missing.append(f"{side}.acceptance")
        if not (verify / f"round-1.audit-{side}.json").exists():
            missing.append(f"{side}.audit")
    if not (verify / "round-1.facts.json").exists():
        missing.append("facts")
    return {"missing": missing}


def local_quality(parent: Path, task: dict) -> dict:
    folder = task["子文件夹名称"]
    verify = C.task_paths(parent, folder)["verify"]
    missing: list[str] = []
    # reason / integrity 是作者写的源文件；两个 review 文件由 flow 自动生成。
    # meta.json 只是可选覆盖项，append / difficulty 会按机器信号自动起草。
    for name in ("round-1.reason.json", "round-1.integrity.json"):
        if not (verify / name).exists():
            missing.append(name)
    if missing:
        return {"ok": False, "missing": missing, "problems": []}
    problems: list[str] = []
    reason_review = verify / "round-1.reason-review.json"
    integrity_review = verify / "round-1.integrity-review.json"
    if not reason_review.exists():
        problems.append("理由逐句复核尚未生成")
    elif not _review_clean(reason_review):
        problems.append("理由逐句复核还有可疑句")
    if not integrity_review.exists():
        problems.append("完整性逐句复核尚未生成")
    elif not _review_clean(integrity_review):
        problems.append("完整性逐句复核还有可疑句")
    try:
        import gsb_result as RES

        row = RES.row_for(parent, task)
        problems.extend(RES.validate_row(parent, row))
    except Exception as exc:  # noqa: BLE001 - 编排层只把错误转成阻塞原因
        problems.append(f"结果行校验失败: {str(exc)[:160]}")
    return {"ok": not problems, "missing": [], "problems": problems}


def derive_phase(parent: Path, task: dict, overrides: dict | None = None,
                 submitted: dict[str, str] | None = None,
                 discarded: set[str] | None = None) -> str:
    folder = task["子文件夹名称"]
    overrides = overrides or {}
    forced = str(overrides.get("phase") or "")
    if forced in FORCED_PHASES:
        return forced
    if C.is_skipped(task):
        return "skipped"
    # 平台上被判废弃（或作者本地标废弃）的记录是终态：不换题、不重新出提示词、不重跑。
    # 放在提交状态判断之前——有些废弃记录的表里只标了 `数据状态`，`提交状态` 还没回写，
    # 那时如果按本地状态推导就会一直停在 ready_submit，看门狗每轮都以为它还没交付，
    # 反复拉起 flow 去"补"，正是要避免的行为。
    if discarded is None:
        discarded = _discarded_folders(parent)
    if folder in discarded:
        return "abandoned"
    submitted = submitted if submitted is not None else _submitted_status(parent)
    status = str(submitted.get(folder) or "")
    if status:
        category = _status_category(status)
        if category == "passed":
            return "qc_passed"
        if category == "abandoned":
            return "abandoned"
        if category == "repairable":
            return "qc_repairable"
        return "qc_pending"
    sides = {side: _side_state(parent, folder, side) for side in C.SIDES}
    if any(state.get("status") not in ("pushed", "ready") for state in sides.values()):
        return "production"
    if any(state.get("status") != "pushed" for state in sides.values()):
        return "production"
    evidence = local_evidence(parent, task)
    if evidence["missing"]:
        return "evidence"
    quality = local_quality(parent, task)
    if quality["missing"]:
        return "blocked_author"
    if not quality["ok"]:
        return "local_review"
    return "ready_submit"


def task_snapshot(parent: Path, task: dict, previous: dict | None = None,
                  submitted: dict[str, str] | None = None,
                  discarded: set[str] | None = None) -> dict:
    folder = task["子文件夹名称"]
    previous = previous or _read_json(task_state_path(parent, folder), {}) or {}
    if submitted is None:
        submitted = _submitted_status(parent)
    if discarded is None:
        discarded = _discarded_folders(parent)
    generation = generation_for(parent, task)
    if previous.get("generation") and previous["generation"] != generation:
        phase = "superseded" if previous.get("phase") not in TERMINAL_PHASES else previous["phase"]
    else:
        phase = derive_phase(parent, task, previous, submitted=submitted, discarded=discarded)
    previous_phase = (previous.get("previous_phase", "")
                      if previous.get("phase") == phase else previous.get("phase", ""))
    now = C.now_iso()
    sides = {side: _side_state(parent, folder, side) for side in C.SIDES}
    # 产出时间要等两侧轨迹都封口才算数（还差一侧时，它只会比现在更晚）。
    landed = all(sides[side].get("status") == "pushed" for side in C.SIDES)
    return {
        "编号": int(task.get("编号") or 0),
        "folder": folder,
        "generation": generation,
        "phase": phase,
        "previous_phase": previous_phase,
        "updated_at": now,
        "sides": sides,
        "evidence": local_evidence(parent, task),
        "quality": local_quality(parent, task),
        # 产出时间与提交截止（平台 G15）：两侧轨迹封口那一刻就定死，之后的每个环节
        # 都要按它排优先级。只存稳定的两个时间点，剩余时间在展示时现算。
        "deadline": (C.deadline_for_task(parent, folder) if landed
                     else {"产出时间": "", "提交截止": "", "剩余秒": None, "状态": "pending"}),
        "submitted_status": str((submitted or {}).get(folder) or ""),
        "probe": previous.get("probe") or {},
        "submit": previous.get("submit") or {},
        "notes": previous.get("notes") or [],
    }


def _task_material(snapshot: dict) -> dict:
    return {key: value for key, value in snapshot.items() if key != "updated_at"}


def reconcile(parent: Path, numbers: list[int] | None = None, *, execute: bool = True) -> dict:
    tasks = C.select_tasks(parent, numbers)
    submitted = _submitted_status(parent)
    discarded = _discarded_folders(parent)
    previous_state = _read_json(state_path(parent), {}) or {}
    entries = []
    changed = []
    for task in tasks:
        before = _read_json(task_state_path(parent, task["子文件夹名称"]), {}) or {}
        after = task_snapshot(parent, task, before, submitted=submitted, discarded=discarded)
        task_changed = _task_material(before) != _task_material(after)
        if not task_changed and before.get("updated_at"):
            after["updated_at"] = before["updated_at"]
        entries.append(after)
        if before.get("phase") != after["phase"]:
            changed.append({"folder": after["folder"], "from": before.get("phase", "未开始"),
                            "to": after["phase"]})
            if execute:
                append_journal(parent, {"event": "phase", "folder": after["folder"],
                                        "generation": after["generation"],
                                        "from": before.get("phase", ""),
                                        "to": after["phase"]})
        if execute and task_changed:
            _write_json(task_state_path(parent, after["folder"]), after)
    state = {"parent": str(parent), "updated_at": C.now_iso(),
             "tasks": entries, "changed": changed}
    if execute:
        if (previous_state.get("parent") != state["parent"]
                or previous_state.get("tasks") != entries
                or previous_state.get("changed") != changed):
            _write_json(state_path(parent), state)
    return state


def _range_text(numbers: list[int]) -> str:
    values = sorted({int(number) for number in numbers if int(number) > 0})
    chunks: list[str] = []
    start = end = None
    for number in values:
        if start is None:
            start = end = number
        elif number == end + 1:
            end = number
        else:
            chunks.append(str(start) if start == end else f"{start}-{end}")
            start = end = number
    if start is not None:
        chunks.append(str(start) if start == end else f"{start}-{end}")
    return ",".join(chunks)


def _ordered_ready(parent: Path, state: dict, *, execute: bool = False) -> list[int]:
    """给提交队列一个稳定顺序：最早截止优先，其余按先来后到。

    平台按「产出时间」卡提交时效（G15），超时直接废弃。所以队列顺序不能再只看谁先
    做完，得看谁的截止更近：临期的先排前面，没有截止信息（两侧还没跑完）的排最后。
    同档里保持原有顺序，不会因为排序把先完成的记录反复插队。
    """
    entries = [item for item in state["tasks"] if item["phase"] == "ready_submit"]
    ready = {int(item["编号"]) for item in entries}
    previous = _read_json(submit_order_path(parent), {}) or {}
    ordered = [int(number) for number in previous.get("numbers") or [] if int(number) in ready]
    seen = set(ordered)
    for item in entries:
        number = int(item["编号"])
        if number not in seen:
            ordered.append(number)
            seen.add(number)
    deadlines = {int(item["编号"]): item.get("deadline") or {} for item in entries}

    def sort_key(number: int) -> tuple[int, int]:
        remaining = deadlines.get(number, {}).get("剩余秒")
        return (0, int(remaining)) if isinstance(remaining, int) else (1, 0)

    ordered = sorted(ordered, key=sort_key)
    if execute:
        _write_json(submit_order_path(parent), {
            "updated_at": C.now_iso(),
            "numbers": ordered,
            "generations": {str(item["编号"]): item["generation"] for item in entries},
            "deadlines": {str(item["编号"]): deadlines.get(int(item["编号"]), {})
                          for item in entries},
        })
    return ordered


def plan_actions(parent: Path, numbers: list[int] | None = None,
                 *, submit_window: int = 5, probe_count: int = 10,
                 execute: bool = False) -> dict:
    state = reconcile(parent, numbers, execute=execute)
    tasks = {int(item["编号"]): item for item in state["tasks"]}
    groups: dict[str, list[int]] = {}
    for phase in PHASES:
        groups[phase] = [number for number, item in tasks.items() if item["phase"] == phase]
    result = {
        "parent": str(parent),
        "state": state,
        "actions": {
            "production": groups["production"],
            "evidence": groups["evidence"],
            "local_review": groups["local_review"],
            "ready_submit": groups["ready_submit"],
            "qc_repairable": groups["qc_repairable"],
            "blocked_author": groups["blocked_author"],
            "blocked_platform": groups["blocked_platform"],
            "blocked_infra": groups["blocked_infra"],
            "qc_pending": groups["qc_pending"],
            "qc_passed": groups["qc_passed"],
            "abandoned": groups["abandoned"],
        },
        "submit_window": max(1, int(submit_window)),
        "probe_count": max(1, int(probe_count)),
        "submit_order": [],
    }
    candidates = _ordered_ready(parent, state, execute=execute)
    result["submit_order"] = candidates
    result["actions"]["ready_submit"] = candidates
    return result


def _run(cmd: list[str], parent: Path, *, execute: bool = True,
         capture: bool = False) -> dict:
    printable = " ".join(str(item) for item in cmd)
    print(f"[flow$] {printable}", flush=True)
    if not execute:
        return {"ok": True, "dry_run": True, "command": printable}
    completed = subprocess.run(
        [str(item) for item in cmd],
        cwd=str(parent),
        text=True,
        capture_output=capture,
        check=False,
    )
    return {
        "ok": completed.returncode == 0,
        "returncode": completed.returncode,
        "command": printable,
        "stdout": (completed.stdout or "") if capture else "",
        "stderr": (completed.stderr or "") if capture else "",
    }


def _runner_common(parent: Path, args) -> list[str]:
    cmd = [
        sys.executable, str(RUNNER), "pipeline",
        "--parent", str(parent),
        "--parallel", str(args.parallel),
        "--execute", "--confirm", "PIPELINE",
    ]
    if args.range:
        cmd += ["--range", args.range]
    if getattr(args, "machine_parallel", 0):
        cmd += ["--machine-parallel", str(args.machine_parallel)]
    if getattr(args, "parallel_ceiling", 0):
        cmd += ["--parallel-ceiling", str(args.parallel_ceiling)]
    cmd.append("--auto-parallel" if getattr(args, "auto_parallel", True)
               else "--no-auto-parallel")
    for key in ("timeout", "retry_timeout", "stall_minutes", "side_budget_minutes",
                "batch_budget_minutes"):
        value = getattr(args, key, 0)
        if value:
            cmd += [f"--{key.replace('_', '-')}", str(value)]
    # 晚间收尾避让：截止口径在跑题侧，参数从 flow 透传给 runner
    cmd += C.evening_guard_args(args)
    return cmd


def _spawn_producer(cmd: list[str], parent: Path) -> dict:
    log_path = parent / "runs" / "gsb-flow-producer.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    printable = " ".join(str(item) for item in cmd)
    print(f"[flow$] detach {printable}", flush=True)
    with log_path.open("a", encoding="utf-8") as handle:
        process = subprocess.Popen(
            [str(item) for item in cmd],
            cwd=str(parent),
            stdin=subprocess.DEVNULL,
            stdout=handle,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
    return {"ok": True, "pid": process.pid, "command": printable, "log": str(log_path)}


def _producer_state(parent: Path, *, mark_finished: bool = True) -> tuple[bool, dict]:
    record = _read_json(producer_path(parent), {}) or {}
    pid = int(record.get("pid") or 0)
    alive = bool(pid and record.get("state") != "finished" and C.pid_alive(pid))
    if mark_finished and not alive and record and record.get("state") != "finished":
        record = {**record, "state": "finished", "finished_at": C.now_iso()}
        _write_json(producer_path(parent), record)
    return alive, record


def _ensure_producer(parent: Path, args, spawner, results: list[dict]) -> bool:
    alive, record = _producer_state(parent)
    if alive:
        return True
    spawned = spawner(_runner_common(parent, args), parent)
    results.append(spawned)
    if not spawned.get("ok"):
        return False
    payload = {
        "pid": int(spawned.get("pid") or 0),
        "command": spawned.get("command", ""),
        "log": spawned.get("log", ""),
        "started_at": C.now_iso(),
        "range": args.range,
        "state": "running",
    }
    _write_json(producer_path(parent), payload)
    append_journal(parent, {"event": "producer", "action": "start", **payload})
    return True


def _sync_qc(parent: Path, args, runner) -> list[dict]:
    if not args.auto_submit:
        return []
    submitted = _submitted_status(parent)
    if not submitted:
        return []
    selected = C.select_tasks(parent, C.parse_range(args.range) if args.range else None)
    numbers = [int(task["编号"]) for task in selected
               if task["子文件夹名称"] in submitted]
    if not numbers:
        return []
    cmd = [sys.executable, str(SUBMIT), "sync-status", "--parent", str(parent)]
    cmd += ["--range", _range_text(numbers)]
    cmd.append("--execute" if args.execute else "")
    return [runner([item for item in cmd if item], parent,
                   execute=args.execute, capture=True)]


def _advance_once(parent: Path, args, *, runner, include_evidence: bool) -> tuple[dict, list[dict]]:
    numbers = C.parse_range(args.range) if args.range else None
    plan = plan_actions(parent, numbers, submit_window=args.submit_window,
                        probe_count=args.probe_count, execute=args.execute)
    actions = plan["actions"]
    results: list[dict] = []
    if include_evidence and actions["evidence"] and not args.skip_evidence:
        rng = _range_text(actions["evidence"])
        results.append(runner([sys.executable, str(RECORDER), "run", "--parent", str(parent),
                               "--range", rng, "--only-missing", "--retry-failed",
                               "--execute", "--confirm", "RECORD"], parent,
                              execute=args.execute))
        results.append(runner([sys.executable, str(FACTS), "--parent", str(parent),
                               "--range", rng, "--execute"], parent, execute=args.execute))
        results.append(runner([sys.executable, str(ACCEPTANCE), "accept", "--parent", str(parent),
                               "--range", rng, "--side", "both", "--execute"], parent,
                              execute=args.execute))
        results.append(runner([sys.executable, str(ACCEPTANCE), "audit", "--parent", str(parent),
                               "--range", rng, "--side", "both", "--execute"], parent,
                              execute=args.execute))
        plan = plan_actions(parent, numbers, submit_window=args.submit_window,
                            probe_count=args.probe_count, execute=args.execute)
        actions = plan["actions"]
    if actions["local_review"] and not args.skip_review:
        review_limit = max(1, int(getattr(args, "review_window", 10)))
        rng = _range_text(actions["local_review"][:review_limit])
        results.append(runner([sys.executable, str(REASON), "bind-process",
                               "--parent", str(parent), "--range", rng, "--execute"],
                              parent, execute=args.execute))
        results.append(runner([sys.executable, str(REASON), "check",
                               "--parent", str(parent), "--range", rng],
                              parent, execute=args.execute, capture=True))
        # 逐句复核走规则模式：网关模型只用于跑题，复核不占那把 key 的并发额度
        results.append(runner([sys.executable, str(REASON), "review",
                               "--parent", str(parent), "--range", rng,
                               "--execute", "--no-append"],
                              parent, execute=args.execute))
        results.append(runner([sys.executable, str(INTEGRITY), "review",
                               "--parent", str(parent), "--range", rng, "--execute"],
                              parent, execute=args.execute))
        results.append(runner([sys.executable, str(INTEGRITY), "check",
                               "--parent", str(parent), "--range", rng],
                              parent, execute=args.execute, capture=True))
        plan = plan_actions(parent, numbers, submit_window=args.submit_window,
                            probe_count=args.probe_count, execute=args.execute)
        actions = plan["actions"]
    if not args.skip_append and actions["ready_submit"]:
        results.append(runner([sys.executable, str(RESULT), "append",
                               "--parent", str(parent),
                               "--range", _range_text(actions["ready_submit"]),
                               "--execute", "--confirm", "APPEND"],
                              parent, execute=args.execute))
    if args.auto_submit:
        results.extend(_submit_window(parent, args, runner))
        plan = plan_actions(parent, numbers, submit_window=args.submit_window,
                            probe_count=args.probe_count, execute=args.execute)
    return plan, results


def _has_actionable(plan: dict, args) -> bool:
    actions = plan["actions"]
    checks = (
        (actions["production"], not args.skip_produce),
        (actions["evidence"], not args.skip_evidence),
        # blocked_author 不是可自动推进的活：理由与完整性由作者手写，
        # flow 只把它报出来，不再借网关模型代写（那会抢跑题的并发额度）。
        (actions["blocked_author"], False),
        (actions["local_review"], not args.skip_review),
        (actions["ready_submit"], bool(args.auto_submit)),
    )
    return any(items for items, enabled in checks if enabled)


def _probe_waiting(parent: Path, args, plan: dict) -> bool:
    if args.skip_probe or not args.auto_submit or submit_policy(args) == "immediate":
        return False
    probe = _read_json(flow_root(parent) / "probe.json", {}) or {}
    if not probe or probe.get("closed"):
        return False
    stored_range = str(probe.get("range") or "")
    if stored_range and stored_range != str(args.range or ""):
        return False
    submitted = {int(number) for number in probe.get("submitted") or []}
    if not submitted:
        return False
    details = {int(item["编号"]): item for item in plan["state"]["tasks"]}
    return any(not _terminal_qc(details.get(number, {}).get("submitted_status", ""))
               for number in submitted)


def _submit_wait_reason(results: list[dict]) -> str:
    waits = (
        "质检窗口已满",
        "探路批次尚未全部出质检结论",
        "账号提交调度器忙",
    )
    for item in results:
        reason = str(item.get("skipped") or "")
        if any(marker in reason for marker in waits):
            return reason
    return ""


def _submit_stop_reason(results: list[dict]) -> str:
    for item in results:
        reason = str(item.get("skipped") or "")
        if ("探路批次淘汰比例达到一半" in reason
                or "质检打回比例达到一半" in reason):
            return reason
    return ""


def run_flow(parent: Path, args, *, runner=_run, spawner=_spawn_producer,
             sleeper=time.sleep) -> dict:
    """滚动推进：生产常驻后台，主循环只做已经满足前置条件的下游动作。

    2026-10-02 定稿：**整批交付完之前不主动收工**。以前"连续几轮没进展"就退出，本意是
    把台面交给作者手写理由，但现场是唯一会重启它的 agent 那一轮在 04:01 被
    `stream disconnected ... idle timeout waiting for SSE` 掐断，flow 已经退出、没人拉回来，
    整批空转 4.5 小时。现在的分工是：

    * 还能推进（生产/证据/复核/落表/建单）就照常推进，producer 死了就补起；
    * 只剩作者手写的活（blocked_author）时**保持在线**，按 `--idle-poll-seconds` 放慢轮询，
      把"在等谁写哪几条"写进 `runs/flow/waiting.json`；
    * 只有整批都建过单/落到终态、或墙钟到顶、或平台侧触发止损时才停，并把原因写进
      `runs/flow/stop.json`；
    * 想恢复老口径（无进展即退）加 `--idle-exit-cycles N`。
    """
    results: list[dict] = []
    producer_rounds = 0
    producer_revives = 0
    deadline = time.time() + max(0.1, float(args.max_hours)) * 3600
    no_progress = 0
    sync_failures = 0
    last_signature = None
    started_at = time.time()
    numbers = C.parse_range(args.range) if args.range else None
    stop_reason = ""
    idle_exit_cycles = max(0, int(getattr(args, "idle_exit_cycles", 0) or 0))
    if not idle_exit_cycles:
        # 兼容老命令行：--max-idle-cycles 以前是"无进展就退出"的阈值
        idle_exit_cycles = max(0, int(getattr(args, "max_idle_cycles", 0) or 0))
    idle_poll = max(1.0, float(getattr(args, "idle_poll_seconds", 300) or 300))
    producer_revive_budget = max(0, int(getattr(args, "producer_revives", 3) or 0))
    producer_round_budget = max(1, int(args.production_rounds))

    if not args.execute:
        plan, cycle_results = _advance_once(
            parent, args, runner=runner, include_evidence=True)
        return {
            "flow": "rolling",
            "dry_run": True,
            "producer_rounds": 0,
            "submit_policy": submit_policy(args),
            "plan": plan,
            "results": cycle_results,
        }

    clear_stop(parent)
    clear_waiting(parent)

    if args.execute and not args.skip_produce:
        plan = plan_actions(parent, numbers, submit_window=args.submit_window,
                            probe_count=args.probe_count, execute=True)
        if plan["actions"]["production"]:
            _ensure_producer(parent, args, spawner, results)
            producer_rounds = 1

    while True:
        if time.time() >= deadline:
            stop_reason = "flow 达到 --max-hours 墙钟上限"
            break
        alive, producer = _producer_state(parent)
        sync_results = _sync_qc(parent, args, runner)
        results.extend(sync_results)
        if sync_results and any(not item.get("ok") for item in sync_results):
            sync_failures += 1
        else:
            sync_failures = 0
        if sync_failures >= 3:
            stop_reason = "连续 3 轮同步平台质检状态失败"
            break
        plan, cycle_results = _advance_once(
            parent, args, runner=runner, include_evidence=not alive)
        results.extend(cycle_results)

        if alive:
            no_progress = 0
            clear_waiting(parent)
            sleeper(max(1.0, float(args.poll_seconds)))
            continue

        signature = json.dumps(
            {
                "phases": [(item["编号"], item["phase"])
                           for item in plan["state"]["tasks"]],
                "probe": _read_json(flow_root(parent) / "probe.json", {}) or {},
            },
            ensure_ascii=False,
            sort_keys=True,
        )
        no_progress = 0 if signature != last_signature else no_progress + 1
        last_signature = signature

        stop_reason = _submit_stop_reason(cycle_results)
        if stop_reason:
            results.append({"stopped": stop_reason})
            break
        wait_reason = _submit_wait_reason(cycle_results)
        if wait_reason:
            no_progress = 0
            snapshot = delivery_snapshot(parent, numbers, plan=plan)
            write_waiting(parent, {
                "kind": "submit-window",
                "reason": wait_reason,
                "未交付": snapshot["outstanding"],
                "等作者": snapshot["waiting_author"],
                "下一步": "等平台/账号窗口放行；flow 不退出，按 --poll-seconds 继续轮询",
                "no_progress": no_progress,
            })
            sleeper(max(1.0, float(args.poll_seconds)))
            continue

        snapshot = delivery_snapshot(parent, numbers, plan=plan)
        if snapshot["done"]:
            # 整批都建过单 / 落到终态了，这才是收工信号
            stop_reason = ""
            break

        produce_left = plan["actions"]["production"] and not args.skip_produce
        if produce_left and (producer_rounds < producer_round_budget
                             or producer_revives < producer_revive_budget):
            if producer_rounds >= producer_round_budget:
                producer_revives += 1
            if _ensure_producer(parent, args, spawner, results):
                producer_rounds += 1
                clear_waiting(parent)
                continue

        if _probe_waiting(parent, args, plan):
            if time.time() - started_at >= max(1, int(args.probe_timeout)):
                stop_reason = "探路批次等待质检结论超时"
                break
            write_waiting(parent, {
                "kind": "probe",
                "reason": "探路批次还没全部出质检结论，账号窗口没开",
                "未交付": snapshot["outstanding"],
                "等作者": snapshot["waiting_author"],
                "no_progress": no_progress,
            })
            sleeper(max(1.0, float(args.poll_seconds)))
            continue

        # 还有没交付的，但 flow 自己推不动了：多半在等作者手写理由与完整性描述。
        # 保持在线（不再退出），把等待原因落盘，按 --idle-poll-seconds 放慢轮询。
        waiting_author = list(plan["actions"]["blocked_author"])
        write_waiting(parent, {
            "kind": "author" if waiting_author else "idle",
            "reason": ("等作者手写理由与完整性描述" if waiting_author
                       else "没有可自动推进的动作，等外部状态变化"),
            "未交付": snapshot["outstanding"],
            "等作者": waiting_author,
            "下一步": ("作者写 verify/round-1.reason.json 与 round-1.integrity.json 后，"
                       "flow 下一轮自动复核、落表并按截止提交"),
            "no_progress": no_progress,
        })
        if idle_exit_cycles and no_progress >= idle_exit_cycles:
            stop_reason = "连续多轮没有可落地的进展（--idle-exit-cycles 显式开启）"
            break
        sleeper(idle_poll if no_progress else max(1.0, float(args.poll_seconds)))
        continue

    alive, producer = _producer_state(parent)
    if not alive and producer and producer.get("state") != "finished":
        producer["state"] = "finished"
        producer["finished_at"] = C.now_iso()
        _write_json(producer_path(parent), producer)
    final = plan_actions(parent, numbers, submit_window=args.submit_window,
                         probe_count=args.probe_count, execute=args.execute)
    snapshot = delivery_snapshot(parent, numbers, plan=final)
    if not stop_reason:
        stop_reason = "全部交付完成" if snapshot["done"] else ""
    if stop_reason:
        results.append({"stopped": stop_reason})
        write_stop(parent, {
            "stopped": stop_reason,
            "parent": str(parent),
            "range": str(args.range or ""),
            "未交付": snapshot["outstanding"],
            "等作者": snapshot["waiting_author"],
            "counts": dict(sorted(Counter(item["phase"]
                                          for item in final["state"]["tasks"]).items())),
            "max_hours": float(args.max_hours),
            "producer_rounds": producer_rounds,
            "producer_revives": producer_revives,
            "run_seconds": round(time.time() - started_at, 1),
        })
        clear_waiting(parent)
    return {
        "flow": "rolling",
        "dry_run": not args.execute,
        "producer_rounds": producer_rounds,
        "producer_revives": producer_revives,
        "submit_policy": submit_policy(args),
        "delivery": {key: value for key, value in snapshot.items() if key != "plan"},
        "plan": final,
        "results": results,
    }


def _terminal_qc(status: str) -> bool:
    return _status_category(status) in ("passed", "abandoned")


def submit_policy(args) -> str:
    """这次 run 的提交通道口径：显式 --submit-policy 优先，默认即时提交。"""
    policy = str(getattr(args, "submit_policy", "") or "").strip().lower()
    return policy if policy in SUBMIT_POLICIES else "immediate"


def resolve_submit_policy(args):
    """把 --submit-policy 与窗口参数解析成最终口径，兼容旧命令行。

    --submit-window / --probe-count 只在 --submit-policy windowed 下生效；单独传这两个
    参数不再把整批切回旧口径（平台会拒收产出很久才提交的数据），只提示会被忽略。
    """
    policy = str(getattr(args, "submit_policy", "") or "").strip().lower()
    if policy not in SUBMIT_POLICIES:
        policy = "immediate"
        if (getattr(args, "submit_window", None) is not None
                or getattr(args, "probe_count", None) is not None):
            print("[flow] --submit-window / --probe-count 只在 --submit-policy windowed 下生效，"
                  "本次按即时提交（验收过一条立刻建单）；要回旧口径加 --submit-policy windowed",
                  file=sys.stderr, flush=True)
    args.submit_policy = policy
    if getattr(args, "submit_window", None) is None:
        args.submit_window = DEFAULT_SUBMIT_WINDOW
    if getattr(args, "probe_count", None) is None:
        args.probe_count = DEFAULT_PROBE_COUNT
    if not hasattr(args, "qc_brake"):
        args.qc_brake = True
    if not getattr(args, "qc_brake_min_settled", 0):
        args.qc_brake_min_settled = QC_BRAKE_MIN_SETTLED
    return args


class _FlowParser(argparse.ArgumentParser):
    """解析后立刻把提交通道口径落到 namespace 上，测试直接 parse 也拿到同样的值。"""

    def parse_args(self, args=None, namespace=None):
        parsed = super().parse_args(args, namespace)
        return resolve_submit_policy(parsed)


def _account_active_qc(parent: Path, runner) -> int | None:
    probe = runner([sys.executable, str(SUBMIT), "qc-status"], parent,
                   execute=True, capture=True)
    if not probe.get("ok"):
        return None
    try:
        payload = json.loads(probe.get("stdout") or "{}")
        return max(0, int(payload.get("在途质检") or 0))
    except (TypeError, ValueError, json.JSONDecodeError):
        return None


def _qc_brake(parent: Path, args, details: dict[int, dict]) -> dict | None:
    """即时提交的唯一止损：平台已出终态的样本打回过半时停手。

    这条只看平台真结论，不会因为“还在质检”把后面的数据压住——平台对产出很久才提交的
    数据会拒收，攒窗口等结论等于把合格数据放成废数据。真要关掉加 --no-qc-brake。

    止损碰到临期数据时让路（--qc-brake-holdoff-minutes，默认 90 分钟）：打回率高时
    后面的记录确实该缓一缓，但**截止就在眼前的记录缓不起**——不提交是必废，提交还有
    机会。这时只放行临期那几条，其余照旧停手，并在日志里把止损记成预警。
    """
    if not bool(getattr(args, "qc_brake", True)):
        return None
    settled = [item for item in details.values()
               if _terminal_qc(str(item.get("submitted_status") or ""))]
    minimum = max(1, int(getattr(args, "qc_brake_min_settled", QC_BRAKE_MIN_SETTLED) or 1))
    if len(settled) < minimum:
        return None
    failed = sum(1 for item in settled
                 if _status_category(str(item.get("submitted_status") or "")) != "passed")
    if failed * 2 >= len(settled):
        urgent = _deadline_urgent_numbers(details, args)
        if urgent:
            return {"warning": "质检打回比例达到一半，但这一批里有临期数据，只放行临期的那几条",
                    "settled": len(settled), "failed": failed, "urgent": urgent}
        return {"skipped": "质检打回比例达到一半，暂停滚动提交",
                "settled": len(settled), "failed": failed}
    return None


def _deadline_urgent_numbers(details: dict[int, dict], args) -> list[int]:
    """还没超时、但离截止只剩 holdoff 分钟以内的编号（超时的救不回来，不再放行）。"""
    holdoff = max(0, int(getattr(args, "qc_brake_holdoff_minutes",
                                 QC_BRAKE_HOLDOFF_MINUTES) or 0))
    if holdoff <= 0:
        return []
    urgent: list[int] = []
    for number, item in details.items():
        remaining = (item.get("deadline") or {}).get("剩余秒")
        if isinstance(remaining, int) and 0 <= remaining <= holdoff * 60:
            urgent.append(int(number))
    return sorted(urgent)


def _submit_immediate(parent: Path, args, runner, ready: list[int],
                      details: dict[int, dict]) -> list[dict]:
    """验收过一条就立刻建单：不看窗口容量，也不等前一批探路出结论。"""
    brake = _qc_brake(parent, args, details)
    if brake and brake.get("skipped"):
        return [brake]
    if brake and brake.get("urgent"):
        allowed = {int(number) for number in brake["urgent"]}
        ready = [int(number) for number in ready if int(number) in allowed]
        print(f"[flow] {brake['warning']}：{[int(n) for n in brake['urgent']]}", flush=True)
        append_journal(parent, {"event": "qc_brake_holdoff", **brake})
    rng = _range_text(ready)
    # preview 只读平台，dry-run 也要真跑一遍；否则 execute=False 时看不到实际会提交哪些。
    preview = runner([sys.executable, str(SUBMIT), "preview", "--parent", str(parent),
                      "--range", rng], parent, execute=True, capture=True)
    if not preview.get("ok"):
        return [{"skipped": "提交前预览失败", "preview": preview}]
    try:
        payload = json.loads(preview.get("stdout") or "{}")
    except json.JSONDecodeError:
        payload = {}
    eligible = [int(row["编号"]) for row in payload.get("rows") or []
                if row.get("will_submit")]
    if not eligible:
        return [{"skipped": "本轮没有通过提交前预览的数据", "preview": preview}]
    if not args.execute:
        return [{"dry_run": True, "policy": "immediate", "selected": ready,
                 "eligible": eligible, "preview": preview}]
    append_journal(parent, {"event": "submit", "policy": "immediate",
                            "numbers": sorted(int(number) for number in eligible)})
    result = runner([sys.executable, str(SUBMIT), "submit", "--parent", str(parent),
                     "--range", _range_text(eligible), "--mode", args.submit_mode,
                     "--no-settle", "--no-repair", "--execute", "--confirm", "SUBMIT"],
                    parent, execute=args.execute)
    return [result]


def _submit_window_locked(parent: Path, args, runner=_run) -> list[dict]:
    state = plan_actions(parent, C.parse_range(args.range) if args.range else None,
                         submit_window=args.submit_window, probe_count=args.probe_count,
                         execute=args.execute)
    ready = list(state["actions"]["ready_submit"])
    if not ready:
        return []
    details = {int(item["编号"]): item for item in state["state"]["tasks"]}
    if submit_policy(args) == "immediate":
        return _submit_immediate(parent, args, runner, ready, details)
    active = list(state["actions"]["qc_pending"]) + list(state["actions"]["qc_repairable"])
    probe = {}
    if not args.skip_probe:
        probe = _read_json(flow_root(parent) / "probe.json", {}) or {}
        current_range = str(args.range or "")
        stored_range = str(probe.get("range") or "")
        if stored_range and stored_range != current_range:
            # 同一项目换 range 继续跑时，旧探路窗口不能卡住新范围。
            # 旧记录仍由平台账号在途数兜底，新范围重新开一个探路窗口。
            probe = {
                "numbers": [],
                "submitted": [],
                "closed": False,
                "range": current_range,
                "replaced_range": stored_range,
                "opened_at": C.now_iso(),
            }
        elif probe and not stored_range:
            probe["range"] = current_range
        probe_numbers = [int(item) for item in probe.get("numbers") or []]
        new_probe = False
        if not probe_numbers:
            probe_numbers = ready[:args.probe_count]
            probe = {
                **probe,
                "numbers": probe_numbers,
                "closed": False,
                "range": current_range,
                "opened_at": probe.get("opened_at") or C.now_iso(),
            }
            new_probe = True
        submitted_probe = {int(item) for item in probe.get("submitted") or []}
        # 进程可能在“平台已建单、probe.json 还没写 submitted”之间退出。
        # 结果表已有提交状态的编号要补认，不能让下一轮误判成尚未探路。
        status_submitted = {
            number for number in probe_numbers
            if str(details.get(number, {}).get("submitted_status") or "").strip()
        }
        if status_submitted - submitted_probe:
            submitted_probe |= status_submitted
            probe["submitted"] = sorted(submitted_probe)
            if args.execute:
                C.write_json(flow_root(parent) / "probe.json", probe)
        pending_probe = [number for number in probe_numbers
                         if number in submitted_probe
                         and not _terminal_qc(details.get(number, {}).get("submitted_status", ""))]
        if pending_probe and not new_probe:
            return [{"skipped": "探路批次尚未全部出质检结论", "probe": probe_numbers}]
        terminal = [details.get(number, {}) for number in probe_numbers
                    if _terminal_qc(details.get(number, {}).get("submitted_status", ""))]
        failed = sum(1 for item in terminal
                     if _status_category(str(item.get("submitted_status") or "")) != "passed")
        if terminal and failed * 2 >= max(1, len(terminal)):
            return [{"skipped": "探路批次淘汰比例达到一半，暂停滚动提交",
                     "probe": probe_numbers, "failed": failed}]
        if terminal and len(terminal) == len(probe_numbers):
            probe["closed"] = True
        if args.execute:
            C.write_json(flow_root(parent) / "probe.json", probe)
    # 本地 active 可能只是同账号的一部分；qc-status 给出全账号在途数，
    # 多个项目并排时也只允许共同占满一个窗口。
    account_active = _account_active_qc(parent, runner)
    effective_active = max(len(active), account_active or 0)
    capacity = max(0, int(args.submit_window) - effective_active)
    if capacity <= 0:
        return [{"skipped": "质检窗口已满", "active": effective_active,
                 "local_active": len(active)}]
    if not args.skip_probe and not probe.get("closed"):
        selected = [number for number in probe.get("numbers") or []
                    if number in ready and number not in submitted_probe][:capacity]
    else:
        selected = ready[:capacity]
    if not selected:
        return []
    rng = _range_text(selected)
    # preview 只读平台，dry-run 也要真跑一遍；否则 execute=False 时看不到实际会提交哪些。
    preview = runner([sys.executable, str(SUBMIT), "preview", "--parent", str(parent),
                      "--range", rng], parent, execute=True, capture=True)
    if not preview.get("ok"):
        return [{"skipped": "提交前预览失败", "preview": preview}]
    payload = {}
    try:
        payload = json.loads(preview.get("stdout") or "{}")
    except json.JSONDecodeError:
        payload = {}
    eligible = [int(row["编号"]) for row in payload.get("rows") or []
                if row.get("will_submit")]
    if not eligible:
        return [{"skipped": "本轮没有通过提交前预览的数据", "preview": preview}]
    if not args.execute:
        return [{"dry_run": True, "selected": selected, "eligible": eligible,
                 "preview": preview}]
    append_journal(parent, {"event": "submit", "policy": "windowed",
                            "numbers": sorted(int(number) for number in eligible)})
    result = runner([sys.executable, str(SUBMIT), "submit", "--parent", str(parent),
                     "--range", _range_text(eligible), "--mode", args.submit_mode,
                     "--no-settle", "--no-repair", "--execute", "--confirm", "SUBMIT"],
                    parent, execute=args.execute)
    if not args.skip_probe and not probe.get("closed"):
        probe["submitted"] = sorted(submitted_probe | set(eligible))
        C.write_json(flow_root(parent) / "probe.json", probe)
    return [result]


def _active_account_label() -> str:
    try:
        import gsb_submit as S

        return S.active_account_name() or "default"
    except Exception:  # noqa: BLE001 - 拿不到账号标签不能阻止本地窗口调度
        return "default"


def _submit_window(parent: Path, args, runner=_run) -> list[dict]:
    """同一平台账号的窗口读取、预览和建单串行，避免多个项目同时抢同一槽位。"""
    safe = re.sub(r"[^A-Za-z0-9._-]+", "_", _active_account_label()) or "default"
    lock = C.runtime_home() / f"gsb-flow-submit-{safe}.lock"
    acquired = C.acquire_lock(lock, label=f"gsb-flow-submit {parent.name}")
    if not acquired.get("ok"):
        return [{"skipped": "账号提交调度器忙，等待其他项目释放窗口",
                 "pid": acquired.get("pid")}]
    try:
        return _submit_window_locked(parent, args, runner)
    finally:
        C.release_lock(lock)


def cmd_status(args) -> None:
    parent = Path(args.parent).expanduser().resolve()
    state = reconcile(parent, C.parse_range(args.range) if args.range else None,
                      execute=bool(args.execute))
    counts = Counter(item["phase"] for item in state["tasks"])
    tasks = []
    for item in state["tasks"]:
        snap = item.get("deadline") or {}
        remaining = snap.get("剩余秒")
        tasks.append({
            "编号": item["编号"], "folder": item["folder"],
            "phase": item["phase"], "submitted_status": item["submitted_status"],
            "已提交": bool(str(item["submitted_status"] or "").strip()),
            "产出时间": snap.get("产出时间", ""), "提交截止": snap.get("提交截止", ""),
            "剩余秒": remaining if isinstance(remaining, int) else None,
            "剩余": C.humanize_seconds(remaining), "时效": snap.get("状态", "unknown"),
        })
    live = [row for row in tasks if row["时效"] in ("ok", "urgent")]
    snapshot = {
        "未交付": sorted(row["编号"] for row in tasks
                         if row["phase"] not in DELIVERED_PHASES and not row["已提交"]),
        "等作者": sorted(row["编号"] for row in tasks if row["phase"] == "blocked_author"),
    }
    snapshot["全部交付"] = not snapshot["未交付"]
    C.print_json({"parent": str(parent), "execute": bool(args.execute),
                  "counts": dict(sorted(counts.items())),
                  "交付": snapshot,
                  "last_stop": _read_json(stop_path(parent), {}) or {},
                  "waiting": _read_json(waiting_path(parent), {}) or {},
                  "时效": _deadline_summary(tasks, live),
                  "tasks": tasks})


def _deadline_summary(tasks: list[dict], live: list[dict]) -> dict:
    """整批的时效概览：今天还要交几条、最近一条还剩多久、有没有已经超时的。"""
    today = datetime.now().astimezone().date().isoformat()
    due_today = [row for row in live if str(row.get("提交截止", "")).startswith(today)]
    urgent = [row for row in live if row["时效"] == "urgent"]
    # 已经建过单的记录不再算"超时未提交"：它赶上了就是赶上了，剩下的交给质检
    missed = [row for row in tasks if row["时效"] == "missed" and not row.get("已提交")]
    pending = [row for row in due_today
               if row["phase"] not in ("qc_passed", "abandoned", "submit_queued")]
    nearest = min((row for row in live if isinstance(row.get("剩余秒"), int)),
                  key=lambda row: row["剩余秒"], default=None)
    return {
        "当天截止": len(due_today),
        "当天待提交": len(pending),
        "临期": [{"编号": row["编号"], "folder": row["folder"], "剩余": row["剩余"]}
                 for row in urgent if not row.get("已提交")],
        "超时未提交": [{"编号": row["编号"], "folder": row["folder"], "剩余": row["剩余"]}
                       for row in missed],
        "最近一条": {"编号": nearest["编号"], "folder": nearest["folder"],
                     "剩余": nearest["剩余"]} if nearest else None,
    }


def cmd_plan(args) -> None:
    parent = Path(args.parent).expanduser().resolve()
    plan = plan_actions(parent, C.parse_range(args.range) if args.range else None,
                        execute=False)
    counts = Counter(item["phase"] for item in plan["state"]["tasks"])
    C.print_json({
        "parent": str(parent),
        "counts": dict(sorted(counts.items())),
        "actions": plan["actions"],
        "submit_order": plan["submit_order"],
        "submit_policy": submit_policy(args),
        "submit_window": plan["submit_window"],
        "probe_count": plan["probe_count"],
    })


def ensure_auto_watchdog(parent: Path, args, *, spawner=None,
                         alive=C.pid_alive) -> dict:
    """起跑时自动挂一个常驻看门狗：flow 被掐掉也能被拉回来，整批交付后它自己退出。

    2026-10-02：原来「挂看门狗」只是 SKILL.md 给作者的一条要求，靠跑 skill 的模型记得；
    现在由 flow 自己带，跑任何项目都不再依赖谁记得。已经在跑看门狗、或者放了暂停哨兵
    `runs/flow/watchdog.pause` 时跳过，不重复挂。
    """
    if not bool(getattr(args, "auto_watchdog", True)):
        return {"started": False, "reason": "--no-auto-watchdog"}
    import gsb_watchdog as W  # 延迟导入：看门狗反向依赖本模块

    if W.pause_path(parent).exists():
        return {"started": False,
                "reason": "存在 runs/flow/watchdog.pause（跑 "
                          "gsb_watchdog.py resume 恢复后再挂）"}
    holder = _read_json(W.watchdog_lock_path(parent), {}) or {}
    pid = int(holder.get("pid") or 0)
    if pid and pid != os.getpid() and alive(pid):
        return {"started": False, "reason": f"已有看门狗在跑 pid={pid}"}
    spawn = spawner or W.spawn_watchdog
    interval = int(getattr(args, "watchdog_interval", 0) or 600)
    configured = float(getattr(args, "watchdog_max_hours", 0) or 0)
    max_hours = configured or max(72.0, float(args.max_hours) * 2)
    spawned = spawn(parent, interval=interval, max_hours=max_hours, range_text=args.range)
    if not spawned.get("ok"):
        return {"started": False, "reason": "看门狗拉起失败", **spawned}
    append_journal(parent, {"event": "watchdog", "action": "auto-start",
                            "pid": spawned.get("pid"), "range": args.range})
    return {"started": True, **spawned}


def cmd_run(args) -> None:
    parent = Path(args.parent).expanduser().resolve()
    lock = lock_path(parent)
    acquired = C.acquire_lock(lock, label="gsb-flow")
    if not acquired.get("ok"):
        C.die(f"已有 flow 在运行: pid={acquired.get('pid')} label={acquired.get('label')}")
    try:
        # 启动参数落盘：flow 停掉以后，看门狗/人工按这条命令行原样复活它
        if args.execute:
            persist_args(parent, sys.argv[1:], command=str(args.command or "run"))
            watchdog = ensure_auto_watchdog(parent, args)
            if watchdog.get("started"):
                print(f"[flow] 已自动挂上看门狗 pid={watchdog.get('pid')} "
                      f"（每 {args.watchdog_interval or 600} 秒检查一次，整批交付后它自己退出；"
                      f"日志 {watchdog.get('log')}）", flush=True)
            else:
                print(f"[flow] 未自动挂看门狗：{watchdog.get('reason')}", flush=True)
        result = run_flow(parent, args)
        C.print_json(result)
    finally:
        C.release_lock(lock)


def cmd_resume(args) -> None:
    args.execute = True
    cmd_run(args)


def cmd_qc(args) -> None:
    parent = Path(args.parent).expanduser().resolve()
    cmd = [sys.executable, str(SUBMIT), "sync-status", "--parent", str(parent)]
    if args.range:
        cmd += ["--range", args.range]
    if args.execute:
        cmd += ["--execute"]
    C.print_json(_run(cmd, parent, execute=True))


def cmd_repair(args) -> None:
    parent = Path(args.parent).expanduser().resolve()
    lock = lock_path(parent)
    acquired = C.acquire_lock(lock, label="gsb-flow-repair")
    if not acquired.get("ok"):
        C.die(f"已有 flow 在运行: pid={acquired.get('pid')} label={acquired.get('label')}")
    try:
        state = plan_actions(parent, C.parse_range(args.range) if args.range else None)
        numbers = state["actions"]["qc_repairable"]
        if not numbers:
            C.print_json({"parent": str(parent), "repair": [],
                          "message": "没有可返修记录"})
            return
        cmd = [sys.executable, str(SUBMIT), "fix", "--parent", str(parent),
               "--range", _range_text(numbers), "--execute", "--confirm", "FIX"]
        C.print_json({"parent": str(parent), "repair": numbers,
                      "result": _run(cmd, parent, execute=args.execute)})
    finally:
        C.release_lock(lock)


# ------------------------------------------------- 重跑单侧解套（错过提交截止以后）
#
# 平台按产出时间（两侧轨迹里较晚的收尾时间）卡提交时效，超时直接废弃。错过之后整对
# 重跑太贵，而截止只看"较晚那一侧"：**重跑其中一侧**就能把这一对的产出时间挪到重跑
# 那一刻，自然落进下一个窗口（20:00 之后重跑 → 次日 14:00 截止）。
#
# 重跑换掉了这一侧的轨迹与产物，所以这一条的对比文案必须重写：旧 reason / integrity
# 归档成 .prev-<时间戳>（作者照着改），复核文件删掉，结果表里那行先摘掉——留着的话
# 平台拿到的还是旧那一次的轨迹与快照。
RESCUE_AUTHOR_FILES = ("round-1.reason.json", "round-1.integrity.json")
RESCUE_REVIEW_FILES = ("round-1.reason-review.json", "round-1.integrity-review.json",
                       "round-1.same-adversarial.json")


def rescue_target_side(parent: Path, folder: str, requested: str = "auto") -> tuple[str, dict]:
    """选重跑哪一侧：默认挑后收尾的那一侧（这一对的产出时间本来就是它定的）。"""
    wanted = str(requested or "auto").strip().upper()
    ends = {side: C.trace_end_time(C.side_dir(parent, folder, side, "traces") / "round-1.jsonl")
            for side in C.SIDES}
    if wanted in C.SIDES:
        return wanted, ends
    latest = C.SIDES[-1]
    for side in C.SIDES:
        moment = ends.get(side)
        if moment and (ends.get(latest) is None or moment > ends[latest]):
            latest = side
    return latest, ends


def rescue_timing(now: datetime, *, cutoff: str = C.EVENING_CUTOFF,
                  estimate_minutes: int = RESCUE_ESTIMATE_MINUTES,
                  min_runway_minutes: int = RESCUE_MIN_RUNWAY_MINUTES) -> dict:
    """现在重跑的话，新轨迹大概什么时候封口、会落到哪个截止、离新截止还剩多久。"""
    hour, minute = C.parse_clock(cutoff, (C.DEADLINE_CUTOFF_HOUR, 0))
    cutoff_at = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    projected_end = now + timedelta(minutes=max(1, int(estimate_minutes)))
    deadline = C.submit_deadline(projected_end)
    runway = (deadline - now).total_seconds()
    tight = projected_end < cutoff_at
    return {
        "此刻": now.isoformat(timespec="seconds"),
        "预计收尾": projected_end.isoformat(timespec="seconds"),
        "预计新截止": deadline.isoformat(timespec="seconds"),
        "剩余秒": int(runway),
        "剩余": C.humanize_seconds(runway),
        "够用": runway >= max(0, int(min_runway_minutes)) * 60,
        # 现在跑还会落在同一个当日窗口里：要么等过截止再跑，要么显式接受这个紧窗口
        "落在当日窗口": tight,
        "过截止时刻": cutoff_at.isoformat(timespec="seconds"),
        "等到过截止": max(0, int((cutoff_at - now).total_seconds())) if tight else 0,
    }


def archive_author_files(parent: Path, folder: str, *, execute: bool = True) -> dict:
    """把这一条的对比文案归档、复核文件清掉，让它回到"等作者重写"的状态。"""
    verify = C.task_paths(parent, folder)["verify"]
    stamp = datetime.now().astimezone().strftime("%Y%m%d-%H%M%S")
    archived, removed, missing = [], [], []
    for name in RESCUE_AUTHOR_FILES:
        source = verify / name
        if not source.exists():
            missing.append(name)
            continue
        target = verify / f"{name}.prev-{stamp}"
        if execute:
            source.replace(target)
        archived.append(target.name)
    for name in RESCUE_REVIEW_FILES:
        path = verify / name
        if path.exists():
            if execute:
                path.unlink()
            removed.append(name)
    return {"archived": archived, "removed": removed, "missing": missing}


def cmd_rescue(args) -> None:
    parent = Path(args.parent).expanduser().resolve()
    numbers = C.parse_range(args.range) if args.range else []
    if not numbers:
        C.die("rescue 需要 --range 指定要解套的编号，例如 --range 12 或 --range 12,15")
    lock = flow_root(parent) / "rescue.lock"
    acquired = C.acquire_lock(lock, label="gsb-rescue")
    if not acquired.get("ok"):
        C.die(f"已有 rescue 在跑: pid={acquired.get('pid')} label={acquired.get('label')}")
    try:
        _rescue_locked(parent, args, numbers)
    finally:
        C.release_lock(lock)


def _rescue_locked(parent: Path, args, numbers: list[int]) -> None:
    submitted = _submitted_status(parent)
    discarded = _discarded_folders(parent)
    tasks = {int(task["编号"]): task for task in C.select_tasks(parent, numbers)}
    plans, blocked = [], []
    estimate = max(1, int(getattr(args, "estimate_minutes", RESCUE_ESTIMATE_MINUTES) or 1))
    for number in numbers:
        task = tasks.get(number)
        if not task:
            blocked.append({"编号": number, "原因": "工作簿里没有这个编号"})
            continue
        folder = task["子文件夹名称"]
        sides = {side: _side_state(parent, folder, side) for side in C.SIDES}
        if any(state.get("status") != "pushed" for state in sides.values()):
            blocked.append({"编号": number, "folder": folder,
                            "原因": "两侧还没都推上去，先让它正常跑完"})
            continue
        if str(submitted.get(folder) or ""):
            blocked.append({"编号": number, "folder": folder,
                            "原因": f"平台上已经有单（{submitted[folder]}），不需要解套"})
            continue
        if folder in discarded:
            # 2026-10-02 甲方口径：判废弃的记录是终态，不换题、不重新出提示词、不重跑。
            # 真要补这一条，由用户明确决定：先把这行的 `提交状态` 清空（drop 只摘没建过
            # 单的行），再 `gsb_result.py drop` 摘掉它，然后按新题或重跑走。
            blocked.append({"编号": number, "folder": folder,
                            "原因": "结果表里已标废弃（平台判废弃的记录不重跑、不重新出题）；"
                                    "真要重跑先清掉这行的提交状态再 drop 摘掉它"})
            continue
        before = C.deadline_for_task(parent, folder)
        if before["状态"] != "missed" and not bool(getattr(args, "force", False)):
            blocked.append({"编号": number, "folder": folder,
                            "原因": f"还没过提交截止（{before['提交截止']}，剩 {C.humanize_seconds(before['剩余秒'])}）；"
                                    "确实要提前重跑加 --force"})
            continue
        side, ends = rescue_target_side(parent, folder, getattr(args, "side", "auto"))
        timing = rescue_timing(datetime.now().astimezone(),
                               cutoff=getattr(args, "evening_cutoff", C.EVENING_CUTOFF),
                               estimate_minutes=estimate,
                               min_runway_minutes=getattr(args, "min_runway_minutes",
                                                          RESCUE_MIN_RUNWAY_MINUTES))
        plans.append({"编号": number, "folder": folder, "side": side,
                      "两侧收尾": {key: (value.isoformat(timespec="seconds") if value else "")
                                   for key, value in ends.items()},
                      "原产出时间": before["产出时间"], "原提交截止": before["提交截止"],
                      "时效": timing})
    wait_seconds = max((int(item["时效"]["等到过截止"]) for item in plans), default=0)
    if wait_seconds and bool(getattr(args, "wait_until_cutoff", False)):
        cap = max(1, int(getattr(args, "max_wait_minutes", RESCUE_MAX_WAIT_MINUTES) or 1)) * 60
        if wait_seconds > cap:
            C.die(f"现在离 {plans[0]['时效']['过截止时刻'][11:16]} 还有 "
                  f"{C.humanize_seconds(wait_seconds)}，超过 --max-wait-minutes "
                  f"（{cap // 60} 分钟）上限；到点再跑，或者调大这个上限")
        print(f"[rescue] 等到 {plans[0]['时效']['过截止时刻'][11:16]} 之后再起跑"
              f"（{C.humanize_seconds(wait_seconds)}），这样新轨迹的收尾时间会落在下一个窗口",
              flush=True)
        if args.execute:
            time.sleep(wait_seconds + 30)
            for item in plans:
                item["时效"] = rescue_timing(
                    datetime.now().astimezone(),
                    cutoff=getattr(args, "evening_cutoff", C.EVENING_CUTOFF),
                    estimate_minutes=estimate,
                    min_runway_minutes=getattr(args, "min_runway_minutes",
                                               RESCUE_MIN_RUNWAY_MINUTES))
    tight = [item for item in plans if not item["时效"]["够用"]]
    if tight and not bool(getattr(args, "allow_tight_deadline", False)):
        detail = "；".join(f"#{item['编号']} 预计 {item['时效']['预计收尾'][11:16]} 收尾、"
                           f"新截止 {item['时效']['预计新截止'][11:16]}"
                           f"（剩 {item['时效']['剩余']}）" for item in tight)
        C.die(f"现在重跑还是落在同一个当日窗口里，来不及：{detail}。"
              "等过了当日截止再跑（加 --wait-until-cutoff），或者确认要硬跑加 --allow-tight-deadline")
    payload: dict = {"parent": str(parent), "execute": bool(args.execute),
                     "计划": plans, "跳过": blocked}
    if not args.execute:
        C.print_json({**payload, "dry_run": True,
                      "提示": "确认无误后加 --execute --confirm RESCUE 才会重跑"})
        return
    if not plans:
        C.print_json({**payload, "提示": "没有需要重跑解套的编号"})
        return
    steps = []
    for item in plans:
        folder = item["folder"]
        steps.append({"编号": item["编号"], "动作": "归档旧文案",
                      **archive_author_files(parent, folder, execute=True)})
        drop = _run([sys.executable, str(RESULT), "drop", "--parent", str(parent),
                     "--range", str(item["编号"]), "--execute", "--confirm", "DROP"],
                    parent, execute=True, capture=True)
        steps[-1]["结果表"] = json.loads(drop.get("stdout") or "{}") if drop.get("ok") else drop
    for side in C.SIDES:
        group = [item for item in plans if item["side"] == side]
        if not group:
            continue
        rng = _range_text([item["编号"] for item in group])
        # 解套只重跑这一侧：容器、工作区、轨迹、产物快照全部按新的一次走；
        # 关掉晚间避让——什么时候起跑由上面算好（要等的已经等过了）。
        cmd = [sys.executable, str(RUNNER), "pipeline", "--parent", str(parent),
               "--range", rng, "--side", side, "--rerun",
               "--parallel", str(max(1, int(getattr(args, "parallel", 3) or 1))),
               "--no-evening-guard", "--execute", "--confirm", "PIPELINE"]
        steps.append({"侧": side, "编号": [item["编号"] for item in group],
                      "重跑": _run(cmd, parent, execute=True)})
    facts = _run([sys.executable, str(FACTS), "--parent", str(parent),
                  "--range", _range_text([item["编号"] for item in plans]), "--execute"],
                 parent, execute=True, capture=True)
    steps.append({"动作": "重出事实卡", "结果": {"ok": facts.get("ok")}})
    after = []
    for item in plans:
        snapshot = C.deadline_for_task(parent, item["folder"])
        after.append({"编号": item["编号"], "folder": item["folder"], "侧": item["side"],
                      "原截止": item["原提交截止"], "新产出时间": snapshot["产出时间"],
                      "新截止": snapshot["提交截止"], "剩余": C.humanize_seconds(snapshot["剩余秒"]),
                      "生效": bool(snapshot["产出时间"] and
                                   snapshot["产出时间"] > item["原产出时间"])})
        _write_json(task_state_path(parent, item["folder"]),
                    {**(_read_json(task_state_path(parent, item["folder"]), {}) or {}),
                     "notes": [*((_read_json(task_state_path(parent, item["folder"]),
                                            {}) or {}).get("notes") or []),
                               {"event": "deadline-rescue", "side": item["side"],
                                "at": C.now_iso(), "原截止": item["原提交截止"],
                                "新截止": snapshot["提交截止"]}]})
        append_journal(parent, {"event": "deadline-rescue", "folder": item["folder"],
                                "side": item["side"], "原产出": item["原产出时间"],
                                "新产出": snapshot["产出时间"], "新截止": snapshot["提交截止"]})
    C.print_json({**payload, "步骤": steps, "重跑后": after,
                  "下一步": ["按这一侧的新轨迹与产物重写 round-1.reason.json（旧稿已归档成 "
                             ".prev-<时间戳>，可以照着改）",
                             "重写 round-1.integrity.json 里这一侧的描述（另一侧那一段可以沿用）",
                             "让 flow 继续推进：写完之后正常跑 gsb_flow.py resume / 等正在跑的"
                             " flow 下一轮，它会复核、重新落表并按新截止提交"]})


def cmd_recover(args) -> None:
    parent = Path(args.parent).expanduser().resolve()
    lock = _read_json(lock_path(parent), {}) or {}
    pid = int(lock.get("pid") or 0)
    stale = bool(pid and not C.pid_alive(pid))
    _, producer = _producer_state(parent, mark_finished=bool(args.execute))
    producer_alive = bool(int(producer.get("pid") or 0)
                          and C.pid_alive(int(producer.get("pid") or 0)))
    active = bool((pid and C.pid_alive(pid)) or producer_alive)
    if active and args.execute:
        C.die(f"flow 或生产进程仍在运行（flow pid={pid or '-'}，"
              f"producer pid={producer.get('pid') or '-'}），不能执行 recover cleanup")
    if stale and args.execute:
        # release_lock 只删自己的锁；recover 的职责正是清掉已死进程留下的锁。
        try:
            lock_path(parent).unlink()
        except OSError:
            pass
        clear_waiting(parent)
    cleanup_cmd = [sys.executable, str(RUNNER), "cleanup", "--parent", str(parent)]
    if args.execute:
        cleanup_cmd += ["--execute", "--confirm", "CLEANUP"]
    cleanup = _run(cleanup_cmd, parent, execute=args.execute)
    snapshot = delivery_snapshot(parent, C.parse_range(args.range) if args.range else None)
    C.print_json({"parent": str(parent), "stale_flow_lock": stale,
                  "active_flow": active, "producer_alive": producer_alive,
                  "last_stop": _read_json(stop_path(parent), {}) or {},
                  "waiting": _read_json(waiting_path(parent), {}) or {},
                  "未交付": snapshot["outstanding"],
                  "等作者": snapshot["waiting_author"],
                  "cleanup": cleanup})


def cmd_report(args) -> None:
    parent = Path(args.parent).expanduser().resolve()
    state = reconcile(parent, C.parse_range(args.range) if args.range else None,
                      execute=False)
    counts = Counter(item["phase"] for item in state["tasks"])
    blocked = [{"编号": item["编号"], "folder": item["folder"], "phase": item["phase"],
                "evidence": item["evidence"]["missing"],
                "quality": item["quality"]["missing"] + item["quality"]["problems"]}
               for item in state["tasks"]
               if item["phase"] in ("blocked_author", "local_review", "blocked_platform",
                                    "blocked_infra")]
    C.print_json({"parent": str(parent), "counts": dict(sorted(counts.items())),
                  "提交时效": _deadline_report(state),
                  "blocked": blocked})


def _deadline_report(state: dict) -> dict:
    """按截止时间排的待提交清单：临期在前，超时单列出来让人决定重跑。

    判废弃的记录（`abandoned`）不计入任何待提交栏——平台上已经有结论，不重跑也不重出题。
    """
    rows = []
    for item in state["tasks"]:
        snap = item.get("deadline") or {}
        if snap.get("状态") in ("", "unknown", "pending"):
            continue
        rows.append({"编号": item["编号"], "folder": item["folder"], "phase": item["phase"],
                     "产出时间": snap.get("产出时间"), "提交截止": snap.get("提交截止"),
                     "待提交": item["phase"] not in ("qc_passed", "abandoned"),
                     "已提交": bool(str(item.get("submitted_status") or "").strip()),
                     "剩余": C.humanize_seconds(snap.get("剩余秒")), "时效": snap["状态"]})
    rows.sort(key=lambda row: (row["时效"] != "missed", row["时效"] != "urgent",
                               row["提交截止"]))
    return {
        # 「超时未提交」只列真没提交的：已经建过单的即使离截止很久也不算欠账
        "临期": [row for row in rows if row["时效"] == "urgent" and not row["已提交"]],
        "超时未提交": [row for row in rows if row["时效"] == "missed" and not row["已提交"]],
        "待提交": [row for row in rows if row["待提交"] and not row["已提交"]
                   and row["时效"] == "ok"],
        "已交付": [row["编号"] for row in rows if not row["待提交"]],
    }


def build_parser() -> argparse.ArgumentParser:
    parser = _FlowParser(description="GSB 滚动编排")
    sub = parser.add_subparsers(dest="command", required=True)

    def common(p):
        p.add_argument("--parent", required=True)
        p.add_argument("--range", default="")
        p.add_argument("--execute", action="store_true")

    def run_options(p):
        p.add_argument("--parallel", type=int, default=C.DEFAULT_PARALLEL)
        p.add_argument("--machine-parallel", type=int, default=0,
                       help="整机共享的网关并发额度；建议 5，不再按侧拆额度；0=沿用整机档位")
        p.add_argument("--auto-parallel", action="store_true", default=True)
        p.add_argument("--no-auto-parallel", action="store_false", dest="auto_parallel")
        p.add_argument("--parallel-ceiling", type=int, default=0,
                       help="auto 模式下本项目允许探到的并发上限")
        p.add_argument("--timeout", type=int, default=0)
        p.add_argument("--retry-timeout", type=int, default=0)
        p.add_argument("--stall-minutes", type=int, default=0)
        p.add_argument("--side-budget-minutes", type=int, default=0)
        p.add_argument("--batch-budget-minutes", type=int, default=0)
        C.add_evening_guard_options(p)
        p.add_argument("--auto-submit", action="store_true")
        p.add_argument("--submit-policy", choices=SUBMIT_POLICIES, default=None,
                       help="immediate=验收过一条就立刻建单（默认，平台会拒收产出很久才"
                            "提交的数据）；windowed=旧口径，探路批次 + 账号级待质检窗口")
        p.add_argument("--submit-window", type=int, default=None,
                       help=f"windowed 口径的账号级待质检窗口，默认 {DEFAULT_SUBMIT_WINDOW}")
        p.add_argument("--probe-count", type=int, default=None,
                       help=f"windowed 口径的探路候选数，默认 {DEFAULT_PROBE_COUNT}")
        p.add_argument("--no-qc-brake", dest="qc_brake", action="store_false", default=True,
                       help="关掉即时提交的止损（平台终态打回过半时暂停建单）")
        p.add_argument("--qc-brake-min-settled", type=int, default=QC_BRAKE_MIN_SETTLED,
                       help="即时提交止损线：平台终态样本到这个数才看打回率")
        p.add_argument("--qc-brake-holdoff-minutes", type=int, default=QC_BRAKE_HOLDOFF_MINUTES,
                       help="止损给临期数据让路的分钟数：离提交截止只剩这么久的记录照提"
                            f"（默认 {QC_BRAKE_HOLDOFF_MINUTES}）；0=不让路")
        p.add_argument("--submit-mode", choices=("guarded", "drain", "strict"),
                       default="drain")
        p.add_argument("--skip-produce", action="store_true")
        p.add_argument("--skip-evidence", action="store_true")
        p.add_argument("--skip-review", action="store_true")
        # 2026-09-29 起不再有自动草稿：理由与完整性由跑 skill 的作者模型手写，
        # 网关那侧模型只用于跑 A/B 提示词，不见任何占并发额度的辅助调用。
        p.add_argument("--auto-author", action="store_true",
                       help="已废弃：忽略（理由与完整性由作者手写）")
        p.add_argument("--skip-author", action="store_true",
                       help="已废弃：忽略（本来就不生成草稿）")
        p.add_argument("--author-workers", type=int, default=0)
        p.add_argument("--author-key-file", default="")
        p.add_argument("--skip-append", action="store_true")
        p.add_argument("--skip-probe", action="store_true")
        p.add_argument("--poll-seconds", type=int, default=30)
        p.add_argument("--max-hours", type=float, default=12.0)
        p.add_argument("--max-idle-cycles", type=int, default=0,
                       help="兼容旧命令行：等价于 --idle-exit-cycles；0=不因没进展退出（默认）")
        p.add_argument("--idle-exit-cycles", type=int, default=0,
                       help="连续多少轮没有阶段变化就退出；默认 0 = 不收工，整批没交付完"
                            "就保持在线（只剩作者手写的活时按 --idle-poll-seconds 放慢轮询）")
        p.add_argument("--idle-poll-seconds", type=int, default=300,
                       help="没有可自动推进的动作时的轮询间隔，默认 300 秒（有活时仍按"
                            " --poll-seconds）")
        p.add_argument("--producer-revives", type=int, default=3,
                       help="用满 --production-rounds 之后，还可以因为「还有可生产的活」"
                            "额外补起后台 pipeline 的次数，默认 3")
        p.add_argument("--auto-watchdog", dest="auto_watchdog", action="store_true",
                       default=True,
                       help="起跑时自动挂一个常驻看门狗（默认开）：flow 被掐掉会被拉回来，"
                            "整批交付后它自己退出")
        p.add_argument("--no-auto-watchdog", dest="auto_watchdog", action="store_false",
                       help="不自动挂看门狗（自己起，或者用 automation 单发模式）")
        p.add_argument("--watchdog-interval", type=int, default=600,
                       help="自动挂起的看门狗多久检查一次，默认 600 秒")
        p.add_argument("--watchdog-max-hours", type=float, default=0,
                       help="自动挂起的看门狗最多守多久，默认取 max(72, --max-hours × 2)")
        p.add_argument("--review-window", type=int, default=10,
                       help="每轮最多复核多少条，避免一次复核挡住第一批评审")
        p.add_argument("--production-rounds", type=int, default=2)
        p.add_argument("--probe-timeout", type=int, default=1800)
        p.add_argument("--no-llm-review", action="store_false", dest="llm_review",
                       help="已废弃：逐句复核固定走规则模式，网关模型只用于跑题")
        p.add_argument("--confirm", default="")

    status = sub.add_parser("status")
    common(status)

    plan = sub.add_parser("plan")
    common(plan)

    run = sub.add_parser("run")
    common(run)
    run_options(run)

    resume = sub.add_parser("resume")
    common(resume)
    run_options(resume)

    qc = sub.add_parser("qc")
    common(qc)
    repair = sub.add_parser("repair")
    common(repair)
    recover = sub.add_parser("recover")
    common(recover)

    rescue = sub.add_parser("rescue", help="错过提交截止以后重跑单侧解套")
    common(rescue)
    rescue.add_argument("--side", choices=("auto", "A", "B", "a", "b"), default="auto",
                        help="重跑哪一侧；默认 auto = 挑后收尾的那一侧（它的收尾时间决定了"
                             "这一对的产出时间）")
    rescue.add_argument("--parallel", type=int, default=3,
                        help="解套重跑的并发，默认 3（同一批要解套的侧一起跑）")
    rescue.add_argument("--estimate-minutes", type=int, default=RESCUE_ESTIMATE_MINUTES,
                        help=f"估重跑这一侧要多久，默认 {RESCUE_ESTIMATE_MINUTES} 分钟")
    rescue.add_argument("--min-runway-minutes", type=int, default=RESCUE_MIN_RUNWAY_MINUTES,
                        help="新轨迹离下一次截止至少要留这么久才允许现在跑，"
                             f"默认 {RESCUE_MIN_RUNWAY_MINUTES} 分钟")
    rescue.add_argument("--evening-cutoff", default=C.EVENING_CUTOFF, metavar="HH:MM",
                        help=f"平台口径的当日提交截止，默认 {C.EVENING_CUTOFF}")
    rescue.add_argument("--wait-until-cutoff", action="store_true",
                        help="现在跑还会落在同一个当日窗口时，先等到过了截止再起跑"
                             "（新轨迹落在下一个窗口，次日 14:00 前提交）")
    rescue.add_argument("--max-wait-minutes", type=int, default=RESCUE_MAX_WAIT_MINUTES,
                        help=f"--wait-until-cutoff 最多等这么久，默认 {RESCUE_MAX_WAIT_MINUTES} 分钟")
    rescue.add_argument("--allow-tight-deadline", action="store_true",
                        help="明知重跑后离新截止很近也照跑（默认拦下）")
    rescue.add_argument("--force", action="store_true",
                        help="这条还没过截止也强制解套（默认只处理已经错过的）")
    rescue.add_argument("--confirm", default="")

    report = sub.add_parser("report")
    common(report)
    return parser


def main() -> None:
    args = build_parser().parse_args()
    if args.command == "resume" and args.confirm != "FLOW":
        C.die("resume 需要 --confirm FLOW（它会立即推进并可能提交平台）")
    if args.execute and args.command == "run" and args.confirm != "FLOW":
        C.die("run --execute 需要 --confirm FLOW")
    if args.execute and args.command == "rescue" and args.confirm != "RESCUE":
        C.die("rescue --execute 需要 --confirm RESCUE（它会重跑模型并推远端）")
    try:
        {
            "status": cmd_status,
            "plan": cmd_plan,
            "run": cmd_run,
            "resume": cmd_resume,
            "qc": cmd_qc,
            "repair": cmd_repair,
            "rescue": cmd_rescue,
            "recover": cmd_recover,
            "report": cmd_report,
        }[args.command](args)
    except C.GsbError as exc:
        C.die(str(exc))


if __name__ == "__main__":
    main()
