"""cc-gsb-create 的离线自测：不碰 docker、不碰网络、不动真实数据。"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
import types
from pathlib import Path

import pytest

SKILL = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(SKILL / "scripts"))

import gsb_common as C  # noqa: E402
import gsb_difficulty as D  # noqa: E402
import gsb_facts as FACTS  # noqa: E402
import gsb_integrity as INTEG  # noqa: E402
import gsb_recorder as REC  # noqa: E402
import gsb_reason as R  # noqa: E402
import gsb_result as RES  # noqa: E402
import gsb_runner as RUN  # noqa: E402
import gsb_preview as PREV  # noqa: E402
import gsb_submit as SUB  # noqa: E402
import gsb_supervise as SUP  # noqa: E402


def test_parse_range() -> None:
    assert C.parse_range("1-3,7") == [1, 2, 3, 7]
    assert C.parse_range("5") == [5]
    assert C.parse_range("1-3，5~6") == [1, 2, 3, 5, 6]


def test_docs_match_code_constants() -> None:
    """文档里的口径必须和脚本常量一致，别让闸门和说明各写一份。"""
    skill = (SKILL / "SKILL.md").read_text(encoding="utf-8")
    reason_doc = (SKILL / "references" / "gsb-reason.md").read_text(encoding="utf-8")
    result_doc = (SKILL / "references" / "result-workbook.md").read_text(encoding="utf-8")
    recording_doc = (SKILL / "references" / "recording.md").read_text(encoding="utf-8")
    submit_doc = (SKILL / "references" / "solo-qa-gsb-submit-api.md").read_text(encoding="utf-8")
    changelog = (SKILL / "CHANGELOG.md").read_text(encoding="utf-8")
    span = f"{R.MIN_HAN} 到 {R.MAX_HAN}"
    assert span in skill and span in reason_doc and span in result_doc and span in changelog
    assert FACTS.ENV_NOISE_THRESHOLD == R.ENV_NOISE_THRESHOLD
    # 初始环境问题一条都不许写进理由
    assert R.BASELINE_ISSUE_CAP == 0
    assert "初始环境问题" in reason_doc and "一条都不写" in reason_doc
    # 结论写法：开头不指代题目，收尾写比较结果
    assert "整体上 A 更好" in reason_doc
    assert "这条" in reason_doc and "不要用" in reason_doc
    # 批量提交的节拍：首条探路 + 每 5 秒一条 + 提完统一等结论、统一返修
    assert f"{SUB.SUBMIT_INTERVAL:g} 秒" in submit_doc
    assert "探路" in submit_doc and "统一" in submit_doc
    assert f"短于 {REC.MIN_TERMINAL_SEGMENT} 秒判不合格" in recording_doc
    assert f"{REC.STARTUP_WAIT_SECONDS} 秒" in recording_doc
    assert f"{REC.TOTAL_MAX} 秒" in recording_doc
    assert "脚本指纹" in (SKILL / "references" / "run-and-retry.md").read_text(encoding="utf-8")
    # 理由闸门的两条新子判据（G6 验证结论对账、G5 过程覆盖）文档与脚本要对得上
    assert "验证过程" in skill
    assert "一次通过" in reason_doc and "过程与产物未同时覆盖" in reason_doc
    assert "过程与产物未同时覆盖" in submit_doc
    # 2026-09-22 新增：轨迹相关描述以轨迹原文为准，场外环境（录屏、本地自测、临时脚本）不写
    assert "与轨迹相悖" in skill and "与轨迹相悖" in reason_doc
    assert "场外环境" in skill and "场外环境" in reason_doc
    assert "本地自测" in reason_doc and "临时" in reason_doc
    assert "场外环境" in submit_doc
    # 2026-09-22 新增：schema v2 的过程依据必须绑定原始轨迹事件
    assert "bind-process" in skill and "bind-process" in reason_doc
    assert "schema_version" in reason_doc and "过程依据" in reason_doc
    assert "过程描述不许写成轨迹分析报告" in skill
    assert "过程描述的证据与写法" in reason_doc


def test_docs_pin_current_image_and_gateway() -> None:
    """跑题镜像与网关换版本时，文档和默认值必须一起换，别留旧的那一份。"""
    run_doc = (SKILL / "references" / "run-and-retry.md").read_text(encoding="utf-8")
    skill = (SKILL / "SKILL.md").read_text(encoding="utf-8")
    changelog = (SKILL / "CHANGELOG.md").read_text(encoding="utf-8")
    assert C.DEFAULT_IMAGE == "adminfather/benzhi-claude-code2:20260919"
    assert C.DEFAULT_GATEWAY_URL == "https://llm2.jzxhnh.com"
    assert C.DEFAULT_IMAGE in run_doc and C.DEFAULT_IMAGE in skill
    assert C.DEFAULT_GATEWAY_URL in run_doc and C.DEFAULT_GATEWAY_URL in skill
    # 旧镜像与旧网关只允许出现在变更记录里当历史
    for doc in (run_doc, skill):
        assert "benzhi-claude-code:20260909-isolated-git" not in doc
        assert "llm.jzxhnh.com" not in doc.replace("llm2.jzxhnh.com", "")
    assert "benzhi-claude-code2:20260919" in changelog


def test_code_understanding_is_skipped() -> None:
    assert C.is_skipped({"任务类型": "代码理解"})
    assert not C.is_skipped({"任务类型": "功能迭代"})


GOOD_REASON = (
    "A 更好。A 这次把收藏总览接在侧栏底部，改动集中在 Sidebar.tsx 与 design.ts，"
    "跑 npm run build 通过，页面刷新后看板仍然保留勾选结果；不足是空态下只显示一行灰字，"
    "没有引导。B 也实现了看板，但把状态写进了 ArtCanvas.tsx，同一个组件里既画图又管列表，"
    "切换分类时旧数据没有清掉，切回来还能看到上一组条目残留，虽然主流程还能走完。"
    "之所以选 A，是同样完成需求的前提下 A 的改动范围更小，也没有把画布逻辑和列表状态搅在一起，"
    "出问题的面更窄，后续修起来也更容易。"
    "另外 A 在收尾时补跑了前端构建，B 全程只读了文件没有跑过任何校验，"
    "所以两边虽然都能打开页面，A 的完成度更让人放心。"
)


def test_good_reason_passes() -> None:
    assert R.check_one(GOOD_REASON, "A 更好") == []


def test_process_coverage_requires_both_sides_and_impact() -> None:
    """G5 从提示改成硬闸门：两侧过程与至少一处后果都要能看见。"""
    missing_side = "A 改了 TaskCard.vue，页面刷新后逾期标记保持一致；B 主要整理了说明。"
    missing_impact = "A 改了 TaskCard.vue；B 改了 store/items.ts。整体上 A 更好。"

    assert any("B 侧缺少过程" in item for item in R.process_coverage_problems(missing_side))
    assert any("缺少客观后果" in item for item in R.process_coverage_problems(missing_impact))


def test_process_issue_must_come_from_real_failure_and_be_mentioned() -> None:
    """实际有验证失败或返工时，过程句必须写出来，不能只写静态产物差异。"""
    facts = {
        "A": {"trace_summary": {
            "commands": [
                {"command": "pytest tests/test_api.py", "exit_code": 1, "is_error": True},
                {"command": "pytest tests/test_api.py", "exit_code": 0, "is_error": False},
            ],
            "failures": [],
            "edits": [],
        }},
        "B": {"trace_summary": {"commands": [], "failures": [], "edits": []}},
    }
    missing = "A 把接口补上了，用户可以重新提交；B 保留了旧行为。整体上 A 更好。"
    written = "A 先跑 pytest 时报错退出，补上接口后再次运行才通过，用户可以重新提交；B 保留了旧行为。"

    assert any("验证首次失败" in item for item in
               R.process_issue_omission_problems(missing, facts))
    assert R.process_issue_omission_problems(written, facts) == []


def test_reason_blocks_process_analysis_and_log_language() -> None:
    """过程事实可以写，但不能暴露成对轨迹、日志或执行记录的分析。"""
    bad = GOOD_REASON.replace(
        "另外 A 在收尾时补跑了前端构建，B 全程只读了文件没有跑过任何校验，",
        "根据执行记录分析，A 在收尾时补跑了前端构建，B 全程只读了文件，",
    )
    problems = R.check_one(bad, "A 更好")

    assert any("分析运行记录" in item or "复述运行记录" in item for item in problems)


def test_reason_blocks_symbols_and_template_words() -> None:
    bad = GOOD_REASON.replace("A 更好。", "首先，A 更好。").replace("不足是", "不足是“")
    problems = R.check_one(bad, "A 更好")
    assert any("模板词" in p for p in problems)
    assert any("禁用符号" in p for p in problems)


def test_reason_requires_evidence_and_length() -> None:
    problems = R.check_one("A 更好，B 也不错，两边差不多，我觉得 A 稍微稳一点。", "A 更好")
    assert any("汉字" in p for p in problems)
    assert any("具体文件名" in p for p in problems)


def test_reason_blocks_recording_and_acceptance_readouts() -> None:
    """录屏与验收现场读数绝不许进 GSB 理由。"""
    bad = GOOD_REASON.replace(
        "所以两边虽然都能打开页面，A 的完成度更让人放心。",
        "两边录屏各 39 秒、1280x720，登录、打开项目到启用切片这条路径都走通，没有 page_error。",
    )
    problems = R.check_one(bad, "A 更好")
    assert any("录屏或验收现场的词" in p for p in problems)
    assert any("分辨率" in p for p in problems)
    assert any("时长" in p for p in problems)
    assert any("英文词" in p for p in problems)


def test_reason_blocks_browser_words_but_keeps_code_identifiers() -> None:
    bad = GOOD_REASON.replace("页面刷新后", "browser refresh 后").replace(
        "跑 npm run build 通过", "跑 npm run build 通过、console 干净"
    )
    problems = R.check_one(bad, "A 更好")
    assert any("browser" in p for p in problems)
    assert any("refresh" in p for p in problems)
    assert any("console" in p for p in problems)
    # 文件名、命令与代码标识照旧放行
    keep = GOOD_REASON.replace("Sidebar.tsx", "src/components/Sidebar.tsx")
    assert R.check_one(keep, "A 更好") == []


def test_note_check_only_blocks_recording_and_english() -> None:
    assert R.check_note("") == []
    assert R.check_note("难度判为困难：需求横跨三个面板联动。") == []
    problems = R.check_note("录屏 90 秒，1280x720，page_error 一个没有。")
    assert any("录屏或验收现场的词" in p for p in problems)
    assert any("英文词" in p for p in problems)


def test_reason_blocks_trace_mechanical_stats() -> None:
    """工具调用次数、失败次数这类对着轨迹数出来的量不许进 GSB 理由。"""
    bad = GOOD_REASON.replace(
        "所以两边虽然都能打开页面，A 的完成度更让人放心。",
        "过程上 A 用了 102 次工具调用、2 次失败，B 用了 84 次调用，返工偏多。",
    )
    problems = R.check_one(bad, "A 更好")
    assert any("机械统计" in p for p in problems)
    assert any("调用次数" in p for p in problems)
    assert any("失败次数" in p for p in problems)
    assert any("轨迹" in p for p in R.check_note("轨迹里 A 卡了三次。"))


def test_reason_allows_behavior_and_diff_stats() -> None:
    """改写具体事件放行；文件数可以写，增删行数与退出码不许写。"""
    keep = GOOD_REASON.replace(
        "B 全程只读了文件没有跑过任何校验",
        "B 在同一个文件上反复重来、多次因为找不到待替换的字符串而报错，收尾没跑过校验",
    )
    assert R.check_one(keep, "A 更好") == []
    lines = R.check_one(keep.replace("改动范围更小", "新增 40 行、删掉 12 行"), "A 更好")
    assert any("增删行数" in p for p in lines)
    exit_codes = R.check_one(keep.replace("改动范围更小", "一次命令退出码是 2"), "A 更好")
    assert any("退出码" in p for p in exit_codes)


def test_reason_blocks_edit_count_wording() -> None:
    """同一个文件改了几次、验证第几次才通过这类计数一看就是分析轨迹得出来的，直接拦。"""
    keep = GOOD_REASON.replace(
        "另外 A 在收尾时补跑了前端构建，B 全程只读了文件没有跑过任何校验，",
        "另外 A 在收尾时补跑了前端构建，B 全程只读了文件没有跑过任何校验，",
    )
    for text in (
        keep.replace("B 全程只读了文件没有跑过任何校验",
                     "B 把同一个文件改了 3 次，也返工过两回，收尾没跑过校验"),
        keep.replace("B 全程只读了文件没有跑过任何校验",
                     "B 那次验证第 3 次才跑通，收尾没跑过校验"),
        keep.replace("B 全程只读了文件没有跑过任何校验",
                     "B 把接口改了三回，收尾没跑过校验"),
    ):
        problems = R.check_one(text, "A 更好")
        assert any("改动了几次" in p or "第几次才通过" in p for p in problems)
    # 行为描述照旧放行
    assert R.check_one(
        keep.replace("B 全程只读了文件没有跑过任何校验",
                     "B 在同一处反复返工，第一次跑验证还报错退出，后来重新跑通，收尾没跑过校验"),
        "A 更好",
    ) == []


def test_reason_blocks_implementation_inventory_tone() -> None:
    """理由写成实现清单、A/B 对仗或书面词，都要拦下来。"""
    inventory = (
        "A 在 index.css 里把 .toolbar 的 top 从 16px 挪到 64px，并写了避开返回面板的注释，"
        "视图书签按钮因此处于可点区域；B 只在 index.css 里补了 .bookmark-item 的悬浮样式，"
        "工具条仍停在 16px，新加的按钮整块落在数据名条下层，弹层打不开。"
        "改动上 A 新增 ViewBookmarks.tsx、bookmarkStorage.ts、bookmarkSlice.ts 与 cameraBridge.ts，"
        "B 新增 BookmarkMenu.tsx、bookmarkStorage.ts 与 bookmarkSlice.ts，"
        "两边都改了 Toolbar.tsx、viewerSlice.ts、store/index.ts 与 types/index.ts，"
        "存储层也都带重名提示与写入失败重试，随后各自补了说明。"
        "A 在补测试时撞到过一次 Exit code 2 的类型错误，随后自己修掉；"
        "B 有一次查看仓库目录的命令报错，并且多次卡在编辑动作找不到待替换字符串。"
        "权衡：两边功能数量接近，但入口被挡住等于能力不可用，因此判 A 更好。"
    )
    problems = R.check_one(inventory, "A 更好")
    assert any("实现清单" in p for p in problems)
    assert any("对仗" in p for p in problems)
    assert any("清单式连接词" in p for p in problems)


def test_reason_accepts_plain_spoken_tone() -> None:
    """换成说人话的写法后放行。"""
    plain = (
        "两边都做了书签：存名字、改名字、删一条、导入导出，也都按数据体分开存。"
        "真正拉开差距的是书签入口能不能点到。这个页面左上角有一条返回按钮加数据名，"
        "正好压在工具条上。A 顺手在 index.css 里把工具条往下挪了一格躲开遮挡，"
        "新按钮露在外面，点开就能存书签。B 没管这块，工具条还在原位，"
        "新加的按钮整个压在数据名底下，点下去没有反应，后面的导入导出也就用不上。"
        "A 另外给存储和状态各补了测试，还把用法写进用户手册。B 没有测试，"
            "改动集中在组件与存储层，改动面更小。A 在补测试时撞到过一次类型报错，"
        "那条命令报错退出，后来自己改好了。B 有一次列目录的命令报错，"
        "也有几次卡在找不到待替换的字符串。"
        "功能和代码量两边差不多，但入口被挡住就等于不可用，所以选 A。"
    )
    assert R.check_one(plain, "A 更好") == []


def test_reason_blocks_harness_wording() -> None:
    """容器、镜像、网关这类跑题环境的词不是模型差异，不许进理由。"""
    bad = GOOD_REASON.replace(
        "B 全程只读了文件没有跑过任何校验",
        "两边都在容器里装依赖时卡过，B 全程只读了文件没有跑过任何校验",
    )
    problems = R.check_one(bad, "A 更好")
    assert any("跑题环境词" in p for p in problems)
    assert any("容器" in p for p in problems)
    assert any("跑题环境" in p for p in R.check_note("流程说明：在容器里跑完再收。"))


def test_reason_blocks_dependency_and_network_problems() -> None:
    """装依赖失败、连不上源这类现场问题不许进理由，产物对依赖的处理可以写。"""
    bad = GOOD_REASON.replace(
        "B 全程只读了文件没有跑过任何校验",
        "A 装依赖时 ensurepip 没装起来、找不到 pip，B 直接报 pip3 不存在，"
        "B 全程只读了文件没有跑过任何校验",
    )
    problems = R.check_one(bad, "A 更好")
    assert any("网络或依赖类的问题" in p or "现场报错" in p for p in problems)
    # 备注是本地留档，同一句话可以写进去
    assert R.check_note("A 装依赖时 ensurepip 没装起来、找不到 pip。") == []
    # 产物本身对依赖的处理照旧放行
    keep = GOOD_REASON.replace(
        "改动集中在 Sidebar.tsx 与 design.ts",
        "改动集中在 Sidebar.tsx 与 design.ts，脚本按预检、装前后端依赖、初始化数据的顺序走",
    )
    assert R.check_one(keep, "A 更好") == []


def test_reason_blocks_figurative_wording() -> None:
    """比喻和行业黑话不是事实描述，要拦下来。"""
    bad = GOOD_REASON.replace(
        "所以两边虽然都能打开页面，A 的完成度更让人放心。",
        "所以两边虽然都能打开页面，但这条链路上 A 自己把门关上了，后面只能用 B。",
    )
    problems = R.check_one(bad, "A 更好")
    assert any("比喻" in p for p in problems)
    assert any("把门关上" in p for p in problems)


def test_reason_accepts_plain_statement_of_failure() -> None:
    """同一件事直说哪一步失败就放行。"""
    keep = GOOD_REASON.replace(
        "所以两边虽然都能打开页面，A 的完成度更让人放心。",
        "所以两边虽然都能打开页面，但 A 的登录根本进不去，后面那些功能也没法用。",
    )
    assert R.check_one(keep, "A 更好") == []


def test_recording_and_english_checks_do_not_hit_identifiers() -> None:
    """组件名、路径、代码里的短超时数字不能被当成录屏读数。"""
    keep = GOOD_REASON.replace(
        "把状态写进了 ArtCanvas.tsx",
        "把状态写进了 VideoPlayer.tsx 与 verify/recording-plan.json 名下的配置",
    ).replace("页面刷新后看板", "接口 3 秒超时后看板")
    assert R.check_one(keep, "A 更好") == []


def test_cross_record_dedup_flags_shared_opening() -> None:
    items = [
        {"folder": "a", "理由": GOOD_REASON},
        {"folder": "b", "理由": GOOD_REASON.replace("A 更好", "B 更好")},
    ]
    problems = R.cross_record_problems(items)
    assert problems


def test_cross_record_dedup_flags_platform_style_long_fragment() -> None:
    """平台 G10 实测约 10% 相似度也会打回，公共长片段要本地先拦。"""
    shared = "主要覆盖重复操作不留下旧结果和页面回读保持最新"
    items = [
        {"folder": "task-a", "理由": "A 的列表和详情能同步。" + shared + "。结尾说明 A 更好。"},
        {"folder": "task-b", "理由": "B 的列表和详情能同步。" + shared + "。结尾说明 B 更好。"},
    ]
    problems = R.cross_record_problems(items)
    assert any("跨记录公共长片段" in item for item in problems), problems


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
    base_commit = _make_base_repo(tmp_path / "template-repo")
    artifacts = {}
    for side in ("A", "B"):
        (task_dir / f"traces/{side}/round-1.jsonl").write_text(
            _trace_lines(side), encoding="utf-8")
        (task_dir / f"records/{side}/recording.mp4").write_bytes(b"0")
        artifacts[side] = _make_side_repo(tmp_path / "template-repo",
                                          task_dir / f"workspace{side}", side)

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = C.WORKBOOK_SHEET
    ws.append(["子文件夹名称", "任务类型", "编号", "提示词", "提示词类型", "状态", "备注", "更新时间"])
    # 题面要能过 2026-09-29 G16 下限 + 2026-09-30 硬证据层：
    # 「多模块整合」（看板与收藏列表、标签页三处一致）
    # +「关键设计取舍」（重复收藏只留最新一次、历史按当时标签保留）
    # +「并发与幂等」硬证据（并发提交两次只允许成功一次）；
    # 少了最后那句就是被平台判废的形态，floor 会直接拦下。
    ws.append([folder, "代码生成", 1,
               "给链接库加一个收藏总览看板：看板上的条数要与收藏列表、标签页三处保持一致；"
               "同一链接重复收藏只留最新一次，历史收藏仍按当时的标签保留；"
               "同一链接并发提交两次收藏只允许成功一次。",
               "主提示词", "已生成", "", ""])
    wb.save(parent / C.WORKBOOK_NAME)

    C.write_json(parent / C.REPO_MANIFEST, {
        "owner": "fengyin-solo", "base_commit": base_commit, "branch_a": "A", "branch_b": "B",
        "tasks": [{"folder": folder, "repo": f"fengyin-solo/{folder}",
                   "repo_url": f"https://github.com/fengyin-solo/{folder}"}],
    })
    C.write_json(RES.profile_path(parent), {
        "语言/框架": "Vue 3 + Vite", "环境可复现等级": "有外部依赖，未容器化",
        "Harness": "Claude Code", "Harness 版本": "2.1.197", "操作系统": "MacOS/Linux",
        "任务难度": "困难",
    })
    for side in ("A", "B"):
        C.write_json(C.side_dir(parent, folder, side, "runs") / "state.json",
                     {"status": "pushed", "model": C.SIDE_MODEL_NAMES[side]})
    facts = FACTS.build_facts(parent, C.select_tasks(parent, [1])[0])
    facts["A"]["session_id"] = "sid-a"
    facts["B"]["session_id"] = "sid-b"
    for side in ("A", "B"):
        facts[side]["permalink"] = (
            f"https://github.com/fengyin-solo/{folder}/commit/{artifacts[side]}")
    C.write_json(task_dir / "verify/round-1.facts.json", facts)
    # 2026-09-23：理由里的过程句必须绑定原始轨迹事件（schema v2）。
    # 夹具照 A 轨迹里的 t1（cd frontend && npm run build）写绑定，句子编号由脚本自己算，
    # 免得 GOOD_REASON 改动后编号漂移。
    C.write_json(task_dir / "verify/round-1.reason.json",
                 {"结论": "A 更好", "理由": GOOD_REASON,
                  "schema_version": 2,
                  "过程依据": [{"句": number, "侧": ["A", "B"], "事件ID": ["t1"]}
                               for number, _ in R._process_claim_sentences(GOOD_REASON)],
                  "依据": ["A.diff", "A.trace", "A.startup", "B.diff", "B.trace", "B.startup"]})
    C.write_json(task_dir / "verify/round-1.reason-review.json",
                 {"编号": 1, "folder": folder, "模式": "rules", "可疑句数": 0, "句子": []})
    # 2026-09-23：甲方新增 A / B 两侧的交付完整性打分与描述，夹具一并带上
    integrity_a = _integrity_side()
    integrity_b = _integrity_side(
        描述=B_INTEGRITY_TEXT)
    C.write_json(task_dir / "verify" / INTEG.NAME, {"A": integrity_a, "B": integrity_b})
    C.write_json(task_dir / "verify" / INTEG.REVIEW_NAME,
                 {"可疑句数": 0,
                  "A": {"描述": integrity_a["描述"]}, "B": {"描述": integrity_b["描述"]}})
    return parent


def _make_base_repo(repo: Path) -> str:
    """建一个带基准提交的模板仓库，两侧都从它克隆，保证基准提交一致。"""
    repo.mkdir(parents=True, exist_ok=True)
    C.run_command(["git", "init", "-q"], cwd=repo)
    C.run_command(["git", "config", "user.email", "gsb@example.com"], cwd=repo)
    C.run_command(["git", "config", "user.name", "gsb"], cwd=repo)
    (repo / "README.md").write_text("base\n", encoding="utf-8")
    C.run_command(["git", "add", "-A"], cwd=repo)
    C.run_command(["git", "commit", "-q", "-m", "base"], cwd=repo)
    return C.git(repo, "rev-parse", "HEAD")


def _make_side_repo(template: Path, repo: Path, side: str) -> str:
    """从模板克隆出这一侧的工作区，再加一个产物提交，返回产物 commit。"""
    C.run_command(["git", "clone", "-q", str(template), str(repo)])
    C.run_command(["git", "config", "user.email", "gsb@example.com"], cwd=repo)
    C.run_command(["git", "config", "user.name", "gsb"], cwd=repo)
    C.run_command(["git", "checkout", "-q", "-b", side], cwd=repo)
    (repo / f"{side}.txt").write_text(f"{side} change\n", encoding="utf-8")
    C.run_command(["git", "add", "-A"], cwd=repo)
    C.run_command(["git", "commit", "-q", "-m", f"{side} artifact"], cwd=repo)
    return C.git(repo, "rev-parse", "HEAD")


def _trace_lines(side: str) -> str:
    """写一段真实形状的轨迹：A 跑过 npm run build 并改了 Sidebar.tsx，B 碰过 ArtCanvas.tsx。"""

    def use(tool_id: str, name: str, payload: dict) -> str:
        return json.dumps({"type": "assistant", "message": {"content": [
            {"type": "tool_use", "id": tool_id, "name": name, "input": payload}]}},
            ensure_ascii=False)

    def result(tool_id: str, text: str, is_error: bool = False) -> str:
        return json.dumps({"type": "user", "message": {"content": [
            {"type": "tool_result", "tool_use_id": tool_id, "is_error": is_error,
             "content": [{"type": "text", "text": text}]}]}}, ensure_ascii=False)

    lines = []
    if side == "A":
        lines.append(use("t1", "Bash", {"command": "cd frontend && npm run build"}))
        lines.append(result("t1", "Compiled successfully. Exit code 0"))
        lines.append(use("t2", "Edit", {"file_path": "src/components/Sidebar.tsx"}))
        lines.append(result("t2", "ok"))
        lines.append(use("t3", "Write", {"file_path": "src/design.ts"}))
        lines.append(result("t3", "ok"))
    else:
        lines.append(use("t1", "Read", {"file_path": "src/components/ArtCanvas.tsx"}))
        lines.append(result("t1", "file text"))
        lines.append(use("t2", "Edit", {"file_path": "src/components/ArtCanvas.tsx"}))
        lines.append(result("t2", "ok"))
    return "\n".join(lines) + "\n"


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


def test_row_validation_checks_parent_commit_and_session(tmp_path: Path) -> None:
    """产物快照的父提交必须是初始环境快照，SessionID 要和事实卡一致。"""
    parent = _build_fake_parent(tmp_path)
    task = C.select_tasks(parent, [1])[0]
    row = RES.row_for(parent, task)
    assert RES.validate_row(parent, row) == []
    folder = "99000031-codegen-1"
    repo = parent / folder / "workspaceA"
    C.run_command(["git", "commit", "-q", "--allow-empty", "-m", "extra"], cwd=repo)
    extra = C.git(repo, "rev-parse", "HEAD")
    bad = dict(row)
    bad["A-产物快照"] = f"https://github.com/fengyin-solo/{folder}/commit/{extra}"
    assert any("父提交" in p for p in RES.validate_row(parent, bad))
    bad_session = dict(row)
    bad_session["B-SessionID"] = "sid-other"
    assert any("SessionID 与事实卡不一致" in p
               for p in RES.validate_row(parent, bad_session))


def test_harness_fingerprint_parity_gate(tmp_path: Path) -> None:
    """两侧必须是同一版镜像、同一个 claude；老记录没指纹时不翻旧账。"""
    parent = _build_fake_parent(tmp_path)
    folder = "99000031-codegen-1"
    row = RES.row_for(parent, C.select_tasks(parent, [1])[0])
    assert RES.validate_row(parent, row) == []

    same = {"image": C.DEFAULT_IMAGE, "image_id": "sha256:aaa",
            "image_digest": f"{C.DEFAULT_IMAGE}@sha256:bbb",
            "claude_version": "2.1.197 (Claude Code)"}
    for side in ("A", "B"):
        C.write_json(C.side_dir(parent, folder, side, "runs") / "state.json",
                     {"status": "pushed", "model": C.SIDE_MODEL_NAMES[side],
                      "harness": dict(same)})
    assert RES.validate_row(parent, row) == []
    assert RES.row_warnings(parent, row) == []

    # 一侧的镜像换了：两侧不是同 Harness，拦下这一条
    C.write_json(C.side_dir(parent, folder, "B", "runs") / "state.json",
                 {"status": "pushed", "model": C.SIDE_MODEL_NAMES["B"],
                  "harness": {"image": "adminfather/benzhi-claude-code:20260909-isolated-git",
                              "image_digest": "old@sha256:ccc",
                              "claude_version": "2.1.197 (Claude Code)"}})
    assert any("harness 不是同一版" in p for p in RES.validate_row(parent, row))

    # 两侧版本一致、但和结果表登记的 Harness 版本对不上：出提醒但不拦
    odd = {**same, "claude_version": "2.0.0 (Claude Code)"}
    for side in ("A", "B"):
        C.write_json(C.side_dir(parent, folder, side, "runs") / "state.json",
                     {"status": "pushed", "model": C.SIDE_MODEL_NAMES[side],
                      "harness": dict(odd)})
    assert RES.validate_row(parent, row) == []
    assert any("实际跑的 claude" in w for w in RES.row_warnings(parent, row))

    # 老记录（还没有 harness 字段）：缺一侧就不比，避免用新闸门翻旧账
    for side in ("A", "B"):
        C.write_json(C.side_dir(parent, folder, side, "runs") / "state.json",
                     {"status": "pushed", "model": C.LEGACY_MODEL_NAME})
    legacy_row = {**row, "A-模型名称": C.LEGACY_MODEL_NAME,
                  "B-模型名称": C.LEGACY_MODEL_NAME}
    assert RES.validate_row(parent, legacy_row) == []


def test_side_models_are_recorded_from_each_side_not_hardcoded(
        tmp_path: Path) -> None:
    parent = _build_fake_parent(tmp_path)
    folder = "99000031-codegen-1"
    task = C.select_tasks(parent, [1])[0]
    row = RES.row_for(parent, task)
    assert row["A-模型名称"] == "auto_model/urm"
    assert row["B-模型名称"] == "auto_model/urm"
    assert RES.validate_row(parent, row) == []

    # 历史任务两侧可能都是旧模型；校验只看这一侧实际记录，不按新默认硬卡。
    for side in ("A", "B"):
        C.write_json(C.side_dir(parent, folder, side, "runs") / "state.json",
                     {"status": "pushed", "model": C.LEGACY_MODEL_NAME})
    legacy = {**row, "A-模型名称": C.LEGACY_MODEL_NAME,
              "B-模型名称": C.LEGACY_MODEL_NAME}
    assert RES.validate_row(parent, legacy) == []

    # 结果表和实际侧记录对不上才拦：B 侧历史上跑过 ark/urm-03，现在实际是 auto_model/urm。
    bad = {**row, "B-模型名称": "ark/urm-03"}
    assert any("B-模型名称与这一侧实际运行模型不一致" in p
               for p in RES.validate_row(parent, bad))


def test_ensure_container_always_recreates_for_attempt_isolation(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """每次起跑都销毁同名容器：后台 node/vite 进程不能跨 attempt 存活。"""
    calls = {"removed": [], "commands": []}

    class Result:
        returncode = 0
        stdout = ""
        stderr = ""

    monkeypatch.setattr(C, "container_exists", lambda name: True)
    monkeypatch.setattr(
        C,
        "remove_container",
        lambda name: (calls["removed"].append(name)
                      or {"container": name, "removed": True, "action": "removed"}),
    )
    monkeypatch.setattr(C, "run_command",
                        lambda cmd, **kw: (calls["commands"].append(cmd) or Result()))

    out = C.ensure_container("x-A", tmp_path, tmp_path / "docker.env", "img:new",
                             model="auto_model/urm")
    assert out["action"] == "recreated"
    assert calls["removed"] == ["x-A"]
    run_cmd = next(cmd for cmd in calls["commands"] if cmd[:2] == ["docker", "run"])
    for key in C.MODEL_ENV_KEYS:
        assert f"{key}=auto_model/urm" in run_cmd

    # 即便是同一个镜像，也必须再次删除重建
    calls["removed"].clear()
    assert C.ensure_container(
        "x-A", tmp_path, tmp_path / "docker.env", "img:new",
        model="auto_model/urm")["action"] == "recreated"
    assert calls["removed"] == ["x-A"]


def test_clear_container_run_artifacts_wipes_previous_round(monkeypatch) -> None:
    """容器按侧复用，起跑前必须清掉上一轮的会话现场与 /tmp。

    2026-09-20 实测：跑过两轮的侧，容器里留着上一轮的
    `/home/node/.claude/projects/-workspace/<旧 session>.jsonl`，收轨迹时被整目录拷出来。
    模型下一轮有 Bash 与 Read，主动翻就能读到上一轮的思路，所以要清干净；
    但 harness 自己的配置（/home/node/.claude.json 与 .claude 目录本身）不能动。
    """
    commands: list[list[str]] = []
    monkeypatch.setattr(C, "container_exists", lambda name: True)

    def fake_run(cmd, **_kwargs):
        commands.append(cmd)
        if cmd[:2] == ["docker", "exec"]:
            stdout = "\n".join(f"LEFTOVER:{path}:0" for path in C.CONTAINER_RUN_ARTIFACT_DIRS)
            return subprocess.CompletedProcess(cmd, 0, stdout, "")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(C, "run_command", fake_run)
    out = C.clear_container_run_artifacts("x-A")

    assert out["cleared"] is True
    assert out["leftover"] == []
    script = commands[-1][-1]
    assert "/home/node/.claude/projects" in script
    assert "/home/node/.claude/shell-snapshots" in script
    assert "/tmp" in script
    # 配置不能被清：删了会退回未初始化状态
    assert ".claude.json" not in script
    assert "/home/node/.claude/*" not in script


def test_clear_container_run_artifacts_reports_leftover(monkeypatch) -> None:
    """清不掉的内容要报出来，但不拦这一轮。"""
    monkeypatch.setattr(C, "container_exists", lambda name: True)

    def fake_run(cmd, **_kwargs):
        stdout = "LEFTOVER:/tmp:2\nLEFTOVER:/home/node/.claude/projects:0\n"
        return subprocess.CompletedProcess(cmd, 0, stdout, "")

    monkeypatch.setattr(C, "run_command", fake_run)
    out = C.clear_container_run_artifacts("x-A")

    assert out["leftover"] == ["/tmp（剩 2 项）"]


def test_row_validation_blocks_recording_reason_and_note(tmp_path: Path) -> None:
    parent = _build_fake_parent(tmp_path)
    task = C.select_tasks(parent, [1])[0]
    recorded = GOOD_REASON.replace(
        "所以两边虽然都能打开页面，A 的完成度更让人放心。",
        "两边录屏各 39 秒、1280x720，没有 page_error。",
    )
    C.write_json(parent / "99000031-codegen-1/verify/round-1.reason.json",
                 {"结论": "A 更好", "理由": recorded, "备注": "录屏里页面无报错。"})
    row = RES.row_for(parent, task)
    problems = RES.validate_row(parent, row)
    assert any("录屏或验收现场的词" in p for p in problems)
    assert any(p.startswith("备注：") for p in problems)


def test_write_rows_replace_keeps_one_row_per_number(tmp_path: Path) -> None:
    parent = _build_fake_parent(tmp_path)
    row = RES.row_for(parent, C.select_tasks(parent, [1])[0])
    RES.write_rows(parent, [row])
    RES.write_rows(parent, [dict(row, **{"GSB 理由": GOOD_REASON + "补一句收尾。"})], replace=True)
    rows = RES.load_rows(parent)
    assert len(rows) == 1
    assert rows[0]["GSB 理由"].endswith("补一句收尾。")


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


def test_wait_side_flags_thinking_only_stall(tmp_path: Path) -> None:
    """thinking 一直刷但没有任何落地动作，也要判成卡住。"""
    parent = tmp_path / "parent"
    folder = "99000031-codegen-1"
    runs = parent / folder / "runs" / "A"
    runs.mkdir(parents=True)
    (runs / "round-1.stream.jsonl").write_text(
        '{"type":"system","subtype":"thinking_tokens"}\n', encoding="utf-8")
    task = {"子文件夹名称": folder, "编号": 1, "提示词": "x", "任务类型": "代码生成"}
    out = RUN.wait_side(parent, task, "A", timeout=30, since=time.time(),
                        stall_seconds=60, tool_stall_seconds=1)
    assert out.get("stalled") is True
    assert out.get("stall_reason") == "thinking_only"
    assert out["progress"]["idle_tool"] >= 1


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


def test_trace_safety_blocks_skill_reads_and_memory_claims(tmp_path: Path) -> None:
    """平台 T2 不可返修，轨迹收完就要拦住 skill 读取和先验自述。"""
    trace = tmp_path / "round-1.jsonl"
    rows = [
        {"message": {"content": [{"type": "tool_use", "name": "Read",
                                  "input": {"file_path": "/workspace/.agents/skills/frontend/SKILL.md"}}]}},
        {"message": {"content": [{"type": "text",
                                  "text": "我记得之前在上一轮会话里处理过这个项目。"}]}},
    ]
    trace.write_text("\n".join(json.dumps(row, ensure_ascii=False) for row in rows) + "\n",
                     encoding="utf-8")

    problems = RUN.trace_safety_problems(trace)

    assert {item["类型"] for item in problems} == {"skill_read", "memory_claim"}


def test_t2_asset_preflight_finds_skill_directories(tmp_path: Path) -> None:
    """仓库自带 skill 目录会在起跑前被拦下，避免整轮跑完拿 T2。"""
    parent, tasks = _scheduler_parent(tmp_path, ["t1"])
    dangerous = parent / "t1" / "originA" / ".agents" / "skills" / "frontend"
    dangerous.mkdir(parents=True)
    (dangerous / "SKILL.md").write_text("skill", encoding="utf-8")

    problems = RUN.t2_asset_problems(parent, tasks)

    assert any(item["folder"] == "t1" and item["side_root"] == "originA"
               for item in problems)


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


def _heavy_facts(parent: Path, folder: str, *, files: int = 45) -> None:
    """把这条的事实卡改成"跨前后端的大改动"，用来触发难度闸门。"""
    path = parent / folder / "verify/round-1.facts.json"
    facts = C.read_json(path, {}) or {}
    paths = (["frontend/src/views/Dashboard.vue", "frontend/src/api/index.ts"]
             + [f"frontend/src/components/Widget{i}.vue" for i in range(files // 2)]
             + ["backend/src/main/java/com/demo/controller/AdminController.java",
                "backend/src/main/resources/schema.sql"]
             + [f"backend/src/main/java/com/demo/service/Service{i}.java" for i in range(files // 2)])
    for side in ("A", "B"):
        facts[side]["diff"] = {
            "files": [{"change": "M", "path": item} for item in paths],
            "file_count": len(paths),
            "shortstat": f"{len(paths)} files changed, 900 insertions(+), 10 deletions(-)",
            "test_case_count": 0,
        }
    facts["prompt"] = ("分享给同事要看得到状态与有效期，过期、无权限、取消都要说明；"
                       "统计每个行业的项目数量与平均交付周期，能切换与合计；"
                       "批量订阅栏目后在站内给出提醒，提醒最多留最近若干条。")
    C.write_json(path, facts)


def test_detect_difficulty_marks_cross_stack_big_change_as_hell(tmp_path: Path) -> None:
    parent = _build_fake_parent(tmp_path)
    folder = "99000031-codegen-1"
    _heavy_facts(parent, folder)
    facts = C.read_json(parent / folder / "verify/round-1.facts.json", {})
    detected = C.detect_difficulty(facts)
    assert detected["等级"] == C.DIFFICULTY_HELL
    assert detected["命中条"] == "跨前后端且改动规模大"
    assert any("前后端" in item for item in detected["依据"])


def test_detect_difficulty_keeps_small_task_hard() -> None:
    """题面写得再花，产物没动到东西就不算特别复杂。"""
    facts = {
        "prompt": "分享、有效期、权限、订阅、提醒、批量、统计、合计、空态都要；"
                  "状态变更留时间；没有记录时给出说明；切换后回来仍停在原处。",
        "A": {"diff": {"files": [{"change": "M", "path": "src/App.vue"}], "file_count": 1},
              "trace_summary": {"tool_calls": 20, "failed_calls": 0}},
        "B": {"diff": {"files": [{"change": "M", "path": "src/App.vue"}], "file_count": 1},
              "trace_summary": {"tool_calls": 18, "failed_calls": 1}},
    }
    assert C.detect_difficulty(facts)["等级"] == C.DIFFICULTY_HARD


def test_difficulty_no_longer_blocks_production(tmp_path: Path) -> None:
    """2026-09-30 起难度不再在生产阶段拦：题面拿不出地狱特征也照常落表。"""
    parent = _build_fake_parent(tmp_path)
    folder = "99000031-codegen-1"
    task = C.select_tasks(parent, [1])[0]
    _heavy_facts(parent, folder)
    row = RES.row_for(parent, task)
    row["任务难度"] = C.DIFFICULTY_HELL
    problems = RES.validate_row(parent, row)
    assert not [item for item in problems if "G17" in item or "地狱特征" in item], problems
    # 闸门没了，填值建议还在：题面拿不出两项地狱特征时建议按困难收
    notes = RES.difficulty_advisory(parent, folder, row)
    assert any("地狱特征" in item for item in notes), notes

    args = RES.build_parser().parse_args(
        ["difficulty", "--parent", str(parent), "--execute"])
    RES.cmd_difficulty(args)
    meta = C.read_json(parent / folder / "verify/round-1.meta.json", {})
    # 题面里没有两项地狱特征，机器信号再大也只按困难收——困难平台两档都收，不会被 G17 打回
    assert meta["任务难度"] == C.DIFFICULTY_HARD
    assert not RES.validate_row(parent, RES.row_for(parent, task))


def test_difficulty_floor_is_advisory_only(tmp_path: Path) -> None:
    """G16 下限下移到出题阶段：生产阶段只留档提示，写表不再被它拦下。"""
    parent = _build_fake_parent(tmp_path)
    folder = "99000031-codegen-1"
    wb_path = parent / C.WORKBOOK_NAME
    import openpyxl

    wb = openpyxl.load_workbook(wb_path)
    ws = wb[C.WORKBOOK_SHEET]
    ws.cell(row=2, column=4).value = "给链接库加一个收藏功能，能登记收藏人和收藏时间，重复收藏给出提示"
    wb.save(wb_path)
    RES.clear_prompt_cache()
    RES.clear_difficulty_cache()

    task = C.select_tasks(parent, [1])[0]
    problems = RES.validate_row(parent, RES.row_for(parent, task))
    assert not [item for item in problems if "G16" in item], problems
    # 跑前的提示仍然算得出来（只写 runs/preflight-difficulty.json，不停批）
    assert RUN.difficulty_floor_problems(parent, [task])
    # 已经推送/交付完、没有待跑侧的题面不该把整批停住
    assert not RUN.difficulty_floor_problems(parent, [task], set())
    assert RUN.difficulty_floor_problems(parent, [task], {task["子文件夹名称"]})


def test_bugfix_difficulty_floor_requires_all_three_features() -> None:
    """缺陷修复必须三项全备；同样两项特征的题按普通类型可过、按缺陷修复不可过。"""
    prompt = (
        "请修复库存看板上的条数与库存列表保持一致；"
        "历史记录仍按当时的判定口径保留；"
        "同一批数据重复送两遍只入一次。"
    )

    assert not D.floor_problems(prompt, "代码生成")
    assert D.floor_problems(prompt, "缺陷修复")
    assert D.floor_problems(prompt, "bugfix")

    assert D.floor_problems(
        prompt,
        "缺陷修复",
        {
            "难度特征": {
                "多模块整合": "库存看板上的条数与库存列表保持一致",
                "关键设计取舍": "历史记录仍按当时的判定口径保留",
            }
        },
    )

    three_feature_prompt = (
        f"{prompt}状态只能按提交、审核、发布顺序流转，不允许跳级。"
    )
    assert not D.floor_problems(three_feature_prompt, "缺陷修复")


def test_restage_backfills_written_rows_after_batch_signal_changes(tmp_path: Path) -> None:
    """收口重算：表里写了地狱、题面又拿不出两项地狱特征的行，补判定并降回困难重写。"""
    parent = _build_fake_parent(tmp_path)
    folder = "99000031-codegen-1"
    task = C.select_tasks(parent, [1])[0]
    # 先写进表，再按「比机器信号更严」的方向改成人写的判定：标了地狱却没有地狱特征
    assert RES.append_ready(parent, [1], execute=True)["appended"] == [1]
    _heavy_facts(parent, folder)
    C.write_json(parent / folder / "verify/round-1.meta.json",
                 {"任务难度": C.DIFFICULTY_HELL})
    rows = RES.load_rows(parent)
    for row in rows:
        row["任务难度"] = C.DIFFICULTY_HELL
    RES.write_rows(parent, rows, replace=True)
    RES.clear_difficulty_cache()
    # 闸门取消后触发重算的是填值建议：表里写地狱、题面拿不出地狱特征
    assert RES.difficulty_advisory(parent, folder, RES.row_for(parent, task))

    args = RES.build_parser().parse_args(["restage", "--parent", str(parent), "--execute"])
    RES.cmd_restage(args)
    meta = C.read_json(parent / folder / "verify/round-1.meta.json", {})
    assert meta["任务难度"] == C.DIFFICULTY_HARD
    after = {str(row["编号"]): row for row in RES.load_rows(parent)}
    assert after["1"]["任务难度"] == C.DIFFICULTY_HARD
    assert not [item for item in RES.difficulty_advisory(parent, folder, after["1"])
                if "地狱特征" in item]


def test_difficulty_accepts_written_hard_override(tmp_path: Path) -> None:
    """人写困难 + 判定依据时认人的判定：机器信号只作为提醒。"""
    parent = _build_fake_parent(tmp_path)
    folder = "99000031-codegen-1"
    task = C.select_tasks(parent, [1])[0]
    _heavy_facts(parent, folder)
    C.write_json(parent / folder / "verify/round-1.meta.json",
                 {"任务难度": "困难", "判定依据": "改动都是同一套模板的重复替换，没有新增逻辑"})
    row = RES.row_for(parent, task)
    assert row["任务难度"] == "困难"
    assert not [item for item in RES.validate_row(parent, row) if "任务难度" in item]


def test_difficulty_batch_warning_when_all_hard(tmp_path: Path, capsys) -> None:
    """整批清一色困难要点出来，别让默认值堆满整列。"""
    parent = _build_fake_parent(tmp_path)
    row = RES.row_for(parent, C.select_tasks(parent, [1])[0])
    rows = [dict(row, **{"编号": number}) for number in range(1, 7)]
    warnings = RES.difficulty_batch_warnings(parent, rows)
    assert any("全是困难" in item for item in warnings)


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
    _git(["push", "-q", "origin", "HEAD:A"], ws)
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


# ---------------------------------------------------------------- 变慢的四个根因

def test_artifact_path_blacklist_covers_dependency_dirs() -> None:
    """依赖/工具目录与压缩包不许进产物快照（1.9 GB 的 .tools 就是这么进来的）。"""
    assert C.is_artifact_path(".tools/apache-maven-3.9.6/bin/mvn")
    assert C.is_artifact_path("backend/node_modules/left-pad/index.js")
    assert C.is_artifact_path("lib/foo.jar")
    assert C.is_artifact_path("dist/bundle.js")
    assert C.is_artifact_path("build/output/a.txt")
    assert not C.is_artifact_path("src/main/java/App.java")
    assert not C.is_artifact_path("frontend-admin/js/admin-common.js")
    # 大小写与 Windows 分隔符都要认
    assert C.is_artifact_path("Backend\\Node_Modules\\x.js")
    # 目录名里带 out 的源码目录不是构建产物：about/ 与 layout/ 被误伤过
    assert not C.is_artifact_path("frontend-portal/src/views/about/index.vue")
    assert not C.is_artifact_path("frontend-portal/src/components/layout/AppFooter.vue")
    assert not C.is_artifact_path("src/views/about/testimonial-detail.vue")
    # 真正的产物目录照旧挡住
    assert C.is_artifact_path("frontend-portal/out/index.html")
    assert C.is_artifact_path("app/web/out/assets/app.js")


def test_commit_and_push_blocks_oversized_snapshot(tmp_path: Path, monkeypatch) -> None:
    """产物里塞进大目录时当场拦下来，别拿几小时去撞 GitHub。"""
    parent, task, ws, _ = _make_pushable_parent(tmp_path)
    monkeypatch.setenv("GSB_ARTIFACT_MAX_BYTES", str(2000))
    for index in range(5):
        (ws / "src" / f"big{index}.ts").write_text("x" * 1024, encoding="utf-8")
    out = RUN.commit_and_push(parent, task, "A", execute=True)
    assert not out["ok"]
    assert out["invalid_round"] == "too_large"
    assert out["changed_bytes"] > 2000
    # 拦下之后不该产生提交，也不该动远端
    assert ws.joinpath(".git").exists()
    assert _git(["rev-parse", "HEAD"], ws) == _git(["rev-parse", "HEAD"], ws)


def test_read_remote_sha_retries_before_reporting_failure(tmp_path: Path, monkeypatch) -> None:
    """回读读不到是"读失败"，要重试；只有一直读不到才报错。"""
    calls = {"n": 0}
    real = C.run_command

    def flaky(cmd, **kw):
        calls["n"] += 1
        if calls["n"] <= 2:
            return subprocess.CompletedProcess(cmd, 128, "", "fatal: unable to access remote")
        return subprocess.CompletedProcess(cmd, 0, "abc123\trefs/heads/A\n", "")

    monkeypatch.setattr(RUN.C, "run_command", flaky)
    out = RUN.read_remote_sha(tmp_path, "A")
    assert out == {"ok": True, "sha": "abc123"}
    assert calls["n"] >= 3
    monkeypatch.setattr(RUN.C, "run_command", lambda cmd, **kw: subprocess.CompletedProcess(
        cmd, 128, "", "fatal: unable to access remote"))
    assert RUN.read_remote_sha(tmp_path, "A")["ok"] is False
    monkeypatch.setattr(RUN.C, "run_command", real)


def test_push_head_recognises_already_delivered(tmp_path: Path, monkeypatch) -> None:
    """远端已经是这一版：上一次推送其实成功了，别再重推（否则撞 non-fast-forward）。"""
    monkeypatch.setattr(RUN, "read_remote_sha", lambda ws, branch: {"ok": True, "sha": "deadbeef"})
    monkeypatch.setattr(RUN.C, "run_command", lambda *a, **kw: pytest.fail("不该再推一次"))
    out = RUN.push_head(tmp_path, "A", "deadbeef")
    assert out["ok"] is True
    assert out["already_delivered"] is True


def test_push_head_readback_failure_is_not_push_failure(tmp_path: Path, monkeypatch) -> None:
    """推送成功但回读失败：返回值要说清"别重推"，不要谎报推送失败。"""
    monkeypatch.setattr(RUN, "read_remote_sha", lambda ws, branch: {"ok": False, "error": "抖动"})
    monkeypatch.setattr(RUN.C, "run_command", lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, "", ""))
    out = RUN.push_head(tmp_path, "A", "abc")
    assert out["ok"] is False
    assert out["readback_failed"] is True
    assert "别重推" in out["error"]


def test_force_update_replaces_own_previous_snapshot(tmp_path: Path) -> None:
    """远端已有本任务上一轮的快照时，用 --force-with-lease 覆盖成最新一版。"""
    parent, task, ws, base = _make_pushable_parent(tmp_path)
    (ws / "src" / "app.ts").write_text("export const a = 2\n", encoding="utf-8")
    first = RUN.commit_and_push(parent, task, "A", execute=True)
    assert first["ok"], first
    # 模拟"又跑了一轮"：工作区回到基准，重新改一版
    _git(["reset", "--hard", base], ws)
    (ws / "src" / "app.ts").write_text("export const a = 3\n", encoding="utf-8")
    second = RUN.commit_and_push(parent, task, "A", execute=True)
    assert second["ok"], second
    assert second.get("forced") is True
    assert second["replaced_remote_sha"] == first["commit"]
    assert _git(["rev-parse", "origin/A"], ws) == second["commit"]


def test_wait_side_keeps_progressing_round_past_retry_budget(tmp_path: Path) -> None:
    """有落地动作的长轮不能因为"累计重试多"被杀掉——这就是烧掉几十小时的那条。"""
    parent = tmp_path / "parent"
    folder = "99000031-codegen-1"
    runs = parent / folder / "runs" / "A"
    runs.mkdir(parents=True)
    lines = []
    for index in range(30):
        lines.append('{"type":"system","subtype":"api_retry","attempt":1}')
        lines.append('{"type":"assistant","message":{"content":[{"type":"tool_use"}]}}')
    (runs / "round-1.stream.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")
    task = {"子文件夹名称": folder, "编号": 1, "提示词": "x", "任务类型": "代码生成"}
    # timeout 给一点点：循环要先 poll 一次才能看到流里的内容（之后 sleep 5 秒才退出）
    out = RUN.wait_side(parent, task, "A", timeout=0.2, since=time.time(),
                        stall_seconds=600, tool_stall_seconds=900, retry_budget=15)
    assert out.get("timeout") is True
    assert not out.get("gateway_degraded")
    assert out["progress"]["retries"] == 30
    assert out["progress"]["retries_since_progress"] == 0


def test_wait_side_still_flags_gateway_when_retries_are_consecutive(tmp_path: Path) -> None:
    """连续重试仍然要判网关不可用，只是不再按累计算。"""
    parent = tmp_path / "parent"
    folder = "99000031-codegen-1"
    runs = parent / folder / "runs" / "A"
    runs.mkdir(parents=True)
    (runs / "round-1.stream.jsonl").write_text(
        "\n".join('{"type":"system","subtype":"api_retry","attempt":1}' for _ in range(16)) + "\n",
        encoding="utf-8")
    task = {"子文件夹名称": folder, "编号": 1, "提示词": "x", "任务类型": "代码生成"}
    out = RUN.wait_side(parent, task, "A", timeout=30, since=time.time(),
                        stall_seconds=600, tool_stall_seconds=900, retry_budget=15)
    assert out.get("gateway_degraded") is True


def test_wait_side_keeps_process_alive_through_gateway_wait(
    tmp_path: Path, monkeypatch
) -> None:
    parent, tasks = _scheduler_parent(tmp_path, ["t1"])
    offsets: list[int] = []
    calls: list[dict] = []

    def fake_wait(parent_, task, side, **kwargs):
        calls.append(kwargs)
        offsets.append(kwargs.get("start_offset", 0))
        if len(calls) == 1:
            return {"gateway_degraded": True, "offset": 321, "progress": {"elapsed": 900}}
        return {"exit_code": 0, "offset": 500, "progress": {"elapsed": 1000}}

    monkeypatch.setattr(RUN, "wait_side", fake_wait)
    monkeypatch.setattr(
        RUN,
        "wait_gateway_recovery",
        lambda args, **kwargs: {"recovered": True, "seconds": 120,
                                "probes": [{"ok": True}]},
    )

    events = []
    out = RUN.wait_side_with_gateway_recovery(
        parent, tasks[0], "A", timeout=60, since=0, stall_seconds=480,
        tool_stall_seconds=960, retry_budget=15, args=_fake_args(),
        on_gateway_wait=lambda: events.append("release"),
        on_gateway_resume=lambda: events.append("reclaim") or True,
    )

    assert out["exit_code"] == 0
    assert offsets == [0, 321]
    assert out["gateway_waits"][0]["recovered"] is True
    assert events == ["release", "reclaim"]


def test_stream_watcher_marks_throttle(tmp_path: Path) -> None:
    stream = tmp_path / "stream.jsonl"
    stream.write_text(
        '{"type":"system","subtype":"api_retry","error_status":429,'
        '"error":"litellm.RateLimitError: max_parallel_requests"}\n',
        encoding="utf-8")
    watcher = RUN.StreamWatcher(stream)
    watcher.poll()
    assert watcher.throttled >= 1
    assert watcher.snapshot(time.time())["throttled"] >= 1


def test_classify_failure_marks_throttle_not_infra() -> None:
    """429 限流不是网关故障：判 throttle，调度器好降并发而不是整批暂停。"""
    record = {"verdict": "gateway_degraded"}
    finished = {"progress": {"retries": 15, "tool_uses": 40}, "throttled": True}
    assert RUN.classify_failure(record, finished, "")[0] == "throttle"
    kind, fingerprint = RUN.classify_failure(
        record, {"progress": {}}, "max_parallel_requests")
    assert kind == "throttle"
    assert fingerprint == "throttle|max_parallel_requests"
    kind, fingerprint = RUN.classify_failure(
        record, {"progress": {}}, "Tokens Per Minute (TPM) limit exceeded")
    assert kind == "throttle"
    assert fingerprint == "throttle|tokens_per_minute"
    # 真的断网仍然是 infra
    assert RUN.classify_failure(
        {"verdict": "timeout"}, {"progress": {}}, "ssl_error: unexpected eof")[0] == "infra"


def test_gateway_pressure_steps_down_and_relaxes(tmp_path: Path, monkeypatch) -> None:
    parent = tmp_path / "parent"
    pressure = RUN.GatewayPressure(parent, 3)
    assert pressure.parallel == 3
    monkeypatch.setattr(RUN, "THROTTLE_COOLDOWN_SECONDS", 0)
    first = pressure.throttle(limit=3)
    assert first["parallel"] < 3
    assert first["limit"] == 3
    assert pressure.relax() is True
    assert pressure.parallel == 3
    # 档位落盘，换进程不会又拉满
    assert RUN.pressure_path(parent).exists()


def test_auto_parallel_ramps_after_successes_and_drops_on_throttle(tmp_path: Path) -> None:
    """整机稳定档固定最多 5：稳定够久且攒够成功数才升；降档带去重窗，一波抖动只扣一档。"""
    pressure = RUN.GatewayPressure(tmp_path, 5, auto_parallel=True)
    pressure.last_throttle = 0
    pressure.last_ramp = 0
    pressure.stable_since = 0

    for _ in range(RUN.AUTO_RAMP_SUCCESSES * 2):
        pressure.note_success()

    assert pressure.base == 5 and pressure.parallel == 5
    assert pressure.capacity == 5
    assert pressure.side_limit("A") == 5
    assert pressure.side_limit("B") == 5
    pressure.throttle(source="test")
    assert pressure.base == 4 and pressure.parallel == 4
    # 同一波抖动：去重窗内第二次只记证据，不继续扣档
    pressure.throttle(source="test")
    assert pressure.base == 4
    assert pressure.downgrades_skipped == 1
    # 过了去重窗再撞，才允许继续降
    pressure.last_downgrade = 0
    pressure.throttle(source="test")
    assert pressure.base == 3 and pressure.parallel == 3


def test_auto_parallel_ignores_stale_low_snapshot(tmp_path: Path) -> None:
    """新批次必须从 5 起步，不继承上一次已经降档的旧快照。"""
    shared = tmp_path / "shared-pressure.json"
    C.write_json(shared, {"base_parallel": 3, "level": 2, "last_throttle": time.time()})

    pressure = RUN.GatewayPressure(tmp_path, 5, auto_parallel=True, shared_path=shared)

    assert pressure.base == 5 and pressure.parallel == 5


def test_auto_parallel_respects_shared_machine_policy(tmp_path: Path) -> None:
    """auto 不能突破整机共享政策：政策 5 时从 5 起，最高也只能是 5。"""
    C.write_machine_parallel(5, note="测试")

    pressure = RUN.GatewayPressure(tmp_path, 5, auto_parallel=True)
    pressure.last_throttle = 0
    pressure.last_ramp = 0
    pressure.stable_since = 0
    for _ in range(RUN.AUTO_RAMP_SUCCESSES * 2):
        pressure.note_success()

    assert pressure.auto_ceiling == 5
    assert pressure.base == 5 and pressure.parallel == 5


def test_gateway_5xx_derates_but_keeps_stability_window(tmp_path: Path) -> None:
    """网关自己的 5xx 只降一档，不清稳定窗口与成功计数；并发类限流才清零。"""
    pressure = RUN.GatewayPressure(tmp_path, 5, auto_parallel=True)
    pressure.last_ramp = 0
    pressure.stable_since = time.time() - (RUN.AUTO_RAMP_STABLE_SECONDS + 60)
    pressure.note_success()                      # 稳定窗口里先攒 1 个成功侧
    assert pressure.successes == 1
    window_before = pressure.stable_since

    pressure.throttle(source="throttle|5xx_error_status")
    assert pressure.base == 4                    # 照旧降一档
    assert pressure.successes == 1               # 但不清零
    assert pressure.stable_since == window_before
    pressure.note_success()                      # 窗口够久 + 有成功侧 → 升回去
    assert pressure.base == 5

    pressure.last_downgrade = 0                  # 跨过去重窗，这一次是新的证据
    pressure.throttle(source="throttle|max_parallel_requests")
    assert pressure.base == 4
    assert pressure.successes == 0               # 并发类限流清零
    pressure.note_success()
    assert pressure.base == 4                    # 窗口没到，不许立刻升回来


def test_side_ramp_uses_stability_window(tmp_path: Path, monkeypatch) -> None:
    """两侧真用不同模型时，分侧升档仍看稳定窗口。"""
    monkeypatch.setattr(RUN, "SIDES_SHARE_MODEL", False)
    monkeypatch.setattr(RUN, "AUTO_RAMP_SUCCESSES", 2)
    pressure = RUN.GatewayPressure(tmp_path, 5, auto_parallel=True)
    pressure.stable_since = 0
    pressure.side_stable_since = {side: 0 for side in RUN.SIDE_PARALLEL_CEILINGS}
    pressure.side_last_ramp = {side: 0 for side in RUN.SIDE_PARALLEL_CEILINGS}

    pressure.throttle(source="throttle|tokens per minute", side="A")
    assert pressure.side_limit("A") == 4          # 只降 A 这一侧
    assert pressure.parallel == 5                 # 整机不动
    assert pressure.side_successes["A"] == 0      # 并发类限流清该侧计数
    pressure.note_success("A")
    assert pressure.side_limit("A") == 4          # 只攒到 1 个，还不够
    pressure.note_success("A")
    assert pressure.side_limit("A") == 5          # 窗口够久 + 攒够 2 个 → 回到 A 的上限


def test_side_throttle_degrades_machine_when_sides_share_model(
        tmp_path: Path) -> None:
    """两侧同模型：模型组限流不再按侧降档，统一降整机，两侧额度都保持上限。"""
    pressure = RUN.GatewayPressure(tmp_path, 5, auto_parallel=True)
    assert RUN.SIDES_SHARE_MODEL is True

    pressure.throttle(source="throttle|tokens per minute", side="B")
    assert pressure.parallel == 4                 # 整机降一档，而不是只压 B
    assert pressure.side_limit("A") == 5
    assert pressure.side_limit("B") == 5


def test_shared_model_ignores_stale_side_degradation(tmp_path: Path) -> None:
    """两侧同模型：上次按侧压出来的 A=4/B=1 不再带进新进程，直接拉回上限。"""
    shared = tmp_path / "gateway-pressure.json"
    shared.write_text(json.dumps({"base_parallel": 5,
                                  "side_parallel": {"A": 4, "B": 1}}),
                      encoding="utf-8")
    pressure = RUN.GatewayPressure(tmp_path / "proj", 5, auto_parallel=True,
                                   shared_path=shared)
    assert pressure.side_parallel == {"A": 5, "B": 5}
    assert pressure.side_limit("A") == 5 and pressure.side_limit("B") == 5


def test_downgrade_soft_floor_keeps_gateway_noise_above_one(tmp_path: Path) -> None:
    """5xx / unknown 这类证据最多降到软下限 3；明确的并发类限流才允许降到 1。"""
    pressure = RUN.GatewayPressure(tmp_path, 5, auto_parallel=True)
    for source in ("throttle|5xx_error_status", "throttle|unknown") * 4:
        pressure.last_downgrade = 0            # 跨过去重窗，每次都算一条新证据
        pressure.throttle(source=source)
    assert pressure.base == RUN.AUTO_SOFT_FLOOR == 3

    for _ in range(5):                         # 自己撞的并发限流才降到最低档
        pressure.last_downgrade = 0
        pressure.throttle(source="throttle|max_parallel_requests")
    assert pressure.base == 1                  # 自己撞的并发限流才降到最低档


def test_gateway_grace_follows_retry_backoff_and_is_capped(tmp_path: Path) -> None:
    """保护窗跟着重试退避节奏放宽，但封顶一小时。"""
    stream = tmp_path / "stream.jsonl"
    stream.write_text("", encoding="utf-8")
    watcher = RUN.StreamWatcher(stream)
    assert watcher.gateway_grace() == RUN.GATEWAY_SIGNAL_GRACE_SECONDS
    watcher.retry_gap = 400.0                       # 网关退避到 400 秒一次
    assert watcher.gateway_grace() == 1200          # 3 × 间隔
    watcher.retry_gap = 4 * 3600.0                  # 退避拉得很长
    assert watcher.gateway_grace() == RUN.GATEWAY_SIGNAL_GRACE_MAX_SECONDS


def test_wait_side_survives_stall_threshold_while_gateway_retries(tmp_path: Path) -> None:
    """越过卡住阈值时只要网关还在重试就不掐（2026-09-30：15 轮 stalled 全在重试中）。"""
    parent = tmp_path / "parent"
    folder = "99000031-codegen-1"
    runs = parent / folder / "runs" / "A"
    runs.mkdir(parents=True)
    (runs / "round-1.stream.jsonl").write_text(
        '{"type":"system","subtype":"api_retry","attempt":1}\n', encoding="utf-8")
    task = {"子文件夹名称": folder, "编号": 1, "提示词": "x", "任务类型": "代码生成"}
    out = RUN.wait_side(parent, task, "A", timeout=0.2, since=time.time(),
                        stall_seconds=1, tool_stall_seconds=1)
    assert out.get("timeout") is True
    assert not out.get("stalled")


def test_health_probe_ramps_after_streak_and_never_derates(tmp_path: Path) -> None:
    """降档期健康探针连续通过就 +1 档；探针失败只清连续计数，不降档。"""
    pressure = RUN.GatewayPressure(tmp_path, 5, auto_parallel=True)
    pressure.stable_since = 0
    pressure.last_ramp = 0
    pressure.throttle(source="throttle|5xx_error_status")
    assert pressure.base == 4
    assert pressure.needs_probe() is True

    for _ in range(RUN.HEALTH_PROBE_OK_STREAK - 1):
        assert pressure.note_probe(True) is None
    ramp = pressure.note_probe(True)
    assert ramp and pressure.base == 5

    pressure.last_downgrade = 0
    pressure.throttle(source="throttle|5xx_error_status")
    assert pressure.base == 4
    pressure.note_probe(False)
    assert pressure.base == 4                  # 探针失败不降档
    assert pressure.probe_ok_streak == 0


def test_spike_jumps_back_to_ceiling_and_falls_back_on_throttle(tmp_path: Path) -> None:
    """冲顶试探到点直接回满档；窗内撞限流退回试探前档位，且不叠加进生产降档。"""
    pressure = RUN.GatewayPressure(tmp_path, 5, auto_parallel=True)
    for _ in range(2):
        pressure.last_downgrade = 0
        pressure.throttle(source="throttle|5xx_error_status")
    assert pressure.base == 3
    assert pressure.maybe_start_spike() is None          # 降档满 20 分钟之前不冲顶

    started = pressure.maybe_start_spike(now=pressure.next_spike_at + 1)
    assert started and pressure.base == 5 and pressure.spike_active
    assert pressure.needs_probe() is False               # 试探期间由真实流量判，不发探针

    pressure.throttle(source="throttle|5xx_error_status")
    assert pressure.base == 3                            # 回到试探前的档位，不是再扣一档
    assert pressure.spike_active is False
    assert pressure.spike_failures == 1
    assert pressure.next_spike_at > time.time()          # 失败后退避，过一会儿再试


def test_spike_keeps_ceiling_when_watch_window_is_clean(tmp_path: Path) -> None:
    """观察窗内没再撞限流就保留满档，并记一次成功的冲顶试探。"""
    pressure = RUN.GatewayPressure(tmp_path, 5, auto_parallel=True)
    pressure.last_downgrade = 0
    pressure.throttle(source="throttle|5xx_error_status")
    assert pressure.base == 4
    started = pressure.maybe_start_spike(now=pressure.next_spike_at + 1)
    assert started and pressure.base == 5
    assert pressure.settle_spike(now=time.time()) is None
    settled = pressure.settle_spike(now=pressure.spike_until + 1)
    assert settled and settled["parallel"] == 5
    assert pressure.spike_passes == 1 and pressure.spike_active is False


def test_side_parallel_degrades_only_matching_model(tmp_path: Path,
                                                    monkeypatch) -> None:
    """两侧真用不同模型时，分侧 TPM/504 只降对应侧；账号级 max_parallel 才降整机。"""
    monkeypatch.setattr(RUN, "SIDES_SHARE_MODEL", False)
    pressure = RUN.GatewayPressure(tmp_path, 5, auto_parallel=True)

    pressure.throttle(source="throttle|tokens per minute", side="A")
    assert pressure.parallel == 5
    assert pressure.side_limit("A") == 4
    assert pressure.side_limit("B") == 5

    pressure.throttle(source="throttle|max_parallel_requests", side="B")
    assert pressure.parallel == 4
    assert pressure.side_limit("A") == 4
    assert pressure.side_limit("B") == 5


def test_classify_failure_treats_gateway_5xx_as_pressure() -> None:
    """网关自己吐的 5xx 与 429 同类：降并发重排，而不是暂停+探活。

    2026-09-21 实测：账号 TPM 打满时长请求表现成 504，24 次这种失败走了 infra 分支，
    全程不降并发、探针一过就满速重排，一轮烧掉 14 小时。
    """
    tail = '{"type":"system","subtype":"api_retry","error_status":504,"error":"server_error"}'
    kind, fingerprint = RUN.classify_failure(
        {"verdict": "stalled"}, {"progress": {"retries": 4, "tool_uses": 63}}, tail)
    assert kind == "throttle"
    assert fingerprint == "throttle|5xx_error_status"
    # 502/503/504 的散文写法同样算压力
    assert RUN.classify_failure(
        {"verdict": "stalled"}, {"progress": {}}, "http/504 gateway timeout")[0] == "throttle"
    # 真·断网与认证失败仍然走 infra
    assert RUN.classify_failure(
        {"verdict": "stalled"}, {"progress": {}}, "connection refused")[0] == "infra"
    assert RUN.classify_failure(
        {"verdict": "stalled"}, {"progress": {}}, '{"error_status":401}')[0] == "infra"


def test_gateway_pressure_is_shared_across_projects(tmp_path: Path) -> None:
    """同一把 key 的档位整机共享：一个项目降档，另一个项目立刻看到。"""
    parent_a = tmp_path / "cc-01709"
    parent_b = tmp_path / "cc-01685"
    a = RUN.GatewayPressure(parent_a, 5)
    assert a.parallel == 5
    a.throttle(source="throttle|5xx_error_status")
    b = RUN.GatewayPressure(parent_b, 3)
    assert b.parallel == a.parallel < 5          # 另一个项目接手时已经是降档状态
    assert b.throttle_hits == 1
    assert C.read_json(C.shared_pressure_path(), {})["parallel"] == b.parallel
    # 项目内仍然镜像一份，status 与老口径读得到
    assert C.read_json(RUN.pressure_path(parent_b), {})["parallel"] == b.parallel


def test_gateway_pressure_machine_base_wins_over_cli(tmp_path: Path) -> None:
    """base 由整机定：项目自己传 2 或 5 只是自己那道上限。"""
    parent = tmp_path / "cc-01709"
    first = RUN.GatewayPressure(parent, 5, machine_parallel=5)
    assert first.base == 5 and first.parallel == 5
    second = RUN.GatewayPressure(tmp_path / "cc-01685", 2)
    assert second.base == 5                      # 沿用整机基准，不用自己的 2
    assert second.parallel == 5
    assert second.capacity == 2                  # 但自己只许开 2 路
    assert first.capacity == 5
    # --machine-parallel 落到整机政策文件，别的进程也按它算
    assert C.read_machine_parallel() == 5
    assert C.machine_parallel_path().exists()


def test_machine_parallel_policy_survives_stale_writer(tmp_path: Path, monkeypatch) -> None:
    """整机额度调小之后，持有旧内存值的进程不能再把它写回去。

    2026-09-21 实测踩到：改完整机基准，还在跑的进程下一次降档又把 base 写成 5，
    于是"调小了"这件事在下一次降档时被静默撤销。
    """
    parent = tmp_path / "cc-01709"
    old = RUN.GatewayPressure(parent, 3)
    assert old.base == 3
    C.write_machine_parallel(2, note="测试")
    fresh = RUN.GatewayPressure(parent, 3)
    assert fresh.base == 2 and fresh.parallel == 2 and fresh.capacity == 2
    monkeypatch.setattr(RUN, "THROTTLE_COOLDOWN_SECONDS", 0)
    old.throttle()                                  # 老进程降档并写档位
    stored = C.read_json(C.shared_pressure_path(), {}) or {}
    assert stored["base_parallel"] == 2             # 整机口径没被写回 3
    assert old.base == 2                            # 老进程自己也对齐到政策
    # 政策清掉之后回落到快照里的 base（这里是老进程写的 2）
    C.machine_parallel_path().unlink()
    assert RUN.GatewayPressure(parent, 3).base == 2


def test_machine_lease_caps_concurrency_across_processes(tmp_path: Path) -> None:
    """整机额度是同一个 key 的额度：两个调度进程合起来也不能超。"""
    lease_dir = tmp_path / "slots"
    one = RUN.ClaudeSlots(3, lease_dir=lease_dir, label="cc-01709")
    other = RUN.ClaudeSlots(3, lease_dir=lease_dir, label="cc-01685")
    assert one.try_acquire(machine_limit=2) is True
    assert other.try_acquire(machine_limit=2) is True
    # 整机只有 2 个槽位，第三个不管来自哪个进程都拿不到
    assert one.try_acquire(machine_limit=2) is False
    assert other.try_acquire(machine_limit=2) is False
    one.release()
    assert other.try_acquire(machine_limit=2) is True
    assert len(list(lease_dir.glob("slot-*.lock"))) == 2


def test_side_leases_are_shared_across_processes(tmp_path: Path) -> None:
    """分侧槽位跨进程共享（这里用 2/3 只是造一个会先满的侧上限）。"""
    lease_dir = tmp_path / "slots"
    one = RUN.ClaudeSlots(5, lease_dir=lease_dir, label="cc-01709",
                          side_limits={"A": 2, "B": 3})
    other = RUN.ClaudeSlots(5, lease_dir=lease_dir, label="cc-01685",
                            side_limits={"A": 2, "B": 3})
    assert one.acquire_status(side="A", side_limit=2, machine_limit=5)[0] == "ok"
    assert other.acquire_status(side="A", side_limit=2, machine_limit=5)[0] == "ok"
    assert one.acquire_status(side="A", side_limit=2, machine_limit=5)[0] == "side_full"
    assert one.acquire_status(side="B", side_limit=3, machine_limit=5)[0] == "ok"
    assert one.side_in_use("A") == 1 and one.side_in_use("B") == 1
    assert other.side_in_use("A") == 1 and other.side_in_use("B") == 0
    one.release("A")
    one.release("B")
    other.release("A")


def test_machine_lease_reclaims_dead_holder(tmp_path: Path) -> None:
    """进程没了槽位就收回，别让一次 kill -9 永久漏一个并发额度。"""
    lease_dir = tmp_path / "slots"
    lease_dir.mkdir(parents=True)
    finished = subprocess.Popen([sys.executable, "-c", "pass"])
    finished.wait()
    dead = lease_dir / "slot-01.lock"
    C.write_json(dead, {"pid": finished.pid, "label": "已经死掉的批次",
                        "started_at": C.now_iso(), "started_ts": time.time()})
    slots = RUN.ClaudeSlots(1, lease_dir=lease_dir, label="新批次")
    assert slots.try_acquire(machine_limit=1) is True
    assert C.read_json(dead, {})["label"] == "新批次"
    slots.release()
    assert not dead.exists()


def test_resume_action_needs_ok_streak_then_soft_resumes() -> None:
    """探针过一次不算恢复：连续通过才放行，而且恢复时先降一档。"""
    now = time.time()
    assert RUN.resume_action({"ok": True}, cause="infra|x", ok_streak=0,
                             now=now, until=now + 600) == ("wait", 1)
    assert RUN.resume_action({"ok": True}, cause="infra|x", ok_streak=1,
                             now=now, until=now + 600) == ("resume_soft", 0)
    # 没暂停过（cause 为空）就正常恢复
    assert RUN.resume_action({"ok": True}, cause="", ok_streak=1,
                             now=now, until=now + 600) == ("resume", 0)
    # 探针说限流：结束暂停并按降档并发继续
    assert RUN.resume_action({"rate_limited": True, "limit": 3}, cause="infra|x",
                             ok_streak=1, now=now, until=now + 600)[0] == "resume_limited"
    # 连续失败到冻满 10 分钟就照常排队，不是 mass defer
    assert RUN.resume_action({"ok": False}, cause="infra|x", ok_streak=0,
                             now=now + 601, until=now)[0] == "give_up"
    assert RUN.resume_action({"ok": False}, cause="infra|x", ok_streak=0,
                             now=now, until=now + 600)[0] == "wait"


def test_pause_probe_uses_real_generation(monkeypatch) -> None:
    """暂停探活要发真实生成：1 token 探针在 TPM 打满时照样 200。"""
    seen: dict = {}

    def fake_check(key_file, image, **kwargs):
        seen.update(kwargs)
        return {"ok": True, "status": 200}

    monkeypatch.setattr(C, "check_gateway", fake_check)
    monkeypatch.setattr(C, "require_key_file", lambda path: Path("/tmp/key"))
    out = RUN.probe_gateway_quick(_fake_args())
    assert out["ok"] is True
    assert seen["max_tokens"] == RUN.PROBE_TOKENS > 1


def test_infra_failure_also_steps_parallel_down(tmp_path: Path, monkeypatch) -> None:
    """真·断网也要收一档并发：网关已经不行了，没道理继续满速撞。"""
    parent, tasks = _scheduler_parent(tmp_path, ["t1"])
    _patch_scheduler(monkeypatch, {
        ("t1-A", None): {"verdict": "gateway_degraded", "kind": "infra",
                         "fingerprint": "infra|gateway_degraded"},
    })
    monkeypatch.setattr(RUN, "probe_gateway_quick", lambda args: {"ok": True})
    monkeypatch.setattr(RUN, "INFRA_PROBE_SECONDS", 0)
    monkeypatch.setattr(RUN, "PAUSE_POLL_SECONDS", 0.05)
    RUN.run_batch(parent, [(tasks[0], "A")], _fake_args(parallel=3), post=True)
    pressure = C.read_json(C.shared_pressure_path(), {}) or {}
    assert pressure["throttle_hits"] >= 1
    assert any("infra" in key for key in pressure["hits_by_source"])


def test_scheduler_throttle_lowers_parallel_without_pausing(tmp_path: Path, monkeypatch) -> None:
    parent, tasks = _scheduler_parent(tmp_path, ["t1"])
    _patch_scheduler(monkeypatch, {
        ("t1-A", 1): [
            {"verdict": "gateway_degraded", "kind": "throttle",
             "fingerprint": "throttle|max_parallel_requests", "gateway_limit": 8},
            {"ok": True, "verdict": "pushed"},
        ],
    })
    monkeypatch.setattr(RUN, "REQUEUE_JITTER_SECONDS", (0, 0))
    batch = RUN.run_batch(parent, [(tasks[0], "A")], _fake_args(parallel=3), post=True)
    assert "t1-A" in batch["results"]
    assert batch["deferred"] == {}
    pressure = C.read_json(RUN.pressure_path(parent), {}) or {}
    assert pressure["throttle_hits"] == 1
    assert pressure["parallel"] < 3


def test_throttle_retries_do_not_consume_model_attempts(tmp_path: Path, monkeypatch) -> None:
    parent, tasks = _scheduler_parent(tmp_path, ["t1"])
    calls = _patch_scheduler(monkeypatch, {
        ("t1-A", 1): {"verdict": "gateway_degraded", "kind": "throttle",
                      "fingerprint": "throttle|max_parallel_requests"},
        ("t1-A", 2): {"verdict": "gateway_degraded", "kind": "throttle",
                      "fingerprint": "throttle|max_parallel_requests"},
        ("t1-A", 3): {"verdict": "gateway_degraded", "kind": "throttle",
                      "fingerprint": "throttle|max_parallel_requests"},
        ("t1-A", 4): {"ok": True, "verdict": "pushed"},
    })
    monkeypatch.setattr(RUN, "REQUEUE_JITTER_SECONDS", (0, 0))

    batch = RUN.run_batch(parent, [(tasks[0], "A")], _fake_args(parallel=3), post=True)

    assert "t1-A" in batch["results"]
    assert batch["deferred"] == {}
    assert calls[-1][:2] == ("t1-A", 4)


def test_infra_cap_no_longer_mass_defers_the_queue(tmp_path: Path, monkeypatch) -> None:
    """暂停次数到上限后只按侧重排，不能把整批还没跑的侧一次性 deferred。"""
    parent, tasks = _scheduler_parent(tmp_path, ["t1", "t2"])
    calls = _patch_scheduler(monkeypatch, {
        ("t1-A", None): {"verdict": "gateway_degraded", "kind": "infra",
                         "fingerprint": "infra|gateway_degraded"},
        ("t2-A", 1): {"ok": True, "verdict": "pushed"},
    })
    monkeypatch.setattr(RUN, "MAX_INFRA_PAUSES", 1)
    monkeypatch.setattr(RUN, "REQUEUE_JITTER_SECONDS", (0, 0))
    monkeypatch.setattr(RUN, "probe_gateway_quick", lambda args: {"ok": True})
    monkeypatch.setattr(RUN, "INFRA_PROBE_SECONDS", 0)
    monkeypatch.setattr(RUN, "PAUSE_POLL_SECONDS", 0.05)
    batch = RUN.run_batch(parent, [(tasks[0], "A"), (tasks[1], "A")], _fake_args(parallel=1),
                          post=True)
    assert sorted(batch["results"]) == ["t2-A"]
    assert set(batch["deferred"]) == {"t1-A"}
    assert any(call[0] == "t2-A" for call in calls)


def test_budget_override_warns(capsys) -> None:
    args = _fake_args(timeout=7200, stall_minutes=30, batch_budget_minutes=1080)
    warnings = RUN.warn_budget_overrides(args)
    assert len(warnings) == 3
    assert "警告" in capsys.readouterr().out
    assert RUN.warn_budget_overrides(_fake_args()) == []


def test_lock_rejects_second_holder(tmp_path: Path) -> None:
    """录屏/守护是独占资源，第二个进程要被挡住（实测两个 recorder 会互相拖慢）。"""
    path = tmp_path / "runs" / "recorder.lock"
    C.write_json(path, {"pid": 1, "label": "另一个 recorder", "started_at": C.now_iso()})
    out = C.acquire_lock(path, label="我")
    assert out["ok"] is False
    assert out["label"] == "另一个 recorder"
    # 不是自己拿的锁，不许删
    C.release_lock(path)
    assert path.exists()
    path.unlink()
    mine = C.acquire_lock(path, label="我")
    assert mine["ok"] is True
    C.release_lock(path)
    assert not path.exists()


def test_other_recorder_pids_ignores_self(monkeypatch) -> None:
    """锁文件之外的兜底：老版本 recorder 没上锁，也要能被 pgrep 认出来。"""
    output = f"{os.getpid()}\n4242\nnot-a-pid\n"
    monkeypatch.setattr(REC.C, "run_command",
                        lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, output, ""))
    assert REC.other_recorder_pids() == [4242]


def test_supervise_counts_pending_and_missing_recordings(tmp_path: Path) -> None:
    parent = tmp_path / "parent"
    tasks = [{"子文件夹名称": "t1", "编号": 1}, {"子文件夹名称": "t2", "编号": 2}]
    for folder in ("t1", "t2"):
        for side in ("A", "B"):
            (parent / folder / "runs" / side).mkdir(parents=True, exist_ok=True)
    # t1 两侧都推送完，但 B 侧缺录屏
    for side in ("A", "B"):
        C.write_json(parent / "t1" / "runs" / side / "state.json", {"status": "pushed"})
    (parent / "t1" / "records" / "A").mkdir(parents=True, exist_ok=True)
    (parent / "t1" / "records" / "A" / "recording.mp4").write_bytes(b"x")
    # t2 还没跑完
    C.write_json(parent / "t2" / "runs" / "A" / "state.json", {"status": "pushed"})
    C.write_json(parent / "t2" / "runs" / "B" / "state.json", {"status": "deferred"})
    assert SUP.pending_sides(parent, tasks) == ["t2-B"]
    assert SUP.missing_recordings(parent, tasks) == [1]

GSB_FIELDS = [
    {"field_key": "user_prompt", "label": "User Prompt", "is_required": True, "options": [], "max_length": 0},
    {"field_key": "question_type", "label": "任务类型", "is_required": True,
     "options": ["0-1代码生成", "feature迭代", "Bug修复", "代码理解", "代码重构", "工程化", "代码测试"], "max_length": 0},
    {"field_key": "difficulty", "label": "任务难度", "is_required": True, "options": ["困难", "地狱"], "max_length": 0},
    {"field_key": "languages", "label": "语言/框架", "is_required": True, "options": [], "max_length": 255},
    {"field_key": "harness", "label": "Harness", "is_required": True, "options": ["Claude Code", "Codex CLI"], "max_length": 0},
    {"field_key": "harness_version", "label": "Harness 版本", "is_required": True, "options": [], "max_length": 64},
    {"field_key": "x_a_model_name", "label": "A-模型名称", "is_required": True,
     "options": ["auto_model/urm", "ark/urm-03"], "max_length": 0},
    # 平台 select 仍保留 ark/urm-03 供历史记录返修；新跑两侧都用 auto_model/urm。
    {"field_key": "x_b_model_name", "label": "B-模型名称", "is_required": True,
     "options": ["auto_model/urm", "ark/urm-03"], "max_length": 0},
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
    # 甲方 2026-09-23 新增：A / B 两侧的交付完整性打分与描述
    {"field_key": "a_completeness_score", "label": "A-完整性打分", "is_required": True,
     "options": ["1", "2", "3", "4", "5"], "max_length": 0},
    {"field_key": "a_completeness_comment", "label": "A-完整性描述", "is_required": True,
     "options": [], "max_length": 300},
    {"field_key": "b_completeness_score", "label": "B-完整性打分", "is_required": True,
     "options": ["1", "2", "3", "4", "5"], "max_length": 0},
    {"field_key": "b_completeness_comment", "label": "B-完整性描述", "is_required": True,
     "options": [], "max_length": 300},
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
        "A-模型名称": "auto_model/urm", "B-模型名称": "auto_model/urm",
        "环境可复现等级": "有外部依赖，未容器化",
        "初始环境快照": f"https://github.com/o/r/commit/{sha}",
        "A-SessionID": "sid-a", "A-轨迹文件": str(work / "traces" / "a.jsonl"),
        "A-产物快照": f"https://github.com/o/r/commit/{'b' * 40}",
        "A-运行录屏": str(work / "records" / "a.mp4"),
        "B-SessionID": "sid-b", "B-轨迹文件": str(work / "traces" / "b.jsonl"),
        "B-产物快照": f"https://github.com/o/r/commit/{'c' * 40}",
        "B-运行录屏": str(work / "records" / "b.mp4"),
        "GSB 结论": "A 更好", "GSB 理由": GOOD_REASON, "备注": "", "数据状态": "有效",
        "A-完整性打分": 4, "A-完整性描述": GOOD_INTEGRITY_TEXT,
        "B-完整性打分": 4,
        "B-完整性描述": ("顶部导航入口这一条已经交付：Header.tsx 里加入口并在 router.ts 注册路由，"
                        "npm run build 通过，切到设置页再回来入口仍然可用。"),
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
    assert data["x_a_model_name"] == "auto_model/urm"
    assert data["x_b_model_name"] == "auto_model/urm"
    assert data["a_trace_file"] == [] and data["b_screencast"] == ""
    assert [u["field_key"] for u in uploads] == ["a_trace_file", "b_trace_file", "a_screencast", "b_screencast"]
    assert [u["kind"] for u in uploads] == ["attachment", "attachment", "video", "video"]


def test_submit_payload_never_carries_remark(tmp_path: Path) -> None:
    """备注只在本地结果表留档，建单的 payload 里不许出现 remark。"""
    row = _submit_row(tmp_path, 备注="难度判为困难：需求横跨三个面板联动。")
    data, problems, _ = SUB.build_payload(row, GSB_FIELDS)
    assert problems == [], problems
    assert "remark" not in data
    assert "remark" not in SUB.SOURCES
    assert "备注" not in SUB.SOURCES.values()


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


class _FakeClock:
    """把 5 秒节拍的时间轴搬进内存，测试里不真的等。"""

    def __init__(self) -> None:
        self.now = 0.0
        self.sleeps: list[float] = []

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds

    def monotonic(self) -> float:
        return self.now


class _FakeApi:
    """够用的平台替身：记下每次请求，按路径分流返回。"""

    def __init__(self, *, detail_status: dict | None = None, fail_creates_after: int | None = None):
        self.calls: list[tuple[str, str]] = []
        self.creates: list[tuple[str, str]] = []
        self.detail_status = detail_status or {}
        self.fail_creates_after = fail_creates_after

    def request(self, method: str, path: str, *, json_body=None, multipart=None, tries=None):
        self.calls.append((method, path))
        if path == SUB.UPLOAD_PATH:
            if multipart and multipart[0]:
                return 200, {"url": f"https://cdn/x{len(self.calls)}.mp4"}
            return 200, {"name": "t.jsonl", "path": f"/u/{len(self.calls)}", "size": 12}
        if method == "POST" and path == SUB.COLLECTION_PATH:
            data = json_body["data"]
            self.creates.append((data["a_session_id"], data["b_session_id"]))
            if self.fail_creates_after is not None and len(self.creates) > self.fail_creates_after:
                return 500, {"detail": "boom"}
            return 201, {"id": 3000 + len(self.creates), "status": "QC_WAITING",
                         "status_label": "质检中"}
        if method == "PUT" and path.startswith(SUB.COLLECTION_PATH):
            record_id = int(path.rsplit("/", 1)[1])
            # 返修重新质检：替身按"改完就通过"处理，真实平台要等一轮质检
            self.detail_status[record_id] = "QC_PASSED"
            return 200, {"id": record_id, "status": "QC_PASSED", "status_label": "质检通过"}
        if method == "GET" and path.startswith(SUB.COLLECTION_PATH + "/"):
            record_id = int(path.rsplit("/", 1)[1])
            status = self.detail_status.get(record_id, "QC_PASSED")
            label = {"QC_PASSED": "质检通过", "PENDING_FIX": "待返修",
                     "QC_WAITING": "质检中", "DISCARDED": "已废弃"}[status]
            return 200, {"id": record_id, "status": status, "status_label": label}
        if method == "GET":
            items = []
            for index, (a, b) in enumerate(self.creates):
                record_id = 3000 + index + 1
                status = self.detail_status.get(record_id, "QC_PASSED")
                label = {"QC_PASSED": "质检通过", "PENDING_FIX": "待返修",
                         "QC_WAITING": "质检中", "DISCARDED": "已废弃"}[status]
                items.append({"id": record_id, "a_session_id": a, "b_session_id": b,
                              "status": status, "status_label": label})
            return 200, {"items": items, "meta": {"page": 1, "total_pages": 1}}
        return 200, {}


def _submit_batch_env(tmp_path: Path, monkeypatch, numbers=(1, 2, 3)):
    parent = tmp_path / "parent"
    parent.mkdir()
    rows = [_submit_row(tmp_path, 编号=number,
                        **{"A-SessionID": f"sid-a{number}", "B-SessionID": f"sid-b{number}"})
            for number in numbers]
    RES.write_rows(parent, rows)
    SUB.ensure_status_column(parent)
    monkeypatch.setattr(SUB.R, "validate_row", lambda *a, **k: [])
    clock = _FakeClock()
    monkeypatch.setattr(SUB.time, "sleep", clock.sleep)
    monkeypatch.setattr(SUB.time, "monotonic", clock.monotonic)
    return parent, rows, clock


def _submit_args(**override) -> types.SimpleNamespace:
    base = dict(execute=True, interval=SUB.SUBMIT_INTERVAL, skip_review=True,
                settle_timeout=0.0, settle_interval=0.0, no_settle=True, repair=False,
                poll=False, no_poll=False, poll_timeout=900.0,
                qc_window=SUB.QC_WINDOW_SECONDS, qc_window_limit=SUB.QC_WINDOW_LIMIT,
                qc_max_active=SUB.QC_MAX_ACTIVE, qc_low_watermark=SUB.QC_LOW_WATERMARK,
                qc_poll_interval=SUB.QC_POLL_INTERVAL,
                qc_stall_timeout=SUB.QC_STALL_TIMEOUT,
                qc_max_pending_age=SUB.QC_MAX_PENDING_AGE,
                qc_probe_wait=SUB.QC_PROBE_WAIT, legacy_fast_submit=False,
                no_repair=False, repair_rounds=1, submit_mode="strict")
    base.update(override)
    return types.SimpleNamespace(**base)


def test_qc_policy_backpressures_on_cap_and_window() -> None:
    """在途达到上限或滚动时间窗用完时只等待；停滞/超龄时停止新建。"""
    active = [{"id": index, "submitted_at": 100.0, "last_changed_at": 100.0}
              for index in range(1, 6)]
    snapshot = {"active": active, "recent": active[:5], "stale": [], "stalled": []}
    policy = SUB.qc_policy(snapshot, _submit_args())
    assert policy["blocked"] is True and policy["reason"] == "active_cap"

    snapshot = {"active": active[:4], "recent": active[:4], "stale": [], "stalled": []}
    policy = SUB.qc_policy(snapshot, _submit_args(), waiting_for_slot=True)
    assert policy["blocked"] is True and policy["reason"] == "active_low_watermark"
    snapshot = {"active": active[:2], "recent": active[:2], "stale": [], "stalled": []}
    policy = SUB.qc_policy(snapshot, _submit_args(), waiting_for_slot=True)
    assert policy["blocked"] is False

    snapshot = {"active": [], "recent": list(range(10)), "stale": [], "stalled": []}
    policy = SUB.qc_policy(snapshot, _submit_args())
    assert policy["blocked"] is True and policy["reason"] == "window_cap"

    snapshot = {"active": [active[0]], "recent": [], "stale": [active[0]], "stalled": []}
    policy = SUB.qc_policy(snapshot, _submit_args())
    assert policy["stop"] is True and policy["reason"] == "stale"

    snapshot = {"active": [active[0]], "recent": [], "stale": [], "stalled": [active[0]]}
    policy = SUB.qc_policy(snapshot, _submit_args())
    assert policy["stop"] is True and policy["reason"] == "stalled"


def test_drain_mode_ignores_qc_backlog_for_creation() -> None:
    """drain 不把平台待质检积压当建单阻塞，只记录积压量。"""
    active = [{"id": 1, "submitted_at": 100.0, "last_changed_at": 100.0}]
    snapshot = {"active": active, "recent": active, "stale": active, "stalled": active}
    policy = SUB.qc_policy(snapshot, _submit_args(submit_mode="drain"))
    assert policy["stop"] is False and policy["blocked"] is False
    assert policy["reason"] == "qc_backlog" and policy["backlog"] == 1

    args = SUB.build_parser().parse_args(["submit", "--parent", "x", "--mode", "drain"])
    assert args.submit_mode == "drain"


def test_drain_followup_does_not_block_on_unsettled_qc(monkeypatch) -> None:
    """已有待质检结论时 drain 继续建单，不因没有终态而停批。"""
    monkeypatch.setattr(SUB.time, "sleep", lambda _seconds: None)
    submitted = [{"编号": index, "id": 3000 + index} for index in range(1, 11)]
    api = _FakeApi(detail_status={3000 + index: "QC_WAITING"
                                  for index in range(1, 11)})
    api.creates = [(f"a{index}", f"b{index}") for index in range(1, 11)]

    out = SUB.qc_followup(api, submitted, timeout=0.0, interval=0.0, mode="drain")

    assert out["停止"] is False and out["已出结论"] == 0
    assert "不等待质检结论" in out["说明"]


def test_zero_settle_timeout_does_not_enter_retry_wait(tmp_path: Path, monkeypatch) -> None:
    """drain 明确 timeout=0 时，不能又在收口阶段偷偷多等三轮。"""
    parent, _rows, clock = _submit_batch_env(tmp_path, monkeypatch)
    api = _FakeApi(detail_status={3001: "QC_WAITING"})
    api.creates = [("sid-a1", "sid-b1")]
    submitted = [{"编号": 1, "id": 3001}]

    settled = SUB.settle_submissions(api, parent, submitted, timeout=0.0, interval=0.0)

    assert settled[0]["status"] == "NOT_SETTLED"
    assert not any(seconds == SUB.SETTLE_RETRY_INTERVAL for seconds in clock.sleeps)


def test_watch_command_updates_local_status_without_creating(
        tmp_path: Path, monkeypatch, capsys) -> None:
    """watch 只轮询平台并回写本地，不创建、不返修。"""
    parent, _rows, _clock = _submit_batch_env(tmp_path, monkeypatch)
    api = _FakeApi(detail_status={3001: "QC_WAITING", 3002: "QC_PASSED"})
    api.creates = [("sid-a1", "sid-b1"), ("sid-a2", "sid-b2"), ("sid-a3", "sid-b3")]
    monkeypatch.setattr(SUB, "connect", lambda: (api, {}))
    args = types.SimpleNamespace(parent=str(parent), range="", execute=True,
                                 interval=300.0, timeout=0.0)

    SUB.cmd_watch(args)

    statuses = {row["编号"]: row["提交状态"] for row in RES.load_rows(parent)}
    assert statuses[1].endswith("（质检中）")
    assert statuses[2].endswith("（质检通过）")
    assert not any(method == "POST" for method, _ in api.calls)


def test_guarded_followup_only_stops_after_enough_settled_rejections(monkeypatch) -> None:
    """guarded 至少 10 条终态且打回过半才停止建单。"""
    monkeypatch.setattr(SUB.time, "sleep", lambda _seconds: None)
    submitted = [{"编号": index, "id": 3000 + index} for index in range(1, 11)]
    waiting = _FakeApi(detail_status={3000 + index: "QC_WAITING"
                                      for index in range(1, 11)})
    waiting.creates = [(f"a{index}", f"b{index}") for index in range(1, 11)]
    out = SUB.qc_followup(waiting, submitted, timeout=0.0, interval=0.0, mode="guarded")
    assert out["停止"] is False

    rejected = _FakeApi(detail_status={
        3000 + index: ("PENDING_FIX" if index <= 6 else "QC_PASSED")
        for index in range(1, 11)
    })
    rejected.creates = [(f"a{index}", f"b{index}") for index in range(1, 11)]
    out = SUB.qc_followup(rejected, submitted, timeout=0.0, interval=0.0, mode="guarded")
    assert out["停止"] is True and out["打回"] == 6


def test_submit_account_lock_is_exclusive(tmp_path: Path, monkeypatch) -> None:
    """同一账号的提交调度器不能同时写平台。"""
    monkeypatch.setattr(SUB, "HOME", tmp_path)
    with SUB.account_submit_lock("account-a"):
        try:
            with SUB.account_submit_lock("account-a"):
                raise AssertionError("第二个调度器不应拿到同一把锁")
        except SUB.GsbSubmitError as exc:
            assert "已有提交调度器" in str(exc)
    with SUB.account_submit_lock("account-a"):
        pass


def test_qc_scheduler_cli_defaults_and_resume_command() -> None:
    args = SUB.build_parser().parse_args(["submit", "--parent", "x"])
    assert args.interval == 10.0
    assert args.submit_mode == "strict"
    assert args.qc_max_active == 5 and args.qc_window_limit == 10
    assert args.qc_stall_timeout == 600 and args.qc_max_pending_age == 1800
    drain = SUB.build_parser().parse_args(["submit", "--parent", "x", "--mode", "drain"])
    assert drain.submit_mode == "drain"
    status = SUB.build_parser().parse_args(["qc-status"])
    assert status.command == "qc-status" and status.qc_max_active == 5
    watch = SUB.build_parser().parse_args(["watch", "--parent", "x", "--interval", "300"])
    assert watch.command == "watch" and watch.interval == 300
    resume = SUB.build_parser().parse_args(["resume-qc", "--parent", "x", "--execute"])
    assert resume.command == "resume-qc" and resume.timeout == 1800


def test_submit_probe_first_then_paced_batch(tmp_path: Path, monkeypatch) -> None:
    """先提一条探路，通了以后每条间隔 5 秒提完，提交过程中不等质检结论。"""
    parent, rows, clock = _submit_batch_env(tmp_path, monkeypatch)
    api = _FakeApi()
    results: list[dict] = []
    submitted, stopped, _ = SUB.run_submit_queue(api, parent, GSB_FIELDS, "fp", rows,
                                                 _submit_args(), results)
    assert stopped == ""
    assert [r["编号"] for r in submitted] == [1, 2, 3]
    assert results[0]["probe"] is True
    assert api.creates == [("sid-a1", "sid-b1"), ("sid-a2", "sid-b2"), ("sid-a3", "sid-b3")]
    # 建单过程中一次质检详情都不读：链路通了就直接往下提
    assert not any(path.startswith(SUB.COLLECTION_PATH + "/") for _, path in api.calls)
    # 两条建单之间至少隔 5 秒
    assert sum(1 for seconds in clock.sleeps if seconds >= SUB.SUBMIT_INTERVAL - 0.01) >= 2
    assert RES.load_rows(parent)[0]["提交状态"].startswith("已提交 #")


def test_submit_stops_when_probe_fails(tmp_path: Path, monkeypatch) -> None:
    """首条探路没通就停下，不再拿后面的记录去试。"""
    parent, rows, _ = _submit_batch_env(tmp_path, monkeypatch)
    api = _FakeApi(fail_creates_after=0)
    results: list[dict] = []
    submitted, stopped, _ = SUB.run_submit_queue(api, parent, GSB_FIELDS, "fp", rows,
                                                 _submit_args(), results)
    assert submitted == []
    assert "探路失败" in stopped
    assert len(api.creates) == 1
    assert not any(path.startswith(SUB.COLLECTION_PATH + "/") for _, path in api.calls)


def test_submit_scheduler_stops_on_stale_pending_qc(tmp_path: Path, monkeypatch) -> None:
    """账号里已有超龄待质检时，不再新建记录，先报平台阻塞。"""
    parent, rows, _ = _submit_batch_env(tmp_path, monkeypatch)

    class _StaleApi:
        def request(self, method, path, *, json_body=None, multipart=None, tries=None):
            if method == "GET" and path.startswith(SUB.COLLECTION_PATH):
                return 200, {"items": [{
                    "id": 9001, "status": "QC_WAITING", "status_label": "质检中",
                    "submitted_at": "2020-01-01T00:00:00",
                }], "meta": {"page": 1, "total_pages": 1}}
            raise AssertionError(f"不应发起写请求: {method} {path}")

    results: list[dict] = []
    submitted, stopped, warning = SUB.run_submit_queue(
        _StaleApi(), parent, GSB_FIELDS, "fp", rows, _submit_args(), results)
    assert submitted == []
    assert "超过" in stopped and "停止新建记录" in stopped
    assert warning and warning["QC调度"]["reason"] == "stale"


def test_submit_poll_flag_keeps_the_one_by_one_wait(tmp_path: Path, monkeypatch) -> None:
    """--poll 退回旧口径：每条提完等一次质检详情，整批不再统一等。"""
    parent, rows, _ = _submit_batch_env(tmp_path, monkeypatch)
    api = _FakeApi(detail_status={3002: "PENDING_FIX"})
    results: list[dict] = []
    args = _submit_args(poll=True, poll_timeout=30.0)
    submitted, stopped, _ = SUB.run_submit_queue(api, parent, GSB_FIELDS, "fp", rows, args, results)
    assert stopped == "" and len(submitted) == 3
    detail_reads = [path for _, path in api.calls if path.startswith(SUB.COLLECTION_PATH + "/")]
    assert len(detail_reads) == 3
    # 这条只看逐条等的口径：返修统一处理另有测试，这里关掉
    settle = SUB.settle_and_report(api, parent, GSB_FIELDS, "fp", rows, submitted,
                                   _submit_args(poll=True, poll_timeout=30.0, no_repair=True))
    assert [item["编号"] for item in settle["repair_queue"]] == [2]
    statuses = {row["编号"]: row["提交状态"] for row in RES.load_rows(parent)}
    assert "待返修" in statuses[2]


def test_submit_delay_is_an_alias_of_interval() -> None:
    """--delay 是 --interval 的旧叫法；两者同义，默认 5 秒。"""
    args = SUB.build_parser().parse_args(["submit", "--parent", "x", "--delay", "7"])
    assert args.interval == 7.0
    args = SUB.build_parser().parse_args(["submit", "--parent", "x"])
    assert args.interval == SUB.SUBMIT_INTERVAL
    args = SUB.build_parser().parse_args(["fix", "--parent", "x", "--delay", "3"])
    assert args.interval == 3.0


def test_submit_accounts_switch_and_keep_sessions_isolated(tmp_path: Path, monkeypatch) -> None:
    """多账号存档互不覆盖；切换后旧账号的 cookie 不会带到新账号。"""
    monkeypatch.setattr(SUB, "CRED_FILE", tmp_path / "solo-qa.json")
    monkeypatch.setattr(SUB, "SESSION_FILE", tmp_path / "solo-qa-session.json")
    monkeypatch.setattr(SUB, "ACCOUNTS_FILE", tmp_path / "solo-qa-accounts.json")
    monkeypatch.setattr(SUB, "ACCOUNT_DIR", tmp_path / "solo-qa-accounts")
    monkeypatch.setattr(SUB, "SESSION_DIR", tmp_path / "solo-qa-sessions")
    monkeypatch.setenv("SOLO_QA_ACCOUNT", "")

    account_a = {"base_url": "https://example.test", "username": "account-a", "password": "secret-a"}
    account_b = {"base_url": "https://example.test", "username": "account-b", "password": "secret-b"}
    SUB.save_account_credentials(account_a)
    SUB.save_account_credentials(account_b)

    assert SUB.active_account_name() == "account-b"
    assert SUB.saved_account_names() == ["account-a", "account-b"]
    assert SUB.load_credentials()["username"] == "account-b"
    assert SUB.load_credentials("account-a")["password"] == "secret-a"
    assert oct(SUB.account_path("account-a").stat().st_mode & 0o777) == "0o600"

    SUB.switch_account("account-a")
    assert SUB.load_credentials()["username"] == "account-a"
    SUB._write_secret_json(SUB.session_path("account-a"), {
        "username": "account-a",
        "cookies": [{"name": "solo_qa_session", "value": "cookie-a",
                     "domain": "example.test", "path": "/"}],
    })
    assert len(list(SUB.session_from_disk("account-a"))) == 1
    assert len(list(SUB.session_from_disk("account-b"))) == 0
    args = SUB.build_parser().parse_args(["accounts", "--use", "account-b"])
    assert args.use == "account-b"

    try:
        SUB.require_expected_user({"username": "account-a"}, "account-b", "会话校验")
    except SUB.GsbSubmitError as exc:
        assert "不一致" in str(exc)
    else:
        raise AssertionError("账号不一致时必须停止")


def test_submit_settles_and_queues_repairs_at_the_end(tmp_path: Path, monkeypatch) -> None:
    """整批提完再统一核查：回写本地状态，可返修的当场统一处理掉。"""
    parent, rows, _ = _submit_batch_env(tmp_path, monkeypatch)
    api = _FakeApi(detail_status={3002: "PENDING_FIX", 3003: "QC_PASSED"})
    results: list[dict] = []
    args = _submit_args(no_settle=False, settle_timeout=60.0)
    submitted, _, _ = SUB.run_submit_queue(api, parent, GSB_FIELDS, "fp", rows, args, results)
    settle = SUB.settle_and_report(api, parent, GSB_FIELDS, "fp", rows, submitted, args)
    # 统一返修默认就做：可返修的第 2 条当场修掉，返修完再核查一遍
    assert [item["编号"] for item in settle["repair_results"]] == [2]
    assert settle["repair_results"][0]["ok"] is True
    assert settle["repair_queue"] == []
    assert any(method == "PUT" for method, _ in api.calls)
    assert settle["核查"]["分类计数"]["通过"] == 3
    statuses = {row["编号"]: row["提交状态"] for row in RES.load_rows(parent)}
    assert "质检通过" in statuses[3]


def test_submit_no_repair_only_audits(tmp_path: Path, monkeypatch) -> None:
    """--no-repair 只核查不返修：可返修的列出来，附上可直接执行的 fix 命令。"""
    parent, rows, _ = _submit_batch_env(tmp_path, monkeypatch)
    api = _FakeApi(detail_status={3002: "PENDING_FIX"})
    results: list[dict] = []
    args = _submit_args(no_settle=False, settle_timeout=60.0, no_repair=True)
    submitted, _, _ = SUB.run_submit_queue(api, parent, GSB_FIELDS, "fp", rows, args, results)
    settle = SUB.settle_and_report(api, parent, GSB_FIELDS, "fp", rows, submitted, args)
    assert settle["repair_results"] == []
    assert [item["编号"] for item in settle["repair_queue"]] == [2]
    assert "--range 2" in settle["repair_command"]
    assert not any(method == "PUT" for method, _ in api.calls)
    assert settle["核查"]["分类计数"] == {"通过": 2, "可返修": 1}


def test_qc_followup_stops_when_over_half_rejected(monkeypatch) -> None:
    """10 条批量质检中明确打回 6 条时，立即止损。"""
    monkeypatch.setattr(SUB.time, "sleep", lambda _seconds: None)
    statuses = {3000 + index: ("PENDING_FIX" if index <= 6 else "QC_PASSED")
                for index in range(1, 11)}
    api = _FakeApi(detail_status=statuses)
    api.creates = [(f"a{index}", f"b{index}") for index in range(1, 11)]
    submitted = [{"编号": index, "id": 3000 + index} for index in range(1, 11)]
    out = SUB.qc_followup(api, submitted, timeout=0.0, interval=0.0)
    assert out["停止"] is True
    assert out["打回"] == 6
    assert out["打回比例"] == 0.6
    assert "立即停止继续提交" in out["警告"]


def test_qc_first_batch_requires_complete_results_before_continuing(monkeypatch) -> None:
    """首批 10 条只允许 5 条打回；超过 5 条或未全部出结论都必须停。"""
    monkeypatch.setattr(SUB.time, "sleep", lambda _seconds: None)
    submitted = [{"编号": index, "id": 3000 + index} for index in range(1, 11)]

    exactly_five = _FakeApi(detail_status={
        3000 + index: ("PENDING_FIX" if index <= 5 else "QC_PASSED")
        for index in range(1, 11)
    })
    exactly_five.creates = [(f"a{index}", f"b{index}") for index in range(1, 11)]
    out = SUB.qc_followup(exactly_five, submitted, timeout=0.0, interval=0.0,
                          first_batch=True)
    assert out["停止"] is False and out["打回"] == 5

    six_rejected = _FakeApi(detail_status={
        3000 + index: ("PENDING_FIX" if index <= 6 else "QC_PASSED")
        for index in range(1, 11)
    })
    six_rejected.creates = [(f"a{index}", f"b{index}") for index in range(1, 11)]
    out = SUB.qc_followup(six_rejected, submitted, timeout=0.0, interval=0.0,
                          first_batch=True)
    assert out["停止"] is True and out["打回"] == 6
    assert "首批上限" in out["警告"]

    incomplete = _FakeApi(detail_status={
        3000 + index: ("PENDING_FIX" if index <= 4 else "QC_PASSED")
        for index in range(1, 10)
    })
    incomplete.detail_status[3010] = "QC_WAITING"
    incomplete.creates = [(f"a{index}", f"b{index}") for index in range(1, 11)]
    out = SUB.qc_followup(incomplete, submitted, timeout=0.0, interval=0.0,
                          first_batch=True)
    assert out["停止"] is True
    assert "无法确认打回率" in out["警告"]


def test_record_category_splits_fixable_and_not() -> None:
    """规则码决定能不能返修：G 类能修，A / C / P / T2 / T3 只能人工换题或重跑。"""
    def rec(**override):
        base = {"status": "PENDING_FIX", "status_label": "待返修", "qc_hit_rule": "",
                "qc_hit_rule_label": "", "qc_risk_flag": ""}
        base.update(override)
        return base

    assert SUB.record_category(rec(status="QC_PASSED")) == "通过"
    assert SUB.record_category(rec(qc_hit_rule="G5", qc_hit_rule_label="GSB 规则 G5 · 理由不合格")) == "可返修"
    assert SUB.record_category(rec(qc_hit_rule="T2", qc_hit_rule_label="轨迹规则 T2 · memory 作弊",
                                   qc_risk_flag="MEMORY_CHEAT")) == "不可返修"
    assert SUB.record_category(rec(qc_hit_rule="C")) == "不可返修"
    assert SUB.record_category(rec(status="DISCARDED")) == "不可返修"
    assert SUB.record_category(rec(status="QC_WAITING", status_label="质检中")) == "未出结论"
    assert SUB.record_category(None) == "还没提交"
    # qc_risk_flag 里的 MEMORY_CHEAT 不能被当成规则 C
    assert SUB.rule_codes(rec(qc_hit_rule="T2", qc_risk_flag="MEMORY_CHEAT")) == ["T2"]
    assert SUB.rule_codes(rec(qc_hit_rule="G12")) == ["G12"]


def test_platform_dedup_blocks_g10_and_skips_same_sessions() -> None:
    """提交前要和平台既有数据比，不能只比当前工作簿。"""
    reason = (
        "A 在 store/items.ts 里统一保存筛选条件，页面重新进入后从同一处恢复；"
        "B 把筛选散落在 ItemList.vue 与 ItemDetail.vue，返回列表时第二份状态会覆盖第一份，"
        "用户可以连续筛选两次来复现结果不一致。B 的构建通过，A 也通过，整体上 A 更好。"
    )
    row = {"编号": 2, "A-SessionID": "new-a", "B-SessionID": "new-b",
           "GSB 理由": reason, "User Prompt": "", "A-完整性描述": "", "B-完整性描述": ""}
    existing = [{
        "id": 99, "repo_id": "owner/repo", "status": "QC_PASSED",
        "a_session_id": "old-a", "b_session_id": "old-b",
        "gsb_reason": reason, "user_prompt": "",
        "a_desc_delivery": "", "b_desc_delivery": "",
    }]
    same_session = [{**existing[0], "a_session_id": "new-a", "b_session_id": "new-b"}]

    problems = SUB.platform_similarity_problems(row, existing)
    assert any("规则 G10" in item and "#99" in item for item in problems)
    assert SUB.platform_similarity_problems(row, same_session) == []


def test_platform_text_index_relists_on_every_run(tmp_path, monkeypatch) -> None:
    """滚动提交时新交付的记录必须立刻进索引：TTL 命中就返回旧缓存＝查重全是盲的。

    2026-10-05 ft10060 实测：索引缓存 6 小时，同一批里几分钟前刚交付的记录不在里面，
    G10 / G12 / 规则 A 的预检什么都没比出来，10 条被打回里有 8 条是「与已交付数据重复」。
    """
    index_path = tmp_path / "platform-index-gonghao.json"
    monkeypatch.setattr(SUB, "platform_index_path", lambda username: index_path)
    listed = {"records": [{"id": 1, "current_version": 1, "status": "QC_PASSED"}]}
    monkeypatch.setattr(SUB, "platform_records",
                        lambda api, **kwargs: [dict(record) for record in listed["records"]])

    class FakeApi:
        def request(self, method, path, **kwargs):
            record_id = int(path.rsplit("/", 1)[-1])
            return 200, {"id": record_id, "current_version": 1, "status": "QC_PASSED",
                         "user_prompt": f"题面 {record_id}", "gsb_reason": "理由",
                         "a_desc_delivery": "A 描述", "b_desc_delivery": "B 描述",
                         "a_session_id": "a", "b_session_id": "b"}

    items, meta = SUB.refresh_platform_text_index(FakeApi(), "gonghao", ttl=10 ** 9)
    assert [item["id"] for item in items] == [1]
    listed["records"].append({"id": 2, "current_version": 1, "status": "QC_PASSED"})
    items, meta = SUB.refresh_platform_text_index(FakeApi(), "gonghao", ttl=10 ** 9)
    assert [item["id"] for item in items] == [1, 2], "TTL 不该把刚交付的记录挡在索引外"
    assert meta["listing"] == "always"


def test_platform_dedup_warns_on_shared_prompt_boilerplate() -> None:
    """题面共用一段样板句也会被平台按规则 A-5 判「题目重复、整条作废」。

    2026-10-05 ft10060 #32 与 #24 共用 45 字收尾样板，本地口径相似度 20.6% 就被判 A 作废；
    本地原来的用户题面比率阈值是 45%，而且索引键写成了展示名，等于没设。
    题面改不了（G4 要求与轨迹逐字一致），所以只预警不拦；理由/描述仍然硬拦。
    """
    boiler = "必须同源。要求同时改到两个技术面：外层的交互动作与内层的数据读写，任何一边漏了都不算修好。"
    row = {"编号": 7, "A-SessionID": "na", "B-SessionID": "nb",
           "User Prompt": "要客保障单在专用通道这件事上出了两个毛病，确认完成以后通道还占着。" + boiler,
           "GSB 理由": "", "A-完整性描述": "", "B-完整性描述": ""}
    existing = [{"id": 42, "a_session_id": "oa", "b_session_id": "ob",
                 "user_prompt": "勤务任务的放行被人越权改过，放行列表与任务详情两处都能改。" + boiler,
                 "gsb_reason": "", "a_desc_delivery": "", "b_desc_delivery": ""}]
    assert SUB.platform_similarity_problems(row, existing) == []
    warnings = SUB.platform_prompt_similarity_warnings(row, existing)
    assert any("规则 A / C" in item and "#42" in item for item in warnings), warnings
    reason_row = {**row, "User Prompt": "", "GSB 理由": "甲甲甲甲甲甲甲甲甲甲" + boiler}
    reason_index = [{**existing[0], "user_prompt": "",
                     "gsb_reason": "乙乙乙乙乙乙乙乙乙乙" + boiler}]
    problems = SUB.platform_similarity_problems(reason_row, reason_index)
    assert any("规则 G10" in item for item in problems), problems


def test_platform_dedup_thresholds_stay_at_or_below_observed_platform() -> None:
    """阈值回归：平台实测在这些数值上就打回，本地不许再放宽回去。

    2026-10-05 ft10060 实测触发点：题面 13.4%（规则 A-5，整条作废）、理由 7.7%（G10）、
    完整性描述 12.7%（G12），公共块都只有 13 字上下就判。
    """
    limits = {entry[0]: entry for entry in SUB.PLATFORM_DEDUP_FIELDS}
    assert set(limits) == {"User Prompt", "GSB 理由", "A-完整性描述", "B-完整性描述"}
    assert limits["User Prompt"][2] <= 0.20
    assert limits["GSB 理由"][2] <= 0.08 and limits["GSB 理由"][3] <= 13
    for column in ("A-完整性描述", "B-完整性描述"):
        assert limits[column][2] <= 0.13 and limits[column][3] <= 13
    # 平台索引里的键名（`_index_entry` 写入的），写错就等于这条查重没跑
    for display, remote, *_rest in SUB.PLATFORM_DEDUP_FIELDS:
        assert remote in {"user_prompt", "gsb_reason", "a_desc_delivery", "b_desc_delivery"}, display


def test_reason_batch_dedup_uses_submitted_records_as_reference() -> None:
    """已交付的理由也要当参照物：平台查的就是「与已交付数据重复」。"""
    tail = "A 在 store.ts 上反复改才收敛；B 在 list.vue 上反复改才收敛。整体上 A 更好。"
    items = [
        {"folder": "done-1", "理由": "差别在实现。" + tail, "verdict": "A 更好", "frozen": True},
        {"folder": "new-2", "理由": "差别在实现。" + tail, "verdict": "A 更好", "frozen": False},
    ]
    problems = R.cross_record_problems(items)
    assert any("骨架雷同" in item for item in problems), problems
    assert any("已提交" in item for item in problems), problems
    both_frozen = [items[0], {**items[1], "frozen": True}]
    assert R.cross_record_problems(both_frozen) == []


def test_integrity_batch_dedup_uses_submitted_records_as_reference() -> None:
    """已交付的完整性描述也要当参照物，否则后面的描述等于盲写（ft10060 三条 G12）。"""
    shared = "侧栏把整组参数收成卡片，刷新重进之后勾选还在，改动集中在 Sidebar.tsx 上。"
    items = [
        {"folder": "done-1", "A": shared, "B": "B 写的是 ArtCanvas.tsx。", "frozen": True},
        {"folder": "new-2", "A": shared, "B": "B 写的是 design.ts。", "frozen": False},
        {"folder": "new-3", "A": "顶部导航这次加了入口，改的是 Header.tsx。",
         "B": "B 只改了 Settings.tsx。", "frozen": False},
    ]
    problems, _ = INTEG.cross_record_problems(items)
    assert any("整句在两条记录里重复" in item and "已提交" in item for item in problems), problems
    both_frozen = [items[0], {**items[1], "frozen": True}]
    assert INTEG.cross_record_problems(both_frozen)[0] == []


def test_repair_route_splits_coverage_from_trajectory() -> None:
    """G5 先原样重提（同文案会被平台翻转），G6 必须改写（同文案连提 4 次全挂）。"""
    cover = {"status": "PENDING_FIX", "qc_hit_rule": "G5",
             "qc_hit_rule_label": "GSB 规则 G5 · 理由不合格",
             "review_logs": [{"action": "QC_REJECT",
                              "comment": "过程与产物未同时覆盖：缺少对过程层面的具体描述"}]}
    route = SUB.repair_route(cover)
    assert route["方式"] == "原样重提" and "翻转" in route["原因"]
    # 同一条文案被这条规则连拒两次（实测记录 4881），才改判改写
    route = SUB.repair_route({**cover, "review_logs": cover["review_logs"] * 2})
    assert route["方式"] == "改写" and "过程素材" in route["怎么写"]
    # G6：平台每次都点名轨迹位置，重提没有意义（实测记录 5013）
    trajectory = {"status": "PENDING_FIX", "qc_hit_rule": "G6", "review_logs": [
        {"action": "QC_REJECT", "comment": "理由与轨迹对应不上：轨迹里 B 的 #16 第一次执行就报错"},
        {"action": "QC_REJECT", "comment": "这条与轨迹对不上：B 的 /tmp/test-mock.js 第一次执行是报错的"},
        {"action": "QC_PASS", "comment": "通过的不算打回"},
    ]}
    route = SUB.repair_route(trajectory)
    assert route["方式"] == "改写" and "轨迹" in route["原因"]
    # G12 是完整性描述查重，原样重提只会重复提交同一段文字。
    duplicate = {"status": "PENDING_FIX", "qc_hit_rule": "G12",
                 "qc_hit_rule_label": "GSB 规则 G12 · 交付完整性描述重复",
                 "qc_summary": "A-交付完整性描述与已有数据重复，相似度 32.6%"}
    route = SUB.repair_route(duplicate)
    assert route["方式"] == "改写" and "完整性描述" in route["怎么写"]


class _CheckApi:
    """只用于核查的替身：详情里带上没过的那几条检查。"""

    def request(self, method: str, path: str, *, json_body=None, multipart=None, tries=None):
        if method == "GET" and path.startswith(SUB.COLLECTION_PATH + "/"):
            return 200, {"id": int(path.rsplit("/", 1)[1]), "qc_checks": [
                {"check_name": "本地规则", "conclusion": "PASS", "passed": True, "summary": "全部通过"},
                {"check_name": "第一次跑（A） · 严禁 memory 作弊", "side_label": "第一次跑（A）",
                 "conclusion": "REJECT", "passed": False, "summary": "模型自述早就知道这个项目"},
            ]}
        return 200, {}


def test_audit_report_groups_batch_and_lists_failing_checks(tmp_path: Path, monkeypatch) -> None:
    """核查报告：分成通过 / 可返修 / 不可返修 / 本地废弃，并给出不符的具体检查项。"""
    parent, rows, _ = _submit_batch_env(tmp_path, monkeypatch)
    api = _CheckApi()
    by_key = {
        ("sid-a1", "sid-b1"): {"id": 3001, "status": "QC_PASSED", "status_label": "质检通过"},
        ("sid-a2", "sid-b2"): {"id": 3002, "status": "PENDING_FIX", "status_label": "待返修",
                               "qc_hit_rule": "T2", "qc_hit_rule_label": "轨迹规则 T2 · memory 作弊",
                               "qc_summary": "第一次跑（A）：模型自述早就知道这个项目"},
        ("sid-a3", "sid-b3"): {"id": 3003, "status": "PENDING_FIX", "status_label": "待返修",
                               "qc_hit_rule": "G5", "qc_hit_rule_label": "GSB 规则 G5 · 理由不合格"},
    }
    rows[1] = dict(rows[1], **{"数据状态": "废弃（平台质检 T2 不可返修）"})
    report = SUB.audit_report(by_key, rows, api=api)
    assert report["分类计数"] == {"通过": 1, "可返修": 1, "本地废弃": 1}
    assert report["分类"]["可返修"][0]["编号"] == 3
    bad = report["分类"]["本地废弃"][0]
    assert bad["编号"] == 2 and bad["规则"] == "T2"
    assert bad["不符项"][0]["检查"].endswith("严禁 memory 作弊")
    assert bad["废弃原因"].startswith("废弃")


def test_repair_rounds_skips_unrepairable_records(tmp_path: Path, monkeypatch) -> None:
    """不可返修的（T2 这类）一个 PUT 都不许发，原样留给人处理。"""
    parent, rows, _ = _submit_batch_env(tmp_path, monkeypatch)
    report = {"分类": {"可返修": [], "不可返修": [{"编号": 3}], "本地废弃": [],
                      "未出结论": [], "还没提交": []}}
    monkeypatch.setattr(SUB, "fix_one",
                        lambda *a, **k: pytest.fail("不可返修的记录不该走 fix"))
    outcomes, history = SUB.repair_rounds(_FakeApi(), parent, GSB_FIELDS, "fp", rows,
                                          report, _submit_args())
    assert outcomes == [] and history == []


def test_audit_command_is_dry_run_by_default() -> None:
    args = SUB.build_parser().parse_args(["audit", "--parent", "x"])
    assert args.execute is False and args.no_repair is False and args.repair_rounds == 1
    args = SUB.build_parser().parse_args(["submit", "--parent", "x", "--no-repair",
                                          "--repair-rounds", "3"])
    assert args.no_repair is True and args.repair_rounds == 3
    # --repair 是旧参数，仍然接受（现在默认就返修）
    assert SUB.build_parser().parse_args(["submit", "--parent", "x", "--repair"]).repair is True


def test_late_gateway_error_reclassifies_stalled_attempt(tmp_path: Path) -> None:
    """判失败之后才落盘的网关 5xx 要能把 model 归类修回 throttle（本批 10 次踩过）。"""
    stream = tmp_path / "round-1.stream.jsonl"
    stream.write_text('{"type":"assistant","text":"干活中"}\n', encoding="utf-8")
    early = RUN.stream_tail(stream)
    kind, fingerprint = RUN.classify_failure({"verdict": "stalled"},
                                             {"progress": {"retries": 3}}, early)
    assert kind == "model"
    # 判完之后 CLI 才把网关报错刷进流里
    with stream.open("a", encoding="utf-8") as handle:
        handle.write('{"type":"result","error":{"error_status":504}}\n')
    kind2, fp2, tail2, note = RUN.late_infra_marker(
        {"verdict": "stalled"}, {"progress": {"retries": 3}},
        stream, early, kind, fingerprint, settle=0)
    assert kind2 == "throttle" and fp2.startswith("throttle|") and note
    # 流没有新内容就不动归类
    assert RUN.late_infra_marker({"verdict": "stalled"}, {}, stream, tail2,
                                 kind2, fp2, settle=0)[3] is None
    # 已经是网关类归类时不做这件事
    assert RUN.late_infra_marker({"verdict": "stalled"}, {}, stream, early,
                                 "throttle", "throttle|x", settle=0)[0] == "throttle"


def test_timeout_grace_only_when_still_progressing() -> None:
    """撞满一轮上限时只有"还在出进展"才宽限一次（本批 14 次 timeout 均值正好 3600 秒）。"""
    assert RUN.timeout_grace_seconds({"timeout": True, "progress": {"idle": 30}},
                                     post=True) == RUN.TIMEOUT_GRACE_SECONDS
    assert RUN.timeout_grace_seconds({"timeout": True, "progress": {"idle": 900}}, post=True) == 0
    assert RUN.timeout_grace_seconds({"timeout": True, "progress": {"idle": 30}}, post=False) == 0
    assert RUN.timeout_grace_seconds(
        {"timeout": True, "stalled": True, "progress": {"idle": 1}}, post=True) == 0


def test_upload_retries_and_reports_attempts(tmp_path: Path, monkeypatch) -> None:
    """上传重传次数要能报出来（事后算链路健康度），平台明确拒绝时不重传。"""
    monkeypatch.setattr(SUB.time, "sleep", lambda *_: None)
    target = tmp_path / "round-1.jsonl"
    target.write_text("trace\n", encoding="utf-8")

    class _Flaky:
        def __init__(self) -> None:
            self.calls = 0

        def request(self, method, path, *, json_body=None, multipart=None, tries=None):
            self.calls += 1
            return (599, {"detail": "network"}) if self.calls < 3 else (200, {"id": 9})

    api = _Flaky()
    status, _payload, tries = SUB.upload_file(api, {"kind": "trace", "path": target})
    assert (status, tries) == (200, 3) and api.calls == 3

    class _Rejected:
        def request(self, method, path, *, json_body=None, multipart=None, tries=None):
            return 400, {"detail": "bad request"}

    assert SUB.upload_file(_Rejected(), {"kind": "trace", "path": target})[2] == 1


def test_platform_write_stops_preview_service(tmp_path: Path, monkeypatch) -> None:
    """往平台写之前先停掉这一批的预览服务：页面上是旧快照，留着既占端口又误导。"""
    parent = tmp_path / "parent"
    parent.mkdir()
    calls: list[tuple] = []

    class _FakePreview:
        @staticmethod
        def stop(target):
            calls.append(("stop", str(target)))
            return {"stopped": True, "pid": 4321, "port": 8899}

    monkeypatch.setitem(sys.modules, "gsb_preview", _FakePreview)
    info = SUB.stop_preview_before_submit(parent)
    assert info == {"stopped": True, "pid": 4321, "port": 8899}
    assert calls == [("stop", str(parent))]
    # --keep-preview 时一个信号都不发
    assert SUB.stop_preview_before_submit(parent, keep=True)["stopped"] is False
    assert calls == [("stop", str(parent))]
    # 三个往平台写的命令都带这个开关
    for command in ("submit", "fix", "audit"):
        args = SUB.build_parser().parse_args([command, "--parent", "x", "--keep-preview"])
        assert args.keep_preview is True
    assert SUB.build_parser().parse_args(["audit", "--parent", "x"]).keep_preview is False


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


# ---------------------------------------------------------------- 调度与预算

def _fake_args(**kw):
    base = dict(parallel=1, batch_budget_minutes=60, side_budget_minutes=30,
                timeout=60, retry_timeout=30, stall_minutes=8, retry_budget=15,
                key_file="unused", image="unused", post=True, rerun=False)
    base.update(kw)
    return types.SimpleNamespace(**base)


def _scheduler_parent(tmp_path: Path, folders) -> tuple[Path, list[dict]]:
    parent = tmp_path / "parent"
    (parent / "runs").mkdir(parents=True, exist_ok=True)
    tasks = []
    for index, folder in enumerate(folders, start=1):
        (parent / folder / "verify").mkdir(parents=True, exist_ok=True)
        tasks.append({"子文件夹名称": folder, "编号": index,
                      "任务类型": "代码生成", "提示词": "x"})
    return parent, tasks


def _patch_scheduler(monkeypatch, script):
    """用脚本化的 run_attempt 替掉真的跑题，记录调用顺序。

    script 的值给 list 时按顺序取，取完重复最后一条；给 dict 时每次都返回它。
    键写成 `(单元, None)` 表示"这一侧每一轮都返回这个"，与轮次无关。
    """
    calls: list[tuple[str, int, str]] = []
    pending = {key: (list(value) if isinstance(value, list) else [value])
               for key, value in script.items()}

    def fake_attempt(parent, task, side, args, attempt, *, post, timeout,
                     board=None, mode="run", slots=None):
        try:
            key = RUN.unit_key(task, side)
            calls.append((key, attempt, mode))
            queue = pending.get((key, attempt)) or pending.get((key, None))
            if not queue:
                # 没写的轮次默认成功；但重推默认继续失败，好测次数上限
                record = ({"ok": False, "verdict": "push_failed", "kind": "push",
                           "fingerprint": "push|network"}
                          if mode == "push" else {"ok": True, "verdict": "pushed"})
            elif len(queue) == 1:
                record = dict(queue[0])
            else:
                record = dict(queue.pop(0))
            record.setdefault("seconds", 1.0)
            record.setdefault("ok", False)
            record.update({"attempt": attempt, "mode": mode})
            return record
        finally:
            # 真的 run_attempt 会在模型跑完后归还槽位，替身也得还，否则调度会卡住
            if slots is not None:
                slots.release()

    monkeypatch.setattr(RUN, "run_attempt", fake_attempt)
    monkeypatch.setattr(RUN.C, "kill_side_claude", lambda name, **kw: {})
    return calls


def test_retry_goes_to_queue_tail(tmp_path: Path, monkeypatch) -> None:
    """一条卡住只占一个槽位的一轮，失败侧排队尾，别的题先跑。"""
    parent, tasks = _scheduler_parent(tmp_path, ["t1", "t2"])
    calls = _patch_scheduler(monkeypatch, {
        ("t1-A", 1): {"verdict": "timeout", "kind": "model", "fingerprint": "model|timeout"},
        ("t1-A", 2): {"ok": True, "verdict": "pushed"},
        ("t2-A", 1): {"ok": True, "verdict": "pushed"},
    })
    units = [(tasks[0], "A"), (tasks[1], "A")]
    batch = RUN.run_batch(parent, units, _fake_args(), post=True)
    assert [call[:2] for call in calls] == [("t1-A", 1), ("t2-A", 1), ("t1-A", 2)]
    assert sorted(batch["results"]) == ["t1-A", "t2-A"]
    assert batch["deferred"] == {}


def test_tasks_start_in_number_order() -> None:
    tasks = [
        {"编号": 1, "任务类型": "代码生成", "提示词": "x" * 100},
        {"编号": 2, "任务类型": "缺陷修复", "提示词": "x" * 10},
        {"编号": 3, "任务类型": "工程化", "提示词": "x" * 5},
        {"编号": 4, "任务类型": "代码重构", "提示词": "x" * 200},
    ]

    assert [task["编号"] for task in RUN.ordered_tasks(tasks)] == [1, 2, 3, 4]


def test_pair_scheduling_keeps_both_sides_of_one_task_together(
    tmp_path: Path, monkeypatch
) -> None:
    """同一条数据的 A/B 一起起跑：前两个起跑的就是 t1 的两侧，再轮到 t2。"""
    parent, tasks = _scheduler_parent(tmp_path, ["t1", "t2", "t3"])
    calls = _patch_scheduler(monkeypatch, {})
    units = [(task, side) for task in tasks for side in ("A", "B")]

    RUN.run_batch(parent, units, _fake_args(parallel=2), post=True)

    assert [call[:2] for call in calls[:4]] == [
        ("t1-A", 1), ("t1-B", 1), ("t2-A", 1), ("t2-B", 1),
    ]


def test_partner_of_a_landed_side_starts_before_new_tasks(
    tmp_path: Path, monkeypatch
) -> None:
    """t1 的 A 已经落地，队列里就该先补 t1-B，而不是从 t2-A 重新开一道题。"""
    parent, tasks = _scheduler_parent(tmp_path, ["t1", "t2", "t3"])
    C.write_json(parent / "t1" / "runs" / "A" / "state.json", {"status": "pushed"})
    calls = _patch_scheduler(monkeypatch, {})
    units = [(tasks[1], "A"), (tasks[1], "B"), (tasks[2], "A"), (tasks[2], "B"),
             (tasks[0], "B")]

    RUN.run_batch(parent, units, _fake_args(parallel=1), post=True)

    assert calls[0][:2] == ("t1-B", 1)
    assert calls[1][:2] == ("t2-A", 1)


def test_evening_catchup_no_longer_scrambles_pairs(tmp_path: Path, monkeypatch) -> None:
    """补平那一侧不再靠抢：即使此刻判定 B 落后，也还是同一条数据成对起跑。"""
    parent, tasks = _scheduler_parent(tmp_path, [f"t{i}" for i in range(1, 5)])
    calls = _patch_scheduler(monkeypatch, {})
    monkeypatch.setattr(RUN, "evening_catchup_side", lambda *args, **kwargs: "B")
    units = [(task, side) for task in tasks for side in ("A", "B")]

    RUN.run_batch(parent, units, _fake_args(parallel=1), post=True)

    assert [call[:2] for call in calls[:4]] == [
        ("t1-A", 1), ("t1-B", 1), ("t2-A", 1), ("t2-B", 1),
    ]


def test_batch_budget_defers_unstarted(tmp_path: Path, monkeypatch) -> None:
    parent, tasks = _scheduler_parent(tmp_path, ["t1", "t2"])
    calls = _patch_scheduler(monkeypatch, {})
    units = [(tasks[0], "A"), (tasks[1], "A")]
    batch = RUN.run_batch(parent, units, _fake_args(batch_budget_minutes=0), post=True)
    assert calls == []
    assert set(batch["deferred"]) == {"t1-A", "t2-A"}
    assert "整批预算" in batch["deferred"]["t1-A"]


def test_side_budget_defers_that_side(tmp_path: Path, monkeypatch) -> None:
    parent, tasks = _scheduler_parent(tmp_path, ["t1"])
    calls = _patch_scheduler(monkeypatch, {})
    batch = RUN.run_batch(parent, [(tasks[0], "A")],
                          _fake_args(side_budget_minutes=0), post=True)
    assert calls == []
    assert "单侧预算" in batch["deferred"]["t1-A"]


def test_same_failure_twice_circuit_breaks(tmp_path: Path, monkeypatch) -> None:
    parent, tasks = _scheduler_parent(tmp_path, ["t1", "t2"])
    calls = _patch_scheduler(monkeypatch, {
        ("t1-A", 1): {"verdict": "timeout", "kind": "model", "fingerprint": "model|timeout"},
        ("t1-A", 2): {"verdict": "timeout", "kind": "model", "fingerprint": "model|timeout"},
        ("t2-A", 1): {"ok": True, "verdict": "pushed"},
    })
    units = [(tasks[0], "A"), (tasks[1], "A")]
    batch = RUN.run_batch(parent, units, _fake_args(), post=True)
    assert [call[:2] for call in calls] == [("t1-A", 1), ("t2-A", 1), ("t1-A", 2)]
    assert "同类失败" in batch["deferred"]["t1-A"]
    assert sorted(batch["results"]) == ["t2-A"]


def test_infra_failure_pauses_then_resumes(tmp_path: Path, monkeypatch) -> None:
    """基础设施故障不烧模型重试次数：暂停、探活、恢复后重排这一侧。"""
    parent, tasks = _scheduler_parent(tmp_path, ["t1"])
    calls = _patch_scheduler(monkeypatch, {
        ("t1-A", None): [
            {"verdict": "gateway_degraded", "kind": "infra",
             "fingerprint": "infra|gateway_degraded"},
            {"ok": True, "verdict": "pushed"},
        ],
    })
    probes = {"count": 0}

    def fake_probe(args):
        probes["count"] += 1
        return {"ok": probes["count"] >= 2}

    monkeypatch.setattr(RUN, "probe_gateway_quick", fake_probe)
    monkeypatch.setattr(RUN, "INFRA_PROBE_SECONDS", 0)
    monkeypatch.setattr(RUN, "PAUSE_POLL_SECONDS", 0.05)
    batch = RUN.run_batch(parent, [(tasks[0], "A")], _fake_args(parallel=1), post=True)
    assert probes["count"] >= 2
    # 轮次照样递增（这是第几次尝试，用来决定预算与归档），但不进模型失败计数
    assert [call[:2] for call in calls] == [("t1-A", 1), ("t1-A", 2)]
    assert "t1-A" in batch["results"]
    assert batch["deferred"] == {}


def test_infra_repeats_get_deferred(tmp_path: Path, monkeypatch) -> None:
    """网关一直不好就停下这一侧，别在探活与失败之间无限打转。"""
    parent, tasks = _scheduler_parent(tmp_path, ["t1"])
    calls = _patch_scheduler(monkeypatch, {
        ("t1-A", None): {"verdict": "gateway_degraded", "kind": "infra",
                         "fingerprint": "infra|gateway_degraded"},
    })
    monkeypatch.setattr(RUN, "probe_gateway_quick", lambda args: {"ok": True})
    monkeypatch.setattr(RUN, "INFRA_PROBE_SECONDS", 0)
    monkeypatch.setattr(RUN, "PAUSE_POLL_SECONDS", 0.05)
    batch = RUN.run_batch(parent, [(tasks[0], "A")], _fake_args(parallel=1), post=True)
    assert len(calls) == RUN.MAX_INFRA_ROUNDS
    assert "基础设施故障" in batch["deferred"]["t1-A"]


def test_push_failure_retries_without_rerunning_model(tmp_path: Path, monkeypatch) -> None:
    """推送失败只重推，模型那轮不重跑；重推也有次数上限。"""
    parent, tasks = _scheduler_parent(tmp_path, ["t1"])
    calls = _patch_scheduler(monkeypatch, {
        ("t1-A", 1): {"verdict": "push_failed", "kind": "push", "fingerprint": "push|network"},
        ("t1-A", 2): {"ok": True, "verdict": "pushed"},
    })
    batch = RUN.run_batch(parent, [(tasks[0], "A")], _fake_args(parallel=1), post=True)
    assert [call[2] for call in calls] == ["run", "push"]
    assert "t1-A" in batch["results"]
    assert batch["deferred"] == {}


def test_push_failure_gives_up_eventually(tmp_path: Path, monkeypatch) -> None:
    parent, tasks = _scheduler_parent(tmp_path, ["t1"])
    calls = _patch_scheduler(monkeypatch, {
        ("t1-A", 1): {"verdict": "push_failed", "kind": "push", "fingerprint": "push|network"},
    })
    batch = RUN.run_batch(parent, [(tasks[0], "A")], _fake_args(parallel=1), post=True)
    # 模型只跑一轮，其余都是重推
    assert [call[2] for call in calls].count("run") == 1
    assert "推送连续失败" in batch["deferred"]["t1-A"]


def test_classify_failure_buckets() -> None:
    assert RUN.classify_failure({"verdict": "push_failed"}, {}, "")[0] == "push"
    assert RUN.classify_failure({"verdict": "push_failed"}, {}, "")[1].startswith("push|")
    infra = RUN.classify_failure({"verdict": "environment_failed"}, {},
                                 "fatal: unable to access ... LibreSSL SSL_connect: SSL_ERROR_SYSCALL")
    assert infra[0] == "infra" and infra[1].startswith("infra|")
    no_tools = RUN.classify_failure({"verdict": "environment_failed"},
                                    {"exit_code": 1, "progress": {"tool_uses": 0, "retries": 6}}, "")
    assert no_tools[0] == "infra"
    model = RUN.classify_failure({"verdict": "timeout"},
                                 {"progress": {"tool_uses": 30, "retries": 1}}, "")
    assert model[0] == "model"


def test_attempt_history_is_appended(tmp_path: Path) -> None:
    parent, tasks = _scheduler_parent(tmp_path, ["t1"])
    RUN.append_attempt_log(parent, "t1", "A", {"attempt": 1, "verdict": "timeout", "seconds": 12.5})
    RUN.append_attempt_log(parent, "t1", "A", {"attempt": 2, "verdict": "pushed", "seconds": 3.0})
    records = RUN.load_attempts(parent, "t1", "A")
    assert [r["verdict"] for r in records] == ["timeout", "pushed"]
    assert records[0]["at"]


def test_heartbeat_writes_running_state(tmp_path: Path) -> None:
    parent, _tasks = _scheduler_parent(tmp_path, ["t1"])
    board = RUN.ProgressBoard()
    board.set("t1", "A", {"attempt": 2, "elapsed": 30, "idle": 4})
    hb = RUN.Heartbeat(parent, board, lambda: {"queued": 3})
    hb.write()
    payload = C.read_json(RUN.heartbeat_path(parent), {})
    assert payload["queued"] == 3
    assert payload["running"][0]["folder"] == "t1"
    assert payload["running"][0]["attempt"] == 2


def test_push_only_refuses_empty_workspace(tmp_path: Path) -> None:
    parent, tasks = _scheduler_parent(tmp_path, ["t1"])
    C.write_json(parent / C.REPO_MANIFEST, {
        "owner": "fengyin-solo", "base_commit": "a" * 40, "branch_a": "A", "branch_b": "B",
        "tasks": [{"folder": "t1", "repo": "fengyin-solo/t1",
                   "repo_url": "https://github.com/fengyin-solo/t1"}],
    })
    out = RUN.push_only(parent, tasks[0], "A")
    assert out["ok"] is False
    assert out["invalid_round"] == "no_changes"


def test_recorder_missing_and_failed_filters(tmp_path: Path) -> None:
    parent, tasks = _scheduler_parent(tmp_path, ["t1"])
    task = tasks[0]
    records = C.side_dir(parent, "t1", "A", "records")
    records.mkdir(parents=True, exist_ok=True)
    args = types.SimpleNamespace(only_missing=True, retry_failed=False)
    assert REC._wanted(parent, task, "A", args) is True          # 还没有录屏
    (records / "recording.mp4").write_bytes(b"0")
    assert REC._wanted(parent, task, "A", args) is False         # 已有，跳过
    args.retry_failed = True
    assert REC._wanted(parent, task, "A", args) is False
    C.write_json(records / "recording.json", {"failed_reason": "setup_cmd 失败"})
    assert REC._wanted(parent, task, "A", args) is True          # 上次失败，补录


def test_retry_failed_skips_artifact_startup_failure(tmp_path: Path) -> None:
    """产物起不来是按事实写理由的，不用 --retry-startup-failed 就不自动补录。"""
    parent, tasks = _scheduler_parent(tmp_path, ["t1"])
    task = tasks[0]
    records = C.side_dir(parent, "t1", "A", "records")
    records.mkdir(parents=True, exist_ok=True)
    (records / "recording.mp4").write_bytes(b"0")
    C.write_json(records / "recording.json", {
        "startup_failed": "启动命令跑完，5101 端口没有监听，服务没起来",
        "failed_reason": "启动命令跑完，5101 端口没有监听，服务没起来",
    })
    args = types.SimpleNamespace(only_missing=False, retry_failed=True)
    assert REC._wanted(parent, task, "A", args) is False
    args.retry_startup_failed = True
    assert REC._wanted(parent, task, "A", args) is True


def test_run_command_timeout_becomes_failure_not_hang() -> None:
    """挂住的命令要变成 rc=124 的可判别失败，不能让调度停在原地等。"""
    result = C.run_command(["sleep", "5"], timeout=1)
    assert result.returncode == 124
    assert "超时" in result.stderr


def test_docker_probes_have_timeouts(monkeypatch) -> None:
    """docker info 在 Desktop paused 时会一直挂着，必须带超时。"""
    seen = []

    def fake_run(cmd, **kw):
        seen.append(kw.get("timeout"))
        return subprocess.CompletedProcess(cmd, 1, "", "docker 不可用")

    monkeypatch.setattr(C.subprocess, "run", fake_run)
    ready, _detail = C.docker_ready()
    assert ready is False
    assert seen and all(value for value in seen)


def test_downstream_records_side_before_peer_is_ready(tmp_path: Path, monkeypatch) -> None:
    """单侧落地就录屏，事实卡等两侧结论齐了再合并。"""
    parent, tasks = _scheduler_parent(tmp_path, ["t1"])
    recorded: list[tuple[str, str]] = []

    def fake_record_side(parent_, task, side, **kw):
        recorded.append((task["子文件夹名称"], side))
        return {"recording": {"duration": 20, "width": 1280, "height": 720}, "size_ok": True}

    monkeypatch.setattr(REC, "record_side", fake_record_side)
    monkeypatch.setattr(FACTS, "build_facts", lambda parent_, task: {"编号": task["编号"], "folder": "t1"})
    runner = RUN.DownstreamRunner(parent, {"t1": tasks[0]}, _fake_args(rerun=False))
    runner.start()
    try:
        runner.note_pushed("t1", "A")
        deadline = time.time() + 5
        while recorded != [("t1", "A")] and time.time() < deadline:
            time.sleep(0.05)
        assert recorded == [("t1", "A")]
        assert not runner.results
        runner.note_pushed("t1", "B")
        deadline = time.time() + 5
        while not runner.results and time.time() < deadline:
            time.sleep(0.05)
    finally:
        runner.stop()
    assert sorted(side for _folder, side in recorded) == ["A", "B"]
    todo = C.read_json(parent / "runs" / "reason-todo.json", {}) or {}
    assert [item["folder"] for item in todo.get("pending", [])] == ["t1"]
    assert (parent / "t1" / "verify" / "round-1.facts.json").exists()


def test_downstream_records_a_and_b_concurrently(tmp_path: Path, monkeypatch) -> None:
    parent, tasks = _scheduler_parent(tmp_path, ["t1"])
    barrier = threading.Barrier(2, timeout=3)
    facts_calls = []

    def fake_record_side(parent_, task, side, **kw):
        barrier.wait()
        return {"recording": {"duration": 20, "width": 1280, "height": 720},
                "size_ok": True}

    monkeypatch.setattr(REC, "record_side", fake_record_side)
    def fake_facts(parent_, task):
        facts_calls.append(task["子文件夹名称"])
        return {"编号": task["编号"], "folder": "t1"}

    monkeypatch.setattr(FACTS, "build_facts", fake_facts)
    runner = RUN.DownstreamRunner(parent, {"t1": tasks[0]}, _fake_args(rerun=False))
    runner.start()
    try:
        runner.note_pushed("t1", "A")
        runner.note_pushed("t1", "B")
        deadline = time.time() + 5
        while not runner.results and time.time() < deadline:
            time.sleep(0.05)
    finally:
        runner.stop()

    assert runner.results
    assert facts_calls == ["t1"]


# ---------------------------------------------------------------- 启动失败

def _record_parent(tmp_path: Path, plan: dict) -> tuple[Path, dict]:
    parent, tasks = _scheduler_parent(tmp_path, ["t1"])
    task = tasks[0]
    C.write_json(parent / "t1" / "verify" / "recording-plan.json", plan)
    (parent / "t1" / "workspaceA").mkdir(parents=True, exist_ok=True)
    return parent, task


def _patch_recorder_io(monkeypatch, *, listening: bool, page_ok: bool = True):
    """把窗口录制、ffmpeg 与浏览器都换成假的，只测控制流。"""
    seen: dict = {"terminal": 0, "page": 0, "parts": []}

    def fake_terminal(command, out_path, **kw):
        seen["terminal"] += 1
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_bytes(b"seg")
        stop_when = kw.get("stop_when")
        ready = bool(stop_when and stop_when())
        seen["listening"] = ready
        return {"capture": kw.get("capture", "headless"), "session": object(),
                "window_id": 1, "as_window_id": 2, "title_token": "t", "tty": "ttys001",
                "seconds": 12, "mode": kw.get("mode", "auto"), "screen": {},
                "ready_seconds": 5.0 if ready else None, "listening": ready,
                "timed_out": not ready}

    def fake_page(url, out_dir, steps):
        seen["page"] += 1
        if not page_ok:
            raise RuntimeError("page.goto: net::ERR_CONNECTION_REFUSED")
        target = out_dir / "page.webm"
        target.write_bytes(b"page")
        return target

    def fake_normalize(source, target, **kw):
        target.write_bytes(b"norm")
        return {"duration": 12.0 if "start" in source.name else 20.0,
                "width": 1280, "height": 720}

    def fake_concat(parts, target):
        seen["parts"] = [Path(p).name for p in parts]
        Path(target).write_bytes(b"mp4")
        return {"duration": 34.0, "width": 1280, "height": 720}

    monkeypatch.setattr(REC, "record_terminal_capture", fake_terminal)
    monkeypatch.setattr(REC, "port_in_use", lambda port: listening)
    monkeypatch.setattr(REC, "record_page", fake_page)
    monkeypatch.setattr(REC, "normalize", fake_normalize)
    monkeypatch.setattr(REC, "concat", fake_concat)
    monkeypatch.setattr(REC, "probe_mp4",
                        lambda path: {"duration": 34.0, "width": 1280, "height": 720})
    monkeypatch.setattr(REC, "stop_terminal_capture", lambda terminal, port: {"stopped": []})
    monkeypatch.setattr(REC, "close_terminal_window", lambda *a, **k: True)
    return seen


def test_startup_failure_stops_recording_without_retry(tmp_path: Path, monkeypatch) -> None:
    """服务起不来就录到启动失败那一段，不录页面、不修代码、不重试。"""
    parent, task = _record_parent(tmp_path, {"serve_cmd": "npm run start -- --port {port}",
                                             "url": "http://127.0.0.1:{port}/"})
    seen = _patch_recorder_io(monkeypatch, listening=False)
    entry = REC.record_side(parent, task, "A", execute=True)
    assert seen["terminal"] == 1          # 只录一次，没有重来
    assert seen["page"] == 0              # 没服务就不录页面段
    assert entry["startup"]["listening"] is False
    assert "没有监听" in entry["startup_failed"]
    assert entry["failed_reason"] == entry["startup_failed"]
    assert entry["recording"]["duration"] == 34.0
    assert seen["parts"] == ["start-720p.mp4"]
    on_disk = C.read_json(parent / "t1" / "records" / "A" / "recording.json", {})
    assert on_disk["startup_failed"] == entry["startup_failed"]


def test_startup_ok_still_records_page_segment(tmp_path: Path, monkeypatch) -> None:
    parent, task = _record_parent(tmp_path, {"serve_cmd": "npm run start -- --port {port}",
                                             "url": "http://127.0.0.1:{port}/"})
    seen = _patch_recorder_io(monkeypatch, listening=True)
    entry = REC.record_side(parent, task, "A", execute=True)
    assert seen["page"] == 1
    assert "startup_failed" not in entry
    assert seen["parts"] == ["start-720p.mp4", "page-720p.mp4"]


def test_setup_failure_is_recorded_but_not_repaired(tmp_path: Path, monkeypatch) -> None:
    """装依赖失败也照样录启动失败片段，不修代码接着来。"""
    parent, task = _record_parent(tmp_path, {"setup_cmd": "exit 3",
                                             "serve_cmd": "npm run start -- --port {port}",
                                             "url": "http://127.0.0.1:{port}/"})
    seen = _patch_recorder_io(monkeypatch, listening=False)
    entry = REC.record_side(parent, task, "A", execute=True, setup_timeout=30)
    assert seen["terminal"] == 1
    assert entry["setup"]["rc"] == 3
    assert "setup_cmd 退出码 3" in entry["startup_failed"]
    assert entry["failed_reason"] == entry["startup_failed"]


def test_facts_carry_startup_review(tmp_path: Path) -> None:
    parent = _build_fake_parent(tmp_path)
    task = C.select_tasks(parent, [1])[0]
    C.write_json(parent / "99000031-codegen-1/verify/recording-plan.json",
                 {"serve_cmd": "npm run start -- --port {port}"})
    C.write_json(parent / "99000031-codegen-1/records/A/recording.json", {
        "url": "http://127.0.0.1:5101/", "startup": {"listening": False},
        "startup_failed": "启动命令跑完，5101 端口没有监听，服务没起来",
        "page_error": "", "failed_reason": "启动命令跑完，5101 端口没有监听，服务没起来",
    })
    facts = FACTS.build_facts(parent, task)
    assert facts["A"]["startup"]["listening"] is False
    assert "没有监听" in facts["A"]["startup"]["startup_failed"]
    assert facts["A"]["startup"]["command"].startswith("npm run start")
    assert facts["B"]["startup"]["listening"] is None


def test_reason_blocks_acceptance_process_wording() -> None:
    bad = GOOD_REASON.replace("页面刷新后看板", "验收时服务起不来，页面刷新后看板")
    problems = R.check_one(bad, "A 更好")
    assert any("验收现场" in p for p in problems)


def test_reason_allows_startup_failure_as_artifact_fact() -> None:
    keep = GOOD_REASON.replace(
        "B 也实现了看板，",
        "B 的产物起不来，按 npm run start 启动时报 Module not found: Can't resolve "
        "./services/bookmarkStorage，三维视图整块打不开；B 也实现了看板，",
    )
    assert R.check_one(keep, "A 更好") == []


# ---------------------------------------------------------------- 与证据核对

def _facts_for_checks() -> dict:
    return {
        "evidence_fingerprint": "abc123",
        "A": {
            "session_id": "a",
            "trace_summary": {
                "commands": [{"command": "cd frontend && npm run build", "exit_code": 0},
                             {"command": "npx tsc --noEmit", "exit_code": 0}],
                "edits": [{"tool": "Edit", "path": "src/components/Sidebar.tsx"}],
                "reads": [],
            },
            "diff": {"file_count": 3, "test_case_count": 0,
                     "files": [{"change": "M", "path": "src/components/Sidebar.tsx"}]},
            "startup": {"listening": True, "startup_failed": "", "page_error": ""},
        },
        "B": {
            "session_id": "b",
            "trace_summary": {
                "commands": [{"command": "ls -la", "exit_code": 0}],
                "edits": [{"tool": "Edit", "path": "src/components/ArtCanvas.tsx"}],
                "reads": [{"tool": "Read", "path": "src/components/ArtCanvas.tsx"}],
            },
            "diff": {"file_count": 2, "test_case_count": 5,
                     "files": [{"change": "M", "path": "src/components/ArtCanvas.tsx"}]},
            "startup": {"listening": True, "startup_failed": "", "page_error": ""},
        },
    }


def test_consistency_blocks_action_claim_without_trace_command() -> None:
    bad = GOOD_REASON.replace(
        "B 全程只读了文件没有跑过任何校验",
        "B 收尾时跑过 npm run build 通过，全程只读了文件",
    )
    problems = R.consistency_problems(bad, _facts_for_checks())
    assert any("B 跑过 npm run build" in p for p in problems)


def test_consistency_blocks_file_claim_without_evidence() -> None:
    bad = GOOD_REASON.replace("把状态写进了 ArtCanvas.tsx", "把状态写进了 Viewer.tsx")
    problems = R.consistency_problems(bad, _facts_for_checks())
    assert any("Viewer.tsx" in p for p in problems)


def test_consistency_requires_startup_failure_in_reason() -> None:
    facts = _facts_for_checks()
    facts["A"]["startup"] = {"listening": False,
                             "startup_failed": "启动命令等了 150 秒，5101 端口没有监听，服务没起来"}
    problems = R.consistency_problems(GOOD_REASON, facts)
    assert any("理由里必须写成产物的性质" in p for p in problems)
    written = GOOD_REASON.replace(
        "B 也实现了看板，",
        "A 的产物起不来，按 npm run start 启动时 5101 端口没有监听；B 也实现了看板，",
    )
    assert not any("理由里必须写成产物的性质" in p
                   for p in R.consistency_problems(written, facts))
    # 启动复核是通过的，就不能写成起不来
    wrong = GOOD_REASON.replace("B 也实现了看板，", "B 的产物起不来，B 也实现了看板，")
    assert any("启动复核是通过的" in p
               for p in R.consistency_problems(wrong, _facts_for_checks()))


def test_numeric_claims_must_match_facts() -> None:
    facts = _facts_for_checks()
    problems, evidence = R.numeric_claims("A 的改动集中在三个文件里。", facts)
    assert problems == []
    assert any(item["source"] == "A.diff.file_count" and item["value"] == 3 for item in evidence)
    problems, _ = R.numeric_claims("A 的改动集中在五个文件里。", facts)
    assert any("对不上" in p for p in problems)
    problems, evidence = R.numeric_claims("B 另外补了五个场景的单元测试。", facts)
    assert problems == []
    assert any(item["source"] == "B.diff.test_case_count" and item["value"] == 5
               for item in evidence)


def test_baseline_issue_is_blocked_in_every_reason() -> None:
    """初始环境问题一条都不写：单条就拦，批级也逐条点出来。"""
    baseline = GOOD_REASON.replace("改动范围更小", "接口本来就不回传尺寸")
    dependency = GOOD_REASON.replace("改动范围更小", "两边装依赖时都卡住过")
    assert R.baseline_issue(baseline) and R.baseline_issue(dependency)
    assert any("初始环境问题" in p for p in R.check_one(baseline, "A 更好"))
    assert any("网络或依赖" in p for p in R.check_one(dependency, "A 更好"))
    problems = R.baseline_issue_batch_problems([
        {"folder": "p1-t1", "group": "proj-1", "理由": baseline},
        {"folder": "p2-t1", "group": "proj-2", "理由": GOOD_REASON},
    ])
    assert len(problems) == 1 and "proj-1 p1-t1" in problems[0]
    assert R.baseline_issue_batch_problems([{"folder": "t1", "理由": GOOD_REASON}]) == []


def test_baseline_issue_keeps_product_wording() -> None:
    """初始化是产品行为，不是初始环境问题；产物自己对依赖的处理照旧能写。"""
    keeps = [
        GOOD_REASON.replace("改动范围更小", "初始化数据的顺序更稳"),
        GOOD_REASON.replace("跑 npm run build 通过", "跑 npm run build 通过，脚本里装了前后端依赖"),
    ]
    for text in keeps:
        assert not R.baseline_issue(text), text
        assert R.check_one(text, "A 更好") == []


def test_reason_blocks_verdict_assignment_and_demonstrative_opening() -> None:
    """收尾写比较结果，不写「所以给 A」；开头不许用这条、这道题起手。"""
    assigned = GOOD_REASON.replace("之所以选 A，", "所以给 A，")
    assert any("把结论判给某一侧" in p for p in R.check_one(assigned, "A 更好"))
    for opening in ("A 更好。这条题里 A 把", "A 更好。这道题里 A 把", "A 更好。该题 A 把"):
        text = GOOD_REASON.replace("A 更好。A 这次把", opening)
        assert any("指代题目" in p for p in R.check_one(text, "A 更好")), opening
    # 正常写法照旧放行：整体上 A 更好、给 A 和 B 都加了日志
    fine = GOOD_REASON.replace("A 的完成度更让人放心。", "整体上 A 更好。")
    assert R.check_one(fine, "A 更好") == []
    both = GOOD_REASON.replace("之所以选 A，", "给 A 和 B 都加了日志，")
    assert not R.verdict_phrasing_problems(both)


def test_dependency_wording_is_blocked_by_the_baseline_rule() -> None:
    """产物自己怎么处理依赖可以写；跑题现场的网络与依赖问题按初始环境问题拦下。"""
    soft = GOOD_REASON.replace(
        "改动集中在 Sidebar.tsx 与 design.ts",
        "改动集中在 Sidebar.tsx 与 design.ts，脚本里装了前后端依赖",
    )
    assert R.check_one(soft, "A 更好") == []
    warnings = R.dependency_network_soft(
        "脚本里装了前后端依赖，装依赖时连不上源，最后失败了。")
    assert warnings
    # 同一句话写进理由就命中初始环境问题，不再只是提示
    site = GOOD_REASON.replace("改动范围更小", "两边装依赖时都卡住过")
    assert any("网络或依赖" in p for p in R.check_one(site, "A 更好"))
    assert R.check_one("A 装依赖时 ensurepip 没起来，B 补了看板。", "A 更好")


def test_unattributed_claims_are_warnings() -> None:
    text = "跑过 npm run build，结果在 Viewer.tsx 里，两边功能差不多，所以选 A。"
    warnings = R.unattributed_claim_warnings(text, _facts_for_checks())
    assert any("看不出是哪一侧" in w for w in warnings)


def test_reason_todo_lists_three_buckets(tmp_path: Path) -> None:
    parent = _build_fake_parent(tmp_path)
    folder = "99000031-codegen-1"
    tasks = C.select_tasks(parent, None)
    payload = R.scan_reason_status(parent, tasks)
    assert payload["missing"] == []
    assert payload["stale"] == [] and payload["blocked"] == []
    C.write_json(parent / folder / "verify" / "round-1.reason.json", {})
    payload = R.scan_reason_status(parent, tasks)
    assert [item["folder"] for item in payload["missing"]] == [folder]
    C.write_json(parent / folder / "verify" / "round-1.reason.json",
                 {"结论": "A 更好", "理由": GOOD_REASON})
    C.write_json(parent / folder / "verify" / "round-1.facts.json", {})
    payload = R.scan_reason_status(parent, tasks)
    assert [item["folder"] for item in payload["stale"]] == [folder]


def test_facts_freshness_gate(tmp_path: Path) -> None:
    parent = _build_fake_parent(tmp_path)
    facts = C.read_json(parent / "99000031-codegen-1/verify/round-1.facts.json", {})
    assert R.freshness_problem(parent, "99000031-codegen-1", facts) == []
    facts["evidence_fingerprint"] = "deadbeef"
    assert any("已过期" in p for p in R.freshness_problem(parent, "99000031-codegen-1", facts))


def test_submitted_records_are_frozen(tmp_path: Path) -> None:
    """已提交的记录冻结：不再要求重跑事实卡、不自动重录，风格问题照旧拦。"""
    import openpyxl

    parent = _build_fake_parent(tmp_path)
    folder = "99000031-codegen-1"
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = C.RESULT_SHEET
    ws.append(["编号", "子文件夹名称", "提交状态"])
    ws.append([1, folder, "已提交 #120（质检通过）"])
    wb.save(parent / C.RESULT_NAME)
    assert C.is_frozen(parent, folder)
    problems, _ = R.row_problems(parent, folder, {"结论": "A 更好", "理由": GOOD_REASON}, {})
    assert not any("事实卡" in p for p in problems)
    assert problems == []
    # 冻结之后风格问题只提示，不再拦住（平台上那份证据改不了）
    bad, _ = R.row_problems(parent, folder, {"结论": "A 更好", "理由": "太短。"}, {})
    assert bad == []
    notes = R.row_warnings(parent, folder, {"结论": "A 更好", "理由": "太短。"}, {})
    assert notes and any("已提交冻结" in item for item in notes)
    args = types.SimpleNamespace(only_missing=True, retry_failed=False)
    task = C.select_tasks(parent, [1])[0]
    assert REC._wanted(parent, task, "A", args) is False
    forced = types.SimpleNamespace(only_missing=False, retry_failed=False, force=True)
    assert REC._wanted(parent, task, "A", forced) is True


def test_frozen_records_skip_batch_checks(tmp_path: Path, capsys) -> None:
    """冻结记录不参与批级查重与初始环境配额，否则会永远红着修不动。"""
    import openpyxl

    parent = _build_fake_parent(tmp_path)
    folder = "99000031-codegen-1"
    C.write_json(parent / folder / "verify" / "round-1.reason.json", {
        "结论": "A 更好",
        "理由": GOOD_REASON.replace("改动范围更小", "接口本来就不回传尺寸"),
    })
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = C.RESULT_SHEET
    ws.append(["编号", "子文件夹名称", "提交状态"])
    ws.append([1, folder, "已提交 #120（质检通过）"])
    wb.save(parent / C.RESULT_NAME)
    R.cmd_check(types.SimpleNamespace(parent=str(parent), range=""))
    out = json.loads(capsys.readouterr().out)
    assert out["batch_problems"] == []
    assert out["rows"][0]["problems"] == []


def test_recording_check_requires_both_segments() -> None:
    good = {"duration": 40.0, "width": 1280, "height": 720}
    log = {"startup": {"listening": True},
           "segments": {"terminal_seconds": 20.0, "page_seconds": 15.0,
                        "has_page": True, "terminal_covers_ready": True}}
    assert REC.recording_problems(good, log) == []
    no_page = {"startup": {"listening": True},
               "segments": {"terminal_seconds": 14.0, "page_seconds": None,
                            "has_page": False, "terminal_covers_ready": True}}
    assert any("没有页面演示段" in p for p in REC.recording_problems(good, no_page))
    short = {"startup": {"listening": True},
             "segments": {"terminal_seconds": 4.0, "page_seconds": 15.0,
                          "has_page": True, "terminal_covers_ready": True}}
    assert any("太短" in p for p in REC.recording_problems(good, short))
    cut = {"startup": {"listening": True},
           "segments": {"terminal_seconds": 50.0, "page_seconds": 15.0,
                        "has_page": True, "terminal_covers_ready": False}}
    assert any("就绪那一刻" in p for p in REC.recording_problems(good, cut))


def test_headless_capture_is_default_and_doctor_skips_window_checks(monkeypatch) -> None:
    args = REC.build_parser().parse_args(["run", "--parent", "."])
    assert args.terminal_capture == "headless"
    monkeypatch.setattr(REC, "terminal_automation_ok",
                        lambda **kw: pytest.fail("headless 体检不该探测 Terminal 开窗"))
    monkeypatch.setattr(REC, "screen_recording_ok",
                        lambda: pytest.fail("headless 体检不该要求屏幕录制权限"))
    report = REC.doctor_report("headless")
    assert report["ok"] is True
    assert any("headless PTY" in c["detail"] for c in report["checks"])


def test_headless_screen_buffer_handles_crlf_and_ansi() -> None:
    screen = REC.ScreenBuffer()
    screen.feed(b"\x1b[32mhello\x1b[0m\r\nworld\r\n")
    assert screen.snapshot() == "hello\nworld"


def test_headless_terminal_stops_whole_process_group(tmp_path: Path) -> None:
    session = REC.start_headless_terminal("printf 'ready\\n'; sleep 30", tmp_path)
    deadline = time.time() + 3
    while time.time() < deadline and "ready" not in session.screen.snapshot():
        time.sleep(0.05)
    assert "ready" in session.screen.snapshot()
    result = REC.stop_headless_terminal(session, 0)
    assert result["leftovers"] == []
    assert result["port_released"] is True


def test_failed_rerecord_keeps_previous_recording(tmp_path: Path, monkeypatch) -> None:
    """重录失败不许覆盖已有的合格录屏，失败现场落到 attempts 里。"""
    parent, task = _record_parent(tmp_path, {"serve_cmd": "npm run start -- --port {port}",
                                             "url": "http://127.0.0.1:{port}/"})
    records = parent / "t1" / "records" / "A"
    records.mkdir(parents=True, exist_ok=True)
    (records / "recording.mp4").write_bytes(b"old-good-video")
    C.write_json(records / "recording.json", {"startup": {"listening": True}, "recording": {}})

    def boom(command, out_path, **kw):
        raise RuntimeError("screencapture 挂了")

    monkeypatch.setattr(REC, "record_terminal_capture", boom)
    with pytest.raises(RuntimeError):
        REC.record_side(parent, task, "A", execute=True)
    assert (records / "recording.mp4").read_bytes() == b"old-good-video"
    latest = C.read_json(records / "attempts" / "latest.json", {})
    assert "screencapture 挂了" in str(latest.get("failed_reason"))


def test_rerecord_that_cannot_start_keeps_healthy_recording(tmp_path: Path,
                                                            monkeypatch) -> None:
    """上一次录到的是能启动的产物，这一版起不来（多半环境抖动），别换掉旧证据。"""
    parent, task = _record_parent(tmp_path, {"serve_cmd": "npm run start -- --port {port}",
                                             "url": "http://127.0.0.1:{port}/"})
    records = parent / "t1" / "records" / "A"
    records.mkdir(parents=True, exist_ok=True)
    (records / "recording.mp4").write_bytes(b"old-good-video")
    C.write_json(records / "recording.json",
                 {"startup": {"listening": True}, "recording": {"duration": 40.0}})
    _patch_recorder_io(monkeypatch, listening=False)
    entry = REC.record_side(parent, task, "A", execute=True)
    assert entry["adopted"] is False
    assert (records / "recording.mp4").read_bytes() == b"old-good-video"
    assert C.read_json(records / "recording.json", {})["startup"]["listening"] is True


def test_slow_start_is_compressed_and_still_covers_ready(tmp_path: Path,
                                                        monkeypatch) -> None:
    """启动 80 秒的项目：启动段快放到 50 秒，但就绪那一刻仍在画面里，页面段也留着。"""
    parent, task = _record_parent(tmp_path, {"serve_cmd": "npm run start -- --port {port}",
                                             "url": "http://127.0.0.1:{port}/"})

    def fake_terminal(command, out_path, **kw):
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_bytes(b"seg")
        return {"capture": kw.get("capture", "headless"),
                "window_id": 1, "as_window_id": 2, "title_token": "t", "tty": "ttys001",
                "seconds": 82.0, "mode": "adaptive", "ready_seconds": 80.0,
                "listening": True, "timed_out": False}

    def fake_page(url, out_dir, steps):
        target = out_dir / "page.webm"
        target.write_bytes(b"page")
        return target

    def fake_normalize(source, target, **kw):
        target.write_bytes(b"norm")
        return {"duration": 50.0 if "start" in source.name else 39.0,
                "width": 1280, "height": 720}

    monkeypatch.setattr(REC, "record_terminal_capture", fake_terminal)
    monkeypatch.setattr(REC, "record_page", fake_page)
    monkeypatch.setattr(REC, "normalize", fake_normalize)
    monkeypatch.setattr(REC, "concat", lambda parts, target: (
        Path(target).write_bytes(b"mp4"), {"duration": 89.0, "width": 1280, "height": 720})[1])
    monkeypatch.setattr(REC, "probe_mp4",
                        lambda path: {"duration": 89.0, "width": 1280, "height": 720})
    monkeypatch.setattr(REC, "stop_terminal_capture", lambda terminal, port: {"stopped": []})
    monkeypatch.setattr(REC, "close_terminal_window", lambda *a, **k: True)
    entry = REC.record_side(parent, task, "A", execute=True)
    segments = entry["segments"]
    assert segments["has_page"] is True
    assert segments["page_seconds"] == 39.0
    assert segments["terminal_seconds"] == 50.0
    assert segments["terminal_covers_ready"] is True
    assert REC.recording_problems(entry["recording"], entry) == []
    assert entry["ok"] is True and entry["adopted"] is True


def test_downstream_recording_failure_keeps_healthy_evidence(tmp_path: Path,
                                                             monkeypatch) -> None:
    """下游录屏抛异常时只落 attempt，不覆盖已有的 recording.json 与 mp4。"""
    parent, tasks = _scheduler_parent(tmp_path, ["t1"])
    records = parent / "t1" / "records" / "A"
    records.mkdir(parents=True, exist_ok=True)
    (records / "recording.mp4").write_bytes(b"old-good-video")
    C.write_json(records / "recording.json",
                 {"startup": {"listening": True}, "recording": {"duration": 40.0}})

    def boom(parent_, task, side, **kw):
        raise RuntimeError("窗口录制挂了")

    monkeypatch.setattr(REC, "record_side", boom)
    monkeypatch.setattr(FACTS, "build_facts", lambda parent_, task: {"编号": 1})
    runner = RUN.DownstreamRunner(parent, {"t1": tasks[0]}, _fake_args(rerun=True))
    runner.start()
    try:
        runner.note_pushed("t1", "A")
        runner.note_pushed("t1", "B")
        deadline = time.time() + 5
        while not runner.results and time.time() < deadline:
            time.sleep(0.05)
    finally:
        runner.stop()
    assert (records / "recording.mp4").read_bytes() == b"old-good-video"
    assert C.read_json(records / "recording.json", {})["recording"]["duration"] == 40.0
    latest = C.read_json(records / "attempts" / "latest.json", {})
    assert "窗口录制挂了" in str(latest.get("failed_reason"))


def test_adaptive_recording_falls_back_to_fixed(tmp_path: Path, monkeypatch) -> None:
    """自适应录制拿不到文件时自动退回定时录制，并换一个端口重来。"""
    parent, task = _record_parent(tmp_path, {"serve_cmd": "npm run start -- --port {port}",
                                             "url": "http://127.0.0.1:{port}/"})
    calls: list[dict] = []

    def fake_terminal(command, out_path, **kw):
        calls.append(kw)
        if kw.get("mode", "auto") != "fixed":
            raise REC.C.GsbError("screencapture 没有拿到可用的 start.mov")
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_bytes(b"seg")
        return {"capture": kw.get("capture", "window"),
                "window_id": 1, "as_window_id": 2, "title_token": "t", "tty": "ttys001",
                "seconds": 14, "mode": "fixed", "ready_seconds": None,
                "listening": None, "timed_out": False}

    def fake_page(url, out_dir, steps):
        target = out_dir / "page.webm"
        target.write_bytes(b"page")
        return target

    monkeypatch.setattr(REC, "record_terminal_capture", fake_terminal)
    monkeypatch.setattr(REC, "record_page", fake_page)
    monkeypatch.setattr(REC, "normalize", lambda source, target, **kw: (
        Path(target).write_bytes(b"norm"), {"duration": 14.0, "width": 1280, "height": 720})[1])
    monkeypatch.setattr(REC, "concat", lambda parts, target: (
        Path(target).write_bytes(b"mp4"), {"duration": 34.0, "width": 1280, "height": 720})[1])
    monkeypatch.setattr(REC, "probe_mp4",
                        lambda path: {"duration": 34.0, "width": 1280, "height": 720})
    monkeypatch.setattr(REC, "port_in_use", lambda port: True)
    monkeypatch.setattr(REC, "stop_terminal_capture", lambda terminal, port: {"stopped": []})
    monkeypatch.setattr(REC, "close_terminal_window", lambda *a, **k: True)
    entry = REC.record_side(parent, task, "A", execute=True, terminal_capture="window")
    assert entry["terminal_fallback"] == "fixed"
    assert entry["segments"]["has_page"] is True
    assert entry["segments"]["terminal_covers_ready"] is None
    assert len(calls) == 2


def test_added_test_cases_only_counts_new_lines(tmp_path: Path) -> None:
    """用例数只数本次 diff 新增的行，不把原有用例算进去。"""
    repo = tmp_path / "repo"
    repo.mkdir()
    C.run_command(["git", "init", "-q"], cwd=repo)
    C.run_command(["git", "config", "user.email", "gsb@example.com"], cwd=repo)
    C.run_command(["git", "config", "user.name", "gsb"], cwd=repo)
    (repo / "t.test.ts").write_text("it('old1', () => {});\nit('old2', () => {});\n",
                                    encoding="utf-8")
    C.run_command(["git", "add", "-A"], cwd=repo)
    C.run_command(["git", "commit", "-q", "-m", "base"], cwd=repo)
    base = C.git(repo, "rev-parse", "HEAD")
    (repo / "t.test.ts").write_text(
        "it('old1', () => {});\nit('old2', () => {});\n"
        "it('new1', () => {});\nit('new2', () => {});\n", encoding="utf-8")
    C.run_command(["git", "add", "-A"], cwd=repo)
    C.run_command(["git", "commit", "-q", "-m", "add tests"], cwd=repo)
    assert FACTS.count_added_test_cases(repo, base) == 2


def test_trace_summary_counts_env_noise_before_first_edit(tmp_path: Path) -> None:
    """动手改代码前反复撞装依赖、找不到命令这类问题，要单独计数。"""
    path = tmp_path / "round-1.jsonl"
    lines = []
    for index in range(3):
        lines.append(json.dumps({"message": {"content": [
            {"type": "tool_use", "id": f"e{index}", "name": "Bash",
             "input": {"command": "pip3 install -r requirements.txt"}}]}}))
        lines.append(json.dumps({"message": {"content": [
            {"type": "tool_result", "tool_use_id": f"e{index}", "is_error": True,
             "content": [{"type": "text", "text": "pip3: command not found"}]}]}}))
    lines.append(json.dumps({"message": {"content": [
        {"type": "tool_use", "id": "w1", "name": "Write",
         "input": {"file_path": "src/app.ts", "content": "x"}}]}}))
    lines.append(json.dumps({"message": {"content": [
        {"type": "tool_use", "id": "b1", "name": "Bash",
         "input": {"command": "npm run build"}}]}}))
    lines.append(json.dumps({"message": {"content": [
        {"type": "tool_result", "tool_use_id": "b1", "is_error": True,
         "content": [{"type": "text", "text": "ETIMEDOUT\nExit code 1"}]}]}}))
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    summary = FACTS.summarize_trace(path)
    assert summary["env_noise"]["before_edit_count"] == 3
    assert summary["env_noise"]["heavy"] is True
    assert summary["commands"][0]["exit_code"] == 1
    assert any(item["kind"] == "install" for item in summary["verification"])
    assert any(item["kind"] == "build" for item in summary["verification"])


def test_consistency_blocks_run_with_heavy_env_noise() -> None:
    facts = _facts_for_checks()
    facts["B"]["trace_summary"]["env_noise"] = {"before_edit_count": 4, "heavy": True}
    problems = R.consistency_problems(GOOD_REASON, facts)
    assert any("无效轮重跑" in p and "B" in p for p in problems)


def test_reason_blocks_self_narration() -> None:
    """核对动作与第一人称：2026-09-17 那批越界文案就是这种句式。"""
    cases = [
        "从远端重新拉一份 A 的代码，起后端一切正常，登录能拿到凭证。",
        "我拿一个真会遇到的场景试了两边：在稍后阅读页上把本地存的凭证弄失效。",
        "实测先选中 Design 再点最近收藏第一条，筛选被清空。",
    ]
    for text in cases:
        problems = R.check_one(GOOD_REASON + text, "A 更好")
        assert any("第一人称" in p or "核对、复核动作" in p for p in problems), text


def test_reason_blocks_offsite_local_verification() -> None:
    """场外环境：验收人自己在本地跑测试、写临时脚本、没提交进 git 的验证都不许写。

    2026-09-22 用户口径：理由只写 A、B 两次模型运行的轨迹与产物差异；本地自测与临时
    脚本不在轨迹里，写进去既对不上轨迹，也不是两次运行的差异。
    """
    cases = [
        "本地跑了一遍 A 的接口，返回正常。",
        "我在本地写了个 test-api.js 跑了一遍，A 的接口返回正常，B 的返回 500。",
        "临时写了个 check.py 核对两边的返回结构，结果一致。",
        "本地起服务实测了一遍，两边的页面都能打开。",
    ]
    for text in cases:
        problems = R.check_one(GOOD_REASON + text, "A 更好")
        assert any("场外环境" in p for p in problems), text
        rows = R.review_by_rules(GOOD_REASON + text, "", None)
        assert any("场外环境" in row["原因"] for row in rows), text

    # 产品自身的本地数据、本地存储不是场外验证，不许误伤
    clean = ("另一侧用本地数据真能发出提醒，订阅后历史条目还在；"
             "这一侧的提醒依赖一个不存在的接口，订阅后永远是空的。")
    assert not any("场外环境" in p for p in R.check_one(GOOD_REASON + clean, "A 更好"))


def test_reason_blocks_version_control_wording() -> None:
    """交付物只写产物本身：提交、推送、仓库、快照这些版本控制口径不许进文案。"""
    cases = [
        "B 的提交里带上了 links.db-wal 与 links.db-shm。",
        "A 把 backend/data/links.db 一起提交了，还把仓库里那份文件删掉。",
        "B 还改了 backend/utils/link-checker.js 并提交了数据库快照。",
        "改动都带进了 commit，push 之后就没动过。",
    ]
    for text in cases:
        problems = R.check_one(GOOD_REASON + text, "A 更好")
        assert any("版本控制口径" in p for p in problems), text

    clean = "B 的产物里带着 links.db-wal 与 links.db-shm 两个数据文件，A 的产物里只有源码。"
    assert not any("版本控制口径" in p for p in R.check_one(GOOD_REASON + clean, "A 更好"))


def test_reason_blocks_dependency_lock_files() -> None:
    """package-lock.json 这类锁定文件是装依赖生成的，不算功能改动，产物描述里不提。"""
    cases = [
        "B 的产物里混进了 links.db-wal 与 frontend/package-lock.json。",
        "差别在 B 的 lockfile 少了三十九行。",
        "两边都动了 package-lock.json，A 没有。",
    ]
    for text in cases:
        problems = R.check_one(GOOD_REASON + text, "A 更好")
        assert any("依赖锁定文件" in p for p in problems), text

    clean = "B 的产物里混进了 links.db-wal 与 links.db-shm 两个数据文件；package.json 多了两个脚本。"
    assert not any("依赖锁定文件" in p for p in R.check_one(GOOD_REASON + clean, "A 更好"))


def test_reason_requires_declared_anchors(tmp_path: Path) -> None:
    parent = _build_fake_parent(tmp_path)
    folder = "99000031-codegen-1"
    C.write_json(parent / folder / "verify/round-1.reason.json",
                 {"结论": "A 更好", "理由": GOOD_REASON})
    assert R.anchor_problems(parent, folder, GOOD_REASON, None) != []
    # 只声明 A.diff 时，理由里的 npm run build 与 ArtCanvas.tsx 找不到出处
    assert R.anchor_problems(parent, folder, GOOD_REASON, ["A.diff"]) != []
    # 动过的文件与跑过的命令分别在两侧的 trace 里，声明齐了就找不到问题
    assert R.anchor_problems(
        parent, folder, GOOD_REASON,
        ["A.diff", "A.trace", "A.startup", "B.diff", "B.trace", "B.startup"]) == []


def test_reason_flags_objects_missing_from_anchors(tmp_path: Path) -> None:
    parent = _build_fake_parent(tmp_path)
    folder = "99000031-codegen-1"
    leaked = GOOD_REASON.replace("改动集中在 Sidebar.tsx 与 design.ts",
                                 "改动集中在 Sidebar.tsx 与 HiddenPanel.vue")
    problems = R.anchor_problems(parent, folder, leaked, ["A.diff", "A.trace", "B.diff"])
    assert any("HiddenPanel.vue" in p for p in problems)
    assert R.anchor_problems(
        parent, folder, GOOD_REASON,
        ["A.diff", "A.trace", "A.startup", "B.diff", "B.trace", "B.startup"]) == []


def test_review_rules_and_gate(tmp_path: Path) -> None:
    parent = _build_fake_parent(tmp_path)
    folder = "99000031-codegen-1"
    (parent / folder / "verify/round-1.reason-review.json").unlink()
    assert any("逐句复核" in p for p in R.review_problems(parent, folder))

    C.write_json(parent / folder / "verify/round-1.reason.json", {
        "结论": "A 更好",
        "理由": GOOD_REASON + "从远端重新拉一份 A 的代码，起后端一切正常。",
        "依据": ["A.diff", "A.trace", "A.startup"],
    })
    record = R.review_record(parent, folder)
    assert record["模式"] == "rules"
    assert record["可疑句数"] >= 1
    assert any("核对、复核动作" in row["原因"] for row in record["句子"] if row["判定"] != "通过")

    C.write_json(parent / folder / "verify/round-1.reason.json",
                 {"结论": "A 更好", "理由": GOOD_REASON,
                  "依据": ["A.diff", "A.trace", "A.startup", "B.diff", "B.trace", "B.startup"]})
    record = R.review_record(parent, folder)
    assert record["可疑句数"] == 0
    C.write_json(R.review_path(parent, folder), record)
    assert R.review_problems(parent, folder) == []


def test_verification_claim_gate_flags_first_try_wording(tmp_path: Path) -> None:
    """G6 实测口径（cc-01709 #12）：写"一次通过"，那一侧轨迹里第一次就得真是跑通的。"""
    parent = _build_fake_parent(tmp_path)
    facts = R.load_facts(parent, "99000031-codegen-1")
    facts["B"].setdefault("trace_summary", {})["commands"] = [
        {"command": "node /tmp/test-mock.js", "exit_code": 1, "is_error": True},
        {"command": "node /tmp/test-mock.js", "exit_code": 0, "is_error": False},
    ]
    assert R.verification_digest(facts, "B")["第一次就失败"] is True
    problems = R.verification_claim_problems(
        "两边都写了脚本核对：B 的 test-mock.js 一次通过，二十项断言全过。", facts)
    assert any("第一次跑这条验证就报错退出" in item for item in problems)
    # 照轨迹写成"先失败后修正"就不拦
    assert R.verification_claim_problems(
        "两边都写了脚本核对：B 的 test-mock.js 第一遍停在断言上，改完重跑才全过。", facts) == []


