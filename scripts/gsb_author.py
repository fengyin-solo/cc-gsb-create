#!/usr/bin/env python3
"""根据事实卡生成 GSB 理由和完整性草稿。

这是验收编排模型，不是 A/B 业务模型：
- 不向 A/B 会话发送任何消息；
- 不修改业务代码、轨迹或录屏；
- 只在 round-1.reason.json / round-1.integrity.json 缺失时写草稿；
- 生成后仍必须经过 gsb_reason.py check/review 和 gsb_integrity.py check。
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import gsb_common as C  # noqa: E402
import gsb_integrity as I  # noqa: E402
import gsb_reason as R  # noqa: E402


def _clip(value, limit: int = 1400, depth: int = 0):
    if depth > 4:
        return str(value)[:limit]
    if isinstance(value, str):
        return value if len(value) <= limit else value[:limit] + "…"
    if isinstance(value, list):
        return [_clip(item, limit, depth + 1) for item in value[:20]]
    if isinstance(value, dict):
        return {str(key): _clip(item, limit, depth + 1)
                for key, item in list(value.items())[:30]}
    return value


def _parse_json(text: str) -> dict:
    clean = str(text or "").strip()
    clean = re.sub(r"^```(?:json)?\s*", "", clean, flags=re.IGNORECASE)
    clean = re.sub(r"\s*```$", "", clean)
    start, end = clean.find("{"), clean.rfind("}")
    if start < 0 or end <= start:
        raise C.GsbError("模型没有返回 JSON 对象")
    try:
        payload = json.loads(clean[start:end + 1])
    except json.JSONDecodeError as exc:
        raise C.GsbError(f"模型 JSON 解析失败: {exc}") from exc
    if not isinstance(payload, dict):
        raise C.GsbError("模型返回的 JSON 不是对象")
    return payload


def _context(parent: Path, task: dict) -> str:
    folder = task["子文件夹名称"]
    verify = C.task_paths(parent, folder)["verify"]
    facts = R.load_facts(parent, folder)
    brief = C.read_json(verify / "round-1.reason-brief.json", {}) or {}
    value = {
        "任务": {
            "编号": task.get("编号"),
            "任务类型": task.get("任务类型"),
            "提示词": C.prompt_for_side(task),
        },
        "reason_brief": brief,
        "facts": {
            side: {
                "session_id": (facts.get(side) or {}).get("session_id"),
                "diff": (facts.get(side) or {}).get("diff"),
                "trace_summary": (facts.get(side) or {}).get("trace_summary"),
                "startup": (facts.get(side) or {}).get("startup"),
            }
            for side in C.SIDES
        },
        "anchors": (facts.get("anchors") or {}),
        "启动失败": {side: I.runtime_failure_reasons(side, facts) for side in C.SIDES},
        "构建复核": {side: I.build_failure(facts, side) for side in C.SIDES},
        "代码核对未命中": {
            side: I.audit_missing_requirements(parent, folder, side) for side in C.SIDES
        },
    }
    return json.dumps(_clip(value), ensure_ascii=False)[:24000]


REASON_PROMPT = """你是 GSB 验收作者。只根据下面的事实卡和素材写理由，不要运行命令、不要修改代码。

输出一个 JSON 对象，不要 Markdown，不要额外解释，字段必须严格如下：
{"结论":"A 更好|Same|B 更好","理由":"200 到 500 个汉字","备注":"","依据":["A.diff","A.trace","A.startup","B.diff","B.trace","B.startup"]}

要求：
1. 理由必须比较 A / B 的产物差异和真实过程，至少落到一个具体文件、命令、报错或界面行为。
2. 只写事实卡中可以回查的内容，不得推测，不得把一侧的行为写到另一侧。
3. 不写录屏、验收、测试场外动作、容器、镜像、网关、依赖现场、增删行数和改动次数。
4. 不允许中文引号、书名号、破折号、省略号、星号、反引号。
5. 收尾写比较结果，不写把分数判给谁。

素材：
{context}
"""

INTEGRITY_PROMPT = """你是 GSB 交付验收作者。只根据下面的事实卡和已写理由评估 A / B 两侧的交付完整性。

输出一个 JSON 对象，不要 Markdown，不要额外解释，字段严格如下：
{"A":{"打分":1到5的整数,"描述":"80 到 260 个汉字","依据":["A.diff","A.trace","A.startup"]},"B":{"打分":1到5的整数,"描述":"80 到 260 个汉字","依据":["B.diff","B.trace","B.startup"]}}

