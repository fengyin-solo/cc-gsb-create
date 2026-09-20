#!/usr/bin/env python3
"""本地结果表 solo-gsb-result.xlsx 的读写与校验。

用法：
  python3 scripts/gsb_result.py profile --parent <P> --language "Vue 3 + Vite" \
      --env-level "有外部依赖，未容器化" --harness-version 2.1.197 --execute
  python3 scripts/gsb_result.py append   --parent <P> --range 1-21 --execute
  python3 scripts/gsb_result.py validate --parent <P>
"""

from __future__ import annotations

import argparse
import os
import re
import sys
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import gsb_common as C  # noqa: E402
import gsb_reason as R  # noqa: E402

COLUMNS = [
    "编号", "子文件夹名称", "User Prompt", "任务类型", "任务难度", "语言/框架",
    "Harness", "Harness 版本", "操作系统", "环境可复现等级", "初始环境快照",
    "A-SessionID", "A-轨迹文件", "A-产物快照", "A-运行录屏",
    "B-SessionID", "B-轨迹文件", "B-产物快照", "B-运行录屏",
    "GSB 结论", "GSB 理由", "备注", "数据状态", "更新时间",
]

SHA_RE = re.compile(r"/commit/([0-9a-f]{40})$")

PROFILE_NAME = "gsb-project-profile.json"


def profile_path(parent: Path) -> Path:
    return Path(parent) / PROFILE_NAME


def load_profile(parent: Path) -> dict:
    return C.read_json(profile_path(parent), {}) or {}


def side_harness(parent: Path, folder: str, side: str) -> dict:
    """这一侧跑题时用的 harness 指纹（镜像 tag / ID / 摘要 + claude 版本）。

    2026-09-19 起在 `gsb_runner.py` 落库。老记录里没有这个字段，读出来是空字典，
    校验时按"没证据可比"放过，不拿后加的闸门翻旧账。
    """
    state = C.read_json(C.side_dir(parent, folder, side, "runs") / "state.json", {}) or {}
    value = state.get("harness")
    return value if isinstance(value, dict) else {}


def load_task_meta(parent: Path, folder: str) -> dict:
    """每道题可以有自己的判定：难度、语言框架、环境等级都能覆盖父目录默认值。"""
    return C.read_json(C.task_paths(parent, folder)["verify"] / "round-1.meta.json", {}) or {}


def resolve_env_level(parent: Path, folder: str, meta: dict) -> tuple[str, dict]:
    """环境可复现等级：题目 meta > 项目 profile > 按仓库自动判定。

    这列在平台上是 select，只收 C.ENV_LEVELS 三个值，所以判不出来时返回空串
    由 validate 报出来，不要随手填一个"看着像"的。
    """
    value = str(meta.get("环境可复现等级", "") or "").strip()
    if value:
        return value, {"来源": "profile/meta"}
    repo = C.env_level_repo(parent, folder)
    if not repo:
        return "", {"来源": "没有可用的 originA 克隆，判不出来"}
    detected = C.detect_env_level(repo)
    return detected["等级"], {"来源": "自动判定", "repo": str(repo), **detected}


def row_for(parent: Path, task: dict) -> dict:
    folder = task["子文件夹名称"]
    paths = C.task_paths(parent, folder)
    facts = C.read_json(paths["verify"] / "round-1.facts.json", {}) or {}
    reason = C.read_json(paths["verify"] / "round-1.reason.json", {}) or {}
    profile = load_profile(parent)
    meta = {**profile, **load_task_meta(parent, folder)}
    manifest = C.load_manifest(parent)
    base_commit = manifest.get("base_commit", "")
    env_level, _ = resolve_env_level(parent, folder, meta)

    row = {
        "编号": task["编号"],
        "子文件夹名称": folder,
        "User Prompt": C.prompt_for_side(task),
        "任务类型": C.TASK_TYPE_MAP.get(task["任务类型"], task["任务类型"]),
        "任务难度": meta.get("任务难度", ""),
        "语言/框架": meta.get("语言/框架", ""),
        "Harness": meta.get("Harness", "Claude Code"),
        "Harness 版本": meta.get("Harness 版本", ""),
        "操作系统": meta.get("操作系统", "MacOS/Linux"),
        "环境可复现等级": env_level,
        "初始环境快照": C.commit_permalink(manifest, folder, base_commit),
        "GSB 结论": reason.get("结论", ""),
        "GSB 理由": reason.get("理由", ""),
        "备注": reason.get("备注", ""),
        "数据状态": "有效",
        "更新时间": C.now_iso(),
    }
    for side in C.SIDES:
        side_data = facts.get(side, {})
        row[f"{side}-SessionID"] = side_data.get("session_id", "")
        row[f"{side}-轨迹文件"] = side_data.get("trace", "")
        row[f"{side}-产物快照"] = side_data.get("permalink", "")
        row[f"{side}-运行录屏"] = str(C.side_dir(parent, folder, side, "records") / "recording.mp4")
    return row


