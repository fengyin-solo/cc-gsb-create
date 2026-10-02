#!/usr/bin/env python3
"""cc-gsb-create 的共享工具：路径、工作簿、git、容器、结果表读写。

所有脚本都从这里取口径，避免同一个规则在多个文件里各写一份。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
from datetime import datetime, timedelta
from functools import lru_cache
from pathlib import Path

SKILL_DIR = Path(__file__).resolve().parent.parent

WORKBOOK_NAME = "solo-create-prompts.xlsx"
WORKBOOK_SHEET = "prompts"
REPO_MANIFEST = "gsb-task-repos.json"
RESULT_NAME = "solo-gsb-result.xlsx"
RESULT_SHEET = "gsb"

# 2026-09-19 换用官方最新镜像：多架构（linux/amd64 + linux/arm64 同一个 tag），
# 网关、模型与 Git 都在镜像里，宿主机不需要装 Claude Code / Git，也没有启动脚本要下。
#
# 本机实测（arm64，Apple 芯片）：`docker pull` 单架构层直接命中 arm64；
# 容器里 claude 2.1.197 / git 2.39.5 都在，ANTHROPIC_BASE_URL=https://llm2.jzxhnh.com、
# ANTHROPIC_MODEL=auto_model/urm 由镜像自带，key 仍然走 --env-file。
DEFAULT_IMAGE = "adminfather/benzhi-claude-code2:20260919"
DEFAULT_KEY_FILE = "~/.codex/coding-agent-satisfaction/docker.env"
LEGACY_MODEL_NAME = "auto_model/urm"
# 2026-09-30 起 ark/urm-03 暂不可用，B 侧也改用 auto_model/urm，两侧同一个模型。
# 分侧覆盖与逐侧回读仍然保留：历史任务按 state.json 里记的实际模型提交，
# 不按这里的新默认值追溯改写。
SIDE_MODEL_NAMES = {
    "A": "auto_model/urm",
    "B": "auto_model/urm",
}
MODEL_ENV_KEYS = (
    "ANTHROPIC_MODEL",
    "ANTHROPIC_DEFAULT_OPUS_MODEL",
    "ANTHROPIC_DEFAULT_SONNET_MODEL",
    "ANTHROPIC_DEFAULT_HAIKU_MODEL",
    "CLAUDE_CODE_SUBAGENT_MODEL",
)

# 模型并发默认起点：5 路。
#
# 2026-09-29 分模型实测：网关账号级 max_parallel_requests=6；两侧模型请求共用
# 同一个 key。保留 1 路给生产侧内部请求和抖动余量，整机按 5 收口。2026-09-30 起
# 两侧同用 auto_model/urm，不再按模型把额度拆成 A2/B3；分侧上限等于整机上限，
# 实际并发只由整机 5 与账号级额度收口（见 gsb_runner.SIDE_PARALLEL_CEILINGS）。
# 实际硬上限由 gsb_runner.GATEWAY_CONCURRENCY_CEILING 管。
DEFAULT_PARALLEL = 5

# 整机共享的运行时目录：同一把 key 打同一个网关就是同一份额度，档位与槽位都放这里，
# 不放在各自的项目目录里（2026-09-21 实测：按项目各存一份时谁也不知道谁在撞）。
# 测试用 CC_GSB_RUNTIME_HOME 指到临时目录，别把真实额度状态写脏。
RUNTIME_HOME_ENV = "CC_GSB_RUNTIME_HOME"
DEFAULT_RUNTIME_HOME = "~/.codex/cc-gsb-create/runtime"

SIDES = ("A", "B")
SIDE_PORT_BASE = {"A": 5100, "B": 5500}

# 出题侧会生成、但本期不接受的任务类型
SKIP_TASK_TYPES = {"代码理解"}

# 提交时要排除的构建产物与依赖目录片段（.gitignore 之外的兜底）
#
# 2026-09-19 实测：模型把 1.9 GB 的 Maven 工具链装进 workspace 的 .tools/，
# 提交后 .git 膨胀到 1.4 GB，push 变成 180 秒超时 + SSL 报错，一条数据卡死几小时。
# 所以这里除了构建产物，还要挡住"下到工作区的依赖/工具/包管理器缓存"。
ARTIFACT_PATH_BLACKLIST = (
    "dist/", "build/", "out/", ".vite/", "coverage/", ".next/", "target/",
    ".tools/", "node_modules/", ".m2/", ".gradle/", "vendor/", ".venv/",
    "venv/", "__pycache__/", ".pnpm-store/", ".yarn/cache/", ".cargo/",
    ".nuget/", ".stack-work/", "Pods/", ".terraform/",
)

# 按后缀挡：压缩包与二进制依赖同样不该进产物快照
ARTIFACT_SUFFIX_BLACKLIST = (
    ".jar", ".war", ".ear", ".zip", ".tar", ".tar.gz", ".tgz", ".gz",
    ".iso", ".dmg", ".exe", ".dll", ".so", ".dylib", ".whl",
)

# 目录名要按**路径片段**匹配，不能拿 "out/" 直接做子串判断：
# 2026-09-19 那批实测，src/views/about/index.vue 与 src/components/layout/AppFooter.vue
# 都因为名字里带 out 加斜杠被当成构建产物、从产物快照里剔掉，模型改的正文没进 commit，
# 工作区却留着改动，产物与录屏对不上。这里改成"目录片段 + 末尾斜杠"。
_ARTIFACT_DIR_RE = re.compile(
    "|".join("(?:^|/)" + re.escape(token.lower()) for token in ARTIFACT_PATH_BLACKLIST)
)

# 产物快照的体积闸门：超过就不推，报出来等人工/重跑，别拿几小时去撞 GitHub
ARTIFACT_MAX_FILES = 200
ARTIFACT_MAX_BYTES = 50 * 1024 * 1024


def artifact_limits() -> tuple[int, int]:
    """体积闸门阈值；确有大改动要用显式环境变量放宽，不要偷偷改常量。"""
    def _int(name: str, default: int) -> int:
        try:
            value = int(os.environ.get(name, "") or 0)
        except ValueError:
            return default
        return value if value > 0 else default

    return _int("GSB_ARTIFACT_MAX_FILES", ARTIFACT_MAX_FILES), \
        _int("GSB_ARTIFACT_MAX_BYTES", ARTIFACT_MAX_BYTES)


def is_artifact_path(path: str) -> bool:
    """这个路径算不算构建产物 / 依赖 / 工具目录（不该进产物快照）。"""
    text = str(path or "").replace("\\", "/")
    lowered = text.lower()
    if _ARTIFACT_DIR_RE.search(lowered):
        return True
    return any(lowered.endswith(suffix) for suffix in ARTIFACT_SUFFIX_BLACKLIST)


# ---------------------------------------------------------------- 环境可复现等级
#
# 这列会作为 `repro_level` 提到平台上，平台是 select，只收下面三个值，口径必须由仓库
# 本身推出来，不能凭印象填。2026-09-20 吃亏过一次：cc-01642 是纯前端项目，仓库里带着
# docker-compose.yml + Dockerfile，一条 `docker compose up -d` 就能起整个站点，却被填成
# 「无外部依赖」——只看到了"不依赖后端"，漏掉了"已经容器化"。
ENV_LEVEL_NO_DEP = "无外部依赖"
ENV_LEVEL_EXTERNAL = "有外部依赖，未容器化"
ENV_LEVEL_CONTAINERIZED = "已容器化，可一键起环境"
ENV_LEVELS = (ENV_LEVEL_NO_DEP, ENV_LEVEL_EXTERNAL, ENV_LEVEL_CONTAINERIZED)

# 一条命令就能把环境起全的容器编排文件
COMPOSE_FILENAMES = ("docker-compose.yml", "docker-compose.yaml", "compose.yml", "compose.yaml")
DOCKERFILE_NAMES = ("dockerfile",)

# 需要另一个进程或服务才能用的依赖信号：服务端框架、数据库与消息队列的客户端。
# 只调 HTTP 接口（axios 之类）不算：很多纯前端项目把数据放在源码或本地存储里，
# 这里要判的是"这个仓库自己跑不起来、得先有别的服务"。
EXTERNAL_SERVICE_MARKERS = (
    # Node：服务端框架与外部数据库/队列客户端
    "express", "koa", "fastify", "@hapi/", "@nestjs/", "meteor",
    "mysql", "mysql2", "pg", "sequelize", "typeorm", "prisma", "mongoose",
    "mongodb", "redis", "ioredis", "amqplib", "kafkajs", "grpc",
    "next", "nuxt", "socket.io",
    # Python
    "django", "flask", "fastapi", "tornado", "gunicorn", "uvicorn",
    "sqlalchemy", "psycopg", "pymysql", "mysqlclient", "pymongo",
    "celery", "kombu", "alembic", "peewee",
    # Java / Kotlin / Scala
    "spring-boot-starter", "spring-data", "mybatis", "hibernate",
    "mysql-connector", "postgresql", "jedis", "lettuce", "kafka-clients",
    # Go
    "gorm.io", "go-sql-driver/mysql", "jackc/pgx", "mongo-driver",
    "go-redis", "gin-gonic/gin", "labstack/echo", "gofiber/fiber", "beego",
    # PHP / Ruby / .NET
    "laravel/framework", "thinkphp", "pdo_mysql", "mysqli",
    "rails", "sidekiq", "activerecord",
    "entityframeworkcore", "npgsql", "microsoft.data.sqlclient", "dapper",
)

# 只有这些文件会被读内容，避免把依赖目录扫一遍
_MANIFEST_NAMES = (
    "package.json", "requirements.txt", "pyproject.toml", "pipfile",
    "pom.xml", "build.gradle", "build.gradle.kts", "go.mod",
    "composer.json", "gemfile", "cargo.toml",
)
_SCAN_SKIP_DIRS = {".git", "node_modules", "dist", "build", "target", ".venv", "venv",
                   "__pycache__", ".tools", "vendor", ".next", "coverage", ".gradle"}
_MANIFEST_MAX_BYTES = 512 * 1024


def _iter_repo_files(root: Path, max_depth: int = 3) -> list[Path]:
    """按层数上限列文件，跳过依赖与产物目录；只用来判环境等级，不做全仓扫描。"""
    root = Path(root)
    found: list[Path] = []
    if not root.exists():
        return found
    stack = [(root, 0)]
    while stack:
        current, depth = stack.pop()
        try:
            entries = sorted(current.iterdir())
        except OSError:
            continue
        for entry in entries:
            if entry.is_dir():
                if entry.name in _SCAN_SKIP_DIRS or entry.name.startswith("."):
                    continue
                if depth + 1 <= max_depth:
                    stack.append((entry, depth + 1))
                continue
            found.append(entry)
    return found


def _compose_first_service(path: Path) -> str:
    """compose 文件里 services: 之后的第一条服务名；没有服务返回空串。"""
    try:
        text = path.read_text(encoding="utf-8", errors="replace")[:_MANIFEST_MAX_BYTES]
    except OSError:
        return ""
    lines = text.splitlines()
    for index, line in enumerate(lines):
        if line.strip().startswith("services:"):
            for follow in lines[index + 1:]:
                if not follow.strip() or follow.lstrip().startswith("#"):
                    continue
                if not follow.startswith((" ", "\t")):
                    break  # services 段落到此结束
                stripped = follow.strip()
                if stripped.endswith(":") and not stripped.startswith("-"):
                    return stripped[:-1]
                break
    return ""


def detect_env_level(repo_root: Path) -> dict:
    """按仓库实际内容判定「环境可复现等级」，返回等级 + 判定依据。

    规则顺序固定，命中即停：
      1) 有 compose 文件且至少一个 service → 已容器化，可一键起环境；
      2) 没有 compose、但有 Dockerfile：还有外部服务信号 → 有外部依赖，未容器化；
         没有外部服务信号 → 已容器化，可一键起环境（docker build + docker run 两步）；
      3) 没有容器文件、但命中外部服务信号 → 有外部依赖，未容器化；
      4) 都没有 → 无外部依赖。
    """
    root = Path(repo_root)
    evidence: list[str] = []
    compose: list[str] = []
    dockerfiles: list[str] = []
    manifests: list[Path] = []
    for path in _iter_repo_files(root):
        name = path.name.lower()
        rel = str(path.relative_to(root))
        if name in COMPOSE_FILENAMES:
            service = _compose_first_service(path)
            if service:
                compose.append(f"{rel}（service: {service}）")
        elif name in DOCKERFILE_NAMES or name.endswith(".dockerfile"):
            dockerfiles.append(rel)
        elif name in _MANIFEST_NAMES or name.endswith(".csproj"):
            manifests.append(path)

    hits: list[str] = []
    for path in manifests:
        try:
            text = path.read_text(encoding="utf-8", errors="replace")[:_MANIFEST_MAX_BYTES].lower()
        except OSError:
            continue
        rel = str(path.relative_to(root))
        for marker in EXTERNAL_SERVICE_MARKERS:
            if marker in text:
                hits.append(f"{rel} 含 {marker}")
                break
    for name in ("backend", "server", "api", "service", "services"):
        candidate = root / name
        if candidate.is_dir() and any(
                (candidate / manifest).exists()
                for manifest in ("package.json", "requirements.txt", "pyproject.toml",
                                 "pom.xml", "build.gradle", "go.mod", "composer.json",
                                 "Gemfile", "Dockerfile")):
            hits.append(f"存在独立的 {name}/ 服务目录")

    if compose:
        return {"等级": ENV_LEVEL_CONTAINERIZED, "依据": compose, "需要人工确认": False,
                "说明": "有 compose 文件且带 service，一条 docker compose up -d 能起整套环境"}
    if dockerfiles:
        evidence.extend(f"{item}（Dockerfile）" for item in dockerfiles)
        if hits:
            return {"等级": ENV_LEVEL_EXTERNAL, "依据": evidence + hits, "需要人工确认": True,
                    "说明": "只有 Dockerfile、没有 compose，且还有外部服务信号，一条命令起不全"}
        return {"等级": ENV_LEVEL_CONTAINERIZED, "依据": evidence, "需要人工确认": True,
                "说明": "只有 Dockerfile，需要 docker build 与 docker run 两步"}
    if hits:
        return {"等级": ENV_LEVEL_EXTERNAL, "依据": hits, "需要人工确认": False,
                "说明": "命中外部服务依赖，仓库自己跑不起来"}
    return {"等级": ENV_LEVEL_NO_DEP, "依据": [], "需要人工确认": False,
            "说明": "没有容器文件，也没有外部服务依赖"}


def env_level_repo(parent: Path, folder: str | None = None) -> Path | None:
    """挑一个能代表这批数据的仓库路径：优先任务目录下 originA（基准提交的克隆）。"""
    parent = Path(parent)
    if folder:
        candidate = parent / folder / "originA"
        if candidate.exists():
            return candidate
    manifest = read_json(parent / REPO_MANIFEST, {}) or {}
    for task in manifest.get("tasks", []) or []:
        candidate = parent / str(task.get("folder", "")) / "originA"
        if candidate.exists():
            return candidate
    return None


# ---------------------------------------------------------------- 任务难度
# 平台结果表的 `difficulty` 只有「困难 / 地狱」两档，选题难度天然有高有低，
# 所以不许整批一律填困难：特别复杂的那几道要在验收时判成地狱。
#
# 这里的自动判定是**提示**，不是结论：机器只负责把「像地狱」的挑出来逼人判一次，
# 真正落表的值以 `verify/round-1.meta.json` 为准（人工判定优先，其次用项目默认值）。
# 判据只用本地能复算的证据：两侧产物 diff 的路径与规模、轨迹的返工规模、题面语义。

DIFFICULTY_HARD = "困难"
DIFFICULTY_HELL = "地狱"
DIFFICULTY_LEVELS = (DIFFICULTY_HARD, DIFFICULTY_HELL)

# 阈值按四个已完成项目的历史判定校准（cc-01642 / cc-9900003 / cc-02051 / solo-6600035），
# 目标是只挑出明显更重的那几道，不是给全批升档。
DIFFICULTY_BIG_DIFF_FILES = 40       # 单侧改动这么多文件，不解释也算地狱
DIFFICULTY_BIG_DIFF_TOTAL = 70       # 两侧合起来这么多文件同理
DIFFICULTY_CROSS_STACK_FILES = 30    # 跨前后端且改到这个规模
DIFFICULTY_RELATIVE_FILES = 8        # 够上"本批最重"候选的最小规模
DIFFICULTY_RELATIVE_SHARE = 0.15     # 每批按比例取最重的几条当候选
DIFFICULTY_GRIND_FILES = 15          # 过程曲折（调用/失败很多）加上这个规模
DIFFICULTY_HEAVY_TOOL_CALLS = 150    # 单侧工具调用到这个数算过程曲折
DIFFICULTY_HEAVY_FAILURES = 10       # 单侧失败调用到这个数算过程曲折

# 前后端只按「顶层目录名 + 文件后缀」分：一眼能看出来的才算，
# 免得 src/api/comment.ts 这种前端接口层文件被当成后端，凭空判出「跨栈」。
_FRONTEND_ROOTS = ("frontend", "web", "client", "ui", "www", "public", "portal", "admin")
_FRONTEND_SUFFIXES = (".vue", ".tsx", ".jsx", ".svelte", ".html", ".css", ".scss", ".less")
_BACKEND_ROOTS = ("backend", "server", "service", "services", "cmd", "internal",
                  "handler", "handlers", "dao")
_BACKEND_SUFFIXES = (".py", ".java", ".kt", ".go", ".rb", ".php", ".cs", ".sql")
_BACKEND_MANIFESTS = ("pom.xml", "build.gradle", "build.gradle.kts", "go.mod",
                      "requirements.txt", "gemfile", "composer.json")


def _path_tier(path: str) -> str:
    """这条改动路径属于哪一侧：frontend / backend / 空（分不出来）。"""
    parts = [part for part in str(path or "").split("/") if part]
    if not parts:
        return ""
    top = parts[0].lower()
    name = parts[-1].lower()
    suffix = name[name.rfind("."):] if "." in name else ""
    if top.startswith("frontend") or top in _FRONTEND_ROOTS or suffix in _FRONTEND_SUFFIXES:
        return "frontend"
    if top in _BACKEND_ROOTS or suffix in _BACKEND_SUFFIXES or name in _BACKEND_MANIFESTS:
        return "backend"
    return ""
_CONTRACT_PATH_RE = re.compile(
    r"migration|schema|entit|models?/|repositor|mapper|controller|router|routes?/|"
    r"middleware|auth|permission|token|interceptor|api/",
    re.IGNORECASE,
)

_DEMAND_SPLIT_RE = re.compile(r"[；;。]")

# 题面语义分六组：一个需求里同时要求好几组，才是真的复杂，而不是字数多。
_SEMANTIC_GROUPS = (
    ("状态与生命周期", ("状态", "受理", "流转", "有效期", "过期", "失效", "取消", "撤回",
                        "归档", "时间线", "变更", "历史记录", "生命周期", "进度")),
    ("统计与聚合", ("汇总", "合计", "统计", "平均", "占比", "图表", "条形图", "排行",
                    "分布", "同比", "环比")),
    ("权限与范围", ("权限", "访问范围", "可见", "角色", "身份", "无权限", "只读")),
    ("订阅与提醒", ("订阅", "提醒", "通知", "推送")),
    ("联动与口径", ("一致", "同步", "联动", "实时", "对应", "同一份", "口径")),
    ("批量与上限", ("批量", "上限", "最多", "不超过", "逐条", "一次性", "达到上限")),
)
_CORE_SEMANTIC = ("状态与生命周期", "权限与范围", "订阅与提醒")


def _diff_paths(diff: dict) -> list[str]:
    return [str(item.get("path") or "").strip()
            for item in (diff.get("files") or []) if str(item.get("path") or "").strip()]


def semantic_groups(prompt: str) -> list[str]:
    """题面里同时出现了哪几组复杂语义：状态流转、统计聚合、权限范围、订阅提醒等。"""
    text = str(prompt or "")
    return [name for name, words in _SEMANTIC_GROUPS if any(word in text for word in words)]


def detect_difficulty(facts: dict) -> dict:
    """按题面与两侧产物的本地证据给出「任务难度」建议，返回等级 + 判定依据。

    命中下面任何一条就建议地狱（都是明显更重的形态，不是给全批升档）：
      1) 跨前后端，且单侧改动 ≥ 25 个文件；
      2) 单侧改动 ≥ 40 个文件，或两侧合计 ≥ 70 个文件；
      3) 题面语义 ≥ 3 组，且并列需求 ≥ 5 件，且单侧改动 ≥ 8 个文件；
      4) 状态流转 / 权限范围 / 订阅提醒 里命中 ≥ 2 组，且并列需求 ≥ 5 件、单侧 ≥ 10 个文件；
      5) 过程曲折（单侧工具调用 ≥ 150 或失败 ≥ 10 次），且单侧改动 ≥ 15 个文件。
    其余一律建议困难。这只是建议：落表的值以 `verify/round-1.meta.json` 的人工判定为准。
    """
    sides = [facts.get(side) or {} for side in SIDES]
    diffs = [side.get("diff") or {} for side in sides]
    traces = [side.get("trace_summary") or {} for side in sides]
    prompt = str(facts.get("prompt") or "")

    counts = [int(diff.get("file_count") or 0) for diff in diffs]
    biggest, total = max(counts or [0]), sum(counts)
    clauses = [part.strip() for part in _DEMAND_SPLIT_RE.split(prompt) if len(part.strip()) >= 8]
    groups = semantic_groups(prompt)
    core = [name for name in groups if name in _CORE_SEMANTIC]
    calls = max([int(trace.get("tool_calls") or 0) for trace in traces] or [0])
    failures = max([int(trace.get("failed_calls") or 0) for trace in traces] or [0])

    cross_side, cross_sample = "", ""
    for side, diff in zip(SIDES, diffs):
        tiers = {path: _path_tier(path) for path in _diff_paths(diff)}
        front = [path for path, tier in tiers.items() if tier == "frontend"]
        back = [path for path, tier in tiers.items() if tier == "backend"]
        if front and back:
            cross_side, cross_sample = side, f"{front[0]} 与 {back[0]}"
            break
    contract = next((path for diff in diffs for path in _diff_paths(diff)
                     if _CONTRACT_PATH_RE.search(path)), "")

    evidence: list[str] = []
    hit = ""
    if cross_side and biggest >= DIFFICULTY_CROSS_STACK_FILES:
        hit = "跨前后端且改动规模大"
        evidence.append(f"{cross_side} 侧一次改动跨了前后端（{cross_sample}），"
                        f"单侧改动 {biggest} 个文件")
    elif biggest >= DIFFICULTY_BIG_DIFF_FILES:
        hit = "单侧改动特别大"
        evidence.append(f"单侧改动 {biggest} 个文件")
    elif total >= DIFFICULTY_BIG_DIFF_TOTAL:
        hit = "两侧改动合计特别大"
        evidence.append(f"两侧改动合计 {total} 个文件")
    elif len(groups) >= 3 and len(clauses) >= 5 and biggest >= 8:
        hit = "题面语义复杂且要求多"
        evidence.append(f"题面同时要求 {'、'.join(groups)}，并列写着 {len(clauses)} 件事")
    elif len(core) >= 2 and len(clauses) >= 5 and biggest >= 10:
        hit = "状态流转与权限订阅类要求多"
        evidence.append(f"题面同时要求 {'、'.join(core)}，并列写着 {len(clauses)} 件事")
    elif (calls >= DIFFICULTY_HEAVY_TOOL_CALLS or failures >= DIFFICULTY_HEAVY_FAILURES) \
            and biggest >= DIFFICULTY_GRIND_FILES:
        hit = "过程曲折且改动规模大"
        evidence.append(f"单侧工具调用 {calls} 次、失败 {failures} 次，"
                        f"单侧改动 {biggest} 个文件")

    score = (biggest + 4 * len(groups) + 2 * len(clauses) + calls // 10
             + (5 if cross_side else 0) + (2 if contract else 0))
    level = DIFFICULTY_HELL if hit else DIFFICULTY_HARD
    if hit:
        note = f"{hit}，按特别复杂处理，验收时判一次难度"
    else:
        note = (f"没命中地狱级形态（单侧改动 {biggest} 个文件、两侧合计 {total} 个、"
                f"题面语义 {len(groups)} 组、并列需求 {len(clauses)} 件、"
                f"工具调用 {calls} 次），按困难处理")
    return {"等级": level, "依据": evidence, "命中条": hit, "需要人工确认": bool(hit),
            "复杂度分": score,
            # 相对候选：本批里改动够大、题面语义又不止一组的，按复杂度分再挑最重的几条
            "相对候选": bool(biggest >= DIFFICULTY_RELATIVE_FILES and len(groups) >= 2),
            "单侧改动": biggest, "两侧改动": total, "语义组": groups,
            "并列需求": len(clauses), "工具调用": calls, "失败调用": failures,
            "涉及契约文件": contract, "说明": note}


# 工作簿任务类型 → 结果表任务类型的映射，等平台枚举确定后只改这里
TASK_TYPE_MAP = {
    "代码生成": "代码生成",
    "缺陷修复": "缺陷修复",
    "功能迭代": "功能迭代",
    "代码重构": "代码重构",
    "工程化": "工程化",
}

KEEPALIVE = (
    "trap 'pkill -TERM -x claude 2>/dev/null; sleep 3; exit 0' TERM INT; sleep infinity & wait"
)

# 网络与依赖类的现场报错：装依赖、找不到解释器、源不可达这些都算环境噪声
DEP_NET_ERROR_RE = re.compile(
    r"command not found|ensurepip|No matching distribution|Could not find a version|"
    r"npm ERR!|ETIMEDOUT|ECONNREFUSED|ENOTFOUND|EAI_AGAIN|ECONNRESET|"
    r"certificate|proxy|Could not fetch URL|Temporary failure in name resolution",
    re.IGNORECASE,
)


def looks_like_env_failure(text: str) -> bool:
    """一段报错是不是网络或依赖这类环境现场，不是模型改出来的问题。"""
    return bool(DEP_NET_ERROR_RE.search(str(text or "")))


# 网关"限流"而不是"故障"的现场：这类要降并发 + 退避重排，不要判成整批暂停
THROTTLE_MARKERS = (
    "max_parallel_requests", "ratelimiterror", "rate limit exceeded",
    "rate_limit_error", "too many requests", '"status":429', '"status": 429',
    "error_status\":429", "429 too many requests",
    # 2026-09-21 实测：网关把"账号额度打满"写成 TPM 报文（HTTP 429），
    # 而真实的长请求表现出来是 504 超时。这几个词是同一个原因的另一种写法，
    # 不认它就会把限流误判成"网关挂了"。
    "tokens per minute", "tpm limit", "tokens per minute (tpm) limit",
    "limit of the associated endpoint",
)


def looks_like_throttle(text: str) -> bool:
    """这段输出是不是网关按并发/速率限流（429），而不是网络断了。"""
    lowered = str(text or "").lower()
    return any(marker in lowered for marker in THROTTLE_MARKERS)


def throttle_marker(text: str) -> str:
    """给限流现场分型：账号级并发、模型组 TPM、5xx 压力还是普通 rate limit。"""
    lowered = str(text or "").lower()
    if "max_parallel_requests" in lowered:
        return "max_parallel_requests"
    if any(marker in lowered for marker in (
            "tokens per minute", "tpm limit", "tokens per minute (tpm) limit",
            "limit of the associated endpoint")):
        return "tokens_per_minute"
    if any(marker in lowered for marker in ("502 bad gateway", "503 service",
                                            "504 gateway", "5xx_error_status")):
        return "5xx_error_status"
    if any(marker in lowered for marker in (
            "ratelimiterror", "rate limit exceeded", "rate_limit_error",
            "too many requests", '"status":429', '"status": 429',
            "error_status\":429", "429 too many requests")):
        return "rate_limit"
    return ""

CLAUDE_FLAGS = [
    "--safe-mode",
    "--disable-slash-commands",
    "--setting-sources",
    "",
    "--settings",
    '{"autoMemoryEnabled":false}',
    "--strict-mcp-config",
    "--mcp-config",
    '{"mcpServers":{}}',
    "--tools",
    "Bash,Read,Write,Edit,Glob,Grep",
    "--dangerously-skip-permissions",
]
PRINT_FLAGS = ["-p", "--output-format", "stream-json", "--verbose"]

MAX_ATTEMPTS_PER_SIDE = 3
MAX_NOCHANGE_ATTEMPTS = 3


class GsbError(RuntimeError):
    """流程级的硬错误：带着它停下并报给用户，不要继续猜。"""


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


# ------------------------------------------------------- 提交时效（平台 G15）
#
# 2026-10-01 甲方口径：一条数据什么时候"产出"，由它两侧轨迹里最后一次带时间戳的
# 执行记录决定（A / B 取较晚的那个），产出时间决定一条硬截止——
#
#   产出在 20:00 之前 → 当天 20:00 前必须提交
#   产出在 20:00 及以后 → 次日 14:00 前提交
#
# 超时不是返修，是直接废弃（平台规则码 G15，实测判词「超出提交时间，拒收数据」）。
# 判定用的是**首次提交**时间。这条公式拿平台 69 条 G15 判词逐条回测过，0 反例；
# 边界（正好 20:00:00）没有实测样本，按"20:00 及以后算次日"处理。
#
# 推论：截止由轨迹封口时间定死，我们后面跑得再快也改不了；能动的只有"什么时候让
# 轨迹封口"。两侧只要有一侧跨过 20:00，整条就落到次日 14:00（取较晚的那个）。
DEADLINE_CUTOFF_HOUR = 20
DEADLINE_SLEEP_HOUR = 14
DEADLINE_URGENT_SECONDS = 3600

_TRACE_END_CACHE: dict[tuple[str, int, int], datetime | None] = {}


def parse_trace_time(value) -> datetime | None:
    """轨迹里的时间戳（多带 Z 的 UTC）换成带本地时区的 datetime。"""
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).astimezone()
    except ValueError:
        return None


def trace_end_time(path) -> datetime | None:
    """轨迹里最后一次带 timestamp 的执行记录时间（平台 G15 判的就是这个）。

    轨迹尾部的 last-prompt / ai-title 这类记录没有 timestamp，跳过；
    按「文件大小 + mtime」缓存，同一进程里反复问不会反复读整份轨迹。
    """
    path = Path(path)
    try:
        stat = path.stat()
    except OSError:
        return None
    key = (str(path), int(stat.st_size), int(stat.st_mtime))
    if key in _TRACE_END_CACHE:
        return _TRACE_END_CACHE[key]
    latest: datetime | None = None
    try:
        with path.open("r", encoding="utf-8") as handle:
            for line in handle:
                if '"timestamp"' not in line:
                    continue
                try:
                    record = json.loads(line)
                except json.JSONDecodeError:
                    continue
                moment = parse_trace_time(record.get("timestamp"))
                if moment and (latest is None or moment > latest):
                    latest = moment
    except OSError:
        latest = None
    _TRACE_END_CACHE[key] = latest
    return latest


def production_time(parent, folder: str) -> datetime | None:
    """一条数据的产出时间：A / B 两侧轨迹结束时间取较晚的那个。"""
    moments = [trace_end_time(side_dir(parent, folder, side, "traces") / "round-1.jsonl")
               for side in SIDES]
    live = [moment for moment in moments if moment]
    return max(live) if live else None


def submit_deadline(produced: datetime) -> datetime:
    """产出时间换算成提交截止：20:00 前产出当天 20:00 收口，20:00 起顺延次日 14:00。"""
    if produced.hour < DEADLINE_CUTOFF_HOUR:
        return produced.replace(hour=DEADLINE_CUTOFF_HOUR, minute=0, second=0, microsecond=0)
    return (produced + timedelta(days=1)).replace(
        hour=DEADLINE_SLEEP_HOUR, minute=0, second=0, microsecond=0)


def deadline_snapshot(produced: datetime | None, *, now: datetime | None = None,
                      urgent_seconds: int = DEADLINE_URGENT_SECONDS) -> dict:
    """产出时间 → 产出 / 截止 / 剩余秒 / 状态（ok|urgent|missed|unknown）。"""
    if not produced:
        return {"产出时间": "", "提交截止": "", "剩余秒": None, "状态": "unknown"}
    deadline = submit_deadline(produced)
    moment = now or datetime.now().astimezone()
    remaining = int((deadline - moment).total_seconds())
    if remaining < 0:
        state = "missed"
    elif remaining <= max(0, int(urgent_seconds)):
        state = "urgent"
    else:
        state = "ok"
    return {
        "产出时间": produced.isoformat(timespec="seconds"),
        "提交截止": deadline.isoformat(timespec="seconds"),
        "剩余秒": remaining,
        "状态": state,
    }


def deadline_for_task(parent, folder: str, *, now: datetime | None = None,
                      urgent_seconds: int = DEADLINE_URGENT_SECONDS) -> dict:
    """某条任务目录当前的时效快照；两侧还没轨迹时状态是 unknown。"""
    return deadline_snapshot(production_time(parent, folder), now=now,
                             urgent_seconds=urgent_seconds)


def humanize_seconds(seconds) -> str:
    """剩余时间说人话：3 小时 12 分 / 12 分 5 秒 / 已超 40 分钟。"""
    if seconds is None:
        return "-"
    value = int(seconds)
    late = value < 0
    value = abs(value)
    hours, rest = divmod(value, 3600)
    minutes, secs = divmod(rest, 60)
    if hours:
        text = f"{hours} 小时 {minutes} 分"
    elif minutes:
        text = f"{minutes} 分 {secs} 秒"
    else:
        text = f"{secs} 秒"
    return f"已超 {text}" if late else text


# ------------------------------------------------ 晚间收尾避让（跑题侧调度）
#
# 上一条的推论：截止由轨迹封口时间定死。两侧都赶在 20:00 前收尾的记录，只剩十几分钟
# 到一小时要跑完录屏、事实卡、理由、完整性、落表、建单——手写稿根本来不及，等于白跑
# 一整对。但只要**一侧**跨过 20:00，整条就落到次日 14:00。所以避让不是停跑：把这一对
# 里较晚起跑的那一侧压到 20:00 之后再起，另一侧照跑，产能不掉，危险窗口自然消失。
EVENING_CUTOFF = "20:00"                 # 平台口径的当日提交截止时刻
EVENING_MARGIN_MINUTES = 75              # 收尾要离截止留这么久才允许起跑
EVENING_ESTIMATE_MINUTES = 30            # 单侧预计时长（实测中位 29 分钟）
EVENING_HOLD_SIDE = "B"                  # 两侧都还没起跑时压住哪一侧

EVENING_OPTION_FLAGS = (
    ("evening_cutoff", "--evening-cutoff"),
    ("evening_margin_minutes", "--evening-margin-minutes"),
    ("evening_estimate_minutes", "--evening-estimate-minutes"),
    ("evening_hold_side", "--evening-hold-side"),
)


def add_evening_guard_options(parser) -> None:
    """给命令行挂上晚间避让的参数（runner / flow / supervise / batch 共用一套默认值）。"""
    parser.add_argument("--no-evening-guard", dest="evening_guard", action="store_false",
                        default=True,
                        help="关掉晚间收尾避让：默认会把预计落在平台当日提交截止前的侧"
                             "压到截止之后再起（截止取两侧较晚的收尾时间，只压一侧就够）；"
                             "关了就是宁可当场赶提交")
    parser.add_argument("--evening-cutoff", default=EVENING_CUTOFF, metavar="HH:MM",
                        help=f"平台口径的当日提交截止时刻，默认 {EVENING_CUTOFF}")
    parser.add_argument("--evening-margin-minutes", type=int, default=EVENING_MARGIN_MINUTES,
                        metavar="MIN",
                        help=f"收尾要离截止留这么久才允许起跑，默认 {EVENING_MARGIN_MINUTES} 分钟")
    parser.add_argument("--evening-estimate-minutes", type=int, default=EVENING_ESTIMATE_MINUTES,
                        metavar="MIN",
                        help=f"估这一侧还要跑多久，默认 {EVENING_ESTIMATE_MINUTES} 分钟")
    parser.add_argument("--evening-hold-side", default=EVENING_HOLD_SIDE, metavar="SIDE",
                        help=f"两侧都还没起跑时压住哪一侧，默认 {EVENING_HOLD_SIDE}")
    parser.add_argument("--no-evening-catchup", dest="evening_catchup", action="store_false",
                        default=True,
                        help="关掉过截止后的补平：默认过了当日截止以后，谁的侧数落后就优先起谁"
                             "（先把被压下来的一侧补上来，A 收一个就推一个落下的 B），"
                             "两边持平再恢复两侧同步推进")


def parse_clock(text, fallback: tuple[int, int] = (20, 0)) -> tuple[int, int]:
    """解析 `HH:MM`；写坏了就退回 fallback，别把整轮调度带崩。"""
    match = re.match(r"^\s*(\d{1,2}):(\d{2})\s*$", str(text or ""))
    if not match:
        return fallback
    hour, minute = int(match.group(1)), int(match.group(2))
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        return fallback
    return hour, minute


def evening_guard_args(args) -> list[str]:
    """把晚间避让的口径拼成 runner 命令行片段；默认是开的，关掉要显式写出来。"""
    cmd: list[str] = []
    if not bool(getattr(args, "evening_guard", True)):
        cmd.append("--no-evening-guard")
    if not bool(getattr(args, "evening_catchup", True)):
        cmd.append("--no-evening-catchup")
    for key, flag in EVENING_OPTION_FLAGS:
        value = getattr(args, key, None)
        if value not in (None, "", 0):
            cmd += [flag, str(value)]
    return cmd


def print_json(payload) -> None:
    print(json.dumps(payload, ensure_ascii=False, indent=2))


def read_json(path: Path, default=None):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return default


def write_json(path: Path, payload) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2, default=str), encoding="utf-8")


def sha256_file(path: Path) -> str:
    """文件内容的短哈希，拿不到文件时返回空串。"""
    digest = hashlib.sha256()
    try:
        with Path(path).open("rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
    except OSError:
        return ""
    return digest.hexdigest()


def fingerprint(payload) -> str:
    """把一段结构化证据压成短指纹；顺序固定，内容不变指纹就不变。"""
    text = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                      default=str)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def skill_fingerprint() -> str:
    """这套脚本当前版本的指纹：日志里留一份，事后能对上跑的是哪版逻辑。"""
    files = sorted((SKILL_DIR / "scripts").glob("*.py"))
    return fingerprint({f.name: sha256_file(f) for f in files})


def run_command(cmd: list[str], *, check: bool = False, cwd: Path | None = None,
                input_text: str | None = None, timeout: int | None = None) -> subprocess.CompletedProcess:
    try:
        result = subprocess.run(
            cmd,
            cwd=str(cwd) if cwd else None,
            input=input_text,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        # 挂住的命令要变成一个能判别的失败，不能让整批停在原地等
        result = subprocess.CompletedProcess(
            cmd, 124, "", f"命令超时（{timeout} 秒）: {' '.join(map(str, cmd))[:200]}")
    if check and result.returncode != 0:
        raise GsbError(
            f"命令失败({' '.join(cmd)}): {(result.stderr or result.stdout).strip()[:400]}"
        )
    return result


def parse_range(text: str) -> list[int]:
    numbers: list[int] = []
    for chunk in str(text).replace("~", "-").replace("，", ",").split(","):
        chunk = chunk.strip()
        if not chunk:
            continue
        if "-" in chunk:
            start, end = chunk.split("-", 1)
            numbers.extend(range(int(start), int(end) + 1))
        else:
            numbers.append(int(chunk))
    return sorted(dict.fromkeys(numbers))


# ---------------------------------------------------------------- 工作簿

def load_workbook_rows(parent: Path) -> list[dict]:
    import openpyxl

    path = Path(parent) / WORKBOOK_NAME
    if not path.exists():
        raise GsbError(f"找不到提示词工作簿: {path}")
    wb = openpyxl.load_workbook(path, read_only=True)
    ws = wb[WORKBOOK_SHEET] if WORKBOOK_SHEET in wb.sheetnames else wb.worksheets[0]
    rows = list(ws.iter_rows(values_only=True))
    if not rows:
        raise GsbError(f"{path} 是空的")
    header = [str(c).strip() if c is not None else "" for c in rows[0]]
    out = []
    for raw in rows[1:]:
        record = {header[i]: raw[i] for i in range(min(len(header), len(raw)))}
        if not record.get("子文件夹名称"):
            continue
        record["编号"] = int(record.get("编号") or 0)
        record["任务类型"] = str(record.get("任务类型") or "").strip()
        record["提示词"] = str(record.get("提示词") or "")
        record["子文件夹名称"] = str(record["子文件夹名称"]).strip()
        out.append(record)
    return out


def select_tasks(parent: Path, numbers: list[int] | None) -> list[dict]:
    rows = load_workbook_rows(parent)
    main = [r for r in rows if str(r.get("提示词类型") or "").strip() in ("", "主提示词")]
    if not numbers:
        return main
    by_number = {r["编号"]: r for r in main}
    chosen = []
    for number in numbers:
        if number not in by_number:
            raise GsbError(f"编号 {number} 不在 {WORKBOOK_NAME} 里")
        chosen.append(by_number[number])
    return chosen


def submitted_status(parent: Path) -> dict[str, str]:
    """结果表里已经写了提交状态的记录：这些编号冻结，不再重录、重写或重新取证。

    已提交的证据换了（重跑模型、重录屏、重写理由）就会和平台上那份对不上，
    所以冻结以后只允许保留原样；确实要改就先把表里的提交状态清掉。
    """
    import openpyxl

    path = Path(parent) / RESULT_NAME
    if not path.exists():
        return {}
    try:
        wb = openpyxl.load_workbook(path, read_only=True)
    except Exception:  # noqa: BLE001 - 结果表读不了就当没有冻结记录
        return {}
    ws = wb[RESULT_SHEET] if RESULT_SHEET in wb.sheetnames else wb.worksheets[0]
    rows = list(ws.iter_rows(values_only=True))
    if not rows:
        return {}
    header = [str(c).strip() if c is not None else "" for c in rows[0]]
    if "提交状态" not in header:
        return {}
    out: dict[str, str] = {}
    for raw in rows[1:]:
        record = dict(zip(header, raw))
        status = str(record.get("提交状态") or "").strip()
        folder = str(record.get("子文件夹名称") or "").strip()
        if status and folder:
            out[folder] = status
    return out


def is_frozen(parent: Path, folder: str) -> bool:
    return str(folder) in submitted_status(parent)


def discarded_folders(parent: Path) -> set[str]:
    """结果表里「数据状态」标了废弃的文件夹名。

    2026-10-02 甲方口径：**平台上被判废弃（不可返修 / DISCARDED / 已废弃）的记录是终态**。
    它已经进过平台、结论也回来了，不换题、不重新出提示词、不重跑模型、不重录屏——重跑
    一遍既改不了平台那份结论，还会把这条从「作废」拖成「反复生产」。flow / 看门狗 /
    批量守护据此把它算作已交付，不再因为它拉起跑题。

    这一列和 `提交状态` 分开看：`提交状态` 记的是平台上那一单的结论，`数据状态` 是本地
    对这条数据本身的处置（有效 / 废弃）。两边都要能独立判断，所以这里单独读一次表。
    反过来：**想重跑的记录不要先标废弃**（标完就成终态、不再算欠账），错过截止要重跑
    直接走 `gsb_flow.py rescue`，它自己会把这一行摘掉。
    """
    import openpyxl

    path = Path(parent) / RESULT_NAME
    if not path.exists():
        return set()
    try:
        wb = openpyxl.load_workbook(path, read_only=True)
    except Exception:  # noqa: BLE001 - 结果表读不了就当没有废弃记录
        return set()
    ws = wb[RESULT_SHEET] if RESULT_SHEET in wb.sheetnames else wb.worksheets[0]
    rows = list(ws.iter_rows(values_only=True))
    if not rows:
        return set()
    header = [str(c).strip() if c is not None else "" for c in rows[0]]
    if "数据状态" not in header:
        return set()
    out: set[str] = set()
    for raw in rows[1:]:
        record = dict(zip(header, raw))
        if "废弃" in str(record.get("数据状态") or ""):
            folder = str(record.get("子文件夹名称") or "").strip()
            if folder:
                out.add(folder)
    return out


def terminal_folders(parent: Path) -> set[str]:
    """已经交代完、不该再动的文件夹：建过单的（任何结论）+ 本地标了废弃的。"""
    return set(submitted_status(parent)) | discarded_folders(parent)


def project_group(parent: Path) -> str:
    """这批题来自哪个源项目：初始环境问题是项目级的，配额按这个分组算。

    清单里没写 source_project 就退回父目录名（当前用法是一父目录一项目）。
    """
    manifest = read_json(Path(parent) / REPO_MANIFEST, {}) or {}
    return str(manifest.get("source_project") or manifest.get("source") or Path(parent).name)


def is_skipped(task: dict) -> bool:
    return task.get("任务类型", "") in SKIP_TASK_TYPES


# ---------------------------------------------------------------- 目录

def load_manifest(parent: Path) -> dict:
    data = read_json(Path(parent) / REPO_MANIFEST)
    if not data:
        raise GsbError(f"找不到或读不了 {REPO_MANIFEST}: {Path(parent) / REPO_MANIFEST}")
    return data


def task_paths(parent: Path, folder: str) -> dict:
    base = Path(parent) / folder
    return {
        "task": base,
        "originA": base / "originA",
        "originB": base / "originB",
        "workspaceA": base / "workspaceA",
        "workspaceB": base / "workspaceB",
        "runs": base / "runs",
        "traces": base / "traces",
        "records": base / "records",
        "verify": base / "verify",
    }


def task_repo(manifest: dict, folder: str) -> dict:
    """取这个任务目录对应的仓库记录。"""
    return next((t for t in manifest.get("tasks", []) if t.get("folder") == folder), {})


def repo_full_name(manifest: dict, folder: str) -> str:
    """仓库的 owner/name，用于拼 commit permalink。"""
    entry = task_repo(manifest, folder)
    repo = str(entry.get("repo") or "").strip("/")
    if repo:
        return repo
    owner = str(manifest.get("owner") or "").strip("/")
    return f"{owner}/{folder}" if owner else folder


def commit_permalink(manifest: dict, folder: str, sha: str) -> str:
    return f"https://github.com/{repo_full_name(manifest, folder)}/commit/{sha}" if sha else ""


def side_dir(parent: Path, folder: str, side: str, kind: str) -> Path:
    return Path(parent) / folder / kind / side


def container_name(folder: str, side: str) -> str:
    return f"{folder}-{side}"


# ---------------------------------------------------------------- git

def git(repo: Path, *args: str, check: bool = True) -> str:
    result = run_command(["git", "-C", str(repo), *args])
    if check and result.returncode != 0:
        raise GsbError(f"git {' '.join(args)} 在 {repo} 失败: {(result.stderr or result.stdout).strip()[:300]}")
    return result.stdout.strip()


def git_head(repo: Path) -> str:
    return git(repo, "rev-parse", "HEAD")


def git_remote(repo: Path) -> str:
    return git(repo, "remote", "get-url", "origin", check=False)


def git_status(repo: Path) -> str:
    return git(repo, "status", "--porcelain")


def git_parent(sha: str, repo: Path) -> str:
    return git(repo, "rev-parse", f"{sha}^", check=False)


# ---------------------------------------------------------------- 工作区

def seed_workspace(origin: Path, workspace: Path, base_commit: str, repo_url: str) -> dict:
    """把 origin 铺到 workspace 并校验基线。"""
    if not origin.exists():
        raise GsbError(f"缺少 {origin}")
    workspace.mkdir(parents=True, exist_ok=True)
    result = run_command(["rsync", "-a", "--delete", "--exclude", ".DS_Store", f"{origin}/", f"{workspace}/"])
    if result.returncode != 0:
        raise GsbError(f"铺工作区失败: {(result.stderr or result.stdout).strip()[:300]}")
    head = git_head(workspace)
    if base_commit and head != base_commit:
        raise GsbError(f"{workspace} 的 HEAD {head} 不等于基准提交 {base_commit}")
    dirty = git_status(workspace)
    if dirty:
        raise GsbError(f"{workspace} 铺完不干净: {dirty.splitlines()[0]}")
    remote = git_remote(workspace)
    if repo_url and remote and normalize_remote(remote) != normalize_remote(repo_url):
        raise GsbError(f"{workspace} 的远端 {remote} 与任务仓库 {repo_url} 不一致")
    return {"workspace": str(workspace), "head": head, "remote": remote}


def normalize_remote(url: str) -> str:
    """比较远端地址前先归一：去尾部斜杠与 .git 后缀。

    不能用 rstrip('.git')：它按字符集剥离，会把以 g/i/t/. 结尾的仓库名截掉。
    """
    text = str(url or "").strip().rstrip("/")
    if text.endswith(".git"):
        text = text[:-4]
    return text.rstrip("/").lower()


def reset_workspace(origin: Path, workspace: Path, base_commit: str) -> dict:
    return seed_workspace(origin, workspace, base_commit, "")


# ---------------------------------------------------------------- 容器

def docker_binary() -> str:
    return os.environ.get("GSB_DOCKER_BIN", "docker")


def docker_ready() -> tuple[bool, str]:
    # docker info 在 Desktop paused 时会一直挂着，必须给上限
    result = run_command([docker_binary(), "info", "--format", "{{.ServerVersion}}"], timeout=20)
    version = result.stdout.strip()
    if result.returncode == 0 and version:
        return True, version
    text = (result.stderr or result.stdout).strip().splitlines()
    return False, text[-1] if text else "docker 不可用（Desktop 可能处于 paused 状态）"


def container_exists(name: str) -> bool:
    result = run_command([docker_binary(), "ps", "-a", "--filter", f"name=^/{name}$",
                          "--format", "{{.Names}}"], timeout=30)
    return name in result.stdout.split()


def container_running(name: str) -> bool:
    result = run_command([docker_binary(), "ps", "--filter", f"name=^/{name}$",
                          "--format", "{{.Names}}"], timeout=30)
    return name in result.stdout.split()


def ensure_container(name: str, workspace: Path, key_file: Path, image: str,
                     *, model: str = "") -> dict:
    """创建一次性跑题容器；同名旧容器一律先销毁，绝不复用。

    模型可能通过 Bash 留下 node、vite、数据库服务或其它后台进程。只杀 claude 再复用
    容器会让这些旧进程继续持有上一轮的内存代码，下一轮可经端口探测拿到旧实现，形成
    跨 attempt 的答案泄漏。所以每次启动都从容器边界重新开始。
    """
    previous = remove_container(name)
    command = [
        docker_binary(), "run", "-d",
        "--name", name,
        "--init",
        "--restart=no",
        "--cap-drop", "ALL",
        "--security-opt", "no-new-privileges",
        "--env-file", str(key_file),
        "--mount", f"type=bind,src={workspace},dst=/workspace",
    ]
    if model:
        for key in MODEL_ENV_KEYS:
            command.extend(["--env", f"{key}={model}"])
    command.extend(["--entrypoint", "bash", image, "-lc", KEEPALIVE])
    # 首次要拉镜像，给足时间但要有上限
    result = run_command(command, timeout=900)
    if result.returncode != 0:
        raise GsbError(f"容器 {name} 启动失败: {(result.stderr or result.stdout).strip()[:300]}")
    return {
        "action": "recreated" if previous.get("removed") else "created",
        "previous": previous,
        "image": image,
    }


def container_image_id(container: str) -> str:
    """容器实际是用哪个镜像 ID 起的（不是 tag）。"""
    result = run_command([docker_binary(), "inspect", container, "--format", "{{.Image}}"], timeout=60)
    return result.stdout.strip() if result.returncode == 0 else ""


def container_model_name(container: str) -> str:
    """读取容器里真正生效的主模型名。"""
    result = run_command([
        docker_binary(), "exec", container, "printenv", "ANTHROPIC_MODEL",
    ], timeout=30)
    return result.stdout.strip() if result.returncode == 0 else ""


def side_model_name(parent: Path, folder: str, side: str) -> str:
    """读取这一侧保存的实际模型；老记录没有该字段时按历史模型回退。"""
    state = read_json(side_dir(parent, folder, side, "runs") / "state.json", {}) or {}
    model = str(state.get("model") or "").strip()
    if model:
        return model
    if state:
        return LEGACY_MODEL_NAME
    return SIDE_MODEL_NAMES.get(side, "")


# 跑题容器现在每轮强制重建；下面仍保留一次起跑前清理作为双保险，防止外部脚本
# 或异常路径意外复用同容器。旧实现按侧复用时会留下：
# /home/node/.claude/projects/-workspace/ 下是上一轮的会话轨迹与 tool-results，
# /tmp 下是模型自己写的临时脚本。下一轮虽然是全新会话（claude -p，没有
# --resume/--continue，并且用 --settings 关了 autoMemory），但模型手里有 Bash 与 Read，
# 主动翻这些文件就能读到上一轮的思路与做法，属于必须堵掉的"先验知识"通道。
#
# 只清这几个运行期目录里的内容；不删目录本身，也不碰 /home/node/.claude.json
# 与 .claude 下的配置——harness 的 onboarding 状态与 /workspace 信任标记在那里，
# 删了会让每次起跑都退回未初始化状态。
CONTAINER_RUN_ARTIFACT_DIRS = (
    "/home/node/.claude/projects",
    "/home/node/.claude/shell-snapshots",
    "/home/node/.claude/todos",
    "/tmp",
)


def clear_container_run_artifacts(container: str) -> dict:
    """起跑前清掉可能的运行现场；一次性容器上通常是空操作。

    残留不为空时（例如 /tmp 下有别的用户拥有、当前用户删不掉的目录）只告警不拦这一轮：
    起跑前拦下等于把整批钉住，而残留本身只是风险面，不是必然被读到。
    """
    if not container_exists(container):
        return {"container": container, "cleared": False, "detail": "容器不存在"}
    removes = " ; ".join(
        f"{{ rm -rf {shlex.quote(path)}/* ; }} 2>/dev/null || true"
        for path in CONTAINER_RUN_ARTIFACT_DIRS
    )
    probe = " ; ".join(
        f"echo LEFTOVER:{path}:$(ls -A {shlex.quote(path)} 2>/dev/null | wc -l | tr -d ' ')"
        for path in CONTAINER_RUN_ARTIFACT_DIRS
    )
    result = run_command(
        [docker_binary(), "exec", container, "bash", "-lc", f"{removes} ; {probe}"],
        timeout=120,
    )
    leftover: list[str] = []
    for line in (result.stdout or "").splitlines():
        if not line.startswith("LEFTOVER:"):
            continue
        _, path, count = line.split(":", 2)
        if count.strip() not in ("", "0"):
            leftover.append(f"{path}（剩 {count.strip()} 项）")
    return {
        "container": container,
        "cleared": result.returncode == 0,
        "leftover": leftover,
        "detail": (result.stderr or result.stdout or "").strip()[:200],
    }


def stale_container_image(name: str, image: str) -> bool:
    """同名容器跑的是不是另一个镜像。读不到任何一边的 ID 时不拦（照常复用）。"""
    current = container_image_id(name)
    wanted = image_fingerprint(image).get("id", "")
    return bool(current and wanted and current != wanted)


def remove_container(name: str) -> dict:
    """强制移除同名容器；不存在也返回明确结果，便于记录每轮隔离动作。"""
    if not container_exists(name):
        return {"container": name, "removed": False, "action": "absent"}
    result = run_command([docker_binary(), "rm", "-f", name], timeout=120)
    if result.returncode != 0:
        raise GsbError(
            f"移除旧容器 {name} 失败: {(result.stderr or result.stdout).strip()[:300]}")
    if container_exists(name):
        raise GsbError(f"旧容器 {name} 删除后仍然存在")
    return {"container": name, "removed": True, "action": "removed"}


def image_fingerprint(image: str) -> dict:
    """这一版跑题镜像的身份：tag、本地镜像 ID、仓库摘要。

    2026-09-19 换镜像时确认 `adminfather/benzhi-claude-code2:20260919` 是多架构镜像
    （linux/amd64 与 linux/arm64 共用同一个 tag），所以光比 tag 不够：同一 tag 在不同
    机器上解析出来的层摘要可能不同，把 ID 与摘要一起记下来才能在换机器、换标签、
    批中改镜像时看出 A / B 用的还是不是同一版 harness。
    """
    result = run_command([docker_binary(), "image", "inspect", image], timeout=60)
    if result.returncode != 0 or not result.stdout.strip():
        return {"image": image, "id": "", "digest": ""}
    try:
        items = json.loads(result.stdout)
        item = items[0] if isinstance(items, list) and items else {}
    except Exception:  # noqa: BLE001 - inspect 输出读不了就当没指纹，不拦流程
        return {"image": image, "id": "", "digest": ""}
    digests = item.get("RepoDigests") or []
    return {"image": image, "id": str(item.get("Id") or ""),
            "digest": str(digests[0]) if digests else ""}


def container_claude_version(container: str) -> str:
    """容器里这一版 claude 的版本号，用来核对两侧同 Harness。"""
    result = run_command([docker_binary(), "exec", container, "claude", "--version"], timeout=60)
    if result.returncode != 0:
        return ""
    return (result.stdout or "").strip().splitlines()[0] if result.stdout else ""


def harness_fingerprint(container: str, image: str) -> dict:
    """一次跑题用的 harness 指纹：镜像 tag + 镜像 ID + 仓库摘要 + 容器里的 claude 版本。

    镜像 ID 取**容器实际用的那一个**，不是 tag 解析出来的那一个：同名容器被复用、
    或者 tag 被重新推送过时，两者会不一样，这时记下来的必须是真在跑的那版。
    """
    fingerprint = image_fingerprint(image)
    return {"image": image, "image_id": container_image_id(container) or fingerprint.get("id", ""),
            "image_digest": fingerprint.get("digest", ""),
            "claude_version": container_claude_version(container)}


def harness_mismatch(left: dict, right: dict) -> str:
    """两份 harness 指纹是不是同一版。只比有值的字段，老记录缺字段不拦。"""
    for key, label in (("image", "镜像"), ("image_digest", "镜像摘要"),
                       ("image_id", "镜像 ID"), ("claude_version", "claude 版本")):
        left_value = str((left or {}).get(key) or "").strip()
        right_value = str((right or {}).get(key) or "").strip()
        if left_value and right_value and left_value != right_value:
            return f"{label}不一致：{left_value} vs {right_value}"
    return ""


def side_claude_pids(container: str) -> list[int]:
    """容器里还在跑的 claude 进程号。"""
    result = run_command([docker_binary(), "exec", container, "pgrep", "-x", "claude"], timeout=30)
    return [int(x) for x in result.stdout.split() if x.strip().isdigit()]


def kill_side_claude(container: str, *, timeout: float = 10.0) -> dict:
    """停掉容器里残留的 claude。

    一轮超时或中断后 claude 不会自己退出，它会继续改工作区，还会往共享的
    round-1.exitcode 写退出码，让下一轮误判成已经跑完。所以每轮开跑前与超时后
    都要显式清一次。
    """
    if not container_running(container):
        return {"container": container, "killed": [], "note": "容器没在跑"}
    pids = side_claude_pids(container)
    if not pids:
        return {"container": container, "killed": []}
    run_command([docker_binary(), "exec", container, "pkill", "-TERM", "-x", "claude"], timeout=30)
    deadline = time.time() + timeout
    while time.time() < deadline and side_claude_pids(container):
        time.sleep(0.5)
    leftover = side_claude_pids(container)
    if leftover:
        run_command([docker_binary(), "exec", container, "pkill", "-KILL", "-x", "claude"], timeout=30)
        time.sleep(1)
    return {"container": container, "killed": pids, "forced": leftover}


# ---------------------------------------------------------------- 其它

def require_key_file(path_text: str | None) -> Path:
    path = Path(path_text or DEFAULT_KEY_FILE).expanduser()
    if not path.exists():
        raise GsbError(f"缺少网关 key 文件: {path}（内容形如 ANTHROPIC_AUTH_TOKEN=...，权限 600）")
    if "ANTHROPIC_AUTH_TOKEN" not in path.read_text(encoding="utf-8"):
        raise GsbError(f"{path} 里没有 ANTHROPIC_AUTH_TOKEN")
    return path


# ---------------------------------------------------------------- 单实例锁

def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        # 进程在，只是没权限给它发信号（例如 pid 1 或别的用户的进程）
        return True
    except OSError:
        return False
    return True


def pid_alive(pid: int) -> bool:
    """给别的模块用的活进程判断（整机槽位回收要用）。"""
    return _pid_alive(pid)


def acquire_lock(path: Path, *, label: str = "") -> dict:
    """单实例锁：同一台机器上同一件独占资源的活只能有一个进程在干。

    2026-09-19 实测：两个 recorder 同时在跑会抢服务、构建缓存与浏览器资源，
    两边都变慢；窗口模式还会抢屏幕和终端窗口。录屏与批量守护这类独占资源要上锁。
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    existing = read_json(path, {}) or {}
    pid = int(existing.get("pid") or 0)
    if pid and pid != os.getpid() and _pid_alive(pid):
        return {"ok": False, "pid": pid, "label": existing.get("label", ""),
                "started_at": existing.get("started_at", ""), "path": str(path)}
    write_json(path, {"pid": os.getpid(), "label": label, "started_at": now_iso()})
    return {"ok": True, "pid": os.getpid(), "path": str(path), "took_over": bool(pid)}


