"""滚动编排的离线回归：状态推导、提交窗口与后台生产挂接。"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

SKILL = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(SKILL / "scripts"))

import gsb_common as C  # noqa: E402
import gsb_flow as F  # noqa: E402


def _make_project(root: Path, folders: list[str]) -> Path:
    import openpyxl

    project = root / "cc-flow-test"
    project.mkdir(parents=True, exist_ok=True)
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = C.WORKBOOK_SHEET
    ws.append(["子文件夹名称", "任务类型", "编号", "提示词", "提示词类型", "状态", "备注", "更新时间"])
    tasks = []
    for index, folder in enumerate(folders, start=1):
        ws.append([folder, "代码生成", index, f"{folder} prompt", "主提示词", "已生成", "", ""])
        task_dir = project / folder
        (task_dir / "verify").mkdir(parents=True, exist_ok=True)
        for side in C.SIDES:
            (task_dir / "records" / side).mkdir(parents=True, exist_ok=True)
            C.write_json(task_dir / "runs" / side / "state.json", {"status": "pushed"})
        tasks.append({"folder": folder, "repo": f"owner/{folder}"})
    wb.save(project / C.WORKBOOK_NAME)
    C.write_json(project / C.REPO_MANIFEST, {
        "owner": "owner",
        "base_commit": "a" * 40,
        "tasks": tasks,
    })
    return project


def _write_status(project: Path, folder: str, status: str, *, number: int = 1) -> None:
    _write_statuses(project, [(number, folder, status)])


def _write_statuses(project: Path, rows: list[tuple[int, str, str]]) -> None:
    _write_result(project, [{"编号": number, "子文件夹名称": folder, "提交状态": status}
                            for number, folder, status in rows])


def _write_result(project: Path, rows: list[dict]) -> None:
    """写结果表的这几列（编号 / 子文件夹名称 / 提交状态 / 数据状态）。"""
    import openpyxl

    path = project / C.RESULT_NAME
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = C.RESULT_SHEET
    ws.append(["编号", "子文件夹名称", "提交状态", "数据状态"])
    for row in rows:
        ws.append([row.get("编号"), row.get("子文件夹名称"),
                   row.get("提交状态", ""), row.get("数据状态", "有效")])
    wb.save(path)


def _write_discarded(project: Path, folder: str, *, number: int = 1,
                     submitted: str = "") -> None:
    """写一条「数据状态=废弃」的记录；`提交状态` 留空模拟平台还没回写。"""
    _write_result(project, [{"编号": number, "子文件夹名称": folder,
                             "数据状态": "废弃", "提交状态": submitted}])


def _clean_evidence(monkeypatch) -> None:
    monkeypatch.setattr(F, "local_evidence", lambda parent, task: {"missing": []})
    monkeypatch.setattr(F, "local_quality", lambda parent, task: {
        "ok": True, "missing": [], "problems": [],
    })


def _args(command: str = "run", *extra: str):
    return F.build_parser().parse_args([command, *extra])


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        ("已提交 #1（通过）", "qc_passed"),
        ("QC_PASSED", "qc_passed"),
        ("已提交 #1（未通过）", "qc_pending"),
        ("已提交 #1（可返修）", "qc_repairable"),
        ("PENDING_FIX", "qc_repairable"),
        ("已提交 #1（不可返修）", "abandoned"),
        ("DISCARDED", "abandoned"),
        ("已提交 #1（QC 还在跑）", "qc_pending"),
    ],
)
def test_submitted_status_maps_to_exact_phase(
    tmp_path: Path, monkeypatch, status: str, expected: str
) -> None:
    project = _make_project(tmp_path, ["001-flow"])
    _clean_evidence(monkeypatch)
    task = C.select_tasks(project, [1])[0]
    _write_status(project, task["子文件夹名称"], status)

    assert F.derive_phase(project, task) == expected


def test_phase_progression_and_author_block(tmp_path: Path, monkeypatch) -> None:
    project = _make_project(tmp_path, ["001-flow"])
    task = C.select_tasks(project, [1])[0]
    folder = task["子文件夹名称"]
    C.write_json(project / folder / "runs" / "A" / "state.json", {"status": "running"})

    assert F.derive_phase(project, task) == "production"

    C.write_json(project / folder / "runs" / "A" / "state.json", {"status": "pushed"})
    monkeypatch.setattr(F, "local_evidence", lambda parent, item: {"missing": ["A.recording"]})
    assert F.derive_phase(project, task) == "evidence"

    monkeypatch.setattr(F, "local_evidence", lambda parent, item: {"missing": []})
    monkeypatch.setattr(F, "local_quality", lambda parent, item: {
        "ok": False, "missing": ["round-1.reason.json"], "problems": [],
    })
    assert F.derive_phase(project, task) == "blocked_author"

    monkeypatch.setattr(F, "local_quality", lambda parent, item: {
        "ok": False, "missing": [], "problems": ["复核尚未生成"],
    })
    assert F.derive_phase(project, task) == "local_review"

    monkeypatch.setattr(F, "local_quality", lambda parent, item: {
        "ok": True, "missing": [], "problems": [],
    })
    assert F.derive_phase(project, task) == "ready_submit"


def test_review_files_are_auto_stage_not_author_block(tmp_path: Path, monkeypatch) -> None:
    project = _make_project(tmp_path, ["001-flow"])
    task = C.select_tasks(project, [1])[0]
    verify = project / task["子文件夹名称"] / "verify"
    C.write_json(verify / "round-1.reason.json", {"理由": "A 更好"})
    C.write_json(verify / "round-1.integrity.json", {"A": {}, "B": {}})
    monkeypatch.setattr("gsb_result.validate_row", lambda parent, row: [])

    quality = F.local_quality(project, task)

    assert quality["missing"] == []
    assert any("尚未生成" in item for item in quality["problems"])
    assert not quality["ok"]


def test_generation_change_supersedes_nonterminal_task(tmp_path: Path) -> None:
    project = _make_project(tmp_path, ["001-flow"])
    task = C.select_tasks(project, [1])[0]
    folder = task["子文件夹名称"]
    C.write_json(F.task_state_path(project, folder), {
        "generation": "old-generation",
        "phase": "local_review",
    })

    snapshot = F.task_snapshot(project, task)

    assert snapshot["phase"] == "superseded"
    assert snapshot["generation"] != "old-generation"


def test_cleared_submission_status_can_leave_terminal_phase(
    tmp_path: Path, monkeypatch
) -> None:
    project = _make_project(tmp_path, ["001-flow"])
    _clean_evidence(monkeypatch)
    task = C.select_tasks(project, [1])[0]

    assert F.derive_phase(project, task, {"phase": "qc_passed"}) == "ready_submit"
    _write_status(project, "001-flow", "已提交 #1（通过）")
    assert F.derive_phase(project, task, {"phase": "qc_passed"}) == "qc_passed"


def test_platform_discard_is_terminal_and_counts_as_delivered(
    tmp_path: Path, monkeypatch
) -> None:
    """平台判废弃的记录不再重出题、不重跑，且算已交付（看门狗不因它拉 flow）。"""
    project = _make_project(tmp_path, ["001-flow", "002-flow"])
    _clean_evidence(monkeypatch)
    # 001 平台已判废弃、提交状态回写；002 只标了废弃、平台状态还没回写
    _write_result(project, [
        {"编号": 1, "子文件夹名称": "001-flow", "数据状态": "废弃",
         "提交状态": "已提交 #9（已废弃）"},
        {"编号": 2, "子文件夹名称": "002-flow", "数据状态": "废弃", "提交状态": ""},
    ])

    first = C.select_tasks(project, [1])[0]
    second = C.select_tasks(project, [2])[0]
    assert F.derive_phase(project, first) == "abandoned"
    assert F.derive_phase(project, second) == "abandoned"

    plan = F.plan_actions(project, execute=True)
    snapshot = F.delivery_snapshot(project, plan=plan)
    assert snapshot["discarded"] == [1, 2]
    assert snapshot["outstanding"] == []
    assert snapshot["done"] is True


def test_discarded_record_is_not_scheduled_for_production(
    tmp_path: Path, monkeypatch
) -> None:
    """标了废弃的记录即使一侧状态还是 running，也不该被排进生产/证据队列。"""
    project = _make_project(tmp_path, ["001-flow"])
    _clean_evidence(monkeypatch)
    C.write_json(project / "001-flow" / "runs" / "A" / "state.json", {"status": "running"})
    _write_discarded(project, "001-flow")

    plan = F.plan_actions(project, execute=True)

    assert plan["actions"]["production"] == []
    assert plan["actions"]["ready_submit"] == []
    assert plan["actions"]["abandoned"] == [1]


def test_submit_order_is_persistent_and_new_ready_entries_append(
    tmp_path: Path, monkeypatch
) -> None:
    project = _make_project(tmp_path, ["001-a", "002-b", "003-c"])
    _clean_evidence(monkeypatch)

    first = F.plan_actions(project, execute=True)
    assert first["submit_order"] == [1, 2, 3]

    monkeypatch.setattr(
        F,
        "local_quality",
        lambda parent, task: ({"ok": True, "missing": [], "problems": []}
                              if task["编号"] != 2
                              else {"ok": False, "missing": [], "problems": ["待改"]}),
    )
    second = F.plan_actions(project, execute=True)
    assert second["submit_order"] == [1, 3]

    _clean_evidence(monkeypatch)
    third = F.plan_actions(project, execute=True)
    assert third["submit_order"] == [1, 3, 2]


class _FakeRunner:
    def __init__(self, *, account_active: int = 0) -> None:
        self.calls: list[list[str]] = []
        self.account_active = account_active

    def __call__(self, cmd, parent, *, execute=True, capture=False):
        command = [str(item) for item in cmd]
        self.calls.append(command)
        if "qc-status" in command:
            return {
                "ok": True,
                "stdout": json.dumps({"在途质检": self.account_active}),
                "execute": execute,
            }
        if "preview" in command:
            numbers = C.parse_range(command[command.index("--range") + 1])
            return {
                "ok": True,
                "stdout": json.dumps({
                    "rows": [{"编号": number, "will_submit": True} for number in numbers],
                }),
                "execute": execute,
            }
        return {"ok": True, "execute": execute}


def test_probe_window_submits_only_after_terminal_status(tmp_path: Path, monkeypatch) -> None:
    project = _make_project(tmp_path, [f"{index:03d}-flow" for index in range(1, 13)])
    _clean_evidence(monkeypatch)
    args = _args(
        "run", "--parent", str(project), "--range", "1-12", "--execute",
        "--auto-submit", "--submit-policy", "windowed",
        "--submit-window", "5", "--probe-count", "10",
        "--confirm", "FLOW",
    )
    runner = _FakeRunner()

    first = F._submit_window(project, args, runner)
    second = F._submit_window(project, args, runner)
    _write_statuses(project, [
        (number, f"{number:03d}-flow", f"已提交 #{number}（通过）")
        for number in range(1, 6)
    ])
    third = F._submit_window(project, args, runner)
    _write_statuses(project, [
        (number, f"{number:03d}-flow", f"已提交 #{number}（通过）")
        for number in range(1, 11)
    ])
    fourth = F._submit_window(project, args, runner)

    assert first and first[0]["ok"]
    assert second[0]["skipped"].startswith("探路批次尚未")
    assert third and third[0]["ok"]
    assert fourth and fourth[0]["ok"]
    submit_ranges = [
        command[command.index("--range") + 1]
        for command in runner.calls if "submit" in command and "preview" not in command
    ]
    assert submit_ranges == ["1-5", "6-10", "11-12"]


def test_probe_recovers_submitted_rows_after_crash(tmp_path: Path, monkeypatch) -> None:
    project = _make_project(tmp_path, [f"{index:03d}-flow" for index in range(1, 7)])
    _clean_evidence(monkeypatch)
    C.write_json(F.flow_root(project) / "probe.json", {
        "numbers": list(range(1, 6)),
        "submitted": [],
        "closed": False,
    })
    _write_status(project, "001-flow", "已提交 #10（已提交）", number=1)
    args = _args(
        "run", "--parent", str(project), "--range", "1-6", "--execute",
        "--auto-submit", "--submit-policy", "windowed",
        "--submit-window", "5", "--probe-count", "5",
        "--confirm", "FLOW",
    )
    runner = _FakeRunner()

    result = F._submit_window(project, args, runner)

    assert result[0]["skipped"].startswith("探路批次尚未")
    assert not any("submit" in command and "preview" not in command
                   for command in runner.calls)
    probe = C.read_json(F.flow_root(project) / "probe.json", {})
    assert probe["submitted"] == [1]


def test_probe_range_change_starts_new_window(tmp_path: Path, monkeypatch) -> None:
    project = _make_project(tmp_path, [f"{index:03d}-flow" for index in range(1, 11)])
    _clean_evidence(monkeypatch)
    C.write_json(F.flow_root(project) / "probe.json", {
        "range": "1-5",
        "numbers": [1, 2, 3, 4, 5],
        "submitted": [1],
        "closed": False,
    })
    args = _args(
        "run", "--parent", str(project), "--range", "6-10", "--execute",
        "--auto-submit", "--submit-policy", "windowed",
        "--submit-window", "5", "--probe-count", "5",
        "--confirm", "FLOW",
    )
    runner = _FakeRunner()

    result = F._submit_window(project, args, runner)

    submit = next(command for command in runner.calls
                  if "submit" in command and "preview" not in command)
    assert submit[submit.index("--range") + 1] == "6-10"
    probe = C.read_json(F.flow_root(project) / "probe.json", {})
    assert probe["range"] == "6-10"
    assert probe["replaced_range"] == "1-5"
    assert result and result[0]["ok"]


def test_dry_run_preview_returns_planned_submission(tmp_path: Path, monkeypatch) -> None:
    project = _make_project(tmp_path, ["001-flow", "002-flow"])
    _clean_evidence(monkeypatch)
    args = _args(
        "run", "--parent", str(project), "--range", "1-2",
        "--auto-submit", "--submit-policy", "windowed",
        "--submit-window", "2", "--probe-count", "2",
    )
    runner = _FakeRunner()

    result = F._submit_window(project, args, runner)

    assert result[0]["dry_run"] is True
    assert result[0]["eligible"] == [1, 2]
    assert not any("submit" in command and "preview" not in command
                   for command in runner.calls)


def test_submit_window_counts_account_active_qc(tmp_path: Path, monkeypatch) -> None:
    project = _make_project(tmp_path, [f"{index:03d}-flow" for index in range(1, 6)])
    _clean_evidence(monkeypatch)
    args = _args(
        "run", "--parent", str(project), "--range", "1-5", "--execute",
        "--auto-submit", "--submit-policy", "windowed",
        "--submit-window", "5", "--probe-count", "5",
        "--confirm", "FLOW",
    )
    runner = _FakeRunner(account_active=3)

    result = F._submit_window(project, args, runner)

    preview = next(command for command in runner.calls if "preview" in command)
    assert preview[preview.index("--range") + 1] == "1-2"
    assert result and result[0]["ok"]


def test_submit_window_waits_do_not_count_as_stall() -> None:
    assert F._submit_wait_reason([{"skipped": "质检窗口已满"}])
    assert F._submit_wait_reason([{"skipped": "探路批次尚未全部出质检结论"}])
    assert F._submit_wait_reason([{"skipped": "账号提交调度器忙"}])
    assert not F._submit_wait_reason([{"skipped": "提交前预览失败"}])
    assert F._submit_stop_reason(
        [{"skipped": "探路批次淘汰比例达到一半，暂停滚动提交"}]
    )
    # 即时提交的止损也要被 run_flow 当成停手信号
    assert F._submit_stop_reason([{"skipped": "质检打回比例达到一半，暂停滚动提交"}])


def _ready_only(monkeypatch, ready_folders: set[str]) -> None:
    """只有集合里的任务本地闸门全过，用来模拟“一条条验收完”。"""
    monkeypatch.setattr(F, "local_evidence", lambda parent, task: {"missing": []})
    monkeypatch.setattr(
        F, "local_quality",
        lambda parent, task: ({"ok": True, "missing": [], "problems": []}
                              if task["子文件夹名称"] in ready_folders
                              else {"ok": False, "missing": ["round-1.reason.json"],
                                    "problems": []}))


def test_submit_policy_defaults_to_immediate(tmp_path: Path) -> None:
    bare = _args("run", "--parent", str(tmp_path), "--auto-submit")
    assert bare.submit_policy == "immediate"
    # 老命令行里单独传窗口参数不再把整批切回慢口径
    hinted = _args("run", "--parent", str(tmp_path), "--auto-submit",
                   "--submit-window", "5", "--probe-count", "10")
    assert hinted.submit_policy == "immediate" and hinted.submit_window == 5
    old = _args("run", "--parent", str(tmp_path), "--auto-submit",
                "--submit-policy", "windowed")
    assert old.submit_policy == "windowed"
    assert old.submit_window == F.DEFAULT_SUBMIT_WINDOW
    assert old.probe_count == F.DEFAULT_PROBE_COUNT


def test_immediate_policy_submits_each_record_as_soon_as_it_passes(
    tmp_path: Path, monkeypatch
) -> None:
    project = _make_project(tmp_path, [f"{index:03d}-flow" for index in range(1, 5)])
    ready = {"001-flow"}
    _ready_only(monkeypatch, ready)
    args = _args(
        "run", "--parent", str(project), "--range", "1-4", "--execute",
        "--auto-submit", "--confirm", "FLOW",
    )
    runner = _FakeRunner(account_active=5)
    first = F._submit_window(project, args, runner)
    # 第一条刚验收完就建单：不等账号窗口，也不等探路批次出结论
    assert first and first[0]["ok"]
    ranges = [command[command.index("--range") + 1] for command in runner.calls
              if "submit" in command and "preview" not in command]
    assert ranges == ["1"]
    _write_statuses(project, [(1, "001-flow", "已提交 #1（已提交）")])
    ready.add("002-flow")
    second = F._submit_window(project, args, runner)
    # 第一条还在质检，第二条验收完照旧立刻建单
    ranges = [command[command.index("--range") + 1] for command in runner.calls
              if "submit" in command and "preview" not in command]
    assert second and second[0]["ok"]
    assert ranges == ["1", "2"]
    journal = [json.loads(line) for line in
               F.journal_path(project).read_text(encoding="utf-8").splitlines()]
    assert [row["numbers"] for row in journal if row["event"] == "submit"] == [[1], [2]]


def test_immediate_policy_ignores_stale_probe_window(tmp_path: Path, monkeypatch) -> None:
    project = _make_project(tmp_path, [f"{index:03d}-flow" for index in range(1, 7)])
    _clean_evidence(monkeypatch)
    C.write_json(F.flow_root(project) / "probe.json", {
        "range": "1-6", "numbers": [1, 2, 3], "submitted": [1], "closed": False,
    })
    args = _args(
        "run", "--parent", str(project), "--range", "1-6", "--execute",
        "--auto-submit", "--confirm", "FLOW",
    )
    runner = _FakeRunner()
    plan = F.plan_actions(project, [1, 2, 3, 4, 5, 6])
    result = F._submit_window(project, args, runner)
    assert F._probe_waiting(project, args, plan) is False
    submit = next(command for command in runner.calls
                  if "submit" in command and "preview" not in command)
    assert submit[submit.index("--range") + 1] == "1-6"
    assert result and result[0]["ok"]


def test_immediate_policy_stops_when_platform_rejects_half(
    tmp_path: Path, monkeypatch
) -> None:
    project = _make_project(tmp_path, [f"{index:03d}-flow" for index in range(1, 13)])
    _clean_evidence(monkeypatch)
    _write_statuses(project, [
        (number, f"{number:03d}-flow",
         f"已提交 #{number}（不可返修）" if number <= 5 else f"已提交 #{number}（通过）")
        for number in range(1, 11)
    ])
    args = _args(
        "run", "--parent", str(project), "--range", "1-12", "--execute",
        "--auto-submit", "--confirm", "FLOW",
    )
    runner = _FakeRunner()
    result = F._submit_window(project, args, runner)
    assert result[0]["skipped"].startswith("质检打回比例达到一半")
    assert F._submit_stop_reason(result)
    assert not any("submit" in command and "preview" not in command
                   for command in runner.calls)


def test_immediate_policy_waits_for_enough_settled_samples(
    tmp_path: Path, monkeypatch
) -> None:
    project = _make_project(tmp_path, [f"{index:03d}-flow" for index in range(1, 5)])
    _clean_evidence(monkeypatch)
    _write_statuses(project, [
        (number, f"{number:03d}-flow", f"已提交 #{number}（不可返修）")
        for number in range(1, 4)
    ])
    args = _args(
        "run", "--parent", str(project), "--range", "1-4", "--execute",
        "--auto-submit", "--confirm", "FLOW",
    )
    runner = _FakeRunner()
    result = F._submit_window(project, args, runner)
    # 只有 3 条终态，没到止损样本量，剩下的照常立刻提交
    assert result and result[0]["ok"]
    submit = next(command for command in runner.calls
                  if "submit" in command and "preview" not in command)
    assert submit[submit.index("--range") + 1] == "4"


def test_submit_window_is_serialized_per_account(tmp_path: Path, monkeypatch) -> None:
    project = _make_project(tmp_path, ["001-flow", "002-flow"])
    _clean_evidence(monkeypatch)
    args = _args(
        "run", "--parent", str(project), "--range", "1-2", "--execute",
        "--auto-submit", "--submit-policy", "windowed",
        "--submit-window", "2", "--probe-count", "2",
        "--confirm", "FLOW",
    )
    safe = F.re.sub(r"[^A-Za-z0-9._-]+", "_", F._active_account_label()) or "default"
    lock = C.runtime_home() / f"gsb-flow-submit-{safe}.lock"
    C.write_json(lock, {"pid": 1, "label": "other", "started_at": C.now_iso()})
    runner = _FakeRunner()
    try:
        result = F._submit_window(project, args, runner)
    finally:
        lock.unlink(missing_ok=True)

    assert result[0]["skipped"].startswith("账号提交调度器忙")
    assert runner.calls == []


def test_qc_sync_only_requests_rows_that_already_exist(tmp_path: Path, monkeypatch) -> None:
    project = _make_project(tmp_path, ["001-a", "002-b", "003-c"])
    _clean_evidence(monkeypatch)
    _write_status(project, "002-b", "已提交 #2（已提交）", number=2)
    args = _args(
        "run", "--parent", str(project), "--range", "1-3", "--execute",
        "--auto-submit", "--confirm", "FLOW",
    )
    runner = _FakeRunner()

    F._sync_qc(project, args, runner)

    cmd = next(command for command in runner.calls if "sync-status" in command)
    assert cmd[cmd.index("--range") + 1] == "2"


def test_run_flow_does_not_append_or_submit_author_blocked(tmp_path: Path, monkeypatch) -> None:
    project = _make_project(tmp_path, ["001-flow"])
    monkeypatch.setattr(F, "local_evidence", lambda parent, task: {"missing": []})
    monkeypatch.setattr(F, "local_quality", lambda parent, task: {
        "ok": False, "missing": ["round-1.reason.json"], "problems": [],
    })
    args = _args(
        "run", "--parent", str(project), "--execute", "--skip-produce",
        "--idle-exit-cycles", "1",
        "--confirm", "FLOW",
    )
    runner = _FakeRunner()

    result = F.run_flow(project, args, runner=runner, sleeper=lambda _: None)

    assert result["plan"]["actions"]["blocked_author"] == [1]
    assert not any("append" in command for command in runner.calls)
    assert not any("preview" in command for command in runner.calls)


def test_run_flow_never_calls_the_gateway_model_for_drafts(tmp_path: Path, monkeypatch) -> None:
    """2026-09-29 定稿：理由与完整性由作者手写，flow 不许代写、也不许调网关模型。"""
    project = _make_project(tmp_path, ["001-flow"])
    monkeypatch.setattr(F, "local_evidence", lambda parent, task: {"missing": []})
    monkeypatch.setattr(F, "local_quality", lambda parent, task: {
        "ok": False, "missing": ["round-1.reason.json"], "problems": [],
    })
    args = _args(
        "run", "--parent", str(project), "--execute", "--skip-produce",
        "--idle-exit-cycles", "1",
        "--confirm", "FLOW",
    )
    runner = _FakeRunner()

    result = F.run_flow(project, args, runner=runner, sleeper=lambda _: None)

    assert result["plan"]["actions"]["blocked_author"] == [1]
    flat = [str(part) for command in runner.calls for part in command]
    assert not any("gsb_author" in part for part in flat), flat
    assert not any("--llm" == part for part in flat), flat


class _StopTestLoop(RuntimeError):
    """测试里用来把"保持在线"的轮询打断，免得真跑满 --max-hours。"""


def test_run_flow_keeps_waiting_instead_of_exiting_on_idle(tmp_path: Path, monkeypatch) -> None:
    """2026-10-02 定稿：只剩作者手写的活时 flow 保持在线，不再"没进展就退出"。"""
    project = _make_project(tmp_path, ["001-flow"])
    monkeypatch.setattr(F, "local_evidence", lambda parent, task: {"missing": []})
    monkeypatch.setattr(F, "local_quality", lambda parent, task: {
        "ok": False, "missing": ["round-1.reason.json"], "problems": [],
    })
    args = _args(
        "run", "--parent", str(project), "--execute", "--skip-produce",
        "--confirm", "FLOW",
    )
    sleeps: list[float] = []

    def sleeper(seconds: float) -> None:
        sleeps.append(float(seconds))
        if len(sleeps) >= 3:
            raise _StopTestLoop()

    with pytest.raises(_StopTestLoop):
        F.run_flow(project, args, runner=_FakeRunner(), sleeper=sleeper)

    # 连续三轮都没有退出，说明"没进展"不再是收工条件
    assert len(sleeps) == 3
    waiting = json.loads((project / "runs" / "flow" / "waiting.json").read_text("utf-8"))
    assert waiting["kind"] == "author"
    assert waiting["等作者"] == [1]
    assert waiting["未交付"] == [1]
    # 等作者时按 --idle-poll-seconds 放慢轮询，不再每 30 秒空转
    assert max(sleeps) >= 60


def test_run_flow_writes_stop_reason_when_it_really_stops(tmp_path: Path, monkeypatch) -> None:
    project = _make_project(tmp_path, ["001-flow"])
    monkeypatch.setattr(F, "local_evidence", lambda parent, task: {"missing": []})
    monkeypatch.setattr(F, "local_quality", lambda parent, task: {
        "ok": False, "missing": ["round-1.reason.json"], "problems": [],
    })
    args = _args(
        "run", "--parent", str(project), "--execute", "--skip-produce",
        "--idle-exit-cycles", "1", "--confirm", "FLOW",
    )

    F.run_flow(project, args, runner=_FakeRunner(), sleeper=lambda _: None)

    stop = json.loads((project / "runs" / "flow" / "stop.json").read_text("utf-8"))
    assert "idle-exit-cycles" in stop["stopped"]
    assert stop["未交付"] == [1]
    assert stop["等作者"] == [1]
    assert not (project / "runs" / "flow" / "waiting.json").exists()


def test_run_flow_stops_clean_when_everything_is_delivered(tmp_path: Path, monkeypatch) -> None:
    project = _make_project(tmp_path, ["001-flow", "002-flow"])
    _clean_evidence(monkeypatch)
    _write_statuses(project, [(1, "001-flow", "已提交 #1（质检通过）"),
                              (2, "002-flow", "已提交 #2（质检通过）")])
    args = _args(
        "run", "--parent", str(project), "--execute", "--skip-produce",
        "--confirm", "FLOW",
    )

    result = F.run_flow(project, args, runner=_FakeRunner(), sleeper=lambda _: None)

    assert result["delivery"]["done"] is True
    assert result["delivery"]["outstanding"] == []
    stop = json.loads((project / "runs" / "flow" / "stop.json").read_text("utf-8"))
    assert stop["stopped"] == "全部交付完成"


def test_recover_reclaims_only_stale_flow_lock(tmp_path: Path, monkeypatch) -> None:
    project = _make_project(tmp_path, ["001-flow"])
    lock = F.lock_path(project)
    C.write_json(lock, {"pid": 999999999, "label": "stale", "started_at": C.now_iso()})
    args = _args("recover", "--parent", str(project), "--execute")
    monkeypatch.setattr(F, "_run", lambda cmd, parent, **kwargs: {"ok": True})

    F.cmd_recover(args)

    assert not lock.exists()


def test_recover_refuses_to_cleanup_active_producer(tmp_path: Path, monkeypatch) -> None:
    project = _make_project(tmp_path, ["001-flow"])
    C.write_json(F.producer_path(project), {
        "pid": 1, "state": "running", "started_at": C.now_iso(),
    })
    args = _args("recover", "--parent", str(project), "--execute")
    called = []
    monkeypatch.setattr(F, "_run", lambda cmd, parent, **kwargs: called.append(cmd) or {"ok": True})

    with pytest.raises(SystemExit):
        F.cmd_recover(args)

    assert called == []


def test_repair_refuses_to_run_while_flow_is_active(tmp_path: Path) -> None:
    project = _make_project(tmp_path, ["001-flow"])
    C.write_json(F.lock_path(project), {
        "pid": 1, "label": "gsb-flow", "started_at": C.now_iso(),
    })
    args = _args("repair", "--parent", str(project), "--execute")

    with pytest.raises(SystemExit):
        F.cmd_repair(args)


def test_status_reconcile_dry_run_does_not_write_state_or_result(tmp_path: Path, monkeypatch) -> None:
    project = _make_project(tmp_path, ["001-flow"])
    _clean_evidence(monkeypatch)
    result_path = project / C.RESULT_NAME
    result_path.write_bytes(b"unchanged")

    state = F.reconcile(project, execute=False)

    assert state["tasks"][0]["phase"] == "ready_submit"
    assert not F.flow_root(project).exists()
    assert result_path.read_bytes() == b"unchanged"


def test_reconcile_skips_unchanged_task_writes(tmp_path: Path, monkeypatch) -> None:
    project = _make_project(tmp_path, ["001-flow"])
    _clean_evidence(monkeypatch)

    F.reconcile(project, execute=True)
    task_path = F.task_state_path(project, "001-flow")
    state_path = F.state_path(project)
    F.reconcile(project, execute=True)
    first_task = task_path.read_bytes()
    first_state = state_path.read_bytes()

    F.reconcile(project, execute=True)

    assert task_path.read_bytes() == first_task
    assert state_path.read_bytes() == first_state


def test_runner_common_passes_shared_parallel_budget(tmp_path: Path) -> None:
    project = _make_project(tmp_path, ["001-flow"])
    args = _args(
        "run", "--parent", str(project), "--range", "1",
        "--parallel", "3", "--machine-parallel", "3",
        "--parallel-ceiling", "3", "--timeout", "70",
        "--batch-budget-minutes", "400",
    )

    cmd = F._runner_common(project, args)

    assert cmd[cmd.index("--machine-parallel") + 1] == "3"
    assert cmd[cmd.index("--parallel-ceiling") + 1] == "3"
    assert cmd[cmd.index("--timeout") + 1] == "70"
    assert cmd[cmd.index("--batch-budget-minutes") + 1] == "400"


def test_plan_command_exposes_action_groups(tmp_path: Path, monkeypatch, capsys) -> None:
    project = _make_project(tmp_path, ["001-flow"])
    _clean_evidence(monkeypatch)
    args = _args("plan", "--parent", str(project), "--range", "1")

    F.cmd_plan(args)

    payload = json.loads(capsys.readouterr().out)
    assert payload["actions"]["ready_submit"] == [1]
    assert payload["submit_order"] == [1]


def test_skill_documents_rolling_flow_contract() -> None:
    skill = (SKILL / "SKILL.md").read_text(encoding="utf-8")
    reference = (SKILL / "references" / "rolling-flow.md").read_text(encoding="utf-8")
    changelog = (SKILL / "CHANGELOG.md").read_text(encoding="utf-8")

    assert "gsb_flow.py run" in skill
    assert "--auto-submit" in skill and "--submit-window" in skill
    # 2026-09-30：滚动模式的提交通道默认即时建单，窗口口径要显式声明
    assert "--submit-policy immediate" in skill and "--submit-policy windowed" in skill
    assert "即时提交" in skill
    assert "--submit-policy windowed" in reference and "即时提交" in reference
    assert "网关模型只用于跑" in skill
    assert "默认先把整批跑完" in skill
    assert "不是默认值" in skill
    assert "blocked_author" in skill and "blocked_author" in reference
    assert "submit-order.json" in skill and "submit-order.json" in reference
    assert "gsb_flow.py" in changelog
    # 2026-09-29：网关那侧模型只用于跑题，不再有自动草稿
    assert "只用于跑" in changelog
    # 2026-10-02：整批交付完才收工，长跑必须挂看门狗兜底
    assert "gsb_watchdog.py" in skill
    assert "waiting.json" in skill and "stop.json" in skill
    assert "--idle-exit-cycles" in skill and "--producer-revives" in skill
    assert "交付完" in skill
    assert "gsb_watchdog.py" in reference
    assert "gsb_watchdog" in changelog


def test_flow_auto_submit_is_opt_in(tmp_path: Path) -> None:
    project = _make_project(tmp_path, ["001-flow"])
    args = _args("run", "--parent", str(project))

    assert args.auto_submit is False


def test_resume_requires_confirm(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(sys, "argv", [
        "gsb_flow.py", "resume", "--parent", str(tmp_path),
    ])

    with pytest.raises(SystemExit):
        F.main()
