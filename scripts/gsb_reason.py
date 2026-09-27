#!/usr/bin/env python3
"""GSB 理由：出素材、查风格。

写文案本身是分析工作，由跑这个 skill 的模型完成；这个脚本只负责
（1）把事实卡、两次 diff、轨迹摘要整理成素材，和
（2）按 references/gsb-reason.md 的口径检查写好的文案。

用法：
  python3 scripts/gsb_reason.py brief --parent <P> --range 1-21 --execute
  python3 scripts/gsb_reason.py check --parent <P> --range 1-21
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from difflib import SequenceMatcher
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import gsb_common as C  # noqa: E402

VERDICTS = {"A 更好", "Same", "B 更好"}
MIN_HAN, MAX_HAN = 200, 500
HAN_WARN = 470
CROSS_RECORD_BLOCK = 16
CROSS_RECORD_BLOCK_HAN = 8
CROSS_RECORD_RATIO = 0.10
FORBIDDEN = "“”‘’《》〈〉（）【】〔〕「」『』——……*`"
AI_PHRASES = ["首先", "其次", "综上所述", "整体而言", "值得注意的是", "总的来说",
              "无疑", "显著提升", "在整体上", "不难看出", "从整体上看"]


def _word(term: str) -> re.Pattern:
    """整词匹配：不命中文件名、路径、命令里作为片段出现的英文。"""
    return re.compile(r"(?<![A-Za-z0-9_.\-])" + re.escape(term) + r"(?![A-Za-z0-9_.\-])", re.IGNORECASE)


# 理由与备注只写两次模型运行的产物与过程差异，验收录屏不许进来
RECORDING_TERMS = ["录屏", "录制", "录像", "屏录", "回放", "截图", "抓图",
                   "分辨率", "帧率", "清晰度", "画质", "像素", "验收", "现场", "演示"]
RECORDING_EN_WORDS = ["screencast", "recording", "screenshot", "video"]
RECORDING_PATTERNS = [
    (re.compile(r"\d{2,4}\s*[x×*]\s*\d{3,4}"), "疑似录屏分辨率"),
    (re.compile(r"\d{2,3}\s*秒"), "疑似录屏时长"),
    (re.compile(r"\d{3,4}\s*[pP](?![A-Za-z0-9])"), "疑似录屏清晰度"),
]
RECORDING_EN_PATTERNS = [(word, _word(word)) for word in RECORDING_EN_WORDS]

# 场外环境：验收人自己在本地做的验证不在 A、B 两次模型运行的轨迹与产物里。
# 这里的词要窄，别把「本地数据」「本地存储」这类产品行为一起打掉：
# 只有「本地 + 动作」或「临时/一次性 + 脚本」这种组合才算场外验证。
# 备注是本地留档，不受这条限制（只在 for_reason 时启用）。
OFFSITE_PATTERNS = [
    (re.compile(r"(?:我|自己|人工|验收人)(?:在)?(?:本地|宿主机|本机)(?:跑|测|试|验|起|拉|写|复现|打开)"),
     "写自己在本地的核对动作"),
    (re.compile(r"(?:本地|宿主机|本机)(?:自己)?(?:跑|测试|验证|复现|起服务|起一个服务|实测|单独跑|跑了一遍)"),
     "写本地自测与本地验证结果"),
    (re.compile(r"(?:本地|宿主机|本机)(?:的)?(?:临时)?(?:校验|验证|复现|测试)(?:用)?脚本"),
     "写本地临时验证脚本"),
    (re.compile(r"(?:临时|一次性|随手写|临时写)(?:的)?(?:校验|验证|复现)(?:用)?脚本"),
     "写临时验证脚本"),
    (re.compile(r"(?:临时|一次性)(?:写|跑|做|补|起)(?:了)?(?:一?[个份])?(?:的)?\s*"
                r"(?:校验|验证|复现|测试|核对|脚本|check|test)", re.IGNORECASE),
     "写临时自测的动作"),
    (re.compile(r"(?:没|未)(?:有)?(?:提交|入库|进仓|纳管)[^。；，,\n]{0,10}(?:脚本|验证|测试)"),
     "写没进版本库的验证脚本"),
    (re.compile(r"(?:自己|额外|另起)(?:写|补|搭)(?:了)?(?:一个|一份)?(?:临时|校验|验证|复现)(?:的)?脚本"),
     "写自己临时补的验证脚本"),
]

# 跑题环境是 harness 的事，不是两次模型运行的差异
HARNESS_TERMS = ["容器里", "容器内", "容器中", "容器环境", "镜像里", "镜像内", "镜像环境",
                 "宿主机", "挂载", "跑题脚本", "跑题环境", "跑题过程", "网关", "env-file", ".claude"]
HARNESS_EN_WORDS = ["docker", "container", "harness"]
HARNESS_EN_PATTERNS = [(word, _word(word)) for word in HARNESS_EN_WORDS]

# 版本控制相关的话不是模型运行也不是产出物：交付物就是产物本身，
# 不写提交、推送、仓库、快照这些版本控制口径。
VCS_TERMS = ["提交", "推送", "仓库", "快照"]
VCS_EN_WORDS = ["git", "commit", "push", "pr"]
VCS_EN_PATTERNS = [(word, _word(word)) for word in VCS_EN_WORDS]

# 依赖锁定文件是装依赖时自动生成的，不是功能改动，产物描述里不用提它
DEP_LOCK_PATTERN = re.compile(
    r"(?:package-lock\.json|npm-shrinkwrap\.json|yarn\.lock|pnpm-lock\.yaml|poetry\.lock|"
    r"Pipfile\.lock|composer\.lock|Cargo\.lock|go\.sum|Gemfile\.lock|lockfile)",
    re.IGNORECASE)

# 轨迹里的机械统计：一看就是对着文件数出来的，不许进文案
TRACE_METRIC_TERMS = ["工具调用", "调用次数", "失败调用", "工具次数", "事件数", "轨迹",
                      "jsonl", "session_id", "SessionID", "token"]
TRACE_METRIC_PATTERNS = [
    (re.compile(r"\d+\s*次(工具)?调用"), "轨迹里的调用次数"),
    (re.compile(r"\d+\s*次失败"), "轨迹里的失败次数"),
    (re.compile(r"\d+\s*个事件"), "轨迹里的事件条数"),
    (re.compile(r"\d+\s*(个)?\s*tokens?\b", re.IGNORECASE), "轨迹里的 token 数"),
    (re.compile(r"(退出码|退出状态|[Ee]xit\s*(code|码)?)\s*[:：=是以为]?\s*-?\d+"),
     "轨迹里的退出码，改成这条命令报错退出这类说法"),
    (re.compile(r"(增|删|新增|修改|改动|增加|减少|变更).{0,4}\d+\s*行"),
     "产物 diff 的增删行数，只写改了哪些文件"),
    (re.compile(r"\d+\s*行\s*(代码|改动|变更|新增|删除)"), "产物 diff 的增删行数，只写改了哪些文件"),
    (re.compile(r"\d+\s*(insertions?|deletions?|files?\s+changed)", re.IGNORECASE),
     "产物 diff 的增删行数，只写改了哪些文件"),
]

# 改动次数与“第几次才通过”这类计数只能对着轨迹数出来，人看两个提交时不知道改了几次。
# 一律换成行为描述：反复改同一个文件、验证先失败后修正、后来重新跑通。
EDIT_COUNT_PATTERNS = [
    (re.compile(r"(?:改|修改|调整|编辑|重写|返工|返修|重做)"
                r"[^，。；]{0,6}?(?:\d+|[一二三四五六七八九十两]+)\s*(?:次|遍|回)"),
     "同一处改动了几次这类计数，一看就是对着轨迹数出来的，改成反复改同一个文件这类行为描述"),
    (re.compile(r"(?<!第)(?:\d+|[一二三四五六七八九十两]+)\s*(?:次|遍)\s*"
                r"(?:修改|改动|调整|编辑|重写|返工|返修|重做)"),
     "同一处改动了几次这类计数，一看就是对着轨迹数出来的，改成反复改同一个文件这类行为描述"),
    (re.compile(r"第\s*(?:\d+|[一二三四五六七八九十两]+)\s*(?:次|遍|回)\s*才\s*"
                r"(?:通过|跑通|成功|过)"),
     "验证第几次才通过这类计数，改成先失败、后来重新跑通这类行为描述"),
]
TRACE_METRIC_PATTERNS.extend(EDIT_COUNT_PATTERNS)

# 跑题时遇到的网络与依赖类问题不是模型差异，不许进理由；产物本身对依赖的处理照旧可以写
DEP_NET_TERMS = ["依赖", "网络", "pip", "npm install", "node_modules", "requirements",
                 "registry", "镜像源", "代理", "证书", "包版本", "安装"]
DEP_NET_FAILURE_HINTS = ["失败", "报错", "卡住", "卡在", "卡了", "超时", "连不上", "装不上",
                         "装不起来", "找不到", "缺失", "冲突", "不可用", "被拒", "断开",
                         "下不下来", "挂在", "没装", "起不来", "崩"]
DEP_NET_SIGNATURES = [
    (re.compile(r"ensurepip", re.IGNORECASE), "装依赖时的现场报错"),
    (re.compile(r"command not found"), "装依赖时的现场报错"),
    (re.compile(r"No matching distribution|Could not find a version", re.IGNORECASE),
     "依赖源里找不到可安装的版本"),
    (re.compile(r"npm ERR!", re.IGNORECASE), "装依赖时的现场报错"),
    (re.compile(r"\b(ETIMEDOUT|ECONNREFUSED|ENOTFOUND|EAI_AGAIN|ECONNRESET)\b"), "网络类报错"),
    (re.compile(r"\bTLS\b|certificate|proxy", re.IGNORECASE), "网络类报错"),
]

# 初始环境问题：理由里一条都不许写。项目原有的缺陷、装不上的依赖、自带的坏路径
# 都不是这次 A/B 两次模型运行的差异，写了按无效轮重跑或改成本次改动的差异。
BASELINE_TERMS = ["本来", "原有", "原先", "初始", "之前就", "老问题", "自带的"]
BASELINE_PROBLEM_HINTS = ["就不", "不支持", "缺失", "缺", "卡住", "卡在", "报错",
                          "失败", "不可用", "有问题", "异常", "不生效", "不显示", "打不开",
                          "坏掉"]
BASELINE_ISSUE_CAP = 0
# 「初始化」是产品行为，不是初始环境问题，别把它误判成 baseline
BASELINE_FALSE_FRIENDS = ("初始化",)

# 结论的收尾要写成两边比出来的结果，不许写成把分数判给谁
VERDICT_ASSIGN_RE = re.compile(
    r"(?:^|[。；，,：:])\s*(?:所以|因此|综合|整体上|总体上|综合来看)?\s*"
    r"(?:这条|这一条|该条|这道题|这道)?\s*(?:给|判给|算给|判|归)\s*[AB]"
    r"(?![A-Za-z0-9_/])(?!\s*[和与跟同、])"
)

# 开头直接写差异，不许用指代表题的词起手
OPENING_BAN_RE = re.compile(
    r"^\s*(?:这条|这一条|这道|这道题|该条|该题|此题|本题|这个问题|这条数据)")
OPENING_VERDICT_RE = re.compile(r"^\s*(?:A 更好|B 更好|Same)\s*[。．.，,：:；;！!]?\s*")

SIDE_BOTH_RE = re.compile(r"两边|双方|两侧|A 和 B|A 与 B")
SIDE_TOKEN_RE = re.compile(r"(?<![A-Za-z0-9_])A(?![A-Za-z0-9_])|(?<![A-Za-z0-9_])B(?![A-Za-z0-9_])")

# 理由里声称跑过的动作 → 该侧轨迹里应该有的命令
ACTION_CLAIMS = [
    (re.compile(r"npm run build"), "npm run build",
     re.compile(r"npm run build|vite build|next build|go build|cargo build|\bmake\b")),
    (re.compile(r"类型检查|类型校验"), "类型检查",
     re.compile(r"\btsc\b|vue-tsc|\bmypy\b|pyright|类型检查")),
    (re.compile(r"构建"),
     "构建", re.compile(r"npm run build|vite build|next build|go build|cargo build|\bmake\b")),
    (re.compile(r"单元测试|\bpytest\b|跑了测试|跑过测试"), "测试",
     re.compile(r"\bpytest\b|npm (run )?test|jest|vitest|go test|cargo test|unittest")),
    (re.compile(r"\beslint\b|代码规范检查"), "代码规范检查",
     re.compile(r"\beslint\b|\bruff\b|\bflake8\b|golangci-lint")),
    (re.compile(r"\bcurl\b"), "curl", re.compile(r"\bcurl\b")),
]

FILE_EVIDENCE_RE = re.compile(
    # 长的后缀要排在前面，否则 package-lock.json 会被 .js 先截走，
    # 再去产物 diff 里找 frontend/package-lock.js 就找不到了。
    r"[\w./\-]+\.(?:json|tsx|jsx|js|ts|vue|py|go|java|php|md|css|scss|html|sh|sql|yml|yaml)"
    r"(?![A-Za-z0-9])")

FILE_COUNT_RE = re.compile(r"(\d+|[一二三四五六七八九十两]+)\s*个\s*(?:文件|源文件)")
CASE_COUNT_RE = re.compile(r"(\d+|[一二三四五六七八九十两]+)\s*个\s*(?:场景|用例|测试用例)")

# 验证结论对账（2026-09-21 平台实测 G6）：写"一次通过"这种话，就得真是第一次跑通。
# 那批数据里 B 的脚本第一遍是 Exit code 1，理由却写成"一次通过"，
# 平台拿轨迹逐条核出来打回；下面这组常量把这个核对提前到本地。
FIRST_TRY_CLAIMS = re.compile(
    r"一次通过|一次就过|一次过|一遍过|一遍通过|首跑即通|首次就通过|一次跑通|直接跑通|"
    r"第一次就(?:通过|跑通)|没有返工|一气呵成")
# 哪些命令算"验证命令"：测试、类型检查、构建，以及项目里自写的校验脚本。
# 2026-09-21 实测：模型常把脚本写成 heredoc 再跑（`cat > test-xxx.js <<'EOF' … EOF`），
# 命令原文按 200 字截断后看不到尾部的 node 调用，所以文件名形态也要认。
VERIFY_COMMAND_RE = re.compile(
    r"\b(pytest|vitest|jest|tsc|eslint|ruff|mypy|pyright|go\s+test|cargo\s+test|"
    r"npm\s+(run\s+)?test|npm\s+run\s+build|vite\s+build|next\s+build|go\s+build|"
    r"cargo\s+build|make|node|bash|python3?|npx|curl)\b"
    r"|\b(?:test|check|verify|spec|mock)[\w.-]*\.(?:js|mjs|cjs|ts|tsx|py|sh|rb|go|java)\b",
    re.IGNORECASE)

# 过程句：只在这些明确描述“运行过什么、改过什么、结果如何”的句子上做原文对账。
# 产品行为里出现“支持导入”“检查库存”这类词不算过程句。
PROCESS_CLAIM_RE = re.compile(
    r"(?:改完|改了|修改过|反复(?:改|调整)|重跑|跑了|跑过|执行过|运行过|构建|编译|"
    r"验证命令|测试(?:先|后|通过|失败|没通过)|脚本(?:先|后|通过|失败|没通过)|"
    r"命令(?:先|后|通过|失败|没通过)|报错|失败后|通过后|收尾(?:前|时)|"
    r"第一次|连续(?:几次|两次|三次)|最终.*(?:通过|跑通)|启动(?:后|过|失败)|"
    r"导入(?:后|过|失败)|检查(?:后|过|失败|通过))")
PROCESS_EDIT_RE = re.compile(r"(?:改完|改了|修改过|反复(?:改|调整)|调整过|编辑过)")
PROCESS_NEGATIVE_RE = re.compile(
    r"(?:没(?:有)?(?:跑通|通过|完成|收敛)|报错|失败|卡住|连续几次没|第一次.*(?:失败|报错))")
PROCESS_POSITIVE_RE = re.compile(r"(?:通过|跑通|成功|完成|收敛)")
PROCESS_ABSENCE_RE = re.compile(
    r"(?:全程只(?:读|看)|没有(?:跑|做|执行|运行|进行)|未(?:跑|做|执行|运行|进行)|"
    r"只读(?:了)?文件|没有留下(?:对应)?(?:验证|测试|脚本|命令))")
PROCESS_IMPACT_RE = re.compile(
    r"(?:导致|造成|所以|因此|结果|仍然|仍会|才会|才能|保证了|避免了|不会|"
    r"让[^，。；]{0,24}(?:恢复|保持一致|对不上|失效|通过)|"
    r"用户[^，。；]{0,24}(?:看到|遇到|无法|可以)|"
    r"(?:页面|列表|详情|按钮|入口)[^，。；]{0,24}(?:保留|恢复|一致|不一致|残留|显示|刷新)|"
    r"(?:刷新|重新进入|返回)[^，。；]{0,24}(?:仍然|还|可以|看到|保留|恢复))")
PROCESS_ISSUE_RE = re.compile(
    r"(?:失败|报错|没通过|没有通过|卡住|卡在|反复|重试|返工|修正|调整|补齐|补上|"
    r"重跑|超时|第一次没|先(?:错|失败)|后来(?:改|修|补|调))")
PROCESS_ANALYSIS_EXPOSURE_PATTERNS = (
    (re.compile(r"从(?:轨迹|日志|运行记录|执行记录|工具记录|调用记录|事件记录)"),
     "像在从运行记录归纳过程"),
    (re.compile(r"(?:轨迹|日志|运行记录|执行记录|工具记录|调用记录|事件记录)"
                r"(?:显示|表明|可以看出|里|中)"),
     "像在复述运行记录"),
    (re.compile(r"(?:分析|查看|梳理)(?:了)?(?:轨迹|日志|运行记录|执行记录|"
                r"工具记录|调用记录|事件记录)"),
     "像在分析运行记录"),
    (re.compile(r"(?:根据|基于|按照)?(?:轨迹|日志|运行记录|执行记录|工具记录|"
                r"调用记录|事件记录)(?:分析|归纳|梳理|复述)"),
     "像在分析运行记录"),
    (re.compile(r"过程上|过程分析"), "像在写过程分析报告"),
)

# 模板腔（2026-09-23）：批量写理由时最容易出现的"同一句式换文件名"，读起来像机器对账
# 而不是验收人叙述。命中不直接判不合格（有的题真的就那么几步），但要求写的人回头看那条
# 轨迹，换成本条真实发生的那一两件事。
TEMPLATE_PHRASE_PATTERNS = [
    (re.compile(r"的验证命令第一次没过，改完"), "「X 的验证命令第一次没过，改完 Y 之后才通过」"),
    (re.compile(r"的验证命令先失败过一回，修完"), "「X 的验证命令先失败过一回，修完 Y 才通过」"),
    (re.compile(r"把 [^，。；]{1,40} 改完才让那条验证命令通过"), "「把 X 改完才让那条验证命令通过」"),
    (re.compile(r"把 [^，。；]{1,40} 改完之后，那条验证命令才通过"), "「把 X 改完之后，那条验证命令才通过」"),
    (re.compile(r"先卡在 [^，。；]{1,40} 上，改完之后"), "「先卡在 X 上，改完之后那条验证命令才通过」"),
    (re.compile(r"的验证命令一次就过"), "「X 的验证命令一次就过」"),
    (re.compile(r"的检查一遍就通过"), "「X 的检查一遍就通过」"),
    (re.compile(r"把 [^，。；]{1,40} 调完，验证命令才通过"), "「把 X 调完，验证命令才通过」"),
]


def template_phrase_problems(text: str) -> list[str]:
    """抓批量套模板的过程句：同一句式换文件名，不算真正回过轨迹。"""
    problems = []
    for pattern, label in TEMPLATE_PHRASE_PATTERNS:
        found = pattern.search(str(text))
        if found:
            problems.append(
                f"过程句像批量套模板（命中 {label}）：换成本条轨迹里真实发生的那一两件事，别只换文件名")
    return problems


FILE_IN_SENTENCE_RE = re.compile(
    r"[A-Za-z0-9_./-]+\.(?:tsx?|jsx?|vue|py|go|java|php|json|md|css|scss|html|sh|sql|yml|yaml|mjs)")


def process_skeleton(sentence: str) -> str:
    """把过程句里的文件名、命令与数字抹成占位符，用来抓"换汤不换药"的句式。"""
    text = FILE_IN_SENTENCE_RE.sub("<F>", str(sentence))
    text = re.sub(r"`[^`]*`", "<C>", text)
    text = re.sub(r"\b(?:npm|npx|node|python3?|pytest|vite|jest|go|cargo)\b[^，。；]{0,30}",
                  "<CMD>", text)
    text = re.sub(r"\d+", "<N>", text)
    return text.strip()

# 过程段（2026-09-21 平台实测 G5：过程与产物未同时覆盖）：
# 只写"改了哪些文件、补了几份测试"不算过程，要能看出在哪一步触发、做了什么、后果是什么。
# 过程覆盖（2026-09-21，两轮标定后的结论）：
# 平台那条「过程与产物未同时覆盖」由**覆盖度模型**判，同一条文案会被翻转——实测
# cc-01685 #3（记录 4881）文案一字未改被拒 2 次、第 3 次通过；#9（4887）文案也未改、
# 重提即过。本地做过两版文本判据，都被数据否掉：
#   1) 过程词命中与否：46 条已通过的理由里误伤 18 条，还漏掉真被打回的 #3；
#   2) 轨迹里有过程事件而理由没提：提示面反而涨到 24 条（几乎每侧轨迹都有
#      「反复改同一处」或工具报错），#3 依旧不命中。
# 所以**本地不设这条闸门**，改走三条腿：写作端给素材（brief 的「过程素材」）、
# 按平台口径的模型自查（coverage 子命令，只留档提示）、返修端先原样重提
# （见 gsb_submit.repair_route）。
CN_NUMBERS = {"一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6,
              "七": 7, "八": 8, "九": 9, "十": 10}

STARTUP_FAILURE_WORDS = ["起不来", "启动失败", "没起来", "没有监听", "启动不了", "无法启动",
                         "打不开", "进不去", "报错退出", "没能启动", "启动不起来"]

ENV_NOISE_THRESHOLD = 3   # 与 gsb_facts.ENV_NOISE_THRESHOLD 保持一致


# 能写成中文却留在文案里的英文词，只收不是代码标识的那些
EN_TERM_HINTS = [
    (_word("page_error"), "页面报错"),
    (_word("page error"), "页面报错"),
    (_word("console_error"), "控制台报错"),
    (_word("console error"), "控制台报错"),
    (_word("runtime error"), "运行时报错"),
    (_word("server error"), "服务端报错"),
    (_word("network error"), "网络报错"),
    (_word("no error"), "没有报错"),
    (_word("without error"), "没有报错"),
    (_word("error-free"), "没有报错"),
    (_word("console"), "控制台"),
    (_word("browser"), "浏览器"),
    (_word("login"), "登录"),
    (_word("refresh"), "刷新"),
    (_word("reload"), "刷新"),
]
EVIDENCE_PATTERNS = [
    re.compile(r"[A-Za-z0-9_\-/]+\.(tsx?|jsx?|vue|py|go|java|php|json|md|css|scss|html|sh|sql|yml|yaml)\b"),
    re.compile(r"\b(npm|pnpm|yarn|go|cargo|python3?|php|pytest|vite|docker)\s+[a-z\-]+"),
    re.compile(r"(Error|error|Exception|failed|Traceback|exit code|EADDRINUSE|ModuleNotFound)"),
]

# Same 是兜底，不是默认结论：两边确实分不出高下时才用，而且要说清为什么分不出。
# 这里不强制"必须写出一条差异"（有些题真的等价），但要求 Same 的论证足够具体：
# 至少两处具体对象，并且收尾点明两边不相上下。
SAME_MIN_HAN = 260
SAME_MIN_EVIDENCE = 2
SAME_TIE_MARKERS = (
    "分不出高下", "难以分出", "难分高下", "不相上下", "差不多", "打到平手", "打成平手",
    "平手", "各有取舍", "互相抵消", "相互抵消", "抵消", "各有优劣", "不分伯仲",
)
# 整批 Same 占比：超过这个比例就不像"真的都等价"，更像没去找差异
SAME_RATIO_PROBLEM = 0.5
SAME_RATIO_WARNING = 0.3

# Same 的四角度留痕：写 Same 之前必须逐条查过，并且把"查了什么、为什么没差异"落成证据。
SAME_CHECK_KEY = "Same核查"
SAME_CHECK_ANGLES = ("需求覆盖", "可运行性", "改动质量", "过程")
SAME_CHECK_MIN_HAN = 30          # 每个角度至少 30 个汉字
SAME_CHECK_TOTAL_HAN = 120       # 四个角度合计至少 120 个汉字
SAME_CHECK_MIN_ANCHORED = 2      # 至少两项能对到声明的锚点里的具体对象
ADVERSARIAL_NAME = "round-1.same-adversarial.json"
SAME_APPROVAL_NAME = "same-approved.json"

# 口吻：理由要像人看完两个提交后说的话，不是实现清单，也不是 A/B 逐句对仗的报表
IDENTIFIER_PATTERNS = [
    re.compile(r"[A-Za-z_][A-Za-z0-9_]*\.[A-Za-z]{1,5}\b"),        # 文件名：Viewer.tsx
    re.compile(r"(?<![A-Za-z0-9_.])\.[a-zA-Z][A-Za-z0-9_-]*"),     # 选择器或属性：.toolbar
    re.compile(r"\b[a-z][A-Za-z0-9]*[A-Z][A-Za-z0-9]*\b"),         # camelCase：cameraPosition
    re.compile(r"\b\d+\s*px\b"),                                   # 尺寸：64px
    re.compile(r"/api/[A-Za-z0-9/_{}]+"),                          # 接口路径
]
MAX_IDENTIFIER_DENSITY = 4.0        # 每 100 汉字允许出现的代码标识数
MAX_MIRRORED_CLAUSES = 1            # “；A …；B …”式对仗句上限
MAX_INVENTORY_CHAINS = 1            # 清单式连接词上限
INVENTORY_CHAINS = ("，并", "，且", "，同时", "，随后")
WRITTEN_PHRASES = ("处于", "从而", "进而", "由此可见", "这样一来")

# 比喻、口头禅和行业黑话：读起来像在抖机灵，不是在说事实
FIGURATIVE_TERMS = ("把门关上", "关上了门", "自己把门", "埋雷", "踩坑", "翻车", "掉链子",
                    "临门一脚", "雪上加霜", "一锤定音", "画蛇添足",
                    "链路", "闭环", "赋能", "抓手")

# 叙述来源：理由只写产物与过程事实，不许写作者自己怎么核对、怎么点界面。
# 2026-09-17 的教训：这类句子能绕过所有词表闸门，只能按句式拦。
NARRATION_PATTERNS = [
    (re.compile(r"我(?!们)"),
     "出现第一人称，理由只写产物与过程事实，不写自己怎么核对"),
    (re.compile(r"实测|复现|重新拉|重新克隆|克隆一份|跑了一遍|走了一遍|试了一遍|试了两边|验了一遍"),
     "出现核对、复核动作，改成产物本身的事实"),
]


def han_count(text: str) -> int:
    return len(re.findall(r"[\u4e00-\u9fff]", text))


def reason_path(parent: Path, folder: str) -> Path:
    return C.task_paths(parent, folder)["verify"] / "round-1.reason.json"


def load_reason(parent: Path, folder: str) -> dict:
    return C.read_json(reason_path(parent, folder), {}) or {}


# ---------------------------------------------------------------- 证据锚点

FACTS_NAME = "round-1.facts.json"
REVIEW_NAME = "round-1.reason-review.json"


def verify_dir(parent: Path, folder: str) -> Path:
    return C.task_paths(parent, folder)["verify"]


def load_facts(parent: Path, folder: str) -> dict:
    return C.read_json(verify_dir(parent, folder) / FACTS_NAME, {}) or {}


def load_anchors(parent: Path, folder: str) -> dict:
    anchors = load_facts(parent, folder).get("anchors") or {}
    return anchors if isinstance(anchors, dict) else {}


def review_path(parent: Path, folder: str) -> Path:
    return verify_dir(parent, folder) / REVIEW_NAME


def load_review(parent: Path, folder: str) -> dict:
    return C.read_json(review_path(parent, folder), {}) or {}


def anchor_evidence_tokens(text: str) -> list[str]:
    """理由里出现的具体对象：文件名与命令，这些必须能在素材里找到。"""
    tokens: list[str] = []
    for pattern in (EVIDENCE_PATTERNS[0], EVIDENCE_PATTERNS[1]):
        tokens.extend(match.group(0) for match in pattern.finditer(text))
    return tokens


def token_in_anchors(token: str, blob: str) -> bool:
    token = str(token).strip().lower()
    if not token:
        return True
    if token in blob:
        return True
    tail = token.split("/")[-1]
    return bool(tail) and tail in blob


def anchor_blob(anchors: dict, declared) -> str:
    if isinstance(declared, str):
        declared = [declared]
    texts = [str((anchors.get(str(item)) or {}).get("text", "")) for item in (declared or [])]
    return " ".join(texts).lower()


def anchor_problems(parent: Path, folder: str, text: str, declared) -> list[str]:
    """理由里提到的文件名、命令，必须能在它自己声明的锚点里找到出处。"""
    anchors = load_anchors(parent, folder)
    if not anchors:
        return []
    if isinstance(declared, str):
        declared = [declared]
    declared = [str(item).strip() for item in (declared or []) if str(item).strip()]
    if not declared:
        return ["reason.json 里没有写 依据：要把用到的素材锚点列出来，可用 "
                + "、".join(sorted(anchors))]
    problems: list[str] = []
    unknown = [item for item in declared if item not in anchors]
    if unknown:
        problems.append("依据里有不存在的锚点: " + "、".join(unknown))
    blob = anchor_blob(anchors, declared)
    missing = sorted({token for token in anchor_evidence_tokens(text)
                      if not token_in_anchors(token, blob)})
    if missing:
        problems.append("理由里这些具体对象在引用到的素材里找不到出处: " + "、".join(missing[:6]))
    return problems


def check_reason(parent: Path, folder: str, text: str, verdict: str, declared=None) -> list[str]:
    """理由的完整校验：风格与口吻 + 素材锚点。"""
    problems = check_one(text, verdict)
    problems.extend(anchor_problems(parent, folder, text, declared))
    problems.extend(file_edit_problems(parent, folder, text))
    return problems


EDIT_EVENT_TOOLS = {"Edit", "Write", "MultiEdit", "NotebookEdit", "str_replace_editor",
                    "apply_patch"}
FILE_TOKEN_RE = re.compile(
    r"[A-Za-z0-9_./-]+\.(?:tsx?|jsx?|vue|py|go|java|php|json|md|css|scss|html|sh|sql|yml|yaml|"
    r"mjs|cjs|conf|toml|ini)\b")


def side_edit_state(parent: Path, folder: str, side: str) -> tuple[set[str], set[str]]:
    """这一侧的轨迹里：真落过笔的文件名、以及只出现过的文件名。"""
    edited: set[str] = set()
    seen: set[str] = set()
    for event in _raw_trace_events(parent, folder, side):
        tool = str(event.get("tool") or "")
        path = str(event.get("path") or "")
        command = str(event.get("command") or "")
        seen |= {item.split("/")[-1] for item in FILE_TOKEN_RE.findall(command)}
        if path:
            seen.add(Path(path).name)
        if tool in EDIT_EVENT_TOOLS and path:
            edited.add(Path(path).name)
    return edited, seen


def file_edit_problems(parent: Path, folder: str, text: str) -> list[str]:
    """理由点到的文件必须在**编辑事件**里出现过（平台 G6/G13 的核法）。

    2026-09-23 踩到：模型用 `cat > index.html << EOF` 重写了文件，轨迹里这个文件只出现在
    Bash 命令里、没有 Edit/Write 事件；理由写成「由 index.html 的首屏脚本恢复」，平台判
    「理由与轨迹不符」打回。这里按侧核：句子点到哪一侧，就查哪一侧的编辑事件。
    """
    problems: list[str] = []
    sentences = split_sentences(text)
    for side in C.SIDES:
        edited, seen = side_edit_state(parent, folder, side)
        for name in sorted(seen - edited):
            for sentence in sentences:
                if name not in sentence:
                    continue
                sides = _claim_sides(sentence)
                if side not in sides:
                    continue
                problems.append(
                    f"{side} 侧理由点到 {name}，但这一侧轨迹里这个文件只有出现过、没有落笔动作，"
                    "平台按「理由与轨迹不符」会打回：换成这一侧真改过的文件，或者改成行为描述")
                break
    return sorted(set(problems))


# ---------------------------------------------------------------- 逐句复核

def split_sentences(text: str) -> list[str]:
    return [part.strip() for part in re.split(r"[。；\n]", str(text)) if part.strip()]


def review_by_rules(text: str, blob: str, facts: dict | None = None) -> list[dict]:
    """规则模式：第一人称、核对与走查动作、验收口径、素材外的具体对象。

    2026-09-21 补两条：验证结论与轨迹对不对得上（平台 G6，硬拦）、整段有没有过程描述
    （平台 G5，**只记「提示」不拦**——46 条已通过平台的记录里有 18 条是这种写法，
    平台只打回了其中 1 条，拿它拦会大面积误伤）。
    """
    rows = []
    sentences = split_sentences(text)
    for index, sentence in enumerate(sentences, start=1):
        reasons: list[str] = []
        for pattern, message in NARRATION_PATTERNS:
            found = pattern.search(sentence)
            if found:
                reasons.append(f"{message}（命中 {found.group(0)}）")
        # 初始环境问题、把结论判给某一侧、用指代题目的词开头：都是这一轮新加的口径
        reasons.extend(baseline_issue_problems(sentence))
        reasons.extend(verdict_phrasing_problems(sentence))
        if index == 1:
            reasons.extend(opening_problems(text))
        reasons.extend(offsite_problems(sentence))
        hits = sorted({term for term in RECORDING_TERMS if term in sentence})
        if hits:
            reasons.append("出现验收现场口径的词: " + "、".join(hits))
        missing = sorted({token for token in anchor_evidence_tokens(sentence)
                          if not token_in_anchors(token, blob)})
        if missing:
            reasons.append("素材里找不到出处: " + "、".join(missing[:3]))
        if facts:
            reasons.extend(verification_claim_problems(sentence, facts))
        rows.append({"序": index, "句": sentence, "判定": "可疑" if reasons else "通过",
                     "原因": "；".join(reasons)})
    return rows


REVIEW_PROMPT = """你在复核一条 GSB pair-wise 对比理由有没有越界，只做判定，不改写。

