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
                   "分辨率", "帧率", "清晰度", "画质", "像素", "验收"]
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


def han_count(text: str) -> int:
    return len(re.findall(r"[\u4e00-\u9fff]", text))


def reason_path(parent: Path, folder: str) -> Path:
    return C.task_paths(parent, folder)["verify"] / "round-1.reason.json"


def load_reason(parent: Path, folder: str) -> dict:
    return C.read_json(reason_path(parent, folder), {}) or {}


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
        brief = {
            "编号": task["编号"],
            "folder": folder,
            "prompt": C.prompt_for_side(task),
            "写前必读": [
                "结论只能是 A 更好 / Same / B 更好",
                f"理由 {MIN_HAN} 到 {MAX_HAN} 个汉字，A、B 都要分别写好与不好，最后写为什么这样权衡",
                "至少落到一处具体文件名、命令、报错原文或界面元素",
                "不许出现中文引号、书名号、破折号、省略号、星号、反引号",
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
            ],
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
    return forbidden_style_problems(str(text))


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
        problems = check_one(text, verdict)
        problems.extend(f"备注：{p}" for p in check_note(str(reason.get("备注", ""))))
        report.append({"folder": folder, "han": han_count(text),
                       "verdict": verdict, "problems": problems})
        items.append({"folder": folder, "理由": text})
    batch = cross_record_problems(items) if len(items) >= 2 else []
    C.print_json({"parent": str(parent), "rows": report, "batch_problems": batch,
                  "ok": not any(r["problems"] for r in report) and not batch})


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
    return parser


def main() -> None:
    args = build_parser().parse_args()
    try:
        {"brief": cmd_brief, "check": cmd_check}[args.command](args)
    except C.GsbError as exc:
        C.die(str(exc))


if __name__ == "__main__":
    main()