要求：
1. 描述只写这一侧交付事实，按题面需求说做到了什么、哪里没做对、用户会看到什么。
2. 不写过程、探针动作、录屏、验收现场、工具调用、轨迹、容器、镜像和依赖失败。
3. 5 分只给挑不出毛病的交付；有启动失败、页面空白或构建失败不得超过 3 分，没有可用结果优先 2 分。
4. 提示词明确要求未实现时不得超过 3 分。
5. 非 5 分必须点出触发条件、实际行为和后果；描述不要照抄理由。
6. 不写“本侧、该侧、这一侧、那一侧、反例、核对依据”等内部口径。

素材：
{context}

已写理由：
{reason}
"""


def _author_one(parent: Path, task: dict, *, key_file: str = "",
                force: bool = False) -> dict:
    folder = task["子文件夹名称"]
    verify = C.task_paths(parent, folder)["verify"]
    reason_path = verify / "round-1.reason.json"
    integrity_path = verify / "round-1.integrity.json"
    result = {"编号": task.get("编号"), "folder": folder,
              "reason": "已有", "integrity": "已有"}
    context = _context(parent, task)

    if force or not reason_path.exists():
        response = C.call_model(REASON_PROMPT.replace("{context}", context),
                                key_file=key_file or None, max_tokens=2200)
        if not response.get("ok"):
            result["reason"] = f"失败: {response.get('reason') or response.get('detail', '')}"[:240]
        else:
            reason = _parse_json(response.get("text", ""))
            for key in ("结论", "理由"):
                if not str(reason.get(key) or "").strip():
                    raise C.GsbError(f"{folder} 自动理由缺 {key}")
            reason.setdefault("备注", "")
            reason.setdefault("依据", [])
            C.write_json(reason_path, reason)
            result["reason"] = "已生成"

    if force or not integrity_path.exists():
        reason = R.load_reason(parent, folder) or {}
        response = C.call_model(
            INTEGRITY_PROMPT.replace(
                "{context}", context,
            ).replace(
                "{reason}", json.dumps(_clip(reason), ensure_ascii=False)[:12000],
            ),
            key_file=key_file or None, max_tokens=1800,
        )
        if not response.get("ok"):
            result["integrity"] = (
                f"失败: {response.get('reason') or response.get('detail', '')}"
            )[:240]
        else:
            integrity = _parse_json(response.get("text", ""))
            for side in C.SIDES:
                side_data = integrity.get(side)
                if not isinstance(side_data, dict) or not side_data.get("描述"):
                    raise C.GsbError(f"{folder} 自动完整性缺 {side}.描述")
                if side_data.get("打分") not in range(1, 6):
                    raise C.GsbError(f"{folder} 自动完整性 {side}.打分 不合法")
                side_data.setdefault("依据", [])
            C.write_json(integrity_path, integrity)
            result["integrity"] = "已生成"
    return result


def cmd_draft(args) -> None:
    parent = Path(args.parent).expanduser().resolve()
    tasks = [task for task in C.select_tasks(
        parent, C.parse_range(args.range) if args.range else None)
        if not C.is_skipped(task)]
    if not args.execute:
        C.print_json({
            "parent": str(parent),
            "execute": False,
            "tasks": [{"编号": task.get("编号"),
                       "folder": task["子文件夹名称"]} for task in tasks],
            "说明": "dry-run 只列候选，不调用模型也不写文件",
        })
        return
    results = []
    with ThreadPoolExecutor(max_workers=max(1, int(args.workers))) as pool:
        futures = {
            pool.submit(_author_one, parent, task,
                        key_file=args.key_file, force=args.force): task
            for task in tasks
        }
        for future in as_completed(futures):
            task = futures[future]
            try:
                results.append(future.result())
            except Exception as exc:  # noqa: BLE001 - 一条生成失败不拖垮其他条
                results.append({"编号": task.get("编号"),
                                "folder": task["子文件夹名称"],
                                "error": str(exc)[:300]})
    results.sort(key=lambda item: int(item.get("编号") or 0))
    C.print_json({"parent": str(parent), "execute": bool(args.execute),
                  "workers": args.workers, "results": results})


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="GSB 理由与完整性自动草稿")
    sub = parser.add_subparsers(dest="command", required=True)
    draft = sub.add_parser("draft")
    draft.add_argument("--parent", required=True)
    draft.add_argument("--range", default="")
    draft.add_argument("--key-file", default="")
    draft.add_argument("--workers", type=int, default=2)
    draft.add_argument("--force", action="store_true")
    draft.add_argument("--execute", action="store_true")
    draft.add_argument("--confirm", default="")
    return parser


def main() -> None:
    args = build_parser().parse_args()
    if args.execute and args.command == "draft" and args.confirm != "AUTHOR":
        C.die("draft --execute 需要 --confirm AUTHOR")
    try:
        if args.command == "draft":
            cmd_draft(args)
    except C.GsbError as exc:
        C.die(str(exc))


if __name__ == "__main__":
    main()
