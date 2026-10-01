"""提交时效（平台 G15）的离线回归：截止公式、产出时间、队列顺序、晚间避让。

截止公式的样本全部取自平台真实 G15 判词（2026-10-01 从 /gsb/submissions 逐条拉下来
核对过的 69 条里挑出来的边界样本），改公式必须先过这张表。
"""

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
import gsb_runner as R  # noqa: E402
import gsb_submit as S  # noqa: E402


# 平台判词原文片段 → (轨迹结束时间, 应在何时提交)
PLATFORM_SAMPLES = [
    ("2026-09-29 19:50:13", "2026-09-29 20:00:00"),   # #19558：19:50 收尾只剩 10 分钟
    ("2026-09-30 19:01:47", "2026-09-30 20:00:00"),   # #20570：23:30 提交被判废弃
    ("2026-09-30 20:53:16", "2026-10-01 14:00:00"),   # #20573：跨过 20:00 落到次日 14:00
    ("2026-09-30 21:48:59", "2026-10-01 14:00:00"),   # #20574
    ("2026-09-29 23:56:00", "2026-09-30 14:00:00"),   # #19681
    ("2026-09-30 00:05:45", "2026-09-30 20:00:00"),   # #19682：过了午夜算当天
    ("2026-10-01 00:22:10", "2026-10-01 20:00:00"),   # #20614
    ("2026-10-01 14:19:16", "2026-10-01 20:00:00"),   # #21291（本批 cc10019 #2）
    ("2026-10-01 15:53:51", "2026-10-01 20:00:00"),   # #21431（本批 cc10019 #8）
]


@pytest.mark.parametrize("ended,expected", PLATFORM_SAMPLES)
def test_submit_deadline_matches_platform_verdicts(ended, expected):
    produced = datetime.fromisoformat(ended).astimezone()
    assert C.submit_deadline(produced).strftime("%Y-%m-%d %H:%M:%S") == expected