def load_rows(parent: Path) -> list[dict]:
    import openpyxl

    path = Path(parent) / C.RESULT_NAME
    if not path.exists():
        return []
    wb = openpyxl.load_workbook(path, read_only=True)
    ws = wb[C.RESULT_SHEET] if C.RESULT_SHEET in wb.sheetnames else wb.worksheets[0]
    rows = list(ws.iter_rows(values_only=True))
    if not rows:
        return []
    header = [str(c).strip() if c is not None else "" for c in rows[0]]
    return [dict(zip(header, r)) for r in rows[1:] if any(r)]


def write_rows(parent: Path, rows: list[dict], replace: bool = False) -> None:
    """replace=True 时按编号就地改写已有行，不追加重复行。"""
    import openpyxl

    path = Path(parent) / C.RESULT_NAME
    if path.exists():
        wb = openpyxl.load_workbook(path)
        ws = wb[C.RESULT_SHEET] if C.RESULT_SHEET in wb.sheetnames else wb.worksheets[0]
    else:
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = C.RESULT_SHEET
        ws.append(COLUMNS)
    index: dict[str, int] = {}
    if replace:
        for row_no, values in enumerate(ws.iter_rows(values_only=True), start=1):
            if row_no == 1 or not values or values[0] is None:
                continue
            index[str(values[0]).strip()] = row_no
    for row in rows:
        values = [row.get(col, "") for col in COLUMNS]
        row_no = index.get(str(row.get("编号", "")).strip())
        if row_no:
            for col_no, value in enumerate(values, start=1):
                ws.cell(row=row_no, column=col_no, value=value)
        else:
            ws.append(values)
    wb.save(path)


def cmd_profile(args) -> None:
    parent = Path(args.parent).expanduser().resolve()
    profile = load_profile(parent)
    env_level = args.env_level
    detected: dict = {}
    if str(env_level).strip().lower() in ("auto", "detect") or getattr(args, "detect", False):
        repo = Path(args.repo).expanduser().resolve() if getattr(args, "repo", "") \
            else C.env_level_repo(parent)
        if not repo or not repo.exists():
            C.die("要自动判定环境可复现等级，需要 --repo <仓库路径>，"
                  "或父目录下已经有任务目录的 originA 克隆")
        detected = C.detect_env_level(repo)
        detected["repo"] = str(repo)
        env_level = detected["等级"]
    for key, value in (("语言/框架", args.language), ("环境可复现等级", env_level),
                       ("Harness 版本", args.harness_version), ("Harness", args.harness),
                       ("操作系统", args.os_name), ("任务难度", args.difficulty)):
        if value:
            profile[key] = value
    profile["updated_at"] = C.now_iso()
    if args.execute:
        C.write_json(profile_path(parent), profile)
    C.print_json({"parent": str(parent), "execute": args.execute, "profile": profile,
                  "判定依据": detected})


def append_ready(parent: Path, numbers: list[int] | None = None, *,
                 execute: bool = False, overwrite: bool = False) -> dict:
    """把已经过闸门的记录写进结果表；没过的逐条列出原因。

    这是**唯一**的写表入口：`gsb_result.py append`、`gsb_reason.py review`
    通过后的自动落表、守护脚本每轮的补写都走这里，
    保证"验收完一条就写一条，不等整批"和"哪条没过、为什么"口径一致。
    """
    parent = Path(parent)
    tasks = C.select_tasks(parent, numbers)
    existing = {str(r.get("编号")) for r in load_rows(parent)}
    rows, skipped = [], []
    for task in tasks:
        if C.is_skipped(task):
            skipped.append({"编号": task["编号"], "folder": task["子文件夹名称"], "原因": "代码理解类"})
            continue
        row = row_for(parent, task)
        problems = validate_row(parent, row)
        if problems:
            skipped.append({"编号": task["编号"], "folder": task["子文件夹名称"], "问题": problems})
            continue
        if str(row["编号"]) in existing and not overwrite:
            skipped.append({"编号": task["编号"], "folder": task["子文件夹名称"], "原因": "表里已有"})
            continue
        rows.append(row)
    if execute and rows:
        write_rows(parent, rows, replace=overwrite)
    return {"parent": str(parent), "execute": execute,
            "appended": [r["编号"] for r in rows], "skipped": skipped}


def cmd_append(args) -> None:
    parent = Path(args.parent).expanduser().resolve()
    C.print_json(append_ready(parent, C.parse_range(args.range) if args.range else None,
                              execute=args.execute, overwrite=args.overwrite))


