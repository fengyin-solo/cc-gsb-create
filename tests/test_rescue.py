"""重跑单侧解套的离线回归：选侧、时间窗判断、旧文案归档、结果表摘行、单侧过滤。"""

from __future__ import annotations

import json
import sys
from datetime import datetime, timedelta
from pathlib import Path

import pytest

SKILL = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(SKILL / "scripts"))

import gsb_common as C  # noqa: E402
import gsb_flow as F  # noqa: E402
import gsb_result as RES  # noqa: E402
import gsb_runner as R  # noqa: E402


def _write_trace(root: Path, folder: str, side: str, moments: list[datetime]) -> None:
    path = root / folder / "traces" / side / "round-1.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps({"type": "assistant", "timestamp": moment.isoformat()})
                              for moment in moments) + "\n", encoding="utf-8")


def _stamp(clock: str, *, days_ago: int = 1) -> datetime:
    hour, minute = (int(part) for part in clock.split(":"))
    moment = (datetime.now().astimezone() - timedelta(days=days_ago))
    return moment.replace(hour=hour, minute=minute, second=0, microsecond=0)


def _project(tmp_path: Path, *, a_end: str = "14:00", b_end: str = "14:45",
             folder: str = "t1") -> Path:
    """一条已经错过提交截止的记录：昨天的轨迹 → 截止昨天 20:00，任何时刻跑测试都算超时。"""
    project = tmp_path / "cc-rescue"
    project.mkdir(parents=True, exist_ok=True)
    _write_trace(project, folder, "A", [_stamp(a_end)])
    _write_trace(project, folder, "B", [_stamp(b_end)])
    for side in C.SIDES:
        C.write_json(project / folder / "runs" / side / "state.json", {"status": "pushed"})
    return project


def _make_project(tmp_path: Path, folders: list[str]) -> Path:
    import openpyxl

    project = tmp_path / "cc-flow-rescue"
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
    C.write_json(project / C.REPO_MANIFEST, {"owner": "owner", "base_commit": "a" * 40,
                                             "tasks": tasks})
    return project


def test_rescue_target_side_defaults_to_the_later_one(tmp_path):
    project = _project(tmp_path, a_end="14:00", b_end="14:45")
    side, ends = F.rescue_target_side(project, "t1", "auto")
    assert side == "B" and ends["A"] < ends["B"]
    side, _ = F.rescue_target_side(project, "t1", "a")
    assert side == "A"


def test_rescue_target_side_falls_back_when_only_a_landed(tmp_path):
    project = _project(tmp_path, a_end="14:00", b_end="14:45")
    (project / "t1" / "traces" / "B" / "round-1.jsonl").unlink()
    side, _ = F.rescue_target_side(project, "t1", "auto")
    assert side == "A"


def _at(clock: str, *, day_offset: int = 0) -> datetime:
    hour, minute = (int(part) for part in clock.split(":"))
    moment = datetime.now().astimezone() + timedelta(days=day_offset)
    return moment.replace(hour=hour, minute=minute, second=0, microsecond=0)


@pytest.mark.parametrize("clock,enough,lands_today", [
    ("10:00", True, True),     # 上午重跑 → 当天 20:00 截止，还有一整天
    ("17:00", True, True),     # 剩 3 小时，够用
    ("18:50", False, True),    # 只剩 40 分钟，不够：该等到过截止再跑
    ("21:00", True, False),    # 过截止后重跑 → 次日 14:00
])
def test_rescue_timing(clock, enough, lands_today):
    timing = F.rescue_timing(_at(clock), cutoff="20:00", estimate_minutes=30,
                             min_runway_minutes=90)
    assert timing["够用"] is enough
    assert timing["落在当日窗口"] is lands_today
    if lands_today:
        assert timing["预计新截止"][11:16] == "20:00"
        assert timing["等到过截止"] >= 0
    else:
        assert timing["预计新截止"][11:16] == "14:00"
        assert timing["等到过截止"] == 0


def test_archive_author_files_keeps_old_copy(tmp_path):
    project = _project(tmp_path)
    verify = project / "t1" / "verify"
    verify.mkdir(parents=True, exist_ok=True)
    (verify / "round-1.reason.json").write_text("旧理由", encoding="utf-8")
    (verify / "round-1.integrity.json").write_text("旧完整性", encoding="utf-8")
    (verify / "round-1.reason-review.json").write_text("{}", encoding="utf-8")
    result = F.archive_author_files(project, "t1", execute=True)
    assert not (verify / "round-1.reason.json").exists()
    assert not (verify / "round-1.reason-review.json").exists()
    backups = sorted(verify.glob("round-1.reason.json.prev-*"))
    assert backups and backups[0].read_text(encoding="utf-8") == "旧理由"
    assert result["removed"] == ["round-1.reason-review.json"]