允许的素材只有三处：
1. 两次模型运行的轨迹行为线索；
2. A/B 产物 commit 的 diff；
3. 启动复核结果，也就是启动命令、有没有监听、报错原文。

判可疑的情形：
- 写作者自己怎么核对、怎么复现、怎么点界面：第一人称、实测、重新拉一份、跑了一遍、打开页面、界面上点了哪一步；
- 录屏、录制时长、分辨率、演示步骤、页面无报错这类验收现场读数；
- 写作者自己在本地做的验证：本地或宿主机上跑测试、起服务看结果、临时写的校验或复现脚本、
  没提交进 git 的脚本、落在 /tmp 的一次性脚本；这些是场外环境，不是 A、B 两次模型运行的差异；
- 容器、镜像、挂载、网关这类跑题环境词；
- 工具调用次数、失败次数、事件条数、token、session id 这类机械统计；
- 改动次数：同一个文件改了 3 次、某处返工两次、验证第 2 次才通过这类只能对着轨迹数出来的计数；
- 像在分析或复述轨迹、日志、执行记录、工具记录，或写“过程上 / 过程分析”这类分析器口吻；
- 素材里找不到出处的具体文件名、命令或报错。
- 与轨迹相悖的复述：轨迹里没有的动作、把失败写成通过、把某一侧做的事或报的错安到另一侧头上；
- 验证结论和轨迹对不上：写某一侧"一次通过、一遍过"，但那一侧的验证命令第一次是报错退出的；
- 整段**完全没有**过程或验证层面的描述（通篇只有静态的产物差异、连一句"哪一步触发、
  跑通了什么、卡在哪"都没有）；