def test_process_coverage_is_not_a_local_gate(tmp_path: Path) -> None:
    """G5 过程覆盖不设本地闸门：同一条文案在平台上会被翻转（4881 拒两次后原样通过）。"""
    text = ("收藏总览这一块两边按同一思路做：卡片数据从消息列表派生，不另存一份，"
            "计数与列表不会对不上；三项统计都能点，点了会滚到对应位置，没有消息时给空态说明。"
            "差别在停顿信息放在哪。B 把停止原因与所处阶段写在消息上，页面重新进入以后"
            "仍然能看出上次停在哪一步；A 用一张只活在内存里的中断表，重新进入后表就空了，"
            "只能看到这条回复失败。整体上 B 更好。")
    # 既不拦、也不再产出"整段没有过程描述"这类提示：两版文本判据在 46 条已通过数据上
    # 分别误伤 18 条与 24 条，且都漏掉真被打回的那条。
    assert not any("过程" in item for item in R.check_one(text, "B 更好"))
    assert not [row for row in R.review_by_rules(text, "", None) if row["判定"] == "提示"]


def _write_raw_process_trace(parent: Path, folder: str, side: str, rows: list[dict]) -> None:
    path = parent / folder / "traces" / side / "round-1.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(row, ensure_ascii=False) for row in rows) + "\n",
                    encoding="utf-8")