def release_lock(path: Path) -> None:
    """释放自己拿的锁；不是自己拿的不动，免得把别人的锁删了。"""
    path = Path(path)
    data = read_json(path, {}) or {}
    if int(data.get("pid") or 0) not in (0, os.getpid()):
        return
    try:
        path.unlink()
    except OSError:
        pass


# 2026-09-19 起网关换到 llm2。镜像里写的是同一套环境变量，`gateway_base_url()` 优先读镜像；
# 这个默认值只在镜像还没拉下来、inspect 不到 env 时兜底。
DEFAULT_GATEWAY_URL = "https://llm2.jzxhnh.com"

# 2026-09-29 定稿：网关那侧模型（同一把 key、同一个并发上限）只用于跑 A/B 提示词。
# 理由与完整性描述由跑 skill 的作者模型手写，逐句复核/覆盖度/独立复核走规则模式或人工确认，
# 不许再借这把 key 调模型——那既抢跑题的并发额度，也让辅助判定和业务模型互相限流。
AUX_MODEL_ENABLED = False


def read_key_file(path: Path) -> str:
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        if line.strip().startswith("ANTHROPIC_AUTH_TOKEN="):
            return line.split("=", 1)[1].strip()
    return ""


def gateway_base_url(image: str) -> str:
    """网关地址写在镜像的环境变量里，这里读出来用，读不到就退回默认值。"""
    import json as _json

    result = run_command([docker_binary(), "image", "inspect", image, "--format", "{{json .Config.Env}}"])
    if result.returncode == 0 and result.stdout.strip():
        try:
            for item in _json.loads(result.stdout.strip()):
                if str(item).startswith("ANTHROPIC_BASE_URL="):
                    return str(item).split("=", 1)[1].strip().rstrip("/")
        except Exception:
            pass
    return DEFAULT_GATEWAY_URL