def test_result_drop_rows_refuses_submitted(tmp_path):
    import openpyxl

    project = _project(tmp_path)
    path = project / C.RESULT_NAME
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = C.RESULT_SHEET
    ws.append(["编号", "子文件夹名称", "提交状态"])
    ws.append([1, "t1", ""])          # 没提交过：可以摘
    ws.append([2, "t2", "已提交 #100（质检通过）"])   # 冻结：不摘
    wb.save(path)
    dropped = RES.drop_rows(project, [1, 2], execute=True)
    assert [item["编号"] for item in dropped["dropped"]] == ["1"]
    assert dropped["skipped"] and dropped["skipped"][0]["编号"] == "2"
    wb2 = openpyxl.load_workbook(path)
    remaining = [[c.value for c in row] for row in wb2[C.RESULT_SHEET].iter_rows()]
    assert [row[0] for row in remaining[1:]] == [2]
    assert list((project / "runs").glob("result-dropped-*.json"))


def test_runner_side_filter():
    class Args:
        side = "b"

    assert R.selected_sides(Args) == ("B",)

    class Both:
        side = "both"

    assert R.selected_sides(Both) == C.SIDES


def _payload(capsys) -> dict:
    """取命令末尾那段 JSON（真跑子命令时会先打印 [flow$] 命令行）。"""
    text = capsys.readouterr().out
    index = text.rfind("\n{")
    return json.loads(text[index + 1 if index >= 0 else 0:])


def test_rescue_dry_run_plans_one_side(tmp_path, capsys):
    import argparse

    project = _make_project(tmp_path, ["t1"])
    _write_trace(project, "t1", "A", [_stamp("13:00")])
    _write_trace(project, "t1", "B", [_stamp("13:20")])
    args = argparse.Namespace(parent=str(project), range="1", execute=False,
                              side="auto", parallel=3, estimate_minutes=30,
                              min_runway_minutes=90, evening_cutoff="20:00",
                              wait_until_cutoff=False, max_wait_minutes=240,
                              allow_tight_deadline=True, force=False, confirm="")
    F.cmd_rescue(args)
    payload = _payload(capsys)
    assert payload.get("dry_run") is True
    assert [item["编号"] for item in payload["计划"]] == [1]
    assert payload["计划"][0]["side"] == "B"          # 后收尾的是 B
    assert "T20:00:00" in payload["计划"][0]["原提交截止"]


def test_rescue_dry_run_skips_submitted_and_unfinished(tmp_path, capsys):
    import argparse
    import openpyxl

    project = _make_project(tmp_path, ["t1", "t2"])
    for folder in ("t1", "t2"):
        _write_trace(project, folder, "A", [_stamp("13:00")])
        _write_trace(project, folder, "B", [_stamp("13:20")])
    # t1 已经在平台上建过单；t2 的 B 侧还没推上去
    C.write_json(project / "t1" / "runs" / "B" / "state.json", {"status": "queued"})
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = C.RESULT_SHEET
    ws.append(["编号", "子文件夹名称", "提交状态"])
    ws.append([2, "t2", "已提交 #100（质检通过）"])
    wb.save(project / C.RESULT_NAME)
    args = argparse.Namespace(parent=str(project), range="1,2", execute=False,
                              side="auto", parallel=3, estimate_minutes=30,
                              min_runway_minutes=90, evening_cutoff="20:00",
                              wait_until_cutoff=False, max_wait_minutes=240,
                              allow_tight_deadline=True, force=False, confirm="")
    F.cmd_rescue(args)
    payload = _payload(capsys)
    reasons = {item["编号"]: item["原因"] for item in payload["跳过"]}
    assert payload["计划"] == []
    assert "还没都推上去" in reasons[1]
    assert "已经有单" in reasons[2]


def test_rescue_skips_platform_discarded_records(tmp_path, capsys):
    """平台上判废弃（结果表标了废弃）的记录不重跑、不重新出题，rescue 直接拦下。"""
    import argparse
    import openpyxl

    project = _make_project(tmp_path, ["t1"])
    _write_trace(project, "t1", "A", [_stamp("13:00")])
    _write_trace(project, "t1", "B", [_stamp("13:20")])
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = C.RESULT_SHEET
    ws.append(["编号", "子文件夹名称", "提交状态", "数据状态"])
    ws.append([1, "t1", "已提交 #100（已废弃）", "废弃"])
    wb.save(project / C.RESULT_NAME)
    args = argparse.Namespace(parent=str(project), range="1", execute=False,
                              side="auto", parallel=3, estimate_minutes=30,
                              min_runway_minutes=90, evening_cutoff="20:00",
                              wait_until_cutoff=False, max_wait_minutes=240,
                              allow_tight_deadline=True, force=False, confirm="")

    F.cmd_rescue(args)

    payload = _payload(capsys)
    assert payload["计划"] == []
    assert "已经有单" in payload["跳过"][0]["原因"]


