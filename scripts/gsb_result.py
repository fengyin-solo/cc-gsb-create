#!/usr/bin/env python3
"""本地结果表 solo-gsb-result.xlsx 的读写与校验。

用法：
  python3 scripts/gsb_result.py profile --parent <P> --language "Vue 3 + Vite" \
      --env-level "有外部依赖，未容器化" --harness-version 2.1.197 --execute
  python3 scripts/gsb_result.py append   --parent <P> --range 1-21 --execute
  python3 scripts/gsb_result.py validate --parent <P>
  python3 scripts/gsb_result.py difficulty --parent <P> --range 1-21 --execute
"""

from __future__ import annotations

import argparse
import os
import re
import sys
import time
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import gsb_common as C  # noqa: E402
import gsb_difficulty as D  # noqa: E402
import gsb_integrity as I  # noqa: E402
import gsb_reason as R  # noqa: E402

COLUMNS = [
    "编号", "子文件夹名称", "User Prompt", "任务类型", "任务难度", "语言/框架",
    "Harness", "Harness 版本", "操作系统", "环境可复现等级", "初始环境快照",
    "A-模型名称", "B-模型名称",
    "A-SessionID", "A-轨迹文件", "A-产物快照", "A-运行录屏",
    "B-SessionID", "B-轨迹文件", "B-产物快照", "B-运行录屏",
    "GSB 结论", "GSB 理由",
    # 甲方 2026-09-23 新增：A / B 两侧各自的交付完整性打分与描述
    "A-完整性打分", "A-完整性描述", "B-完整性打分", "B-完整性描述",
    "备注", "数据状态", "更新时间",
]

SHA_RE = re.compile(r"/commit/([0-9a-f]{40})$")
HARNESS_VERSION_RE = re.compile(r"^\d+(?:\.\d+)+$")
HARNESS_VERSION_FIND_RE = re.compile(r"\d+(?:\.\d+)+")

PROFILE_NAME = "gsb-project-profile.json"


def normalize_harness_version(value: object) -> str:
    """平台只收纯版本号，例如 2.1.197；去掉 Claude Code 等后缀。"""
    text = str(value or "").strip()
    if HARNESS_VERSION_RE.fullmatch(text):
        return text
    match = HARNESS_VERSION_FIND_RE.search(text)
    return match.group(0) if match else text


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


def side_model(parent: Path, folder: str, side: str) -> str:
    """这一侧实际运行的模型；旧记录缺字段时按历史模型回退。"""
    return C.side_model_name(parent, folder, side)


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


def task_meta_difficulty(parent: Path, folder: str) -> tuple[str, list[str]]:
    """这道题在验收时写下的难度判定（`verify/round-1.meta.json`）。

    依据的键名跟已有数据对齐：主用 `判定依据`，也认 `任务难度依据`；写成字符串或
    字符串列表都行。
    """
    meta = load_task_meta(parent, folder)
    value = str(meta.get("任务难度", "") or "").strip()
    evidence = meta.get("判定依据") or meta.get("任务难度依据") or []
    if isinstance(evidence, str):
        evidence = [evidence]
    return value, [str(item) for item in evidence]


_PROMPT_CACHE: dict[str, dict[str, dict]] = {}


def workbook_row(parent: Path, folder: str) -> dict:
    """按子文件夹名称取提示词工作簿那一行（题面与任务类型）。"""
    key = str(parent)
    if key not in _PROMPT_CACHE:
        rows = C.load_workbook_rows(parent)
        _PROMPT_CACHE[key] = {str(row.get("子文件夹名称") or ""): row for row in rows}
    return _PROMPT_CACHE[key].get(str(folder)) or {}


def clear_prompt_cache() -> None:
    _PROMPT_CACHE.clear()


def suggested_level(parent: Path, folder: str, detected: dict) -> tuple[str, str]:
    """机器建议 → 落表建议：拿不出两项地狱特征就落到困难（困难平台两档都收）。

    2026-09-29 平台新口径：标地狱实为困难会被 G17 打回，而困难不会被退回。机器信号
    （改动规模）测的是改动有多大、不是题目有多难，所以没有题面证据就别往地狱上写。
    """
    level = str(detected.get("等级") or "")
    row = workbook_row(parent, folder)
    prompt = str(row.get("提示词") or "")
    meta = load_task_meta(parent, folder)
    if level == C.DIFFICULTY_HELL and prompt:
        ceiling = D.hell_problems(C.DIFFICULTY_HELL, prompt, meta)
        if ceiling:
            return C.DIFFICULTY_HARD, "产物规模像地狱，但题面拿不出两项地狱特征，按困难收"
    return level, ""


