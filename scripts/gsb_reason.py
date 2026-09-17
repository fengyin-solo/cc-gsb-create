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
EVIDENCE_PATTERNS = [
    re.compile(r"[A-Za-z0-9_\-/]+\.(tsx?|jsx?|vue|py|go|java|json|md|css|scss|html|sh|sql|yml|yaml)\b"),
    re.compile(r"\b(npm|pnpm|yarn|go|cargo|python3?|pytest|vite|docker)\s+[a-z\-]+"),
    re.compile(r"(Error|error|Exception|failed|Traceback|exit code|EADDRINUSE|ModuleNotFound)"),
]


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
                "每个数字与结论都要能在事实卡或产物里找到出处",
            ],
            "A": {
                "session_id": facts.get("A", {}).get("session_id", ""),
                "permalink": facts.get("A", {}).get("permalink", ""),
                "diff": facts.get("A", {}).get("diff", {}),
                "trace": facts.get("A", {}).get("trace_summary", {}),
                "recording": facts.get("A", {}).get("recording", {}),
            },
            "B": {
                "session_id": facts.get("B", {}).get("session_id", ""),
                "permalink": facts.get("B", {}).get("permalink", ""),
                "diff": facts.get("B", {}).get("diff", {}),
                "trace": facts.get("B", {}).get("trace_summary", {}),
                "recording": facts.get("B", {}).get("recording", {}),
            },
        }
        if args.execute:
            C.write_json(C.task_paths(parent, folder)["verify"] / "round-1.reason-brief.json", brief)
        emitted.append(brief)
    C.print_json({"parent": str(parent), "execute": args.execute, "count": len(emitted),
                  "briefs": emitted if args.verbose else [b["编号"] for b in emitted]})


# ---------------------------------------------------------------- check

def check_one(text: str, verdict: str) -> list[str]:
    problems: list[str] = []
    if verdict not in VERDICTS:
        problems.append(f"结论取值不合法: {verdict or '(空)'}")
    han = han_count(text)
    if han < MIN_HAN:
        problems.append(f"只有 {han} 个汉字，少于 {MIN_HAN}")
    if han > MAX_HAN:
        problems.append(f"有 {han} 个汉字，超过 {MAX_HAN}")
    hit = sorted({ch for ch in FORBIDDEN if ch in text})
    if hit:
        problems.append(f"出现禁用符号: {''.join(hit)}")
    for phrase in AI_PHRASES:
        if phrase in text:
            problems.append(f"出现模板词: {phrase}")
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
