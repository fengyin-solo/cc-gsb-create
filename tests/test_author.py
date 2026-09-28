"""自动验收草稿的离线自测。"""

from __future__ import annotations

import json
import sys
from pathlib import Path

SKILL = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(SKILL / "scripts"))

import gsb_author as A  # noqa: E402
import gsb_common as C  # noqa: E402


def _project(tmp_path: Path, monkeypatch) -> tuple[Path, dict]:
    import openpyxl

    parent = tmp_path / "parent"
    parent.mkdir()
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = C.WORKBOOK_SHEET
    ws.append(["子文件夹名称", "任务类型", "编号", "提示词", "提示词类型",
               "状态", "备注", "更新时间"])
    ws.append(["001-author", "功能迭代", 1, "实现一个很小的功能",
               "主提示词", "已生成", "", ""])
    wb.save(parent / C.WORKBOOK_NAME)
    task_dir = parent / "001-author"
    (task_dir / "verify").mkdir(parents=True)
    task = {"子文件夹名称": "001-author", "任务类型": "功能迭代", "编号": 1,
            "提示词": "实现一个很小的功能"}
    monkeypatch.setattr(A, "_context", lambda parent_, task_: "{}")
    return parent, task


def test_author_generates_reason_and_integrity_drafts(tmp_path: Path, monkeypatch) -> None:
    parent, task = _project(tmp_path, monkeypatch)
    calls = []

    def fake_model(prompt, **kwargs):
        calls.append(prompt)
        if "GSB 验收作者" in prompt:
            return {"ok": True, "text": json.dumps({
                "结论": "A 更好",
                "理由": "A 完成了需求，B 没有完成，整体上 A 更好。",
                "依据": ["A.diff"],
            }, ensure_ascii=False)}
        return {"ok": True, "text": json.dumps({
            "A": {"打分": 4, "描述": "A 完成了需求，但还有一处边界未处理。",
                  "依据": ["A.diff"]},
            "B": {"打分": 2, "描述": "B 没有形成可用结果，无法完成主要流程。",
                  "依据": ["B.diff"]},
        }, ensure_ascii=False)}

    monkeypatch.setattr(C, "call_model", fake_model)

    result = A._author_one(parent, task)

    assert result["reason"] == "已生成"
    assert result["integrity"] == "已生成"
    assert len(calls) == 2
    assert C.read_json(parent / "001-author/verify/round-1.reason.json", {})["结论"] == "A 更好"
    assert C.read_json(parent / "001-author/verify/round-1.integrity.json", {})["B"]["打分"] == 2


def test_author_does_not_overwrite_existing_reason(tmp_path: Path, monkeypatch) -> None:
    parent, task = _project(tmp_path, monkeypatch)
    path = parent / "001-author/verify/round-1.reason.json"
    C.write_json(path, {"结论": "Same", "理由": "原稿"})

    def fake_model(prompt, **kwargs):
        assert "GSB 验收作者" not in prompt
        return {"ok": True, "text": json.dumps({
            "A": {"打分": 4, "描述": "A 交付完整。", "依据": ["A.diff"]},
            "B": {"打分": 4, "描述": "B 交付完整。", "依据": ["B.diff"]},
        }, ensure_ascii=False)}

    monkeypatch.setattr(C, "call_model", fake_model)
    result = A._author_one(parent, task)

    assert result["reason"] == "已有"
    assert C.read_json(path, {})["结论"] == "Same"
    assert (parent / "001-author/verify/round-1.integrity.json").exists()