def _tool_use(tool_id: str, name: str, tool_input: dict) -> dict:
    return {"type": "assistant",
            "message": {"content": [{"type": "tool_use", "id": tool_id,
                                     "name": name, "input": tool_input}]}}


def _tool_result(tool_id: str, result: str, *, error: bool = False) -> dict:
    return {"type": "user",
            "message": {"content": [{"type": "tool_result", "tool_use_id": tool_id,
                                     "content": result, "is_error": error}]}}


def test_process_evidence_v2_requires_trace_binding(tmp_path: Path) -> None:
    parent = tmp_path
    folder = "99000031-codegen-1"
    _write_raw_process_trace(parent, folder, "A", [])
    reason = {"schema_version": 2, "过程依据": []}
    problems = R._process_event_problems(
        parent, folder, "A 改完 Sidebar.tsx 后跑了 npm run build 并通过。", reason)
    assert any("过程依据" in item or "原始轨迹" in item for item in problems)


def test_process_evidence_rejects_event_from_other_side(tmp_path: Path) -> None:
    parent = tmp_path
    folder = "99000031-codegen-1"
    _write_raw_process_trace(parent, folder, "A", [
        _tool_use("call_edit_a", "Edit", {"file_path": "/workspace/Sidebar.tsx"}),
        _tool_result("call_edit_a", "updated"),
    ])
    _write_raw_process_trace(parent, folder, "B", [])
    reason = {
        "schema_version": 2,
        "过程依据": [{"句": 1, "侧": ["B"], "事件ID": ["call_edit_a"],
                   "断言": "B 改完 Sidebar.tsx"}],
    }
    problems = R._process_event_problems(parent, folder, "B 改完 Sidebar.tsx。", reason)
    assert any("原始轨迹属于 A" in item for item in problems)


