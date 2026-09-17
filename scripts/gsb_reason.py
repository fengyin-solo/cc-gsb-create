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
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import gsb_common as C  # noqa: E402

VERDICTS = {"A 更好", "Same", "B 更好"}
MIN_HAN, MAX_HAN = 200, 600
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

# 跑题环境是 harness 的事，不是两次模型运行的差异
HARNESS_TERMS = ["容器里", "容器内", "容器中", "容器环境", "镜像里", "镜像内", "镜像环境",
                 "宿主机", "挂载", "跑题脚本", "跑题环境", "跑题过程", "网关", "env-file", ".claude"]
HARNESS_EN_WORDS = ["docker", "container", "harness"]
HARNESS_EN_PATTERNS = [(word, _word(word)) for word in HARNESS_EN_WORDS]

# 轨迹里的机械统计：一看就是对着文件数出来的，不许进文案
TRACE_METRIC_TERMS = ["工具调用", "调用次数", "失败调用", "工具次数", "事件数", "轨迹",
                      "jsonl", "session_id", "SessionID", "token"]
TRACE_METRIC_PATTERNS = [
    (re.compile(r"\d+\s*次(工具)?调用"), "轨迹里的调用次数"),
    (re.compile(r"\d+\s*次失败"), "轨迹里的失败次数"),
    (re.compile(r"\d+\s*个事件"), "轨迹里的事件条数"),
    (re.compile(r"\d+\s*(个)?\s*tokens?\b", re.IGNORECASE), "轨迹里的 token 数"),
]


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
    re.compile(r"[A-Za-z0-9_\-/]+\.(tsx?|jsx?|vue|py|go|java|json|md|css|scss|html|sh|sql|yml|yaml)\b"),
    re.compile(r"\b(npm|pnpm|yarn|go|cargo|python3?|pytest|vite|docker)\s+[a-z\-]+"),
    re.compile(r"(Error|error|Exception|failed|Traceback|exit code|EADDRINUSE|ModuleNotFound)"),
]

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
    return problems


# ---------------------------------------------------------------- 逐句复核

def split_sentences(text: str) -> list[str]:
    return [part.strip() for part in re.split(r"[。；\n]", str(text)) if part.strip()]


def review_by_rules(text: str, blob: str) -> list[dict]:
    """规则模式：第一人称、核对与走查动作、验收口径、素材外的具体对象。"""
    rows = []
    for index, sentence in enumerate(split_sentences(text), start=1):
        reasons: list[str] = []
        for pattern, message in NARRATION_PATTERNS:
            found = pattern.search(sentence)
            if found:
                reasons.append(f"{message}（命中 {found.group(0)}）")
        hits = sorted({term for term in RECORDING_TERMS if term in sentence})
        if hits:
            reasons.append("出现验收现场口径的词: " + "、".join(hits))
        missing = sorted({token for token in anchor_evidence_tokens(sentence)
                          if not token_in_anchors(token, blob)})
        if missing:
            reasons.append("素材里找不到出处: " + "、".join(missing[:3]))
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
- 容器、镜像、挂载、网关这类跑题环境词；
- 工具调用次数、失败次数、事件条数、token、session id 这类机械统计；
- 素材里找不到出处的具体文件名、命令或报错。