- 讲初始环境问题：项目原本就有的缺陷、自带的坏路径、装不上的依赖、原有功能就不支持
  （本来、原有、原先、初始版本、之前就、老问题这类词配上缺失、报错、卡住、打不开这类字眼）；
- 开头用这条、这一条、这道题、该题、此题、本题、这个问题指代题目；
- 收尾写成所以这一条给 A、这条判给 B 这类把结论分配出去的说法，而不是整体上 A 更好这类比较结果。

只有能从上面三处素材推出来的句子才算通过。与轨迹相关的句子要以那一侧轨迹原文为准，
不能与轨迹相悖；轨迹里没有的不许推测补写。

理由声明引用的素材（只有这些内容算有出处）：
{anchors}

待复核的句子，每行一条，格式是 序号|句子：
{sentences}

只输出 JSON 数组，不要任何解释文字，每项形如
{{"序": 1, "判定": "通过", "原因": "一句话"}}，判定只能填 通过 或 可疑。"""


def _llm_review_rows(sentences: list[str], anchor_note: str, *, key_file=None,
                     max_tokens: int = 2000) -> tuple[list[dict], str]:
    prompt = REVIEW_PROMPT.replace("{anchors}", anchor_note).replace(
        "{sentences}", "\n".join(f"{index}|{sentence}"
                                 for index, sentence in enumerate(sentences, start=1)))
    result = C.call_model(prompt, key_file=key_file, max_tokens=max_tokens)
    if not result.get("ok"):
        detail = str(result.get("detail", ""))
        return [], f"模型复核不可用：{result.get('reason')} {detail}".strip()
    raw = str(result.get("text") or "")
    verdicts: dict[int, tuple[str, str]] = {}
    try:
        start, end = raw.find("["), raw.rfind("]")
        for item in json.loads(raw[start:end + 1]):
            verdicts[int(item.get("序"))] = (str(item.get("判定") or ""), str(item.get("原因") or ""))
    except Exception:  # noqa: BLE001 - 模型可能返回散文，退回规则模式
        return [], f"模型复核返回解析失败：{raw[:120]}"
    rows = []
    for index, sentence in enumerate(sentences, start=1):
        verdict, reason = verdicts.get(index, ("可疑", "模型没有给出这一句的判定"))
        rows.append({"序": index, "句": sentence,
                     "判定": "通过" if verdict.strip() == "通过" else "可疑",
                     "原因": reason})
    return rows, ""


def trim_anchor_note(anchor_note: str, limit: int = 300) -> str:
    """网关被长提示拖垮时用精简版再试一次。"""
    lines = []
    for line in str(anchor_note).splitlines():
        lines.append(line if len(line) <= limit else line[:limit] + "…")
    return "\n".join(lines)


def review_by_llm(text: str, anchor_note: str, *, key_file=None) -> tuple[list[dict], str]:
    sentences = split_sentences(text)
    if not sentences:
        return [], "理由为空，没有可复核的句子"
    rows, note = _llm_review_rows(sentences, anchor_note[:6000], key_file=key_file)
    if rows:
        return rows, ""
    # 网关扛不住长提示时（实测 504）换精简版再试一次，仍失败交给规则模式
    retry_note = f"{note}；已用精简素材重试".strip("；")
    rows, second = _llm_review_rows(sentences, trim_anchor_note(anchor_note)[:2000],
                                    key_file=key_file, max_tokens=1200)
    if rows:
        return rows, retry_note
    return [], f"{note}；精简重试也失败：{second[:160]}"


def review_record(parent: Path, folder: str, *, use_llm: bool = False, key_file=None) -> dict:
    reason = load_reason(parent, folder)
    text = str(reason.get("理由", ""))
    declared = reason.get("依据") or []
    if isinstance(declared, str):
        declared = [declared]
    anchors = load_anchors(parent, folder)
    blob = anchor_blob(anchors, declared)
    anchor_note = "\n".join(
        f"- {key}: {str((value or {}).get('text', ''))[:800]}"
        for key, value in sorted(anchors.items()) if str(key) in [str(item) for item in declared])
    note = ""
    rows: list[dict] = []
    mode = "rules"
    if use_llm and text:
        rows, note = review_by_llm(text, anchor_note, key_file=key_file)
        if rows:
            mode = "llm"
    if not rows:
        rows = review_by_rules(text, blob, load_facts(parent, folder))
    # 「提示」不计入可疑句数：整段过程覆盖这条只提醒，不拦住写入与提交。
    suspicious = [row for row in rows if row["判定"] not in ("通过", "提示")]
    return {
        "编号": load_facts(parent, folder).get("编号"),
        "folder": folder,
        "模式": mode,
        "依据": [str(item) for item in declared],
        "句子": rows,
        "可疑句数": len(suspicious),
        "模型复核备注": note,
        "更新时间": C.now_iso(),
    }


def review_problems(parent: Path, folder: str) -> list[str]:
    """提交前必须有一份没有可疑句的逐句复核结果。"""
    review = load_review(parent, folder)
    if not review:
        return ["还没有做理由逐句复核，先跑 python3 scripts/gsb_reason.py review "
                f"--parent {parent} --range <编号> --execute"]
    if review.get("可疑句数"):
        return [f"理由逐句复核查出 {review['可疑句数']} 处可疑句，改完理由再重跑 review"]
    return []


# ---------------------------------------------------------------- brief

def trace_digest(parent: Path, folder: str, side: str, limit: int = 6) -> dict:
    """写理由前的原料：这一侧轨迹里真实发生过的验证、编辑与报错（带事件 ID）。

    2026-09-23 加：批量写理由最容易犯的错是"凭 facts 摘要编过程"。这里直接把原始
    事件摊开（每条带 tool_use ID），照它写句子、再跑 bind-process 绑定，就不会出现
    "轨迹里没有这件事"或"某侧做的事安到另一侧头上"。
    """
    events = _raw_trace_events(parent, folder, side)
    verify, edits, failures = [], [], []
    for event in events:
        command = str(event.get("command") or "")
        if command and VERIFY_COMMAND_RE.search(command):
            verify.append({
                "事件ID": str(event.get("id") or ""),
                "结果": "失败" if _event_failed(event) else ("通过" if _event_succeeded(event) else "未知"),
                "命令": re.sub(r"\s+", " ", command)[:160],
            })
        if event.get("tool") in ("Edit", "Write") and event.get("path"):
            path = str(event["path"])
            if "/tmp/" not in path:
                edits.append({"事件ID": str(event.get("id") or ""),
                              "工具": event.get("tool"), "文件": path.split("/")[-1]})
        if _event_failed(event):
            detail = str(event.get("error") or event.get("result") or "")[:120]
            failures.append({"事件ID": str(event.get("id") or ""),
                             "工具": event.get("tool") or "Bash",
                             "对象": (str(event.get("path") or event.get("command") or ""))[:80],
                             "报错": re.sub(r"\s+", " ", detail)})
    edited_files = []
    for item in edits:
        if item["文件"] not in edited_files:
            edited_files.append(item["文件"])
    return {
        "事件总数": len(events),
        "改过的文件": edited_files[:8],
        "验证命令": [row for row in verify if row["结果"] == "失败"][-limit:] +
                    [row for row in verify if row["结果"] == "通过"][-limit:],
        "报错事件": failures[-limit:],
    }


def cmd_digest(args) -> None:
    """按题打印两侧的原始轨迹原料（只读，不写任何文件）。"""
    parent = Path(args.parent).expanduser().resolve()
    tasks = C.select_tasks(parent, C.parse_range(args.range) if args.range else None)
    rows = []
    for task in tasks:
        if C.is_skipped(task):
            continue
        folder = task["子文件夹名称"]
        rows.append({
            "编号": task["编号"],
            "folder": folder,
            "A": trace_digest(parent, folder, "A"),
            "B": trace_digest(parent, folder, "B"),
        })
    C.print_json({
        "parent": str(parent),
        "提示": "照这些原始事件写过程句（一两件就够），写完跑 bind-process 绑定；"
                "轨迹里没有的过程一律不写，也不要把某一侧做的事安到另一侧头上",
        "rows": rows,
    })


def cmd_brief(args) -> None:
    parent = Path(args.parent).expanduser().resolve()
    tasks = C.select_tasks(parent, C.parse_range(args.range) if args.range else None)
    emitted = []
    for task in tasks:
        if C.is_skipped(task):
            continue
        folder = task["子文件夹名称"]
        facts_path = C.task_paths(parent, folder)["verify"] / "round-1.facts.json"
        facts = C.read_json(facts_path, {}) or {}
        anchors = facts.get("anchors") or {}
        brief = {
            "编号": task["编号"],
            "folder": folder,
            "prompt": C.prompt_for_side(task),
            "任务难度建议": {
                "口径": "验收时一起判难度：特别复杂的写地狱，别整批一律困难；"
                        "这里只是机器信号（绝对形态 + 本批最重的那几条），落表的值以"
                        "gsb_result.py difficulty --detect 的判定为准，人工改判就改"
                        "verify/round-1.meta.json 的任务难度，并写清判定依据",
                "机器判定": C.detect_difficulty(facts) if facts
                else {"说明": "还没有事实卡，判不出来"},
            },
            "写前必读": [
                "结论只能是 A 更好 / Same / B 更好",
                f"理由 {MIN_HAN} 到 {MAX_HAN} 个汉字，A、B 都要分别写好与不好，最后写为什么这样权衡",
                "开头直接从两边产物的差异写起，不要用这条、这道题、该题、这个问题这类指代起手",
                "收尾写比较结果：整体上 A 更好、三个方面 A 都更好这类说法；"
                "不要写成所以这一条给 A、这条判给 B 这种分配口径",
                "初始环境问题一条都不写：项目原本就有的缺陷、自带的坏路径、装不上的依赖、"
                "原有功能就不支持这些都不是 A、B 两次运行的差异，写进理由会整段被拦；"
                "某一次只能靠初始环境问题解释差异，这条按无效轮重跑，别硬写",
                "至少落到一处具体文件名、命令、报错原文或界面元素",
                "不许出现中文引号、书名号、破折号、省略号、星号、反引号",
                "素材只有三处：两次模型运行的轨迹行为线索、A/B 产物 diff、启动复核结果"
                "（哪条启动命令、有没有监听、报错原文）。录屏是验收取证，不是素材",
                "与轨迹有关的每一句都要以那一侧的轨迹原文为准：做了什么、跑了什么命令、"
                "结果如何、卡在哪、返工过没有，逐句能在 A.trace / B.trace 里回查；"
                "轨迹里没有的不许推测补写，轨迹里是失败的不许写成通过，某一侧做的事不许"
                "安到另一侧头上。平台按 G6「理由与轨迹对不上」拿轨迹逐条核",
                "不许写自己怎么核对、怎么复现、怎么点界面：第一人称、实测、重新拉一份、"
                "跑了一遍、打开页面、界面上点了哪一步这类都不写，直接写产物本身的事实",
                "验收人自己在本地做的验证也不写：本地跑测试、起服务看结果、临时写的校验或"
                "复现脚本、没提交进 git 的脚本、落在 /tmp 的一次性脚本都是场外环境；"
                "产物里真有的测试与轨迹里真跑过的验证命令照旧可以写",
                "只写 A、B 两次模型运行的产物与过程差异；录屏、录制时长、分辨率、帧率、"
                "演示步骤路径、页面无报错这些验收现场读数一律不许出现",
                "跑题环境也不许写：容器、镜像、宿主机、挂载、网关、env-file、跑题脚本都是 harness 的词。"
                "网络与依赖类的问题同样不许写：装依赖失败、找不到 pip 或 node、下载超时、连不上源、"
                "包版本冲突这些是环境现场，记到备注里，理由只写产物和行为差异；"
                "产物本身对依赖的处理可以写，例如脚本会按顺序装前后端依赖、把依赖写进 requirements",
                "出了具体数字就必须能核对：文件数要和产物 diff 对得上；"
                "不许写增删行数、退出码，也不许写工具调用次数、失败次数这类从轨迹里数出来的量",
                "改动次数也不许写：同一个文件改了几次、某处返工几次、验证第几次才通过，"
                "这些只有对着轨迹数才数得出来，一看就不是在看两个提交；"
                "改成反复改同一个文件、第一次报错后来才跑通这类行为描述",
                "过程写成发生了什么：卡在哪个文件、试了什么、失败后怎么修正、最后结果怎样；"
                "不要写轨迹、日志、执行记录、工具调用次数、失败次数、改动次数、事件条数、"
                "token、session id，也不要写过程上、过程分析这类分析器口吻",
                "某一侧产物起不来就照实写，写成产物的性质：哪条启动命令、报了什么错、"
                "用户会遇到什么；不许写验收或录制时启动失败，也不许替它修好再跑。"
                "如果起不来的原因是网络或依赖，这条不写理由，判无效轮，修好环境重跑",
                "口吻像人在说话：先说用户看到什么变化、哪里坏了，再点两边的差异；"
                "不要逐项罗列属性名、类名、函数名和 px 值，每 100 汉字里的代码标识不超过 4 个，"
                "不要反复用 A 在……；B 只在…… 这种对仗句，也别用处于、从而、进而这类书面词",
                "不要比喻和行业黑话：把门关上、踩坑、翻车、临门一脚、链路、闭环、赋能这类都不写，"
                "直接说哪一步失败、用户会碰到什么结果",
                "能用中文就用中文：page_error 写页面报错、console 写控制台；文件名、命令、"
                "报错原文、代码标识与结论枚举 Same 保留原样",
                "每个数字与结论都要能在事实卡或产物里找到出处；"
                "说某一侧跑过某条验证命令，那一侧的轨迹里必须真有这条命令且跑通了",
                "验证结论要和轨迹对得上：某一侧那条验证第一次是报错退出的，就不许写成"
                "一次通过、一遍过（平台按 G6·理由与轨迹不符 会拿轨迹逐条核）；"
                "下面「验证过程」写清了每侧第一次是不是就报错退出、后来有没有重新跑通，"
                "照它写成先失败后修正，但不要写第几次才通过这种计数",
                "平台有一条覆盖度检查（原话「过程与产物未同时覆盖」），它按 WHEN／WHAT／IMPACT "
                "三个槽位抽：哪一步触发、做了什么、造成什么后果。写的时候至少让一侧有一处"
                "「这么做的后果是什么」的句子（例如重开后那条信息就没了、改动没有回归网）；"
                "下面「必须写的过程问题」里列出的事要写进对应侧，没列出的过程不要硬编",
                "想知道平台那条覆盖度会怎么抽这三个槽位，写完跑一次 "
                "gsb_reason.py coverage --parent <父目录> --range <编号>；它只留档与提示、不拦"
                "——平台上同一条文案的判定会翻转（实测同文案两次打回、原样第三次通过），"
                "被这条打回时先在 submit 链路原样重提，别急着大改",
                "在 reason.json 里写明 依据 字段，取值是下面这些锚点编号；理由里出现的文件名"
                "与命令必须能在引用的锚点里找到，check 会逐条核",
                "写完先跑 gsb_reason.py check，再跑 gsb_reason.py review 做逐句复核，"
                "提交前必须有一份可疑句为 0 的 verify/round-1.reason-review.json",
            ],
            "evidence_fingerprint": facts.get("evidence_fingerprint", ""),
            "写作示例": (
                "两边都把测量结果存了下来，差别在清不清得干净。用户点清除测量点之后，"
                "A 只清当前点集与读数，之前存下的历史条目还在；B 顺手把这条数据的全部历史"
                "一起删了，刚存下几条记录的用户会直接丢掉。A 改动集中在存储层；"
                "B 第一次恢复筛选条件时没有保留刷新前状态，补上恢复逻辑后才跑通。"
                "历史本来就是要留着的，A 的处理更贴题面，整体上 A 更好。"
            ),
            "写作门槛": (
                "先把用户看到的变化说清楚，过程只留一到两句；500 字装不下时删过程，"
                "不删差异。写法细节见 references/gsb-reason.md。"
            ),
            "验证过程": {side: verification_digest(facts, side) for side in C.SIDES} if facts else {},
            "必须写的过程问题": {
                side: critical_process_issues(facts, side) for side in C.SIDES
            } if facts else {},
            "过程素材": {side: process_material(facts, side) for side in C.SIDES} if facts else {},
            "可用锚点": {key: str((value or {}).get("text", ""))[:300]
                       for key, value in sorted(anchors.items())},
            "正反例": {
                "反例": [
                    "从远端重新拉一份 A 的代码，起后端一切正常，登录能拿到凭证，"
                    "界面上提交一个只差大小写和空格的名字会并到已有分类。",
                    "我拿一个真会遇到的场景试了两边：在稍后阅读页上把本地存的凭证弄失效，再刷新页面。",
                    "实测先选中 Design 再点最近收藏第一条，筛选被清空、列表回到 12 条全量。",
                    "我在本地写了个 test-api.js 跑了一遍，A 的接口返回正常，"
                    "B 的返回 500。",
                    "这道题的初始版本就不支持导入，A 补上了这一块，所以给 A。"
                    "（开头指代题目、讲初始环境问题、收尾判给谁，三条都踩）",
                ],
                "正例": [
                    "A 把仓库里跟主库不配套的 links.db-wal 与 links.db-shm 删掉了，只留 links.db；"
                    "B 把基准提交里那两份旧的附属文件跟着自己重新生成的库一起提交，三者凑在一起就读不了。",
                    "按方案里的启动命令起服务，A 那边打印 Database migration completed successfully "
                    "与 API running，正常起来，B 同一条命令停在 SqliteError: database disk image is malformed。",
                    "frontend/src/views/Import.vue 把预览区放在按显示条件切换的分支里，分支里直接读了"
                    "还没赋值的对象字段，两个变量初值都是空，页面渲染这一步就抛 "
                    "Cannot read properties of null。",
                ],
                "说明": "反例是核对动作与界面走查，正例是产物事实加出处；换题目照这个句式写，别照抄内容。",
            },
            "A": {
                "session_id": facts.get("A", {}).get("session_id", ""),
                "permalink": facts.get("A", {}).get("permalink", ""),
                "diff": facts.get("A", {}).get("diff", {}),
                "trace": facts.get("A", {}).get("trace_summary", {}),
                "startup": facts.get("A", {}).get("startup", {}),
            },
            "B": {
                "session_id": facts.get("B", {}).get("session_id", ""),
                "permalink": facts.get("B", {}).get("permalink", ""),
                "diff": facts.get("B", {}).get("diff", {}),
                "trace": facts.get("B", {}).get("trace_summary", {}),
                "startup": facts.get("B", {}).get("startup", {}),
            },
        }
        if args.execute:
            C.write_json(C.task_paths(parent, folder)["verify"] / "round-1.reason-brief.json", brief)
        emitted.append(brief)
    C.print_json({"parent": str(parent), "execute": args.execute, "count": len(emitted),
                  "briefs": emitted if args.verbose else [b["编号"] for b in emitted]})


# ---------------------------------------------------------------- check

def dependency_network_soft(text: str) -> list[str]:
    """小句里同时出现依赖/网络的对象和失败字眼：提示级，不直接判不合格。

    产物本身对依赖的处理（脚本按顺序装依赖、把依赖写进 requirements）是允许写的，
    所以这条只能当提醒；明确的报错原文交给 `dependency_network_hard`。
    """
    problems: list[str] = []
    for clause in re.split(r"[。；，,;]", text):
        clause = clause.strip()
        if not clause:
            continue
        has_object = [term for term in DEP_NET_TERMS if term in clause]
        has_failure = [term for term in DEP_NET_FAILURE_HINTS if term in clause]
        if has_object and has_failure:
            problems.append(
                f"疑似网络或依赖类的问题（{'、'.join(has_object)} + {'、'.join(has_failure)}），"
                "这类现场记到备注里，理由只写产物与行为差异"
            )
            break
    return problems


def dependency_network_hard(text: str) -> list[str]:
    """明确的装依赖/网络报错原文：命中直接判不合格。"""
    problems: list[str] = []
    for pattern, label in DEP_NET_SIGNATURES:
        found = pattern.search(text)
        if found:
            problems.append(f"出现{label}: {found.group(0).strip()}")
    return problems


def dependency_network_problems(text: str) -> list[str]:
    """硬命中 + 疑似，一起返回；批级的初始环境配额用这个口径。"""
    return dependency_network_hard(text) + dependency_network_soft(text)


def offsite_problems(text: str) -> list[str]:
    """场外环境：验收人自己在本地做的验证不许进理由。

    2026-09-22 用户口径：理由只写 A、B 两次模型运行的轨迹与产物差异，验收人自己
    在本地/宿主机上跑测试、起服务看结果、写临时校验脚本（含没提交进 git 的脚本、
    落在 /tmp 的一次性脚本）都是场外环境，一句都不写；备注是本地留档，不受这条限制。
    """
    problems: list[str] = []
    for pattern, message in OFFSITE_PATTERNS:
        found = pattern.search(text)
        if found:
            problems.append(f"出现场外环境口径（{message}，命中 {found.group(0).strip()}）："
                            "理由只写轨迹与产物里的差异，本地自测与临时脚本不写")
    return problems


def forbidden_style_problems(text: str, *, for_reason: bool = True) -> list[str]:
    """录屏读数与能写成中文的英文词：理由和备注都不许出现。

    `for_reason=False` 用于备注：备注是本地留档，网络与依赖类现场可以写进去。
    """
    problems: list[str] = []
    hit = sorted({ch for ch in FORBIDDEN if ch in text})
    if hit:
        problems.append(f"出现禁用符号: {''.join(hit)}")
    for phrase in AI_PHRASES:
        if phrase in text:
            problems.append(f"出现模板词: {phrase}")
    figures = [term for term in FIGURATIVE_TERMS if term in text]
    if figures:
        problems.append(
            f"出现比喻或黑话（{'、'.join(figures)}），直接写哪一步失败、结果是什么"
        )
    words = sorted({term for term in RECORDING_TERMS if term in text}
                   | {word for word, pattern in RECORDING_EN_PATTERNS if pattern.search(text)})
    if words:
        problems.append(f"出现录屏或验收现场的词（理由与备注不许引用验收过程）: {'、'.join(words)}")
    harness = sorted({term for term in HARNESS_TERMS if term in text}
                     | {word for word, pattern in HARNESS_EN_PATTERNS if pattern.search(text)})
    if harness:
        problems.append(
            f"出现跑题环境词（容器、镜像这类 harness 的词不是模型差异）: {'、'.join(harness)}"
        )
    vcs = sorted({term for term in VCS_TERMS if term in text}
                 | {word for word, pattern in VCS_EN_PATTERNS if pattern.search(text)})
    if vcs:
        problems.append(
            f"出现版本控制口径的词（交付物只写产物本身，不写提交、推送、仓库、快照）: {'、'.join(vcs)}"
        )
    lock = DEP_LOCK_PATTERN.search(text)
    if lock:
        problems.append(
            f"提到依赖锁定文件（{lock.group(0)} 这类是装依赖生成的，不是功能改动，产物描述里不用提）"
        )
    for pattern, label in RECORDING_PATTERNS:
        found = pattern.search(text)
        if found:
            problems.append(f"{label}: {found.group(0).strip()}")
    metrics = sorted({term for term in TRACE_METRIC_TERMS if term.lower() in text.lower()})
    if metrics:
        problems.append(f"出现轨迹里的机械统计（改成具体事件描述）: {'、'.join(metrics)}")
    exposures = []
    for pattern, label in PROCESS_ANALYSIS_EXPOSURE_PATTERNS:
        found = pattern.search(text)
        if found:
            exposures.append(f"{label}（{found.group(0)}）")
    if exposures:
        problems.append(
            "理由暴露了分析运行记录的过程（"
            + "、".join(exposures)
            + "），改成直接写模型当时做了什么、结果怎样"
        )
    for pattern, label in TRACE_METRIC_PATTERNS:
        found = pattern.search(text)
        if found:
            problems.append(f"{label}: {found.group(0).strip()}")
    for pattern, suggestion in EN_TERM_HINTS:
        found = pattern.search(text)
        if found:
            problems.append(f"出现可用中文表达的英文词: {found.group(0)}（建议写 {suggestion}）")
    if for_reason:
        problems.extend(dependency_network_hard(text))
        problems.extend(offsite_problems(text))
    return problems


def tone_problems(text: str) -> list[str]:
    """口吻闸门：理由要像人看完两个提交后说的话，不是实现清单，也不是 A/B 对仗报表。"""
    problems: list[str] = []
    han = max(han_count(text), 1)
    identifiers = sum(len(pattern.findall(text)) for pattern in IDENTIFIER_PATTERNS)
    density = identifiers / han * 100
    if density > MAX_IDENTIFIER_DENSITY:
        problems.append(
            f"代码标识太密（{identifiers} 个 / {han} 汉字，{density:.1f}/100），"
            "读起来像实现清单，先写用户看到的变化，文件名只在需要点问题时出现"
        )
    mirrored = sum(text.count(token) for token in ("；A", "；B", "； A", "； B"))
    if mirrored > MAX_MIRRORED_CLAUSES:
        problems.append(f"出现 {mirrored} 处 A/B 对仗并列，改成叙述式写法")
    chains = [token for token in INVENTORY_CHAINS if token in text]
    if sum(text.count(token) for token in chains) > MAX_INVENTORY_CHAINS:
        problems.append(f"清单式连接词过多（{'、'.join(chains)}），拆成短句")
    written = [phrase for phrase in WRITTEN_PHRASES if phrase in text]
    if written:
        problems.append(f"出现机械书面词（{'、'.join(written)}），换成平常说法")
    return problems


def check_note(text: str) -> list[str]:
    """备注比理由宽松：不卡长度与证据，也不拦网络与依赖现场，但同样不许写录屏、不许中英混用。"""
    if not str(text or "").strip():
        return []
    problems = forbidden_style_problems(str(text), for_reason=False)
    for pattern, message in NARRATION_PATTERNS:
        found = pattern.search(str(text))
        if found:
            problems.append(f"{message}（命中 {found.group(0)}）")
            break
    return problems


# ---------------------------------------------------------------- 与证据核对

def _attributed_clauses(text: str) -> list[tuple[str, set[str]]]:
    """把理由拆成小句，并判断每一句在说哪一侧。

    同一句里先出现的侧别往后带：`A 改了 X，跑 npm run build 通过` 整句算 A 的。
    没法判断侧别的小句记为集合空，后面的核对直接跳过，避免误伤。
    """
    out: list[tuple[str, set[str]]] = []
    for sentence in re.split(r"[。！？\n]", str(text)):
        if not sentence.strip():
            continue
        carry: set[str] = set()
        for clause in re.split(r"[；;，,]", sentence):
            clause = clause.strip()
            if not clause:
                continue
            sides: set[str] = set()
            both = SIDE_BOTH_RE.search(clause)
            tokens = list(SIDE_TOKEN_RE.finditer(clause))
            named = {token.group(0) for token in tokens}
            if len(named) == 2:
                # 同一小句里同时点了 A 和 B（例如 A 的 a.ts 与 B 的 b.ts），整句算两边
                sides = {"A", "B"}
            elif tokens:
                last = tokens[-1]
                if both and both.start() >= last.start():
                    sides = {"A", "B"}
                else:
                    sides = {last.group(0)}
            elif both:
                sides = {"A", "B"}
            if not sides:
                sides = set(carry)
            else:
                carry = set(sides)
            out.append((clause, sides))
    return out


def _side_commands(facts: dict, side: str) -> list[dict]:
    return list((facts.get(side, {}).get("trace_summary") or {}).get("commands") or [])


def _side_paths(facts: dict, side: str) -> set[str]:
    data = facts.get(side, {}) or {}
    summary = data.get("trace_summary") or {}
    paths = {str(item.get("path") or "") for item in (summary.get("edits") or [])}
    paths |= {str(item.get("path") or "") for item in (summary.get("reads") or [])}
    for item in data.get("diff", {}).get("files", []) or []:
        paths.add(str(item.get("path") or ""))
    return {p for p in paths if p}


def _path_in_side(path: str, side: str, facts: dict) -> bool:
    known = _side_paths(facts, side)
    base = path.rsplit("/", 1)[-1]
    if path in known or base in known:
        return True
    if any(known_path.endswith(path) or path.endswith(known_path) for known_path in known if known_path):
        return True
    return any(path in str(cmd.get("command") or "") or base in str(cmd.get("command") or "")
               for cmd in _side_commands(facts, side))


def _raw_trace_events(parent: Path, folder: str, side: str) -> list[dict]:
    """读取原始 round-1.jsonl，返回按事件顺序排列的 tool_use 索引。"""
    path = C.side_dir(parent, folder, side, "traces") / "round-1.jsonl"
    if not path.exists():
        return []
    events: list[dict] = []
    pending: dict[str, dict] = {}
    for index, line in enumerate(path.read_text(encoding="utf-8", errors="replace").splitlines()):
        try:
            row = json.loads(line)
        except Exception:
            continue
        message = row.get("message") or {}
        content = message.get("content")
        if not isinstance(content, list):
            continue
        for item in content:
            if not isinstance(item, dict):
                continue
            if item.get("type") == "tool_use":
                tool_input = item.get("input") or {}
                event = {
                    "id": str(item.get("id") or ""),
                    "side": side,
                    "index": index,
                    "timestamp": str(row.get("timestamp") or ""),
                    "tool": str(item.get("name") or ""),
                    "path": str(tool_input.get("file_path") or tool_input.get("path") or ""),
                    "command": str(tool_input.get("command") or ""),
                    "error": False,
                    "result": "",
                }
                if event["id"]:
                    events.append(event)
                    pending[event["id"]] = event
            elif item.get("type") == "tool_result":
                event = pending.get(str(item.get("tool_use_id") or ""))
                if event:
                    event["error"] = bool(item.get("is_error"))
                    result = item.get("content")
                    event["result"] = result if isinstance(result, str) else json.dumps(
                        result, ensure_ascii=False)
    return events


def _process_claim_sentences(text: str) -> list[tuple[int, str]]:
    rows = []
    for index, sentence in enumerate(split_sentences(text), start=1):
        if PROCESS_CLAIM_RE.search(sentence):
            rows.append((index, sentence))
    return rows


def process_coverage_problems(text: str) -> list[str]:
    """理由必须分别覆盖 A / B 的真实过程，并写出至少一处客观后果。

    平台 G5 除了检查是否分别写两侧，还会抽 WHEN / WHAT / IMPACT；2026-09-26
    实批里 30 条命中过程覆盖、15 条命中缺少客观后果。这里宁可让写手补一句
    轨迹里真实发生的过程，也不再把问题留到平台返修。
    """
    process_sides: set[str] = set()
    impact_sides: set[str] = set()
    for clause, sides in _attributed_clauses(text):
        if not sides:
            continue
        if PROCESS_CLAIM_RE.search(clause) or PROCESS_ABSENCE_RE.search(clause):
            process_sides.update(sides)
        if PROCESS_IMPACT_RE.search(clause):
            impact_sides.update(sides)
    problems = []
    for side in C.SIDES:
        if side not in process_sides:
            problems.append(f"{side} 侧缺少过程层面的具体描述：至少写一条这一侧真实跑过、"
                            "改过或失败过的动作")
    if not impact_sides:
        problems.append("过程描述缺少客观后果：补一句这么改或这么验证之后，用户或系统会怎样")
    return problems


def coverage_artifact_problems(parent: Path, folder: str) -> list[str]:
    """已有 coverage 留档时，再把每侧 WHEN / WHAT / IMPACT 的缺口变成硬闸门。"""
    record = C.read_json(coverage_path(parent, folder), {}) or {}
    if not record or str(record.get("判定") or "") != "已留档":
        return []
    coverage = record.get("coverage") or {}
    extract = record.get("extract") or {}
    problems: list[str] = []
    for side, key in (("A", "a_side"), ("B", "b_side")):
        slots = extract.get(side) if isinstance(extract.get(side), dict) else {}
        if coverage.get(key) is False:
            problems.append(f"coverage 检查认为 {side} 侧没有写到自己的运行过程")
        missing = [name for name in ("WHEN", "WHAT", "IMPACT") if not str(slots.get(name) or "").strip()]
        if missing:
            problems.append(f"coverage 的 {side} 侧缺少 {'/'.join(missing)}")
    return problems


def critical_process_issues(facts: dict, side: str) -> list[dict]:
    """从事实里找出必须写进过程段的真实问题，不把普通工具噪声算进来。"""
    if not facts:
        return []
    issues: list[dict] = []
    digest = verification_digest(facts, side)
    if digest.get("第一次就失败"):
        first = (digest.get("命令") or [{}])[0]
        issues.append({
            "类": "验证首次失败",
            "细节": f"{str(first.get('命令') or '验证命令')[:100]} 第一次报错退出，"
                    "后来重新跑才通过",
        })
    summary = (facts.get(side, {}) or {}).get("trace_summary") or {}
    repeated: dict[str, int] = {}
    for item in summary.get("edits") or []:
        path = str((item or {}).get("path") or "")
        if path:
            repeated[path] = repeated.get(path, 0) + 1
    hot = sorted(((path, count) for path, count in repeated.items() if count >= 3),
                 key=lambda pair: -pair[1])[:2]
    for path, _count in hot:
        issues.append({
            "类": "反复改同一处",
            "细节": f"{path.rsplit('/', 1)[-1]} 被反复修改，后来才收敛",
        })
    failures = summary.get("failures") or []
    if failures and not issues:
        head = str((failures[0] or {}).get("error") or "").strip().splitlines()
        issues.append({
            "类": "动作报错后处理",
            "细节": head[0][:120] if head else "有一次动作报错后继续处理",
        })
    return issues


def _side_process_clauses(text: str, side: str) -> list[str]:
    clauses: list[str] = []
    for clause, sides in _attributed_clauses(text):
        if side not in sides:
            continue
        if PROCESS_CLAIM_RE.search(clause) or PROCESS_ABSENCE_RE.search(clause):
            clauses.append(clause)
    return clauses


def process_issue_omission_problems(text: str, facts: dict) -> list[str]:
    """实际发生过验证失败、反复返工或报错处理时，理由不能在过程里跳过。"""
    problems: list[str] = []
    if not facts:
        return problems
    for side in C.SIDES:
        issues = critical_process_issues(facts, side)
        if not issues:
            continue
        clauses = _side_process_clauses(text, side)
        mentioned = any(
            PROCESS_ISSUE_RE.search(clause.replace("没有报错", ""))
            for clause in clauses
        )
        if mentioned:
            continue
        first = issues[0]
        problems.append(
            f"{side} 侧实际过程里有「{first['类']}」（{first['细节']}），"
            "理由的过程句没有写出来；把这件卡住、返工或失败后修正的事写成自然结果，"
            "不要写成从运行记录归纳出来的分析"
        )
    return problems


def build_failure_claim_problems(text: str, facts: dict) -> list[str]:
    """最终构建失败时，GSB 理由也要写到这项严重结果。"""
    problems: list[str] = []
    if not facts:
        return problems
    try:
        import gsb_integrity as INTEG
    except Exception:  # noqa: BLE001 - 独立运行时也别把主检查带崩
        return problems
    for side in C.SIDES:
        build = INTEG.build_failure(facts, side)
        if not build.get("failed"):
            continue
        clauses = _side_process_clauses(text, side)
        mentioned = any(
            re.search(r"构建|编译|打包|\bbuild\b", clause, re.IGNORECASE)
            and re.search(r"失败|报错|不通过|没通过|没有通过|无法", clause)
            for clause in clauses
        )
        if not mentioned:
            problems.append(
                f"{side} 侧最终构建没有通过，GSB 理由必须把这件事写出来："
                "写清构建或编译失败，以及这项结果对交付判断有什么影响，"
                "不要暴露成从运行记录分析得出"
            )
    return problems


def _claim_sides(sentence: str) -> set[str]:
    if SIDE_BOTH_RE.search(sentence):
        return set(C.SIDES)
    return {token.group(0) for token in SIDE_TOKEN_RE.finditer(sentence)}


def _event_has_path(event: dict, path: str) -> bool:
    base = Path(path).name
    return bool(base and (base in str(event.get("path") or "")
                          or base in str(event.get("command") or "")))


def _event_matches_claim(event: dict, sentence: str) -> bool:
    command = str(event.get("command") or "")
    for pattern, _label, command_pattern in ACTION_CLAIMS:
        if pattern.search(sentence) and command_pattern.search(command):
            return True
    if PROCESS_EDIT_RE.search(sentence) and event.get("tool") in ("Edit", "Write"):
        return True
    if re.search(r"语法检查|node --check|py_compile|编译", sentence) and re.search(
            r"node\s+--check|py_compile|compileall", command):
        return True
    if re.search(r"测试|验证|检查|脚本|命令", sentence) and VERIFY_COMMAND_RE.search(command):
        return True
    return False


def _event_failed(event: dict) -> bool:
    if event.get("error"):
        return True
    result = str(event.get("result") or "")
    return bool(re.search(
        r"(?:^|\s)(?:FAILED|failed|AssertionError|KeyError|Traceback|Error:)(?:\s|$)|"
        r"Command failed|Exit code [1-9]",
        result, re.IGNORECASE))


def _event_succeeded(event: dict) -> bool:
    return not _event_failed(event)


def _claim_candidates(events: list[dict], sentence: str) -> list[dict]:
    """给一个过程句挑能直接对应上的原始事件；结果按轨迹顺序去重。"""
    selected: list[dict] = []
    for path in sorted(set(FILE_EVIDENCE_RE.findall(sentence))):
        selected.extend(event for event in events if _event_has_path(event, path))
    selected.extend(event for event in events if _event_matches_claim(event, sentence))
    if not selected and PROCESS_EDIT_RE.search(sentence):
        selected = [event for event in events if event.get("tool") in ("Edit", "Write")]
    if not selected:
        selected = events[:1]
    seen: set[str] = set()
    out = []
    for event in selected:
        event_id = str(event.get("id") or "")
        if event_id and event_id not in seen:
            seen.add(event_id)
            out.append(event)
    return out


def _process_event_problems(parent: Path, folder: str, text: str,
                            reason: dict) -> list[str]:
    """逐句把过程描述对到原始轨迹事件，禁用只有 facts 摘要支撑的过程句。"""
    claims = _process_claim_sentences(text)
    if not claims:
        return []
    events = {side: _raw_trace_events(parent, folder, side) for side in C.SIDES}
    if not any(events.values()):
        return ["理由里写了模型运行过程，但两侧都没有可读的 round-1.jsonl 原始轨迹"]

    by_id = {str(event["id"]): event for rows in events.values() for event in rows}
    # 两侧的 tool_use ID 各自编号，可能撞车（测试夹具与手工轨迹都会），
    # 所以按「侧 + 事件ID」再存一份，解析绑定时优先用带侧别的那份。
    by_side_id = {(event["side"], str(event["id"])): event
                  for rows in events.values() for event in rows}
    declared = reason.get("过程依据")
    strict_binding = int(reason.get("schema_version") or 1) >= 2
    if strict_binding and declared is None:
        return ["schema_version=2 的理由必须写 过程依据，把每个过程句绑定到原始轨迹事件ID"]
    if not strict_binding and declared is None:
        # 2026-09-23：旧文案（schema v1）不会自动生成绑定，写的时候容易凭印象编过程。
        # 只要理由里有过程句，就要求升级成 schema v2：跑一遍
        # `gsb_reason.py bind-process --execute` 即可，事件对不上会当场报出来。
        return ["理由里的过程句还没有绑定原始轨迹事件："
                "跑 `gsb_reason.py bind-process --parent <父目录> --range <编号> --execute` "
                "生成 schema_version=2 与 过程依据，再逐句核对"]
    declared_rows: list[dict] = []
    if declared is not None:
        if not isinstance(declared, list):
            return ["过程依据必须是数组，每项写 句、侧、事件ID"]
        for item in declared:
            if not isinstance(item, dict):
                return ["过程依据里的每一项都必须是对象，写 句、侧、事件ID"]
            sentence_no = item.get("句")
            raw_side = item.get("侧")
            side_list = ([raw_side] if isinstance(raw_side, str)
                         else raw_side if isinstance(raw_side, list) else [])
            side_list = [str(side) for side in side_list if str(side) in C.SIDES]
            ids = item.get("事件ID")
            if (not isinstance(sentence_no, int) or not side_list
                    or not isinstance(ids, list)):
                return ["过程依据缺少合法的 句/侧/事件ID："
                        + json.dumps(item, ensure_ascii=False)[:160]]
            for event_id in ids:
                event = by_id.get(str(event_id))
                if not event:
                    return [f"过程依据引用了不存在的轨迹事件 {event_id}（{'/'.join(side_list)}）"]
                if event["side"] not in side_list:
                    return [f"过程依据把 {event_id} 标成了 {'/'.join(side_list)}，"
                            f"原始轨迹属于 {event['side']}"]
            declared_rows.append(item)

    problems: list[str] = []
    declared_by_sentence = {int(item["句"]): item for item in declared_rows}
    if strict_binding:
        missing = [sentence_no for sentence_no, _sentence in claims
                   if sentence_no not in declared_by_sentence]
        if missing:
            problems.append("过程依据没有覆盖这些过程句："
                            + "、".join(str(item) for item in missing))
    for sentence_no, sentence in claims:
        sides = _claim_sides(sentence)
        absence_sides = {
            side
            for clause, clause_sides in _attributed_clauses(sentence)
            if PROCESS_ABSENCE_RE.search(clause)
            for side in clause_sides
        }
        if not sides:
            problems.append(f"过程句没有写清哪一侧，无法回原始轨迹取证：{sentence[:50]}")
            continue
        for side in sorted(sides):
            side_events = events.get(side) or []
            if not side_events:
                problems.append(f"{side} 的过程句找不到原始轨迹：{sentence[:50]}")
                continue
            if side in absence_sides:
                contradicted = [
                    event for event in side_events
                    if _event_matches_claim(event, sentence)
                    or (bool(file_paths := FILE_EVIDENCE_RE.findall(sentence))
                        and any(_event_has_path(event, path) for path in file_paths))
                ]
                if contradicted:
                    problems.append(
                        f"{side} 的过程句写了没有执行某类动作，但原始轨迹里存在对应事件："
                        f"{sentence[:50]}")
                continue
            bound_ids = [str(item) for item in (declared_by_sentence.get(sentence_no, {})
                                                 .get("事件ID") or [])]
            bound = [by_side_id[(side, item)] for item in bound_ids
                     if (side, item) in by_side_id]
            candidates = bound or side_events
            matched: list[dict] = []
            path_failures = []
            for path in sorted(set(FILE_EVIDENCE_RE.findall(sentence))):
                rows = [event for event in candidates if _event_has_path(event, path)]
                if not rows:
                    path_failures.append(path)
                else:
                    matched.extend(rows)
            if path_failures:
                problems.append(
                    f"{side} 的过程句提到 {path_failures[0]}，但该侧的原始轨迹事件里找不到"
                    f"这个文件：{sentence[:50]}")
                continue
            path_rows = [event for event in candidates
                         if any(_event_has_path(event, path)
                                for path in FILE_EVIDENCE_RE.findall(sentence))]
            action_rows = [event for event in candidates if _event_matches_claim(event, sentence)]
            if action_rows:
                matched.extend(action_rows)
            has_action_claim = bool(PROCESS_EDIT_RE.search(sentence)) or any(
                pattern.search(sentence) for pattern, _label, _cmd in ACTION_CLAIMS)
            if has_action_claim and not action_rows and not path_rows:
                problems.append(
                    f"{side} 的过程句没有对应的编辑或验证事件：{sentence[:50]}")
                continue
            if PROCESS_NEGATIVE_RE.search(sentence):
                negative = [event for event in (action_rows or candidates) if _event_failed(event)]
                if not negative:
                    problems.append(
                        f"{side} 的过程句写了失败或没通过，但原始轨迹里找不到对应失败事件："
                        f"{sentence[:50]}")
                    continue
                matched.extend(negative)
            if PROCESS_POSITIVE_RE.search(sentence):
                positive = [event for event in (action_rows or candidates) if _event_succeeded(event)]
                if not positive:
                    problems.append(
                        f"{side} 的过程句写了通过或完成，但原始轨迹里找不到对应成功事件："
                        f"{sentence[:50]}")
                    continue
                matched.extend(positive)
            if declared and not bound:
                problems.append(
                    f"过程依据没有覆盖第 {sentence_no} 句：{sentence[:50]}")
                continue
            if not matched and not action_rows and not FILE_EVIDENCE_RE.findall(sentence):
                # 没有具体对象的过程句只能确认它至少落在这一侧的真实事件序列里。
                matched = candidates[:1]
            if not matched:
                problems.append(f"过程句没有可核对的原始轨迹事件：{sentence[:50]}")
    return problems


def consistency_problems(text: str, facts: dict) -> list[str]:
    """逐句核对理由里声称的动作、结果、文件与报错能不能在证据里找到。"""
    problems: list[str] = []
    if not facts:
        return problems
    clauses = _attributed_clauses(text)

    # 1) 声称跑过某类验证命令，那一侧轨迹里得真有，而且得跑通
    for clause, sides in clauses:
        for pattern, label, command_pattern in ACTION_CLAIMS:
            if not pattern.search(clause):
                continue
            for side in sorted(sides):
                commands = _side_commands(facts, side)
                matched = [cmd for cmd in commands if command_pattern.search(str(cmd.get("command") or ""))]
                if not matched:
                    problems.append(
                        f"说 {side} 跑过 {label}，但 {side} 的轨迹里找不到这类命令，"
                        "要么补出处要么改掉这句"
                    )
                    continue
                codes = [cmd.get("exit_code") for cmd in matched]
                if codes and all(code not in (0, None) for code in codes):
                    problems.append(
                        f"说 {side} 跑过 {label}，但 {side} 轨迹里这几条命令都是报错退出的，"
                        "不要写成跑通过"
                    )

    # 2) 某一侧产物起不来，理由里必须写到；反过来这侧能起来就别写成起不来
    for side in C.SIDES:
        startup = (facts.get(side, {}) or {}).get("startup") or {}
        if not startup:
            continue
        failed = str(startup.get("startup_failed") or "")
        listening = startup.get("listening")
        side_failure = any(side in sides and any(word in clause for word in STARTUP_FAILURE_WORDS)
                           for clause, sides in clauses)
        if failed and not side_failure:
            problems.append(
                f"{side} 的产物起不来（{failed[:60]}），理由里必须写成产物的性质；"
                "如果起不来的原因是网络或依赖，这条不写理由，判无效轮重跑"
            )
        if not failed and listening is True and side_failure:
            problems.append(f"{side} 的启动复核是通过的，理由里却写成起不来，先核对启动结果")

    # 2b) 动手改代码前反复撞网络或依赖问题、或者装依赖就没过：这条运行本身不干净
    for side in C.SIDES:
        data = facts.get(side, {}) or {}
        noise = (data.get("trace_summary") or {}).get("env_noise") or {}
        if noise.get("heavy") or int(noise.get("before_edit_count") or 0) >= ENV_NOISE_THRESHOLD:
            problems.append(
                f"{side} 在动手改代码之前反复撞网络或依赖类报错"
                f"（{noise.get('before_edit_count')} 次），这条按无效轮重跑，不要写理由"
            )
        setup_rc = (data.get("startup") or {}).get("setup_rc")
        if setup_rc not in (0, None):
            problems.append(
                f"{side} 的启动复核卡在准备环境那一步（setup 退出码 {setup_rc}），"
                "先确认是不是网络或依赖问题，是就按无效轮重跑，不要写理由"
            )

    # 3) 点名的文件要落在那一侧的改动或碰过的文件里
    for clause, sides in clauses:
        for path in FILE_EVIDENCE_RE.findall(clause):
            if not sides:
                continue
            if not any(_path_in_side(path, side, facts) for side in sorted(sides)):
                problems.append(
                    f"说 {'/'.join(sorted(sides))} 动了 {path}，但这一侧的产物 diff 和轨迹里都没有这个文件，"
                    "先核对再来写"
                )

    # 4) 引用报错原文要能在那一侧的轨迹或启动报错里找到
    error_hits = re.findall(r"[A-Za-z][A-Za-z0-9_.]*(?:Error|Exception)\b|No such file|not found|Cannot find|Traceback|EADDRINUSE", text)
    for token in sorted(set(error_hits)):
        if not any(token.lower() in json.dumps(facts.get(side, {}), ensure_ascii=False).lower()
                   for side in C.SIDES):
            problems.append(f"引用了报错 {token}，但两侧的证据里都找不到，先核对原文")

    # 5) "一次通过"这类结论要和轨迹第一次执行对得上（平台 G6 就是这么核的）
    problems.extend(verification_claim_problems(text, facts))
    return problems


def _verification_commands(facts: dict, side: str, names: set[str]) -> list[dict]:
    """这一侧轨迹里的验证命令；句子里点了脚本名就按脚本名挑，否则按验证命令挑。"""
    commands = _side_commands(facts, side)
    if names:
        matched = [cmd for cmd in commands
                   if any(name in str(cmd.get("command") or "") for name in names)]
        if matched:
            return matched
    return [cmd for cmd in commands
            if VERIFY_COMMAND_RE.search(str(cmd.get("command") or ""))]


def verification_claim_problems(text: str, facts: dict) -> list[str]:
    """说某侧"一次通过"时，那一侧轨迹里第一次跑这条验证必须是成功的。

    2026-09-21 实测：理由写"B 的 test-mock.js 一次通过"，可轨迹里第一次是
    Exit code 1，返工过才跑通，平台按 G6 打回。这里提前拦下来。
    """
    problems: list[str] = []
    if not facts:
        return problems
    for clause, sides in _attributed_clauses(text):
        if not FIRST_TRY_CLAIMS.search(clause) or not sides:
            continue
        names = {Path(path).name for path in FILE_EVIDENCE_RE.findall(clause)}
        for side in sorted(sides):
            matched = _verification_commands(facts, side, names)
            if not matched:
                problems.append(
                    f"说 {side} 一次通过，但 {side} 的轨迹里找不到对应的验证命令，"
                    "先把这句话改回能核对的写法"
                )
                continue
            first = matched[0]
            failed = bool(first.get("is_error")) or first.get("exit_code") not in (0, None)
            if not failed:
                continue
            first_ok = next((index for index, cmd in enumerate(matched, start=1)
                             if not cmd.get("is_error") and cmd.get("exit_code") in (0, None)), None)
            detail = "后来重新跑通" if first_ok else "后面也没见跑通"
            problems.append(
                f"说 {side} 一次通过，但 {side} 轨迹里第一次跑这条验证就报错退出"
                f"（{detail}），按轨迹改成先失败后修正的写法"
            )
    return problems


def verification_digest(facts: dict, side: str) -> dict:
    """brief 用：这一侧验证命令的首次结果是失败还是成功，写理由时照它写行为，不写次数。"""
    commands = _verification_commands(facts, side, set())
    rows = [{"命令": str(cmd.get("command") or "")[:120],
             "退出码": cmd.get("exit_code"),
             "报错退出": bool(cmd.get("is_error"))}
            for cmd in commands]
    failed_first = bool(commands) and (bool(commands[0].get("is_error"))
                                       or commands[0].get("exit_code") not in (0, None))
    return {
        "命令": rows[:8],
        "第一次就失败": failed_first,
        "写法": ("第一次就报错退出过，不许写一次通过；写成先失败、后来重新跑通，别写第几次才通过"
                 if failed_first else "第一次就是成功的"),
    }


def _as_int(text: str) -> int | None:
    text = str(text)
    if text.isdigit():
        return int(text)
    if not text or any(char not in CN_NUMBERS for char in text):
        return None
    if "十" in text:
        head, _, tail = text.partition("十")
        tens = CN_NUMBERS[head] if head else 1
        ones = CN_NUMBERS[tail] if tail else 0
        return tens * 10 + ones
    return CN_NUMBERS[text]


def numeric_claims(text: str, facts: dict) -> tuple[list[str], list[dict]]:
    """核对文案里的文件数、用例数：能对上就给出处，对不上就拦下来。"""
    problems: list[str] = []
    evidence: list[dict] = []
    scale_markers = ("改动", "集中", "涉及", "一共", "新增", "修改", "动了", "覆盖", "改了")
    relative_words = ("多", "比", "超", "同", "仅")
    for clause, sides in _attributed_clauses(text):
        if not sides:
            continue
        for regex, noun, source_key in ((FILE_COUNT_RE, "文件", "file_count"),
                                        (CASE_COUNT_RE, "用例", "test_case_count")):
            for match in regex.finditer(clause):
                head = clause[max(0, match.start() - 6):match.start()]
                if source_key == "file_count":
                    # 「都落在同一个文件里」「比 A 多了两个文件」不是改动规模的计数
                    if not any(marker in clause for marker in scale_markers):
                        continue
                    if any(word in head for word in relative_words):
                        continue
                claimed = _as_int(match.group(1))
                if claimed is None:
                    continue
                for side in sorted(sides):
                    actual = ((facts.get(side, {}) or {}).get("diff") or {}).get(source_key)
                    source = f"{side}.diff.{source_key}"
                    if actual is None:
                        continue
                    if int(actual) != claimed:
                        problems.append(
                            f"文案里说 {side} 有 {claimed} 个{noun}，"
                            f"但事实卡里 {source} 是 {actual}，对不上"
                        )
                    else:
                        evidence.append({"claim": match.group(0), "side": side,
                                         "source": source, "value": actual})
    return problems, evidence


def baseline_issue(text: str) -> bool:
    """这条理由是不是在拿初始环境问题当差异写。"""
    if dependency_network_problems(text):
        return True
    return bool(baseline_issue_problems(text))


def baseline_issue_problems(text: str) -> list[str]:
    """初始环境问题一条都不许写进理由，命中就整段重写。"""
    if dependency_network_problems(text):
        return ["这条理由在讲跑题时的网络或依赖问题，这类现场记到备注里，"
                "理由只写 A、B 两次模型运行的产物与行为差异"]
    for clause in re.split(r"[。；，,\n]", str(text)):
        cleaned = clause
        for false_friend in BASELINE_FALSE_FRIENDS:
            cleaned = cleaned.replace(false_friend, "")
        hit = [term for term in BASELINE_TERMS if term in cleaned]
        if hit and any(hint in cleaned for hint in BASELINE_PROBLEM_HINTS):
            return [f"这条理由在讲初始环境问题（{'、'.join(hit)}），"
                    "项目原有的缺陷、自带的坏路径与装不上的依赖都不是 A/B 两次运行的差异；"
                    "改成本次改动的差异写，确实只能靠它解释差异就按无效轮重跑"]
    return []


def verdict_phrasing_problems(text: str) -> list[str]:
    """收尾要写谁更好，不许写成「所以这一条给 A」这种分配口径。"""
    found = VERDICT_ASSIGN_RE.search(str(text))
    if not found:
        return []
    hit = found.group(0).strip().strip("。；，,：: ")
    return [f"出现把结论判给某一侧的说法（{hit}），"
            "收尾直接写比较结果，例如「整体上 A 更好」「三个方面 A 都更好」"]


def opening_problems(text: str) -> list[str]:
    """开头不许用这条、这道题这类指代起手。"""
    body = OPENING_VERDICT_RE.sub("", str(text), count=1)
    found = OPENING_BAN_RE.search(body)
    if not found:
        return []
    return [f"开头用了指代题目的词（{found.group(0).strip()}），"
            "直接从两边产物的差异写起，不要用这条、这道题、该题开头"]


def freshness_problem(parent: Path, folder: str, facts: dict) -> list[str]:
    """事实卡必须和当前证据对得上，否则先重跑 gsb_facts.py 再写理由。"""
    if not facts:
        return [f"{folder} 还没有事实卡，先跑 gsb_facts.py --execute"]
    expected = facts.get("evidence_fingerprint")
    if not expected:
        return [f"{folder} 的事实卡是旧版，没有证据指纹，先重跑 gsb_facts.py --execute"]
    task = {"编号": facts.get("编号"), "子文件夹名称": folder, "任务类型": facts.get("任务类型", ""),
            "提示词": facts.get("prompt", "")}
    actual = FACTS_MODULE.evidence_fingerprint(parent, task)
    if actual != expected:
        return [f"{folder} 的事实卡已过期（证据在写卡之后变过），先重跑 gsb_facts.py --execute，"
                "理由和结果表都要按新证据重新核对"]
    return []


class _FactsModule:
    """延迟导入 gsb_facts，避免与 gsb_result 形成环形导入。"""

    def __getattr__(self, item):
        import gsb_facts

        return getattr(gsb_facts, item)


FACTS_MODULE = _FactsModule()


def check_one(text: str, verdict: str) -> list[str]:
    problems: list[str] = []
    if verdict not in VERDICTS:
        problems.append(f"结论取值不合法: {verdict or '(空)'}")
    han = han_count(text)
    if han < MIN_HAN:
        problems.append(f"只有 {han} 个汉字，少于 {MIN_HAN}")
    if han > MAX_HAN:
        problems.append(f"有 {han} 个汉字，超过 {MAX_HAN}")
    problems.extend(forbidden_style_problems(text))
    problems.extend(tone_problems(text))
    problems.extend(baseline_issue_problems(text))
    problems.extend(verdict_phrasing_problems(text))
    problems.extend(opening_problems(text))
    problems.extend(template_phrase_problems(text))
    for pattern, message in NARRATION_PATTERNS:
        found = pattern.search(text)
        if found:
            problems.append(f"{message}（命中 {found.group(0)}）")
    if not any(pattern.search(text) for pattern in EVIDENCE_PATTERNS):
        problems.append("没有任何具体文件名、命令或报错原文")
    if verdict == "Same" and han < SAME_MIN_HAN:
        problems.append("Same 的说明太短，要写清等价点与相互抵消的优劣")
    if verdict == "Same":
        # Same 只做兜底：先按需求覆盖、可运行性、改动质量、过程四个角度找差异，
        # 找不到才判 Same，并且要把"为什么分不出高下"落到具体对象上。
        objects = anchor_evidence_tokens(text) + evidence_objects(text)
        if len(set(objects)) < SAME_MIN_EVIDENCE:
            problems.append(
                f"Same 至少要点到 {SAME_MIN_EVIDENCE} 处具体对象（文件名、命令、报错或界面元素），"
                "先说清两边各自做到什么，再说明为什么分不出高下")
        if not any(marker in text for marker in SAME_TIE_MARKERS):
            problems.append(
                "Same 的收尾要写明为什么两边分不出高下（例如两边差不多、各有取舍相互抵消）")
    if "A" not in text or "B" not in text:
        problems.append("没有分别写 A 与 B")
    return problems


def evidence_objects(text: str) -> list[str]:
    """理由里点到的界面元素与英文报错原文也算具体对象。

    引号里的界面文案（按钮、栏目标题一类）与常见界面名词都算，这样纯前端题
    在没有新文件名时也能满足"点到具体对象"。
    """
    tokens: list[str] = []
    for pattern in EVIDENCE_PATTERNS[2:]:
        tokens.extend(match.group(0) for match in pattern.finditer(text))
    tokens.extend(re.findall(r"[「“\"]([^」”\"]{2,20})[」”\"]", text))
    tokens.extend(re.findall(
        r"(按钮|图标|弹层|弹窗|输入框|卡片|面板|标签|表单项|提示条|提醒|入口|页脚|页头|铃铛|时间轴)", text))
    return tokens


# ---------------------------------------------------------------- Same 的四角度留痕与独立复核

def same_check_problems(parent: Path, folder: str, reason: dict) -> list[str]:
    """Same 必须带四角度核查：需求覆盖 / 可运行性 / 改动质量 / 过程。

    每一项要写清"查了什么、看到什么、为什么不算差异"，所以设了字数下限；
    另外至少两项要能对上声明的锚点里的具体对象，避免空对空。
    """
    if str(reason.get("结论", "")) != "Same":
        return []
    block = reason.get(SAME_CHECK_KEY)
    if not isinstance(block, dict):
        return [f"Same 需要 {SAME_CHECK_KEY}：按 {'、'.join(SAME_CHECK_ANGLES)} 四个角度"
                "逐项写清查了什么、为什么不算差异；用 gsb_reason.py same-check 可生成骨架"]
    problems: list[str] = []
    anchors = load_anchors(parent, folder)
    declared = reason.get("依据")
    blob = anchor_blob(anchors, [str(x).strip() for x in (declared or [])]) if anchors else ""
    total = 0
    anchored = 0
    for angle in SAME_CHECK_ANGLES:
        text = str(block.get(angle, "") or "").strip()
        if not text:
            problems.append(f"{SAME_CHECK_KEY} 缺 {angle}")
            continue
        han = han_count(text)
        total += han
        if han < SAME_CHECK_MIN_HAN:
            problems.append(f"{SAME_CHECK_KEY} 的 {angle} 只有 {han} 个汉字，"
                            f"至少 {SAME_CHECK_MIN_HAN} 个，要写清查了什么、为什么不算差异")
        if blob:
            tokens = anchor_evidence_tokens(text) + evidence_objects(text)
            if any(token_in_anchors(token, blob) for token in tokens):
                anchored += 1
    if total and total < SAME_CHECK_TOTAL_HAN:
        problems.append(f"{SAME_CHECK_KEY} 四项合计只有 {total} 个汉字，"
                        f"至少 {SAME_CHECK_TOTAL_HAN} 个")
    if blob and anchored < SAME_CHECK_MIN_ANCHORED:
        problems.append(f"{SAME_CHECK_KEY} 里至少 {SAME_CHECK_MIN_ANCHORED} 项要落到具体对象"
                        "（文件名、命令或界面元素），只写看过没问题这种话不算")
    return problems


def adversarial_path(parent: Path, folder: str) -> Path:
    return verify_dir(parent, folder) / ADVERSARIAL_NAME


def approval_path(parent: Path) -> Path:
    return Path(parent) / "runs" / SAME_APPROVAL_NAME


def load_approvals(parent: Path) -> dict:
    return C.read_json(approval_path(parent), {}) or {}


def adversarial_problems(parent: Path, folder: str) -> list[str]:
    """Same 必须过独立复核：由另一个会话带着锚点专门去找差异，找不到才算等价。"""
    approved = load_approvals(parent)
    if folder in (approved.get("folders") or []):
        return []
    record = C.read_json(adversarial_path(parent, folder), {}) or {}
    if not record:
        return [f"Same 还没有独立复核：跑 python3 scripts/gsb_reason.py adversarial "
                f"--parent <父目录> --range <编号> --execute（产物 {ADVERSARIAL_NAME}）"]
    verdict = str(record.get("判定", "")).strip()
    if verdict == "确实等价":
        return []
    if verdict in ("确有差异: A 更好", "确有差异: B 更好"):
        side = verdict.split(":")[-1].strip()
        detail = str(record.get("说明", ""))[:120]
        return [f"独立复核认为两边有可证差异（{side}）：{detail}；"
                "要么改判并重写理由，要么在 same-approved.json 里给出人工确认理由"]
    return [f"独立复核没有给出可用判定（{verdict or '空'}）：{str(record.get('说明', ''))[:120]}；"
            "网关不可用时按人工确认处理，先补一次复核或走 confirm-same"]


def row_problems(parent: Path, folder: str, reason: dict, facts: dict) -> tuple[list[str], list[dict]]:
    """一条记录的全部闸门：风格 + 事实卡新鲜度 + 与证据核对 + 数字出处。"""
    text = str(reason.get("理由", ""))
    verdict = str(reason.get("结论", ""))
    problems = check_one(text, verdict)
    if verdict == "Same":
        problems.extend(same_check_problems(parent, folder, reason))
        problems.extend(adversarial_problems(parent, folder))
    problems.extend(f"备注：{p}" for p in check_note(str(reason.get("备注", ""))))
    evidence: list[dict] = []
    if C.is_frozen(parent, folder):
        # 已提交记录冻结：平台那份证据不能换，这里的风格问题只当提示，不再拦住
        return [], evidence
    problems.extend(process_coverage_problems(text))
    problems.extend(coverage_artifact_problems(parent, folder))
    stale = freshness_problem(parent, folder, facts)
    if stale:
        # 旧版或过期的事实卡没有命令与文件索引，接着核对只会刷出一堆假问题
        problems.extend(stale)
        return problems, evidence
    problems.extend(anchor_problems(parent, folder, text, reason.get("依据")))
    problems.extend(consistency_problems(text, facts))
    problems.extend(process_issue_omission_problems(text, facts))
    problems.extend(build_failure_claim_problems(text, facts))
    problems.extend(_process_event_problems(parent, folder, text, reason))
    numeric_problems, evidence = numeric_claims(text, facts)
    problems.extend(numeric_problems)
    return problems, evidence


def unattributed_claim_warnings(text: str, facts: dict) -> list[str]:
    """归属不到单侧的动作与文件断言：提示写手补侧别，不直接判不合格。"""
    out: list[str] = []
    for clause, sides in _attributed_clauses(text):
        if sides:
            continue
        for pattern, label, _ in ACTION_CLAIMS:
            if pattern.search(clause):
                out.append(f"这句说跑过 {label}，但看不出是哪一侧跑的，写清侧别再核对")
        for path in FILE_EVIDENCE_RE.findall(clause):
            out.append(f"这句提到 {path}，但看不出是哪一侧动的，写清侧别再核对")
    return out


def process_material(facts: dict, side: str) -> list[dict]:
    """这一侧轨迹里真发生过、值得写进过程段的事（没有就返回空）。"""
    if not facts:
        return []
    out: list[dict] = []
    summary = (facts.get(side, {}) or {}).get("trace_summary") or {}
    digest = verification_digest(facts, side)
    if digest.get("第一次就失败"):
        first = (digest.get("命令") or [{}])[0]
        out.append({
            "类": "验证第一次没跑通",
            "细节": f"{str(first.get('命令') or '验证命令')[:80]} 第一次报错退出，"
                    "后来重新跑才通过",
        })
    failures = summary.get("failures") or []
    if failures:
        head = str((failures[0] or {}).get("error") or "").strip().splitlines()
        out.append({"类": "工具调用报错",
                    "细节": f"有一次动作报错：{head[0][:80] if head else ''}"})
    repeated: dict[str, int] = {}
    for item in summary.get("edits") or []:
        path = str((item or {}).get("path") or "")
        if path:
            repeated[path] = repeated.get(path, 0) + 1
    hot = sorted(((path, count) for path, count in repeated.items() if count >= 3),
                 key=lambda pair: -pair[1])[:2]
    for path, _count in hot:
        out.append({"类": "反复改同一处",
                    "细节": f"{path.rsplit('/', 1)[-1]} 被反复修改，后来才收敛"})
    noise = summary.get("env_noise") or {}
    if noise.get("heavy"):
        out.append({"类": "环境噪声", "细节": "动手前反复撞到网络或依赖报错"})
    return out


def row_warnings(parent: Path, folder: str, reason: dict, facts: dict) -> list[str]:
    """提示级问题：不拦，但打印出来让人核。"""
    text = str(reason.get("理由", ""))
    if C.is_frozen(parent, folder):
        # 冻结记录：风格问题也只提示
        style = check_one(text, str(reason.get("结论", "")))
        style.extend(f"备注：{p}" for p in check_note(str(reason.get("备注", ""))))
        style.extend(file_edit_problems(parent, folder, text))
        return [f"已提交冻结，只提示：{item}" for item in style]
    out = dependency_network_soft(text)
    # 平台 G6/G13 的核法：理由点到的文件得在这一侧的编辑事件里（只在 Bash 命令里出现不算）。
    # 平台是模型判的，同类写法有的过、有的被打回，所以本地只提示、不拦。
    out.extend(file_edit_problems(parent, folder, text))
    if facts and not freshness_problem(parent, folder, facts):
        out.extend(unattributed_claim_warnings(text, facts))
        for side in C.SIDES:
            digest = verification_digest(facts, side)
            if digest.get("第一次就失败"):
                out.append(f"{side} 的验证命令第一次没跑通（{digest.get('写法')}），"
                           "核对一下理由里这句是不是写成了通过")
    return out


def baseline_issue_batch_problems(items: list[dict]) -> list[str]:
    """理由里一条都不许围绕初始环境问题，命中就重写或按无效轮重跑。"""
    problems = []
    for item in items:
        if not baseline_issue(item["理由"]):
            continue
        group = str(item.get("group", ""))
        label = f"{group} " if group else ""
        problems.append(
            f"{label}{item['folder']} 这条理由在讲初始环境问题，"
            "项目原有的缺陷、自带的坏路径与装不上的依赖一条都不许写进理由；"
            "改成本次改动的差异，只能靠它解释差异的按无效轮重跑"
        )
    return problems


def scan_reason_status(parent: Path, tasks: list[dict]) -> dict:
    """按三类扫一遍文案状态：缺理由 / 事实卡过期 / 被闸门拦下。"""
    frozen = C.submitted_status(parent)
    missing: list[dict] = []
    stale: list[dict] = []
    blocked: list[dict] = []
    for task in tasks:
        if C.is_skipped(task):
            continue
        folder = task["子文件夹名称"]
        item = {"编号": task["编号"], "folder": folder}
        if folder in frozen:
            continue
        reason = load_reason(parent, folder)
        text = str(reason.get("理由", ""))
        if not text.strip():
            missing.append(item)
            continue
        facts = C.read_json(C.task_paths(parent, folder)["verify"] / "round-1.facts.json", {}) or {}
        problems, _ = row_problems(parent, folder, reason, facts)
        stale_hits = [p for p in problems if "事实卡" in p]
        if stale_hits:
            stale.append({**item, "原因": stale_hits[0]})
        others = [p for p in problems if "事实卡" not in p]
        if others:
            blocked.append({**item, "problems": others})
    return {"missing": missing, "stale": stale, "blocked": blocked,
            "pending": missing + stale + blocked}


def write_reason_todo(parent: Path, tasks: list[dict] | None = None) -> dict:
    payload = scan_reason_status(parent, tasks or C.select_tasks(parent, None))
    payload["updated_at"] = C.now_iso()
    C.write_json(Path(parent) / "runs" / "reason-todo.json", payload)
    return payload


def cross_record_problems(items: list[dict]) -> list[str]:
    problems: list[str] = []
    heads: dict[str, list[str]] = {}
    for item in items:
        text = item["理由"].strip()
        heads.setdefault(text[:6], []).append(item["folder"])
    for head, folders in heads.items():
        if len(folders) > 1 and len(folders) / max(1, len(items)) > 0.2:
            problems.append(f"句首前 6 字雷同: {head!r} 出现在 {folders}")
    lengths = [han_count(item["理由"]) for item in items]
    if len(lengths) >= 2 and max(lengths) - min(lengths) < 60:
        problems.append(f"整批长度差只有 {max(lengths) - min(lengths)} 字，至少要有 60 字差")
    problems.extend(same_ratio_problems(items))
    seen: dict[str, str] = {}
    for item in items:
        for sentence in re.split(r"[。；\n]", item["理由"]):
            sentence = sentence.strip()
            if len(sentence) < 12:
                continue
            if sentence in seen and seen[sentence] != item["folder"]:
                problems.append(f"整句在两条记录里重复: {sentence[:30]}")
            seen[sentence] = item["folder"]
    # 2026-09-23：批量写理由最容易滑向"同一句式换文件名"。逐句做骨架归一化
    # （文件名/命令/数字抹成占位符）后比对，同一骨架在两条以上出现就点出来。
    skeletons: dict[str, list[str]] = {}
    for item in items:
        for sentence in re.split(r"[。；\n]", item["理由"]):
            sentence = sentence.strip()
            if not sentence or not _process_claim_sentences(sentence):
                continue
            skeleton = process_skeleton(sentence)
            if len(skeleton) < 12:
                continue
            skeletons.setdefault(skeleton, []).append(item["folder"])
    for skeleton, folders in skeletons.items():
        if len(folders) > 1:
            problems.append("过程句骨架雷同（换汤不换药，只是换了文件名）: "
                            f"{folders} 都用了「{skeleton[:60]}」")
    # 平台 G10 实测会在整体相似度约 10% 时按公共长片段打回。
    # 本地提前按同一口径两两比对，公共块还要有足够中文，避免误伤文件名和命令。
    for index, left in enumerate(items):
        for right in items[index + 1:]:
            a, b = str(left["理由"]), str(right["理由"])
            match = SequenceMatcher(None, a, b).find_longest_match()
            block = a[match.a:match.a + match.size]
            block_han = han_count(block)
            ratio = SequenceMatcher(None, a, b).ratio()
            if match.size >= CROSS_RECORD_BLOCK and block_han >= CROSS_RECORD_BLOCK_HAN:
                problems.append(
                    f"跨记录公共长片段（{match.size} 字，整体相似度 {ratio:.0%}）："
                    f"{left['folder']} 与 {right['folder']} 都用了「{block[:36]}」"
                )
            elif ratio >= CROSS_RECORD_RATIO and block_han >= CROSS_RECORD_BLOCK_HAN:
                problems.append(
                    f"跨记录相似度达到 {ratio:.0%}（公共块「{block[:24]}」）："
                    f"{left['folder']} 与 {right['folder']} 要各自重写"
                )
    return problems


def same_ratio_problems(items: list[dict]) -> list[str]:
    """Same 只做兜底：整批 Same 太多，多半是没按四个角度去找差异。

    超过一半直接拦下，超过三成给提示（提示走 batch_warnings）。
    """
    if len(items) < 6:
        return []
    same = [item["folder"] for item in items if item.get("verdict") == "Same"]
    ratio = len(same) / len(items)
    if ratio > SAME_RATIO_PROBLEM:
        return [f"整批 Same 占 {len(same)}/{len(items)}（{ratio:.0%}），超过一半；"
                "Same 只做兜底，逐条按需求覆盖、可运行性、改动质量、过程四个角度复核，"
                f"有可证差异就改判：{same}"]
    return []


def same_ratio_warnings(items: list[dict]) -> list[str]:
    if len(items) < 6:
        return []
    same = [item["folder"] for item in items if item.get("verdict") == "Same"]
    ratio = len(same) / len(items)
    if SAME_RATIO_WARNING < ratio <= SAME_RATIO_PROBLEM:
        return [f"整批 Same 占 {len(same)}/{len(items)}（{ratio:.0%}），偏高；"
                f"再按四个角度复核这几条：{same}"]
    return []


def cmd_check(args) -> None:
    parent = Path(args.parent).expanduser().resolve()
    tasks = C.select_tasks(parent, C.parse_range(args.range) if args.range else None)
    frozen = C.submitted_status(parent)
    items, report = [], []
    for task in tasks:
        if C.is_skipped(task):
            continue
        folder = task["子文件夹名称"]
        reason = load_reason(parent, folder)
        text = str(reason.get("理由", ""))
        verdict = str(reason.get("结论", ""))
        if not text:
            report.append({"folder": folder, "problems": ["还没有写理由（缺 verify/round-1.reason.json）"]})
            continue
        facts = C.read_json(C.task_paths(parent, folder)["verify"] / "round-1.facts.json", {}) or {}
        problems, evidence = row_problems(parent, folder, reason, facts)
        if folder not in frozen:
            # 逐句复核是独立一层：抓第一人称、核对动作与素材外的对象
            problems.extend(review_problems(parent, folder))
        entry = {"folder": folder, "han": han_count(text), "verdict": verdict, "problems": problems}
        if evidence:
            entry["数字出处"] = evidence
        soft = row_warnings(parent, folder, reason, facts)
        if soft:
            entry["warnings"] = soft
        if folder in frozen:
            entry["frozen"] = frozen[folder]
            entry["note"] = "已提交记录冻结：只查风格，不再要求重跑事实卡；要改先清掉提交状态"
        report.append(entry)
        if folder not in frozen:
            # 冻结记录不进批级查重与初始环境配额
            items.append({"folder": folder, "理由": text, "verdict": verdict,
                          "group": C.project_group(parent)})
    batch = cross_record_problems(items) if len(items) >= 2 else []
    batch.extend(baseline_issue_batch_problems(items))
    batch_warnings = same_ratio_warnings(items)
    C.print_json({"parent": str(parent), "rows": report, "batch_problems": batch,
                  "batch_warnings": batch_warnings,
                  "warnings": [{"folder": r["folder"], "warnings": r["warnings"]}
                               for r in report if r.get("warnings")],
                  "ok": not any(r["problems"] for r in report) and not batch})


def cmd_todo(args) -> None:
    parent = Path(args.parent).expanduser().resolve()
    tasks = C.select_tasks(parent, C.parse_range(args.range) if args.range else None)
    payload = scan_reason_status(parent, tasks)
    if args.execute:
        payload = write_reason_todo(parent, tasks)
    C.print_json({"parent": str(parent), "execute": bool(args.execute),
                  "missing": [item["folder"] for item in payload["missing"]],
                  "stale": [item["folder"] for item in payload["stale"]],
                  "blocked": [item["folder"] for item in payload["blocked"]]})


def append_reviewed(parent: Path, numbers: list[int]) -> dict:
    """复核通过的记录立刻写进结果表：验收完一条就写一条，不等整批跑完。

    延迟导入 gsb_result：它反过来 import 本模块，模块级导入会成环。
    """
    if not numbers:
        return {"appended": [], "skipped": []}
    try:
        import gsb_result as RES

        return RES.append_ready(parent, numbers, execute=True)
    except Exception as exc:  # noqa: BLE001 - 落表失败不能把复核结果也丢回去
        return {"appended": [], "skipped": [], "error": str(exc)[:200]}


def cmd_review(args) -> None:
    parent = Path(args.parent).expanduser().resolve()
    tasks = C.select_tasks(parent, C.parse_range(args.range) if args.range else None)
    results = []
    for task in tasks:
        if C.is_skipped(task):
            continue
        folder = task["子文件夹名称"]
        record = review_record(parent, folder, use_llm=args.llm,
                               key_file=args.key_file or None)
        if args.execute:
            C.write_json(review_path(parent, folder), record)
        results.append({
            "编号": task["编号"],
            "folder": folder,
            "模式": record["模式"],
            "句数": len(record["句子"]),
            "可疑句数": record["可疑句数"],
            "可疑句": [f"{row['序']}. {row['句'][:50]} -> {row['原因'][:90]}"
                     for row in record["句子"] if row["判定"] != "通过"][:8],
            "提示": [f"{row['句'][:50]} -> {row['原因'][:90]}"
                    for row in record["句子"] if row["判定"] == "提示"][:4],
            "模型复核备注": record["模型复核备注"],
        })
    clean = [row["编号"] for row in results if not row["可疑句数"]]
    landed = {"appended": [], "skipped": []}
    if args.execute and clean and not getattr(args, "no_append", False):
        # 怎么算"验收完"就到这里为止：复核没可疑句 + 逐条闸门过 = 立刻进表
        landed = append_reviewed(parent, clean)
    C.print_json({"parent": str(parent), "execute": bool(args.execute), "rows": results,
                  "ok": all(not row["可疑句数"] for row in results),
                  "复核通过": clean, "已写表": landed.get("appended", []),
                  "写表跳过": landed.get("skipped", []),
                  "写表错误": landed.get("error", "")})


def cmd_same_check(args) -> None:
    """给 Same 记录补四角度核查骨架；已有内容不动，只补缺的键。"""
    parent = Path(args.parent).expanduser().resolve()
    tasks = C.select_tasks(parent, C.parse_range(args.range) if args.range else None)
    rows = []
    for task in tasks:
        if C.is_skipped(task):
            continue
        folder = task["子文件夹名称"]
        reason = load_reason(parent, folder)
        if str(reason.get("结论", "")) != "Same":
            continue
        block = reason.get(SAME_CHECK_KEY)
        created = not isinstance(block, dict)
        if created:
            block = {angle: "" for angle in SAME_CHECK_ANGLES}
            reason[SAME_CHECK_KEY] = block
        if args.execute and created:
            C.write_json(reason_path(parent, folder), reason)
        rows.append({"编号": task["编号"], "folder": folder, "生成骨架": created,
                     "待填": [a for a in SAME_CHECK_ANGLES if not str(block.get(a, "")).strip()]})
    C.print_json({"parent": str(parent), "execute": bool(args.execute), "rows": rows,
                  "写法": f"照 facts.json 的 anchors 逐项写 {SAME_CHECK_KEY}："
                          f"每项 ≥{SAME_CHECK_MIN_HAN} 个汉字、合计 ≥{SAME_CHECK_TOTAL_HAN} 个，"
                          f"至少 {SAME_CHECK_MIN_ANCHORED} 项要落到具体对象"})


# 网关的 CDN 对长提示会在 90 秒左右掐断（2026-09-20 实测 504），所以这条独立复核
# 走"短简报 + 小 token 预算 + 明确要求不要展开分析"：提示变长或让它逐角度分析都会超时。
ADVERSARIAL_PROMPT = """这条 pair-wise 对比已经判成 Same。只看下面素材，直接判断有没有可证的差异（哪一侧更好），没有就判等价，不要展开分析。