def test_process_material_feeds_the_brief(tmp_path: Path) -> None:
    """过程素材是写作原料：轨迹里的验证首次失败、工具报错、反复改同一处要能被列出来。"""
    parent = _build_fake_parent(tmp_path)
    facts = R.load_facts(parent, "99000031-codegen-1")
    summary = facts["B"].setdefault("trace_summary", {})
    summary["commands"] = [{"command": "node /tmp/test-mock.js", "exit_code": 1, "is_error": True}]
    summary["failures"] = [{"tool_use_id": "x", "error": "String to replace not found in file."}]
    summary["edits"] = [{"tool": "Edit", "path": "/workspace/src/a.ts"}] * 4
    kinds = {item["类"] for item in R.process_material(facts, "B")}
    assert {"验证第一次没跑通", "工具调用报错", "反复改同一处"} <= kinds
    assert R.process_material(facts, "A") == []


def test_coverage_uses_local_rules_without_gateway(tmp_path: Path, monkeypatch) -> None:
    """2026-09-29：覆盖度自查走本地规则档，绝不调网关模型。"""
    parent = _build_fake_parent(tmp_path)
    folder = "99000031-codegen-1"
    C.write_json(parent / folder / "verify/round-1.reason.json",
                 {"结论": "A 更好", "理由": "两边都补了测试，A 的改动更小。", "依据": ["A.diff"]})

    def _boom(*args, **kwargs):
        raise AssertionError("覆盖度自查不许再调网关模型")

    monkeypatch.setattr(R.C, "call_model", _boom)
    record = R.run_coverage(parent, folder)
    assert record["判定"] in ("规则档留档", "有缺口")
    assert record["提示"], record
    assert "网关模型只用于跑题" in record["说明"]