def resolve_difficulty(parent: Path, folder: str, profile: dict) -> tuple[str, dict]:
    """任务难度：题面判定 > 项目默认值。

    这一列是两档枚举（困难 / 地狱），选题难度天然有高有低，不许整批一律填困难：
    验收时要对每道题判一次，特别复杂的判成地狱。判定落在
    `verify/round-1.meta.json`（`gsb_result.py difficulty --detect --execute` 起草、
    人工改），机器信号只用来把"像地狱"的挑出来逼人判一次，不直接决定表里的值；
    `validate_row` 会拦下"机器建议地狱但还没判定"的记录。
    """
    explicit, evidence = task_meta_difficulty(parent, folder)
    if explicit:
        return explicit, {"来源": "题面判定（verify/round-1.meta.json）", "依据": evidence}
    return str(profile.get("任务难度", "") or "").strip(), \
        {"来源": "项目默认值（gsb-project-profile.json）"}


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
    difficulty, _ = resolve_difficulty(parent, folder, profile)

    row = {
        "编号": task["编号"],
        "子文件夹名称": folder,
        "User Prompt": C.prompt_for_side(task),
        "任务类型": C.TASK_TYPE_MAP.get(task["任务类型"], task["任务类型"]),
        "任务难度": difficulty,
        "语言/框架": meta.get("语言/框架", ""),
        "Harness": meta.get("Harness", "Claude Code"),
        "Harness 版本": normalize_harness_version(meta.get("Harness 版本", "")),
        "A-模型名称": side_model(parent, folder, "A"),
        "B-模型名称": side_model(parent, folder, "B"),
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
    # 交付完整性：A / B 各自的打分与描述（甲方 2026-09-23 新增）
    integrity = I.load_integrity(parent, folder)
    for side in C.SIDES:
        side_data = integrity.get(side) or {}
        row[f"{side}-完整性打分"] = side_data.get("打分", "")
        row[f"{side}-完整性描述"] = side_data.get("描述", "")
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
    out = []
    for values in rows[1:]:
        if not any(values):
            continue
        record = dict(zip(header, values))
        folder = str(record.get("子文件夹名称") or "").strip()
        if folder:
            for side in C.SIDES:
                column = f"{side}-模型名称"
                if not str(record.get(column) or "").strip():
                    record[column] = side_model(parent, folder, side)
        out.append(record)
    return out


def write_rows(parent: Path, rows: list[dict], replace: bool = False) -> None:
    """replace=True 时按编号就地改写已有行，不追加重复行。

    表头按名字对位：旧表里多出来的列（例如提交环节补在最右的 `提交状态`）原地保留，
    COLUMNS 里新增的列（2026-09-23 的 A/B 完整性四列）追加到表头最右，
    不会因为列序变化把已有数据写到别的格子里。
    """
    import openpyxl

    path = Path(parent) / C.RESULT_NAME
    if path.exists():
        wb = openpyxl.load_workbook(path)
        ws = wb[C.RESULT_SHEET] if C.RESULT_SHEET in wb.sheetnames else wb.worksheets[0]
    else:
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = C.RESULT_SHEET
    header = [str(c.value).strip() if c.value is not None else "" for c in ws[1]] \
        if ws.max_row >= 1 else []
    if header and not any(header):
        header = []          # 全新的空表：表头直接按 COLUMNS 起，别留一个空列把编号顶到第二列
    for column in COLUMNS:
        if column and column not in header:
            header.append(column)
    for column_no, name in enumerate(header, start=1):
        ws.cell(row=1, column=column_no, value=name)
    position = {name: idx for idx, name in enumerate(header, start=1) if name}
    index: dict[str, int] = {}
    if replace:
        for row_no, values in enumerate(ws.iter_rows(values_only=True), start=1):
            if row_no == 1 or not values or values[0] is None:
                continue
            index[str(values[0]).strip()] = row_no
    for row in rows:
        row_no = index.get(str(row.get("编号", "")).strip())
        if row_no:
            for column, value in row.items():
                col_no = position.get(str(column).strip())
                if col_no:
                    ws.cell(row=row_no, column=col_no, value=value)
        else:
            ws.append([row.get(name, "") for name in header])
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
                       ("Harness 版本", normalize_harness_version(args.harness_version)),
                       ("Harness", args.harness),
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
    clear_difficulty_cache()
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


def drop_rows(parent: Path, numbers: list[int] | None = None, *, execute: bool = False) -> dict:
    """把还没提交的行从结果表里摘掉，让后面按新证据重新落一次。

    只给"这一条的产物已经重跑过"的场景用（例如错过提交截止后重跑单侧解套）：
    行里记的轨迹、产物快照和两段描述都指向旧那一次，留着会让平台拿到过期证据。
    已经写了 `提交状态` 的行是冻结的，平台那边也已经有单，摘它没有意义，直接拒绝。
    """
    import openpyxl

    parent = Path(parent)
    wanted = {str(int(number)) for number in (numbers or [])}
    path = parent / C.RESULT_NAME
    if not path.exists():
        return {"parent": str(parent), "execute": execute, "dropped": [], "skipped": [],
                "原因": "还没有结果表"}
    workbook = openpyxl.load_workbook(path)
    sheet = workbook[C.RESULT_SHEET] if C.RESULT_SHEET in workbook.sheetnames else workbook.worksheets[0]
    header = [str(cell.value).strip() if cell.value is not None else "" for cell in sheet[1]]
    number_at = header.index("编号") + 1 if "编号" in header else 1
    status_at = header.index("提交状态") + 1 if "提交状态" in header else 0
    dropped, skipped, keep_rows = [], [], []
    for index, row in enumerate(sheet.iter_rows(min_row=2, values_only=True), start=2):
        number = str(row[number_at - 1] if len(row) >= number_at else "").strip()
        if number not in wanted:
            keep_rows.append(list(row))
            continue
        raw_status = row[status_at - 1] if status_at and len(row) >= status_at else ""
        # 空单元格读出来是 None，直接 str() 会变成 "None" 这种非空值，把没提交的行误判成冻结
        status = "" if raw_status is None else str(raw_status).strip()
        if status:
            skipped.append({"编号": number, "原因": f"已经有提交状态（{status}），冻结的行不摘"})
            keep_rows.append(list(row))
            continue
        dropped.append({"编号": number, "行号": index,
                        "子文件夹名称": str(row[header.index("子文件夹名称")]
                                            if "子文件夹名称" in header else "")})
    missing = sorted(wanted - {str(item["编号"]) for item in dropped}
                     - {str(item["编号"]) for item in skipped})
    if execute and dropped:
        # 摘掉的行先落一份备份：重跑之后要核对旧值、或者要回退，都从这里取
        backup = parent / "runs" / f"result-dropped-{int(time.time())}.json"
        C.write_json(backup, {"dropped_at": C.now_iso(), "rows": dropped,
                              "header": header,
                              "values": [row for row in sheet.iter_rows(min_row=2, values_only=True)
                                         if str(row[number_at - 1] if len(row) >= number_at else "")
                                         in {item["编号"] for item in dropped}]})
        for index in range(sheet.max_row, 1, -1):
            cell = sheet.cell(row=index, column=number_at)
            if str(cell.value).strip() in {item["编号"] for item in dropped}:
                sheet.delete_rows(index, 1)
        workbook.save(path)
    return {"parent": str(parent), "execute": execute, "dropped": dropped,
            "skipped": skipped, "表里没有": missing}


def cmd_drop(args) -> None:
    parent = Path(args.parent).expanduser().resolve()
    C.print_json(drop_rows(parent, C.parse_range(args.range) if args.range else None,
                           execute=args.execute))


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


_DIFFICULTY_FLAG_CACHE: dict[str, dict] = {}


def clear_difficulty_cache() -> None:
    """命令入口清一次：同一批数据在一次命令里只算一遍难度信号。"""
    _DIFFICULTY_FLAG_CACHE.clear()
    clear_prompt_cache()


def difficulty_flags(parent: Path, tasks: list[dict] | None = None) -> dict[str, dict]:
    """整批的难度信号：哪些题像地狱（含绝对命中和本批最重的那几条）。

    绝对命中看的是"跨栈大改、单侧特别大、状态订阅类要求特别多"这些形态；
    相对命中解决"小项目里也有相对最复杂的那道"：本批改动够大、题面语义不止一组的题
    里，按复杂度分取最重的前 15%（至少一条）。两路都只是"要人判一次"的信号，
    落表的值仍以 `verify/round-1.meta.json` 为准。
    """
    key = str(parent)
    if key in _DIFFICULTY_FLAG_CACHE:
        return _DIFFICULTY_FLAG_CACHE[key]
    if tasks is None:
        tasks = [task for task in C.select_tasks(parent, None) if not C.is_skipped(task)]
    info: dict[str, dict] = {}
    for task in tasks:
        folder = task["子文件夹名称"]
        facts = C.read_json(C.task_paths(parent, folder)["verify"] / "round-1.facts.json", {}) or {}
        if not facts:
            continue
        detected = C.detect_difficulty(facts)
        info[folder] = {"编号": task["编号"], "等级": detected["等级"],
                        "依据": list(detected["依据"]), "命中的形态": detected["命中条"],
                        "说明": detected["说明"], "复杂度分": detected["复杂度分"],
                        "候选": detected["相对候选"]}
    share = max(1, int(round(len(info) * C.DIFFICULTY_RELATIVE_SHARE)))
    candidates = [folder for folder, item in info.items()
                  if item["候选"] and item["等级"] != C.DIFFICULTY_HELL]
    candidates.sort(key=lambda folder: -info[folder]["复杂度分"])
    for folder in candidates[:share]:
        item = info[folder]
        item["等级"] = C.DIFFICULTY_HELL
        item["命中的形态"] = "本批里最重的几条"
        item["依据"] = item["依据"] + [
            f"本批里改动与需求最重的前 {share} 条之一（复杂度分 {item['复杂度分']}）"]
    _DIFFICULTY_FLAG_CACHE[key] = info
    return info


def difficulty_problems(value: str) -> list[str]:
    """任务难度只在「困难 / 地狱」两档里取值：平台两档都收，写法不对建单会挂。

    这是**字段取值合法性**，不是难度闸门：2026-09-30 起题面难度一律在出题阶段
    （`$gsb-prompt-create`）校验，生产阶段不再按题面难度拦停。
    """
    if value in C.DIFFICULTY_LEVELS:
        return []
    return [f"任务难度取值不合法: {value or '<空>'}，"
            f"只能是 {' / '.join(C.DIFFICULTY_LEVELS)}"]


def difficulty_advisory(parent: Path, folder: str, row: dict,
                        detected: dict | None = None) -> list[str]:
    """难度**填值建议**（提示级，不拦写表、不拦建单）。

    2026-09-30 起，题面难度在所有生产环节都不再拦停：G16 / G17 的校验在出题阶段
    （`$gsb-prompt-create` 的 `check_prompt_g16.py`）已经逐条做过一遍，生产阶段再拦一次
    只会让同一批数据在跑题、落表、建单三个地方各停一回。

    这里只保留两条对填值有用的建议：

    - 表里写了「地狱」但题面拿不出两项地狱特征：建议按「困难」收（平台两档都收，
      困难不会被 G17 打回）；
    - 产物信号像「地狱」而这一条还没写过题面判定：提醒补一次判定，别让默认值堆满整列。
    """
    notes: list[str] = []
    prompt_row = workbook_row(parent, folder)
    prompt = str(prompt_row.get("提示词") or "")
    meta = load_task_meta(parent, folder)
    level = str(row.get("任务难度") or "").strip()
    if level == C.DIFFICULTY_HELL and prompt:
        if D.hell_problems(C.DIFFICULTY_HELL, prompt, meta):
            notes.append("表里写的是地狱，但题面拿不出两项地狱特征，建议按困难收")
    if detected is None:
        detected = difficulty_flags(parent).get(folder)
    explicit, _ = task_meta_difficulty(parent, folder)
    if (detected and detected.get("等级") == C.DIFFICULTY_HELL
            and not explicit and level != C.DIFFICULTY_HELL):
        notes.append("产物信号像地狱，但还没有题面判定；拿得出两项地狱特征再标地狱")
    return notes


def difficulty_hint(parent: Path, folder: str, row: dict) -> str:
    """题面判定和产物信号打架时点一句：不改表，只提醒复核。

    自动判定不会打架（表里就是按信号写的），会打架的只有人在 meta 里写的判定，
    所以这里点出来的是"人写困难、产物像地狱"，反过来也提醒一句。
    """
    facts = C.read_json(C.task_paths(parent, folder)["verify"] / "round-1.facts.json", {}) or {}
    if not facts:
        return ""
    value = str(row.get("任务难度") or "").strip()
    explicit, _ = task_meta_difficulty(parent, folder)
    if explicit and value and explicit != value:
        return (f"表里写的是 {value}，题面判定写的是 {explicit}；"
                "两者对不上，确认一下哪一边是最终结论")
    detected = difficulty_flags(parent).get(folder)
    if not detected or not value or detected["等级"] == value:
        return ""
    detail = "；".join(detected["依据"][:3]) or detected["说明"]
    return (f"任务难度写的是 {value}，按产物与过程信号是 {detected['等级']}"
            f"（{detail}）；确认是有意为之，还是该按 references/result-workbook.md 的口径改判")


def difficulty_distribution(parent: Path, rows: list[dict]) -> dict:
    """整批难度分布 + 没判定的编号 + 判定与机器信号不一致的编号，给 validate 用。"""
    counts = {level: 0 for level in C.DIFFICULTY_LEVELS}
    conflict: list[str] = []
    unjudged: list[str] = []
    flags = difficulty_flags(parent)
    for row in rows:
        value = str(row.get("任务难度") or "").strip()
        if value in counts:
            counts[value] += 1
        folder = str(row.get("子文件夹名称", "") or "")
        detected = flags.get(folder) if folder else None
        if not detected:
            continue
        if detected["等级"] == value:
            continue
        explicit, _ = task_meta_difficulty(parent, folder)
        if explicit:
            conflict.append(f"{row.get('编号')}（判定 {explicit}，信号 {detected['等级']}）")
        elif detected["等级"] == C.DIFFICULTY_HELL:
            unjudged.append(str(row.get("编号")))
    return {**counts, "还没判定": unjudged, "与信号不一致": conflict}


def difficulty_batch_warnings(parent: Path, rows: list[dict]) -> list[str]:
    """整批难度分布的口径提醒：不许整批一律困难，复杂的那几道要判成地狱。"""
    if len(rows) < 6:
        return []
    info = difficulty_distribution(parent, rows)
    out: list[str] = []
    if not info[C.DIFFICULTY_HELL]:
        out.append(f"整批 {len(rows)} 条全是困难：特别复杂的题要在验收时判成地狱，"
                   "逐条跑 gsb_result.py difficulty --detect 看信号"
                   + (f"（还有 {len(info['还没判定'])} 条没判定）" if info["还没判定"] else ""))
    if info["与信号不一致"]:
        out.append(f"这几条写的是人工判定，和机器信号对不上，确认是有意为之：{info['与信号不一致']}")
    return out


def validate_row(parent: Path, row: dict, *, require_review: bool = True) -> list[str]:
    problems: list[str] = []
    for column in ("编号", "User Prompt", "任务类型", "任务难度", "语言/框架",
                   "Harness 版本", "初始环境快照",
                   "A-模型名称", "B-模型名称", "A-SessionID", "B-SessionID",
                   "GSB 结论", "GSB 理由"):
        if not str(row.get(column, "")).strip():
            problems.append(f"缺 {column}")
    declared_harness = str(row.get("Harness 版本", "") or "").strip()
    if declared_harness and not HARNESS_VERSION_RE.fullmatch(declared_harness):
        problems.append(
            f"Harness 版本只能是纯版本号（例如 2.1.197），不能带 Claude Code 等后缀：{declared_harness!r}")
    if row.get("GSB 结论") not in R.VERDICTS:
        problems.append(f"结论取值不合法: {row.get('GSB 结论')}")
    folder = str(row.get("子文件夹名称", "") or "")
    problems.extend(difficulty_problems(str(row.get("任务难度", "") or "").strip()))
    problems.extend(env_level_problems(parent, folder, str(row.get("环境可复现等级", "") or "")))
    paths = C.task_paths(parent, folder) if folder else None
    facts = (C.read_json(paths["verify"] / "round-1.facts.json", {}) or {}) if paths else {}
    frozen = bool(folder) and C.is_frozen(parent, folder)
    # 2026-09-30 起难度不再在这里拦：题面难度在出题阶段校验，生产阶段只留
    # `difficulty_advisory()` 的填值建议与 `difficulty_hint()` 的复核提醒。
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
    if folder:
        # 交付完整性（A / B 各一份打分与描述）：冻结记录只查值是否合法，不要求复核文件
        integrity_problems, _ = I.record_problems(parent, folder, reason=reason,
                                                   require_review=not frozen)
        problems.extend(integrity_problems)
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
            actual_model = side_model(parent, folder, side)
            declared_model = str(row.get(f"{side}-模型名称", "") or "").strip()
            if actual_model and declared_model != actual_model:
                problems.append(
                    f"{side}-模型名称与这一侧实际运行模型不一致："
                    f"表里 {declared_model or '(空)'}，实际 {actual_model}")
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
    hint = difficulty_hint(parent, folder, row)
    if hint:
        warnings.append(hint)
    # 结果表里的 Harness 版本是人填的档案值，和容器里实际跑出来的版本对不上要提醒一下
    declared = normalize_harness_version(row.get("Harness 版本"))
    if declared:
        for side in C.SIDES:
            actual_raw = str(side_harness(parent, folder, side).get("claude_version") or "").strip()
            actual = normalize_harness_version(actual_raw)
            if actual and declared != actual:
                warnings.append(f"{side} 实际跑的 claude 是 {actual}，结果表写的是 {declared}")
    return warnings


def cmd_validate(args) -> None:
    parent = Path(args.parent).expanduser().resolve()
    clear_difficulty_cache()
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
    warnings = R.same_ratio_warnings(texts)
    warnings.extend(difficulty_batch_warnings(parent, rows))
    C.print_json({"parent": str(parent), "rows": len(rows),
                  "bad": [r for r in report if r["问题"]], "batch_problems": batch,
                  "batch_warnings": warnings,
                  "难度分布": difficulty_distribution(parent, rows),
                  "warnings": [r for r in report if r["警告"]],
                  "ok": not any(r["问题"] for r in report) and not batch})


def cmd_difficulty(args) -> None:
    """验收时判难度：按事实卡给每道题一个建议，需要时写进题面判定文件。

    机器建议只负责把「像地狱」的挑出来逼人判一次，最终落表的值以
    `verify/round-1.meta.json` 为准：人写过的判定默认不改，要覆盖加 `--force`。
    `--execute` 只给机器建议地狱、又还没判定过的题起草判定；加 `--all` 连建议困难的
    一起写，这样每条都有一份判定记录。
    """
    parent = Path(args.parent).expanduser().resolve()
    tasks = C.select_tasks(parent, C.parse_range(args.range) if args.range else None)
    clear_difficulty_cache()
    flags = difficulty_flags(parent, [task for task in tasks if not C.is_skipped(task)])
    rows = {str(row.get("编号")): row for row in load_rows(parent)}
    items, written, kept = [], [], []
    for task in tasks:
        folder = task["子文件夹名称"]
        if C.is_skipped(task):
            items.append({"编号": task["编号"], "folder": folder, "建议": "",
                          "原因": "代码理解类，不占结果表，跳过"})
            continue
        item = {"编号": task["编号"], "folder": folder,
                "表里": str((rows.get(str(task["编号"])) or {}).get("任务难度") or "")}
        explicit, evidence = task_meta_difficulty(parent, folder)
        if explicit:
            item["题面判定"] = explicit
            item["判定依据"] = evidence
        detected = flags.get(folder)
        if not detected:
            item.update({"建议": "", "原因": "还没有事实卡，先跑 gsb_facts.py --execute"})
            items.append(item)
            continue
        item.update({"建议": detected["等级"], "依据": detected["依据"],
                     "命中的形态": detected["命中的形态"], "说明": detected["说明"]})
        # 2026-09-29 平台口径：题面难度分两层——下限（G16，不到困难直接废弃）与
        # 上限（G17，标地狱要拿得出地狱特征）。产物规模只作为"要不要复核"的提示。
        prompt_row = workbook_row(parent, folder)
        prompt = str(prompt_row.get("提示词") or "")
        task_type = str(prompt_row.get("任务类型") or "")
        meta = load_task_meta(parent, folder)
        floor = D.floor_problems(prompt, task_type, meta)
        ceiling = D.hell_problems(C.DIFFICULTY_HELL, prompt, meta)
        item["题面特征"] = list(D.evaluate_prompt(prompt, task_type)["特征"])
        if floor:
            item["题面下限"] = floor
        if ceiling:
            item["题面上限"] = ceiling
        if item["建议"] == C.DIFFICULTY_HELL and ceiling:
            # 拿不出地狱特征就按困难收：平台两档都收，困难不会被 G17 打回
            item["建议"] = C.DIFFICULTY_HARD
            item["降档说明"] = "产物规模像地狱，但题面拿不出两项地狱特征，按困难收"
        # 人写过的判定默认不动；但"机器说地狱、人写困难又没写理由"这种默认值堆出来的
        # 旧判定，--execute 时按建议改写（要保留就在 meta 里补 任务难度依据）
        stale_override = bool(explicit) and detected["等级"] == C.DIFFICULTY_HELL \
            and explicit != C.DIFFICULTY_HELL and not evidence
        if explicit and not args.force and not stale_override:
            kept.append(folder)
            items.append(item)
            continue
        if args.execute and (args.all or detected["等级"] == C.DIFFICULTY_HELL):
            meta = load_task_meta(parent, folder)
            level, downgrade = suggested_level(parent, folder, detected)
            meta["任务难度"] = level
            basis = "；".join(detected["依据"]) or detected["说明"]
            meta["判定依据"] = f"{downgrade}；{basis}" if downgrade else basis
            meta["updated_at"] = C.now_iso()
            C.write_json(C.task_paths(parent, folder)["verify"] / "round-1.meta.json", meta)
            written.append(folder)
        items.append(item)
    judged = set(kept) | set(written)
    pending = [item["folder"] for item in items
               if item.get("建议") == C.DIFFICULTY_HELL and item["folder"] not in judged]
    below_floor = [f"{item['编号']} {item['folder']}" for item in items if item.get("题面下限")]
    summary = {"parent": str(parent), "execute": bool(args.execute), "条数": len(items),
               "写进题面判定": written, "保留已有判定": kept, "待判定": pending,
               "不达困难（G16，改题面或申诉）": below_floor,
               "建议分布": {level: sum(1 for i in items if i.get("建议") == level)
                            for level in C.DIFFICULTY_LEVELS}}
    if args.verbose:
        summary["明细"] = items
    C.print_json(summary)


def write_difficulty_judgement(parent: Path, folder: str, detected: dict) -> dict:
    """按机器信号给这一条起草难度判定（写进 verify/round-1.meta.json）。"""
    meta = load_task_meta(parent, folder)
    level, downgrade = suggested_level(parent, folder, detected)
    meta["任务难度"] = level
    basis = "；".join(detected["依据"]) or detected["说明"]
    meta["判定依据"] = f"{downgrade}；{basis}" if downgrade else basis
    meta["updated_at"] = C.now_iso()
    C.write_json(C.task_paths(parent, folder)["verify"] / "round-1.meta.json", meta)
    return meta


def cmd_restage(args) -> None:
    """收口重算：批级信号变了以后，把已经写进表的那几行补齐并重写。

    验收完一条就写一条，但有两类信号是**随整批变化**的：
    难度相对档（本批改动与需求最重的前 15%）随事实卡变多而变，早写的行可能后来才够得上
    地狱；批级查重（句首雷同 / 整句重复 / 长度差）只在两条以上之间成立，新写的行可能让
    旧行命中。
    难度本身**不再拦表**（2026-09-30 起题面难度在出题阶段校验），这里只处理填值建议：
    `--execute` 时按机器信号补一次 `round-1.meta.json` 的判定（拿不出两项地狱特征就按
    困难收），并覆盖重写这些行（表里的 `任务难度` 与 `更新时间` 跟着更新）。
    查重命中的不自动改，列出来等人判断。
    """
    parent = Path(args.parent).expanduser().resolve()
    numbers = C.parse_range(args.range) if args.range else None
    clear_difficulty_cache()
    tasks = [task for task in C.select_tasks(parent, numbers) if not C.is_skipped(task)]
    rows = {str(row.get("编号")): row for row in load_rows(parent)}
    flags = difficulty_flags(parent, tasks)
    affected, listed, rewritten = [], [], []
    for task in tasks:
        folder = task["子文件夹名称"]
        row = rows.get(str(task["编号"]))
        if not row:
            continue  # 还没写表的不归这里管：append 那条路自己会判
        problems = validate_row(parent, row)
        detected = flags.get(folder)
        notes = difficulty_advisory(parent, folder, row, detected)
        if not problems and not notes:
            continue
        # 难度不再拦表（2026-09-30 起在出题阶段校验），但「还没判定」与「写了地狱却拿不出
        # 地狱特征」这两类填值建议可以在收口时按机器信号补一次；其余问题属于文案或证据
        # 缺失，列出来等人工。
        def _is_difficulty(problem: str) -> bool:
            return ("任务难度" in problem or "G16" in problem or "G17" in problem
                    or "地狱特征" in problem or "难度特征" in problem)

        item = {"编号": task["编号"], "folder": folder, "问题": problems,
                "难度类": [p for p in problems if _is_difficulty(p)],
                "难度建议": notes}
        rest = [p for p in problems if not _is_difficulty(p)]
        if notes and detected and not rest:
            item["按机器信号补判定"] = detected["等级"]
            if args.execute:
                write_difficulty_judgement(parent, folder, detected)
                outcome = append_ready(parent, [int(task["编号"])], execute=True, overwrite=True)
                if int(task["编号"]) in [int(x) for x in outcome.get("appended", [])]:
                    rewritten.append(folder)
                else:
                    item["重写失败"] = outcome.get("skipped", [])
            affected.append(item)
        else:
            listed.append(item)
    # 批级查重：把已写表的理由放在一起再过一遍（冻结记录不参与，与 check 口径一致）
    frozen = C.submitted_status(parent)
    dedup_items = []
    for row in rows.values():
        folder = str(row.get("子文件夹名称") or "")
        text = str(row.get("GSB 理由") or "")
        if folder and text and folder not in frozen:
            dedup_items.append({"folder": folder, "理由": text,
                                "结论": str(row.get("GSB 结论") or ""),
                                "group": C.project_group(parent)})
    batch = R.cross_record_problems(dedup_items) if len(dedup_items) >= 2 else []
    batch.extend(R.baseline_issue_batch_problems(dedup_items))
    C.print_json({"parent": str(parent), "execute": bool(args.execute),
                  "已写表": len(rows), "受影响": affected, "需人工": listed,
                  "已重写": rewritten, "批级查重": batch,
                  "提示": "难度类影响 --execute 会自动补判定并重写；查重命中要人工改文案"})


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

    p = sub.add_parser("drop")
    p.add_argument("--parent", required=True)
    p.add_argument("--range", required=True,
                   help="要摘掉哪几行；产物重跑过、证据已经过期的行才摘")
    p.add_argument("--execute", action="store_true")
    p.add_argument("--confirm", default="")

    p = sub.add_parser("difficulty")
    p.add_argument("--parent", required=True)
    p.add_argument("--range", default="")
    p.add_argument("--execute", action="store_true",
                   help="把建议地狱的判定写进 verify/round-1.meta.json")
    p.add_argument("--all", action="store_true",
                   help="连建议困难的题也写一份判定记录")
    p.add_argument("--force", action="store_true",
                   help="覆盖已经写过的题面判定（默认不动人写过的任务难度）")
    p.add_argument("--verbose", action="store_true", help="打印每条的信号依据")
    p = sub.add_parser("restage")
    p.add_argument("--parent", required=True)
    p.add_argument("--range", default="")
    p.add_argument("--execute", action="store_true",
                   help="按机器信号补难度判定并覆盖重写受影响的行")
    return parser


def main() -> None:
    args = build_parser().parse_args()
    if args.command == "append" and args.execute:
        if args.confirm != "APPEND":
            C.die("append --execute 需要 --confirm APPEND")
    if args.command == "drop" and args.execute:
        if args.confirm != "DROP":
            C.die("drop --execute 需要 --confirm DROP")
    try:
        {"profile": cmd_profile, "append": cmd_append, "validate": cmd_validate,
         "difficulty": cmd_difficulty, "restage": cmd_restage,
         "drop": cmd_drop}[args.command](args)
    except C.GsbError as exc:
        C.die(str(exc))


if __name__ == "__main__":
    main()