def test_rescue_skips_locally_discarded_even_without_submit_status(tmp_path, capsys):
    """只标了「数据状态=废弃」、平台状态还没回写的，也不重跑。"""
    import argparse

    project = _make_project(tmp_path, ["t1"])
    _write_trace(project, "t1", "A", [_stamp("13:00")])
    _write_trace(project, "t1", "B", [_stamp("13:20")])
    C.write_json(project / "t1" / "runs" / "A" / "state.json", {"status": "pushed"})
    C.write_json(project / "t1" / "runs" / "B" / "state.json", {"status": "pushed"})
    _write_discarded(project, "t1")
    args = argparse.Namespace(parent=str(project), range="1", execute=False,
                              side="auto", parallel=3, estimate_minutes=30,
                              min_runway_minutes=90, evening_cutoff="20:00",
                              wait_until_cutoff=False, max_wait_minutes=240,
                              allow_tight_deadline=True, force=True, confirm="")

    F.cmd_rescue(args)

    payload = _payload(capsys)
    assert payload["计划"] == []
    assert "已标废弃" in payload["跳过"][0]["原因"]


def _write_discarded(project: Path, folder: str, *, number: int = 1) -> None:
    import openpyxl

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = C.RESULT_SHEET
    ws.append(["编号", "子文件夹名称", "提交状态", "数据状态"])
    ws.append([number, folder, "", "废弃"])
    wb.save(project / C.RESULT_NAME)


def test_rescue_execute_orchestrates_without_running_models(tmp_path, capsys, monkeypatch):
    """跑一遍完整编排（重跑与事实卡用假命令顶掉）：归档、摘行、留痕都要到位。"""
    import argparse
    import openpyxl

    project = _make_project(tmp_path, ["t1"])
    _write_trace(project, "t1", "A", [_stamp("13:00")])
    _write_trace(project, "t1", "B", [_stamp("13:40")])
    verify = project / "t1" / "verify"
    (verify / "round-1.reason.json").write_text("旧理由", encoding="utf-8")
    (verify / "round-1.integrity.json").write_text("旧完整性", encoding="utf-8")
    (verify / "round-1.reason-review.json").write_text("{}", encoding="utf-8")
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = C.RESULT_SHEET
    ws.append(["编号", "子文件夹名称", "提交状态"])
    ws.append([1, "t1", ""])
    wb.save(project / C.RESULT_NAME)

    calls: list[list[str]] = []
    real_run = F._run

    def fake_run(cmd, parent, *, execute=True, capture=False):
        calls.append([str(item) for item in cmd])
        # 摘行是真操作（本地写表，很便宜），其余用假命令顶掉，避免真起容器
        if "gsb_result.py" in str(cmd[1]) and "drop" in cmd:
            return real_run(cmd, parent, execute=execute, capture=capture)
        return {"ok": True, "returncode": 0, "stdout": "{}", "stderr": ""}

    monkeypatch.setattr(F, "_run", fake_run)
    args = argparse.Namespace(parent=str(project), range="1", execute=True,
                              side="auto", parallel=3, estimate_minutes=30,
                              min_runway_minutes=90, evening_cutoff="20:00",
                              wait_until_cutoff=False, max_wait_minutes=240,
                              allow_tight_deadline=True, force=False, confirm="RESCUE")
    F.cmd_rescue(args)
    payload = _payload(capsys)
    plan = payload["计划"][0]
    assert plan["side"] == "B"
    # 旧文案归档、复核文件清掉
    assert not (verify / "round-1.reason.json").exists()
    assert list(verify.glob("round-1.reason.json.prev-*"))
    assert not (verify / "round-1.reason-review.json").exists()
    # 结果表那行被摘掉并留了备份
    remaining = [[c.value for c in row]
                 for row in openpyxl.load_workbook(project / C.RESULT_NAME)[C.RESULT_SHEET].iter_rows()]
    assert remaining == [["编号", "子文件夹名称", "提交状态"]]
    assert list((project / "runs").glob("result-dropped-*.json"))
    # 重跑命令只带这一侧，且关掉了晚间避让（什么时候跑由 rescue 自己算）
    rerun = next(cmd for cmd in calls if "pipeline" in cmd)
    assert "--side" in rerun and rerun[rerun.index("--side") + 1] == "B"
    assert "--no-evening-guard" in rerun and "--rerun" in rerun
    assert any("facts" in " ".join(cmd) for cmd in calls)
    # 留痕：journal 事件与任务 note 都在
    journal = (project / "runs" / "flow" / "journal.jsonl").read_text(encoding="utf-8")
    assert "deadline-rescue" in journal
    note = C.read_json(F.task_state_path(project, "t1"), {})
    assert (note.get("notes") or [{}])[0].get("event") == "deadline-rescue"
    assert payload["下一步"] and "重写" in " ".join(payload["下一步"])