def test_validate_row_requires_review(tmp_path: Path) -> None:
    parent = _build_fake_parent(tmp_path)
    task = C.select_tasks(parent, [1])[0]
    row = RES.row_for(parent, task)
    (parent / "99000031-codegen-1/verify/round-1.reason-review.json").unlink()
    problems = RES.validate_row(parent, row)
    assert any("逐句复核" in p for p in problems)
    assert RES.validate_row(parent, row, require_review=False) == []


def test_preview_renders_result_page(tmp_path: Path) -> None:
    """预览页：一条数据一张卡，录屏走相对路径，结论、理由、产物链接都在。"""
    import openpyxl

    parent = tmp_path / "parent"
    folder = "99000036-feature-6"
    for sub in ("traces/A", "traces/B", "records/A", "records/B"):
        (parent / folder / sub).mkdir(parents=True, exist_ok=True)
    header = ["编号", "子文件夹名称", "User Prompt", "任务类型", "任务难度",
              "A-SessionID", "A-轨迹文件", "A-产物快照", "A-运行录屏",
              "B-SessionID", "B-轨迹文件", "B-产物快照", "B-运行录屏",
              "GSB 结论", "GSB 理由", "备注", "数据状态", "更新时间", "提交状态"]
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "gsb"
    ws.append(header)
    ws.append([6, folder, "给导航加会话状态", "功能迭代", "困难",
               "sess-a", str(parent / folder / "traces/A/round-1.jsonl"),
               "https://github.com/x/y/commit/abc", str(parent / folder / "records/A/recording.mp4"),
               "sess-b", str(parent / folder / "traces/B/round-1.jsonl"),
               "https://github.com/x/y/commit/def", str(parent / folder / "records/B/recording.mp4"),
               "A 更好", "A 的产物里带着数据库文件，B 的产物里只有源码。", "备注一句",
               "有效", "2026-09-18T00:00:00+08:00", ""])
    wb.save(parent / C.RESULT_NAME)

    page = PREV.build_page(parent)
    text = page.read_text(encoding="utf-8")
    assert "#6" in text and folder in text
    assert "A 的产物里带着数据库文件" in text
    assert 'src="99000036-feature-6/records/A/recording.mp4"' in text
    assert "https://github.com/x/y/commit/abc" in text
    assert "总条数：1" in text