def env_level_problems(parent: Path, folder: str, value: str) -> list[str]:
    """环境可复现等级：取值要在平台的三个选项里，且与仓库实际内容一致。

    这列在平台上是 select，填一个不在枚举里的写法建单会直接失败；填错枚举值虽然能过，
    但和仓库对不上（2026-09-20 cc-01642 把带 compose 的项目填成"无外部依赖"就是这么来的）。
    所以这里既查取值，也在能拿到 originA 时按同一套规则重算一遍比对。
    """
    problems: list[str] = []
    if value not in C.ENV_LEVELS:
        problems.append(
            f"环境可复现等级取值不合法: {value or '<空>'}，"
            f"只能是 {' / '.join(C.ENV_LEVELS)}")
    repo = C.env_level_repo(parent, folder)
    if not repo:
        return problems
    detected = C.detect_env_level(repo)
    if detected["等级"] != value:
        detail = "、".join(detected["依据"][:3]) or detected["说明"]
        problems.append(
            f"环境可复现等级与仓库对不上: 表里写 {value or '<空>'}，"
            f"按仓库内容是 {detected['等级']}（依据：{detail}）")
    return problems


def validate_row(parent: Path, row: dict, *, require_review: bool = True) -> list[str]:
    problems: list[str] = []
    for column in ("编号", "User Prompt", "任务类型", "任务难度", "语言/框架",
                   "Harness 版本", "初始环境快照", "A-SessionID", "B-SessionID",
                   "GSB 结论", "GSB 理由"):
        if not str(row.get(column, "")).strip():
            problems.append(f"缺 {column}")
    if row.get("GSB 结论") not in R.VERDICTS:
        problems.append(f"结论取值不合法: {row.get('GSB 结论')}")
    folder = str(row.get("子文件夹名称", "") or "")
    problems.extend(env_level_problems(parent, folder, str(row.get("环境可复现等级", "") or "")))
    paths = C.task_paths(parent, folder) if folder else None
    facts = (C.read_json(paths["verify"] / "round-1.facts.json", {}) or {}) if paths else {}
    frozen = bool(folder) and C.is_frozen(parent, folder)
    if folder:
        reason = C.read_json(paths["verify"] / "round-1.reason.json", {}) or {
            "结论": row.get("GSB 结论", ""), "理由": row.get("GSB 理由", ""),
            "备注": row.get("备注", ""),
        }
        problems.extend(R.row_problems(parent, folder, reason, facts)[0])
    else:
        problems.extend(R.check_one(str(row.get("GSB 理由", "")), str(row.get("GSB 结论", ""))))
        problems.extend(f"备注: {p}" for p in R.check_note(str(row.get("备注", ""))))
    if require_review and folder:
        # 逐句复核是独立一层：冻结记录不重复要求
        if not frozen:
            problems.extend(R.review_problems(parent, folder))
    base_sha = SHA_RE.search(str(row.get("初始环境快照", "")))
    if not base_sha:
        problems.append("初始环境快照不是 40 位 commit permalink")
    base_commit = base_sha.group(1) if base_sha else ""
    for side in C.SIDES:
        sha = SHA_RE.search(str(row.get(f"{side}-产物快照", "")))
        if not sha:
            problems.append(f"{side}-产物快照不是 40 位 commit permalink")
        trace = Path(str(row.get(f"{side}-轨迹文件", "")))
        if not trace.exists():
            problems.append(f"{side}-轨迹文件不存在: {trace}")
        elif f"/traces/{side}/" not in str(trace):
            problems.append(f"{side}-轨迹文件不是 {side} 侧的轨迹: {trace}")
        recording = Path(str(row.get(f"{side}-运行录屏", "")))
        if not recording.exists():
            problems.append(f"{side}-运行录屏不存在: {recording}")
        # 产物快照的父提交必须是初始环境快照
        if sha and base_commit and paths:
            repos = [paths[f"workspace{side}"], paths[f"origin{side}"]]
            repo = next((item for item in repos if (item / ".git").exists()), None)
            if repo is None:
                if not frozen:
                    problems.append(f"{side}-产物快照无法核对父提交：本地没有仓库")
            else:
                exists = C.run_command(
                    ["git", "-C", str(repo), "cat-file", "-e", f"{sha.group(1)}^{{commit}}"])
                if exists.returncode != 0:
                    problems.append(f"{side}-产物快照在本地仓库里找不到: {sha.group(1)[:12]}")
                else:
                    artifact_parent = C.git_parent(sha.group(1), repo)
                    if artifact_parent and artifact_parent != base_commit:
                        problems.append(
                            f"{side}-产物快照的父提交 {artifact_parent[:12]} 不等于初始环境快照 "
                            f"{base_commit[:12]}")
        side_facts = (facts.get(side) or {}) if facts else {}
        fact_session = str(side_facts.get("session_id") or "")
        if fact_session and str(row.get(f"{side}-SessionID", "")) != fact_session:
            problems.append(f"{side}-SessionID 与事实卡不一致")
    if folder:
        # 同 Harness 是硬规则：两侧必须是同一版镜像、同一个 claude 版本。
        # 两个都记了才比，缺一边（老记录或还没跑）不拦。
        mismatch = C.harness_mismatch(side_harness(parent, folder, "A"),
                                      side_harness(parent, folder, "B"))
        if mismatch:
            problems.append(f"A、B 用的 harness 不是同一版：{mismatch}")
    if row.get("A-SessionID") and row.get("A-SessionID") == row.get("B-SessionID"):
        problems.append("A、B 的 SessionID 相同")
    return problems