# ------------------------------------------------- 整机共享的网关额度状态
#
# 同一把 key 打同一个网关，额度是**整台机器共享**的：并发档位与槽位占位都必须放到
# 一个共享目录里，按项目各存一份等于没存——2026-09-21 实测，cc-01685 的
# gateway-pressure.json 记了 18 次限流、cc-01709 记了 11 次，两个文件互不知情，
# 各自都能爬回满速，把共享账号的 TPM 打满。

def runtime_home() -> Path:
    """整机共享状态目录；测试用 CC_GSB_RUNTIME_HOME 指到临时目录。"""
    override = os.environ.get(RUNTIME_HOME_ENV)
    raw = override if override else DEFAULT_RUNTIME_HOME
    return Path(raw).expanduser()


@lru_cache(maxsize=8)
def _gateway_identity_cached(image: str, key_file: str) -> str:
    try:
        host = gateway_base_url(image)
    except Exception:
        host = DEFAULT_GATEWAY_URL
    host = (host.split("://")[-1].split("/")[0] or "gateway").lower()
    host = re.sub(r"[^a-z0-9.-]+", "-", host).strip("-") or "gateway"
    # key 文件路径进哈希：不同账号用不同的 key 文件，档位就该各算各的
    digest = hashlib.sha1(key_file.encode("utf-8")).hexdigest()[:8]
    return f"{host}-{digest}"