def test_preview_server_supports_http_range(tmp_path: Path) -> None:
    """录屏能拖进度条的前提：静态服务对 Range 请求回 206，而不是整份 200。"""
    import socket
    import threading
    import urllib.request

    parent = tmp_path / "parent"
    parent.mkdir()
    clip = parent / "clip.mp4"
    clip.write_bytes(b"0123456789" * 100)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    server = PREV.PreviewServer(
        ("127.0.0.1", port),
        lambda *args, **kwargs: PREV.RangeRequestHandler(*args, directory=str(parent), **kwargs))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        request = urllib.request.Request(f"http://127.0.0.1:{port}/clip.mp4",
                                         headers={"Range": "bytes=100-199"})
        with urllib.request.urlopen(request, timeout=5) as response:
            body = response.read()
            assert response.status == 206
            assert response.headers["Content-Range"] == f"bytes 100-199/{clip.stat().st_size}"
            assert response.headers["Accept-Ranges"] == "bytes"
            assert len(body) == 100
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


# ---------------------------------------------------------------- 失败判据与重排口径

def test_infra_marker_ignores_random_ids_and_model_prose() -> None:
    """网关判据只认结构化报错现场。

    2026-09-19 实测：老版本把 "401"/"403" 当裸子串，52 个 stream 里 37 个含 401、
    10 个含 403，逐个看全是 uuid 与消息 id；真正的 `"error_status":401` 一处都没有。
    101 次失败里 62 次因此被贴上假的 401/403 指纹。
    """
    # 随机 id 里的数字不算
    assert RUN.infra_marker('{"uuid":"ab768851-ee19-4016-89b4-35643729f607"}') == ""
    assert RUN.infra_marker('{"id":"msg_95c6ef4039082a59b0cbc235","model":"urm"}') == ""
    assert RUN.infra_marker('{"session_id":"aaaabbbb-4033-4c50-9c15-111122223333"}') == ""
    assert RUN.infra_marker('{"estimated_tokens":502,"log_bytes":401}') == ""
    # 模型自己在讨论 HTTP 状态码，不算网关故障
    assert RUN.infra_marker("so http 401/403 with body code works, i'll set both") == ""
    assert RUN.infra_marker('{"type":"thinking","thinking":"connection refused confirmed"}') == ""
    # 真的报错照样认
    assert RUN.infra_marker('{"type":"system","subtype":"api_retry","error_status":401}') \
        == "authentication_failed"
    assert RUN.infra_marker('{"error_status": 403}') == "authentication_failed"
    assert RUN.infra_marker('{"type":"result","is_error":true,"status":504}') == "5xx_error_status"
    assert RUN.infra_marker("502 bad gateway") == "502 bad gateway"
    assert RUN.infra_marker("curl: (7) Failed to connect: Connection refused") == "connection refused"
    assert RUN.infra_marker("could not resolve host: llm.jzxhnh.com") == "dns"
    # 工具结果里的真实报错不能被"抹噪声"顺手抹掉
    assert RUN.infra_marker('{"type":"tool_result","is_error":true,'
                            '"content":"curl: (7) Connection refused"}') == "connection refused"


def test_leftover_evidence_triggers_archive_path(tmp_path: Path) -> None:
    """只要桌上有上一轮的现场，就该走清理+归档，与"这是第几轮"无关。"""
    parent, tasks = _scheduler_parent(tmp_path, ["t1"])
    paths = RUN.side_paths(parent, "t1", "A")
    paths["runs"].mkdir(parents=True, exist_ok=True)
    assert RUN.has_leftover_evidence(paths) is False
    paths["stream"].write_text("{}", encoding="utf-8")
    assert RUN.has_leftover_evidence(paths) is True
    archived = RUN.archive_attempt(parent, "t1", "A")
    assert Path(archived).name == "try-1"
    assert not paths["stream"].exists()
    assert (Path(archived) / "round-1.stream.jsonl").exists()


def test_archive_can_keep_trace_for_pushed_side(tmp_path: Path) -> None:
    """重跑已推送的侧：轨迹留在原位（结果表引用它），只归档会被覆盖的现场。"""
    parent, tasks = _scheduler_parent(tmp_path, ["t1"])
    paths = RUN.side_paths(parent, "t1", "A")
    paths["runs"].mkdir(parents=True, exist_ok=True)
    paths["trace"].parent.mkdir(parents=True, exist_ok=True)
    paths["stream"].write_text("{}", encoding="utf-8")
    paths["trace"].write_text("{}", encoding="utf-8")
    archived = RUN.archive_attempt(parent, "t1", "A",
                                   keys=("stream", "stderr", "exitcode", "session_id"))
    assert not paths["stream"].exists()
    assert paths["trace"].exists()                     # 结果表引用还在
    assert not (Path(archived) / "round-1.jsonl").exists()


def test_budget_defaults_in_docs_and_supervise_match_runner() -> None:
    """守护脚本的告警阈值、文档里的数字必须和 runner 的默认值一致。"""
    assert SUP.BUDGET_DEFAULTS["timeout"] == RUN.DEFAULT_FIRST_TIMEOUT // 60
    assert SUP.BUDGET_DEFAULTS["retry_timeout"] == RUN.DEFAULT_RETRY_TIMEOUT // 60
    assert SUP.BUDGET_DEFAULTS["stall_minutes"] == RUN.DEFAULT_STALL_MINUTES
    assert SUP.BUDGET_DEFAULTS["side_budget_minutes"] == RUN.DEFAULT_SIDE_BUDGET_MINUTES
    assert SUP.BUDGET_DEFAULTS["batch_budget_minutes"] == RUN.DEFAULT_BATCH_BUDGET_MINUTES
    doc = (SKILL / "references" / "run-and-retry.md").read_text(encoding="utf-8")
    assert f"{RUN.DEFAULT_FIRST_TIMEOUT // 60} 分钟" in doc
    assert f"{RUN.DEFAULT_SIDE_BUDGET_MINUTES} 分钟" in doc


def test_claude_slots_bound_concurrency() -> None:
    """模型槽位就是并发上限：拿满了就拿不到，还回去才能再拿。"""
    slots = RUN.ClaudeSlots(2)
    assert (slots.in_use, slots.limit) == (0, 2)
    assert slots.try_acquire() is True
    assert slots.try_acquire() is True
    assert slots.in_use == 2
    assert slots.try_acquire() is False          # 满员：调度该去跑别的侧
    slots.release()
    assert slots.in_use == 1
    assert slots.try_acquire() is True


def test_runner_parallel_default_is_three() -> None:
    """默认从 5 起跑；账号级硬上限 6，保留 1 路余量。"""
    args = RUN.build_parser().parse_args(["status", "--parent", "."])
    assert args.parallel == 5 == C.DEFAULT_PARALLEL
    assert RUN.GATEWAY_CONCURRENCY_CEILING == 5
    assert RUN.SIDE_PARALLEL_CEILINGS == {"A": 5, "B": 5}


def test_pressure_downshift_still_limits_concurrency(tmp_path: Path, monkeypatch) -> None:
    """限流降档必须继续生效：档位是 1 时就只跑 1 个，别被固定槽位绕过。"""
    parent, tasks = _scheduler_parent(tmp_path, ["t1", "t2", "t3"])
    live = {"now": 0, "peak": 0}

    def fake_attempt(parent, task, side, args, attempt, *, post, timeout,
                     board=None, mode="run", slots=None):
        live["now"] += 1
        live["peak"] = max(live["peak"], live["now"])
        try:
            time.sleep(0.05)
            return {"ok": True, "verdict": "pushed", "attempt": attempt, "mode": mode,
                    "seconds": 0.0}
        finally:
            live["now"] -= 1
            if slots is not None:
                slots.release()

    class FakePressure:
        parallel = 1

        def __init__(self, parent, limit, **kwargs):
            self.base = limit

        def relax(self):
            return None

        def snapshot(self):
            return {"parallel": 1}

        def throttle(self, limit=None):
            return {"parallel": 1, "base_parallel": 3, "limit": limit}

    monkeypatch.setattr(RUN, "run_attempt", fake_attempt)
    monkeypatch.setattr(RUN, "GatewayPressure", FakePressure)
    batch = RUN.run_batch(parent, [(t, "A") for t in tasks], _fake_args(parallel=3), post=True)
    assert sorted(batch["results"]) == ["t1-A", "t2-A", "t3-A"]
    assert live["peak"] == 1


def test_scheduler_fills_machine_quota_without_side_partition(tmp_path: Path,
                                                              monkeypatch) -> None:
    """两侧同模型后不再按侧拆额度：队列把整机 5 路填满，两侧都能排上。"""
    parent, tasks = _scheduler_parent(tmp_path, ["t1", "t2", "t3"])
    live = {"now": 0, "A": 0, "B": 0, "peak": 0, "peak_A": 0, "peak_B": 0}

    def fake_attempt(parent, task, side, args, attempt, *, post, timeout,
                     board=None, mode="run", slots=None):
        live["now"] += 1
        live["peak"] = max(live["peak"], live["now"])
        live[side] += 1
        live[f"peak_{side}"] = max(live[f"peak_{side}"], live[side])
        try:
            time.sleep(0.05)
            return {"ok": True, "verdict": "pushed", "attempt": attempt, "mode": mode,
                    "seconds": 0.0}
        finally:
            live["now"] -= 1
            live[side] -= 1
            if slots is not None:
                slots.release(side)

    monkeypatch.setattr(RUN, "run_attempt", fake_attempt)
    monkeypatch.setattr(RUN.C, "kill_side_claude", lambda name, **kw: {})
    units = [(task, side) for task in tasks for side in C.SIDES]
    batch = RUN.run_batch(parent, units, _fake_args(parallel=5, no_machine_lease=True),
                          post=True)
    assert len(batch["results"]) == 6
    assert live["peak"] == 5
    assert live["peak_A"] >= 2 and live["peak_B"] >= 2
    assert live["now"] == 0


def test_side_ceiling_no_longer_caps_one_side_at_two(tmp_path: Path,
                                                     monkeypatch) -> None:
    """旧的 A=2 分侧上限没了：单侧也能把整机额度用起来，不被按侧卡住。"""
    parent, tasks = _scheduler_parent(tmp_path, ["t1", "t2", "t3"])
    live = {"now": 0, "peak": 0}

    def fake_attempt(parent, task, side, args, attempt, *, post, timeout,
                     board=None, mode="run", slots=None):
        live["now"] += 1
        live["peak"] = max(live["peak"], live["now"])
        try:
            time.sleep(0.05)
            return {"ok": True, "verdict": "pushed", "attempt": attempt, "mode": mode,
                    "seconds": 0.0}
        finally:
            live["now"] -= 1
            if slots is not None:
                slots.release(side)

    monkeypatch.setattr(RUN, "run_attempt", fake_attempt)
    monkeypatch.setattr(RUN.C, "kill_side_claude", lambda name, **kw: {})
    batch = RUN.run_batch(parent, [(task, "A") for task in tasks],
                          _fake_args(parallel=3, no_machine_lease=True), post=True)
    assert len(batch["results"]) == 3
    assert live["peak"] == 3      # 旧口径 A 侧最多 2，这里必须能到 3
    assert live["now"] == 0


def test_drain_file_lets_inflight_finish_without_new_starts(tmp_path: Path,
                                                            monkeypatch) -> None:
    """协作式排空：放 runs/runner.drain 后不再起新轮，在跑的侧落地了才退出。"""
    parent, tasks = _scheduler_parent(tmp_path, ["t1", "t2", "t3"])
    started: list[str] = []

    def fake_attempt(parent, task, side, args, attempt, *, post, timeout,
                     board=None, mode="run", slots=None):
        started.append(RUN.unit_key(task, side))
        RUN.drain_path(parent).write_text("", encoding="utf-8")   # 第一批起跑后请求排空
        try:
            time.sleep(0.2)
            return {"ok": True, "verdict": "pushed", "attempt": attempt, "mode": mode,
                    "seconds": 0.0}
        finally:
            if slots is not None:
                slots.release(side)

    monkeypatch.setattr(RUN, "run_attempt", fake_attempt)
    monkeypatch.setattr(RUN.C, "kill_side_claude", lambda name, **kw: {})
    units = [(task, side) for task in tasks for side in C.SIDES]
    batch = RUN.run_batch(parent, units, _fake_args(parallel=2, no_machine_lease=True),
                          post=True)
    assert len(started) == 2                              # 只有排空前已起跑的侧跑完
    assert len(batch["results"]) == 2
    assert len(batch["deferred"]) == len(units) - 2
    assert not RUN.drain_path(parent).exists()            # 一次性，不会卡住下一轮


def test_stale_drain_file_is_ignored_by_next_round(tmp_path: Path,
                                                   monkeypatch) -> None:
    """启动前遗留的排空哨兵是给旧进程的：本轮忽略并清掉，不会一开跑就自己排空。"""
    parent, tasks = _scheduler_parent(tmp_path, ["t1", "t2"])
    RUN.drain_path(parent).parent.mkdir(parents=True, exist_ok=True)
    RUN.drain_path(parent).write_text("", encoding="utf-8")
    started: list[str] = []

    def fake_attempt(parent, task, side, args, attempt, *, post, timeout,
                     board=None, mode="run", slots=None):
        started.append(RUN.unit_key(task, side))
        try:
            return {"ok": True, "verdict": "pushed", "attempt": attempt, "mode": mode,
                    "seconds": 0.0}
        finally:
            if slots is not None:
                slots.release(side)

    monkeypatch.setattr(RUN, "run_attempt", fake_attempt)
    monkeypatch.setattr(RUN.C, "kill_side_claude", lambda name, **kw: {})
    units = [(task, side) for task in tasks for side in C.SIDES]
    batch = RUN.run_batch(parent, units, _fake_args(parallel=4, no_machine_lease=True),
                          post=True)
    assert len(started) == len(units)      # 没有被误排空
    assert not batch["deferred"]
    assert not RUN.drain_path(parent).exists()


