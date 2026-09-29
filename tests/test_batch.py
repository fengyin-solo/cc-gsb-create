"""多项目批量的离线自测：不碰 docker、不碰网络、不动真实数据。"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

SKILL = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(SKILL / "scripts"))

import gsb_batch as B  # noqa: E402
import gsb_common as C  # noqa: E402
import gsb_supervise as SUP  # noqa: E402


class _FakeProc:
    """假的项目守护进程：poll() 到第 finish_after 次才返回退出码。"""

    def __init__(self, code: int = 0, finish_after: int = 1) -> None:
        self.code = code
        self.finish_after = finish_after
        self.polls = 0

    def poll(self):
        self.polls += 1
        return self.code if self.polls >= self.finish_after else None


def _make_project(root: Path, name: str, folders: list[str], *,
                  pushed: bool = False, plans: bool = True,
                  manifest: bool = True) -> Path:
    import openpyxl

    project = root / name
    project.mkdir(parents=True, exist_ok=True)
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = C.WORKBOOK_SHEET
    ws.append(["子文件夹名称", "任务类型", "编号", "提示词", "提示词类型", "状态", "备注", "更新时间"])
    tasks = []
    for index, folder in enumerate(folders, start=1):
        ws.append([folder, "代码生成", index, f"{folder} 的提示词", "主提示词", "已生成", "", ""])
        tasks.append({"folder": folder, "repo": f"fengyin-solo/{folder}"})
        task_dir = project / folder
        task_dir.mkdir(parents=True, exist_ok=True)
        if plans:
            C.write_json(task_dir / "verify" / "recording-plan.json",
                         {"serve_cmd": "python3 -m http.server {port}",
                          "url": "http://127.0.0.1:{port}/"})
        for side in C.SIDES:
            (task_dir / "records" / side).mkdir(parents=True, exist_ok=True)
            if pushed:
                (task_dir / "records" / side / "recording.mp4").write_bytes(b"0")
                C.write_json(task_dir / "runs" / side / "state.json", {"status": "pushed"})
    wb.save(project / C.WORKBOOK_NAME)
    if manifest:
        C.write_json(project / C.REPO_MANIFEST,
                     {"owner": "fengyin-solo", "base_commit": "0" * 40, "tasks": tasks})
    return project


def test_discover_and_select_projects(tmp_path: Path) -> None:
    root = tmp_path / "ccGsb"
    _make_project(root, "cc-01642", ["016421-codegen-1"])
    _make_project(root, "cc-02051", ["020511-codegen-1"])
    (root / "不是项目").mkdir()          # 没有工作簿与清单，不算项目
    _make_project(root, "cc-03000", ["030001-codegen-1"], manifest=False)

    assert [p.name for p in B.discover_projects(root)] == ["cc-01642", "cc-02051"]
    assert [p.name for p in B.select_projects(root, "all")] == ["cc-01642", "cc-02051"]
    # 用户给的顺序要保留，别按字典序重排
    assert [p.name for p in B.select_projects(root, "cc-02051,cc-01642")] == [
        "cc-02051", "cc-01642"]
    with pytest.raises(SystemExit):
        B.select_projects(root, "cc-99999")


def test_parse_range_map_keeps_inner_commas() -> None:
    parsed = B.parse_range_map("cc-01642=1-10;cc-02051=1,3-5")
    assert parsed == {"cc-01642": "1-10", "cc-02051": "1,3-5"}
    assert C.parse_range(parsed["cc-02051"]) == [1, 3, 4, 5]
    with pytest.raises(SystemExit):
        B.parse_range_map("cc-01642")


def test_project_state_separates_done_from_pending(tmp_path: Path) -> None:
    root = tmp_path / "ccGsb"
    _make_project(root, "cc-01642", ["016421-codegen-1", "016422-bug-2"])
    done = _make_project(root, "cc-02051", ["020511-codegen-1"], pushed=True)

    fresh = B.project_state(root / "cc-01642", None)
    assert fresh["tasks"] == 2
    assert len(fresh["pending_sides"]) == 4 and fresh["done"] is False

    finished = B.project_state(done, None)
    assert finished["pending_sides"] == [] and finished["done"] is True
    assert finished["missing_recordings"] == []


def test_plan_flags_missing_recording_plans(tmp_path: Path) -> None:
    root = tmp_path / "ccGsb"
    _make_project(root, "cc-01642", ["016421-codegen-1"], plans=False)
    args = B.build_parser().parse_args(["plan", "--root", str(root), "--projects", "all"])
    planned = B.dry_run_plan(root, B.select_projects(root, "all"), {}, args)
    assert planned["projects"][0]["plans_missing"] == ["016421-codegen-1"]


def test_collision_check_rejects_shared_folder_names(tmp_path: Path) -> None:
    root = tmp_path / "ccGsb"
    a = _make_project(root, "cc-01642", ["same-folder"])
    b = _make_project(root, "cc-02051", ["same-folder"])
    with pytest.raises(SystemExit):
        B.collision_check([a, b])


def test_batch_runs_only_pending_projects_in_order(tmp_path: Path) -> None:
    root = tmp_path / "ccGsb"
    _make_project(root, "cc-01642", ["016421-codegen-1"])
    _make_project(root, "cc-02051", ["020511-codegen-1"], pushed=True)
    calls: list[str] = []

    def fake_spawn(project: Path, args, numbers, share, log_path):
        calls.append(project.name)
        return _FakeProc(0), None

    args = B.build_parser().parse_args([
        "run", "--root", str(root), "--projects", "cc-01642,cc-02051",
        "--parallel", "2", "--gap-seconds", "0", "--execute", "--confirm", "BATCH"])
    original = B.spawn_project
    B.spawn_project = fake_spawn  # type: ignore[assignment]
    try:
        summary = B.batch(args)
    finally:
        B.spawn_project = original  # type: ignore[assignment]

    assert calls == ["cc-01642"]                     # 已交付的项目不重跑
    assert [p["project"] for p in summary["projects"]] == ["cc-01642"]
    assert [p["project"] for p in summary["skipped"]] == ["cc-02051"]
    assert not (root / "runs" / "gsb-batch.lock").exists()   # 锁用完要放掉
    assert (root / "runs" / "gsb-batch-summary.json").exists()


def test_overlap_gives_spare_slots_to_next_project(tmp_path: Path) -> None:
    """整批额度 3 时，在跑项目之外的余额要立刻让给下一个项目，不能整批干等。"""
    root = tmp_path / "ccGsb"
    # 一道题 = 两侧：第一个项目还剩 2 侧，最多只该占 2 个额度
    _make_project(root, "cc-01642", ["016421-codegen-1"])
    _make_project(root, "cc-02051", ["020511-codegen-1"])
    launched: list[tuple[str, int]] = []
    active_at_launch: list[bool] = []

    def fake_spawn(project: Path, args, numbers, share, log_path):
        launched.append((project.name, share))
        active_at_launch.append(len(launched) > 1)   # 第二条是并行起的
        # 撑过几次 poll 再退出，保证第二条是在第一条还活着的时候起的
        return _FakeProc(0, finish_after=3), None

    args = B.build_parser().parse_args([
        "run", "--root", str(root), "--projects", "cc-01642,cc-02051",
        "--parallel", "3", "--poll-seconds", "0.05", "--gap-seconds", "0",
        "--execute", "--confirm", "BATCH"])
    original = B.spawn_project
    B.spawn_project = fake_spawn  # type: ignore[assignment]
    try:
        summary = B.batch(args)
    finally:
        B.spawn_project = original  # type: ignore[assignment]

    # 总额度 3：第一个项目先拿满 3，第二个项目并行拿到剩下的 1；
    # 子进程内部仍会按它实际剩余的 2 侧起跑，不会超占。
    assert launched == [("cc-01642", 3), ("cc-02051", 1)]
    assert active_at_launch == [False, True]
    assert [p["share"] for p in summary["projects"]] == [3, 1]
    assert [p["overlapped"] for p in summary["projects"]] == [False, True]


def test_no_overlap_keeps_old_serial_order(tmp_path: Path) -> None:
    """--no-overlap 回到老口径：一个项目整条跑完再起下一个。"""
    root = tmp_path / "ccGsb"
    _make_project(root, "cc-01642", ["016421-codegen-1"])
    _make_project(root, "cc-02051", ["020511-codegen-1"])
    serial: list[str] = []
    spawned: list[str] = []

    def fake_run(project: Path, args, numbers, log_path) -> int:
        serial.append(project.name)
        return 0

    def fake_spawn(project: Path, args, numbers, share, log_path):
        spawned.append(project.name)
        return _FakeProc(0), None

    args = B.build_parser().parse_args([
        "run", "--root", str(root), "--projects", "cc-01642,cc-02051",
        "--parallel", "3", "--no-overlap", "--gap-seconds", "0",
        "--execute", "--confirm", "BATCH"])
    original_run, original_spawn = B.run_project, B.spawn_project
    B.run_project = fake_run        # type: ignore[assignment]
    B.spawn_project = fake_spawn    # type: ignore[assignment]
    try:
        B.batch(args)
    finally:
        B.run_project = original_run        # type: ignore[assignment]
        B.spawn_project = original_spawn    # type: ignore[assignment]

    assert serial == ["cc-01642", "cc-02051"]
    assert spawned == []


def test_free_slots_counts_tail_project_as_one() -> None:
    active = {"a": {"share": 4, "pending": 1}, "b": {"share": 3, "pending": 40}}
    assert B.free_slots(active, 4) == 0          # 1 + 3 已经占满
    del active["b"]
    assert B.free_slots(active, 4) == 3          # 只剩 1 侧的项目只占 1 个额度


def test_batch_refuses_second_batch_on_same_key(tmp_path: Path) -> None:
    root = tmp_path / "ccGsb"
    _make_project(root, "cc-01642", ["016421-codegen-1"])
    # 另一个活着的进程已经拿着锁：第二个批次必须直接报错。
    # pid 用 1（launchd，一定活着）而不是本进程，否则 acquire_lock 会当自己接管。
    C.write_json(root / "runs" / "gsb-batch.lock",
                 {"pid": 1, "label": "另一个批次", "started_at": C.now_iso()})
    args = B.build_parser().parse_args([
        "run", "--root", str(root), "--projects", "all",
        "--execute", "--confirm", "BATCH"])
    with pytest.raises(SystemExit):
        B.batch(args)


def test_batch_waits_instead_of_running_when_project_is_busy(tmp_path: Path) -> None:
    """项目上有活着的守护进程时，--wait-live-minutes 0 应该直接拦下，而不是并行开跑。"""
    root = tmp_path / "ccGsb"
    project = _make_project(root, "cc-01642", ["016421-codegen-1"])
    C.write_json(project / "runs" / "supervise.lock",
                 {"pid": 1, "label": "gsb_supervise", "started_at": C.now_iso()})
    calls: list[str] = []

    def fake_run(proj: Path, args, numbers, log_path) -> int:
        calls.append(proj.name)
        return 0

    args = B.build_parser().parse_args([
        "run", "--root", str(root), "--projects", "all", "--wait-live-minutes", "0",
        "--execute", "--confirm", "BATCH"])
    original = B.run_project
    B.run_project = fake_run  # type: ignore[assignment]
    try:
        with pytest.raises(SystemExit):
            B.batch(args)
    finally:
        B.run_project = original  # type: ignore[assignment]
    assert calls == []


def test_skill_documents_batch_entry_point() -> None:
    skill = (SKILL / "SKILL.md").read_text(encoding="utf-8")
    assert "gsb_batch.py" in skill
    assert "多项目批量" in skill
    assert "--auto-submit" in skill


def test_auto_submit_project_uses_flow_command(tmp_path: Path) -> None:
    root = tmp_path / "ccGsb"
    project = _make_project(root, "cc-01642", ["016421-codegen-1"])
    args = B.build_parser().parse_args([
        "run", "--root", str(root), "--projects", "cc-01642",
        "--parallel", "3", "--auto-submit", "--submit-window", "3",
        "--probe-count", "8", "--submit-mode", "drain",
        "--review-window", "4", "--flow-poll-seconds", "7",
        "--flow-max-hours", "9", "--probe-timeout", "600",
    ])

    cmd = B.project_command(project, args, [1], 2)

    assert cmd[1] == str(B.FLOW)
    assert "--auto-submit" in cmd
    # 2026-09-29：网关模型只用于跑题，批次也不再往下传自动草稿开关
    assert "--auto-author" not in cmd and "--no-llm-review" not in cmd
    assert cmd[cmd.index("--submit-window") + 1] == "3"
    assert cmd[cmd.index("--parallel") + 1] == "2"
    assert cmd[cmd.index("--parallel-ceiling") + 1] == "2"
    assert cmd[-2:] == ["--confirm", "FLOW"]


def test_batch_auto_submit_is_opt_in(tmp_path: Path) -> None:
    root = tmp_path / "ccGsb"
    _make_project(root, "cc-01642", ["016421-codegen-1"])
    args = B.build_parser().parse_args([
        "run", "--root", str(root), "--projects", "all",
    ])

    assert args.auto_submit is False
    assert B.project_command(root / "cc-01642", args, [1], 4)[1] == str(B.SUPERVISE)


def test_rolling_local_uses_flow_without_platform_submit(tmp_path: Path) -> None:
    root = tmp_path / "ccGsb"
    project = _make_project(root, "cc-01642", ["016421-codegen-1"])
    args = B.build_parser().parse_args([
        "run", "--root", str(root), "--projects", "all", "--rolling-local",
    ])

    cmd = B.project_command(project, args, [1], 4)

    assert cmd[1] == str(B.FLOW)
    assert "--auto-submit" not in cmd
    assert cmd[-2:] == ["--confirm", "FLOW"]


def test_auto_submit_project_done_requires_result_rows(tmp_path: Path) -> None:
    import openpyxl

    root = tmp_path / "ccGsb"
    project = _make_project(root, "cc-01642", ["016421-codegen-1"], pushed=True)
    local_done = B.project_state(project, None)
    assert local_done["done"] is True
    assert local_done["submission_done"] is False
    assert B.project_state(project, None, require_submit=True)["done"] is False

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = C.RESULT_SHEET
    ws.append(["编号", "子文件夹名称", "提交状态"])
    ws.append([1, "016421-codegen-1", "已提交 #10（已提交）"])
    wb.save(project / C.RESULT_NAME)

    submitted = B.project_state(project, None, require_submit=True)
    assert submitted["submitted_rows"] == 1
    assert submitted["submission_done"] is True
    assert submitted["done"] is True


def test_batch_recognizes_flow_lock_as_live(tmp_path: Path) -> None:
    root = tmp_path / "ccGsb"
    project = _make_project(root, "cc-01642", ["016421-codegen-1"])
    C.write_json(project / "runs" / "flow" / "flow.lock",
                 {"pid": 1, "label": "gsb-flow", "started_at": C.now_iso()})

    lock = B.live_lock(project)

    assert lock and lock["lock"] == "flow/flow.lock"


def test_batch_recognizes_orphan_flow_producer_as_live(tmp_path: Path) -> None:
    root = tmp_path / "ccGsb"
    project = _make_project(root, "cc-01642", ["016421-codegen-1"])
    C.write_json(project / "runs" / "flow" / "producer.json",
                 {"pid": 1, "state": "running", "started_at": C.now_iso()})

    lock = B.live_lock(project)

    assert lock and lock["lock"] == "flow/producer.json"


def test_claude_parallel_defaults_follow_measured_capacity() -> None:
    """批次的默认额度跟稳定档常量走，别各写一份。"""
    assert B.build_parser().parse_args(["plan", "--root", "."]).parallel == C.DEFAULT_PARALLEL == 5
    assert SUP.build_parser().parse_args(["--parent", "."]).parallel == C.DEFAULT_PARALLEL


def test_detach_child_does_not_log_twice(tmp_path: Path, capsys) -> None:
    """--detach 的子进程 stdout 已经是 gsb-batch.log，不能再让 tee 写第二遍。"""
    root = tmp_path / "ccGsb"
    _make_project(root, "cc-01642", ["016421-codegen-1"])
    spawned: dict = {}

    class FakeProc:
        pid = 4242

    def fake_popen(argv, **kwargs):
        spawned["argv"] = argv
        return FakeProc()

    original = B.subprocess.Popen
    B.subprocess.Popen = fake_popen  # type: ignore[assignment]
    try:
        args = B.build_parser().parse_args(
            ["run", "--root", str(root), "--projects", "all", "--detach",
             "--execute", "--confirm", "BATCH"])
        B.cmd_run(args)
    finally:
        B.subprocess.Popen = original  # type: ignore[assignment]

    assert "--already-logged" in spawned["argv"]
    assert spawned["argv"][-2:] == ["--confirm", "BATCH"]
    assert not (root / "runs" / "gsb-batch.lock").exists()   # 父进程不占锁


def test_detach_keeps_auto_submit_mode(tmp_path: Path) -> None:
    root = tmp_path / "ccGsb"
    _make_project(root, "cc-01642", ["016421-codegen-1"])
    spawned: dict = {}

    class FakeProc:
        pid = 4242

    def fake_popen(argv, **kwargs):
        spawned["argv"] = argv
        return FakeProc()

    original = B.subprocess.Popen
    B.subprocess.Popen = fake_popen  # type: ignore[assignment]
    try:
        args = B.build_parser().parse_args([
            "run", "--root", str(root), "--projects", "all", "--detach",
            "--auto-submit", "--submit-window", "4",
            "--execute", "--confirm", "BATCH",
        ])
        B.cmd_run(args)
    finally:
        B.subprocess.Popen = original  # type: ignore[assignment]

    assert "--auto-submit" in spawned["argv"]
    assert spawned["argv"][spawned["argv"].index("--submit-window") + 1] == "4"