def gateway_identity(image: str | None = None, key_file: str | Path | None = None) -> str:
    """同一份额度（同一个网关 + 同一个 key 文件）的稳定短名。"""
    key_path = str(Path(key_file or DEFAULT_KEY_FILE).expanduser())
    return _gateway_identity_cached(image or DEFAULT_IMAGE, key_path)


def shared_pressure_path(image: str | None = None, key_file: str | Path | None = None) -> Path:
    """整机共享的并发档位文件。"""
    return runtime_home() / f"gateway-pressure-{gateway_identity(image, key_file)}.json"


def shared_slots_dir(image: str | None = None, key_file: str | Path | None = None) -> Path:
    """整机共享的模型并发槽位目录。"""
    return runtime_home() / f"slots-{gateway_identity(image, key_file)}"


def machine_parallel_path() -> Path:
    """整机并发额度的政策文件。

    和档位快照分开存：档位快照（level / throttle_hits）是"现在压到几档"的瞬时状态，
    每个进程都会重写；政策是"这台机器一共许跑几路"的整机口径，不能被某个持有旧内存值
    的进程在降档时顺手写回去（2026-09-21 实测踩到：把整机基准改成 4 之后，
    还在跑的进程下一次降档又把它写成 5）。
    """
    return runtime_home() / "machine-parallel.json"