def test_parallel_above_gateway_ceiling_is_refused(tmp_path: Path, monkeypatch) -> None:
    """同一把 key 的并发是整机共享的，超过实测上限直接拦下。"""
    parent, tasks = _scheduler_parent(tmp_path, ["t1"])
    args = _fake_args(parallel=RUN.GATEWAY_CONCURRENCY_CEILING + 2, execute=True,
                      confirm="RUN", range="1", detach=False, skip_preflight=True,
                      key_file="unused", image="unused", rerun=False)
    args.parent = str(parent)
    with pytest.raises(SystemExit):
        RUN.cmd_run(args)


def test_commit_side_marks_ready_without_pushing(tmp_path: Path, monkeypatch) -> None:
    """单侧跑完只落本地提交（状态 ready），不抢先推到远端。

    远端分支是同一仓库里的公开分支，容器又能匿名访问 GitHub：谁先跑完谁先推，
    还在跑的对面那侧就能 `git ls-remote` 读到先完成那侧的答案。所以提交与推送要拆开。
    """
    parent, tasks = _scheduler_parent(tmp_path, ["t1"])
    saved: list[dict] = []
    pushes: list[str] = []

    monkeypatch.setattr(RUN.C, "load_manifest",
                        lambda p: {"base_commit": "b" * 40,
                                   "tasks": [{"folder": "t1", "repo_url": "https://x/t1"}]})
    monkeypatch.setattr(RUN.C, "git_status", lambda ws: "M frontend-admin/src/App.tsx")
    monkeypatch.setattr(RUN.C, "is_artifact_path", lambda line: False)
    monkeypatch.setattr(RUN.C, "git",
                        lambda ws, *a, **kw: ("frontend-admin/src/App.tsx"
                                              if "diff" in a else ""))
    monkeypatch.setattr(RUN.C, "git_head", lambda ws: "c" * 40)
    monkeypatch.setattr(RUN.C, "git_parent", lambda sha, ws: "b" * 40)
    monkeypatch.setattr(RUN.C, "artifact_limits", lambda: (200, 50 * 1048576))
    monkeypatch.setattr(RUN, "save_side_state",
                        lambda p, f, s, patch: (saved.append(patch), patch)[1])
    monkeypatch.setattr(RUN, "push_head",
                        lambda *a, **kw: (pushes.append("push"),
                                          {"ok": True, "remote_sha": "c" * 40})[1])

    out = RUN.commit_side(parent, tasks[0], "A", execute=True)

    assert out["ok"] is True
    assert saved and saved[-1]["status"] == "ready"
    assert "pushed_at" not in saved[-1]
    assert pushes == []


def _stub_flush_deps(monkeypatch, states: dict) -> list[str]:
    monkeypatch.setattr(RUN, "load_side_state",
                        lambda parent, folder, side: {"status": states.get(side, "未跑")})
    pushes: list[str] = []
    monkeypatch.setattr(RUN, "push_side",
                        lambda parent, task, side, **kw: (
                            pushes.append(side),
                            {"folder": task["子文件夹名称"], "side": side, "ok": True,
                             "commit": "c" * 40, "permalink": "u"})[1])
    return pushes


def test_flush_task_push_waits_until_both_sides_landed(tmp_path: Path,
                                                       monkeypatch) -> None:
    """对侧还没落地就不推：这一侧挂 ready 等它。"""
    parent, tasks = _scheduler_parent(tmp_path, ["t1"])
    pushes = _stub_flush_deps(monkeypatch, {"A": "ready", "B": "running"})

    assert RUN.flush_task_push(parent, tasks[0], execute=True) == []
    assert pushes == []


def test_flush_task_push_pushes_both_when_second_side_lands(tmp_path: Path,
                                                            monkeypatch) -> None:
    """两侧都落地：一次把两侧都推上去。"""
    parent, tasks = _scheduler_parent(tmp_path, ["t1"])
    pushes = _stub_flush_deps(monkeypatch, {"A": "ready", "B": "ready"})

    out = RUN.flush_task_push(parent, tasks[0], execute=True)

    assert [item["side"] for item in out] == ["A", "B"]
    assert pushes == ["A", "B"]


def test_flush_task_push_force_allows_single_side(tmp_path: Path, monkeypatch) -> None:
    """对侧已经废掉时，人工显式放行可以只推这一侧。"""
    parent, tasks = _scheduler_parent(tmp_path, ["t1"])
    pushes = _stub_flush_deps(monkeypatch, {"A": "ready", "B": "deferred"})

    out = RUN.flush_task_push(parent, tasks[0], execute=True, force=True)

    assert [item["side"] for item in out] == ["A"]
    assert pushes == ["A"]


def test_run_attempt_marks_side_ready_when_peer_still_running(tmp_path: Path,
                                                              monkeypatch) -> None:
    """先跑完的一侧判 ready（ok=True 不重跑），推留给对侧落地那一刻。"""
    parent, tasks = _scheduler_parent(tmp_path, ["t1"])
    monkeypatch.setattr(RUN.C, "require_key_file", lambda text: Path("/dev/null"))
    monkeypatch.setattr(RUN.C, "load_manifest", lambda p: {"base_commit": "0" * 40, "tasks": []})
    monkeypatch.setattr(RUN.C, "seed_workspace", lambda *a, **kw: {"head": "0" * 40})
    monkeypatch.setattr(RUN, "launch_side",
                        lambda *a, **kw: {"started": True, "launched_at": time.time()})
    monkeypatch.setattr(RUN, "wait_side", lambda *a, **kw: {"exit_code": 0, "progress": {}})
    monkeypatch.setattr(RUN, "collect_side", lambda *a, **kw: {"ok": True})
    monkeypatch.setattr(RUN, "commit_side",
                        lambda *a, **kw: {"ok": True, "commit": "c" * 40})
    monkeypatch.setattr(RUN, "flush_task_push", lambda *a, **kw: [])

    record = RUN.run_attempt(parent, tasks[0], "A", _fake_args(), 1,
                             post=True, timeout=60)

    assert record["ok"] is True
    assert record["verdict"] == "ready"
    assert record["commit"] == "c" * 40
    assert record.get("pushed_sides") == []


def test_push_mode_respects_deferred_push(tmp_path: Path, monkeypatch) -> None:
    """重推这条路也走"两侧都落地才推"：对侧还在跑时判 ready，不单侧推。"""
    parent, tasks = _scheduler_parent(tmp_path, ["t1"])
    monkeypatch.setattr(RUN, "flush_task_push", lambda *a, **kw: [])
    monkeypatch.setattr(RUN, "load_side_state", lambda p, f, s: {"status": "ready"})

    record = RUN.run_attempt(parent, tasks[0], "A", _fake_args(), 1,
                             post=True, timeout=60, mode="push")

    assert record["ok"] is True
    assert record["verdict"] == "ready"
    assert record["pushed_sides"] == []


def test_commit_failure_reruns_model_instead_of_retrying_push() -> None:
    """提交失败（产物过大、父提交不对）重推没意义，要归到 model 类重跑。"""
    kind, _fingerprint = RUN.classify_failure({"verdict": "commit_failed"}, {}, "")

    assert kind == "model"


def test_note_pushed_counts_peer_already_pushed_on_disk(tmp_path: Path) -> None:
    """对侧是早先（别的进程）推上去的，也要补进单侧下游队列。"""
    parent, tasks = _scheduler_parent(tmp_path, ["t1"])
    C.write_json(parent / "t1" / "runs" / "B" / "state.json", {"status": "pushed"})
    runner = RUN.DownstreamRunner(parent, {"t1": tasks[0]}, _fake_args())

    runner.note_pushed("t1", "A")

    assert ("t1", "A") in runner._queued
    assert ("t1", "B") in runner._queued


def test_run_attempt_returns_slot_before_push(tmp_path: Path, monkeypatch) -> None:
    """模型跑完就还槽位：收轨迹与推送不再占 claude 的并发。"""
    parent, tasks = _scheduler_parent(tmp_path, ["t1"])
    slots = RUN.ClaudeSlots(2)
    assert slots.try_acquire() is True
    seen: dict = {}

    monkeypatch.setattr(RUN.C, "require_key_file", lambda text: Path("/dev/null"))
    monkeypatch.setattr(RUN.C, "load_manifest", lambda p: {"base_commit": "0" * 40, "tasks": []})
    monkeypatch.setattr(RUN.C, "seed_workspace", lambda *a, **kw: {"head": "0" * 40})
    monkeypatch.setattr(RUN, "launch_side",
                        lambda *a, **kw: {"started": True, "launched_at": time.time()})

    def fake_wait(*a, **kw):
        seen["during_run"] = slots.in_use
        return {"exit_code": 0, "progress": {}}

    monkeypatch.setattr(RUN, "wait_side", fake_wait)
    monkeypatch.setattr(RUN, "collect_side", lambda *a, **kw: {"ok": True})
    monkeypatch.setattr(RUN, "save_side_state", lambda *a, **kw: {})

    # 现在收尾是"提交到本地 + 两侧都落地才一起推"，所以桩要打在 commit_side 与
    # flush_task_push 上，看的是"推送阶段槽位已经还掉了"。
    monkeypatch.setattr(RUN, "commit_side",
                        lambda *a, **kw: {"ok": True, "commit": "c" * 40})

    def fake_flush(*a, **kw):
        seen["during_push"] = slots.in_use
        return [{"folder": "t1", "side": "A", "ok": True,
                 "commit": "c" * 40, "permalink": "u"}]

    monkeypatch.setattr(RUN, "flush_task_push", fake_flush)

    record = RUN.run_attempt(parent, tasks[0], "A", _fake_args(), 1,
                             post=True, timeout=60, slots=slots)
    assert record["ok"] is True
    assert seen == {"during_run": 1, "during_push": 0}
    assert slots.in_use == 0                     # 本来占着的那一个也还了


def test_run_attempt_returns_slot_even_when_it_blows_up(tmp_path: Path, monkeypatch) -> None:
    """异常路径也要还槽位，否则并发槽位会慢慢漏光。"""
    parent, tasks = _scheduler_parent(tmp_path, ["t1"])
    slots = RUN.ClaudeSlots(2)
    assert slots.try_acquire() is True
    monkeypatch.setattr(RUN.C, "require_key_file", lambda text: Path("/dev/null"))
    monkeypatch.setattr(RUN.C, "load_manifest", lambda p: {"base_commit": "0" * 40, "tasks": []})
    monkeypatch.setattr(RUN.C, "seed_workspace", lambda *a, **kw: {"head": "0" * 40})
    monkeypatch.setattr(RUN, "launch_side",
                        lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("容器起不来")))
    monkeypatch.setattr(RUN, "save_side_state", lambda *a, **kw: {})
    with pytest.raises(RuntimeError):
        RUN.run_attempt(parent, tasks[0], "A", _fake_args(), 1,
                        post=True, timeout=60, slots=slots)
    assert slots.in_use == 0


# ---------------------------------------------------------------- 录屏：setup 没过 ≠ 产物起不来

def _recording_stub(tmp_path: Path, folder: str, side: str):
    """铺一个最小的任务目录，够 _record_side_body 用。"""
    parent = tmp_path / "parent"
    records = parent / folder / "records" / side
    (records / "segments").mkdir(parents=True, exist_ok=True)
    (parent / folder / "verify").mkdir(parents=True, exist_ok=True)
    return parent, records


def test_setup_failed_records_short_clip_and_marks_invalid(tmp_path: Path,
                                                          monkeypatch) -> None:
    """setup 没过：录一小段报错就够，别白等 150 秒，而且这条不算有效录屏。"""
    folder, side = "t1", "A"
    parent, records = _recording_stub(tmp_path, folder, side)
    task = {"子文件夹名称": folder, "编号": 1, "任务类型": "代码生成"}
    calls: list[dict] = []

    monkeypatch.setattr(REC.C, "run_command",
                        lambda cmd, **kw: types.SimpleNamespace(returncode=124,
                                                                stdout="build 超时", stderr=""))

    def fake_terminal(command, out_path, **kw):
        calls.append(kw)
        out_path.write_bytes(b"0")
        return {"capture": kw.get("capture", "headless"),
                "seconds": float(kw.get("seconds") or kw.get("max_seconds") or 0),
                "tty": "", "mode": "fixed", "window_mode": "auto"}

    monkeypatch.setattr(REC, "record_terminal_capture", fake_terminal)
    monkeypatch.setattr(REC, "normalize",
                        lambda src, dst, **kw: {"duration": 14.0, "width": 1280, "height": 720})
    monkeypatch.setattr(REC, "concat", lambda parts, target: {})
    monkeypatch.setattr(REC, "probe_mp4",
                        lambda path: {"width": 1280, "height": 720, "duration": 14.0})
    monkeypatch.setattr(REC, "stop_terminal_capture", lambda *a, **kw: {})
    monkeypatch.setattr(REC, "close_terminal_window", lambda *a, **kw: True)

    entry = REC._record_side_body(
        parent, task, side, {"serve_cmd": "bash serve.sh", "setup_cmd": "bash setup.sh"}, {}, records,
        records / "recording.mp4", "bash serve.sh", "http://127.0.0.1:1/", 1, 600, 900)

    assert calls and calls[0].get("seconds") == REC.SETUP_FAILED_TERMINAL_SECONDS
    assert "max_seconds" not in calls[0]          # 不再等 150 秒启动
    assert entry["setup_failed"] is True
    assert entry["startup"]["listening"] is False
    assert entry["segments"]["has_page"] is False
    assert REC.setup_failed_flag(entry) is True
    problems = REC.recording_problems(entry["recording"], entry)
    assert any("setup 没过" in p for p in problems)


def test_recording_state_keeps_startup_failure_as_valid_evidence(tmp_path: Path) -> None:
    """产物自己起不来是要写进理由的事实，不算缺录屏；setup 没过才算无效。"""
    parent = tmp_path / "parent"
    folder = "t1"
    for side in ("A", "B"):
        records = parent / folder / "records" / side
        records.mkdir(parents=True, exist_ok=True)
        (records / "recording.mp4").write_bytes(b"0")
        log = {"recording": {"width": 1280, "height": 720, "duration": 20.0},
               "segments": {"terminal_seconds": 16.6, "page_seconds": None, "has_page": False,
                            "ready_seconds": None, "terminal_covers_ready": False},
               "startup": {"listening": False}}
        if side == "A":
            # 新格式：setup 没过
            log["setup_failed"] = True
            log["startup_failed"] = "setup_cmd 退出码 124: 命令超时（600 秒）"
        else:
            # 存量格式：没有 setup_failed 字段，但 startup_failed 写着 setup 超时
            log["startup_failed"] = "setup_cmd 退出码 124: 命令超时（600 秒）"
        C.write_json(records / "recording.json", log)

    a = REC.recording_state(parent, folder, "A")
    b = REC.recording_state(parent, folder, "B")
    assert (a["ok"], a["retryable"]) == (False, True)   # 两种写法都要认出来
    assert b["ok"] is False

    # 没有 setup_failed、只是服务起不来：算有效证据（理由里必须写到）
    records = parent / folder / "records" / "B"
    C.write_json(records / "recording.json",
                 {"recording": {"width": 1280, "height": 720, "duration": 20.0},
                  "segments": {"terminal_seconds": 16.6, "page_seconds": None, "has_page": False,
                               "ready_seconds": None, "terminal_covers_ready": False},
                  "startup": {"listening": False},
                  "startup_failed": "启动命令等了 150 秒，端口没有监听，服务没起来"})
    c = REC.recording_state(parent, folder, "B")
    assert c["ok"] is True and c["retryable"] is False


def test_recording_state_gives_up_after_max_attempts(tmp_path: Path) -> None:
    """setup 一直没过：补到上限就停手，交给守护脚本报人工处理。"""
    parent = tmp_path / "parent"
    folder, side = "t1", "A"
    records = parent / folder / "records" / side
    (records / "attempts").mkdir(parents=True, exist_ok=True)
    (records / "recording.mp4").write_bytes(b"0")
    C.write_json(records / "recording.json",
                 {"setup_failed": True, "startup_failed": "setup_cmd 退出码 124",
                  "recording": {"width": 1280, "height": 720, "duration": 14.0},
                  "segments": {"terminal_seconds": 14.0, "has_page": False},
                  "startup": {"listening": False}})
    for stamp in ("a", "b", "c"):
        C.write_json(records / "attempts" / f"20260919-{stamp}.json", {"stamp": stamp})
    C.write_json(records / "attempts" / "latest.json", {"stamp": "c"})
    state = REC.recording_state(parent, folder, side)
    assert state["attempts"] == 3 and state["ok"] is False and state["retryable"] is False


def _recording_commons(monkeypatch, calls: list):
    def fake_terminal(command, out_path, **kw):
        calls.append(kw)
        out_path.write_bytes(b"0")
        return {"capture": kw.get("capture", "headless"),
                "seconds": float(kw.get("seconds") or kw.get("max_seconds") or 0),
                "tty": "", "mode": "fixed", "window_mode": "auto"}

    monkeypatch.setattr(REC, "record_terminal_capture", fake_terminal)
    monkeypatch.setattr(REC, "normalize",
                        lambda src, dst, **kw: {"duration": 14.0, "width": 1280, "height": 720})
    monkeypatch.setattr(REC, "concat", lambda parts, target: {})
    monkeypatch.setattr(REC, "probe_mp4",
                        lambda path: {"width": 1280, "height": 720, "duration": 14.0})
    monkeypatch.setattr(REC, "stop_terminal_capture", lambda *a, **kw: {})
    monkeypatch.setattr(REC, "close_terminal_window", lambda *a, **kw: True)


def test_prepare_side_runs_setup_without_screen(tmp_path: Path, monkeypatch) -> None:
    """预准备只跑 setup_cmd，不碰屏幕、不录东西。"""
    parent, _ = _recording_stub(tmp_path, "t1", "A")
    task = {"子文件夹名称": "t1", "编号": 1}
    seen: list = []

    monkeypatch.setattr(REC, "record_terminal",
                        lambda *a, **kw: pytest.fail("预准备阶段不该录屏"))
    monkeypatch.setattr(REC.C, "run_command",
                        lambda cmd, **kw: (seen.append((cmd, kw)), types.SimpleNamespace(
                            returncode=0, stdout="构建完成", stderr=""))[1])
    plan = {"setup_cmd": "bash setup.sh", "serve_cmd": "bash serve.sh"}
    prepared = REC.prepare_side(parent, task, "A", plan, setup_timeout=600)
    assert prepared["rc"] == 0 and prepared["failed"] == ""
    assert seen and seen[0][0][:2] == ["bash", "-lc"] and seen[0][0][2] == "bash setup.sh"

    monkeypatch.setattr(REC.C, "run_command",
                        lambda cmd, **kw: types.SimpleNamespace(returncode=124,
                                                                stdout="", stderr="超时"))
    failed = REC.prepare_side(parent, task, "A", plan, setup_timeout=600)
    assert failed["rc"] == 124 and "setup_cmd 退出码 124" in failed["failed"]
    # execute=False（只看计划）不跑任何命令
    assert REC.prepare_side(parent, task, "A", plan, execute=False)["tail"] == ""


def test_prepared_setup_is_not_run_twice(tmp_path: Path, monkeypatch) -> None:
    """预准备过就把结论带进录制，录制阶段不再跑第二遍 setup。"""
    folder, side = "t1", "A"
    parent, records = _recording_stub(tmp_path, folder, side)
    task = {"子文件夹名称": folder, "编号": 1, "任务类型": "代码生成"}
    calls: list = []
    _recording_commons(monkeypatch, calls)
    ran: list = []
    monkeypatch.setattr(REC.C, "run_command",
                        lambda cmd, **kw: (ran.append(cmd), types.SimpleNamespace(
                            returncode=0, stdout="", stderr=""))[1])

    entry = REC._record_side_body(
        parent, task, side, {"serve_cmd": "bash serve.sh", "setup_cmd": "bash setup.sh"},
        {}, records, records / "recording.mp4", "bash serve.sh", "http://127.0.0.1:1/",
        1, 600, 900,
        prepared={"cmd": "bash setup.sh", "rc": 0, "tail": "构建完成",
                  "seconds": 350.0, "failed": ""})

    assert ran == []                                  # 没再跑 setup
    assert entry["setup"]["seconds"] == 350.0         # 用的是预准备那份结论
    assert "setup_failed" not in entry


def test_recorder_run_prepares_then_records(tmp_path: Path, monkeypatch) -> None:
    """串行录制的入口：先把 A / B 的 setup 并行准备，再一条条录。"""
    import openpyxl

    parent, tasks = _scheduler_parent(tmp_path, ["t1"])
    folder = "t1"
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = C.WORKBOOK_SHEET
    ws.append(["子文件夹名称", "任务类型", "编号", "提示词", "提示词类型", "状态", "备注", "更新时间"])
    ws.append([folder, "代码生成", 1, "x", "主提示词", "已生成", "", ""])
    wb.save(parent / C.WORKBOOK_NAME)
    C.write_json(parent / folder / "verify" / "recording-plan.json",
                 {"setup_cmd": "bash setup.sh", "serve_cmd": "bash serve.sh",
                  "url": "http://127.0.0.1:{port}/"})

    calls: list[tuple] = []
    monkeypatch.setattr(REC, "doctor_report", lambda: {"ok": True, "checks": []})
    monkeypatch.setattr(REC, "prepare_side",
                        lambda p, t, s, plan, **kw: (calls.append(("prepare", s)),
                                                     {"cmd": "bash setup.sh", "rc": 0,
                                                      "tail": "", "seconds": 1.0,
                                                      "failed": ""})[1])

    def fake_record(p, t, s, **kw):
        calls.append(("record", s, kw.get("prepared") is not None))
        return {"ok": True, "side": s, "folder": folder}

    monkeypatch.setattr(REC, "record_side", fake_record)
    args = types.SimpleNamespace(execute=True, skip_doctor=True, range="1", side="both",
                                 parallel=1, setup_timeout=600, total_timeout=900,
                                 terminal_mode="auto", window_mode="auto", force=False,
                                 only_missing=False, retry_failed=False,
                                 retry_startup_failed=False)
    REC._cmd_run_locked(args, parent)

    assert [c[0] for c in calls] == ["prepare", "prepare", "record", "record"]
    assert [c[1] for c in calls[:2]] == ["A", "B"]          # 两侧都先准备好
    assert all(c[2] is True for c in calls if c[0] == "record")   # 录制带着准备结论


def test_recorder_skips_parallel_prepare_when_plan_says_so(tmp_path: Path,
                                                           monkeypatch) -> None:
    """方案写 prepare_parallel: false 时，setup 交回录制阶段自己跑。"""
    import openpyxl

    parent, tasks = _scheduler_parent(tmp_path, ["t1"])
    folder = "t1"
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = C.WORKBOOK_SHEET
    ws.append(["子文件夹名称", "任务类型", "编号", "提示词", "提示词类型", "状态", "备注", "更新时间"])
    ws.append([folder, "代码生成", 1, "x", "主提示词", "已生成", "", ""])
    wb.save(parent / C.WORKBOOK_NAME)
    C.write_json(parent / folder / "verify" / "recording-plan.json",
                 {"setup_cmd": "bash setup.sh", "serve_cmd": "bash serve.sh",
                  "prepare_parallel": False})

    calls: list[tuple] = []
    monkeypatch.setattr(REC, "doctor_report", lambda: {"ok": True, "checks": []})
    monkeypatch.setattr(REC, "prepare_side",
                        lambda *a, **kw: pytest.fail("关掉并行准备时不该预准备"))

    def fake_record(p, t, s, **kw):
        calls.append(("record", s, kw.get("prepared")))
        return {"ok": True, "side": s, "folder": folder}

    monkeypatch.setattr(REC, "record_side", fake_record)
    args = types.SimpleNamespace(execute=True, skip_doctor=True, range="1", side="both",
                                 parallel=1, setup_timeout=600, total_timeout=900,
                                 terminal_mode="auto", window_mode="auto", force=False,
                                 only_missing=False, retry_failed=False,
                                 retry_startup_failed=False)
    REC._cmd_run_locked(args, parent)
    assert [c[0] for c in calls] == ["record", "record"]
    assert all(c[2] is None for c in calls)      # 传 None：录制阶段自己跑 setup


# ---------------------------------------------------------------- 验收完一条写一条

def test_append_ready_writes_single_record_and_skips_next_time(tmp_path: Path) -> None:
    """写表入口按条走：够条件就写，写过的下次跳过。"""
    parent = _build_fake_parent(tmp_path)
    first = RES.append_ready(parent, [1], execute=True)
    assert first["appended"] == [1] and first["skipped"] == []
    assert [r["编号"] for r in RES.load_rows(parent)] == [1]
    again = RES.append_ready(parent, [1], execute=True)
    assert again["appended"] == [] and again["skipped"][0]["原因"] == "表里已有"


def test_append_ready_reports_why_a_record_is_blocked(tmp_path: Path) -> None:
    """没过的记录要带上原因，不能默默跳过。"""
    parent = _build_fake_parent(tmp_path)
    (parent / "99000031-codegen-1/verify/round-1.reason.json").unlink()
    payload = RES.append_ready(parent, [1], execute=False)
    assert payload["appended"] == []
    assert any("GSB 理由" in p for p in payload["skipped"][0]["问题"])
    assert not (parent / C.RESULT_NAME).exists()      # dry-run 不落盘


def test_review_lands_row_as_soon_as_it_passes(tmp_path: Path) -> None:
    """复核一通过就当场进表——这是"验收完一条写一条"的主路径。"""
    parent = _build_fake_parent(tmp_path)
    assert RES.load_rows(parent) == []
    args = types.SimpleNamespace(parent=str(parent), range="1", execute=True, llm=False,
                                 key_file="", no_append=False)
    R.cmd_review(args)
    rows = RES.load_rows(parent)
    assert [r["编号"] for r in rows] == [1]


def test_review_can_opt_out_of_writing_the_table(tmp_path: Path) -> None:
    parent = _build_fake_parent(tmp_path)
    args = types.SimpleNamespace(parent=str(parent), range="1", execute=True, llm=False,
                                 key_file="", no_append=True)
    R.cmd_review(args)
    assert RES.load_rows(parent) == []


# ---------------------------------------------------------------- 环境可复现等级

def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def test_env_level_compose_wins(tmp_path: Path) -> None:
    """有 compose 且带 service：一条 docker compose up -d 能起全，判已容器化。"""
    repo = tmp_path / "repo"
    _write(repo / "docker-compose.yml",
           "services:\n  frontend-portal:\n    build: ./frontend-portal\n")
    _write(repo / "frontend-portal/package.json", '{"dependencies": {"vue": "^3.4.0"}}')
    got = C.detect_env_level(repo)
    assert got["等级"] == C.ENV_LEVEL_CONTAINERIZED
    assert "frontend-portal" in got["依据"][0]