只有能从上面三处素材推出来的句子才算通过。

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
        rows = review_by_rules(text, blob)
    suspicious = [row for row in rows if row["判定"] != "通过"]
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
            "写前必读": [
                "结论只能是 A 更好 / Same / B 更好",
                f"理由 {MIN_HAN} 到 {MAX_HAN} 个汉字，A、B 都要分别写好与不好，最后写为什么这样权衡",
                "至少落到一处具体文件名、命令、报错原文或界面元素",
                "不许出现中文引号、书名号、破折号、省略号、星号、反引号",
                "素材只有三处：两次模型运行的轨迹行为线索、A/B 产物 diff、启动复核结果"
                "（哪条启动命令、有没有监听、报错原文）。录屏是验收取证，不是素材",
                "不许写自己怎么核对、怎么复现、怎么点界面：第一人称、实测、重新拉一份、"
                "跑了一遍、打开页面、界面上点了哪一步这类都不写，直接写产物本身的事实",
                "只写 A、B 两次模型运行的产物与过程差异；录屏、录制时长、分辨率、帧率、"
                "演示步骤路径、页面无报错这些验收现场读数一律不许出现",
                "跑题环境也不许写：容器、镜像、宿主机、挂载、网关、env-file、跑题脚本都是 harness 的词。"
                "装依赖失败就写它跑了什么、报了什么错，例如 A 装依赖时 ensurepip 没装起来、找不到 pip，"
                "不要写在哪跑",
                "过程写成发生了什么：卡在哪个文件、试了什么、失败成什么样；"
                "线索里的工具调用次数、失败次数、事件条数、token、session id 只当参考，不许抄进文案",
                "某一侧产物起不来就照实写，写成产物的性质：哪条启动命令、报了什么错、"
                "用户会遇到什么；不许写验收或录制时启动失败，也不许替它修好再跑",
                "口吻像人在说话：先说用户看到什么变化、哪里坏了，再点两边的差异；"
                "不要逐项罗列属性名、类名、函数名和 px 值，每 100 汉字里的代码标识不超过 4 个，"
                "不要反复用 A 在……；B 只在…… 这种对仗句，也别用处于、从而、进而这类书面词",
                "不要比喻和行业黑话：把门关上、踩坑、翻车、临门一脚、链路、闭环、赋能这类都不写，"
                "直接说哪一步失败、用户会碰到什么结果",
                "能用中文就用中文：page_error 写页面报错、console 写控制台；文件名、命令、"
                "报错原文、代码标识与结论枚举 Same 保留原样",
                "每个数字与结论都要能在事实卡或产物里找到出处",
                "在 reason.json 里写明 依据 字段，取值是下面这些锚点编号；理由里出现的文件名"
                "与命令必须能在引用的锚点里找到，check 会逐条核",
                "写完先跑 gsb_reason.py check，再跑 gsb_reason.py review 做逐句复核，"
                "提交前必须有一份可疑句为 0 的 verify/round-1.reason-review.json",
            ],
            "可用锚点": {key: str((value or {}).get("text", ""))[:300]
                       for key, value in sorted(anchors.items())},
            "正反例": {
                "反例": [
                    "从远端重新拉一份 A 的代码，起后端一切正常，登录能拿到凭证，"
                    "界面上提交一个只差大小写和空格的名字会并到已有分类。",
                    "我拿一个真会遇到的场景试了两边：在稍后阅读页上把本地存的凭证弄失效，再刷新页面。",
                    "实测先选中 Design 再点最近收藏第一条，筛选被清空、列表回到 12 条全量。",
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

def forbidden_style_problems(text: str) -> list[str]:
    """录屏读数与能写成中文的英文词：理由和备注都不许出现。"""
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
    for pattern, label in RECORDING_PATTERNS:
        found = pattern.search(text)
        if found:
            problems.append(f"{label}: {found.group(0).strip()}")
    metrics = sorted({term for term in TRACE_METRIC_TERMS if term.lower() in text.lower()})
    if metrics:
        problems.append(f"出现轨迹里的机械统计（改成具体事件描述）: {'、'.join(metrics)}")
    for pattern, label in TRACE_METRIC_PATTERNS:
        found = pattern.search(text)
        if found:
            problems.append(f"{label}: {found.group(0).strip()}")
    for pattern, suggestion in EN_TERM_HINTS:
        found = pattern.search(text)
        if found:
            problems.append(f"出现可用中文表达的英文词: {found.group(0)}（建议写 {suggestion}）")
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
    """备注比理由宽松：不卡长度与证据，但同样不许写录屏、不许中英混用。"""
    if not str(text or "").strip():
        return []
    problems = forbidden_style_problems(str(text))
    for pattern, message in NARRATION_PATTERNS:
        found = pattern.search(str(text))
        if found:
            problems.append(f"{message}（命中 {found.group(0)}）")
            break
    return problems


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
    for pattern, message in NARRATION_PATTERNS:
        found = pattern.search(text)
        if found:
            problems.append(f"{message}（命中 {found.group(0)}）")
    if not any(pattern.search(text) for pattern in EVIDENCE_PATTERNS):
        problems.append("没有任何具体文件名、命令或报错原文")
    if verdict == "Same" and han < 260:
        problems.append("Same 的说明太短，要写清等价点与相互抵消的优劣")
    if "A" not in text or "B" not in text:
        problems.append("没有分别写 A 与 B")
    return problems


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
    seen: dict[str, str] = {}
    for item in items:
        for sentence in re.split(r"[。；\n]", item["理由"]):
            sentence = sentence.strip()
            if len(sentence) < 12:
                continue
            if sentence in seen and seen[sentence] != item["folder"]:
                problems.append(f"整句在两条记录里重复: {sentence[:30]}")
            seen[sentence] = item["folder"]
    return problems


def cmd_check(args) -> None:
    parent = Path(args.parent).expanduser().resolve()
    tasks = C.select_tasks(parent, C.parse_range(args.range) if args.range else None)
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
        problems = check_reason(parent, folder, text, verdict, reason.get("依据"))
        problems.extend(f"备注：{p}" for p in check_note(str(reason.get("备注", ""))))
        problems.extend(review_problems(parent, folder))
        report.append({"folder": folder, "han": han_count(text),
                       "verdict": verdict, "problems": problems})
        items.append({"folder": folder, "理由": text})
    batch = cross_record_problems(items) if len(items) >= 2 else []
    C.print_json({"parent": str(parent), "rows": report, "batch_problems": batch,
                  "ok": not any(r["problems"] for r in report) and not batch})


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
            "模型复核备注": record["模型复核备注"],
        })
    C.print_json({"parent": str(parent), "execute": bool(args.execute), "rows": results,
                  "ok": all(not row["可疑句数"] for row in results)})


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
    review = sub.add_parser("review")
    review.add_argument("--parent", required=True)
    review.add_argument("--range", default="")
    review.add_argument("--execute", action="store_true")
    review.add_argument("--llm", action="store_true", help="用网关里的模型做逐句复核，缺 key 时退回规则模式")
    review.add_argument("--key-file", default="", help="网关 key 文件，默认用 skill 里的默认路径")
    return parser


def main() -> None:
    args = build_parser().parse_args()
    try:
        {"brief": cmd_brief, "check": cmd_check, "review": cmd_review}[args.command](args)
    except C.GsbError as exc:
        C.die(str(exc))


if __name__ == "__main__":
    main()