def read_machine_parallel() -> int | None:
    """读整机并发政策；没设过返回 None。"""
    data = read_json(machine_parallel_path(), {}) or {}
    try:
        value = int(data.get("parallel") or 0)
    except (TypeError, ValueError):
        return None
    return value if value > 0 else None


def write_machine_parallel(parallel: int, *, note: str = "") -> Path:
    """写整机并发政策（`--machine-parallel` 落到这里，跨批次、跨项目生效）。"""
    path = machine_parallel_path()
    write_json(path, {"parallel": max(1, int(parallel)), "note": note,
                      "updated_at": now_iso()})
    return path


def check_gateway(key_file: Path, image: str, *, timeout: int = 40,
                  max_tokens: int = 1, prompt: str = "ping",
                  model: str = LEGACY_MODEL_NAME) -> dict:
    """开跑前探活一次，把 key 失效 / 网关不可达挡在起容器之前。

    2026-09-17 实测：key 被服务端删掉后，claude 会一直重试到把整轮烧完，
    事后才发现是 401；网关 TLS 被重置时同理。所以先花一次 1 token 的调用问一句。

    `max_tokens` / `prompt` 是给"暂停期间探活"用的：账号 TPM 打满时，1 token 的
    探针照样 200，而真实请求持续 504（2026-09-21 实测）。要判"网关真的能干活了"
    就得发一次真实生成，不能只 ping 一下。
    """
    import urllib.error
    import urllib.request

    token = read_key_file(key_file)
    if not token:
        return {"ok": False, "reason": "key 文件里没有 ANTHROPIC_AUTH_TOKEN", "key_file": str(key_file)}
    url = f"{gateway_base_url(image)}/v1/messages"
    payload = json.dumps({"model": model, "max_tokens": max(1, int(max_tokens)),
                          "messages": [{"role": "user", "content": prompt}]}).encode("utf-8")
    request = urllib.request.Request(url, data=payload, method="POST", headers={
        "x-api-key": token,
        "anthropic-version": "2023-06-01",
        "content-type": "application/json",
    })
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return {"ok": True, "status": response.status, "url": url,
                    "max_tokens": max(1, int(max_tokens))}
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", "replace")[:300]
        if exc.code == 429 or looks_like_throttle(body):
            # 限流不是故障：调用方要降并发 + 退避，别判成"网关挂了"整批暂停
            return {"ok": False, "status": exc.code, "rate_limited": True,
                    "reason": "网关限流", "detail": body, "url": url,
                    "limit": _rate_limit_from_body(body)}
        reason = "key 失效" if exc.code in (401, 403) else "网关返回错误"
        return {"ok": False, "status": exc.code, "reason": reason, "detail": body, "url": url}
    except Exception as exc:  # noqa: BLE001 - 网络层什么都可能抛
        return {"ok": False, "reason": "网关不可达", "detail": f"{type(exc).__name__}: {exc}"[:200],
                "url": url}