素材：
{anchors}

题面摘要：{prompt}

已写理由：{reason}

只回一行 JSON，键用双引号，花括号只写一层：{"判定":"确有差异: A 更好|确有差异: B 更好|确实等价","说明":"不超过 40 字"}
"""


def run_adversarial(parent: Path, folder: str, *, key_file=None) -> dict:
    facts = C.read_json(verify_dir(parent, folder) / FACTS_NAME, {}) or {}
    reason = load_reason(parent, folder)
    anchors = facts.get("anchors") or {}
    note = "\n".join(f"{key}: {str((value or {}).get('text', ''))[:800]}"
                     for key, value in anchors.items()) or "（没有锚点，说明事实卡没生成）"

    def build(note_text: str, limit: int, reason_limit: int, prompt_limit: int) -> str:
        return (ADVERSARIAL_PROMPT
                .replace("{anchors}", note_text[:limit])
                .replace("{prompt}", str(facts.get("prompt", ""))[:prompt_limit])
                .replace("{reason}", str(reason.get("理由", ""))[:reason_limit]))

    started = time.time()
    result = C.call_model(build(note, 1500, 600, 300), key_file=key_file or None, max_tokens=150)
    seconds = round(time.time() - started, 1)
    if not result.get("ok"):
        # 还是超时就再砍一半素材重试一次，仍失败按不可用处理（转人工确认，不静默放过）
        trimmed = "\n".join(line[:200] for line in note.splitlines())
        started = time.time()
        result = C.call_model(build(trimmed, 600, 300, 150), key_file=key_file or None, max_tokens=100)
        seconds = round(seconds + time.time() - started, 1)
    record: dict = {"folder": folder, "编号": facts.get("编号"), "时间": C.now_iso(),
                    "素材锚点": sorted(anchors), "耗时秒": seconds}
    if not result.get("ok"):
        record.update({"判定": "模型复核不可用", "依据": [],
                       "说明": f"{result.get('reason')} {str(result.get('detail', ''))[:200]}".strip()})
        return record
    raw = str(result.get("text") or "")
    parsed = _parse_first_json(raw)
    if parsed is None:
        record.update({"判定": "模型复核不可用", "依据": [],
                       "说明": f"解析失败；原文 {raw[:180]}"})
    else:
        record.update({"判定": str(parsed.get("判定", "")).strip(),
                       "依据": [str(x) for x in (parsed.get("依据") or [])],
                       "说明": str(parsed.get("说明", "")).strip()[:600]})
    return record


def _parse_first_json(raw: str) -> dict | None:
    """从模型输出里抠出第一个 JSON 对象。

    2026-09-20 实测：提示里的花括号示例如果写成两层，模型会照抄成 {{"判定":...}}，
    这里顺带容忍一层多余花括号与前后多余文字，不因为这种格式毛刺把复核判成不可用。
    """
    parsed = _parse_json_object(raw)
    return parsed if parsed and parsed.get("判定") else None


def _parse_json_object(raw: str) -> dict | None:
    """从模型输出里抠出第一个 JSON 对象，不挑字段。"""
    candidates: list[str] = []
    start, end = raw.find("{"), raw.rfind("}")
    if start >= 0 and end > start:
        candidates.append(raw[start:end + 1])
        candidates.append(raw[start:end + 1].replace("{{", "{").replace("}}", "}"))
    for text in candidates:
        try:
            parsed = json.loads(text)
        except Exception:  # noqa: BLE001 - 换下一种写法再试
            continue
        if isinstance(parsed, dict):
            return parsed
    return None


COVERAGE_NAME = "round-1.reason-coverage.json"
# 平台那条「过程与产物未同时覆盖」判的是 WHEN / WHAT / IMPACT 三个槽位 + 过程/产物覆盖，
# 本地按同一形状留一份档；A / B 两套槽位都齐，deterministic check 才放行。
COVERAGE_PROMPT = """你在给一条 GSB 对比理由做覆盖度留档，口径与平台质检的「过程与产物未同时覆盖」一致。