def row_warnings(parent: Path, row: dict) -> list[str]:
    """提示级问题：不拦写表，但列出来让人核。"""
    folder = str(row.get("子文件夹名称", "") or "")
    if not folder:
        return []
    paths = C.task_paths(parent, folder)
    reason = C.read_json(paths["verify"] / "round-1.reason.json", {}) or {
        "结论": row.get("GSB 结论", ""), "理由": row.get("GSB 理由", ""),
        "备注": row.get("备注", ""),
    }
    facts = C.read_json(paths["verify"] / "round-1.facts.json", {}) or {}
    warnings = list(R.row_warnings(parent, folder, reason, facts))
    # 结果表里的 Harness 版本是人填的档案值，和容器里实际跑出来的版本对不上要提醒一下
    declared = str(row.get("Harness 版本") or "").strip()
    if declared:
        for side in C.SIDES:
            actual = str(side_harness(parent, folder, side).get("claude_version") or "").strip()
            if actual and declared not in actual:
                warnings.append(f"{side} 实际跑的 claude 是 {actual}，结果表写的是 {declared}")
    return warnings


def cmd_validate(args) -> None:
    parent = Path(args.parent).expanduser().resolve()
    rows = load_rows(parent)
    if not rows:
        C.print_json({"parent": str(parent), "ok": False, "error": f"没有 {C.RESULT_NAME}"})
        return
    report = [{"编号": r.get("编号"), "问题": validate_row(parent, r),
               "警告": row_warnings(parent, r)} for r in rows]
    # 已提交冻结的记录不参与批级查重与初始环境配额：平台上那份改不了
    frozen = C.submitted_status(parent)
    texts = [{"folder": str(r.get("子文件夹名称")), "理由": str(r.get("GSB 理由", "")),
              "verdict": str(r.get("GSB 结论", "")), "group": C.project_group(parent)}
             for r in rows if str(r.get("子文件夹名称")) not in frozen]
    batch = R.cross_record_problems(texts) if len(texts) >= 2 else []
    batch.extend(R.baseline_issue_batch_problems(texts))
    C.print_json({"parent": str(parent), "rows": len(rows),
                  "bad": [r for r in report if r["问题"]], "batch_problems": batch,
                  "batch_warnings": R.same_ratio_warnings(texts),
                  "warnings": [r for r in report if r["警告"]],
                  "ok": not any(r["问题"] for r in report) and not batch})


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="CC GSB 结果表")
    sub = parser.add_subparsers(dest="command", required=True)
    profile = sub.add_parser("profile")
    profile.add_argument("--parent", required=True)
    profile.add_argument("--language", default="")
    profile.add_argument("--env-level", default="")
    profile.add_argument("--detect", action="store_true",
                         help="按仓库内容自动判定环境可复现等级（等价于 --env-level auto）")
    profile.add_argument("--repo", default="",
                         help="自动判定用的仓库路径，默认取父目录下第一个任务目录的 originA")
    profile.add_argument("--harness-version", default="")
    profile.add_argument("--harness", default="")
    profile.add_argument("--os-name", default="")
    profile.add_argument("--difficulty", default="")
    profile.add_argument("--execute", action="store_true")
    p = sub.add_parser("append")
    p.add_argument("--parent", required=True)
    p.add_argument("--range", default="")
    p.add_argument("--execute", action="store_true")
    p.add_argument("--confirm", default="")
    p.add_argument("--overwrite", action="store_true")

    p = sub.add_parser("validate")
    p.add_argument("--parent", required=True)
    p.add_argument("--range", default="")
    return parser


def main() -> None:
    args = build_parser().parse_args()
    if args.command == "append" and args.execute:
        if args.confirm != "APPEND":
            C.die("append --execute 需要 --confirm APPEND")
    try:
        {"profile": cmd_profile, "append": cmd_append, "validate": cmd_validate}[args.command](args)
    except C.GsbError as exc:
        C.die(str(exc))


if __name__ == "__main__":
    main()