def rate_limit_from_text(text: str) -> int | None:
    """从限流报文里抠出并发上限（litellm 写的是 Current limit: 10）。"""
    match = re.search(r"current limit:\s*(\d+)", str(text or ""), re.IGNORECASE)
    return int(match.group(1)) if match else None


_rate_limit_from_body = rate_limit_from_text


def call_model(prompt: str, *, key_file: Path | str | None = None, model: str = "auto_model/urm",
               max_tokens: int = 2000, timeout: int = 180) -> dict:
    """问一次网关里的模型；**默认关闭**，只留给排查用。

    网关那侧模型只用于跑 A/B 提示词：同一把 key 的并发额度是给跑题用的，
    辅助判定（写理由、逐句复核、覆盖度、独立复核）一律由跑 skill 的作者模型
    手写 + 规则闸门完成，不许再占跑题的额度。真要临时排查，把
    `AUX_MODEL_ENABLED` 改回 True 再调用；调用方一律按 ok=False 退回规则模式，
    不抛异常、不重试。
    """
    import urllib.error
    import urllib.request

    if not AUX_MODEL_ENABLED:
        return {"ok": False,
                "reason": "网关模型只用于跑题（A/B 提示词），辅助判定已停用",
                "detail": "理由与完整性由作者手写，闸门走规则模式"}

    path = Path(key_file).expanduser() if key_file else Path(DEFAULT_KEY_FILE).expanduser()
    if not path.exists():
        return {"ok": False, "reason": f"没有网关 key 文件 {path}"}
    token = read_key_file(path)
    if not token:
        return {"ok": False, "reason": f"{path} 里没有 ANTHROPIC_AUTH_TOKEN"}
    base = os.environ.get("GSB_GATEWAY_URL", DEFAULT_GATEWAY_URL).rstrip("/")
    payload = json.dumps({
        "model": model,
        "max_tokens": max_tokens,
        "messages": [{"role": "user", "content": prompt}],
    }).encode("utf-8")
    request = urllib.request.Request(f"{base}/v1/messages", data=payload, method="POST", headers={
        "x-api-key": token,
        "anthropic-version": "2023-06-01",
        "content-type": "application/json",
    })
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            body = json.loads(response.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as exc:
        return {"ok": False, "status": exc.code, "reason": "网关返回错误",
                "detail": exc.read().decode("utf-8", "replace")[:300]}
    except Exception as exc:  # noqa: BLE001 - 网络层什么都可能抛
        return {"ok": False, "reason": "网关不可达",
                "detail": f"{type(exc).__name__}: {exc}"[:200]}
    if not isinstance(body, dict):
        return {"ok": False, "reason": "网关返回的不是 JSON 对象"}
    texts = [str(item.get("text", "")) for item in body.get("content") or []
             if isinstance(item, dict)]
    return {"ok": True, "text": "".join(texts).strip(), "model": body.get("model", model)}


def ffmpeg_path() -> str:
    env = os.environ.get("GSB_FFMPEG")
    if env and Path(env).exists():
        return env
    found = shutil.which("ffmpeg")
    if found:
        return found
    try:
        import imageio_ffmpeg

        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception as exc:  # pragma: no cover - 环境相关
        raise GsbError(f"找不到 ffmpeg，也没装 imageio-ffmpeg: {exc}")


def die(message: str, code: int = 2) -> None:
    print(f"错误: {message}", file=sys.stderr)
    raise SystemExit(code)


def prompt_for_side(task: dict) -> str:
    text = str(task.get("提示词") or "")
    if not text.strip():
        raise GsbError(f"{task.get('子文件夹名称')} 的提示词是空的")
    return text
