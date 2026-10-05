#!/usr/bin/env python3
"""交付完整性打分与描述（A / B 各一份）。

与 GSB 理由分工：
  * GSB 理由比的是"A 和 B 谁更好"，写过程与产物的差异；
  * 完整性只评**这一侧这一次跑的交付完整性**：需求功能点是否完整实现、代码能不能跑、
    有没有虚假成功。规划、推理、工具调用这些过程维度一律不写在这里。

一份数据落在 `<任务目录>/verify/round-1.integrity.json`：

{
  "A": {
    "打分": 1..5 的整数,
    "描述": "80 到 260 汉字、通常两句话，只写交付完整性",
    "核对依据": ["5 分必填：逐条核对了哪些需求、跑过什么验证、结论是什么"],
    "触发节点": "非 5 分必填：问题从哪里触发（哪一步 / 哪次改动）",
    "实际行为": "非 5 分必填：模型实际做了什么",
    "后果": "非 5 分必填：造成的客观后果（业务影响）",
    "反例": [{"场景": "...", "动作": "...", "观察": "..."}],   # 5 分必填，至少 3 类
    "未实现需求": ["提示词里的明确要求原文"],                 # 有缺项时必填并限制最高 3 分
    "依据": ["A.diff", "A.trace", "A.startup"]
  },
  "B": { ... }
}

打分口径（甲方 2026-09-24 定稿）：
  * 5 分表示这份交付挑不出毛病 —— 描述里不许出现任何瑕疵与缺口；
    探针反例里已经有不好的证据（报错、没变化、超时、空态缺说明……）就不要给 5 分，往下调一档。
  * 非 5 分的描述里必须点出那一处：哪次改动 / 哪个文件、什么条件下、用户会看到什么。
  * 启动失败、页面空白或最终构建不通过，最高 3 分；没有形成可用结果时优先 2 分。
  * 提示词明确要求没有实现时，最高 3 分。

用法：
  python3 scripts/gsb_integrity.py digest  --parent <P> --range 1-21     # 写描述前先看原料
  python3 scripts/gsb_integrity.py todo    --parent <P> --execute        # 缺哪几条
  python3 scripts/gsb_integrity.py review  --parent <P> --range 1-21 --execute
  python3 scripts/gsb_integrity.py check   --parent <P> --range 1-21     # 本地闸门
  python3 scripts/gsb_integrity.py probe-import --parent <P> --from <原始快照目录>
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import signal
import subprocess
import sys
import time
from itertools import combinations
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import gsb_common as C  # noqa: E402
import gsb_reason as R  # noqa: E402

NAME = "round-1.integrity.json"
REVIEW_NAME = "round-1.integrity-review.json"
SIDES = ("A", "B")

SCORE_MIN, SCORE_MAX = 1, 5
RUNTIME_FAILURE_SCORE_CAP = 3
MISSING_REQUIREMENT_SCORE_CAP = 3
# 甲方 2026-09-24 定稿：描述通常两句话，80 到 260 汉字
MIN_HAN, MAX_HAN = 80, 260

# 与同一条 GSB 理由的重复：公共块到这么长就算照抄。
# 2026-09-24 从 12 放到 16：理由与描述本来就要点同一批文件与需求词，12 字太紧，
# 会把描述逼成同义词替换，反而更像机器写的。
REASON_OVERLAP_BLOCK = 16
REASON_OVERLAP_HINT = 20
# A / B 两侧互相查重：这个长度直接拦，短一档只提示（同题同结构，天然相似）
SIDES_BLOCK = 24
SIDES_BLOCK_HINT = 12
# 公共块里至少要有这么多汉字才算"成句的重复"：纯命令名与纯文件路径
# （components/ConstellationCatalog.vue 这种）不算，否则同一批里人人都会命中。
MIN_BLOCK_HAN = 6
# 批级：同一列里句首前 6 字相同的占比上限
HEAD_RATIO = 0.2
LENGTH_SPREAD_WARN = 30
# 跨记录查重：两条描述的公共块到这个长度就拦（平台 G12 就是这么比的）
CROSS_BLOCK = 12
CROSS_BLOCK_HAN = 8
CROSS_BLOCK_HINT = 12
CROSS_BLOCK_HINT_HAN = 6

# 描述要写成验收人自己的一段话。下面这些是我们内部的核对口径与方法名，
# 出现在平台字段里读起来就是模板（甲方 2026-09-23 打回的第一类问题）。
MACHINE_PHRASES = [
    "改动落在", "改动都落在", "落点是", "触发点在", "实际行为是", "后果是",
    "另做的三类反例", "三类反例", "反例", "逐条核对", "核对依据",
    # 2026-09-24：本侧 / 该侧 / 这一侧 / 那一侧都是我们的内部口径，描述里一律不出现
    "本侧", "该侧", "这一侧", "那一侧",
]

# 这一段只写交付本身。下面这些都是过程维度的说法（模型宣称过什么、我们怎么驗、验到哪一步），
# 甲方 2026-09-23 第二次打回时点名：`它最后写成所有需求都已验证`、`只跑了构建`、
# `没有在起起来的页面上点过`、`页面上的表现还没被确认` 这类都不许出现在描述里。
PROCESS_DESC_PHRASES = [
    "它最后", "最后写成", "宣称", "自己写", "自己试", "自己验", "自己跑", "自己把",
    "真跑", "实跑", "跑过", "试过", "验过", "验证", "复核", "点过", "翻过", "走过",
    "确认过", "核对过", "回归过", "没有在页面", "在页面上点", "起起来的页面", "在页面里",
    "可复核", "能复核", "只跑了", "只做了构建", "逐行", "还没被确认", "没人确认",
    "没有确认", "留待确认", "只停在",
]

# 收尾不许套模板（甲方 2026-09-23 第三次打回）：一列里二十来条都用「漏做或做偏的地方没有看到」
# 这种同一句结论，读起来就是机器写的。收尾要跟着这一条自己的内容走，或者干脆不写结论句。
CLOSING_TEMPLATE_PHRASES = [
    "漏做或做偏的地方没有看到", "没发现没做或做偏", "没有发现没做或做偏",
    "没有漏做或做偏", "没看到没做或做偏", "没发现漏做", "没有发现漏做",
    "没发现做偏", "没有发现做偏", "做偏的地方没有",
]
# 收尾小句短到什么程度就不再比：太短的多半是"改的是 X.js"这种带文件名的
CLOSING_TAIL_MIN_HAN = 6

# 我们自己的核对清单与跑题现场（甲方 2026-09-24 第四次打回）：像
# 「启动后端口正常监听。刷新重进、连点两次生成与空态触发检测时……」这种，是探针的场景清单，
# 不是这一侧的交付表现。场景只能写成「在什么条件下、用户看到什么」。
CHECKLIST_PHRASES = [
    "触发检测", "空态触发", "连点两次", "连点", "探针", "自测", "手测", "复测", "回归",
    "走查", "端口正常", "正常监听", "端口监听", "监听正常", "服务正常", "启动后端口", "返回码",
]
# 探针的动作原文（2026-09-24 甲方第五次打回）：描述里出现「清掉浏览器存储再进页面」这种
# 我们跑题时的操作，就是在抄探针脚本。场景要写成用户视角的结果：
# 「重新打开后目录照常展开」可以，「清掉浏览器存储再进页面」不行。
PROBE_STEP_PHRASES = [
    "清掉浏览器存储", "清掉本地存储", "清空浏览器存储", "清空本地存储",
    "把存储清掉", "把存储清空", "把浏览器存储", "清掉存储", "清空存储",
]
# 5 分是满分：描述里出现这些说法就自相矛盾（甲方 2026-09-24 定稿）
FIVE_SCORE_GAP_PHRASES = [
    "缺口", "问题出在", "问题是", "没做到", "没做成", "没实现", "没有落点", "欠缺", "遗漏",
    "差一步", "缺了一层", "缺了两层", "不完整", "有瑕疵", "小问题", "没补",
]
# 非 5 分必须在描述里点出那一处，否则读的人看不到为什么扣分
NON_FIVE_GAP_PHRASES = tuple(dict.fromkeys(
    FIVE_SCORE_GAP_PHRASES + ["不生效", "对不上", "失效", "不可用", "打不开", "一片空白"]))
# 描述只写交付本身，不写打分结论（甲方 2026-09-24：`这一条按完全不可用记` 这类不要写，
# 有问题就平实地写清哪一处、什么条件、用户会碰到什么）。
VERDICT_PHRASES = [
    "交付按", "这一条按", "按完全不可用记", "按不可用记", "按未完成记", "按不合格记",
    "按满分记", "算圆满", "都算圆满", "算作交付",
]
# 验收方式不能出现在描述里（甲方 2026-09-24：不许露出"从代码里看出来的""起服务用无头浏览器
# 点了一遍"这类方法痕迹）。描述只写产品事实。
METHOD_PHRASES = [
    "代码", "源码", "静态分析", "读代码", "看代码", "读了一遍代码", "代码里", "实现里",
    "无头浏览器", "headless", "浏览器里", "打开浏览器", "自动点", "模拟点", "模拟操作",
    "点了一遍", "走了一遍", "逐条验", "过了一遍", "启动服务", "起了服务", "起服务",
]
# 一眼像 AI 写的词与作文连接词（甲方 2026-09-24）
AI_PHRASES = [
    "首先", "其次", "再者", "此外", "与此同时", "综上所述", "综上", "整体来看", "综合来看",
    "可以看出", "值得注意的是", "值得一提", "旨在", "极大地", "显著提升", "很好地", "流畅",
    "完善", "丰富", "良好", "充分体现", "不仅", "与之相对", "总体而言", "总的来说",
]
# 元叙述开头（甲方 2026-09-25）：不要把「这条 / 这一版 / 这份交付」当主语去写，
# 「海报设计器这条给调好的效果找了个落脚处」这种读起来就是机器写的。
# 注意「这条链接 / 这条记录」是正常说法，不能一起拦，所以「这条」只按句型拦。
META_OPENING_PHRASES = ["这一版", "这份交付", "这个交付", "这一条", "该条", "这条需求",
                        "这条任务", "这条题"]
META_OPENING_RE = re.compile(
    r"[\u4e00-\u9fff]{2,10}这条(?=给|把|要|能|会|做|是|成|带来|让|负责|解决|改成|从)")
# 拟人化的比喻（甲方 2026-09-25）：落脚处、安家这类写法不要
FIGURE_PHRASES = ["落脚处", "找个落脚", "找到落脚", "安了家", "找到了归宿", "找到归宿"]
# 跨机器描述（甲方 2026-09-25）：链接在「别人电脑上打开」这种说法我们没法验，也不许写
CROSS_MACHINE_PHRASES = [
    "别人电脑", "别人的电脑", "别人机器", "别人的机器", "别的机器", "其它机器", "其他机器",
    "其他电脑", "其它电脑", "换台机器", "换一台电脑", "换台电脑", "换一台机器", "另一台电脑",
    "另一台机器", "同行打开", "发给同事", "发给同行", "同事打开", "他人打开", "同行复看",
]
# 问题句里出现这些词，就必须同时点名文件、命令或报错原文（甲方样例都是这么写的）
GAP_MARKER_PHRASES = [
    "问题出在", "问题是", "缺口", "没做到", "没做成", "没实现", "没有落点", "欠缺", "遗漏",
    "对不上",
]
# 2026-09-25：启动失败或页面空白时，前半句不能再写功能已经可用。
STARTUP_FAILURE_FIELDS = ("startup_failed", "page_error")
BUILD_COMMAND_RE = re.compile(
    r"npm(?:\s+--prefix\s+\S+)?\s+run\s+build|vite build|next build|go build|cargo build|\bmake\b",
    re.IGNORECASE)
BUILD_FAILURE_RE = re.compile(
    r"Cannot find native bind|ERR_MODULE_NOT_FOUND|Could not resolve|"
    r"Failed to resolve|Rollup failed|error during build|build failed|"
    r"failed to compile|Compilation failed",
    re.IGNORECASE,
)
BUILD_SUCCESS_RE = re.compile(r"✓ built|built in|dist/index\.html|dist/assets/", re.IGNORECASE)
STARTUP_COMPLETION_CLAIM_PATTERNS = (
    re.compile(r"已经(?:可用|接入|接通|完成|落地|支持)"),
    re.compile(r"(?:可以|能够)(?:看到|查看|使用|进入|操作|继续|打开)"),
    re.compile(r"(?:正常|稳定)(?:运行|使用|显示)"),
    re.compile(r"仍(?:然)?(?:可用|可使用|能使用|可以打开)"),
    re.compile(r"页面(?:能|可以)打开"),
)
STARTUP_FAILURE_DESC_PATTERN = re.compile(
    r"(?:(?:服务|应用|页面|入口)[^。；\n]{0,16}"
    r"(?:启动失败|启动不了|没起来|起不来|打不开|进不去|无法打开|无法进入|"
    r"无法正常启动|页面空白|没有内容))"
    r"|(?:(?:启动|服务)[^。；\n]{0,16}"
    r"(?:失败|启动不了|没起来|起不来|没有监听|未监听|无法正常启动))"
    r"|(?:(?:端口|入口)[^。；\n]{0,12}(?:没有监听|未监听))"
)
BUILD_FAILURE_DESC_PATTERN = re.compile(
    r"(?:(?:构建|编译|打包|\bbuild\b)[^。；\n]{0,24}"
    r"(?:失败|报错|不通过|没通过|没有通过|无法完成|无法生成|中断|没有成功|未成功))"
    r"|(?:(?:失败|不通过|没通过|没有通过)[^。；\n]{0,12}(?:构建|编译|打包))",
    re.IGNORECASE,
)
# 把核对场景列成一串（刷新重进、重复操作、空态…）也算清单式写法
SCENARIO_WORDS = ("刷新重进", "刷新后重进", "重复操作", "重复挑", "连点", "空态", "边界输入",
                  "超范围输入", "越界输入", "切走再回来", "刷新后再进")
CHECKLIST_LIST_RE = re.compile(
    r"(?:" + "|".join(SCENARIO_WORDS) + r")[、与和，,][^。；\n]{0,24}?"
    r"(?:" + "|".join(SCENARIO_WORDS) + r")")

# 5 分是留给「挑不出毛病」的：探针反例里出现这些信号就说明还有瑕疵，按档位表往下调。
FIVE_ANOMALY_MARKERS = ("失败", "报错", "既不是", "无法", "没有变化", "没变",
                        "没有出现", "没有反应", "没有生效")
# 探针的观察里会带上「期间控制台报错 0 条」这种计数，先把计数抹掉再比标记，
# 否则每一条 5 分都会被"报错"这个词误伤。
PROBE_COUNT_RE = re.compile(r"报错\s*\d+\s*条|控制台\s*\d+\s*条")
FIVE_RATIO_WARN = 0.4

# 非 5 分必须写清触发节点，这些是"过程词"，单用不算定位
VAGUE_NODES = ("收尾", "中途", "准备环节", "准备阶段", "验证范围", "验证方式", "整体",
               "过程中", "最后", "部分")

HALF_MARK_RE = re.compile(r"[汉一-龥]")

# 工程类任务的交付物常常是没有常规扩展名的文件：nginx.conf、Dockerfile、Makefile、
# scripts/*.mjs 这类。GSB 理由那套按 .ts/.vue/.py 之类后缀找对象的写法会把它们漏掉，
# 描述里点出这些文件同样算"有了具体对象"，所以这里单独补几个模式。
EXTRA_EVIDENCE_PATTERNS = [
    re.compile(r"[A-Za-z0-9_\-/]+\.(mjs|cjs|conf|ini|toml|txt|xml|env)\b"),
    re.compile(r"\b(?:Dockerfile|Makefile|docker-compose\.ya?ml)\b"),
    # 2026-09-24：甲方样例里的具体对象常常是实测观察值，不是文件名 ——
    # 「撤销后按钮计数从 2 个回落到 1 个」「地平线以上共 40 颗」「亮于 3.0 等」都算。
    re.compile(r"\d+\s*/\s*\d+"),
    re.compile(r"\d+(?:\.\d+)?\s*(?:颗|个|条|项|档|级|次|组|秒|帧|等)"),
    re.compile(r"\d+(?:\.\d+)?\s*[%°]"),
    re.compile(r"(?:LST|GMT|UTC)\s*[:+]?\s*\d"),
    re.compile(r"(?:\b\d{2,5}\s*(?:端口|port)\b)|(?:(?:端口|port)\s*\d{2,5})",
               re.IGNORECASE),
]
EVIDENCE_PATTERNS = tuple(R.EVIDENCE_PATTERNS) + tuple(EXTRA_EVIDENCE_PATTERNS)


# ---------------------------------------------------------------- 读写

def integrity_path(parent: Path, folder: str) -> Path:
    return C.task_paths(parent, folder)["verify"] / NAME


def review_path(parent: Path, folder: str) -> Path:
    return C.task_paths(parent, folder)["verify"] / REVIEW_NAME


def probe_path(parent: Path, folder: str) -> Path:
    return C.task_paths(parent, folder)["verify"] / PROBE_NAME


EDIT_TOOLS = {"Edit", "Write", "MultiEdit", "NotebookEdit", "str_replace_editor", "apply_patch"}
FILE_NAME_RE = re.compile(
    r"[A-Za-z0-9_./-]+\.(?:tsx?|jsx?|vue|py|go|java|json|md|css|scss|html|sh|sql|yml|yaml|mjs|cjs|conf|toml|ini)\b")


def trace_file_state(parent: Path, folder: str, side: str) -> tuple[set[str], set[str]]:
    """这一侧的轨迹里：真落过笔的文件名、以及只出现过的文件名。

    平台 G13 判「描述与轨迹对应不上」时看的正是这个——描述点到的文件必须在**编辑事件**里，
    只在 Bash 命令（例如 heredoc 重写）或读取里出现过的文件不算。
    """
    edited: set[str] = set()
    seen: set[str] = set()
    for event in R._raw_trace_events(parent, folder, side):
        tool = str(event.get("tool") or "")
        path = str(event.get("path") or "")
        command = str(event.get("command") or "")
        names = {item.split("/")[-1] for item in FILE_NAME_RE.findall(command)}
        seen |= names
        if path:
            seen.add(Path(path).name)
        if tool in EDIT_TOOLS and path:
            edited.add(Path(path).name)
    return edited, seen


def load_integrity(parent: Path, folder: str) -> dict:
    return C.read_json(integrity_path(parent, folder), {}) or {}


def han(text: str) -> int:
    return sum(1 for ch in str(text) if "\u4e00" <= ch <= "\u9fff")


# ---------------------------------------------------------------- 查重工具

def longest_common_block(a: str, b: str) -> tuple[int, str]:
    """最长公共子串（连续），返回 (长度, 文本)。两份文本都只有几百字，DP 足够。"""
    a, b = str(a or ""), str(b or "")
    if not a or not b:
        return 0, ""
    best_len, best_end = 0, 0
    prev = [0] * (len(b) + 1)
    for i in range(1, len(a) + 1):
        cur = [0] * (len(b) + 1)
        for j in range(1, len(b) + 1):
            if a[i - 1] == b[j - 1]:
                cur[j] = prev[j - 1] + 1
                if cur[j] > best_len:
                    best_len, best_end = cur[j], i
        prev = cur
    return best_len, a[best_end - best_len:best_end]


def stripped_block_coverage(a: str, b: str, min_block: int) -> tuple[float, int]:
    """把两段里 >= min_block 的公共块反复剥离，返回（覆盖较短那段的占比, 最长块）。"""
    a, b = str(a or ""), str(b or "")
    if not a or not b:
        return 0.0, 0
    shorter = min(len(a), len(b))
    total, longest = 0, 0
    left_a, left_b = a, b
    for _ in range(40):
        length, block = longest_common_block(left_a, left_b)
        if length < min_block:
            break
        total += length
        longest = max(longest, length)
        left_a = left_a.replace(block, "␟", 1)
        left_b = left_b.replace(block, "␟", 1)
    return (total / shorter if shorter else 0.0), longest


def block_han(block: str) -> int:
    return sum(1 for ch in str(block or "") if "\u4e00" <= ch <= "\u9fff")


def startup_claim_problems(side: str, text: str, facts: dict) -> list[str]:
    """启动失败或页面空白时，描述前半句不能写成已经可用的完成态。"""
    startup = ((facts.get(side) or {}).get("startup") or {})
    if not any(str(startup.get(key) or "").strip() for key in STARTUP_FAILURE_FIELDS):
        return []
    lead = re.split(r"问题出在|问题是|缺口|没做到|没做成|没实现|没有落点|欠缺|遗漏|对不上",
                    str(text or ""), maxsplit=1)[0]
    def negated(match: re.Match) -> bool:
        prefix = lead[max(0, match.start() - 12):match.start()]
        return bool(re.search(r"(?:没有|未能|无法|不能|未形成|没有形成|不可)[^，。；]{0,8}$", prefix))

    hits = sorted({
        match.group(0)
        for pattern in STARTUP_COMPLETION_CLAIM_PATTERNS
        for match in pattern.finditer(lead)
        if not negated(match)
    })
    if not hits:
        return []
    return [
        f"{side} 侧启动失败或页面空白，描述前半句仍写成完成态（{'、'.join(hits)}）："
        "先说明这次交付没有形成可用结果，再写失败入口、报错或用户后果"
    ]


def build_failure(facts: dict, side: str) -> dict:
    """看这一侧最后一次 build 命令是否失败；后面的 git 报错不算 build 失败。"""
    summary = ((facts.get(side) or {}).get("trace_summary") or {})
    commands = summary.get("commands") or []
    failures = {
        str(item.get("tool_use_id") or ""): str(item.get("error") or "")
        for item in (summary.get("failures") or []) if isinstance(item, dict)
    }
    builds = [item for item in commands if isinstance(item, dict)
              and (item.get("kind") == "build"
                   or BUILD_COMMAND_RE.search(str(item.get("command") or "")))]
    if not builds:
        return {"failed": False, "command": "", "error": ""}
    last = builds[-1]
    error = failures.get(str(last.get("tool_use_id") or ""), "")
    exit_code = last.get("exit_code")
    failed = False
    if error:
        if BUILD_FAILURE_RE.search(error):
            failed = True
        elif BUILD_SUCCESS_RE.search(error):
            failed = False
        elif last.get("is_error") or exit_code not in (None, 0):
            failed = not bool(re.search(r"&&|;|\|\|", str(last.get("command") or "")))
    elif last.get("is_error") or exit_code not in (None, 0):
        # 命令后面串了 git/echo 等步骤但事实卡没保留错误原文时，不把它硬判成 build 失败，
        # 避免把 build 成功后 git safe.directory 之类的报错误伤成构建不通过。
        failed = not bool(re.search(r"&&|;|\|\|", str(last.get("command") or "")))
    return {
        "failed": failed,
        "command": str(last.get("command") or ""),
        "error": error,
        "exit_code": exit_code,
    }


def runtime_failure_reasons(side: str, facts: dict) -> list[str]:
    if not facts:
        return []
    reasons = []
    startup = ((facts.get(side) or {}).get("startup") or {})
    startup_error = next(
        (str(startup.get(key) or "").strip() for key in STARTUP_FAILURE_FIELDS
         if str(startup.get(key) or "").strip()),
        "",
    )
    if startup_error or startup.get("listening") is False:
        reasons.append(f"启动失败或页面空白（{startup_error or '服务未监听'}）")
    build = build_failure(facts, side)
    if build.get("failed"):
        detail = str(build.get("error") or "").splitlines()[0:2]
        reasons.append(
            f"最终构建未通过（{build.get('command') or 'build'}"
            f"{'：' + ' / '.join(detail) if detail else ''}）"
        )
    return reasons


def runtime_failure_sentences(side: str, text: str, facts: dict) -> list[str]:
    """返回完整性描述里明确交代构建/启动失败的句子。"""
    if not facts:
        return []
    startup = ((facts.get(side) or {}).get("startup") or {})
    startup_failed = any(
        str(startup.get(key) or "").strip() for key in STARTUP_FAILURE_FIELDS
    ) or startup.get("listening") is False
    build_failed = build_failure(facts, side).get("failed", False)
    if not startup_failed and not build_failed:
        return []
    rows: list[str] = []
    for sentence in re.split(r"[。\n]", str(text or "")):
        sentence = sentence.strip()
        if not sentence:
            continue
        if startup_failed and STARTUP_FAILURE_DESC_PATTERN.search(sentence):
            rows.append(sentence)
            continue
        if build_failed and BUILD_FAILURE_DESC_PATTERN.search(sentence):
            rows.append(sentence)
    return rows


def runtime_failure_description_problems(side: str, text: str, facts: dict) -> list[str]:
    """构建或启动失败必须在对应侧完整性描述正文里明确写出来。"""
    if not facts:
        return []
    problems: list[str] = []
    startup = ((facts.get(side) or {}).get("startup") or {})
    startup_failed = any(
        str(startup.get(key) or "").strip() for key in STARTUP_FAILURE_FIELDS
    ) or startup.get("listening") is False
    marked = runtime_failure_sentences(side, text, facts)
    if startup_failed and not any(STARTUP_FAILURE_DESC_PATTERN.search(row) for row in marked):
        problems.append(
            f"{side} 侧服务无法启动或页面空白，但完整性描述没有写出来："
            "明确写启动失败、未监听、页面打不开或空白，以及用户无法使用该结果"
        )
    build = build_failure(facts, side)
    if build.get("failed") and not any(
            BUILD_FAILURE_DESC_PATTERN.search(row) for row in marked):
        problems.append(
            f"{side} 侧最终构建没有通过，但完整性描述没有写出来："
            "明确写构建或编译失败，以及用户的可用结果受到什么影响"
        )
    return problems


def declared_missing_requirements(data: dict) -> list[str]:
    value = data.get("未实现需求") or data.get("需求缺口") or []
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list):
        return []
    return [str(item).strip() for item in value if str(item).strip()]


def audit_missing_requirements(parent: Path, folder: str, side: str) -> list[str]:
    path = C.task_paths(parent, folder)["verify"] / f"round-1.audit-{side}.json"
    audit = C.read_json(path, {}) or {}
    missing = []
    for item in audit.get("需求点") or []:
        if not isinstance(item, dict) or item.get("背景"):
            continue
        verdict = str(item.get("判定") or "")
        if "没有命中" in verdict or "要看一眼是不是漏做" in verdict:
            point = str(item.get("需求点") or "").strip()
            if point:
                missing.append(point)
    return missing


def score_cap_problems(side: str, data: dict, facts: dict) -> tuple[list[str], list[str]]:
    problems: list[str] = []
    warnings: list[str] = []
    score = data.get("打分")
    if not isinstance(score, int) or isinstance(score, bool):
        return problems, warnings
    runtime = runtime_failure_reasons(side, facts)
    if runtime:
        detail = "；".join(runtime)
        if score > RUNTIME_FAILURE_SCORE_CAP:
            problems.append(
                f"{side} 侧已经出现 {detail}，完整性打 {score} 分超过上限："
                f"启动失败或构建不通过时不得超过 {RUNTIME_FAILURE_SCORE_CAP} 分，"
                "不能形成可用结果时优先打 2 分"
            )
        elif score == RUNTIME_FAILURE_SCORE_CAP:
            warnings.append(
                f"{side} 侧出现 {detail}，但完整性打了 3 分：默认优先打 2 分；"
                "只有仍保留可验证的部分可用流程且描述写清时，才保留 3 分"
            )
    missing = declared_missing_requirements(data)
    if missing and score > MISSING_REQUIREMENT_SCORE_CAP:
        problems.append(
            f"{side} 侧「未实现需求」列了 {len(missing)} 条，完整性却打 {score} 分："
            f"提示词明确要求没有实现时不得超过 {MISSING_REQUIREMENT_SCORE_CAP} 分。"
            f"缺项示例：{missing[0][:60]}"
        )
    return problems, warnings


# ---------------------------------------------------------------- 校验

def side_problems(side: str, data: dict | None, *, reason_text: str,
                  facts: dict | None = None) -> tuple[list[str], list[str]]:
    """单侧完整性：硬问题与提示分开返回。"""
    problems: list[str] = []
    warnings: list[str] = []
    tag = f"{side} 侧"
    if not isinstance(data, dict) or not data:
        return [f"{tag}完整性缺失：没有打分与描述"], warnings

    score = data.get("打分")
    if not isinstance(score, int) or isinstance(score, bool) or not (SCORE_MIN <= score <= SCORE_MAX):
        problems.append(f"{tag}完整性打分不合法：{score!r}，只能是 1 到 5 的整数")
    cap_hard, cap_warn = score_cap_problems(side, data, facts or {})
    problems.extend(cap_hard)
    warnings.extend(cap_warn)
    text = str(data.get("描述") or "")
    count = han(text)
    if count < MIN_HAN:
        problems.append(f"{tag}完整性描述只有 {count} 个汉字，少于 {MIN_HAN}")
    if count > MAX_HAN:
        problems.append(f"{tag}完整性描述有 {count} 个汉字，超过 {MAX_HAN}")
    # 与 GSB 理由同一套风格闸：禁用符号、模板词、黑话、录屏/验收现场、harness 词、
    # 版本控制口径、机械统计、依赖与网络现场（环境问题不算交付缺陷）
    problems.extend(R.forbidden_style_problems(text, for_reason=True))
    # 2026-09-25 甲方定稿：做到的需求点只写用户看到的结果，**不必点文件**；
    # 只有没做到/做偏的那一处才要点名文件、命令、报错原文或实测数值。
    # 所以锚点要求按打分分两路：
    #   5 分没有「问题句」可挂靠，整段至少要有实测数值（或文件/命令）撑着；
    #   非 5 分只看那一处问题句——问题句里没有具体对象，读的人没法复查。
    has_evidence = any(pattern.search(text) for pattern in EVIDENCE_PATTERNS)
    runtime_reasons = runtime_failure_reasons(side, facts or {})
    runtime_sentences = runtime_failure_sentences(side, text, facts or {})
    gap_sentences = [part for part in re.split(r"[。\n]", text)
                     if any(phrase in part for phrase in GAP_MARKER_PHRASES)]
    gap_sentences.extend(part for part in runtime_sentences if part not in gap_sentences)
    gap_has_evidence = any(
        any(pattern.search(part) for pattern in EVIDENCE_PATTERNS)
        for part in gap_sentences)
    if isinstance(score, int) and not isinstance(score, bool) and score == SCORE_MAX:
        if not has_evidence:
            problems.append(
                f"{tag}完整性描述没有任何实测数值、文件名或命令："
                "这条给了满分又没有问题句，至少要写出跑出来的具体值，读的人才有得核")
    elif runtime_reasons and runtime_sentences:
        if not gap_has_evidence:
            problems.append(
                f"{tag}完整性描述已经写了运行失败，但没有点名命令、报错原文、"
                "未监听端口或实测数值，读的人没法复查"
            )
    elif not runtime_reasons and not gap_has_evidence:
        problems.append(
            f"{tag}完整性描述里那一处问题没有点名文件、命令、报错原文或实测数值，"
            "说不清缺口出在哪（做到的点不必点文件，只有这一处要）")
    hits = [phrase for phrase in MACHINE_PHRASES if phrase in text]
    if hits:
        problems.append(
            f"{tag}完整性描述里出现内部口径的写法（{'、'.join(hits)}）："
            "这段要写得像验收人自己的一段话，直接说什么文件做了什么、哪里不对，"
            "不要用改动落在、触发点在、反例这类核对格式的词")
    process = [phrase for phrase in PROCESS_DESC_PHRASES if phrase in text]
    if process:
        problems.append(
            f"{tag}完整性描述里出现过程维度的说法（{'、'.join(process)}）："
            "这一段只评交付本身，写清需求做到哪一步、哪里没做对、用户会碰到什么，"
            "模型宣称过什么、我们怎么核对的、还没验到哪一步都写进 GSB 理由，不写在这里")
    closing = [phrase for phrase in CLOSING_TEMPLATE_PHRASES if phrase in text]
    if closing:
        problems.append(
            f"{tag}完整性描述收尾用了套模板的一句（{'、'.join(closing)}）："
            "收尾要跟着这一条自己的内容写，点出对象或数量，比如「这四条在 CanvasArea.vue 里都能对到」，"
            "或者干脆不写结论句")
    checklist = [phrase for phrase in CHECKLIST_PHRASES if phrase in text]
    if checklist:
        problems.append(
            f"{tag}完整性描述里出现我们核对清单或跑题现场的说法（{'、'.join(checklist)}）："
            "端口监听、返回码、连点、触发检测这些是我们探针的检查项，不是这一侧的交付表现；"
            "要写场景就写成「在什么条件下、用户看到什么」，例如「刷新重进之后勾选还在」")
    listed = CHECKLIST_LIST_RE.search(text)
    if listed:
        problems.append(
            f"{tag}完整性描述把核对场景列成了一串（{listed.group(0)[:18]}）："
            "挑其中一条写成用户看到的结果就行，别把检查项一个个念出来")
    steps = [phrase for phrase in PROBE_STEP_PHRASES if phrase in text]
    if steps:
        problems.append(
            f"{tag}完整性描述里出现了探针的动作原文（{'、'.join(steps)}）："
            "「清掉浏览器存储再进页面」是我们跑反例时的操作，不是交付表现；"
            "换成用户视角的结果，例如「重新打开后目录照常展开」")
    verdict = [phrase for phrase in VERDICT_PHRASES if phrase in text]
    if verdict:
        problems.append(
            f"{tag}完整性描述里出现了打分结论（{'、'.join(verdict)}）："
            "这一段只写交付本身，有问题就平实地写清哪一处、什么条件下出现、用户会碰到什么，"
            "不要写「这一条按完全不可用记」这类给分结论")
    method = [phrase for phrase in METHOD_PHRASES if phrase in text]
    if method:
        problems.append(
            f"{tag}完整性描述里露出了验收方式（{'、'.join(method)}）："
            "这一段只写产品事实，不写我们是怎么查出来的（对着代码看、起服务用无头浏览器点一遍"
            "这类都不许写），也不要出现代码、源码这类词")
    ai = [phrase for phrase in AI_PHRASES if phrase in text]
    if ai:
        problems.append(
            f"{tag}完整性描述里有像 AI 写的词（{'、'.join(ai)}）："
            "换成正常人说话的口吻，别用首先/此外/整体来看这类作文词与空评价词")
    meta = [phrase for phrase in META_OPENING_PHRASES if phrase in text]
    if META_OPENING_RE.search(text):
        meta.append(META_OPENING_RE.search(text).group(0)[-8:])
    if meta:
        problems.append(
            f"{tag}完整性描述把「这条 / 这一版」当成了主语（{'、'.join(meta)}）："
            "直接写产品本身做了什么，例如「调好的效果现在存得住：侧栏把整组参数收成卡片」")
    figure = [phrase for phrase in FIGURE_PHRASES if phrase in text]
    if figure:
        problems.append(
            f"{tag}完整性描述里有拟人化的比喻（{'、'.join(figure)}）：写成事实，"
            "别写「给…找了个落脚处」这类说法")
    cross = [phrase for phrase in CROSS_MACHINE_PHRASES if phrase in text]
    if cross:
        problems.append(
            f"{tag}完整性描述里写了跨机器的场景（{'、'.join(cross)}）："
            "我们只验过这条链接在本机重新打开的结果，改成「重新打开那条链接，看到的天区与选中的那颗都对得上」")
    # 打分与描述要自洽（甲方 2026-09-24 定稿）：
    #   5 分 = 挑不出毛病，描述里不许出现任何瑕疵与缺口；
    #   非 5 分必须在描述里点出那一处，读的人才知道为什么扣分。
    gap_hits = [phrase for phrase in FIVE_SCORE_GAP_PHRASES if phrase in text]
    if isinstance(score, int) and not isinstance(score, bool):
        if score == SCORE_MAX and gap_hits:
            problems.append(
                f"{tag}完整性打了 5 分，描述里却写着缺口（{'、'.join(gap_hits)}）："
                "5 分表示这份交付挑不出毛病，描述里不能出现任何瑕疵；"
                "确实有这一处缺口就按档位表往下调到 4 分或更低")
        if (score < SCORE_MAX and not any(phrase in text for phrase in NON_FIVE_GAP_PHRASES)
                and not runtime_reasons):
            problems.append(
                f"{tag}完整性不是 5 分，描述里却没有点出那一处："
                "把哪次改动 / 哪个文件出的问题、什么条件下出现、用户会看到什么写进去，"
                "读的人才知道为什么不是满分")

    if isinstance(score, int) and score == SCORE_MAX:
        grounds = [str(x).strip() for x in (data.get("核对依据") or []) if str(x).strip()]
        if len(grounds) < 2:
            problems.append(f"{tag}完整性给 5 分，但「核对依据」不足两条（要写清逐条核对了哪些需求、"
                            "跑过什么验证及结论）")
        thin = [item[:16] for item in grounds if han(item) < 12]
        if thin:
            problems.append(f"{tag}5 分的「核对依据」太短，写不出对过什么：{'、'.join(thin)}")
        cases = [c for c in (data.get("反例") or []) if isinstance(c, dict)]
        usable = [c for c in cases if str(c.get("场景") or "").strip()
                  and str(c.get("动作") or "").strip() and str(c.get("观察") or "").strip()]
        if len(usable) < 3:
            problems.append(f"{tag}完整性给 5 分前必须先做反例：至少 3 类，每类写清场景、动作与观察"
                            f"（现在只有 {len(usable)} 类完整反例）")
        if R.PROCESS_NEGATIVE_RE.search(text):
            warnings.append(f"{tag}完整性打了 5 分，描述里却出现失败或没做成的说法，核对一下")
    elif isinstance(score, int):
        for key, label in (("触发节点", "触发节点"), ("实际行为", "模型实际做了什么"),
                           ("后果", "客观后果")):
            value = str(data.get(key) or "").strip()
            if not value:
                problems.append(f"{tag}完整性不是 5 分，但没有写{label}")
            elif han(value) < 10:
                problems.append(f"{tag}「{label}」只有 {han(value)} 个汉字，说不清是哪一步、"
                                "做了什么、用户会碰到什么")
        node = str(data.get("触发节点") or "").strip()
        if node and len(node) < 12 and any(word in node for word in VAGUE_NODES):
            warnings.append(f"{tag}触发节点只写了过程词，建议点到位次或对象：{node[:20]}")

    if reason_text:
        length, block = longest_common_block(text, reason_text)
        if length >= REASON_OVERLAP_BLOCK and block_han(block) >= MIN_BLOCK_HAN:
            problems.append(f"{tag}完整性描述与 GSB 理由有 {length} 字公共块（{block[:16]}），"
                            "完整性要单独写，不能照抄对比文案")
        elif length >= REASON_OVERLAP_HINT and block_han(block) >= MIN_BLOCK_HAN:
            warnings.append(f"{tag}完整性描述与 GSB 理由有 {length} 字相同片段（{block[:16]}），"
                            "看着主要是命令名，核对一下写法是否太像")
    problems.extend(runtime_failure_description_problems(side, text, facts or {}))
    return problems, warnings


def pair_problems(a: dict | None, b: dict | None, verdict: str) -> tuple[list[str], list[str]]:
    """两侧之间的关系：互相查重 + 与结论的方向是否打架。"""
    problems: list[str] = []
    warnings: list[str] = []
    ta = str((a or {}).get("描述") or "")
    tb = str((b or {}).get("描述") or "")
    if ta and tb:
        length, block = longest_common_block(ta, tb)
        if length >= SIDES_BLOCK and block_han(block) >= MIN_BLOCK_HAN:
            problems.append(f"A 与 B 的完整性描述有 {length} 字公共块（{block[:16]}），两侧要各自写自己的产物")
        elif length >= SIDES_BLOCK_HINT and block_han(block) >= MIN_BLOCK_HAN:
            coverage, _ = stripped_block_coverage(ta, tb, SIDES_BLOCK_HINT)
            warnings.append(f"A 与 B 的完整性描述有 {length} 字公共块，"
                            f"{SIDES_BLOCK_HINT} 字以上块累计覆盖 {coverage:.0%}，建议换一种说法")
        if ta[:6] and ta[:6] == tb[:6]:
            problems.append(f"A 与 B 的完整性描述句首前 6 字相同（{ta[:6]}）")
    sa, sb = (a or {}).get("打分"), (b or {}).get("打分")
    # 2026-10-01 甲方口径：两侧都给满分的数据一律不收。
    # 平台 G18 按「当日两侧满分占比超过 10%」把整条作废（实测 10-01 当天 29 条提交里
    # 5 条两侧满分 = 17.2%，其中 3 条被整条丢掉）。已经跑完的数据不能因为打分方式丢，
    # 所以遇到两侧都是满分时，必须回到这一条自己的轨迹与产物里找一处有证据的缺口，
    # 按档位表把较弱那一侧记 4 分；找不到缺口也要把两侧的真实差异写实再取其一记 4 分。
    if isinstance(sa, int) and isinstance(sb, int) and sa == SCORE_MAX and sb == SCORE_MAX:
        problems.append(
            "两侧都打了满分：平台按当日两侧满分占比超过 10% 把整条作废（G18），"
            "这一条不会被收。回到本条的轨迹与产物里找一处有证据的小缺口，"
            f"按档位表把较弱那一侧改成 {SCORE_MAX - 1} 分，并在它那格点出文件、命令或实测值；"
            "确实两边都挑不出缺口时，也要把两侧做法上的真实差异（谁在哪一步更稳、更省事）写实，"
            "取其一记 4 分。两侧都给满分是不允许的"
        )
    if isinstance(sa, int) and isinstance(sb, int) and verdict in R.VERDICTS:
        if verdict == "A 更好" and sa < sb:
            warnings.append(f"GSB 结论是 A 更好，但完整性 A {sa} 分低于 B {sb} 分，核对一下是否自相矛盾")
        if verdict == "B 更好" and sb < sa:
            warnings.append(f"GSB 结论是 B 更好，但完整性 B {sb} 分低于 A {sa} 分，核对一下是否自相矛盾")
        if verdict == "Same" and abs(sa - sb) >= 2:
            warnings.append(f"GSB 结论是 Same，但两侧完整性分差达到 {abs(sa - sb)} 分，核对一下")
    return problems, warnings


def record_problems(parent: Path, folder: str, *, reason: dict | None = None,
                    require_review: bool = True) -> tuple[list[str], list[str]]:
    data = load_integrity(parent, folder)
    reason = reason if reason is not None else R.load_reason(parent, folder)
    reason_text = str((reason or {}).get("理由") or "")
    verdict = str((reason or {}).get("结论") or "")
    facts = R.load_facts(parent, folder) or {}
    problems: list[str] = []
    warnings: list[str] = []
    for side in SIDES:
        side_hard, side_warn = side_problems(
            side, data.get(side), reason_text=reason_text, facts=facts)
        problems.extend(side_hard)
        warnings.extend(side_warn)
        audit_missing = audit_missing_requirements(parent, folder, side)
        declared_missing = declared_missing_requirements(data.get(side) or {})
        if audit_missing and not declared_missing:
            score = (data.get(side) or {}).get("打分")
            warnings.append(
                f"{side} 侧代码核对有 {len(audit_missing)} 条明确要求没有命中"
                f"（示例：{audit_missing[0][:60]}）：确认未实现就写进「未实现需求」，"
                f"并把完整性压到 {MISSING_REQUIREMENT_SCORE_CAP} 分及以下"
                + (f"；当前是 {score} 分" if isinstance(score, int) else "")
            )
    pair_hard, pair_warn = pair_problems(data.get("A"), data.get("B"), verdict)
    problems.extend(pair_hard)
    warnings.extend(pair_warn)
    # 描述点到的文件必须真是这一侧改的（平台按 G13/G6 判「描述与轨迹对应不上」）：
    #   1) 点到对侧改的文件 —— 平台必打回，硬拦；
    #   2) 是自己改的文件、但轨迹里没有编辑事件（模型可能用 heredoc 重写）—— 平台时打回时放过，
    #      只提示，让人回头核对。
    for side in SIDES:
        problems.extend(
            startup_claim_problems(side, str((data.get(side) or {}).get("描述") or ""), facts)
        )

    def diff_names(which: str) -> set[str]:
        files = ((facts.get(which) or {}).get("diff") or {}).get("files") or []
        return {Path(str(item.get("path") or "")).name for item in files if item.get("path")}

    own_diff, other_diff = diff_names("A"), diff_names("B")
    for side in SIDES:
        text = str((data.get(side) or {}).get("描述") or "")
        if not text:
            continue
        edited, seen = trace_file_state(parent, folder, side)
        named = {item.split("/")[-1] for item in FILE_NAME_RE.findall(text)}
        mine = own_diff if side == "A" else other_diff
        theirs = other_diff if side == "A" else own_diff
        for name in sorted(named):
            if name not in mine and name in theirs:
                problems.append(
                    f"{side} 侧描述点到 {name}，可这个文件是另一侧改的（这一侧的产物里没有它），"
                    "平台按「描述与轨迹对应不上」会打回，换成这一侧真改过的文件")
                continue
            if name in mine and name not in edited:
                warnings.append(
                    f"{side} 侧描述点到 {name}，它在产物里确实改过，但这一侧轨迹里没有对应的编辑事件"
                    "（可能是用命令重写的），平台偶尔会按「描述与轨迹对应不上」打回，核对一下")
        # 「依据」要指向这一条自己的素材锚点
        anchors = set(((facts.get("anchors") or {}) or {}).keys())
        if anchors:
            declared = [str(item) for item in ((data.get(side) or {}).get("依据") or [])]
            unknown = [item for item in declared if item and item not in anchors]
            if unknown:
                problems.append(
                    f"{side} 侧完整性的「依据」里有不存在的锚点：{'、'.join(unknown)}；"
                    f"这一条可用的是 {'、'.join(sorted(anchors))}")
    # 5 分留给挑不出毛病的交付：反例探针里已经有异常信号，就不能再按满分记
    probe = C.read_json(probe_path(parent, folder), {}) or {}
    for side in SIDES:
        if (data.get(side) or {}).get("打分") != SCORE_MAX:
            continue
        entry = probe.get(side) or {}
        # 反例必须是探针真跑出来的那几条（手写的场景不算"先做过反例"）
        probed = {str(case.get("场景") or "").strip() for case in (entry.get("反例") or [])
                  if isinstance(case, dict)}
        written = {str(case.get("场景") or "").strip() for case in ((data.get(side) or {}).get("反例") or [])
                   if isinstance(case, dict)}
        if probed and written and not written <= probed:
            warnings.append(
                f"{side} 侧 5 分的反例里有探针里没有的场景（{sorted(written - probed)[:2]}）："
                "5 分的反例要从 verify/round-1.integrity-probe.json 来，手写的场景不算先做过反例")
        blob = "；".join(str(case.get("观察") or "") for case in (entry.get("反例") or []))
        blob = PROBE_COUNT_RE.sub("", blob)
        hit = [marker for marker in FIVE_ANOMALY_MARKERS if marker in blob]
        if hit:
            warnings.append(f"{side} 侧完整性打了 5 分，反例观察里出现 {'、'.join(hit)}："
                            "回头确认边界与重复操作是不是真的没留下问题，有就按档位表往下调")
        console = [str(item) for item in (entry.get("控制台报错") or [])]
        if console:
            warnings.append(f"{side} 侧完整性打了 5 分，反例期间控制台有 {len(console)} 条报错，"
                            "核对之后按档位表往下调")
    if require_review:
        review = C.read_json(review_path(parent, folder), {}) or {}
        if not review:
            problems.append("还没有做完整性描述逐句复核，先跑 "
                            f"gsb_integrity.py review --parent {parent} --range <编号> --execute")
        elif review.get("可疑句数"):
            problems.append(f"完整性描述逐句复核查出 {review['可疑句数']} 处可疑句，改完再重跑 review")
        else:
            for side in SIDES:
                if review.get(side, {}).get("描述") != str((data.get(side) or {}).get("描述") or ""):
                    problems.append(f"{side} 侧完整性描述改过但没重新复核，重跑 review")
    return problems, warnings


def _frozen_mark(folder: str, frozen: bool) -> str:
    """批级查重里标出这条交没交付：已交付的只当参照物，要改的是新的那条。"""
    return f"{folder}（已提交，平台那份改不了）" if frozen else f"{folder}(未提交)"


def cross_record_problems(items: list[dict]) -> tuple[list[str], list[str]]:
    """批级：同一列（A 列 / B 列）里的句首雷同、整句重复与公共长片段。

    2026-10-05（ft10060）：已提交（frozen）的记录也要进比对池。平台查的是
    「与已交付数据重复」，前几条一建单就退出比对、后面的描述等于盲写，那一批
    3 条 G12 就是这么漏出去的。已交付的文本只当参照物：报出来的问题只要求还没
    提交的那条改写，两边都已交付的不再重复报。
    """
    problems: list[str] = []
    warnings: list[str] = []
    for side in SIDES:
        pool = [(item["folder"], str(item[side]), bool(item.get("frozen")))
                for item in items if str(item[side]).strip()]
        pending = [entry for entry in pool if not entry[2]]
        if len(pool) < 3:
            continue
        heads: dict[str, list[str]] = {}
        for folder, text, _ in pending:
            heads.setdefault(text[:6], []).append(folder)
        for head, folders in heads.items():
            if len(folders) > 1 and len(folders) / max(1, len(pending)) > HEAD_RATIO:
                problems.append(f"{side} 列句首前 6 字雷同: {head!r} 出现在 {folders}")
        seen: dict[str, tuple[str, bool]] = {}
        for folder, text, frozen in pool:
            for sentence in re.split(r"[。；\n]", text):
                sentence = sentence.strip()
                if len(sentence) < 12:
                    continue
                earlier = seen.get(sentence)
                if earlier and earlier[0] != folder and not (earlier[1] and frozen):
                    problems.append(
                        f"{side} 列整句在两条记录里重复: {sentence[:30]}"
                        f"（{_frozen_mark(earlier[0], earlier[1])} 与 {_frozen_mark(folder, frozen)}）")
                seen[sentence] = (folder, frozen)
        lengths = [han(text) for _, text, _ in pending]
        if len(lengths) >= 2 and max(lengths) - min(lengths) < LENGTH_SPREAD_WARN:
            warnings.append(f"{side} 列完整性描述长度差只有 {max(lengths) - min(lengths)} 字，"
                            "读起来会像同一套模板")
        # 收尾套模板：同一句结论在一列里反复出现（同一批里 ≥2 条就够刺眼）
        tails: dict[str, list[tuple[str, bool]]] = {}
        for folder, text, frozen in pool:
            parts = [part.strip() for part in re.split(r"[。；，\n]", str(text)) if part.strip()]
            if not parts:
                continue
            tail = parts[-1]
            if han(tail) >= CLOSING_TAIL_MIN_HAN and not re.search(r"\.[a-z]{2,4}\b", tail):
                tails.setdefault(tail, []).append((folder, frozen))
        for tail, holders in tails.items():
            folders = {folder for folder, _ in holders}
            if len(folders) > 1 and any(not frozen for _, frozen in holders):
                problems.append(
                    f"{side} 列有 {len(folders)} 条用同一句收尾（{tail}）："
                    "收尾要跟着这一条自己的内容写，别套模板；"
                    + "、".join(_frozen_mark(folder, frozen) for folder, frozen in holders))
        # 跨记录长公共块：平台 G12 会把这种当"套模板/重复"
        for (folder_a, text_a, frozen_a), (folder_b, text_b, frozen_b) in combinations(pool, 2):
            if frozen_a and frozen_b:
                continue
            length, block = longest_common_block(text_a, text_b)
            block_han = han(block)
            if length >= CROSS_BLOCK and block_han >= CROSS_BLOCK_HAN:
                problems.append(
                    f"{side} 列这两条的描述有 {length} 字公共块（{block[:18]}）："
                    f"{_frozen_mark(folder_a, frozen_a)} 与 {_frozen_mark(folder_b, frozen_b)} "
                    "要各写各的，平台的查重会按长片段判重复")
            elif length >= CROSS_BLOCK_HINT and block_han >= CROSS_BLOCK_HINT_HAN:
                warnings.append(
                    f"{side} 列 {folder_a} 与 {folder_b} 有 {length} 字公共块，"
                    "核一下是不是同一套说法")
        scores = [item.get(f"{side}分") for item in items if isinstance(item.get(f"{side}分"), int)]
        if len(scores) >= 5:
            top = sum(1 for score in scores if score == SCORE_MAX)
            ratio = top / len(scores)
            if ratio > FIVE_RATIO_WARN:
                warnings.append(f"{side} 列给了 {top}/{len(scores)} 个 5 分（{ratio:.0%}）："
                                "5 分只留给挑不出毛病的交付，回头逐条看每一侧是不是真没有可写的小问题")
    return problems, warnings


# ---------------------------------------------------------------- review

def review_rules(text: str, *, other_side_text: str, reason_text: str) -> list[dict]:
    rows: list[dict] = []
    # 2026-09-24：按整句（句号）切，不再按分号切。甲方样例的判断单位就是"一句话"——
    # 「问题出在写 store/eeg.ts 那次改动，……，交付按未完成记。」是一句，
    # 断成小句后再要求每小句都点名文件，只会把人逼回去写「改动在 X 与 Y」那种尾巴。
    for index, sentence in enumerate(re.split(r"[。\n]", str(text or "")), start=1):
        sentence = sentence.strip()
        if not sentence:
            continue
        reasons: list[str] = []
        if re.search(r"我(?!们)", sentence):
            reasons.append("出现第一人称，只写产物事实")
        if re.search(r"实测|复现|跑了一遍|走了一遍|试了一遍|验了一遍", sentence):
            reasons.append("写验收人自己的核对动作，改成产物事实")
        hits = sorted({term for term in R.RECORDING_TERMS if term in sentence})
        if hits:
            reasons.append("出现验收现场口径的词: " + "、".join(hits))
        machine = [phrase for phrase in MACHINE_PHRASES if phrase in sentence]
        if machine:
            reasons.append("出现内部核对口径的写法: " + "、".join(machine)
                           + "，改成验收人自己的一段话")
        process = [phrase for phrase in PROCESS_DESC_PHRASES if phrase in sentence]
        if process:
            reasons.append("出现过程维度的说法: " + "、".join(process)
                           + "，这一段只写交付本身")
        checklist = [phrase for phrase in CHECKLIST_PHRASES if phrase in sentence]
        if checklist:
            reasons.append("出现核对清单或跑题现场的说法: " + "、".join(checklist))
        method = [phrase for phrase in METHOD_PHRASES if phrase in sentence]
        if method:
            reasons.append("露出了验收方式: " + "、".join(method) + "，只写产品事实")
        ai = [phrase for phrase in AI_PHRASES if phrase in sentence]
        if ai:
            reasons.append("像 AI 写的词: " + "、".join(ai))
        meta = [phrase for phrase in META_OPENING_PHRASES if phrase in sentence]
        if META_OPENING_RE.search(sentence):
            meta.append(META_OPENING_RE.search(sentence).group(0)[-8:])
        if meta:
            reasons.append("把这条/这一版当主语: " + "、".join(meta))
        figure = [phrase for phrase in FIGURE_PHRASES if phrase in sentence]
        if figure:
            reasons.append("拟人化的比喻: " + "、".join(figure))
        cross = [phrase for phrase in CROSS_MACHINE_PHRASES if phrase in sentence]
        if cross:
            reasons.append("跨机器的场景: " + "、".join(cross) + "，改成「重新打开这条链接」")
        if CHECKLIST_LIST_RE.search(sentence):
            reasons.append("把核对场景列成了一串，改成用户看到的结果")
        # 问题句必须落到具体对象上：甲方样例里，
        # 「问题出在写 store/eeg.ts 那次改动」「stores/iot.ts 里存的坐标是按截短后的位数写入的」
        # 都点名了文件。只说「有一处缺口」而说不清在哪，读的人没法复查。
        if (any(phrase in sentence for phrase in GAP_MARKER_PHRASES)
                and not any(pattern.search(sentence) for pattern in EVIDENCE_PATTERNS)):
            reasons.append("问题句没有点名文件、命令、报错原文或实测数值，说不清缺口出在哪")
        for label, blob in (("对侧描述", other_side_text), ("GSB 理由", reason_text)):
            if not blob:
                continue
            length, block = longest_common_block(sentence, blob)
            # 公共块里要有成句的汉字才算重复：文件名、命令名这类纯 ASCII 片段
            # 是两侧都会点到的具体对象，口径与 side_problems 一致。
            if length >= REASON_OVERLAP_BLOCK and block_han(block) >= MIN_BLOCK_HAN:
                reasons.append(f"与{label}重复 {length} 字（{block[:14]}）")
        rows.append({"序": index, "句": sentence, "判定": "可疑" if reasons else "通过",
                     "原因": "；".join(reasons)})
    return rows


# ---------------------------------------------------------------- 子命令

def cmd_digest(args) -> None:
    parent = Path(args.parent).expanduser().resolve()
    tasks = C.select_tasks(parent, C.parse_range(args.range) if args.range else None)
    rows = []
    for task in tasks:
        if C.is_skipped(task):
            continue
        folder = task["子文件夹名称"]
        facts = C.read_json(C.task_paths(parent, folder)["verify"] / R.FACTS_NAME, {}) or {}
        integrity = load_integrity(parent, folder)
        entry = {"编号": task["编号"], "folder": folder,
                 "prompt": C.prompt_for_side(task),
                 "需求点": [s for s in re.split(r"[。；\n]", C.prompt_for_side(task)) if len(s) >= 6]}
        for side in SIDES:
            data = facts.get(side, {})
            events = R._raw_trace_events(parent, folder, side)
            commands: list[dict] = []
            for event in events:
                command = str(event.get("command") or "")
                if not command or not R.VERIFY_COMMAND_RE.search(command):
                    continue
                commands.append({"事件ID": event.get("id"), "命令": command[:160],
                                 "结果": "失败" if event.get("error") else "通过"})
            failures = [{"事件ID": event.get("id"), "工具": event.get("tool"),
                         "对象": str(event.get("path") or event.get("command") or "")[:120]}
                        for event in events if event.get("error")]
            entry[side] = {
                "改过的文件": [f.get("path") for f in (data.get("diff") or {}).get("files", [])],
                "diff": (data.get("diff") or {}).get("shortstat", ""),
                "验证命令": commands[:12],
                "报错事件": failures[:8],
                "启动复核": {k: v for k, v in (data.get("startup") or {}).items()
                             if k in ("listening", "ready_seconds", "startup_failed", "failed_reason")},
                "构建复核": build_failure(facts, side),
                "未实现需求": declared_missing_requirements(integrity.get(side) or {}),
                "代码核对未命中": audit_missing_requirements(parent, folder, side),
                "自述摘要": _last_assistant_text(parent, folder, side)[:240],
            }
        rows.append(entry)
    C.print_json({"parent": str(parent), "rows": rows})


def cmd_brief(args) -> None:
    """写描述前的素材卡：只给交付事实，不给探针的检查项。

    2026-09-24 甲方打回「启动后端口正常监听。刷新重进、连点两次生成与空态触发检测时」这类写法，
    根源是照着探针的检查项写描述。这里按侧给出：题面的需求点、这一侧产物里真改过的文件、
    轨迹里落过笔的文件（平台按这个核「描述与轨迹对应不上」），以及写的时候不能出现的写法。
    """
    parent = Path(args.parent).expanduser().resolve()
    tasks = C.select_tasks(parent, C.parse_range(args.range) if args.range else None)
    rows = []
    for task in tasks:
        if C.is_skipped(task):
            continue
        folder = task["子文件夹名称"]
        facts = R.load_facts(parent, folder) or {}
        integrity = load_integrity(parent, folder)
        reason = R.load_reason(parent, folder) or {}
        entry = {"编号": task["编号"], "folder": folder, "结论": reason.get("结论", ""),
                 "需求点": [part.strip() for part in re.split(r"[。；\n]", C.prompt_for_side(task))
                          if len(part.strip()) >= 6]}
        for side in SIDES:
            data = facts.get(side) or {}
            files = [str(item.get("path") or "") for item in (data.get("diff") or {}).get("files", [])]
            edited, _seen = trace_file_state(parent, folder, side)
            entry_probe = ((C.read_json(probe_path(parent, folder), {}) or {}).get(side) or {})
            entry[side] = {
                "产物里改过的文件": files,
                "轨迹里落过笔的文件": sorted(edited),
                "打分": (integrity.get(side) or {}).get("打分", ""),
                "运行失败": runtime_failure_reasons(side, facts),
                "启动复核": {k: v for k, v in (data.get("startup") or {}).items()
                             if k in ("listening", "ready_seconds", "startup_failed",
                                      "page_error", "failed_reason")},
                "构建复核": build_failure(facts, side),
                "未实现需求": declared_missing_requirements(integrity.get(side) or {}),
                "代码核对未命中": audit_missing_requirements(parent, folder, side),
                # 写描述时的观察值来源：反例里的实测结果，翻成人话写进去，别抄整段界面原文
                "反例观察": [{"场景": case.get("场景"), "观察": case.get("观察")}
                            for case in (entry_probe.get("反例") or []) if isinstance(case, dict)],
                "控制台报错": entry_probe.get("控制台报错") or [],
            }
        rows.append(entry)
    C.print_json({
        "parent": str(parent),
        "提醒": [
            "描述只写交付本身：一句交付结论 + 顺着需求点说做成什么样，非 5 分再补一句"
            "「问题出在哪次改动 / 哪个文件，什么条件下，用户看到什么」。通常是两句话、80 到 260 汉字。",
            "5 分表示挑不出毛病：描述里不许出现任何缺口。反例观察里有报错、没变化、超时、"
            "空态缺说明这些不好的证据，就别给 5 分，往下调一档再写。",
            "观察值要写成像人话的实测结果（按钮计数从 2 个回落到 1 个、地平线以上共 40 颗），"
            "不要整段抄界面上的原文。",
            "不要把探针的检查项写进去：刷新重进、连点两次、空态触发、端口正常监听、返回码这些"
            "都是我们核对用的；也不要写探针的动作原文（清掉浏览器存储再进页面），"
            "场景要写成「在什么条件下、用户看到什么」。",
            "点到文件必须是这一侧'产物里改过的文件'里的，写对侧改的文件平台会判描述与轨迹不符。",
            "判分用 verify/round-1.integrity-probe.json 的反例：挑出毛病就往下调档，"
            "反例本身不要抄进描述。",
            "5 分默认不给：需求逐条对得上、边界也没留下问题才给，且要在核对依据里写清对过什么。"
            "一列里 5 分超过四成，回头逐条重看。",
            "启动失败、页面空白或最终构建不通过时，完整性不得超过 3 分；"
            "没有形成可用结果时优先打 2 分。这些运行失败必须在对应侧描述正文里写出来，"
            "只说功能缺口而不提启动或构建失败会被硬拦。",
            "提示词里有明确要求没有实现时，不得超过 3 分。确认缺项后写入 round-1.integrity.json "
            "对应侧的「未实现需求」，每条写清楚题面里的原始要求。",
        ],
        "rows": rows,
    })


def _last_assistant_text(parent: Path, folder: str, side: str) -> str:
    path = C.side_dir(parent, folder, side, "traces") / "round-1.jsonl"
    if not path.exists():
        return ""
    last = ""
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            row = json.loads(line)
        except Exception:
            continue
        content = (row.get("message") or {}).get("content")
        if not isinstance(content, list):
            continue
        for item in content:
            if isinstance(item, dict) and item.get("type") == "text":
                text = str(item.get("text") or "").strip()
                if text:
                    last = text
    return last


def _collect_items(parent: Path, tasks: list[dict]) -> list[dict]:
    items = []
    for task in tasks:
        folder = task["子文件夹名称"]
        data = load_integrity(parent, folder)
        items.append({"编号": task["编号"], "folder": folder,
                      "frozen": C.is_frozen(parent, folder),
                      "A": str((data.get("A") or {}).get("描述") or ""),
                      "B": str((data.get("B") or {}).get("描述") or ""),
                      "A分": (data.get("A") or {}).get("打分"),
                      "B分": (data.get("B") or {}).get("打分")})
    return items


def cmd_todo(args) -> None:
    parent = Path(args.parent).expanduser().resolve()
    tasks = [t for t in C.select_tasks(parent, C.parse_range(args.range) if args.range else None)
             if not C.is_skipped(t)]
    missing, blocked = [], []
    for task in tasks:
        folder = task["子文件夹名称"]
        if C.is_frozen(parent, folder):
            continue
        data = load_integrity(parent, folder)
        if not data.get("A") or not data.get("B"):
            missing.append({"编号": task["编号"], "folder": folder, "原因": "还没有完整性打分与描述"})
            continue
        hard, _ = record_problems(parent, folder, require_review=False)
        if hard:
            blocked.append({"编号": task["编号"], "folder": folder, "问题": hard[:4]})
    payload = {"parent": str(parent), "missing": missing, "blocked": blocked,
               "counts": {"missing": len(missing), "blocked": len(blocked)}}
    if args.execute:
        C.write_json(parent / "runs" / "integrity-todo.json", payload)
    C.print_json(payload)


def cmd_check(args) -> None:
    parent = Path(args.parent).expanduser().resolve()
    tasks = [t for t in C.select_tasks(parent, C.parse_range(args.range) if args.range else None)
             if not C.is_skipped(t)]
    rows = []
    for task in tasks:
        folder = task["子文件夹名称"]
        hard, warn = record_problems(parent, folder)
        data = load_integrity(parent, folder)
        rows.append({"编号": task["编号"], "folder": folder,
                     "A": (data.get("A") or {}).get("打分"),
                     "B": (data.get("B") or {}).get("打分"),
                     "问题": hard, "提示": warn})
    # 批级比对用**整批**（含已提交的），不管 --range 只查了哪几条：平台是按整账号
    # 已交付数据查重的，只跑一段编号会把参照物漏掉（2026-10-05 ft10060 的教训）。
    whole = [t for t in C.select_tasks(parent, None) if not C.is_skipped(t)]
    batch_problems, batch_warnings = cross_record_problems(_collect_items(parent, whole))
    C.print_json({"parent": str(parent), "rows": rows,
                  "batch_problems": batch_problems, "batch_warnings": batch_warnings,
                  "ok": not batch_problems and all(not row["问题"] for row in rows)})


PROBE_NAME = "round-1.integrity-probe.json"

# 边界输入这一档按项目类型给：画布类应用试超范围尺寸，PDF 阅读器试缩放上下限
BOUNDARY_JS = """
async () => {
  const out = {步骤: [], 报错: []};
  const byText = (selector, text) => Array.from(document.querySelectorAll(selector))
    .find(node => (node.textContent || '').includes(text));
  const editor = document.querySelector('.canvas-wrapper, .canvas-area');
  if (editor) {
    const input = document.querySelector('.header-toolbar .el-input-number input')
      || document.querySelector('.canvas-size input');
    const apply = byText('.header-toolbar button, .canvas-size button', '应用');
    if (input && apply) {
      input.value = '999';
      input.dispatchEvent(new Event('input', {bubbles: true}));
      input.dispatchEvent(new Event('change', {bubbles: true}));
      await new Promise(r => setTimeout(r, 300));
      apply.click();
      await new Promise(r => setTimeout(r, 800));
      out.步骤.push('把画布宽度填成 999 毫米再点应用');
      out.观察 = document.querySelector('.canvas-info') ? document.querySelector('.canvas-info').innerText.replace(/\\s+/g,' ').slice(0,120) : '';
      return out;
    }
    out.报错.push('没找到画布尺寸输入框');
    return out;
  }
  const viewer = document.querySelector('.pdf-viewer');
  if (viewer) {
    const sample = byText('.toolbar__sample-btn', '示例二')
      || document.querySelector('.toolbar__sample-btn');
    if (sample) { sample.click(); await new Promise(r => setTimeout(r, 2500)); }
    const fit = document.querySelector('button[title="适合宽度"]');
    const zoom = document.querySelector('button[title="放大"]');
    if (fit) { fit.click(); await new Promise(r => setTimeout(r, 800)); }
    for (let i = 0; i < 5 && zoom; i++) { zoom.click(); await new Promise(r => setTimeout(r, 250)); }
    if (fit) { fit.click(); await new Promise(r => setTimeout(r, 800)); }
    out.步骤.push('打开示例文档后连点放大再回到适合宽度');
    const z = document.querySelector('.toolbar__zoom-value');
    out.观察 = z ? `缩放读数 ${z.innerText.trim()}` : '';
    return out;
  }
  out.报错.push('既不是画布应用也不是阅读器，无法做边界反例');
  return out;
}
"""


def _probe_markers(page) -> dict:
    return page.evaluate("""() => ({
      editor: !!document.querySelector('.canvas-wrapper, .canvas-area'),
      viewer: !!document.querySelector('.pdf-viewer'),
      elements: document.querySelectorAll('.canvas-element').length,
      layers: document.querySelectorAll('.layer-item').length,
      pages: document.querySelectorAll('.pdf-page-wrapper, .pdf-page').length,
      rootText: (document.body.innerText || '').replace(/\\s+/g, ' ').slice(0, 120),
    })""")


def probe_side(parent: Path, task: dict, side: str, *, execute: bool) -> dict:
    import gsb_recorder as REC
    from playwright.sync_api import sync_playwright

    folder = task["子文件夹名称"]
    plan = C.read_json(C.task_paths(parent, folder)["verify"] / "recording-plan.json", {}) or {}
    serve_cmd = str(plan.get("serve_cmd") or "").strip()
    entry: dict = {"folder": folder, "side": side, "反例": [], "报错": []}
    if not serve_cmd:
        entry["error"] = "没有录制方案，起不了服务"
        return entry
    if not execute:
        entry["dry_run"] = True
        return entry
    workspace = C.task_paths(parent, folder)[f"workspace{side}"]
    port = REC.free_port(C.SIDE_PORT_BASE[side] + int(task["编号"]))
    url = str(plan.get("url") or f"http://127.0.0.1:{port}/").replace("{port}", str(port))
    command = f"cd {shlex.quote(str(workspace))} && {serve_cmd.replace('{port}', str(port))}"
    process = subprocess.Popen(["bash", "-lc", command], cwd=str(workspace),
                               stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT,
                               start_new_session=True)
    errors: list[str] = []
    try:
        if not REC.wait_for_port(port, timeout=150):
            entry["error"] = "服务没起来（端口没监听）"
            return entry
        steps = plan.get("steps") or []
        with sync_playwright() as play:
            browser = play.chromium.launch(headless=True)
            context = browser.new_context(viewport={"width": 1280, "height": 720})
            page = context.new_page()
            page.on("console", lambda m: errors.append(f"{m.type}: {m.text[:120]}")
                    if m.type == "error" else None)
            page.on("pageerror", lambda e: errors.append(f"pageerror: {str(e)[:120]}"))

            def run_steps() -> None:
                for step in steps:
                    try:
                        REC._run_step(page, step)
                    except Exception:  # noqa: BLE001 - 反例只记观察，不因一步失败中断
                        pass
                    page.wait_for_timeout(500)

            # 反例一：跑一遍演示动作，刷新后重进，看状态与画面还在不在
            page.goto(url, wait_until="load", timeout=60000)
            page.wait_for_timeout(1500)
            run_steps()
            before = _probe_markers(page)
            page.reload(wait_until="load")
            page.wait_for_timeout(2000)
            after = _probe_markers(page)
            entry["反例"].append({
                "场景": "跑完演示动作后刷新重进",
                "动作": "按录制方案走一遍，然后重新加载页面",
                "观察": (f"刷新前元件 {before['elements']} 个 / 图层 {before['layers']} 条 / 页面 "
                        f"{before['pages']} 个，刷新后 {after['elements']} / {after['layers']} / "
                        f"{after['pages']}，页面仍能渲染：{after['rootText'][:60]}"),
            })

            # 反例二：同一串动作连做两遍，看会不会重复叠加或报错
            page.goto(url, wait_until="load", timeout=60000)
            page.wait_for_timeout(1500)
            run_steps()
            once = _probe_markers(page)
            run_steps()
            twice = _probe_markers(page)
            entry["反例"].append({
                "场景": "同一串操作连着做两遍",
                "动作": "把录制方案的步骤连跑两轮",
                "观察": (f"第一轮后元件 {once['elements']} 个 / 页面 {once['pages']} 个，第二轮后 "
                        f"{twice['elements']} / {twice['pages']}，期间控制台报错 {len(errors)} 条"),
            })

            # 反例三：空态与超范围输入
            page.goto(url, wait_until="load", timeout=60000)
            page.wait_for_timeout(1500)
            boundary = page.evaluate(BOUNDARY_JS)
            entry["反例"].append({
                "场景": "空态下给超范围或边界输入",
                "动作": "；".join(boundary.get("步骤") or []) or "（没有可用的边界动作）",
                "观察": (boundary.get("观察") or "")[:160]
                + (f"；报错：{'; '.join(boundary.get('报错') or [])}" if boundary.get("报错") else ""),
            })
            context.close()
            browser.close()
        entry["控制台报错"] = errors[:10]
    finally:
        try:
            os.killpg(os.getpgid(process.pid), signal.SIGTERM)
        except Exception:
            pass
        time.sleep(1)
    return entry


def cmd_probe(args) -> None:
    parent = Path(args.parent).expanduser().resolve()
    tasks = [t for t in C.select_tasks(parent, C.parse_range(args.range) if args.range else None)
             if not C.is_skipped(t)]
    sides = SIDES if args.side == "both" else (args.side,)
    rows = []
    for task in tasks:
        folder = task["子文件夹名称"]
        path = C.task_paths(parent, folder)["verify"] / PROBE_NAME
        payload = C.read_json(path, {}) or {}
        changed = False
        for side in sides:
            entry = probe_side(parent, task, side, execute=args.execute)
            payload[side] = entry
            changed = True
            rows.append(entry)
            print(f"[{folder}-{side}] 反例 {len(entry.get('反例') or [])} 条；"
                  f"报错 {entry.get('error') or '无'}", flush=True)
        if args.execute and changed:
            C.write_json(path, payload)
    C.print_json({"parent": str(parent), "execute": bool(args.execute),
                  "rows": rows[:60], "ok": all(not row.get("error") for row in rows)})


def _one_line(value: object, limit: int = 160) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip()[:limit]


def probe_entry_from_snapshot(side: str, snap: dict) -> dict:
    """把一次真实跑题的浏览器快照翻成 5 分判定要用的反例记录。

    快照由探针脚本产出（服务是否起来、页面根节点、控制台报错、刷新重进、连点两次、
    边界与空态）。这里只做搬运与规范化，不新增观察，也不替产品说话。
    """
    probes = snap.get("probes") or {}
    entry: dict = {"side": side, "反例": [], "控制台报错": []}
    reload_probe = probes.get("reload") or {}
    entry["反例"].append({
        "场景": "重新打开页面",
        "动作": "刷新后重进，看状态与画面还在不在",
        "观察": _one_line(
            ("页面根节点可见" if snap.get("root_visible") else "页面根节点不可见")
            + f"；本地存储 {reload_probe.get('storage_keys') or []}；"
            + f"页面开头：{reload_probe.get('body_head') or snap.get('title') or ''}"),
    })
    repeat = probes.get("repeat_click") or []
    repeat2 = probes.get("repeat_click_second") or []
    entry["反例"].append({
        "场景": "同一操作连着做两遍",
        "动作": "把主入口连点两次，看会不会重复叠加或报错",
        "观察": _one_line(
            f"第一次命中 {repeat}；第二次命中 {repeat2}；"
            f"连点后的提示：{snap.get('visible_warnings_after_click') or []}"),
    })
    extremes = probes.get("range_extremes") or []
    empty_probe = probes.get("empty_state") or {}
    entry["反例"].append({
        "场景": "空态与超范围输入",
        "动作": "把数值推到上下限，再看空态与越界提示",
        "观察": _one_line(
            f"边界结果 {extremes}；越界提示 {snap.get('visible_warnings_after_extremes') or []}；"
            f"空态页面：{empty_probe.get('body') or empty_probe.get('storage_keys') or ''}"),
    })
    console = [str(item) for item in (snap.get("console_errors") or [])]
    console += [str(item) for item in (snap.get("console_errors_after_extremes") or [])]
    for item in console:
        if item not in entry["控制台报错"]:
            entry["控制台报错"].append(item)
    entry["服务起来"] = bool(snap.get("server_up"))
    entry["根节点可见"] = bool(snap.get("root_visible"))
    entry["来源"] = str(snap.get("url") or "")
    return entry


def cmd_probe_import(args) -> None:
    """从原始浏览器快照目录导入反例记录（甲方 2026-09-24：5 分要有真跑过的反例）。"""
    parent = Path(args.parent).expanduser().resolve()
    source = Path(args.source).expanduser().resolve()
    tasks = [t for t in C.select_tasks(parent, C.parse_range(args.range) if args.range else None)
             if not C.is_skipped(t)]
    rows = []
    for task in tasks:
        folder = task["子文件夹名称"]
        path = C.task_paths(parent, folder)["verify"] / PROBE_NAME
        payload = C.read_json(path, {}) or {}
        changed = False
        for side in (SIDES if args.side == "both" else (args.side,)):
            snap_path = source / f"{folder}-{side}.json"
            snap = C.read_json(snap_path, {}) or {}
            if not snap:
                rows.append({"folder": folder, "side": side, "导入": False,
                             "原因": f"没有找到 {snap_path.name}"})
                continue
            payload[side] = probe_entry_from_snapshot(side, snap)
            changed = True
            rows.append({"folder": folder, "side": side, "导入": True,
                         "反例": len(payload[side]["反例"]),
                         "控制台报错": len(payload[side]["控制台报错"])})
        if args.execute and changed:
            C.write_json(path, payload)
    C.print_json({"parent": str(parent), "source": str(source), "execute": bool(args.execute),
                  "rows": rows[:80], "ok": all(row.get("导入") for row in rows)})


def cmd_review(args) -> None:
    parent = Path(args.parent).expanduser().resolve()
    tasks = [t for t in C.select_tasks(parent, C.parse_range(args.range) if args.range else None)
             if not C.is_skipped(t)]
    rows = []
    for task in tasks:
        folder = task["子文件夹名称"]
        data = load_integrity(parent, folder)
        reason = R.load_reason(parent, folder)
        reason_text = str((reason or {}).get("理由") or "")
        payload: dict = {"编号": task["编号"], "folder": folder}
        total = 0
        for side in SIDES:
            text = str((data.get(side) or {}).get("描述") or "")
            other = str((data.get("B" if side == "A" else "A") or {}).get("描述") or "")
            detail = review_rules(text, other_side_text=other, reason_text=reason_text)
            suspicious = [row for row in detail if row["判定"] == "可疑"]
            total += len(suspicious)
            payload[side] = {"描述": text, "句数": len(detail),
                             "可疑句数": len(suspicious), "可疑句": suspicious[:6]}
        payload["可疑句数"] = total
        if args.execute:
            C.write_json(review_path(parent, folder), payload)
        rows.append(payload)
    C.print_json({"parent": str(parent), "execute": bool(args.execute),
                  "rows": rows, "ok": all(not row["可疑句数"] for row in rows),
                  "总计可疑句": sum(row["可疑句数"] for row in rows)})


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="CC GSB 交付完整性打分与描述")
    sub = parser.add_subparsers(dest="command", required=True)
    digest = sub.add_parser("digest")
    digest.add_argument("--parent", required=True)
    digest.add_argument("--range", default="")
    brief = sub.add_parser("brief")
    brief.add_argument("--parent", required=True)
    brief.add_argument("--range", default="")
    todo = sub.add_parser("todo")
    todo.add_argument("--parent", required=True)
    todo.add_argument("--range", default="")
    todo.add_argument("--execute", action="store_true")
    review = sub.add_parser("review")
    review.add_argument("--parent", required=True)
    review.add_argument("--range", default="")
    review.add_argument("--execute", action="store_true")
    check = sub.add_parser("check")
    check.add_argument("--parent", required=True)
    check.add_argument("--range", default="")
    probe = sub.add_parser("probe")
    probe.add_argument("--parent", required=True)
    probe.add_argument("--range", default="")
    probe.add_argument("--side", choices=("A", "B", "both"), default="both")
    probe.add_argument("--execute", action="store_true")
    probe_import = sub.add_parser("probe-import")
    probe_import.add_argument("--parent", required=True)
    probe_import.add_argument("--range", default="")
    probe_import.add_argument("--side", choices=("A", "B", "both"), default="both")
    probe_import.add_argument("--from", dest="source", required=True,
                              help="原始浏览器快照目录，文件名形如 <folder>-<side>.json")
    probe_import.add_argument("--execute", action="store_true")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    {"digest": cmd_digest, "todo": cmd_todo, "review": cmd_review,
     "check": cmd_check, "probe": cmd_probe, "brief": cmd_brief,
     "probe-import": cmd_probe_import}[args.command](args)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