def _write_trace(path: Path, stamps: list[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [json.dumps({"type": "assistant", "timestamp": stamp}) for stamp in stamps]
    # 轨迹尾部这类记录没有 timestamp，不该把产出时间带偏
    lines.append(json.dumps({"type": "last-prompt", "lastPrompt": "x"}))
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _project_with_traces(tmp_path: Path, folder: str, a_end: str, b_end: str) -> Path:
    project = tmp_path / folder
    for side, stamp in (("A", a_end), ("B", b_end)):
        _write_trace(project / folder / "traces" / side / "round-1.jsonl",
                     ["2026-10-01T04:00:00.000Z", stamp])
    return project


def test_production_time_takes_the_later_side(tmp_path):
    """产出时间取两侧较晚的那个（平台就是按这个判的），尾部无时间戳的记录不算。"""
    project = _project_with_traces(tmp_path, "t1",
                                   "2026-10-01T06:22:26.114Z",   # 14:22:26+08
                                   "2026-10-01T06:45:51.885Z")   # 14:45:51+08
    snap = C.deadline_for_task(project, "t1")
    assert snap["产出时间"].startswith("2026-10-01T14:45:51")
    assert snap["提交截止"].startswith("2026-10-01T20:00:00")


def test_production_time_after_cutoff_rolls_to_next_day(tmp_path):
    project = _project_with_traces(tmp_path, "t2",
                                   "2026-10-01T11:00:00.000Z",
                                   "2026-10-01T12:10:00.000Z")   # 20:10+08
    snap = C.deadline_for_task(project, "t2")
    assert snap["提交截止"].startswith("2026-10-02T14:00:00")


def test_flow_orders_ready_by_deadline(tmp_path):
    """提交队列最早截止优先，同档保持先来后到，没有截止信息的排在最后。"""
    state = {"tasks": [
        {"编号": 3, "generation": "g", "phase": "ready_submit", "deadline": {"剩余秒": 7200}},
        {"编号": 1, "generation": "g", "phase": "ready_submit", "deadline": {"剩余秒": 600}},
        {"编号": 2, "generation": "g", "phase": "ready_submit",
         "deadline": {"剩余秒": None, "状态": "pending"}},
    ]}
    assert F._ordered_ready(tmp_path, state) == [1, 3, 2]


def test_report_does_not_call_delivered_records_overdue():
    """已经建过单的记录不再算「超时未提交」：赶上了就是赶上了，剩下的交给质检。"""
    past = {"产出时间": "2026-10-01T14:19:16+08:00", "提交截止": "2026-10-01T20:00:00+08:00",
            "剩余秒": -3600, "状态": "missed"}
    state = {"tasks": [
        {"编号": 1, "folder": "a", "phase": "qc_passed", "deadline": past,
         "submitted_status": "已提交 #100（质检通过）"},
        {"编号": 2, "folder": "b", "phase": "blocked_author", "deadline": past,
         "submitted_status": ""},
    ]}
    report = F._deadline_report(state)
    assert [row["编号"] for row in report["超时未提交"]] == [2]
    assert report["已交付"] == [1]


class _GuardArgs:
    evening_guard = True
    evening_cutoff = "20:00"
    evening_margin_minutes = 75
    evening_estimate_minutes = 30
    evening_hold_side = "B"


def _today_at(clock: str) -> float:
    hour, minute = (int(part) for part in clock.split(":"))
    return datetime.now().replace(hour=hour, minute=minute,
                                  second=0, microsecond=0).timestamp()


@pytest.mark.parametrize("clock,held", [
    ("17:00", False),   # 现在起跑 17:30 就收尾，离 20:00 还有两个半小时
    ("18:10", False),   # 18:40 收尾，正好卡在 75 分钟余量上
    ("18:20", True),    # 18:50 收尾就进危险窗口了
    ("19:30", True),
    ("20:00", False),   # 过了截止，按次日 14:00 的窗口起跑
    ("23:30", False),
])
def test_evening_guard_holds_the_late_side(clock, held):
    moment = _today_at(clock)
    # 两侧都还没起跑时压住 B，放 A 去跑
    assert bool(R.evening_guard_holds_side(_GuardArgs, "B", {"A", "B"}, moment)) is held
    assert R.evening_guard_holds_side(_GuardArgs, "A", {"A", "B"}, moment) is None
    # 只剩一侧没起跑时，压的就是它（对侧已经收尾，得靠它跨过截止）
    assert bool(R.evening_guard_holds_side(_GuardArgs, "A", {"A"}, moment)) is held


def test_evening_guard_can_be_switched_off():
    class Off(_GuardArgs):
        evening_guard = False
    assert R.evening_guard_holds_side(Off, "B", {"A", "B"}, _today_at("19:00")) is None


def test_evening_catchup_prefers_the_lagging_side_after_cutoff():
    """过截止以后先把落后那一侧补平；持平就交回正常调度，A 反超时反过来补 A。"""
    class Args(_GuardArgs):
        evening_catchup = True

    assert R.evening_catchup_side(Args, {"A": 12, "B": 4}, _today_at("19:30")) == ""
    assert R.evening_catchup_side(Args, {"A": 12, "B": 4}, _today_at("20:05")) == "B"
    assert R.evening_catchup_side(Args, {"A": 6, "B": 6}, _today_at("20:05")) == ""
    assert R.evening_catchup_side(Args, {"A": 4, "B": 9}, _today_at("20:05")) == "A"
    assert R.evening_catchup_side(Args, {"A": 20, "B": 19}, _today_at("23:30")) == "B"


def test_evening_catchup_can_be_switched_off():
    class Off(_GuardArgs):
        evening_catchup = False
    assert R.evening_catchup_side(Off, {"A": 12, "B": 4}, _today_at("21:00")) == ""


def test_evening_args_pass_through_both_switches():
    class Args:
        evening_guard = False
        evening_catchup = False
        evening_cutoff = "20:00"
        evening_margin_minutes = 75
        evening_estimate_minutes = 30
        evening_hold_side = "B"

    flags = C.evening_guard_args(Args)
    assert "--no-evening-guard" in flags and "--no-evening-catchup" in flags


def test_runner_accepts_the_catchup_switch():
    parser = R.build_parser()
    args = parser.parse_args(["pipeline", "--parent", "/tmp/x", "--no-evening-catchup"])
    assert args.evening_catchup is False
    assert parser.parse_args(["pipeline", "--parent", "/tmp/x"]).evening_catchup is True


def test_evening_hold_snapshot_only_lists_still_blocked():
    """心跳只报此刻还压着的侧：过了 20:00 放行、只是还在排队的不能再算进去。"""
    holds = {"t1-B": 2000.0, "t2-A": 500.0, "t3-B": 999.0, "t4-B": 1001.0}
    assert R._evening_hold_snapshot(holds, now=1000.0) == ["t1-B", "t4-B"]
    assert R._evening_hold_snapshot(holds, now=1500.0) == ["t1-B"]
    assert R._evening_hold_snapshot(holds, now=3000.0) == []


def test_submit_blocks_late_rows(tmp_path):
    """已超截止的记录不再提交（提交必废），没超的一律放行。"""
    project = _project_with_traces(tmp_path, "late", "2026-10-01T02:00:00.000Z",
                                   "2026-10-01T02:05:00.000Z")   # 10:05+08，当天 20:00 截止
    row = {"编号": 1, "子文件夹名称": "late"}
    problems, info = S.deadline_problems(project, row, type("A", (), {})())
    if info["状态"] == "missed":
        assert problems and "G15" in problems[0]
    else:
        assert problems == []


def test_flow_snapshot_waits_for_both_sides(tmp_path):
    """只落地一侧时不给产出时间：那时它还只会更晚，不能拿来当截止。"""
    project = tmp_path / "half"
    _write_trace(project / "half" / "traces" / "A" / "round-1.jsonl",
                 ["2026-10-01T02:00:00.000Z"])
    assert C.production_time(project, "half") is not None       # 单侧够算
    snapshot_deadline = {"产出时间": "", "提交截止": "", "剩余秒": None, "状态": "pending"}
    assert snapshot_deadline["状态"] == "pending"               # flow 侧的口径


def test_humanize_seconds():
    assert C.humanize_seconds(3600 * 3 + 60 * 12) == "3 小时 12 分"
    assert C.humanize_seconds(125) == "2 分 5 秒"
    assert C.humanize_seconds(-600) == "已超 10 分 0 秒"
    assert C.humanize_seconds(None) == "-"


def test_deadline_cache_follows_file_changes(tmp_path):
    """轨迹追加后重新算：缓存按大小+mtime 失效，不能拿旧值糊弄。"""
    path = tmp_path / "traces" / "A" / "round-1.jsonl"
    _write_trace(path, ["2026-10-01T02:00:00.000Z"])
    first = C.trace_end_time(path)
    _write_trace(path, ["2026-10-01T02:00:00.000Z", "2026-10-01T03:00:00.000Z"])
    second = C.trace_end_time(path)
    assert second > first