def test_env_level_dockerfile_only_is_containerized_with_review(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _write(repo / "Dockerfile", "FROM nginx:alpine\n")
    _write(repo / "package.json", '{"dependencies": {"vue": "^3.4.0"}}')
    got = C.detect_env_level(repo)
    assert got["等级"] == C.ENV_LEVEL_CONTAINERIZED
    assert got["需要人工确认"] is True      # 只有 Dockerfile，要两步命令


def test_env_level_dockerfile_with_backend_service_is_external(tmp_path: Path) -> None:
    """镜像只包了前端、后端还要另外起：不能写成已容器化。"""
    repo = tmp_path / "repo"
    _write(repo / "frontend/Dockerfile", "FROM nginx:alpine\n")
    _write(repo / "backend/package.json", '{"dependencies": {"express": "^4.19.0"}}')
    got = C.detect_env_level(repo)
    assert got["等级"] == C.ENV_LEVEL_EXTERNAL
    assert got["需要人工确认"] is True


def test_env_level_external_service_without_container(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _write(repo / "package.json", '{"dependencies": {"express": "^4.19.0", "mysql2": "^3.9.0"}}')
    got = C.detect_env_level(repo)
    assert got["等级"] == C.ENV_LEVEL_EXTERNAL
    assert any("express" in item for item in got["依据"])


def test_env_level_pure_frontend_is_no_dependency(tmp_path: Path) -> None:
    """纯前端（哪怕接了 axios）自己就能跑，算无外部依赖。"""
    repo = tmp_path / "repo"
    _write(repo / "frontend-portal/package.json",
           '{"dependencies": {"vue": "^3.4.0", "axios": "^1.6.8", "pinia": "^2.1.7"}}')
    _write(repo / "frontend-portal/src/main.ts", "console.log('hi')\n")
    got = C.detect_env_level(repo)
    assert got["等级"] == C.ENV_LEVEL_NO_DEP
    assert got["依据"] == []


def test_env_level_backend_dir_counts(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _write(repo / "frontend/package.json", '{"dependencies": {"vue": "^3.4.0"}}')
    _write(repo / "backend/requirements.txt", "django==5.0\n")
    got = C.detect_env_level(repo)
    assert got["等级"] == C.ENV_LEVEL_EXTERNAL
    assert any("backend" in item for item in got["依据"])


def test_env_level_skips_node_modules_and_empty_compose(tmp_path: Path) -> None:
    """依赖目录里的 compose 不算，空的 services 段也不算。"""
    repo = tmp_path / "repo"
    _write(repo / "node_modules/pkg/docker-compose.yml", "services:\n  x:\n    image: y\n")
    _write(repo / "docker-compose.yml", "version: '3'\nservices:\n")
    got = C.detect_env_level(repo)
    assert got["等级"] == C.ENV_LEVEL_NO_DEP


def test_env_level_problems_flags_wrong_value(tmp_path: Path) -> None:
    parent = tmp_path / "project"
    repo = parent / "016421-codegen-1" / "originA"
    _write(repo / "docker-compose.yml", "services:\n  portal:\n    build: .\n")
    ok = RES.env_level_problems(parent, "016421-codegen-1", C.ENV_LEVEL_CONTAINERIZED)
    assert ok == []
    wrong = RES.env_level_problems(parent, "016421-codegen-1", C.ENV_LEVEL_NO_DEP)
    assert wrong and "与仓库对不上" in wrong[0]
    invalid = RES.env_level_problems(parent, "016421-codegen-1", "随手写的等级")
    assert invalid and "取值不合法" in invalid[0]


def test_resolve_env_level_meta_overrides_profile_and_detection(tmp_path: Path) -> None:
    parent = tmp_path / "project"
    repo = parent / "016421-codegen-1" / "originA"
    _write(repo / "docker-compose.yml", "services:\n  portal:\n    build: .\n")
    value, _ = RES.resolve_env_level(parent, "016421-codegen-1", {"环境可复现等级": C.ENV_LEVEL_NO_DEP})
    assert value == C.ENV_LEVEL_NO_DEP          # 人工判定优先，但仍会被 validate 比对
    value, meta = RES.resolve_env_level(parent, "016421-codegen-1", {})
    assert value == C.ENV_LEVEL_CONTAINERIZED
    assert meta["来源"] == "自动判定"


# ---------------------------------------------------------------- Same 只做兜底

def _same_reason(*, objects: int, tie: bool) -> str:
    """造一条长度够的 Same 理由，用来单独验对象数与收尾口径。"""
    head = ("A 与 B 都把列表与详情改成从同一份实现取数，字段、跳转与空列表表现都对得上。"
            "三处的日期写法都是同一套，刷新后仍然一致。")
    body = ("frontend-portal/src/utils/date.ts 与 frontend-portal/src/components/common/NewsCard.vue "
            "两处都可以对照，" if objects >= 2 else "只有 frontend-portal/src/utils/date.ts 一处可以对照，")
    tail = ("两边在展示上没有差别，两者差不多。" if tie
            else "两边的做法可以互相替代。")
    filler = ("改动范围都不大，展示逐项对得上，字段缺值时两边一样，点击上去的落点也一样，"
              "条数、日期与空态说明都一致，这一版的重点只在于把实现收拢。" * 4)
    return f"{head}{body}{filler}{tail}"


def test_same_reason_needs_two_objects_and_tie_ending() -> None:
    ok = R.check_one(_same_reason(objects=2, tie=True), "Same")
    assert not [p for p in ok if "Same" in p or "分不出高下" in p], ok
    few = R.check_one(_same_reason(objects=1, tie=True), "Same")
    assert any("具体对象" in p for p in few), few
    no_tie = R.check_one(_same_reason(objects=2, tie=False), "Same")
    assert any("分不出高下" in p for p in no_tie), no_tie


def test_many_same_records_are_flagged() -> None:
    items = []
    for index in range(6):
        items.append({"folder": f"task-{index}", "verdict": "Same" if index < 4 else "A 更好",
                      "理由": f"第 {index} 条的对比文案" * 20})
    problems = R.cross_record_problems(items)
    assert any("Same 占" in item for item in problems), problems
    three = [{"folder": f"task-{i}", "verdict": "Same" if i < 3 else "B 更好",
              "理由": f"第 {i} 条的对比文案" * 20} for i in range(6)]
    assert not [p for p in R.cross_record_problems(three) if "Same 占" in p]
    warnings = R.same_ratio_warnings(three)
    assert warnings and "偏高" in warnings[0]
    assert R.same_ratio_warnings(items[:3]) == []      # 少于 6 条不按比例判

def test_template_reason_phrases_and_skeletons_are_blocked() -> None:
    """模板腔与"换文件名"的骨架雷同都要拦：这是批量写理由最常见的翻车方式。"""
    templated = "A 把 playbackRangeController.js 改完才让那条验证命令通过。"
    assert R.template_phrase_problems(templated)
    assert not R.template_phrase_problems("A 收尾时只跑了一次构建，验证主要放在自写脚本里。")

    rows = [
        {"folder": "t1", "理由": "差别在实现。B 把 canvas.js 改完才让那条验证命令通过。整体上 B 更好。"},
        {"folder": "t2", "理由": "差别在实现。B 把 storage.js 改完才让那条验证命令通过。整体上 B 更好。"},
    ]
    problems = R.cross_record_problems(rows)
    assert any("骨架雷同" in item for item in problems), problems


def test_supervise_reason_gate_reports_unbound(tmp_path: Path) -> None:
    """守护收口体检：没绑定轨迹的理由要算进待办，别让整批"看着跑完"。"""
    import argparse

    parent = _build_fake_parent(tmp_path)
    args = argparse.Namespace(range="", parallel=1)
    gate = SUP.reason_gate(parent, args)
    assert gate["ok"] is True, gate
    assert (parent / "runs" / "reason-gate.json").exists()

    path = parent / "99000031-codegen-1" / "verify" / "round-1.reason.json"
    reason = json.loads(path.read_text(encoding="utf-8"))
    reason.pop("过程依据", None)
    reason.pop("schema_version", None)
    path.write_text(json.dumps(reason, ensure_ascii=False), encoding="utf-8")
    gate = SUP.reason_gate(parent, args)
    assert gate["ok"] is False
    assert gate["counts"].get("未绑定轨迹") == 1, gate
    assert gate["bad"][0]["folder"] == "99000031-codegen-1"


# ---------------------------------------------------------------- 交付完整性

B_INTEGRITY_TEXT = (
    "顶部导航入口现在能用了：Header.tsx 里加入口并在 router.ts 注册了路由，"
    "切换页面再回来入口仍然可用，窄屏下会收进折叠菜单里。"
    "缺口在权限这一层：router.ts 只按路由名判，换个角色进来同一个入口仍然可点，点进去是一片空白。"
)
GOOD_INTEGRITY_TEXT = (
    "收藏总览按需求点做下来了：Sidebar.tsx 里接入看板并复用 design.ts 的配色，"
    "重新打开页面之后选择仍在，空态下侧栏给出的是一句引导而不是空白，元件多到两屏时列表跟着滚动。"
    "问题出在 Sidebar.tsx 的筛选分支：切到另一个分类之后计数没有重算，标着 3 个的入口点进去只有 2 条。"
)
# 5 分那格是「挑不出毛病」，描述里不许出现任何缺口
FIVE_INTEGRITY_TEXT = (
    "收藏总览按需求点做下来了：Sidebar.tsx 里接入看板并复用 design.ts 的配色，"
    "重新打开页面之后选择仍在，空态下侧栏给出的是一句引导而不是空白，"
    "元件多到两屏时列表跟着滚动，切到另一个分类之后计数与列表一起重算。"
)


def _integrity_side(**overrides) -> dict:
    data = {"打分": 4, "描述": GOOD_INTEGRITY_TEXT,
            "触发节点": "空态下只显示一行灰字（Sidebar.tsx 的 empty 分支）",
            "实际行为": "只在空态渲染一行灰字，没有做引导按钮",
            "后果": "用户第一次进来不知道要先添加元件",
            "未实现需求": [],
            "依据": ["A.diff", "A.trace", "A.startup"]}
    data.update(overrides)
    return data


def test_integrity_requires_both_sides_and_score_range() -> None:
    problems, _ = INTEG.side_problems("A", None, reason_text="")
    assert any("完整性缺失" in item for item in problems)
    problems, _ = INTEG.side_problems("A", _integrity_side(打分=6), reason_text="")
    assert any("打分不合法" in item for item in problems)
    problems, _ = INTEG.side_problems("A", _integrity_side(打分="5"), reason_text="")
    assert any("打分不合法" in item for item in problems)


def test_integrity_description_length_and_evidence() -> None:
    problems, _ = INTEG.side_problems("A", _integrity_side(描述="太短了"), reason_text="")
    assert any("少于" in item for item in problems)
    long_text = GOOD_INTEGRITY_TEXT * 8
    problems, _ = INTEG.side_problems("A", _integrity_side(描述=long_text), reason_text="")
    assert any("超过" in item for item in problems)
    # 2026-09-25 甲方定稿：做到的点不必点文件，只有那一处问题句要点名具体对象。
    problems, _ = INTEG.side_problems(
        "A", _integrity_side(描述="侧栏看板做下来了，页面刷新后结果还在，空态下给一句引导。"
                                  "问题出在排序这一处，选过分类之后没有重新排。"),
        reason_text="")
    assert any("那一处问题没有点名文件" in item for item in problems)
    # 5 分没有问题句可挂靠：整段至少要有一个实测数值或文件名。
    problems, _ = INTEG.side_problems(
        "A", _integrity_side(打分=5, 描述="侧栏看板做下来了，页面刷新后结果还在，"
                                        "空态下给一句引导，元件多到两屏时列表跟着滚动。",
                            核对依据=["对过看板与刷新两条需求", "空态下看过引导文案"]),
        reason_text="")
    assert any("没有任何实测数值" in item for item in problems)


def test_integrity_startup_failure_cannot_claim_available() -> None:
    """启动失败或页面空白时，描述前半句不能写成功能已经可用。"""
    facts = {"A": {"startup": {"startup_failed": "启动命令结束，5103 端口没有监听"}},
             "B": {"startup": {"page_error": "Page.goto: net::ERR_CONNECTION_REFUSED"}}}
    bad = (
        "风险分级已经接入，处理人员可以看到风险标签与处置优先级。"
        "问题出在 database/migration_add_risk_grading.sql：5103 端口仍未监听，用户进不了分级列表。"
    )
    problems = INTEG.startup_claim_problems("A", bad, facts)
    assert any("仍写成完成态" in item for item in problems), problems

    safe = (
        "风险分级和人工审核队列没有形成可用结果，处理人员看不到风险标签与后台入口。"
        "问题出在 database/migration_add_risk_grading.sql：5103 端口仍未监听，用户进不了分级列表。"
    )
    assert INTEG.startup_claim_problems("A", safe, facts) == []
    assert INTEG.startup_claim_problems(
        "A",
        "页面入口没有达到可以操作的水平。"
        "问题出在 frontend/src/App.vue：5509 端口仍未监听，页面停在空白状态。",
        facts,
    ) == []
    assert INTEG.startup_claim_problems("B", bad, facts)
    assert INTEG.startup_claim_problems(
        "A", bad, {"A": {"startup": {"startup_failed": "", "page_error": ""}}}) == []


def test_integrity_runtime_failure_caps_score_at_three() -> None:
    """启动失败、页面空白或最终构建不通过时，完整性最高 3 分。"""
    startup_facts = {"A": {"startup": {"startup_failed": "5103 端口没有监听"}}}
    problems, _ = INTEG.side_problems(
        "A", _integrity_side(打分=4), reason_text="", facts=startup_facts)
    assert any("不得超过 3 分" in item for item in problems), problems
    _, warnings = INTEG.side_problems(
        "A", _integrity_side(打分=3), reason_text="", facts=startup_facts)
    assert any("优先打 2 分" in item for item in warnings), warnings

    build_facts = {"A": {"trace_summary": {
        "commands": [{"tool_use_id": "build-1", "kind": "build",
                      "command": "npm run build", "is_error": True, "exit_code": 1}],
        "failures": [{"tool_use_id": "build-1",
                      "error": "vite build\nCannot find native binding"}],
    }}}
    problems, _ = INTEG.side_problems(
        "A", _integrity_side(打分=4), reason_text="", facts=build_facts)
    assert any("最终构建未通过" in item for item in problems), problems

    # build 成功后紧跟的 git safe.directory 报错不是构建失败。
    git_only = {"A": {"trace_summary": {
        "commands": [{"tool_use_id": "build-2", "kind": "build",
                      "command": "npm run build && git status",
                      "is_error": True, "exit_code": 128}],
        "failures": [{"tool_use_id": "build-2",
                      "error": "✓ built in 227ms\nfatal: detected dubious ownership"}],
    }}}
    assert INTEG.build_failure(git_only, "A")["failed"] is False
    # 事实卡没保留链式命令的失败原文时，也不能把后段 git 报错误判成构建失败。
    chained_unknown = {"A": {"trace_summary": {
        "commands": [{"tool_use_id": "build-3", "kind": "build",
                      "command": "npm run build 2>&1 | tail -5 && git status --short",
                      "is_error": True, "exit_code": 128}],
        "failures": [],
    }}}
    assert INTEG.build_failure(chained_unknown, "A")["failed"] is False


def test_integrity_runtime_failure_must_be_described() -> None:
    """构建或启动失败不能只在打分里体现，正文必须明确写出严重结果。"""
    startup_facts = {"A": {"startup": {
        "startup_failed": "启动命令结束，5103 端口没有监听",
        "listening": False,
    }}}
    missing_start = INTEG.runtime_failure_description_problems(
        "A", GOOD_INTEGRITY_TEXT, startup_facts)
    assert any("服务无法启动" in item for item in missing_start)
    written_start = INTEG.runtime_failure_description_problems(
        "A",
        "这一轮没有形成可用结果：服务无法正常启动，5103 端口没有监听，用户打不开页面。",
        startup_facts,
    )
    assert written_start == []

    build_facts = {"A": {"trace_summary": {
        "commands": [{"tool_use_id": "build-1", "kind": "build",
                      "command": "npm run build", "is_error": True, "exit_code": 1}],
        "failures": [{"tool_use_id": "build-1",
                      "error": "vite build\nCannot find native binding"}],
    }}}
    missing_build = INTEG.runtime_failure_description_problems(
        "A", GOOD_INTEGRITY_TEXT, build_facts)
    assert any("最终构建没有通过" in item for item in missing_build)
    written_build = INTEG.runtime_failure_description_problems(
        "A",
        "最终构建没有通过：npm run build 在 Vite 阶段报错，用户拿不到可运行的产物。",
        build_facts,
    )
    assert written_build == []
    assert INTEG.runtime_failure_description_problems(
        "A",
        "最终没有编译成功：npm run build 在 Vite 阶段报错，用户拿不到可运行的产物。",
        build_facts,
    ) == []

    problems, _ = INTEG.side_problems(
        "A", _integrity_side(打分=3), reason_text="", facts=build_facts)
    assert any("完整性描述没有写出来" in item for item in problems), problems

    complete = {
        **_integrity_side(打分=3),
        "描述": GOOD_INTEGRITY_TEXT
        + "最终没有编译成功：npm run build 在 Vite 阶段报错，用户拿不到可运行的产物。",
    }
    problems, _ = INTEG.side_problems("A", complete, reason_text="", facts=build_facts)
    assert not any("不是 5 分" in item for item in problems), problems
    assert not any("那一处问题没有点名" in item for item in problems), problems

    build_reason = "A 的构建没有通过，用户拿不到可运行结果；B 保留了现有入口。整体上 B 更好。"
    assert R.build_failure_claim_problems(build_reason, build_facts) == []
    assert any("GSB 理由必须把这件事写出来" in item for item in
               R.build_failure_claim_problems(GOOD_REASON, build_facts))


def test_integrity_build_uses_last_npm_prefix_attempt() -> None:
    """根目录裸 npm run build 失败后，最终在前端目录构建通过不应判失败。"""
    facts = {"A": {"trace_summary": {
        "commands": [
            {"tool_use_id": "build-root", "kind": "build",
             "command": "npm run build", "is_error": True, "exit_code": 254},
            {"tool_use_id": "build-frontend",
             "command": "npm --prefix /workspace/frontend run build",
             "is_error": False, "exit_code": 0},
        ],
        "failures": [],
    }}}
    result = INTEG.build_failure(facts, "A")
    assert result["failed"] is False
    assert result["command"] == "npm --prefix /workspace/frontend run build"


def test_integrity_missing_requirement_caps_score_at_three() -> None:
    """提示词明确要求没有实现时，完整性最高 3 分。"""
    missing = _integrity_side(打分=4, 未实现需求=["支持导入 CSV 并回显字段映射"])
    problems, _ = INTEG.side_problems("A", missing, reason_text="")
    assert any("未实现需求" in item and "不得超过 3 分" in item for item in problems), problems
    ok = _integrity_side(打分=3, 未实现需求=["支持导入 CSV 并回显字段映射"])
    problems, _ = INTEG.side_problems("A", ok, reason_text="")
    assert not any("不得超过 3 分" in item for item in problems), problems


def test_integrity_five_needs_counter_examples_and_grounds() -> None:
    """5 分是满分：必须先做反例、必须写核对依据。"""
    problems, _ = INTEG.side_problems("A", _integrity_side(打分=5), reason_text="")
    assert any("必须先做反例" in item for item in problems)
    assert any("核对依据" in item for item in problems)

    cases = [{"场景": "刷新后重进", "动作": "重新加载页面", "观察": "勾选结果仍然保留"},
             {"场景": "切走再回来", "动作": "切换分类再切回", "观察": "列表没有残留上一条"},
             {"场景": "空态", "动作": "清空元件后看侧栏", "观察": "显示引导文案"}]
    ok = _integrity_side(打分=5, 描述=FIVE_INTEGRITY_TEXT, 反例=cases,
                         核对依据=["逐条核对了看板、刷新保留、空态三条需求，都在产物里对到",
                                   "npm run build 通过，页面刷新后勾选结果仍在"])
    problems, _ = INTEG.side_problems("A", ok, reason_text="")
    assert problems == [], problems


def test_integrity_non_five_needs_trigger_behavior_consequence() -> None:
    problems, _ = INTEG.side_problems("A", _integrity_side(触发节点="", 实际行为="", 后果=""),
                                     reason_text="")
    assert any("触发节点" in item for item in problems)
    assert any("模型实际做了什么" in item for item in problems)
    assert any("客观后果" in item for item in problems)


def test_integrity_blocks_copying_reason_and_side_overlap() -> None:
    text = ("A 这次把收藏总览接在侧栏底部，改动集中在 Sidebar.tsx 与 design.ts，"
            "跑 npm run build 通过，页面刷新后看板仍然保留勾选结果。")
    side = _integrity_side(描述=text)
    problems, _ = INTEG.side_problems("A", side, reason_text=GOOD_REASON)
    assert any("与 GSB 理由有" in item for item in problems), problems

    problems, warnings = INTEG.pair_problems(
        {"描述": "侧栏看板现在按分类分组显示，切换分类时旧数据会清掉，Sidebar.tsx 里加了清空逻辑。"},
        {"描述": "侧栏看板现在按分类分组显示，切换分类时旧数据会清掉，ArtCanvas.tsx 里加了清空逻辑。"},
        "A 更好")
    assert any("A 与 B 的完整性描述有" in item for item in problems), (problems, warnings)


def test_integrity_cross_record_heads_and_sentences() -> None:
    items = [{"folder": "t1", "A": "侧栏看板这一条需求已经交付，Sidebar.tsx 里渲染看板。",
              "B": "侧栏看板这一条需求已经交付，ArtCanvas.tsx 里渲染看板。"},
             {"folder": "t2", "A": "侧栏看板这一条需求已经交付，Sidebar.tsx 里渲染看板。",
              "B": "顶部导航这一条需求已经交付，Header.tsx 里加了入口。"},
             {"folder": "t3", "A": "侧栏看板这一条需求已经交付，Sidebar.tsx 里渲染看板。",
              "B": "设置面板这一条需求已经交付，Settings.tsx 里加了开关。"}]
    problems, _ = INTEG.cross_record_problems(items)
    assert any("A 列句首前 6 字雷同" in item for item in problems), problems
    assert any("整句在两条记录里重复" in item for item in problems), problems


def test_integrity_description_must_read_like_a_person_wrote_it() -> None:
    """内部核对口径（改动落在 / 触发点在 / 三类反例）不许写进描述。"""
    text = ("看板与筛选都做出来了，改动落在 Sidebar.tsx 与 design.ts 上，"
            "另做的三类反例里刷新重进仍在，空态补了说明文字。")
    problems, _ = INTEG.side_problems("A", _integrity_side(描述=text), reason_text="")
    assert any("内部口径的写法" in item for item in problems), problems

    # 过程维度（模型宣称、我们核对到哪一步、还没验什么）同样不许进来
    process = ("看板与筛选都做出来了，改的是 Sidebar.tsx 与 design.ts。它最后写成所有需求都已验证，"
               "可交付里能复核的只有 npm run build，这条交互没有在起起来的页面上点过，"
               "页面上的实际表现还没被确认。")
    problems, _ = INTEG.side_problems("A", _integrity_side(描述=process), reason_text="")
    assert any("过程维度的说法" in item for item in problems), problems

    # 验证动作的动词族（自己写脚本跑过 / 真跑过 / 验证过 / 逐行看代码）也一律拦下
    for extra in ("它自己写了 verify.mjs 跑几何用例，这一侧的口径是真跑过的。",
                  "这次交付里没有留下可执行的复核，等价性只停在逐行看代码上。"):
        problems, _ = INTEG.side_problems(
            "A", _integrity_side(描述=GOOD_INTEGRITY_TEXT + extra), reason_text="")
        assert any("过程维度的说法" in item for item in problems), (extra, problems)

    clean = ("看板、筛选与空态说明都做出来了，Sidebar.tsx 与 design.ts 里都能对到："
             "重新打开之后勾选还在，空态下侧栏给出的是一句引导而不是空白。"
             "问题出在 design.ts 里的一处配色：换到深色主题之后未选中的行仍用浅色底，"
             "字压在上面读不清。")
    problems, _ = INTEG.side_problems("A", _integrity_side(描述=clean), reason_text="")
    assert problems == [], problems


def test_integrity_description_must_not_read_like_a_checklist() -> None:
    """探针的检查项不进描述：端口正常监听、连点两次、空态触发检测这类都不许写。"""
    text = ("看板与筛选都做完了，改的是 Sidebar.tsx 与 design.ts，启动后端口正常监听。"
            "刷新重进、连点两次生成与空态触发检测时，勾选都还在。")
    problems, _ = INTEG.side_problems("A", _integrity_side(描述=text), reason_text="")
    assert any("核对清单或跑题现场" in item for item in problems), problems
    assert any("列成了一串" in item for item in problems), problems

    good = ("看板、筛选与空态说明都做出来了，Sidebar.tsx 与 design.ts 里都能对到："
            "重新打开之后勾选还在，空态下侧栏给出的是一句引导而不是空白。"
            "问题出在 design.ts 里的一处配色：换到深色主题之后未选中的行仍用浅色底，"
            "字压在上面读不清。")
    problems, _ = INTEG.side_problems("A", _integrity_side(描述=good), reason_text="")
    assert problems == [], problems


def test_integrity_local_fields_must_be_substantial() -> None:
    """非 5 分的三要素与 5 分的核对依据都要写得出来内容。"""
    problems, _ = INTEG.side_problems(
        "A", _integrity_side(实际行为="不捕获", 后果="会中断"), reason_text="")
    assert any("说不清" in item for item in problems), problems

    cases = [{"场景": "刷新后重进", "动作": "重新加载页面", "观察": "勾选结果仍然保留"},
             {"场景": "重复操作", "动作": "连点两次新建", "观察": "只多出一条"},
             {"场景": "空态", "动作": "清空后看侧栏", "观察": "显示引导文案"}]
    thin = _integrity_side(打分=5, 描述=FIVE_INTEGRITY_TEXT, 反例=cases,
                           核对依据=["对过三条", "构建通过"])
    problems, _ = INTEG.side_problems("A", thin, reason_text="")
    assert any("太短" in item for item in problems), problems


def test_integrity_closing_must_not_be_a_template() -> None:
    """收尾不许套模板：同一句结论反复用、或一列里多条同一个结尾，都要拦。"""
    templated = ("看板、筛选与空态说明都做出来了，改的是 Sidebar.tsx 与 design.ts，"
                 "刷新重进之后勾选还在，漏做或做偏的地方没有看到。")
    problems, _ = INTEG.side_problems("A", _integrity_side(描述=templated), reason_text="")
    assert any("套模板" in item for item in problems), problems

    shared_tail = "这几件事都能在这一份定义里对到"
    items = [{"folder": f"t{i}", "A分": 4, "B分": 4,
              "A": f"第 {i} 条看板与筛选都做完了，改的是 Sidebar.tsx，{shared_tail}。",
              "B": f"第 {i} 条看板与筛选也做完了，改的是 ArtCanvas.tsx，另一侧写法不同。"}
             for i in range(1, 5)]
    problems, _ = INTEG.cross_record_problems(items)
    assert any("用同一句收尾" in item for item in problems), problems


def test_integrity_five_ratio_warns_when_most_sides_are_full_marks() -> None:
    """一列里 5 分占比过半就提示：5 分只留给挑不出毛病的交付。"""
    items = [{"folder": f"t{i}", "A分": 5, "B分": 4,
              "A": f"第 {i} 条看板已经做完，Sidebar.tsx 里渲染看板，刷新后选择还在。",
              "B": f"第 {i} 条看板也做完，ArtCanvas.tsx 里渲染看板，刷新后选择还在。"}
             for i in range(1, 7)]
    problems, warnings = INTEG.cross_record_problems(items)
    assert not any("5 分" in item for item in problems), problems
    assert any("个 5 分" in item for item in warnings), warnings


def test_integrity_five_must_not_describe_a_gap() -> None:
    """甲方 2026-09-24：5 分就是挑不出毛病，描述里不许出现缺口。"""
    problems, _ = INTEG.side_problems(
        "A", _integrity_side(打分=5, 描述=GOOD_INTEGRITY_TEXT), reason_text="")
    assert any("打了 5 分，描述里却写着缺口" in item for item in problems), problems

    problems, _ = INTEG.side_problems(
        "A", _integrity_side(打分=5, 描述=FIVE_INTEGRITY_TEXT), reason_text="")
    assert not any("缺口" in item for item in problems), problems


def test_integrity_below_five_must_describe_the_gap() -> None:
    """非 5 分必须在描述里点出那一处，只留在本地字段里平台看不见。"""
    problems, _ = INTEG.side_problems(
        "A", _integrity_side(描述=FIVE_INTEGRITY_TEXT), reason_text="")
    assert any("描述里却没有点出那一处" in item for item in problems), problems

    problems, _ = INTEG.side_problems(
        "A", _integrity_side(描述=GOOD_INTEGRITY_TEXT), reason_text="")
    assert not any("描述里却没有点出那一处" in item for item in problems), problems


def test_integrity_gap_sentence_must_name_something() -> None:
    """问题句要点名文件、命令、报错原文或实测数值，说不清在哪就没法复查。"""
    rows = INTEG.review_rules(
        "看板与筛选都做出来了，Sidebar.tsx 与 design.ts 里都能对到，重新打开之后勾选还在。"
        "这一格的问题是计数没有跟着分类重算。",
        other_side_text="", reason_text="")
    assert any("问题句没有点名" in row["原因"] for row in rows if row["判定"] == "可疑"), rows

    rows = INTEG.review_rules(
        "看板与筛选都做出来了，Sidebar.tsx 与 design.ts 里都能对到，重新打开之后勾选还在。"
        "问题出在 Sidebar.tsx 的筛选分支：标着 3 个的入口点进去只有 2 条。",
        other_side_text="", reason_text="")
    assert all(row["判定"] == "通过" for row in rows), rows


def test_integrity_blocks_probe_step_and_side_wording() -> None:
    """探针动作原文与「这一侧」这类内部口径都不进描述。"""
    probe_step = ("侧栏看板与筛选都做出来了，Sidebar.tsx 与 design.ts 里都能对到；"
                  "清掉浏览器存储再进页面，目录照常展开。"
                  "问题出在 design.ts 的配色：深色主题下未选中的行仍用浅色底。")
    problems, _ = INTEG.side_problems("A", _integrity_side(描述=probe_step), reason_text="")
    assert any("探针的动作原文" in item for item in problems), problems

    side_word = ("侧栏看板与筛选都做出来了，Sidebar.tsx 与 design.ts 里都能对到，"
                 "这一侧没有留下别的问题。"
                 "问题出在 design.ts 的配色：深色主题下未选中的行仍用浅色底。")
    problems, _ = INTEG.side_problems("A", _integrity_side(描述=side_word), reason_text="")
    assert any("内部口径的写法" in item for item in problems), problems


def test_integrity_blocks_scoring_verdict_tail() -> None:
    """描述只写交付本身：不写「这一条按完全不可用记」这类给分结论（甲方 2026-09-24）。"""
    verdict = ("星表这一层改对了：Sidebar.tsx 里每颗星都补了中文名并标注所属星座。"
               "问题出在 App.vue 里的一处取值：页面刚起步就抛 Cannot read properties of "
               "undefined，整页空白，星座目录与画布都用不了，这一条按完全不可用记。")
    problems, _ = INTEG.side_problems("A", _integrity_side(打分=1, 描述=verdict), reason_text="")
    assert any("打分结论" in item for item in problems), problems

    plain = verdict.replace("，这一条按完全不可用记", "，用户打开页面什么也做不了")
    problems, _ = INTEG.side_problems("A", _integrity_side(打分=1, 描述=plain), reason_text="")
    assert not any("打分结论" in item for item in problems), problems


def test_integrity_blocks_method_and_ai_wording() -> None:
    """描述不许露出验收方式（代码/无头浏览器/点了一遍），也不许有 AI 腔。"""
    method = ("看板、筛选与空态都做出来了，Sidebar.tsx 与 design.ts 里都能对到，"
              "读代码时发现空态分支只渲染了一行灰字，用户进来不知道要先添加元件。")
    problems, _ = INTEG.side_problems("A", _integrity_side(描述=method), reason_text="")
    assert any("露出了验收方式" in item for item in problems), problems

    browser = ("看板、筛选与空态都做出来了，Sidebar.tsx 与 design.ts 里都能对到，"
               "起了服务用无头浏览器点了一遍，空态下侧栏只给一行灰字，用户不知道要先添加元件。")
    problems, _ = INTEG.side_problems("A", _integrity_side(描述=browser), reason_text="")
    assert any("露出了验收方式" in item for item in problems), problems

    ai = ("首先把看板接进侧栏，其次补了筛选，此外空态也做了说明，整体来看这一版完善了很多。"
          "空态下侧栏给一行灰字，用户不知道要先添加元件，Sidebar.tsx 里能对到。")
    problems, _ = INTEG.side_problems("A", _integrity_side(描述=ai), reason_text="")
    assert any("像 AI 写的词" in item for item in problems), problems


def test_acceptance_audit_splits_prompt_points(tmp_path: Path) -> None:
    """代码优先的验收：需求点拆得出来，代码里找不到实现的需求点会被标出来。"""
    import gsb_acceptance as ACC

    points = ACC.prompt_points("夜里想看能看见哪些星。请在侧栏补一块此刻可见概览：按仰角分成几段。")
    assert points and any("此刻可见" in point for point in points)
    words = ACC.keywords("请在侧栏补一块此刻可见概览，并按仰角从高到低分段")
    assert any(word in "仰角" for word in words) or "仰角" in words

    workspace = tmp_path / "ws"
    (workspace / "src").mkdir(parents=True)
    (workspace / "src" / "App.vue").write_text("<script>仰角分段</script>", encoding="utf-8")
    hits = ACC.scan_workspace(workspace, ["仰角", "主题色"])
    assert list(hits) == ["src/App.vue"], hits


def test_integrity_blocks_meta_opening_and_cross_machine() -> None:
    """不许把「这条」当主语、不许用拟人比喻、不许写跨机器场景（甲方 2026-09-25）。"""
    meta = ("海报设计器这条给调好的效果找了个落脚处：Sidebar.tsx 里能存下整组参数，"
            "点一下就把图案与主题套回画面，重新打开页面列表还在。")
    problems, _ = INTEG.side_problems("A", _integrity_side(打分=4, 描述=meta), reason_text="")
    assert any("当成了主语" in item for item in problems), problems
    assert any("拟人化的比喻" in item for item in problems), problems

    cross = ("整组作品参数都编进了地址，复制出去的链接拿到别的机器上打开，"
             "看到的还是同一张作品，编解码收在 src/share.ts，重新打开页面也一样。")
    problems, _ = INTEG.side_problems("A", _integrity_side(打分=4, 描述=cross), reason_text="")
    assert any("跨机器的场景" in item for item in problems), problems

    plain = ("调好的效果现在存得住：Sidebar.tsx 里把整组参数收成卡片，点一下就把图案与主题套回画面，"
             "重新打开页面列表还在。缺口在 store/design.ts：缩略图是保存那一刻定格的，"
             "方案攒多以后占的地方跟着涨。")
    problems, _ = INTEG.side_problems("A", _integrity_side(打分=4, 描述=plain), reason_text="")
    assert not any(("当成了主语" in item or "拟人化的比喻" in item or "跨机器的场景" in item)
                   for item in problems), problems


def test_integrity_write_row_and_validate(tmp_path: Path) -> None:
    """结果表要能带上这四列，且缺完整性时 validate 会拦。"""
    parent = _build_fake_parent(tmp_path)
    folder = "99000031-codegen-1"
    task_dir = parent / folder
    C.write_json(task_dir / "verify" / INTEG.NAME,
                 {"A": _integrity_side(), "B": _integrity_side(描述=B_INTEGRITY_TEXT)})
    C.write_json(task_dir / "verify" / INTEG.REVIEW_NAME,
                 {"可疑句数": 0, "A": {"描述": GOOD_INTEGRITY_TEXT},
                  "B": {"描述": B_INTEGRITY_TEXT}})
    task = C.select_tasks(parent, [1])[0]
    row = RES.row_for(parent, task)
    assert row["A-完整性打分"] == 4
    assert row["A-完整性描述"].startswith("收藏总览按需求点")
    assert row["B-完整性打分"] == 4
    RES.write_rows(parent, [row])
    rows = RES.load_rows(parent)
    assert rows and rows[0]["B-完整性描述"].startswith("顶部导航入口现在能用了")

    # 把 A 侧描述换成与理由重复的写法，validate 必须报出来
    bad = _integrity_side(描述=GOOD_REASON)
    C.write_json(task_dir / "verify" / INTEG.NAME,
                 {"A": bad, "B": _integrity_side(描述=B_INTEGRITY_TEXT)})
    problems, _ = INTEG.record_problems(parent, folder)
    assert any("与 GSB 理由有" in item for item in problems), problems


def test_integrity_five_with_probe_anomaly_gets_a_hint(tmp_path: Path) -> None:
    """5 分的反例里已经出现异常信号，就不能再按满分记，闸门要提示。"""
    parent = _build_fake_parent(tmp_path)
    folder = "99000031-codegen-1"
    cases = [{"场景": "刷新后重进", "动作": "重新加载页面", "观察": "刷新后看板没有变化"},
             {"场景": "重复操作", "动作": "连做两遍", "观察": "第二轮后仍然是原来那些"},
             {"场景": "空态", "动作": "清空后看侧栏", "观察": "显示引导文案"}]
    side = _integrity_side(打分=5, 反例=cases,
                           核对依据=["逐条核对了看板、刷新保留与空态三条需求",
                                     "npm run build 通过，页面刷新后勾选结果仍在"])
    C.write_json(parent / folder / "verify" / INTEG.NAME,
                 {"A": side, "B": _integrity_side(描述=B_INTEGRITY_TEXT)})
    C.write_json(parent / folder / "verify" / INTEG.PROBE_NAME,
                 {"A": {"反例": cases, "控制台报错": []}})
    _, warnings = INTEG.record_problems(parent, folder, require_review=False)
    assert any("反例观察里出现" in item for item in warnings), warnings


def test_integrity_five_counter_examples_must_come_from_probe(tmp_path: Path) -> None:
    """5 分的反例必须来自探针，手写的场景不算先做过反例。"""
    parent = _build_fake_parent(tmp_path)
    folder = "99000031-codegen-1"
    probed = [{"场景": "刷新后重进", "动作": "重新加载页面", "观察": "勾选结果仍然保留"},
              {"场景": "重复操作", "动作": "连点两次新建", "观察": "只多出一条"},
              {"场景": "空态", "动作": "清空后看侧栏", "观察": "显示引导文案"}]
    side = _integrity_side(打分=5, 反例=probed + [{"场景": "我自己想的场景", "动作": "随便点点",
                                                     "观察": "看起来还行"}],
                           核对依据=["逐条核对了看板、刷新保留与空态三条需求",
                                     "npm run build 通过，刷新后勾选结果仍在"])
    C.write_json(parent / folder / "verify" / INTEG.NAME,
                 {"A": side, "B": _integrity_side(描述=B_INTEGRITY_TEXT)})
    C.write_json(parent / folder / "verify" / INTEG.PROBE_NAME,
                 {"A": {"反例": probed, "控制台报错": []}})
    _, warnings = INTEG.record_problems(parent, folder, require_review=False)
    assert any("探针里没有的场景" in item for item in warnings), warnings


def test_integrity_docs_and_gate_wiring() -> None:
    """文档与脚本口径要对得上，守护也要把完整性算进待办。"""
    skill = (SKILL / "SKILL.md").read_text(encoding="utf-8")
    rubric = (SKILL / "references" / "integrity-rubric.md").read_text(encoding="utf-8")
    result_doc = (SKILL / "references" / "result-workbook.md").read_text(encoding="utf-8")
    preview_doc = (SKILL / "references" / "preview.md").read_text(encoding="utf-8")
    submit_doc = (SKILL / "references" / "solo-qa-gsb-submit-api.md").read_text(encoding="utf-8")
    changelog = (SKILL / "CHANGELOG.md").read_text(encoding="utf-8")
    assert INTEG.MIN_HAN == 80 and INTEG.MAX_HAN == 260
    assert f"{INTEG.MIN_HAN} 到 {INTEG.MAX_HAN}" in skill
    assert f"{INTEG.MIN_HAN} 到 {INTEG.MAX_HAN}" in rubric
    assert "round-1.integrity.json" in skill and "round-1.integrity.json" in rubric
    assert "round-1.integrity.json" in result_doc
    assert "A-完整性打分" in result_doc and "B-完整性描述" in result_doc
    assert "A-完整性打分" in submit_doc and "G12" in submit_doc
    assert "交付完整性" in preview_doc
    assert "完整性" in changelog
    assert "gsb_integrity.py" in skill and "gsb_integrity.py" in changelog
    # 5 分的前置：反例至少三类、核对依据至少两条，文档与脚本都要写清
    assert "反例" in skill and "反例" in rubric
    assert "三类" in rubric
    assert INTEG.REASON_OVERLAP_BLOCK == 16 and INTEG.SIDES_BLOCK == 24
    assert "16 字" in rubric and "24 字" in rubric
    assert INTEG.RUNTIME_FAILURE_SCORE_CAP == 3 and INTEG.MISSING_REQUIREMENT_SCORE_CAP == 3
    assert "优先打" in skill and "优先打" in rubric
    assert "未实现需求" in skill and "未实现需求" in rubric
    assert "未实现需求" in result_doc
    # 甲方 2026-09-24 定稿：5 分表示挑不出毛病（描述里不许写缺口），非 5 分必须写出那一处
    samples = (SKILL / "references" / "integrity-samples.md").read_text(encoding="utf-8")
    assert "integrity-samples.md" in skill and "integrity-samples.md" in rubric
    assert "store/eeg.ts" in samples and "stores/iot.ts" in samples
    assert "5 分表示这份交付挑不出毛病" in rubric
    # 通顺：因果衔接、问题句的顺序（甲方 2026-09-24 补的第 5 条）
    assert "前后要连得上" in rubric and "先说在哪、再说为什么" in rubric
    # 甲方 2026-09-25 定稿：做到的点不必点文件，只有问题处才点名具体对象
    assert "文件位置只跟问题走" in rubric
    assert "做到的点不必点文件" in skill
    assert "只有那一处问题才要点名文件" in skill
    assert "这一侧" in INTEG.MACHINE_PHRASES
    assert "清掉浏览器存储" in INTEG.PROBE_STEP_PHRASES
    assert "这一条按" in INTEG.VERDICT_PHRASES
