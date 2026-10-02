"""看门狗回归：还有没交付的数据，flow 不在跑就拉起来；交付完就收工。"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

SKILL = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(SKILL / "scripts"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import gsb_common as C  # noqa: E402
import gsb_flow as F  # noqa: E402
import gsb_watchdog as W  # noqa: E402
from test_flow import (  # noqa: E402
    _args,
    _make_project,
    _write_discarded,
    _write_result,
    _write_status,
)


def _watchdog_args(*extra: str):
    return W.build_parser().parse_args(["run", *extra])


class _Spawner:
    """假的拉起动作：只记账，不真的起进程。"""

    def __init__(self, ok: bool = True) -> None:
        self.calls: list[tuple[Path, list[str], list[str] | None]] = []
        self.ok = ok

    def __call__(self, parent: Path, options, extra=None):
        self.calls.append((parent, list(options), list(extra) if extra else None))
        if not self.ok:
            return {"ok": False}
        return {"ok": True, "pid": 4242, "command": "gsb_flow.py resume ...",
                "log": str(parent / "runs" / "flow-run.log")}


def _author_blocked(project: Path, monkeypatch) -> None:
    """模拟凌晨现场：机器都没在跑，只剩作者手写的理由与完整性描述。"""
    C.write_json(F.lock_path(project), {"pid": 999999999, "label": "gsb-flow",
                                        "started_at": C.now_iso()})
    monkeypatch.setattr(F, "local_evidence", lambda parent, task: {"missing": []})
    monkeypatch.setattr(F, "local_quality", lambda parent, task: {
        "ok": False, "missing": ["round-1.reason.json"], "problems": [],
    })


def _alive(pid: int) -> bool:
    return int(pid) in (4242, 1111)


def test_watchdog_revives_flow_when_batch_is_not_delivered(tmp_path: Path, monkeypatch) -> None:
    project = _make_project(tmp_path, ["001-flow"])
    _author_blocked(project, monkeypatch)
    args = _watchdog_args("--parent", str(project), "--execute", "--confirm", "WATCHDOG")
    spawner = _Spawner()

    result = W.check_once(project, args, spawner=spawner, alive=_alive)

    assert result["action"] == "revived"
    assert result["未交付"] == [1]
    assert spawner.calls and spawner.calls[0][0] == project
    record = json.loads(W.watchdog_path(project).read_text("utf-8"))
    assert record["revives"] == 1
    journal = (project / "runs" / "flow" / "journal.jsonl").read_text("utf-8")
    assert '"action": "revive"' in journal


def test_watchdog_leaves_a_running_flow_alone(tmp_path: Path, monkeypatch) -> None:
    project = _make_project(tmp_path, ["001-flow"])
    _author_blocked(project, monkeypatch)
    C.write_json(F.lock_path(project), {"pid": 1111, "label": "gsb-flow",
                                        "started_at": C.now_iso()})
    args = _watchdog_args("--parent", str(project), "--execute", "--confirm", "WATCHDOG")
    spawner = _Spawner()

    result = W.check_once(project, args, spawner=spawner, alive=_alive)

    assert result["action"] == "flow-running"
    assert not spawner.calls


def test_watchdog_reports_done_and_stops(tmp_path: Path, monkeypatch) -> None:
    project = _make_project(tmp_path, ["001-flow"])
    _write_status(project, "001-flow", "已提交 #1（质检通过）")
    args = _watchdog_args("--parent", str(project), "--execute", "--confirm", "WATCHDOG")
    spawner = _Spawner()

    result = W.check_once(project, args, spawner=spawner, alive=_alive)

    assert result["action"] == "done"
    assert not spawner.calls


def test_watchdog_does_not_revive_for_discarded_only_batch(tmp_path: Path,
                                                           monkeypatch) -> None:
    """整批只剩判废弃的记录时，看门狗收工，不把它们当未交付再跑一遍。"""
    project = _make_project(tmp_path, ["001-flow", "002-flow"])
    _write_result(project, [
        {"编号": 1, "子文件夹名称": "001-flow", "数据状态": "废弃", "提交状态": ""},
        {"编号": 2, "子文件夹名称": "002-flow", "数据状态": "废弃",
         "提交状态": "已提交 #9（已废弃）"},
    ])
    args = _watchdog_args("--parent", str(project), "--execute", "--confirm", "WATCHDOG")
    spawner = _Spawner()

    result = W.check_once(project, args, spawner=spawner, alive=_alive)

    assert result["action"] == "done"
    assert result["未交付"] == []
    assert result["废弃"] == [1, 2]
    assert not spawner.calls


def test_watchdog_ignores_discarded_when_other_items_remain(tmp_path: Path,
                                                            monkeypatch) -> None:
    """还有别的没交付时照常复活 flow；被判废弃的那条不该出现在 `未交付` 里。"""
    project = _make_project(tmp_path, ["001-flow", "002-flow"])
    _write_discarded(project, "001-flow", number=1)
    _author_blocked(project, monkeypatch)
    args = _watchdog_args("--parent", str(project), "--execute", "--confirm", "WATCHDOG")
    spawner = _Spawner()

    result = W.check_once(project, args, spawner=spawner, alive=_alive)

    assert result["action"] == "revived"
    assert result["未交付"] == [2]
    assert result["废弃"] == [1]


def test_watchdog_dry_run_only_reports(tmp_path: Path, monkeypatch) -> None:
    project = _make_project(tmp_path, ["001-flow"])
    _author_blocked(project, monkeypatch)
    args = W.build_parser().parse_args(["status", "--parent", str(project)])
    spawner = _Spawner()

    result = W.check_once(project, args, spawner=spawner, alive=_alive)

    assert result["action"] == "would-revive"
    assert not spawner.calls


def test_watchdog_honours_cooldown_and_revive_budget(tmp_path: Path, monkeypatch) -> None:
    project = _make_project(tmp_path, ["001-flow"])
    _author_blocked(project, monkeypatch)
    args = _watchdog_args("--parent", str(project), "--execute", "--confirm", "WATCHDOG",
                          "--cooldown-seconds", "600", "--max-revives", "5")
    spawner = _Spawner()

    first = W.check_once(project, args, spawner=spawner, alive=_alive)
    second = W.check_once(project, args, spawner=spawner, alive=_alive)

    assert first["action"] == "revived"
    assert second["action"] == "cooldown"
    assert len(spawner.calls) == 1
    # 用满复活额度以后不再拉起，也不空转
    args.max_revives = 1
    third = W.check_once(project, args, spawner=spawner, alive=_alive)
    assert third["action"] == "give-up"
    assert len(spawner.calls) == 1


def test_watchdog_uses_persisted_flow_args(tmp_path: Path, monkeypatch) -> None:
    """flow 停了以后，看门狗要按原命令行复活它，而不是丢掉 --range 之类的口径。"""
    project = _make_project(tmp_path, ["001-flow", "002-flow"])
    _author_blocked(project, monkeypatch)
    C.write_json(F.args_path(project), {
        "parent": str(project),
        "command": "resume",
        "options": ["--range", "1-2", "--auto-submit", "--submit-mode", "drain"],
        "argv": ["resume", "--parent", str(project)],
        "updated_at": C.now_iso(),
    })
    args = _watchdog_args("--parent", str(project), "--execute", "--confirm", "WATCHDOG")
    spawner = _Spawner()

    W.check_once(project, args, spawner=spawner, alive=_alive)

    _parent, options, extra = spawner.calls[0]
    assert "--range" in options and "1-2" in options
    assert "--auto-submit" in options
    assert extra is None


def test_watchdog_reports_stalled_flow_without_killing_by_default(tmp_path: Path,
                                                                monkeypatch) -> None:
    project = _make_project(tmp_path, ["001-flow"])
    _author_blocked(project, monkeypatch)
    C.write_json(F.lock_path(project), {"pid": 1111, "label": "gsb-flow",
                                        "started_at": C.now_iso()})
    monkeypatch.setattr(W, "last_activity_ts", lambda parent: time.time() - 7200)
    args = _watchdog_args("--parent", str(project), "--execute", "--confirm", "WATCHDOG")
    spawner = _Spawner()

    result = W.check_once(project, args, spawner=spawner, alive=_alive)

    assert result["action"] == "flow-stalled"
    assert not spawner.calls


class _WatchdogSpawner:
    """假的"挂常驻看门狗"：只记账。"""

    def __init__(self, ok: bool = True) -> None:
        self.calls: list[dict] = []
        self.ok = ok

    def __call__(self, parent: Path, *, interval=600, max_hours=72.0,
                 range_text="", extra=None):
        self.calls.append({"parent": parent, "interval": interval,
                           "max_hours": max_hours, "range_text": range_text})
        if not self.ok:
            return {"ok": False}
        return {"ok": True, "pid": 7777, "command": "gsb_watchdog.py run --loop ...",
                "log": str(parent / "runs" / "flow" / "watchdog-stdout.log")}


def test_flow_auto_arms_watchdog_on_start(tmp_path: Path) -> None:
    """2026-10-02：跑 flow 就自动带看门狗，不再靠作者记得手动挂。"""
    project = _make_project(tmp_path, ["001-flow", "002-flow"])
    args = _args("run", "--parent", str(project), "--range", "1-2", "--execute",
                 "--confirm", "FLOW")
    spawner = _WatchdogSpawner()

    result = F.ensure_auto_watchdog(project, args, spawner=spawner, alive=_alive)

    assert result["started"] is True and result["pid"] == 7777
    assert spawner.calls[0]["range_text"] == "1-2"
    assert spawner.calls[0]["interval"] == 600
    # 默认守得比 flow 的 --max-hours 更久，免得整批还没交付看门狗先收工
    assert spawner.calls[0]["max_hours"] >= 72
    journal = (project / "runs" / "flow" / "journal.jsonl").read_text("utf-8")
    assert '"action": "auto-start"' in journal


def test_flow_auto_watchdog_can_be_disabled(tmp_path: Path) -> None:
    project = _make_project(tmp_path, ["001-flow"])
    args = _args("run", "--parent", str(project), "--execute", "--no-auto-watchdog",
                 "--confirm", "FLOW")
    spawner = _WatchdogSpawner()

    result = F.ensure_auto_watchdog(project, args, spawner=spawner, alive=_alive)

    assert result["started"] is False
    assert "no-auto-watchdog" in result["reason"]
    assert not spawner.calls


def test_auto_watchdog_not_duplicated(tmp_path: Path) -> None:
    """已经有一个活着的看门狗时不再挂第二个（看门狗复活 flow 后就是这条路）。"""
    project = _make_project(tmp_path, ["001-flow"])
    C.write_json(W.watchdog_lock_path(project), {"pid": 1111, "label": "gsb-watchdog",
                                                "started_at": C.now_iso()})
    args = _args("run", "--parent", str(project), "--execute", "--confirm", "FLOW")
    spawner = _WatchdogSpawner()

    result = F.ensure_auto_watchdog(project, args, spawner=spawner, alive=_alive)

    assert result["started"] is False and "已有看门狗" in result["reason"]
    assert not spawner.calls


def test_auto_watchdog_respects_pause_sentinel(tmp_path: Path) -> None:
    project = _make_project(tmp_path, ["001-flow"])
    W.pause_path(project).parent.mkdir(parents=True, exist_ok=True)
    W.pause_path(project).write_text("paused\n", encoding="utf-8")
    args = _args("run", "--parent", str(project), "--execute", "--confirm", "FLOW")
    spawner = _WatchdogSpawner()

    result = F.ensure_auto_watchdog(project, args, spawner=spawner, alive=_alive)

    assert result["started"] is False and "watchdog.pause" in result["reason"]
    assert not spawner.calls


def test_watchdog_paused_does_not_revive(tmp_path: Path, monkeypatch) -> None:
    project = _make_project(tmp_path, ["001-flow"])
    _author_blocked(project, monkeypatch)
    W.pause_path(project).parent.mkdir(parents=True, exist_ok=True)
    W.pause_path(project).write_text("paused\n", encoding="utf-8")
    args = _watchdog_args("--parent", str(project), "--execute", "--confirm", "WATCHDOG")
    spawner = _Spawner()

    result = W.check_once(project, args, spawner=spawner, alive=_alive)

    assert result["action"] == "paused"
    assert not spawner.calls