先分别给 A、B 两个侧按三个槽位抽取，抽不到就留空字符串，不要编：
- WHEN：触发点或场景（哪一步、什么情况下）
- WHAT：模型或代码做了什么
- IMPACT：这么做的后果（用户或系统会怎样）

再判四个布尔项：a_side / b_side 是否分别写到了两次运行各自的表现；
process 是否写到了过程层面的具体描述（不只是列出改了哪些文件、补了几份测试）；
artifact 是否写到了产物层面的具体内容。

只输出 JSON，不要解释：
{"coverage":{"a_side":true,"b_side":true,"process":true,"artifact":true,"analysis":"一句话"},
 "extract":{"A":{"WHEN":"","WHAT":"","IMPACT":""},
            "B":{"WHEN":"","WHAT":"","IMPACT":""}}}

理由：
"""


def coverage_path(parent: Path, folder: str) -> Path:
    return C.task_paths(parent, folder)["verify"] / COVERAGE_NAME


def run_coverage(parent: Path, folder: str, *, key_file=None) -> dict:
    """按平台口径分别抽 A / B 的过程覆盖度，并把缺口写进提示。"""
    reason = load_reason(parent, folder)
    text = str(reason.get("理由", ""))
    record: dict = {"folder": folder, "编号": load_facts(parent, folder).get("编号"),
                    "时间": C.now_iso(), "理由字数": len(text), "提示": []}
    if not text.strip():
        record["判定"] = "还没写理由"
        return record
    result = C.call_model(COVERAGE_PROMPT + text, key_file=key_file or None, max_tokens=700)
    if not result.get("ok"):
        record["判定"] = "模型不可用"
        record["说明"] = f"{result.get('reason')} {str(result.get('detail', ''))[:160]}".strip()
        record["提示"] = ["模型不可用，这条自查跳过；覆盖度是模型判断，平台那边同一条文案会翻转，"
                          "先照常提交；被这条打回时先按 references/solo-qa-gsb-submit-api.md "
                          "重提一次，仍打回就跑 brief/digest/bind-process 补真实过程后改写"]
        return record
    raw = str(result.get("text") or "")
    parsed = _parse_json_object(raw)
    if parsed is None:
        record["判定"] = "模型不可用"
        record["说明"] = f"解析失败；原文 {raw[:180]}"
        return record
    coverage = parsed.get("coverage") if isinstance(parsed.get("coverage"), dict) else {}
    extract = parsed.get("extract") if isinstance(parsed.get("extract"), dict) else {}
    record.update({"判定": "已留档", "coverage": coverage, "extract": extract})
    if coverage.get("process") is False:
        record["提示"].append("覆盖度模型认为没写到过程层面；这一条就是平台「过程与产物未同时覆盖」"
                              "的口径，按 brief 的「过程素材」补一句当时撞了什么、后来怎么过")
    for side in C.SIDES:
        slots = extract.get(side) if isinstance(extract.get(side), dict) else {}
        missing = [name for name in ("WHEN", "WHAT", "IMPACT")
                   if not str(slots.get(name) or "").strip()]
        if missing:
            record["提示"].append(
                f"{side} 侧没抽出 {'/'.join(missing)}，平台上会被「缺少核心要素」打回；"
                "从 brief 的过程素材里补真实事件")
    return record


def cmd_coverage(args) -> None:
    """照平台口径自查一次覆盖度：写进 verify/round-1.reason-coverage.json。"""
    parent = Path(args.parent).expanduser().resolve()
    tasks = C.select_tasks(parent, C.parse_range(args.range) if args.range else None)
    rows = []
    for task in tasks:
        if C.is_skipped(task):
            continue
        folder = task["子文件夹名称"]
        record = run_coverage(parent, folder, key_file=args.key_file or None)
        if args.execute:
            C.write_json(coverage_path(parent, folder), record)
        extract = record.get("extract") or {}
        a_impact = str(((extract.get("A") or {}) if isinstance(extract.get("A"), dict)
                        else {}).get("IMPACT") or "")
        rows.append({"编号": task["编号"], "folder": folder, "判定": record.get("判定"),
                     "过程": (record.get("coverage") or {}).get("process"),
                     "A-IMPACT": a_impact[:60],
                     "提示": record.get("提示") or []})
    clean = [row for row in rows if not row.get("提示")]
    C.print_json({"parent": str(parent), "execute": bool(args.execute), "rows": rows,
                  "ok": len(clean) == len(rows),
                  "说明": "A / B 各自的 WHEN / WHAT / IMPACT 与过程覆盖都会留档；"
                          "留档存在时，check 会按同一份缺口硬拦"})


def cmd_adversarial(args) -> None:
    """每条 Same 都要过一遍独立复核：另一个会话带着锚点专门找差异。"""
    parent = Path(args.parent).expanduser().resolve()
    tasks = C.select_tasks(parent, C.parse_range(args.range) if args.range else None)
    rows = []
    for task in tasks:
        if C.is_skipped(task):
            continue
        folder = task["子文件夹名称"]
        reason = load_reason(parent, folder)
        if str(reason.get("结论", "")) != "Same":
            continue
        record = run_adversarial(parent, folder, key_file=args.key_file or None)
        if args.execute:
            C.write_json(adversarial_path(parent, folder), record)
        rows.append({"编号": task["编号"], "folder": folder,
                     "判定": record.get("判定"), "说明": str(record.get("说明", ""))[:160]})
    C.print_json({"parent": str(parent), "execute": bool(args.execute), "rows": rows,
                  "ok": all(r["判定"] == "确实等价" for r in rows) if rows else True,
                  "提示": "判定为确有差异的要么改判重写理由，要么用 confirm-same 留人工确认"})


def cmd_confirm_same(args) -> None:
    """独立复核给不出结论（或与人工判断不一致）时，由人把 Same 放行并留痕。"""
    parent = Path(args.parent).expanduser().resolve()
    tasks = C.select_tasks(parent, C.parse_range(args.range) if args.range else None)
    folders: list[str] = []
    for task in tasks:
        if C.is_skipped(task):
            continue
        folder = task["子文件夹名称"]
        if str(load_reason(parent, folder).get("结论", "")) == "Same":
            folders.append(folder)
    payload = load_approvals(parent)
    merged = sorted(set(payload.get("folders") or []) | set(folders))
    payload.update({"folders": merged, "note": args.note or payload.get("note", ""),
                    "updated_at": C.now_iso()})
    if args.execute:
        C.write_json(approval_path(parent), payload)
    C.print_json({"parent": str(parent), "execute": bool(args.execute), "放行": folders,
                  "当前人工确认名单": merged,
                  "提示": "确认理由会写进 runs/same-approved.json；validate 与提交都会认它"})


def cmd_bind_process(args) -> None:
    """把现有过程句绑定到原始轨迹事件ID，供严格模式校验。"""
    parent = Path(args.parent).expanduser().resolve()
    tasks = C.select_tasks(parent, C.parse_range(args.range) if args.range else None)
    rows = []
    for task in tasks:
        if C.is_skipped(task):
            continue
        folder = task["子文件夹名称"]
        reason = load_reason(parent, folder)
        text = str(reason.get("理由") or "")
        claims = _process_claim_sentences(text)
        if not claims:
            # 文案改过之后可能已经没有过程句了，上一轮留下的「过程依据」必须一起清掉：
            # 留着就成了一条对不上任何句子的僵尸绑定，人工核理由时会看到理由里没有的断言。
            if reason.get("过程依据"):
                reason["过程依据"] = []
                reason["schema_version"] = 2
                if args.execute:
                    C.write_json(Path(parent) / folder / "verify" / "round-1.reason.json", reason)
            rows.append({"编号": task["编号"], "folder": folder, "过程句": 0,
                         "绑定事件": 0, "未解决": [],
                         "清理过期绑定": 1 if not args.execute else "已清理"})
            continue
        events = {side: _raw_trace_events(parent, folder, side) for side in C.SIDES}
        bindings = []
        unresolved = []
        for sentence_no, sentence in claims:
            sides = _claim_sides(sentence)
            if not sides:
                unresolved.append({"句": sentence_no, "原因": "没有侧别", "句文": sentence})
                continue
            ids = []
            for side in sorted(sides):
                all_events = events.get(side) or []
                base = _claim_candidates(all_events, sentence)
                chosen: list[dict] = []
                if PROCESS_NEGATIVE_RE.search(sentence):
                    negative = [event for event in base if _event_failed(event)]
                    if not negative:
                        negative = [event for event in all_events
                                    if (_event_matches_claim(event, sentence)
                                        or any(_event_has_path(event, path)
                                               for path in FILE_EVIDENCE_RE.findall(sentence)))
                                    and _event_failed(event)]
                    chosen.extend(negative)
                if PROCESS_POSITIVE_RE.search(sentence):
                    positive = [event for event in base if _event_succeeded(event)]
                    if not positive:
                        positive = [event for event in all_events
                                    if (_event_matches_claim(event, sentence)
                                        or any(_event_has_path(event, path)
                                               for path in FILE_EVIDENCE_RE.findall(sentence)))
                                    and _event_succeeded(event)]
                    chosen.extend(positive)
                candidates = chosen or base
                ids.extend(str(event.get("id") or "") for event in candidates if event.get("id"))
            ids = list(dict.fromkeys(ids))
            if not ids:
                unresolved.append({"句": sentence_no, "原因": "没有匹配事件", "句文": sentence})
                continue
            bindings.append({"句": sentence_no, "侧": sorted(sides), "事件ID": ids,
                             "断言": sentence})
        reason["schema_version"] = 2
        reason["过程依据"] = bindings
        if args.execute:
            C.write_json(Path(parent) / folder / "verify" / "round-1.reason.json", reason)
        rows.append({"编号": task["编号"], "folder": folder, "过程句": len(claims),
                     "绑定事件": len(bindings), "未解决": unresolved})
    C.print_json({"parent": str(parent), "execute": bool(args.execute), "rows": rows,
                  "ok": all(not row["未解决"] for row in rows)})


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="CC GSB 理由")
    sub = parser.add_subparsers(dest="command", required=True)
    brief = sub.add_parser("brief")
    brief.add_argument("--parent", required=True)
    brief.add_argument("--range", default="")
    brief.add_argument("--execute", action="store_true")
    brief.add_argument("--verbose", action="store_true")
    check = sub.add_parser("check")
    check.add_argument("--parent", required=True)
    check.add_argument("--range", default="")
    todo = sub.add_parser("todo")
    todo.add_argument("--parent", required=True)
    todo.add_argument("--range", default="")
    todo.add_argument("--execute", action="store_true")
    review = sub.add_parser("review")
    review.add_argument("--parent", required=True)
    review.add_argument("--range", default="")
    review.add_argument("--execute", action="store_true")
    review.add_argument("--llm", action="store_true", help="用网关里的模型做逐句复核，缺 key 时退回规则模式")
    review.add_argument("--key-file", default="", help="网关 key 文件，默认用 skill 里的默认路径")
    review.add_argument("--no-append", action="store_true",
                        help="复核通过也不自动写结果表（默认写完就落表）")
    same_check = sub.add_parser("same-check")
    same_check.add_argument("--parent", required=True)
    same_check.add_argument("--range", default="")
    same_check.add_argument("--execute", action="store_true")
    adversarial = sub.add_parser("adversarial")
    adversarial.add_argument("--parent", required=True)
    adversarial.add_argument("--range", default="")
    adversarial.add_argument("--execute", action="store_true")
    adversarial.add_argument("--key-file", default="", help="网关 key 文件，默认用 skill 里的默认路径")
    coverage = sub.add_parser("coverage")
    coverage.add_argument("--parent", required=True)
    coverage.add_argument("--range", default="")
    coverage.add_argument("--execute", action="store_true")
    coverage.add_argument("--key-file", default="", help="网关 key 文件，默认用 skill 里的默认路径")
    confirm = sub.add_parser("confirm-same")
    confirm.add_argument("--parent", required=True)
    confirm.add_argument("--range", default="")
    confirm.add_argument("--note", default="", help="人工确认理由，会写进 same-approved.json")
    confirm.add_argument("--execute", action="store_true")
    digest = sub.add_parser("digest")
    digest.add_argument("--parent", required=True)
    digest.add_argument("--range", default="")
    bind = sub.add_parser("bind-process")
    bind.add_argument("--parent", required=True)
    bind.add_argument("--range", default="")
    bind.add_argument("--execute", action="store_true")
    return parser


def main() -> None:
    args = build_parser().parse_args()
    try:
        {"brief": cmd_brief, "check": cmd_check, "todo": cmd_todo,
         "review": cmd_review, "same-check": cmd_same_check,
         "adversarial": cmd_adversarial, "coverage": cmd_coverage,
         "confirm-same": cmd_confirm_same, "bind-process": cmd_bind_process,
         "digest": cmd_digest}[args.command](args)
    except C.GsbError as exc:
        C.die(str(exc))


if __name__ == "__main__":
    main()
