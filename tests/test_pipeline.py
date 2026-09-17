"""cc-gsb-create 的离线自测：不碰 docker、不碰网络、不动真实数据。"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import pytest

SKILL = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(SKILL / "scripts"))

import gsb_common as C  # noqa: E402
import gsb_recorder as REC  # noqa: E402
import gsb_reason as R  # noqa: E402
import gsb_result as RES  # noqa: E402
import gsb_runner as RUN  # noqa: E402
import gsb_submit as SUB  # noqa: E402


def test_parse_range() -> None:
    assert C.parse_range("1-3,7") == [1, 2, 3, 7]
    assert C.parse_range("5") == [5]
    assert C.parse_range("1-3，5~6") == [1, 2, 3, 5, 6]


def test_code_understanding_is_skipped() -> None:
    assert C.is_skipped({"任务类型": "代码理解"})
    assert not C.is_skipped({"任务类型": "功能迭代"})


GOOD_REASON = (
    "A 更好。A 这次把收藏总览接在侧栏底部，改动集中在 Sidebar.tsx 与 design.ts，"
    "跑 npm run build 通过，页面刷新后看板仍然保留勾选结果；不足是空态下只显示一行灰字，"
    "没有引导。B 也实现了看板，但把状态写进了 ArtCanvas.tsx，同一个组件里既画图又管列表，"
    "切换分类时旧数据没有清掉，录屏里能看到上一组条目残留，虽然主流程还能走完。"
    "之所以选 A，是同样完成需求的前提下 A 的改动范围更小，也没有把画布逻辑和列表状态搅在一起，"
    "出问题的面更窄，后续修起来也更容易。"
    "另外 A 在收尾时补跑了前端构建，B 全程只读了文件没有跑过任何校验，"
    "所以两边虽然都能打开页面，A 的完成度更让人放心。"
)


def test_good_reason_passes() -> None:
    assert R.check_one(GOOD_REASON, "A 更好") == []


def test_reason_blocks_symbols_and_template_words() -> None:
    bad = GOOD_REASON.replace("A 更好。", "首先，A 更好。").replace("不足是", "不足是“")
    problems = R.check_one(bad, "A 更好")
    assert any("模板词" in p for p in problems)
    assert any("禁用符号" in p for p in problems)


def test_reason_requires_evidence_and_length() -> None:
    problems = R.check_one("A 更好，B 也不错，两边差不多，我觉得 A 稍微稳一点。", "A 更好")
    assert any("汉字" in p for p in problems)
    assert any("具体文件名" in p for p in problems)


def test_cross_record_dedup_flags_shared_opening() -> None:
    items = [
        {"folder": "a", "理由": GOOD_REASON},
        {"folder": "b", "理由": GOOD_REASON.replace("A 更好", "B 更好")},
    ]
    problems = R.cross_record_problems(items)
    assert problems


def test_probe_and_concat_720p(tmp_path: Path) -> None:
    ffmpeg = C.ffmpeg_path()
    source = tmp_path / "raw.mov"
    subprocess.run([
        ffmpeg, "-y", "-f", "lavfi", "-i", "testsrc=size=640x360:rate=15:duration=2",
        "-c:v", "libx264", "-pix_fmt", "yuv420p", str(source),
    ], capture_output=True, check=True)
    normalized = tmp_path / "norm.mp4"
    info = REC.normalize(source, normalized)
    assert (info["width"], info["height"]) == (1280, 720)
    joined = tmp_path / "joined.mp4"
    final = REC.concat([normalized, normalized], joined)
    assert (final["width"], final["height"]) == (1280, 720)
    assert 3.5 <= final["duration"] <= 4.5


def _build_fake_parent(tmp_path: Path) -> Path:
    import openpyxl

    parent = tmp_path / "parent"
    folder = "99000031-codegen-1"
    task_dir = parent / folder
    for sub in ("verify", "traces/A", "traces/B", "records/A", "records/B"):
        (task_dir / sub).mkdir(parents=True, exist_ok=True)
    for side in ("A", "B"):
        (task_dir / f"traces/{side}/round-1.jsonl").write_text("{}\n", encoding="utf-8")
        (task_dir / f"records/{side}/recording.mp4").write_bytes(b"0")

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = C.WORKBOOK_SHEET
    ws.append(["子文件夹名称", "任务类型", "编号", "提示词", "提示词类型", "状态", "备注", "更新时间"])
    ws.append([folder, "代码生成", 1, "给链接库加一个收藏总览看板", "主提示词", "已生成", "", ""])
    wb.save(parent / C.WORKBOOK_NAME)

    sha = "5f4b906a09711e5841a1fabdd79caf50887e06d6"
    C.write_json(parent / C.REPO_MANIFEST, {
        "owner": "fengyin-solo", "base_commit": sha, "branch_a": "A", "branch_b": "B",
        "tasks": [{"folder": folder, "repo": f"fengyin-solo/{folder}",
                   "repo_url": f"https://github.com/fengyin-solo/{folder}"}],
    })
    C.write_json(RES.profile_path(parent), {
        "语言/框架": "Vue 3 + Vite", "环境可复现等级": "有外部依赖，未容器化",
        "Harness": "Claude Code", "Harness 版本": "2.1.197", "操作系统": "MacOS/Linux",
        "任务难度": "困难",
    })
    C.write_json(task_dir / "verify/round-1.facts.json", {
        "编号": 1, "folder": folder,
        "A": {"session_id": "sid-a", "trace": str(task_dir / "traces/A/round-1.jsonl"),
              "permalink": f"https://github.com/fengyin-solo/{folder}/commit/{sha}"},
        "B": {"session_id": "sid-b", "trace": str(task_dir / "traces/B/round-1.jsonl"),
              "permalink": f"https://github.com/fengyin-solo/{folder}/commit/{sha}"},
    })
    C.write_json(task_dir / "verify/round-1.reason.json", {"结论": "A 更好", "理由": GOOD_REASON})
    return parent


def test_row_build_and_workbook_roundtrip(tmp_path: Path) -> None:
    parent = _build_fake_parent(tmp_path)
    task = C.select_tasks(parent, [1])[0]
    row = RES.row_for(parent, task)
    assert RES.validate_row(parent, row) == []
    RES.write_rows(parent, [row])
    rows = RES.load_rows(parent)
    assert len(rows) == 1
    assert rows[0]["任务类型"] == "代码生成"
    assert rows[0]["Harness 版本"] == "2.1.197"
    assert rows[0]["GSB 结论"] == "A 更好"


def test_row_validation_flags_missing_evidence(tmp_path: Path) -> None:
    parent = _build_fake_parent(tmp_path)
    task = C.select_tasks(parent, [1])[0]
    row = RES.row_for(parent, task)
    (parent / "99000031-codegen-1/traces/A/round-1.jsonl").unlink()
    problems = RES.validate_row(parent, row)
    assert any("A-轨迹文件不存在" in p for p in problems)


def test_wait_side_ignores_stale_exitcode(tmp_path: Path) -> None:
    """上一轮超时留下的 round-1.exitcode 不能被当成这一轮跑完的证据。"""
    parent = tmp_path / "parent"
    folder = "99000031-codegen-1"
    runs = parent / folder / "runs" / "A"
    runs.mkdir(parents=True)
    task = {"子文件夹名称": folder, "编号": 1, "提示词": "x", "任务类型": "代码生成"}
    marker = runs / "round-1.exitcode"
    marker.write_text("0", encoding="utf-8")
    old = time.time() - 3600
    os.utime(marker, (old, old))
    stale = RUN.wait_side(parent, task, "A", timeout=0, since=time.time())
    assert stale.get("exit_code") is None
    assert stale.get("timeout") is True
    fresh = RUN.wait_side(parent, task, "A", timeout=5, since=time.time() - 7200)
    assert fresh.get("exit_code") == 0


def test_stream_watcher_counts_progress_and_retries(tmp_path: Path) -> None:
    stream = tmp_path / "stream.jsonl"
    stream.write_text(
        '{"type":"system","subtype":"thinking_tokens"}\n'
        '{"type":"system","subtype":"api_retry","attempt":1}\n',
        encoding="utf-8",
    )
    watcher = RUN.StreamWatcher(stream)
    watcher.poll()
    assert watcher.retries == 1
    assert watcher.tool_uses == 0
    idle_before = watcher.last_progress
    # 追加一条工具调用后，判活时间要往前走，工具计数要加上
    import time as _time
    _time.sleep(0.05)
    with stream.open("a", encoding="utf-8") as handle:
        handle.write('{"type":"assistant","message":{"content":[{"type":"tool_use"}]}}\n')
    watcher.poll()
    assert watcher.tool_uses == 1
    assert watcher.last_progress > idle_before


def test_wait_side_reports_stall(tmp_path: Path) -> None:
    parent = tmp_path / "parent"
    folder = "99000031-codegen-1"
    (parent / folder / "runs" / "A").mkdir(parents=True)
    task = {"子文件夹名称": folder, "编号": 1, "提示词": "x", "任务类型": "代码生成"}
    # 阈值设 0 秒：一进循环就判卡住，不用真等
    out = RUN.wait_side(parent, task, "A", timeout=30, since=time.time(), stall_seconds=1)
    assert out.get("exit_code") is None
    assert out.get("stalled") is True
    assert "progress" in out


def test_trace_literal_prompt_reads_first_user_message(tmp_path: Path) -> None:
    trace = tmp_path / "round-1.jsonl"
    trace.write_text(
        '{"type":"queue-operation"}\n'
        '{"type":"user","message":{"role":"user","content":"逐字提示词"}}\n'
        '{"type":"user","message":{"role":"user","content":[{"type":"tool_result","content":"x"}]}}\n',
        encoding="utf-8",
    )
    assert RUN.trace_literal_prompt(trace) == "逐字提示词"
    assert RUN.trace_literal_prompt(tmp_path / "missing.jsonl") == ""


def test_normalize_remote_keeps_repo_names_ending_in_git_chars() -> None:
    # rstrip('.git') 会把这些名字截断，归一化必须按后缀剥
    assert C.normalize_remote("https://github.com/a/bit.git") == "https://github.com/a/bit"
    assert C.normalize_remote("https://github.com/a/tigit") == "https://github.com/a/tigit"
    assert C.normalize_remote("https://github.com/a/b/") == "https://github.com/a/b"
    assert C.normalize_remote("https://github.com/a/b.git") == "https://github.com/a/b"


def test_row_uses_task_meta_override(tmp_path: Path) -> None:
    parent = _build_fake_parent(tmp_path)
    C.write_json(parent / "99000031-codegen-1/verify/round-1.meta.json",
                 {"任务难度": "地狱", "语言/框架": "Vue 3 + Vite + Node"})
    task = C.select_tasks(parent, [1])[0]
    row = RES.row_for(parent, task)
    assert row["任务难度"] == "地狱"
    assert row["语言/框架"] == "Vue 3 + Vite + Node"
    # 没有覆盖的字段仍用父目录默认值
    assert row["Harness 版本"] == "2.1.197"


def _git(args: list[str], cwd: Path) -> str:
    return subprocess.run(["git", "-C", str(cwd), *args], capture_output=True,
                          text=True, check=True).stdout.strip()


def _make_pushable_parent(tmp_path: Path) -> tuple[Path, dict, Path, str]:
    bare = tmp_path / "repo.git"
    subprocess.run(["git", "init", "--bare", "-q", str(bare)], check=True)
    parent = tmp_path / "parent"
    folder = "99000031-codegen-1"
    ws = parent / folder / "workspaceA"
    ws.mkdir(parents=True)
    _git(["init", "-q"], ws)
    _git(["config", "user.email", "t@example.com"], ws)
    _git(["config", "user.name", "tester"], ws)
    (ws / "src").mkdir()
    (ws / "src" / "app.ts").write_text("export const a = 1\n", encoding="utf-8")
    _git(["add", "-A"], ws)
    _git(["commit", "-q", "-m", "base"], ws)
    base = _git(["rev-parse", "HEAD"], ws)
    _git(["remote", "add", "origin", str(bare)], ws)
    _git(["push", "-q", "origin", f"HEAD:A"], ws)
    C.write_json(parent / C.REPO_MANIFEST, {
        "owner": "fengyin-solo", "base_commit": base, "branch_a": "A", "branch_b": "B",
        "tasks": [{"folder": folder, "repo_url": f"https://github.com/fengyin-solo/{folder}"}],
    })
    (parent / folder / "runs" / "A").mkdir(parents=True)
    (parent / folder / "runs" / "A" / "session_id").write_text("sid-a", encoding="utf-8")
    return parent, {"子文件夹名称": folder, "编号": 1, "提示词": "x", "任务类型": "代码生成"}, ws, base


def test_push_excludes_build_artifacts_and_verifies_remote(tmp_path: Path) -> None:
    parent, task, ws, base = _make_pushable_parent(tmp_path)
    (ws / "src" / "app.ts").write_text("export const a = 2\n", encoding="utf-8")
    (ws / "dist").mkdir()
    (ws / "dist" / "bundle.js").write_text("bundled\n", encoding="utf-8")
    out = RUN.commit_and_push(parent, task, "A", execute=True)
    assert out["ok"], out
    assert out["excluded_artifacts"] == ["dist/bundle.js"]
    assert out["files"] == ["src/app.ts"]
    assert out["parent"] == base
    assert out["remote_sha"] == out["commit"]
    assert _git(["rev-parse", "HEAD"], ws) == out["commit"]


def test_push_reports_zero_change_as_invalid_round(tmp_path: Path) -> None:
    parent, task, ws, _ = _make_pushable_parent(tmp_path)
    out = RUN.commit_and_push(parent, task, "A", execute=True)
    assert not out["ok"]
    assert out["invalid_round"] == "no_changes"


# ---------------------------------------------------------------- GSB 提交组装

GSB_FIELDS = [
    {"field_key": "user_prompt", "label": "User Prompt", "is_required": True, "options": [], "max_length": 0},
    {"field_key": "question_type", "label": "任务类型", "is_required": True,
     "options": ["0-1代码生成", "feature迭代", "Bug修复", "代码理解", "代码重构", "工程化", "代码测试"], "max_length": 0},
    {"field_key": "difficulty", "label": "任务难度", "is_required": True, "options": ["困难", "地狱"], "max_length": 0},
    {"field_key": "languages", "label": "语言/框架", "is_required": True, "options": [], "max_length": 255},
    {"field_key": "harness", "label": "Harness", "is_required": True, "options": ["Claude Code", "Codex CLI"], "max_length": 0},
    {"field_key": "harness_version", "label": "Harness 版本", "is_required": True, "options": [], "max_length": 64},
    {"field_key": "os_platform", "label": "操作系统", "is_required": True,
     "options": ["MacOS/Linux", "Windows"], "max_length": 0},
    {"field_key": "repro_level", "label": "环境可复现等级", "is_required": True,
     "options": ["无外部依赖", "有外部依赖，未容器化", "已容器化，可一键起环境"], "max_length": 0},
    {"field_key": "env_snapshot", "label": "初始环境快照", "is_required": True, "options": [], "max_length": 512},
    {"field_key": "a_session_id", "label": "A-SessionID", "is_required": True, "options": [], "max_length": 128},
    {"field_key": "a_trace_file", "label": "A-轨迹文件", "is_required": True, "options": [], "max_length": 0},
    {"field_key": "a_artifact_snapshot", "label": "A-产物快照", "is_required": True, "options": [], "max_length": 512},
    {"field_key": "a_screencast", "label": "A-运行录屏", "is_required": True, "options": [], "max_length": 512},
    {"field_key": "b_session_id", "label": "B-SessionID", "is_required": True, "options": [], "max_length": 128},
    {"field_key": "b_trace_file", "label": "B-轨迹文件", "is_required": True, "options": [], "max_length": 0},
    {"field_key": "b_artifact_snapshot", "label": "B-产物快照", "is_required": True, "options": [], "max_length": 512},
    {"field_key": "b_screencast", "label": "B-运行录屏", "is_required": True, "options": [], "max_length": 512},
    {"field_key": "gsb_verdict", "label": "GSB 结论", "is_required": True,
     "options": ["A 更好", "Same", "B 更好"], "max_length": 0},
    {"field_key": "gsb_reason", "label": "GSB 理由", "is_required": True, "options": [], "max_length": 0},
    {"field_key": "remark", "label": "备注", "is_required": False, "options": [], "max_length": 0},
]


def _submit_row(tmp_path: Path, **override) -> dict:
    work = tmp_path / "ws"
    (work / "traces").mkdir(parents=True, exist_ok=True)
    (work / "records").mkdir(parents=True, exist_ok=True)
    (work / "traces" / "a.jsonl").write_text("{}\n", encoding="utf-8")
    (work / "traces" / "b.jsonl").write_text("{}\n", encoding="utf-8")
    (work / "records" / "a.mp4").write_bytes(b"\x00" * 8)
    (work / "records" / "b.mp4").write_bytes(b"\x00" * 8)
    sha = "a" * 40
    row = {
        "编号": 1, "子文件夹名称": "demo-1", "User Prompt": "给收藏页加分组视图。",
        "任务类型": "功能迭代", "任务难度": "困难", "语言/框架": "Vue 3 + Vite",
        "Harness": "Claude Code", "Harness 版本": "2.1.197", "操作系统": "MacOS/Linux",
        "环境可复现等级": "有外部依赖，未容器化",
        "初始环境快照": f"https://github.com/o/r/commit/{sha}",
        "A-SessionID": "sid-a", "A-轨迹文件": str(work / "traces" / "a.jsonl"),
        "A-产物快照": f"https://github.com/o/r/commit/{'b' * 40}",
        "A-运行录屏": str(work / "records" / "a.mp4"),
        "B-SessionID": "sid-b", "B-轨迹文件": str(work / "traces" / "b.jsonl"),
        "B-产物快照": f"https://github.com/o/r/commit/{'c' * 40}",
        "B-运行录屏": str(work / "records" / "b.mp4"),
        "GSB 结论": "A 更好", "GSB 理由": GOOD_REASON, "备注": "", "数据状态": "有效",
    }
    row.update(override)
    return row


def test_submit_payload_maps_task_type_and_uploads(tmp_path: Path) -> None:
    row = _submit_row(tmp_path)
    data, problems, uploads = SUB.build_payload(row, GSB_FIELDS)
    assert problems == [], problems
    # GSB 表单是小写 feature迭代，抄旧表单的 Feature迭代会被服务端 422 拦下
    assert data["question_type"] == "feature迭代"
    assert data["gsb_reason"] == GOOD_REASON
    assert data["os_platform"] == "MacOS/Linux"
    assert data["a_trace_file"] == [] and data["b_screencast"] == ""
    assert [u["field_key"] for u in uploads] == ["a_trace_file", "b_trace_file", "a_screencast", "b_screencast"]
    assert [u["kind"] for u in uploads] == ["attachment", "attachment", "video", "video"]


def test_submit_payload_blocks_bad_enum_and_short_reason(tmp_path: Path) -> None:
    row = _submit_row(tmp_path, 任务难度="简单", 操作系统="macOS", **{"GSB 理由": "A 更好。"})
    _, problems, _ = SUB.build_payload(row, GSB_FIELDS)
    assert any("任务难度 取值不在平台枚举里" in p for p in problems), problems
    assert any("操作系统 取值不在平台枚举里" in p for p in problems), problems
    assert any("GSB 理由去空白后不足" in p for p in problems), problems


def test_submit_payload_blocks_short_sha_and_same_sessions(tmp_path: Path) -> None:
    row = _submit_row(
        tmp_path,
        初始环境快照="https://github.com/o/r/commit/abc123",
        **{"A-SessionID": "sid-a", "B-SessionID": "sid-a",
           "B-产物快照": f"https://github.com/o/r/commit/{'b' * 40}"},
    )
    _, problems, _ = SUB.build_payload(row, GSB_FIELDS)
    assert any("初始环境快照 不是 40 位 SHA" in p for p in problems), problems
    assert any("SessionID 相同" in p for p in problems), problems
    assert any("产物快照是同一个 commit" in p for p in problems), problems


def test_submit_status_column_is_appended_and_updated(tmp_path: Path) -> None:
    parent = tmp_path / "parent"
    parent.mkdir()
    row = _submit_row(tmp_path)
    RES.write_rows(parent, [row])
    SUB.ensure_status_column(parent)
    SUB.set_status(parent, 1, "已提交 #3057（质检通过）")
    parent_dir, rows = parent, RES.load_rows(parent)

    import openpyxl
    header = [c.value for c in openpyxl.load_workbook(parent_dir / C.RESULT_NAME)[RES.C.RESULT_SHEET][1]]
    assert header[-1] == "提交状态"
    assert header[-3:] == ["数据状态", "更新时间", "提交状态"]
    SUB.set_status(parent, 1, "已提交 #3057（待返修）")
    assert RES.load_rows(parent)[0]["提交状态"] == "已提交 #3057（待返修）"
    assert rows[0]["数据状态"] == "有效"
    # 空单元格读出来是 None，不能被当成「已经提交过」
    SUB.set_status(parent, 1, "")
    refreshed = RES.load_rows(parent)[0]
    assert SUB.local_status(refreshed) == ""
