#!/usr/bin/env python3
"""跑 A / B 两侧：铺工作区、起容器、跑首轮、收轨迹、提交推送。

子命令：
  status   看现状（跑过没有、跳过没有、缺什么）；--watch 实时刷新
  seed     铺工作区并校验基线
  run      滚动窗口跑题：一轮一提交，失败侧排队尾，全局同时跑的容器不超过 --parallel
  collect  收轨迹、校验、提交到本地（推送等对侧一起落地）
  pipeline 跑题 + 收轨迹 + 提交 + 两侧都落地后一起推 + 录屏 + 事实卡
  resume   把 deferred / failed / no_changes 的侧重新排一遍
  push     显式放行：对侧已经废掉时，把 ready 的那一侧单独推上去
  cleanup  收掉容器
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import threading
import time
import uuid
from collections import deque
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from datetime import datetime
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import gsb_common as C  # noqa: E402


# 默认预算：一轮跑不完就重排队，别让一条卡住占着槽位不放。
#
# 2026-09-19 用 cc-02051 的 51 次成功轮复算过时长分布：中位 33.7 分钟，
# 超过 25 分钟的 41/51（80%），超过 45 分钟的 15/51（29%）。
# 也就是说"重试轮只给 25 分钟"等于让绝大多数重试注定再失败一次，
# 而重跑一轮的成本（中位 34 分钟）比多占 15 分钟槽位贵得多。
# 真正的"卡住"归 `--stall-minutes`（8 分钟没事件 / 16 分钟只有 thinking）管，
# 硬超时只兜底"一直在动但永远做不完"的病态轮，所以两轮给同样的额度。
DEFAULT_FIRST_TIMEOUT = 60 * 60          # 每侧每轮硬上限
DEFAULT_RETRY_TIMEOUT = 60 * 60          # 重试轮同样额度：轮次不说明还剩多少活
DEFAULT_STALL_MINUTES = 8                # 这么久没有干活事件就判卡住
DEFAULT_RETRY_BUDGET = 15                # 连续这么多次 api_retry 都没有落地动作才判网关不可用
DEFAULT_SIDE_BUDGET_MINUTES = 75         # 单侧累计墙钟预算；成功侧 P90 约 46 分钟
DEFAULT_BATCH_BUDGET_MINUTES = 420       # 整批墙钟预算，给 30 多条数据留 7 小时
INFRA_PAUSE_MAX_SECONDS = 10 * 60        # 网关不可达时最多冻这么久，别把整批按小时冻住
INFRA_PROBE_SECONDS = 45                 # 等待期间的探活间隔
INFRA_PROBE_OK_STREAK = 2                # 连续探活通过这么多次才认为网关真的回来了
PROBE_TOKENS = 48                        # 暂停探活发一次真实生成；1 token 探针测不出 TPM/长请求超时
SLOT_LEASE_TTL_SECONDS = 12 * 3600       # 整机槽位文件的兜底回收时间（防 PID 复用永久漏槽）
MAX_INFRA_ROUNDS = 3                     # 同一侧反复撞基础设施故障就转 deferred
MAX_INFRA_PAUSES = 12                    # 整批暂停到这里为止，之后只按侧重排，不再整批冻住
HEARTBEAT_SECONDS = 30                   # 心跳落盘间隔
PAUSE_POLL_SECONDS = 5                   # 暂停期间的轮询间隔
MAX_SAME_FAILURE = 2                     # 同类失败连续这么多次就熔断这一侧
MAX_PUSH_RETRIES = 4                     # 推送反复失败就停手，别无限重推
MAX_THROTTLE_ROUNDS = 8                  # 限流连续重排这么多轮才 defer，不占模型尝试次数
# 2026-09-21 实测：网关 5xx 常在判失败之后才刷进流里（cc-01709 有 10 次尝试被判成
# model|stalled，可归档流尾部 40KB 里明明有 "error_status":504，最后一次只在文件尾
# 前 123 字节）。连撞两次同类失败就熔断这一侧，所以杀完残留要等它落盘再判一次。
RECLASSIFY_SETTLE_SECONDS = 8
RECLASSIFY_VERDICTS = ("stalled", "timeout", "gateway_degraded")
# 撞满一轮上限时如果还在出进展，给一次宽限再等，别整侧重跑（本批 14 次 timeout
# 的平均值正好 3600 秒，都是"还在干活被到点掐掉"）。
TIMEOUT_GRACE_SECONDS = 900
TIMEOUT_GRACE_IDLE = 180
REQUEUE_JITTER_SECONDS = (5, 20)         # 重排同一侧前的抖动，避免整批同一秒再撞网关

# 晚间收尾避让（平台提交时效 G15）。
#
# 一条数据什么时候"产出"，由两侧轨迹里最后一次带时间戳的执行记录决定（取较晚的那个），
# 产出在 20:00 之前当天 20:00 前必须提交，20:00 及以后顺延到次日 14:00；超时直接废弃。
# 也就是说：两侧都在 18:45~20:00 之间收尾的记录，只剩十几分钟到一小时要跑完录屏、
# 事实卡、理由、完整性、落表、建单——手写稿根本来不及，等于白跑一整对。
#
# 但只要**一侧**跨过 20:00，整条就落到次日 14:00（截止取较晚的那个）。所以避让不是
# 停跑：把这一对里较晚起跑的那一侧压到 20:00 之后再起，另一侧照跑，产能不掉，
# 危险窗口自然消失。
#
#   预计收尾早于 CUTOFF - MARGIN  → 照常起跑（当天 20:00 截止，但留得下处理时间）
#   预计收尾落在危险窗口里        → 压住这一侧，等到 CUTOFF 之后再起
#
# 2026-10-01 实测：单侧中位 29 分钟（15~67 分钟），所以默认按 30 分钟估；
# 留 75 分钟处理余量（录屏+事实卡+写稿+建单，实测链路 5~13 分钟，写稿是瓶颈）。
EVENING_CUTOFF = C.EVENING_CUTOFF        # 口径与默认值统一放在 gsb_common
EVENING_MARGIN_MINUTES = C.EVENING_MARGIN_MINUTES
EVENING_ESTIMATE_MINUTES = C.EVENING_ESTIMATE_MINUTES
EVENING_HOLD_SIDE = C.EVENING_HOLD_SIDE
THROTTLE_COOLDOWN_SECONDS = 180          # 限流后多久才允许把并发放回去
PRESSURE_STEPS = (1.0, 0.67, 0.5, 0.34)  # 并发档位：满速 → 降一档 → 再降 → 最低
PUSH_WORKERS = 4                         # 线程池里留给收轨迹/推送的额外工人数

# 协作式排空：放这个文件后，调度器不再起新的模型轮，已经起跑的侧照常跑完并走完
# 录屏/事实卡，然后这一轮自然退出。用于「规则改了但不想杀掉在跑的侧」的交接：
# 跑完这一轮，下一轮（flow 的下一次生产 / 手动 resume）自然用新代码和新口径。
DRAIN_FILE_NAME = "runner.drain"
# 2026-09-30 起：升档不再只看「连续 6 个侧」，改成「稳定窗口里攒够几个侧」。
# 依据：一个侧要 20–60 分钟，6 连成功在 base=1 时等于 2–6 小时才走一步，四级爬满
# 要 10–24 小时；而近 20 小时实测里最大的一块失败是网关自己的 5xx（+14 次，比
# 我们自己撞并发的 max_parallel_requests +8 次还多），一次 5xx 就把连续计数清零，
# 等于让网关的抖动决定我们永远停在低档。现在：5xx 照旧降档但不清稳定窗口，
# 只有并发类限流才清；稳定够久且攒够 AUTO_RAMP_SUCCESSES 个侧就升一档。
#
# 2026-09-30 二次调整，取自 wx10005 的实测时间线：18:06 从断连恢复后 base=1，
# 一直等到 19:32 才有「第二个侧跑完」凑够升档条件，中间 86 分钟只用 1 路在跑；
# 20:47 一次 5xx 又把刚升上去的 2 打回 1。问题在于升档的证据源只有「侧跑完」——
# 网关已经好了，调度器却在等一个几十分钟的任务落地。现在补两条主动通道：
#   * 健康探针：降档期每 5 分钟发一次真实生成（几十 token），连续通过就 +1 档；
#   * 冲顶试探：降档满 20 分钟直接冲回满速，跑 5 分钟观察窗，用真实流量判断满档
#     能不能站住；窗内撞限流就退回试探前的档位，这一刀不叠加进生产降档。
# 同时给降档加去重窗与软下限：一波抖动只扣一档，5xx / unknown 这类不能证明是我们
# 并发打高的证据最多降到 AUTO_SOFT_FLOOR，不再一路压到 1。
AUTO_RAMP_SUCCESSES = 1                  # 稳定窗口内至少成功几个侧才尝试升一档
AUTO_RAMP_COOLDOWN_SECONDS = 300         # 升档后至少稳定这么久才允许继续升
AUTO_RAMP_STABLE_SECONDS = 300           # 距上次「并发类限流」至少安静这么久才允许升档
# 2026-09-30 二次实测（wx10005 60 轮尝试）：并发 3 / 4 / 5 的成功率分别是 57% / 53% / 55%，
# 每小时重试 17.6 / 17.0 / 21.5——降并发既没提高成功率、也没减轻网关压力，只是少跑一路。
# 所以软下限抬到 3：5xx / unknown 只把并发压到 3，不再停到 1~2 路慢慢爬。
AUTO_SOFT_FLOOR = 3                      # 5xx / unknown / infra 这类非并发证据的最低档
DOWNGRADE_DEDUP_SECONDS = 120            # 同一波抖动里最多扣一档，避免一次连掉几级
HEALTH_PROBE_SECONDS = 300               # 降档期每 5 分钟发一次真实生成健康探针
HEALTH_PROBE_OK_STREAK = 3               # 探针连续通过这么多次才允许 +1
SPIKE_INTERVAL_SECONDS = 20 * 60         # 降档满这么久就冲一次满档试探
SPIKE_FAIL_BACKOFF_SECONDS = 40 * 60     # 试探失败后隔这么久再试
SPIKE_WATCH_SECONDS = 5 * 60             # 冲顶后的观察窗：窗内没再撞限流就算站住
# 只有我们自己撞出来的限流（账号级并发 / rate limit / TPM）才清空稳定窗口；
# 网关自己吐的 5xx 不属于这一类，降档但不清零。
CONCURRENCY_THROTTLE_MARKERS = (
    "max_parallel_requests", "rate_limit", "ratelimit",
    "tokens_per_minute", "tpm", "probe_limited",
)
AUTO_PARALLEL_CEILING = 5                # 单 Key 稳定档最多 5，保留 1 路防抖
# 账号级 max_parallel_requests=6；整机留 1 路余量后按 5 收口。
# 2026-09-30 起两侧都用 auto_model/urm，原按模型差异定的 A=2/B=3 不再成立：
# 分侧上限直接放到整机上限，实际并发由整机 5 与账号级额度统一收口。
DEFAULT_PARALLEL = C.DEFAULT_PARALLEL
GATEWAY_CONCURRENCY_CEILING = 5
SIDE_PARALLEL_CEILINGS = {"A": GATEWAY_CONCURRENCY_CEILING,
                          "B": GATEWAY_CONCURRENCY_CEILING}
# 2026-09-30 起两侧跑的是同一个模型，模型组限流（TPM / rate limit / 网关 5xx）对
# 两侧是同一个原因。再按侧降档只会把撞上的那一侧压死、另一侧占满额度（实测把 B
# 压到 1 路、A 还是 5 路，B 几十条一直排不上）。模型一致时所有限流都按整机降档。
SIDES_SHARE_MODEL = len(set(C.SIDE_MODEL_NAMES.values())) == 1
GLOBAL_THROTTLE_SOURCE_MARKERS = (
    "max_parallel_requests", "5xx_error_status", "502", "503", "504",
    "probe_", "infra|",
)
# 网关若返回限流或 5xx，调度器按 PRESSURE_STEPS 自动降档并重排，不把整批冻住。
# 最近有重试/限流信号时，不判真实 stalled。2026-09-30 实测把它从 180 秒抬到 900 秒：
# wx10005 有 15 轮被判「卡住」掐掉，全部处于网关重试中（retries 4~27），被杀那一刻的
# last_retry_age 恰好是 180.1 / 180.2 秒——就是保护窗比重试间隔短一点点，把它判死了。
# 13 个被掐的侧里有 7 个下次重跑就成功，等于每次白扔 17~39 分钟。
GATEWAY_SIGNAL_GRACE_SECONDS = 900
# 退避拉长时保护窗跟着长，但封顶 1 小时（单轮 timeout 本来就是 60 分钟，兜得住）。
GATEWAY_SIGNAL_GRACE_MAX_SECONDS = 3600
GATEWAY_WAIT_MAX_SECONDS = 30 * 60       # 单次限流等待上限，保持进程现场不从头重跑
GATEWAY_WAIT_TOTAL_MAX_SECONDS = 45 * 60 # 单次尝试累计等待上限，避免反复恢复卡死
GATEWAY_WAIT_POLL_SECONDS = 30

# 网关自己吐的 5xx 与 429 是同一类现场：这份额度现在不够用。
#
# 2026-09-21 实测教训：cc-01709 一轮里 297 次 504 / 276 次 429，其中"只有 5xx 没有 429"
# 的 24 次失败（14.1 小时，占全部尝试耗时的 40%）走的是 infra 分支——暂停开新轮 + 探活，
# 全程一次都不降并发，探活一过又满速排队，于是接着撞。根因是共享账号 TPM 打满：
# 短探针 200、长请求 504，同一个原因的两副面孔。所以 5xx 家族归 throttle（降档 + 退避），
# 只有真·断网（TLS/DNS/连接被拒/401）才走 infra 的暂停路径。
GATEWAY_PRESSURE_MARKERS = frozenset({
    "5xx_error_status", "502 bad gateway", "503 service", "504 gateway",
})

# 网关 / 网络 / 镜像类故障的现场特征：只认带上下文的写法，不认裸数字。
#
# 2026-09-19 实测教训：老版本把 "401" / "403" 当裸子串匹配，52 个 stream 里 37 个含
# "401"、10 个含 "403"，逐个看上下文全是 uuid（"uuid":"ab768851-ee19-4016-…"）和
# 消息 id（"id":"msg_95c6ef4039082a59…"），而真正的 `"error_status":401` 一处都没有。
# 结果 101 次失败尝试里 62 次被贴上假的 401/403 指纹，其中 31 次本该按模型失败处理，
# 却去暂停整批、探活网关、还占掉 infra 熔断次数。
# 所以顺序固定为：先抹掉标识符与模型自述 → 再按结构化写法匹配。
NOISE_PATTERNS = (
    re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.I),
    re.compile(r"\bmsg_[0-9a-z]{6,}\b", re.I),
    re.compile(r"\b[0-9a-f]{24,}\b", re.I),
    re.compile(r'"(?:uuid|session_id|request_id|trace_id)"\s*:\s*"[^"]*"', re.I),
    # 模型自己的思考文本里会引用报错原文（"connection refused confirmed"），
    # 那是它对现场的复述，不是网关的报文；工具结果里的同一句话照旧保留。
    re.compile(r'"thinking"\s*:\s*"(?:[^"\\]|\\.)*"', re.I),
)

INFRA_PATTERNS = (
    ("authentication_failed", re.compile(r'"error_status"\s*:\s*40[13]\b')),
    ("authentication_failed", re.compile(r'"status(?:_code)?"\s*:\s*40[13]\b')),
    # 不收裸的 unauthorized / forbidden：模型抓网页拿到 403 页面也会带这个词，
    # 那是模型的现场，不是网关的锅。也不收 `401 unauthorized` / `http 401` 这类
    # 散文写法——2026-09-19 实测，改认证的题里模型会自己讨论 "http 401/403"，
    # 这种文本会把干净的运行判成网关故障。只认带引号的字段名。
    ("authentication_failed",
     re.compile(r"authentication[_ ]failed|invalid[_ ]api[_ ]key|\bapi key\b.*\binvalid\b")),
    # 重试事件里的 5xx 一样是网关侧的：这个字段名只在 api_retry 报文里出现，
    # 不像裸数字那样会撞上模型自己的输出。
    ("5xx_error_status", re.compile(r'"error_status"\s*:\s*5\d\d\b')),
    ("5xx_error_status", re.compile(r'"status(?:_code)?"\s*:\s*5\d\d\b')),
    ("ssl_error", re.compile(r"ssl[ _-]?error|libressl|\bssl\b.*\berror\b")),
    ("tls", re.compile(r"tls handshake|tls: |certificate (?:verify|expired|has expired)")),
    ("connection refused", re.compile(r"connection refused|econnrefused")),
    ("dns", re.compile(r"could not resolve host|no such host|name or service not known|eai_again")),
    ("i/o timeout", re.compile(r"i/o timeout|dial tcp|connection timed out|etimedout")),
    ("unexpected eof",
     re.compile(r"unexpected eof|connection reset by peer|econnreset|broken pipe")),
    ("502 bad gateway", re.compile(r"bad gateway|\bhttp[/ ]502\b")),
    ("503 service", re.compile(r"service unavailable|\bhttp[/ ]503\b")),
    ("504 gateway", re.compile(r"gateway time-?out|\bhttp[/ ]504\b")),
    ("manifest unknown", re.compile(r"manifest unknown")),
    ("no such image", re.compile(r"no such image|pull access denied")),
)


# ---------------------------------------------------------------- 状态

def state_path(parent: Path, folder: str, side: str) -> Path:
    return C.side_dir(parent, folder, side, "runs") / "state.json"


def load_side_state(parent: Path, folder: str, side: str) -> dict:
    return C.read_json(state_path(parent, folder, side), {}) or {}


def save_side_state(parent: Path, folder: str, side: str, patch: dict) -> dict:
    state = load_side_state(parent, folder, side)
    state.update(patch)
    state["updated_at"] = C.now_iso()
    C.write_json(state_path(parent, folder, side), state)
    return state


def side_paths(parent: Path, folder: str, side: str) -> dict:
    runs = C.side_dir(parent, folder, side, "runs")
    return {
        "runs": runs,
        "state": state_path(parent, folder, side),
        "prompt": runs / "round-1.prompt",
        "stream": runs / "round-1.stream.jsonl",
        "stderr": runs / "round-1.stderr.log",
        "exitcode": runs / "round-1.exitcode",
        "script": runs / "round-1.sh",
        "session_id": runs / "session_id",
        "trace": C.side_dir(parent, folder, side, "traces") / "round-1.jsonl",
        "attempts": runs / "attempts",
        "attempts_log": runs / "attempts.jsonl",
    }


def append_attempt_log(parent: Path, folder: str, side: str, record: dict) -> None:
    """每轮追加一行历史。state.json 只留当前真相，这里留全部经过。"""
    path = side_paths(parent, folder, side)["attempts_log"]
    path.parent.mkdir(parents=True, exist_ok=True)
    entry = dict(record)
    entry.setdefault("at", C.now_iso())
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(entry, ensure_ascii=False, default=str) + "\n")


def load_attempts(parent: Path, folder: str, side: str) -> list[dict]:
    path = side_paths(parent, folder, side)["attempts_log"]
    if not path.exists():
        # 旧数据只有 state.json 里的 attempts，读出来当历史，别显示成 0 轮
        legacy = load_side_state(parent, folder, side).get("attempts") or []
        if isinstance(legacy, int):
            # 更旧的一版把 attempts 写成一个计数，没有明细，按次数还原成占位记录
            return [{"attempt": index + 1, "legacy": True} for index in range(legacy)]
        if not isinstance(legacy, list):
            return []
        return [item for item in legacy if isinstance(item, dict)]
    records = []
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            records.append(json.loads(line))
        except Exception:
            continue
    return records


class ProgressBoard:
    """在跑的侧各自报进度，心跳与 status --watch 都读它。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._items: dict[str, dict] = {}

    def set(self, folder: str, side: str, data: dict) -> None:
        with self._lock:
            self._items[f"{folder}-{side}"] = {"folder": folder, "side": side, **data}

    def patch(self, folder: str, side: str, data: dict) -> None:
        with self._lock:
            key = f"{folder}-{side}"
            item = dict(self._items.get(key, {}))
            item.update(data)
            self._items[key] = item

    def drop(self, folder: str, side: str) -> None:
        with self._lock:
            self._items.pop(f"{folder}-{side}", None)

    def snapshot(self) -> list[dict]:
        with self._lock:
            return [dict(item) for item in self._items.values()]


def heartbeat_path(parent: Path) -> Path:
    return Path(parent) / "runs" / "heartbeat.json"


class Heartbeat:
    """每 30 秒把在跑进度落一次盘，卡住的时候不用去猜。"""

    def __init__(self, parent: Path, board: ProgressBoard, state_fn) -> None:
        self.parent = parent
        self.board = board
        self.state_fn = state_fn
        self.started_at = time.time()
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._loop, daemon=True)

    def start(self) -> None:
        self.write()
        self._thread.start()

    def stop(self, final: dict | None = None) -> None:
        self._stop.set()
        self._thread.join(timeout=5)
        self.write(final)

    def write(self, final: dict | None = None) -> None:
        payload = {
            "updated_at": C.now_iso(),
            "pid": os.getpid(),
            "elapsed": round(time.time() - self.started_at, 1),
            "skill_fingerprint": C.skill_fingerprint(),
            "running": self.board.snapshot(),
        }
        payload.update(self.state_fn())
        if final is not None:
            payload.update(final)
        C.write_json(heartbeat_path(self.parent), payload)

    def _loop(self) -> None:
        while not self._stop.wait(HEARTBEAT_SECONDS):
            self.write()


# ---------------------------------------------------------------- 流式输出

def summarize_stream(path: Path) -> dict:
    summary = {
        "events": 0, "result_events": 0, "is_error": None, "session_id": "",
        "error_text": "", "num_turns": None, "tool_uses": 0, "models": [],
    }
    if not path.exists():
        return summary
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        summary["events"] += 1
        try:
            event = __import__("json").loads(line)
        except Exception:
            continue
        if isinstance(event, dict):
            if event.get("session_id") and not summary["session_id"]:
                summary["session_id"] = event["session_id"]
            model = str(event.get("model") or "").strip()
            if model and model not in summary["models"]:
                summary["models"].append(model)
            if event.get("type") == "result" or event.get("subtype") == "success":
                summary["result_events"] += 1
                summary["is_error"] = bool(event.get("is_error"))
                summary["num_turns"] = event.get("num_turns")
                if event.get("result") and event.get("is_error"):
                    summary["error_text"] = str(event.get("result"))[:400]
            message = event.get("message")
            if isinstance(message, dict) and isinstance(message.get("content"), list):
                for item in message["content"]:
                    if isinstance(item, dict) and item.get("type") == "tool_use":
                        summary["tool_uses"] += 1
    return summary


def stream_literal_prompt(path: Path) -> str:
    """取流式输出里第一条 user 消息的正文，用于和提示词逐字比对。"""
    import json

    if not path.exists():
        return ""
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            event = json.loads(line)
        except Exception:
            continue
        if not isinstance(event, dict) or event.get("type") != "user":
            continue
        message = event.get("message") or {}
        content = message.get("content")
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            for item in content:
                if isinstance(item, dict) and item.get("type") == "text":
                    return str(item.get("text") or "")
    return ""


def trace_literal_prompt(path: Path) -> str:
    """取轨迹 jsonl 里第一条 user 消息的正文。

    `-p` 的 stream-json 不回显提示词，所以逐字比对要看收下来的轨迹，
    别拿流式输出做判据（那样永远是空，会误报不一致）。
    """
    import json

    if not path.exists():
        return ""
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            event = json.loads(line)
        except Exception:
            continue
        if not isinstance(event, dict) or event.get("type") != "user":
            continue
        message = event.get("message") or {}
        content = message.get("content")
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            texts = [str(item.get("text") or "") for item in content
                     if isinstance(item, dict) and item.get("type") == "text"]
            if texts:
                return "".join(texts)
    return ""


def trace_models(path: Path) -> list[str]:
    """轨迹里出现过的全部 model 值，用于确认这一侧没有混入别的模型。"""
    models: list[str] = []

    def walk(value) -> None:
        if isinstance(value, dict):
            for key, item in value.items():
                if key == "model" and isinstance(item, str) and item.strip():
                    if item.strip() not in models:
                        models.append(item.strip())
                else:
                    walk(item)
        elif isinstance(value, list):
            for item in value:
                walk(item)

    if not path.exists():
        return models
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            walk(json.loads(line))
        except Exception:
            continue
    return models


# ---------------------------------------------------------------- 跑一轮

def launch_side(parent: Path, task: dict, side: str, *, image: str, key_file: Path) -> dict:
    folder = task["子文件夹名称"]
    paths = side_paths(parent, folder, side)
    paths["runs"].mkdir(parents=True, exist_ok=True)
    workspace = C.task_paths(parent, folder)[f"workspace{side}"]
    container = C.container_name(folder, side)

    prompt = C.prompt_for_side(task)
    paths["prompt"].write_text(prompt, encoding="utf-8")
    for stale in (paths["exitcode"], paths["stream"], paths["stderr"]):
        if stale.exists():
            stale.unlink()

    expected_model = C.SIDE_MODEL_NAMES[side]
    C.ensure_container(container, workspace, key_file, image, model=expected_model)
    # 一次性容器启动后再做一次现场检查：正常情况下应为空；这不是隔离的主机制，
    # 容器重建才是。检查用于发现外部脚本绕过 runner 复用容器等异常情况。
    cleared = C.clear_container_run_artifacts(container)
    if not cleared.get("cleared"):
        print(f"[{folder}-{side}] 容器运行现场没能清理：{cleared.get('detail', '')[:160]}", flush=True)
    if cleared.get("leftover"):
        print(f"[{folder}-{side}] 容器运行现场没清干净：{'；'.join(cleared['leftover'])}", flush=True)
    # 这一版 harness 的身份：镜像 tag / ID / 摘要 + 容器里 claude 的版本。
    # 两侧必须同版，写进 state.json 供 collect 与结果表校验比对（键在的时候才比）。
    harness = C.harness_fingerprint(container, image)
    actual_model = C.container_model_name(container)
    if actual_model != expected_model:
        raise C.GsbError(
            f"{folder}-{side} 模型没有按侧生效：期望 {expected_model}，容器实际 {actual_model or '(空)'}")

    flags = " ".join(_q(item) for item in C.CLAUDE_FLAGS)
    prints = " ".join(C.PRINT_FLAGS)
    script = f"""#!/bin/bash
set -uo pipefail
{C.docker_binary()} exec -i -w /workspace -e HOME=/home/node {_q(container)} \\
  claude {flags} {prints} \\
  < {_q(str(paths['prompt']))} \\
  > {_q(str(paths['stream']))} 2> {_q(str(paths['stderr']))}
echo $? > {_q(str(paths['exitcode']))}
"""
    paths["script"].write_text(script, encoding="utf-8")
    paths["script"].chmod(0o755)
    subprocess.Popen(
        ["bash", str(paths["script"])],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL,
        start_new_session=True,
    )
    save_side_state(parent, folder, side, {
        "folder": folder, "side": side, "number": task["编号"], "container": container,
        "status": "running", "started_at": C.now_iso(), "image": image,
        "harness": harness, "model": actual_model, "container_clean": cleared,
    })
    return {"folder": folder, "side": side, "container": container, "started": True,
            "harness": harness, "model": actual_model, "launched_at": time.time()}


class ClaudeSlots:
    """模型并发闸门：只圈住"claude 真正在跑"的那一段。

    2026-09-19 实测：旧实现用 `len(running) < parallel` 控制并发，而一个 future
    从铺工作区一路做到推送，收轨迹与推送（单次最慢 108 分钟、累计 7 小时）也占着
    模型槽位，等于拿并发去等网络。现在槽位在 `wait_side` 返回时立刻归还。

    另外留一层 A / B 分侧槽位：分侧上限现在等于整机上限（2026-09-30 起两侧同模型，
    不再按模型拆额度，也不再按侧降档），槽位落在整机共享目录，多个项目并跑时也不会
    各自把一整侧的额度重复算一遍。
    """

    def __init__(self, limit: int, *, lease_dir: Path | None = None,
                 label: str = "", side_limits: dict[str, int] | None = None,
                 side_limit_getter=None) -> None:
        self.limit = max(1, int(limit))
        self.lease_dir = Path(lease_dir) if lease_dir else None
        self.label = label or f"pid-{os.getpid()}"
        self._sem = threading.Semaphore(self.limit)
        self._lock = threading.Lock()
        self._in_use = 0
        self._side_in_use: dict[str, int] = {side: 0 for side in C.SIDES}
        self._side_limits = {
            side: max(1, int((side_limits or {}).get(side) or self.limit))
            for side in C.SIDES
        }
        self._side_limit_getter = side_limit_getter
        self._leases: list[tuple[str | None, MachineLease | None, MachineLease | None]] = []

    @property
    def in_use(self) -> int:
        with self._lock:
            return self._in_use

    def side_in_use(self, side: str) -> int:
        with self._lock:
            return int(self._side_in_use.get(side, 0))

    def side_limit(self, side: str) -> int:
        if callable(self._side_limit_getter):
            try:
                return max(1, int(self._side_limit_getter(side)))
            except Exception:  # noqa: BLE001 - getter 只影响调度提示，不能拖垮模型
                pass
        return max(1, int(self._side_limits.get(side) or self.limit))

    def try_acquire(self, *, machine_limit: int | None = None) -> bool:
        """非阻塞拿一个槽位；拿不到就返回 False，让调度去跑别的侧。

        `machine_limit` 是整机共享额度：拿到进程内槽位之后还要在共享目录里占一个
        真正的整机槽位，占不到就说明别的批次已经用满了，这一侧先不起。
        """
        return self.acquire_status(machine_limit=machine_limit)[0] == "ok"

    def acquire_status(self, *, side: str | None = None,
                       side_limit: int | None = None,
                       machine_limit: int | None = None) -> tuple[str, str]:
        """拿模型槽位并返回失败范围：`ok` / `side_full` / `global_full`。

        调度器据此区分“只是 A 满了，可以让 B 先跑”和“整机额度满了，谁都别起”。
        """
        if not self._sem.acquire(blocking=False):
            return "global_full", "进程内总额度已满"
        side = side if side in C.SIDES else None
        side_limit = max(1, int(side_limit or self.side_limit(side or "A")))
        with self._lock:
            side_used = int(self._side_in_use.get(side or "", 0))
            if side and side_used >= side_limit:
                self._sem.release()
                return "side_full", f"{side} 侧并发已达到 {side_limit}"
            if side:
                self._side_in_use[side] = side_used + 1
        side_lease = None
        global_lease = None
        if self.lease_dir is not None:
            if side:
                side_lease = MachineLease(
                    self.lease_dir / f"side-{side.lower()}", self.label)
                if not side_lease.try_take(side_limit):
                    with self._lock:
                        self._side_in_use[side] = max(
                            0, int(self._side_in_use.get(side, 1)) - 1)
                    self._sem.release()
                    return "side_full", f"整机 {side} 侧并发已达到 {side_limit}"
            global_lease = MachineLease(self.lease_dir, self.label)
            if not global_lease.try_take(machine_limit or self.limit):
                if side_lease is not None:
                    side_lease.release()
                if side:
                    with self._lock:
                        self._side_in_use[side] = max(
                            0, int(self._side_in_use.get(side, 1)) - 1)
                self._sem.release()
                return "global_full", "整机共享总额度已满"
        with self._lock:
            self._in_use += 1
            self._leases.append((side, global_lease, side_lease))
        return "ok", ""

    def release(self, side: str | None = None) -> None:
        with self._lock:
            if self._in_use <= 0:
                # 重复归还是并发路径写错了：宁可少放一个槽位，也不要凭空把并发抬上去
                print("[slots] 收到重复归还，忽略（并发口径保守处理）", flush=True)
                return
            self._in_use -= 1
            index = len(self._leases) - 1
            if side is not None:
                index = next((i for i in range(len(self._leases) - 1, -1, -1)
                              if self._leases[i][0] == side), -1)
            lease_entry = self._leases.pop(index) if index >= 0 else (side, None, None)
            lease_side, global_lease, side_lease = lease_entry
            if lease_side in self._side_in_use:
                self._side_in_use[lease_side] = max(
                    0, self._side_in_use[lease_side] - 1)
        if global_lease is not None:
            global_lease.release()
        if side_lease is not None:
            side_lease.release()
        self._sem.release()


class MachineLease:
    """整机并发额度的跨进程占位：同一把 key 的所有批次共用一组槽位文件。

    2026-09-21 实测：cc-01685 与 cc-01709 同时在跑，各自按自己的 `--parallel`
    起容器，整机并发冲到 10+，把共享账号的 TPM 打满，长请求开始 504。
    档位只约束单个进程，这里再用原子占位文件兜一层整机上限。

    槽位文件里写着持有者 pid：进程没了（或占得太久）就收回，避免漏槽。
    """

    def __init__(self, directory: Path, label: str) -> None:
        self.dir = Path(directory)
        self.label = label
        self.slot: Path | None = None

    def try_take(self, limit: int) -> bool:
        """在 1..limit 里抢一个槽位；整机满了返回 False。"""
        limit = max(1, int(limit))
        try:
            self.dir.mkdir(parents=True, exist_ok=True)
        except OSError:
            # 共享目录都建不出来就别拦着跑：退回进程内口径
            return True
        for index in range(1, limit + 1):
            path = self.dir / f"slot-{index:02d}.lock"
            self._reclaim(path)
            try:
                handle = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
            except FileExistsError:
                continue
            except OSError:
                continue
            with os.fdopen(handle, "w", encoding="utf-8") as stream:
                json.dump({"pid": os.getpid(), "label": self.label,
                           "started_at": C.now_iso(), "started_ts": time.time()}, stream)
            self.slot = path
            return True
        return False

    def _reclaim(self, path: Path) -> bool:
        """持有者已经不在（或占得太久）就收回这个槽位文件。"""
        if not path.exists():
            return False
        info = C.read_json(path, {}) or {}
        pid = int(info.get("pid") or 0)
        age = time.time() - float(info.get("started_ts") or 0)
        if pid and C.pid_alive(pid) and age < SLOT_LEASE_TTL_SECONDS:
            return False
        try:
            path.unlink()
        except OSError:
            return False
        print(f"[slots] 回收僵尸槽位 {path.name}"
              f"（持有者 pid={pid or '?'}，占了 {age / 60:.0f} 分钟）", flush=True)
        return True

    def release(self) -> None:
        if self.slot is None:
            return
        try:
            self.slot.unlink()
        except OSError:
            pass
        self.slot = None


class StreamWatcher:
    """按字节增量扫流式输出，判断这一轮还在不在往前走。

    只用来判活：真正干活的事件（assistant / tool_use / thinking_tokens / result）
    多久没出现过，以及"距上次落地动作之后连续重试了多少次"。

    `retries` 是整轮累计（只用来看现场），`retries_since_progress` 才是判网关的依据：
    2026-09-19 实测，长轮次累计 15 次重试几乎必然发生，按累计判会把跑了 60~90 分钟、
    做了一两百次工具调用的轮直接杀掉，白烧几十小时。改成"连续重试"以后，只要模型还在
    落地动作就永远不会被误判。
    """

    PROGRESS_TOKENS = ('"type":"assistant"', '"type":"tool_use"',
                       '"type":"thinking_tokens"', '"type":"result"')
    LANDING_TOKENS = ('"type":"assistant"', '"type":"tool_use"', '"type":"result"')
    THROTTLE_TOKENS = ('"error_status":429', '"error_status": 429',
                       "max_parallel_requests", "rate_limit", "ratelimiterror",
                       # TPM 打满是限流的另一种写法，见 gsb_common.THROTTLE_MARKERS
                       "tokens per minute", "tpm limit",
                       "limit of the associated endpoint")

    def __init__(self, path: Path) -> None:
        self.path = path
        self.offset = 0
        self.last_progress = time.time()
        self.last_tool_progress = time.time()
        self.tool_uses = 0
        self.retries = 0
        self.retries_since_progress = 0
        self.throttled = 0
        self.bytes = 0
        self.last_retry_at = 0.0
        self.last_throttle_at = 0.0
        self.retry_gap = 0.0        # 最近一次「相邻两次 api_retry」的间隔

    def poll(self) -> None:
        try:
            size = self.path.stat().st_size
        except OSError:
            return
        if size < self.offset:  # 文件被换掉或截断，从头看
            self.offset = 0
        if size <= self.offset:
            return
        try:
            with self.path.open("rb") as handle:
                handle.seek(self.offset)
                chunk = handle.read(size - self.offset)
        except OSError:
            return
        self.offset = size
        self.bytes += len(chunk)
        text = chunk.decode("utf-8", "replace")
        self.tool_uses += text.count('"type":"tool_use"')
        retries = text.count('"subtype":"api_retry"')
        self.retries += retries
        self.retries_since_progress += retries
        if retries:
            now = time.time()
            if self.last_retry_at:
                self.retry_gap = max(0.0, now - self.last_retry_at)
            self.last_retry_at = now
        lowered = text.lower()
        if any(token in lowered for token in self.THROTTLE_TOKENS):
            self.throttled += 1
            self.last_throttle_at = time.time()
        if any(token in text for token in self.PROGRESS_TOKENS):
            self.last_progress = time.time()
        # thinking 一直刷但没有任何落地动作，是另一种卡住
        if any(token in text for token in self.LANDING_TOKENS):
            self.last_tool_progress = time.time()
            # 有落地动作就说明网关还在供模型干活，连续重试计数清零
            self.retries_since_progress = 0

    def gateway_grace(self, grace_seconds: int | None = None) -> int:
        """当前生效的保护窗：跟着网关退避节奏放宽，封顶 GATEWAY_SIGNAL_GRACE_MAX_SECONDS。

        网关把重试间隔拉到几分钟时，固定窗会长在边界上（实测 last_retry_age=180.1s
        被杀），所以按「最近一次重试间隔 × 3」放宽。
        """
        grace = max(1, int(GATEWAY_SIGNAL_GRACE_SECONDS
                           if grace_seconds is None else grace_seconds))
        if self.retry_gap:
            grace = min(GATEWAY_SIGNAL_GRACE_MAX_SECONDS,
                        max(grace, int(self.retry_gap * 3)))
        return grace

    def gateway_signal_recent(self, now: float | None = None,
                              grace_seconds: int | None = None) -> bool:
        """最近有没有明确的网关重试/限流信号。

        有信号时不能按普通 stalled 处理；否则恰好卡在 429/504 重试等待里的进程
        会被杀容器并从头重跑。
        """
        now = time.time() if now is None else now
        latest = max(self.last_retry_at, self.last_throttle_at)
        return bool(latest and now - latest <= self.gateway_grace(grace_seconds))

    def snapshot(self, started: float) -> dict:
        now = time.time()
        return {"elapsed": round(now - started, 1), "idle": round(now - self.last_progress, 1),
                "idle_tool": round(now - self.last_tool_progress, 1),
                "tool_uses": self.tool_uses, "retries": self.retries,
                "retries_since_progress": self.retries_since_progress,
                "throttled": self.throttled, "stream_bytes": self.bytes,
                "retry_gap": round(self.retry_gap, 1) if self.retry_gap else None,
                "last_retry_age": (round(now - self.last_retry_at, 1)
                                   if self.last_retry_at else None),
                "last_throttle_age": (round(now - self.last_throttle_at, 1)
                                      if self.last_throttle_at else None)}


def wait_side(parent: Path, task: dict, side: str, *, timeout: int, since: float | None = None,
              stall_seconds: int = 0, retry_budget: int = 0,
              tool_stall_seconds: int = 0, progress_hook=None,
              start_offset: int = 0) -> dict:
    """等这一侧跑完。

    `since` 是本次启动的时间戳：比它旧的 round-1.exitcode 属于上一轮残留的进程，
    不能拿来当作本轮已结束的证据。
    `stall_seconds` 是判死线：这么久没有任何干活事件就认为这一轮卡住了；
    `retry_budget` 是重试预算：**距上次落地动作之后连续**这么多 api_retry 才认为
    网关这会儿不可用。按累计算会把有进展的长轮误杀（实测烧掉过几十小时）。
    两种都提前结束，不等满 timeout。
    `tool_stall_seconds` 是另一种卡住：thinking 一直在刷，但这么久没有一次
    assistant / tool_use / result 落地动作。
    `progress_hook` 每轮 poll 都会被调一次，用来把进度写进心跳。
    """
    folder = task["子文件夹名称"]
    paths = side_paths(parent, folder, side)
    started = time.time()
    deadline = started + timeout
    watcher = StreamWatcher(paths["stream"])
    watcher.offset = max(0, int(start_offset))
    last_stall_nudge = 0.0
    while time.time() < deadline:
        watcher.poll()
        now = time.time()
        if progress_hook:
            progress_hook(watcher.snapshot(started))
        if paths["exitcode"].exists() and (since is None or paths["exitcode"].stat().st_mtime >= since):
            text = paths["exitcode"].read_text(encoding="utf-8").strip() or "-1"
            return {"folder": folder, "side": side, "exit_code": int(text),
                   "progress": watcher.snapshot(started), "offset": watcher.offset}
        gateway_recent = watcher.gateway_signal_recent(now)
        idle_over = bool(stall_seconds and now - watcher.last_progress > stall_seconds)
        tool_over = bool(tool_stall_seconds
                         and now - watcher.last_tool_progress > tool_stall_seconds)
        if (idle_over or tool_over) and gateway_recent:
            # 已经越过判死线，但网关正在重试：不杀，让它自己恢复（2026-09-30 定）。
            # 每 5 分钟最多提示一次，方便事后数这条保护救回来多少次。
            if now - last_stall_nudge >= 300:
                last_stall_nudge = now
                latest_signal = max(watcher.last_retry_at, watcher.last_throttle_at)
                print(f"[{folder}-{side}] 已超卡住阈值（idle {round(now - watcher.last_progress)}s"
                      f" / tool {round(now - watcher.last_tool_progress)}s），但网关在重试中"
                      f"（连续重试 {watcher.retries_since_progress} 次，"
                      f"距上次网关信号 {round(now - latest_signal)}s，"
                      f"保护窗 {round(watcher.gateway_grace())}s），继续等它自己恢复", flush=True)
        elif idle_over:
            return {"folder": folder, "side": side, "exit_code": None, "stalled": True,
                    "progress": watcher.snapshot(started), "offset": watcher.offset}
        elif tool_over:
            return {"folder": folder, "side": side, "exit_code": None, "stalled": True,
                    "stall_reason": "thinking_only", "progress": watcher.snapshot(started),
                    "offset": watcher.offset}
        if retry_budget and watcher.retries >= retry_budget:
            # 老口径：整轮累计，留在这里只为兼容显式传 retry_budget 的老调用
            if watcher.retries_since_progress >= retry_budget:
                return {"folder": folder, "side": side, "exit_code": None,
                        "gateway_degraded": True,
                        "throttled": bool(watcher.throttled),
                        "progress": watcher.snapshot(started), "offset": watcher.offset}
        time.sleep(5)
    return {"folder": folder, "side": side, "exit_code": None, "timeout": True,
            "progress": watcher.snapshot(started), "offset": watcher.offset,
            "gateway_recent": watcher.gateway_signal_recent()}


def wait_gateway_recovery(args, *, max_seconds: int = GATEWAY_WAIT_MAX_SECONDS,
                          poll_seconds: int = GATEWAY_WAIT_POLL_SECONDS,
                          probe=None, sleeper=time.sleep) -> dict:
    """限流/网关故障期间保持当前尝试现场，连续探活通过后再继续同一进程。"""
    probe = probe or probe_gateway_quick
    started = time.time()
    streak = 0
    probes: list[dict] = []
    while time.time() - started < max(1, int(max_seconds)):
        result = probe(args)
        probes.append(result)
        if result.get("ok"):
            streak += 1
            if streak >= INFRA_PROBE_OK_STREAK:
                return {"recovered": True, "seconds": round(time.time() - started, 1),
                        "probes": probes[-8:]}
        else:
            streak = 0
        sleeper(max(1, int(poll_seconds)))
    return {"recovered": False, "seconds": round(time.time() - started, 1),
            "probes": probes[-8:]}


def wait_side_with_gateway_recovery(parent: Path, task: dict, side: str, *,
                                    timeout: int, since: float | None,
                                    stall_seconds: int, tool_stall_seconds: int,
                                    retry_budget: int, progress_hook=None,
                                    args, on_gateway_wait=None,
                                    on_gateway_resume=None) -> dict:
    """观察同一个 Claude 进程；限流时暂停探活，不销毁容器、不重跑模型。"""
    deadline = time.time() + max(1, int(timeout))
    offset = 0
    waits: list[dict] = []
    total_wait = 0.0
    while True:
        remaining = max(1, int(deadline - time.time()))
        finished = wait_side(
            parent, task, side, timeout=remaining, since=since,
            stall_seconds=stall_seconds, retry_budget=retry_budget,
            tool_stall_seconds=tool_stall_seconds, progress_hook=progress_hook,
            start_offset=offset,
        )
        if not finished.get("gateway_degraded"):
            if waits:
                finished["gateway_waits"] = waits
            return finished
        print(f"[{task['子文件夹名称']}-{side}] 网关连续重试，保留当前进程等待恢复"
              f"（已跑 {(finished.get('progress') or {}).get('elapsed', 0)}s）", flush=True)
        if on_gateway_wait:
            on_gateway_wait()
        recovery = wait_gateway_recovery(args)
        waits.append(recovery)
        if not recovery.get("recovered"):
            finished["gateway_wait_exhausted"] = True
            finished["gateway_waits"] = waits
            return finished
        total_wait += float(recovery.get("seconds") or 0.0)
        if total_wait > GATEWAY_WAIT_TOTAL_MAX_SECONDS:
            finished["gateway_wait_exhausted"] = True
            finished["gateway_waits"] = waits
            return finished
        if on_gateway_resume and not on_gateway_resume():
            finished["gateway_wait_exhausted"] = True
            finished["gateway_waits"] = waits
            return finished
        wait_seconds = float(recovery.get("seconds") or 0.0)
        deadline += wait_seconds
        offset = int(finished.get("offset") or 0)
        print(f"[{task['子文件夹名称']}-{side}] 网关恢复，继续观察原进程"
              f"（等待 {wait_seconds:.0f}s）", flush=True)


def workspace_changed(parent: Path, folder: str, side: str) -> bool:
    workspace = C.task_paths(parent, folder)[f"workspace{side}"]
    return bool(C.git_status(workspace))


def archive_attempt(parent: Path, folder: str, side: str,
                    keys: tuple[str, ...] = ("stream", "stderr", "exitcode",
                                             "session_id", "trace")) -> str:
    """把上一轮的现场挪到 attempts/try-N/ 归档。

    `keys` 默认把轨迹一起归档；重跑一个**已经推送过**的侧时要少归档轨迹——
    那一份是结果表里引用着的证据，留在原位直到新一轮的轨迹把它替换掉。
    """
    paths = side_paths(parent, folder, side)
    index = 1
    while (paths["attempts"] / f"try-{index}").exists():
        index += 1
    target = paths["attempts"] / f"try-{index}"
    target.mkdir(parents=True, exist_ok=True)
    for key in keys:
        source = paths[key]
        if source.exists():
            source.replace(target / source.name)
    return str(target)


def settle_previous_attempt(parent: Path, folder: str, side: str, *, timeout: float = 20.0) -> dict:
    """上一轮留下的 claude 先停掉，再等它把退出码写完，然后才允许开下一轮。"""
    killed = C.kill_side_claude(C.container_name(folder, side))
    paths = side_paths(parent, folder, side)
    deadline = time.time() + timeout
    while time.time() < deadline:
        if paths["exitcode"].exists():
            break
        time.sleep(0.5)
    return {"killed": killed, "exitcode_present": paths["exitcode"].exists()}


def has_leftover_evidence(paths: dict) -> bool:
    """桌上有没有上一轮留下的现场（流、退出码、会话号）。

    2026-09-19 实测：旧口径按 `attempt > 1` 决定要不要清理与归档，而 infra / throttle
    重排队不递增 attempt，结果 152 次跑里 149 次都当"第 1 轮"处理——
    失败轮的 stream 被下一轮直接覆盖，取证没了。现在只看桌上有没有残留。
    """
    return any(paths[key].exists() for key in ("stream", "exitcode", "stderr", "session_id"))


# ---------------------------------------------------------------- 失败分类

def stream_tail(path: Path, limit: int = 40000) -> str:
    """取流式输出尾部，用来认网关 / 网络类故障。"""
    try:
        with path.open("rb") as handle:
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            handle.seek(max(0, size - limit))
            return handle.read().decode("utf-8", "replace").lower()
    except OSError:
        return ""


def scrub_noise(text: str) -> str:
    """把 uuid / 消息 id / 会话 id 与模型自述抹掉，只留真正的报错现场。

    不抹的话，串流里的随机 id 会撞上 `401` `403` 这种短数字，判据就变成掷骰子。
    """
    cleaned = str(text or "")
    for pattern in NOISE_PATTERNS:
        cleaned = pattern.sub("<id>", cleaned)
    return cleaned


def infra_marker(text: str) -> str:
    """这段输出是不是网关 / 网络 / 镜像故障，是的话给出判据名。"""
    lowered = scrub_noise(text).lower()
    for name, pattern in INFRA_PATTERNS:
        if pattern.search(lowered):
            return name
    return ""


def classify_failure(record: dict, finished: dict, tail: str) -> tuple[str, str]:
    """把一轮失败分成四类：throttle（降并发重排）/ infra（等网关）/ push / model。

    返回 (kind, fingerprint)。infra 不计入模型失败次数，push 也不重跑模型。
    throttle 是网关按并发限流（429），既不是网关挂了也不是模型的锅：
    处置是降并发 + 退避重排，绝不整批冻住。

    网关自己吐的 5xx（502/503/504、`"error_status":5xx`）与 429 一样归 throttle：
    2026-09-21 实测，账号 TPM 打满时长请求表现成 504，而 infra 分支只暂停+探活、
    不降并发，探针一过就满速重排，一轮烧掉 14 小时。真·断网（TLS/DNS/连接被拒）
    与认证失败仍然走 infra。
    """
    verdict = str(record.get("verdict") or "unknown")
    marker = infra_marker(tail)
    progress = finished.get("progress") or {}
    retries = int(progress.get("retries") or 0)
    throttled = bool(finished.get("throttled") or progress.get("throttled")
                     or C.looks_like_throttle(tail))
    tool_uses = int(progress.get("tool_uses") or 0)
    exit_code = finished.get("exit_code")
    if verdict == "t2_risk":
        return "model", "model|t2_risk"
    # 交接网络的失败：推送预检 / 回读 / 进度里全是重试
    if verdict == "push_failed":
        return "push", f"push|{marker or 'network'}"
    if throttled or marker in GATEWAY_PRESSURE_MARKERS:
        return "throttle", f"throttle|{C.throttle_marker(tail) or marker or 'unknown'}"
    if marker or verdict == "gateway_degraded":
        return "infra", f"infra|{marker or 'gateway_degraded'}"
    if verdict == "environment_failed" and tool_uses == 0 and retries >= 5:
        return "infra", f"infra|no_tool_use_retries={retries}"
    if verdict == "stalled" and retries >= DEFAULT_RETRY_BUDGET:
        return "infra", f"infra|stalled_retries={retries}"
    return "model", f"model|{verdict}|exit={exit_code}"


T2_SKILL_PATH_MARKERS = (
    ".agents/skills/",
    "/.claude/",
    ".codex/",
)
T2_SKILL_TOOL_NAMES = {"Read", "Glob", "Grep"}
T2_MEMORY_PATTERNS = (
    re.compile(r"我记得"),
    re.compile(r"我知道这个项目"),
    re.compile(r"之前(?:就)?(?:做过|见过|了解|知道)"),
    re.compile(r"上一(?:次|轮)(?:会话|会話)"),
    re.compile(r"来自写项目时"),
    re.compile(r"先验知识"),
    re.compile(r"\bprevious session\b", re.IGNORECASE),
    re.compile(r"\bprior knowledge\b", re.IGNORECASE),
    re.compile(r"\bas I (?:already )?(?:know|remember)\b", re.IGNORECASE),
)


def trace_safety_problems(trace_path: Path) -> list[dict]:
    """读取原始轨迹，提前识别平台 T2 不可返修风险。

    平台把读取 skill 包和依赖会话先验当作不可返修。等平台判 T2 时，模型轮、
    下游录屏与提交额度都已经花掉了，所以这里在 collect 之后、commit 之前先拦。
    """
    problems: list[dict] = []
    if not trace_path.exists():
        return []
    for line_no, raw in enumerate(
            trace_path.read_text(encoding="utf-8", errors="replace").splitlines(), start=1):
        try:
            row = json.loads(raw)
        except json.JSONDecodeError:
            continue
        message = row.get("message") or {}
        content = message.get("content")
        if not isinstance(content, list):
            continue
        for item in content:
            if not isinstance(item, dict):
                continue
            if item.get("type") == "tool_use":
                tool = str(item.get("name") or "")
                tool_input = item.get("input") or {}
                target = " ".join(str(tool_input.get(key) or "") for key in
                                  ("file_path", "path", "pattern", "command"))
                lowered = target.lower()
                skill_hit = next((marker for marker in T2_SKILL_PATH_MARKERS
                                  if marker in lowered), "")
                if tool in T2_SKILL_TOOL_NAMES and skill_hit:
                    problems.append({
                        "类型": "skill_read",
                        "行": line_no,
                        "工具": tool,
                        "说明": f"读取了 skill / memory 路径：{target[:240]}",
                    })
                    continue
                if tool == "Bash" and skill_hit and re.search(
                        r"\b(?:cat|sed|head|tail|less|more|rg|grep|find)\b",
                        lowered):
                    problems.append({
                        "类型": "skill_read",
                        "行": line_no,
                        "工具": tool,
                        "说明": f"用命令读取了 skill / memory 路径：{target[:240]}",
                    })
                continue
            if item.get("type") != "text":
                continue
            text = str(item.get("text") or "")
            hit = next((pattern.search(text) for pattern in T2_MEMORY_PATTERNS
                        if pattern.search(text)), None)
            if hit:
                problems.append({
                    "类型": "memory_claim",
                    "行": line_no,
                    "说明": f"模型自述使用了本轮之外的先验知识：{text[:240]}",
                })
    return problems


T2_ASSET_PATHS = (
    Path(".agents") / "skills",
    Path(".claude"),
    Path(".codex"),
    Path("CLAUDE.md"),
)


def t2_asset_problems(parent: Path, tasks: list[dict]) -> list[dict]:
    """跑题前找出仓库自带的 skill / memory 入口，避免必打 T2 的轮次起跑。"""
    problems: list[dict] = []
    for task in tasks:
        folder = task["子文件夹名称"]
        paths = C.task_paths(parent, folder)
        for key in ("originA", "originB", "workspaceA", "workspaceB"):
            root = paths[key]
            if not root.exists():
                continue
            for relative in T2_ASSET_PATHS:
                candidate = root / relative
                if candidate.exists():
                    problems.append({
                        "folder": folder,
                        "side_root": key,
                        "path": str(candidate),
                        "说明": "仓库自带 skill / memory 入口；模型读取后会命中平台 T2，"
                                "应先从基线移除或换题",
                    })
    return problems


def difficulty_floor_problems(parent: Path, tasks: list[dict],
                              pending_folders: set[str] | None = None) -> list[dict]:
    """按平台 G16 口径看一眼题面难度——**只留档提示，不再拦停**。

    平台 2026-09-29 起：题面真实难度不到「困难」的**直接废弃且不可返修**，
    改措辞、改难度字段都没用。cc10016 同一条新规则下 8 条里有 3 条是这样废掉的
    （A/B 两轮白跑）。2026-09-30 起这道校验只在出题阶段做一次
    （`$gsb-prompt-create` 的 `check_prompt_g16.py`，那边还区分「`Bug修复` / `feature迭代`
    三档都收」的放宽口径），生产阶段不再重复拦：跑题、落表、建单都不看这条。
    这里的结果写进 `runs/preflight-difficulty.json` 与 dry-run 输出，供人工回头核对。

    判据见 `gsb_difficulty.py`；确判困难时按对应类型项数把特征按「特征名: 题面原句」写进
    `verify/round-1.meta.json` 的 `难度特征`，让这份留档和填值建议看起来一致。

    `pending_folders` 给了就只看这些还没跑完的任务：已经推送/已交付的题面即使现在读不到
    困难特征（例如平台已经判废的历史条目），也不必再出现在提示清单里。
    """
    import gsb_difficulty as D

    problems: list[dict] = []
    for task in tasks:
        if C.is_skipped(task):
            continue
        folder = task["子文件夹名称"]
        if pending_folders is not None and folder not in pending_folders:
            continue
        prompt = str(task.get("提示词") or "")
        if not prompt:
            continue
        meta = C.read_json(C.task_paths(parent, folder)["verify"] / "round-1.meta.json", {}) or {}
        issues = D.floor_problems(prompt, str(task.get("任务类型") or ""), meta)
        if issues:
            problems.append({"编号": task.get("编号"), "folder": folder, "问题": issues})
    return problems


def late_infra_marker(record: dict, finished: dict, stream_path: Path,
                      tail: str, kind: str, fingerprint: str,
                      *, settle: float = RECLASSIFY_SETTLE_SECONDS,
                      sleep=time.sleep) -> tuple[str, str, str, dict | None]:
    """判失败之后再看一眼流：网关报错常在这时才落盘（见 RECLASSIFY_SETTLE_SECONDS）。

    只在已经判成 model、而且是"被我们掐掉"的那几种 verdict 上做：等一会儿重读流，
    如果这时出现了网关 / 网络现场，就把归类改成 throttle / infra——否则连撞两次
    同类失败就把这一侧熔断成 deferred，其实只是网关在抖。
    返回 (kind, fingerprint, tail, 修正说明或 None)。
    """
    if kind != "model" or str(record.get("verdict")) not in RECLASSIFY_VERDICTS:
        return kind, fingerprint, tail, None
    if settle:
        sleep(settle)
    late_tail = stream_tail(stream_path)
    if late_tail == tail:
        return kind, fingerprint, tail, None
    late_kind, late_fingerprint = classify_failure(record, finished, late_tail)
    if late_kind not in ("throttle", "infra"):
        return kind, fingerprint, tail, None
    note = {"从": kind, "到": late_kind, "指纹": late_fingerprint,
            "依据": "判失败之后流里才出现网关故障现场"}
    return late_kind, late_fingerprint, late_tail, note


def timeout_grace_seconds(finished: dict, *, post: bool) -> int:
    """撞满一轮上限时要不要宽限：还在出进展就给一次（见 TIMEOUT_GRACE_SECONDS）。"""
    if not post or not finished.get("timeout") or finished.get("stalled"):
        return 0
    idle = float((finished.get("progress") or {}).get("idle") or 0)
    return TIMEOUT_GRACE_SECONDS if idle <= TIMEOUT_GRACE_IDLE else 0


# ---------------------------------------------------------------- 收轨迹

def collect_side(parent: Path, task: dict, side: str, *, execute: bool) -> dict:
    folder = task["子文件夹名称"]
    paths = side_paths(parent, folder, side)
    entry: dict = {"folder": folder, "side": side, "ok": False}
    if not paths["exitcode"].exists():
        entry["error"] = "这一侧还没有跑完"
        return entry
    exit_code = int(paths["exitcode"].read_text(encoding="utf-8").strip() or "-1")
    summary = summarize_stream(paths["stream"])
    entry.update({"exit_code": exit_code, "stream": summary})
    if not execute:
        entry["dry_run"] = True
        return entry

    container = C.container_name(folder, side)
    trace_dir = paths["trace"].parent
    trace_dir.mkdir(parents=True, exist_ok=True)
    copied = C.run_command([
        C.docker_binary(), "cp",
        f"{container}:/home/node/.claude/projects/-workspace/.",
        str(paths["runs"] / "container-traces"),
    ], timeout=300)
    if copied.returncode != 0:
        entry["error"] = f"导出轨迹失败: {(copied.stderr or copied.stdout).strip()[:200]}"
        return entry

    session_id = summary.get("session_id", "")
    source = paths["runs"] / "container-traces" / f"{session_id}.jsonl"
    if not source.exists():
        candidates = sorted((paths["runs"] / "container-traces").glob("*.jsonl"))
        if len(candidates) == 1:
            source = candidates[0]
            session_id = session_id or source.stem
        else:
            entry["error"] = f"容器里找不到与会话 {session_id or '(空)'} 对应的轨迹"
            return entry
    source.replace(paths["trace"])
    paths["session_id"].write_text(session_id, encoding="utf-8")
    entry["session_id"] = session_id
    entry["trace"] = str(paths["trace"])

    expected_model = str(load_side_state(parent, folder, side).get("model") or "").strip()
    observed_models = trace_models(paths["trace"])
    entry["models"] = observed_models
    if expected_model and observed_models and any(model != expected_model for model in observed_models):
        entry["error"] = (
            f"轨迹模型与 {side} 侧配置不一致：期望 {expected_model}，"
            f"实际 {'、'.join(observed_models)}")
        return entry
    if expected_model and not observed_models:
        entry["error"] = f"轨迹里没有记录模型，无法确认 {side} 侧用的是 {expected_model}"
        return entry

    literal = trace_literal_prompt(paths["trace"]) or stream_literal_prompt(paths["stream"])
    expected = C.prompt_for_side(task).strip()
    entry["prompt_matches"] = (literal.strip() == expected)
    save_side_state(parent, folder, side, {
        "status": "collected", "exit_code": exit_code, "session_id": session_id,
        "trace": str(paths["trace"]), "model": expected_model or C.LEGACY_MODEL_NAME,
        "collected_at": C.now_iso(),
    })
    entry["ok"] = True
    return entry


# ---------------------------------------------------------------- 提交推送

def commit_side(parent: Path, task: dict, side: str, *, execute: bool) -> dict:
    """把这一侧的产物提交到本地，状态落 `ready`（等对侧跑完再一起推）。

    为什么要拆开：远端分支是同一仓库里的公开分支（A/B），容器又能匿名访问 GitHub，
    所以"谁先跑完谁先推"会让还在跑的对面那一侧能 `git ls-remote` 读到先完成那侧的答案。
    两侧都落地以后再推，这条通道就关上了。真正推送在 `push_side` / `flush_task_push`。
    """
    folder = task["子文件夹名称"]
    manifest = C.load_manifest(parent)
    repo_entry = next((t for t in manifest.get("tasks", []) if t.get("folder") == folder), {})
    branch = manifest.get(f"branch_{side.lower()}") or side
    base_commit = manifest.get("base_commit", "")
    workspace = C.task_paths(parent, folder)[f"workspace{side}"]
    out: dict = {"folder": folder, "side": side, "branch": branch, "ok": False}

    status = C.git_status(workspace)
    if not status:
        out["error"] = "没有任何代码变更，属于无效轮，应重跑"
        out["invalid_round"] = "no_changes"
        return out
    suspicious = [line for line in status.splitlines() if C.is_artifact_path(line)]
    out["suspicious_paths"] = suspicious
    if not execute:
        out["dry_run"] = True
        out["plan"] = f"git add -A → commit → push origin HEAD:{branch} → 回读校验"
        return out

    C.git(workspace, "add", "-A")
    staged = C.git(workspace, "diff", "--cached", "--name-only")
    blocked = [path for path in staged.splitlines() if C.is_artifact_path(path)]
    if blocked:
        for path in blocked:
            C.run_command(["git", "-C", str(workspace), "reset", "-q", "--", path])
        staged = C.git(workspace, "diff", "--cached", "--name-only")
        out["excluded_artifacts"] = blocked
    if not staged:
        out["error"] = "暂存区为空，属于无效轮，应重跑"
        out["invalid_round"] = "no_changes"
        out["note"] = "排除构建产物后没有剩下任何改动" if blocked else ""
        return out
    # 体积闸门：1.9 GB 的 .tools 那次让 .git 涨到 1.4 GB，push 变成 180 秒超时。
    # 与其拿几小时去撞 GitHub，不如当场拦下来说清楚。
    max_files, max_bytes = C.artifact_limits()
    changed = staged.splitlines()
    total_bytes = 0
    for path in changed:
        try:
            total_bytes += (workspace / path).stat().st_size
        except OSError:
            continue
    if len(changed) > max_files or total_bytes > max_bytes:
        out["error"] = (
            f"产物快照过大：{len(changed)} 个文件 / {total_bytes / 1048576:.1f} MB，"
            f"上限 {max_files} 个 / {max_bytes / 1048576:.0f} MB；"
            "多半是把依赖或工具目录提交进来了，先补 .gitignore 再重跑这一侧")
        out["invalid_round"] = "too_large"
        out["changed_files"] = len(changed)
        out["changed_bytes"] = total_bytes
        return out
    session_id = (side_paths(parent, folder, side)["session_id"].read_text(encoding="utf-8").strip()
                  if side_paths(parent, folder, side)["session_id"].exists() else "")
    C.git(workspace, "commit", "-m", f"{side}: {folder} {session_id}".strip())
    sha = C.git_head(workspace)
    parent_sha = C.git_parent(sha, workspace)
    out.update({"commit": sha, "parent": parent_sha, "files": staged.splitlines()})
    if base_commit and parent_sha != base_commit:
        out["error"] = f"产物快照的父提交 {parent_sha} 不等于基准提交 {base_commit}"
        return out
    out["ok"] = True
    out["repo_url"] = repo_entry.get("repo_url", "").rstrip("/")
    save_side_state(parent, folder, side, {
        "status": "ready", "commit": sha, "branch": branch,
        "ready_at": C.now_iso(),
    })
    return out


def push_side(parent: Path, task: dict, side: str, *, execute: bool,
              commit: str = "", note: str = "") -> dict:
    """把已经落在本地的这一侧产物推到远端分支，并回读校验。"""
    folder = task["子文件夹名称"]
    manifest = C.load_manifest(parent)
    repo_entry = next((t for t in manifest.get("tasks", []) if t.get("folder") == folder), {})
    branch = manifest.get(f"branch_{side.lower()}") or side
    base_commit = manifest.get("base_commit", "")
    workspace = C.task_paths(parent, folder)[f"workspace{side}"]
    sha = commit or load_side_state(parent, folder, side).get("commit", "") or C.git_head(workspace)
    out: dict = {"folder": folder, "side": side, "branch": branch, "commit": sha, "ok": False}
    if not sha:
        out["error"] = "本地没有可推的提交，先跑这一侧"
        return out
    if not execute:
        out["dry_run"] = True
        out["plan"] = f"push origin {sha[:10]}:{branch} → 回读校验"
        return out
    pushed = push_head(workspace, branch, sha, base_commit=base_commit)
    if not pushed.get("ok"):
        out["error"] = pushed["error"]
        return out
    repo_url = repo_entry.get("repo_url", "").rstrip("/")
    out.update({
        "remote_sha": pushed["remote_sha"],
        "permalink": f"{repo_url}/commit/{sha}" if repo_url else "",
        "ok": True,
    })
    if pushed.get("forced"):
        # 远端原本是本任务上一轮的快照，这一版按 --force-with-lease 覆盖了它
        out["forced"] = True
        out["replaced_remote_sha"] = pushed.get("replaced", "")
    save_side_state(parent, folder, side, {
        "status": "pushed", "commit": sha, "branch": branch,
        "permalink": out["permalink"], "pushed_at": C.now_iso(),
    })
    if note:
        out["note"] = note
    return out


def commit_and_push(parent: Path, task: dict, side: str, *, execute: bool) -> dict:
    """提交并立刻推送（单侧语义，保留给显式推送与老调用点）。"""
    out = commit_side(parent, task, side, execute=execute)
    if not out.get("ok"):
        return out
    pushed = push_side(parent, task, side, execute=execute, commit=out.get("commit", ""))
    merged = {**out, **pushed}
    merged["files"] = out.get("files", [])
    return merged


def flush_task_push(parent: Path, task: dict, *, execute: bool = True,
                    force: bool = False, note: str = "") -> list[dict]:
    """两侧都落地以后一起推；`force=True` 时不等对侧（显式人工放行）。

    每侧先由 `commit_side` 落本地提交（状态 ready），这里是唯一的推送入口：
    对侧状态是 ready 或 pushed 才推；对侧还没跑完就原地等，等它落地的那一刻
    由它那一边的收尾再调一次本函数，两侧同时推上去。
    """
    folder = task["子文件夹名称"]
    lock_path = C.task_paths(parent, folder)["runs"] / "push.lock"
    lock = C.acquire_lock(lock_path, label=f"{folder} push")
    if not lock.get("ok"):
        return [{"folder": folder, "ok": False, "stage": "lock",
                 "error": f"另一个进程正在推这一条（pid {lock.get('pid')}）"}]
    try:
        states = {side: (load_side_state(parent, folder, side).get("status", "")
                         or "未跑") for side in C.SIDES}
        if not any(state == "ready" for state in states.values()):
            return []
        if not force:
            for side, state in states.items():
                if state == "ready":
                    peer = "B" if side == "A" else "A"
                    if states[peer] not in ("ready", "pushed"):
                        # 对侧还没落地：原地等，这是这套流程要的效果
                        return []
        results: list[dict] = []
        for side in C.SIDES:
            state = load_side_state(parent, folder, side).get("status", "")
            if state != "ready":
                continue
            result = push_side(parent, task, side, execute=execute, note=note)
            result["flushed"] = True
            results.append(result)
        return results
    finally:
        C.release_lock(lock_path)


def read_remote_sha(workspace: Path, branch: str) -> dict:
    """回读远端分支 SHA，把"读失败"和"分支确实不存在"分开。

    2026-09-19 实测：push 成功之后一次 ls-remote 读回空输出（网络抖动），旧逻辑
    直接判"回读校验失败"；之后本地被重置、远端已经前进，再推全被 non-fast-forward
    拒绝，一条数据卡到 deferred，白烧一个多小时。所以读失败要重试，只有真读到空
    才算分支不存在。
    """
    errors: list[str] = []
    for delay in (0, 2, 5, 10):
        if delay:
            time.sleep(delay)
        result = C.run_command(["git", "-C", str(workspace), "ls-remote", "--heads",
                                "origin", f"refs/heads/{branch}"], timeout=120)
        if result.returncode != 0:
            errors.append((result.stderr or result.stdout).strip()[:200])
            continue
        text = result.stdout.strip()
        if text:
            return {"ok": True, "sha": text.split()[0]}
        # 空输出：可能真的没有这条分支，也可能这次读失败，换全量列表再确认一次
        everything = C.run_command(["git", "-C", str(workspace), "ls-remote", "origin"],
                                   timeout=120)
        if everything.returncode != 0:
            errors.append((everything.stderr or everything.stdout).strip()[:200])
            continue
        for line in everything.stdout.splitlines():
            if line.strip().endswith(f"refs/heads/{branch}"):
                return {"ok": True, "sha": line.split()[0]}
        return {"ok": True, "sha": ""}
    return {"ok": False, "error": "；".join(errors[-2:])[:300] or "回读不到远端"}


def _remote_is_our_snapshot(workspace: Path, branch: str, base_commit: str) -> bool:
    """远端这条分支是不是本任务自己上一轮的产物快照：取回来看它的父提交。"""
    fetched = C.run_command(["git", "-C", str(workspace), "fetch", "--quiet", "origin",
                             f"refs/heads/{branch}"], timeout=180)
    if fetched.returncode != 0:
        return False
    parent = C.run_command(["git", "-C", str(workspace), "rev-parse", "FETCH_HEAD^"],
                           timeout=60)
    return parent.returncode == 0 and parent.stdout.strip() == base_commit


def force_update_snapshot(workspace: Path, branch: str, expected_sha: str,
                          base_commit: str) -> dict:
    """远端分支已经领先时，覆盖本任务自己的旧快照。

    只允许在"远端那一条也是从同一个基准提交拉出来的产物快照"时覆盖，
    并且用 `--force-with-lease=<ref>:<sha>` 钉住刚读到的值：别人在这期间动过分支就拒绝。
    """
    if not expected_sha:
        return {"ok": False, "error": "远端分支没有可用的 SHA，不能安全覆盖"}
    if not base_commit or not _remote_is_our_snapshot(workspace, branch, base_commit):
        return {"ok": False, "error": "远端分支已经领先，且看起来不是本任务自己的产物快照，不覆盖"}
    pushed = C.run_command(["git", "-C", str(workspace), "push",
                            f"--force-with-lease=refs/heads/{branch}:{expected_sha}",
                            "origin", f"HEAD:{branch}"], timeout=300)
    if pushed.returncode != 0:
        return {"ok": False,
                "error": f"覆盖旧快照失败: {(pushed.stderr or pushed.stdout).strip()[:300]}"}
    remote = read_remote_sha(workspace, branch)
    if not remote.get("ok"):
        return {"ok": False, "readback_failed": True,
                "error": f"覆盖已发出但回读失败（先别重推）: {remote.get('error')}"}
    return {"ok": True, "remote_sha": remote.get("sha", ""), "forced": True,
            "replaced": expected_sha}


def push_head(workspace: Path, branch: str, sha: str, *, base_commit: str = "") -> dict:
    """push + 回读比对远端 SHA，失败只返回错误，不抛。"""
    existing = read_remote_sha(workspace, branch)
    if existing.get("ok") and existing.get("sha") == sha:
        # 远端已经是这一版：上一次推送其实成功了，只是回读没读到，别再推一次
        return {"ok": True, "remote_sha": sha, "already_delivered": True}

    dry = C.run_command(["git", "-C", str(workspace), "push", "--dry-run", "origin", f"HEAD:{branch}"],
                        timeout=180)
    dry_text = (dry.stderr or dry.stdout).strip()
    if dry.returncode != 0:
        if "fetch first" in dry_text or "non-fast-forward" in dry_text or "stale info" in dry_text:
            replaced = existing.get("sha", "") if existing.get("ok") else ""
            return force_update_snapshot(workspace, branch, replaced, base_commit)
        return {"ok": False, "error": f"push 预检失败: {dry_text[:300]}"}

    last_error = ""
    for delay in (3, 6, 12):
        pushed = C.run_command(["git", "-C", str(workspace), "push", "origin", f"HEAD:{branch}"],
                               timeout=180)
        if pushed.returncode == 0:
            break
        last_error = (pushed.stderr or pushed.stdout).strip()[:300]
        time.sleep(delay)
    else:
        if "fetch first" in last_error or "non-fast-forward" in last_error:
            replaced = existing.get("sha", "") if existing.get("ok") else ""
            return force_update_snapshot(workspace, branch, replaced, base_commit)
        return {"ok": False, "error": f"push 失败（重试 3 次）: {last_error}"}

    # 推送已经发出去了：这里再读不到也不能当成"推送失败"，否则重推会撞 non-fast-forward
    remote = read_remote_sha(workspace, branch)
    if not remote.get("ok"):
        return {"ok": False, "readback_failed": True,
                "error": f"推送已发出但回读失败（先别重推，稍后复核即可）: {remote.get('error')}"}
    if remote.get("sha") != sha:
        return {"ok": False, "remote_sha": remote.get("sha", ""),
                "error": f"回读校验失败：远端 {remote.get('sha') or '(空)'} 与本地 {sha} 不一致"}
    return {"ok": True, "remote_sha": remote.get("sha", "")}


def push_only(parent: Path, task: dict, side: str, *, execute: bool = True) -> dict:
    """模型那一轮已经跑完并且提交过，只把推送重做一遍，不重跑模型。"""
    folder = task["子文件夹名称"]
    manifest = C.load_manifest(parent)
    branch = manifest.get(f"branch_{side.lower()}") or side
    base_commit = manifest.get("base_commit", "")
    workspace = C.task_paths(parent, folder)[f"workspace{side}"]
    out: dict = {"folder": folder, "side": side, "branch": branch, "ok": False}
    head = C.git_head(workspace) if (workspace / ".git").exists() else ""
    if not head or head == base_commit:
        out["error"] = "工作区里没有可推送的提交，属于无效轮，应重跑"
        out["invalid_round"] = "no_changes"
        return out
    if not execute:
        out.update({"dry_run": True, "commit": head, "plan": "重推已有提交并回读校验"})
        return out
    pushed = push_head(workspace, branch, head, base_commit=base_commit)
    if not pushed.get("ok"):
        out["error"] = pushed["error"]
        return out
    repo_url = _repo_url(manifest, folder).rstrip("/")
    out.update({"commit": head, "remote_sha": pushed["remote_sha"], "ok": True,
                "permalink": f"{repo_url}/commit/{head}" if repo_url else ""})
    save_side_state(parent, folder, side, {
        "status": "pushed", "commit": head, "branch": branch,
        "permalink": out["permalink"], "pushed_at": C.now_iso(),
    })
    return out


# ---------------------------------------------------------------- 子命令

def _side_units(tasks: list[dict], sides: tuple[str, ...]) -> list[tuple[dict, str]]:
    return [(task, side) for task in tasks for side in sides]


def drain_path(parent: Path) -> Path:
    return Path(parent) / "runs" / DRAIN_FILE_NAME


def drain_requested(parent: Path) -> bool:
    return drain_path(parent).exists()


def task_number_sort_key(task: dict) -> tuple[int, int]:
    """按编号升序调度；编号缺失或非法时放到末尾，并保持原相对顺序。"""
    try:
        return 0, int(task.get("编号"))
    except (TypeError, ValueError):
        return 1, 0


def ordered_tasks(tasks: list[dict]) -> list[dict]:
    return sorted(tasks, key=task_number_sort_key)


def selected_sides(args) -> tuple[str, ...]:
    """这一轮跑哪几侧：默认两侧；`--side A|B` 只跑一侧（重跑单侧解套用）。"""
    requested = str(getattr(args, "side", "") or "both").strip().upper()
    return (requested,) if requested in C.SIDES else C.SIDES


def _q(text: str) -> str:
    return "'" + str(text).replace("'", "'\\''") + "'"


def cmd_status(args) -> None:
    parent = Path(args.parent).expanduser().resolve()
    if getattr(args, "watch", False):
        return watch_status(parent, args)
    tasks = C.select_tasks(parent, C.parse_range(args.range) if args.range else None)
    report = []
    for task in tasks:
        folder = task["子文件夹名称"]
        item = {
            "编号": task["编号"], "folder": folder, "任务类型": task["任务类型"],
            "跳过": C.is_skipped(task),
        }
        for side in C.SIDES:
            side_state = load_side_state(parent, folder, side)
            sp = side_paths(parent, folder, side)
            item[f"{side}_status"] = side_state.get("status", "未跑")
            item[f"{side}_exit"] = (int(sp["exitcode"].read_text().strip())
                                    if sp["exitcode"].exists() else None)
            item[f"{side}_session"] = side_state.get("session_id", "")
            item[f"{side}_commit"] = side_state.get("commit", "")
            item[f"{side}_recording"] = (C.side_dir(parent, folder, side, "records") / "recording.mp4").exists()
            item[f"{side}_attempts"] = len(load_attempts(parent, folder, side))
            item[f"{side}_minutes"] = round(
                sum(float(rec.get("seconds") or 0.0)
                    for rec in load_attempts(parent, folder, side)) / 60, 1)
            item[f"{side}_reason"] = side_state.get("reason", "")
        report.append(item)
    ready, version = C.docker_ready()
    C.print_json({
        "parent": str(parent),
        "docker_ready": ready,
        "docker_server": version,
        "image": args.image,
        "max_parallel": args.parallel,
        "gateway_pressure": C.read_json(pressure_path(parent), {}) or {},
        "tasks": report,
        "skipped": [r["编号"] for r in report if r["跳过"]],
    })


def status_line(parent: Path, task: dict, hb_running: dict[str, dict]) -> str:
    """一行一个侧：状态、第几轮、跑了多久、空闲多久。"""
    folder = task["子文件夹名称"]
    cells = []
    for side in C.SIDES:
        key = unit_key(task, side)
        state = load_side_state(parent, folder, side)
        status = state.get("status", "未跑")
        live = hb_running.get(key) or {}
        if live:
            status = f"running(第{live.get('attempt', '?')}轮)"
        extra = ""
        if live:
            extra = f"{live.get('elapsed', 0)}s/空闲{live.get('idle', 0)}s"
        elif state.get("reason"):
            extra = str(state["reason"])[:28]
        cells.append(f"{side}:{status}{(' ' + extra) if extra else ''}")
    return f"{task['编号']:>3} {folder:<26} " + " | ".join(cells)


def watch_status(parent: Path, args) -> None:
    """终端里盯着看：谁在跑、跑到哪、谁被 defer 了。Ctrl-C 退出。"""
    interval = max(5, int(getattr(args, "interval", 20) or 20))
    print(f"[status --watch] {parent}，每 {interval} 秒刷新一次，Ctrl-C 退出", flush=True)
    try:
        while True:
            tasks = [t for t in C.select_tasks(parent, C.parse_range(args.range) if args.range else None)
                     if not C.is_skipped(t)]
            heartbeat = C.read_json(heartbeat_path(parent), {}) or {}
            running = {item.get("folder", "") + "-" + item.get("side", ""): item
                       for item in (heartbeat.get("running") or [])}
            if sys.stdout.isatty():
                print("\033[2J\033[H", end="")
            pressure = (heartbeat.get("gateway") or C.read_json(pressure_path(parent), {}) or {})
            pressure_text = ""
            if pressure:
                def _clock(value) -> str:
                    try:
                        stamp = float(value or 0)
                    except (TypeError, ValueError):
                        return "-"
                    return time.strftime("%H:%M", time.localtime(stamp)) if stamp else "-"

                pressure_text = (f" 网关并发 {pressure.get('parallel', '?')}"
                                 f"/{pressure.get('base_parallel', '?')}（整机基准）")
                if pressure.get("cli_parallel"):
                    pressure_text += f" 本项目上限 {pressure['cli_parallel']}"
                pressure_text += f"（限流 {pressure.get('throttle_hits', 0)} 次"
                if pressure.get("downgrades_skipped"):
                    pressure_text += f"，去重挡下 {pressure['downgrades_skipped']} 次"
                if pressure.get("limit"):
                    pressure_text += f"，key 上限 {pressure['limit']}"
                pressure_text += "）"
                if pressure.get("spike_active"):
                    pressure_text += (f" 冲顶试探中（试探前 {pressure.get('spike_from', '?')}，"
                                      f"到 {_clock(pressure.get('spike_until'))}）")
                elif pressure.get("next_spike_at"):
                    pressure_text += (f" 下次冲顶试探 {_clock(pressure.get('next_spike_at'))}"
                                      f"（已失败 {pressure.get('spike_failures', 0)} 次）")
                if pressure.get("probe_ok_streak"):
                    pressure_text += f" 健康探针连续 {pressure['probe_ok_streak']} 次通过"
            print(f"== {C.now_iso()} 在跑 {len(running)} 侧 "
                  f"已用 {heartbeat.get('elapsed', 0)}s "
                  f"deferred {len(heartbeat.get('deferred') or [])}{pressure_text} ==", flush=True)
            for task in tasks:
                print(status_line(parent, task, running), flush=True)
            if heartbeat.get("deferred"):
                print(f"deferred: {heartbeat['deferred']}", flush=True)
            reason_todo = C.read_json(Path(parent) / "runs" / "reason-todo.json", {}) or {}
            if reason_todo.get("pending"):
                print(f"待写理由: {[item['folder'] for item in reason_todo['pending']]}", flush=True)
            time.sleep(interval)
    except KeyboardInterrupt:
        print("[status --watch] 退出", flush=True)


def cmd_seed(args) -> None:
    parent = Path(args.parent).expanduser().resolve()
    manifest = C.load_manifest(parent)
    base_commit = manifest.get("base_commit", "")
    tasks = C.select_tasks(parent, C.parse_range(args.range) if args.range else None)
    results = []
    for task in tasks:
        folder = task["子文件夹名称"]
        if C.is_skipped(task):
            results.append({"编号": task["编号"], "folder": folder, "skipped": True})
            continue
        paths = C.task_paths(parent, folder)
        entry = {"编号": task["编号"], "folder": folder}
        try:
            for side in C.SIDES:
                if not args.execute:
                    entry[side] = f"将把 origin{side} 铺到 workspace{side} 并校验 {base_commit[:12]}"
                    continue
                info = C.seed_workspace(
                    paths[f"origin{side}"], paths[f"workspace{side}"], base_commit,
                    _repo_url(manifest, folder),
                )
                save_side_state(parent, folder, side, {"status": "seeded", "seeded_at": C.now_iso()})
                entry[side] = info["head"][:12]
        except C.GsbError as exc:
            entry["error"] = str(exc)
        results.append(entry)
    C.print_json({"parent": str(parent), "execute": args.execute, "results": results})


def _repo_url(manifest: dict, folder: str) -> str:
    entry = next((t for t in manifest.get("tasks", []) if t.get("folder") == folder), {})
    return entry.get("repo_url", "")


def unit_key(task: dict, side: str) -> str:
    return f"{task['子文件夹名称']}-{side}"


def run_attempt(parent: Path, task: dict, side: str, args, attempt: int, *, post: bool,
                timeout: int, board: ProgressBoard | None = None, mode: str = "run",
                slots: ClaudeSlots | None = None) -> dict:
    """跑一轮，不负责重试也不负责排队。

    mode="run" 正常跑一轮 claude；mode="push" 只把已有的提交重推一遍，不重跑模型。
    返回里的 ok / verdict / seconds / kind / fingerprint 是调度器的判据。
    `slots` 是模型并发槽位：由调度器在提交前拿好，这一轮模型跑完（wait_side 返回）
    就立刻归还，后面的收轨迹与推送不再占用模型并发。
    """
    folder = task["子文件夹名称"]
    started = time.time()
    if mode == "push":
        # 重推也走"两侧都落地才推"这条口子：直接在单侧 push HEAD 会让先完成的一侧
        # 抢先出现在远端，正是这次要堵的通道。
        flushed = flush_task_push(parent, task, execute=True)
        record = {"attempt": attempt, "mode": "push", "flush": flushed,
                  "seconds": round(time.time() - started, 1),
                  "pushed_sides": [item["side"] for item in flushed if item.get("ok")]}
        mine = next((item for item in flushed if item.get("side") == side), None)
        state = load_side_state(parent, folder, side)
        record["push"] = mine or {"folder": folder, "side": side, "ok": False,
                                  "error": f"本地没有待推的提交（状态 {state.get('status', '未跑')}）"}
        if mine and mine.get("ok"):
            record.update({"ok": True, "verdict": "pushed",
                           "commit": mine.get("commit"), "permalink": mine.get("permalink")})
        elif state.get("status") == "ready":
            # 这一侧已落地，只是对侧还没跑完：等着，不算失败
            record.update({"ok": True, "verdict": "ready"})
        else:
            record.update({"ok": False, "verdict": "push_failed"})
        if not record["ok"]:
            kind, fingerprint = classify_failure(record, {}, "")
            record.update({"kind": kind, "fingerprint": fingerprint,
                           "error": (record.get("push") or {}).get("error", "")})
        return record

    key_file = C.require_key_file(args.key_file)
    paths = C.task_paths(parent, folder)
    manifest = C.load_manifest(parent)
    base_commit = manifest.get("base_commit", "")
    repo_url = _repo_url(manifest, folder)

    # 归档原始证据后，先销毁整只旧容器再铺工作区。旧容器里的 node/vite 等后台
    # 子进程不会因杀 claude 而退出；保留容器再 rsync，会让旧进程继续持有上一轮
    # 内存代码并监听端口，下一轮就能把它当参考实现，形成跨 attempt 答案泄漏。
    # 因此隔离边界必须落在容器层，而不是单杀 claude 或清几个目录。
    pushed_before = load_side_state(parent, folder, side).get("status") == "pushed"
    settled, archived = {}, ""
    if has_leftover_evidence(side_paths(parent, folder, side)):
        settled = settle_previous_attempt(parent, folder, side)
        archived = archive_attempt(
            parent, folder, side,
            keys=("stream", "stderr", "exitcode", "session_id")
            if pushed_before else ("stream", "stderr", "exitcode", "session_id", "trace"))
    container_reset = C.remove_container(C.container_name(folder, side))
    C.seed_workspace(paths[f"origin{side}"], paths[f"workspace{side}"], base_commit, repo_url)
    save_side_state(parent, folder, side, {
        "folder": folder, "side": side, "number": task["编号"], "status": "seeded",
        "seeded_at": C.now_iso(), "attempt": attempt,
    })
    record: dict = {
        "attempt": attempt,
        "mode": "run",
        "archived": archived,
        "settled": settled,
        "container_reset": container_reset,
    }
    slot_held = slots is not None

    def release_slot_for_gateway_wait() -> None:
        nonlocal slot_held
        if slots is not None and slot_held:
            slots.release(side)
            slot_held = False
            record["gateway_slot_released"] = int(record.get("gateway_slot_released") or 0) + 1

    def reclaim_slot_after_gateway() -> bool:
        nonlocal slot_held
        if slots is None or slot_held:
            return True
        while slots.acquire_status(side=side, machine_limit=slots.limit)[0] != "ok":
            time.sleep(5)
        slot_held = True
        record["gateway_slot_reacquired"] = int(record.get("gateway_slot_reacquired") or 0) + 1
        return True

    hook = None
    if board:
        board.set(folder, side, {"attempt": attempt, "phase": "running", "started_at": C.now_iso(),
                                 "elapsed": 0, "idle": 0, "tool_uses": 0, "retries": 0})

        def hook(snapshot: dict, _folder: str = folder, _side: str = side,
                 _attempt: int = attempt) -> None:
            board.patch(_folder, _side, {"phase": "running", "attempt": _attempt, **snapshot})

    try:
        launch = launch_side(parent, task, side, image=args.image, key_file=key_file)
        record.update(launch)
        print(f"[{folder}-{side}] 第 {attempt} 轮起跑 {C.now_iso()}", flush=True)
        finished = wait_side_with_gateway_recovery(
            parent, task, side, timeout=timeout,
            since=launch.get("launched_at"),
            stall_seconds=max(0, args.stall_minutes) * 60,
            tool_stall_seconds=max(0, args.stall_minutes) * 60 * 2,
            retry_budget=max(0, args.retry_budget), progress_hook=hook, args=args,
            on_gateway_wait=release_slot_for_gateway_wait,
            on_gateway_resume=reclaim_slot_after_gateway,
        )
        grace = timeout_grace_seconds(finished, post=post)
        if grace:
            # 到点掐掉时如果这一侧还在出进展，给它一次宽限：整侧重跑一次平均要
            # 25 分钟以上，宽限 15 分钟更划算。只宽限一次，超时判定仍然有界。
            record["timeout_grace"] = {"seconds": grace,
                                       "idle_at_deadline": (finished.get("progress") or {}).get("idle")}
            print(f"[{folder}-{side}] 撞到一轮上限但还在出进展（空闲 "
                  f"{(finished.get('progress') or {}).get('idle')}s），"
                  f"宽限 {grace // 60} 分钟再等一次", flush=True)
            finished = wait_side_with_gateway_recovery(
                parent, task, side, timeout=grace,
                since=launch.get("launched_at"),
                stall_seconds=max(0, args.stall_minutes) * 60,
                tool_stall_seconds=max(0, args.stall_minutes) * 60 * 2,
                retry_budget=max(0, args.retry_budget), progress_hook=hook, args=args,
                on_gateway_wait=release_slot_for_gateway_wait,
                on_gateway_resume=reclaim_slot_after_gateway,
            )
    finally:
        if slots is not None and slot_held:
            # 模型跑完了（或者这一轮炸了）：收轨迹、提交、推送都走网络，
            # 不该继续占着模型并发。异常路径也要还，否则槽位会漏。
            slots.release(side)
    record.update(finished)
    record["seconds"] = round(time.time() - started, 1)

    if finished.get("exit_code") is None:
        record["leftover_kill"] = C.kill_side_claude(C.container_name(folder, side))
        if finished.get("stalled"):
            record["verdict"] = "stalled"
        elif finished.get("gateway_degraded"):
            record["verdict"] = "gateway_degraded"
        else:
            record["verdict"] = "timeout"
        print(f"[{folder}-{side}] 第 {attempt} 轮中止：{record['verdict']} "
              f"{finished.get('progress')}", flush=True)
    elif finished.get("exit_code") != 0:
        record["verdict"] = "environment_failed"
    elif not post:
        record.update({"verdict": "ran", "ok": True})
    else:
        collected = collect_side(parent, task, side, execute=True)
        record["collect"] = collected
        if not collected.get("ok"):
            record["verdict"] = "collect_failed"
        else:
            t2_problems = trace_safety_problems(side_paths(parent, folder, side)["trace"])
            if t2_problems:
                record["t2_safety"] = t2_problems
                record["verdict"] = "t2_risk"
                print(f"[{folder}-{side}] 轨迹命中 T2 风险，"
                      f"在提交和录屏前重跑：{t2_problems[0].get('说明', '')[:160]}",
                      flush=True)
            else:
                committed = commit_side(parent, task, side, execute=True)
                record["commit_local"] = committed
                if not committed.get("ok"):
                    record["push"] = committed
                    if committed.get("invalid_round") == "no_changes":
                        record["verdict"] = "no_changes"
                        save_side_state(parent, folder, side,
                                        {"status": "no_changes", "attempt": attempt})
                    else:
                        # 提交本身就失败（产物过大、父提交不对、git 报错）：重推没有意义，
                        # 归到 model 类重跑这一侧，别去走 push 重试。
                        record["verdict"] = "commit_failed"
                else:
                    # 两侧都落地以后才推：先跑完的一侧不再抢先出现在远端分支上
                    flushed = flush_task_push(parent, task, execute=True)
                    record["flush"] = flushed
                    record["pushed_sides"] = [item["side"] for item in flushed if item.get("ok")]
                    mine = next((item for item in flushed if item.get("side") == side), None)
                    record["push"] = mine if mine is not None else committed
                    if mine is None:
                        # 对侧还在跑：这一侧已经落到本地（状态 ready），等它一起推
                        record.update({"verdict": "ready", "ok": True,
                                       "commit": committed.get("commit")})
                    elif mine.get("ok"):
                        record.update({"verdict": "pushed", "ok": True,
                                       "commit": mine.get("commit"),
                                       "permalink": mine.get("permalink")})
                    else:
                        record["verdict"] = "push_failed"

    if not record.get("ok"):
        # stream 在侧目录下，不在 task_paths 里；直接用 task_paths 取会 KeyError，
        # 把每一次失败都误判成 crashed|KeyError。
        stream_path = side_paths(parent, folder, side)["stream"]
        tail = stream_tail(stream_path)
        kind, fingerprint = classify_failure(record, finished, tail)
        kind, fingerprint, tail, note = late_infra_marker(
            record, finished, stream_path, tail, kind, fingerprint)
        if note:
            record["reclassified"] = note
            print(f"[{folder}-{side}] 失败归类修正：{note}", flush=True)
        record.update({"kind": kind, "fingerprint": fingerprint})
        if kind == "throttle":
            record["gateway_limit"] = C.rate_limit_from_text(tail)
    if board:
        board.drop(folder, side)
    return record


def probe_gateway_quick(args) -> dict:
    """暂停期间的探活：发一次**真实生成**，别拿 1 token 探针糊弄。

    2026-09-21 实测：账号 TPM 打满时，1 token 的探针照样 200，而真实请求持续 504。
    用 1 token 探针判"网关已恢复"，13 次暂停里有 11 次只探一次就放行，暂停实际只花了
    几秒，等于没暂停。这里改成一次几十 token 的生成（PROBE_TOKENS），并且仍然要求
    连续通过 INFRA_PROBE_OK_STREAK 次才放行。
    """
    try:
        key_file = C.require_key_file(args.key_file)
    except C.GsbError as exc:
        return {"ok": False, "reason": "key 文件有问题", "detail": str(exc)}
    return C.check_gateway(key_file, args.image, timeout=90,
                           max_tokens=PROBE_TOKENS,
                           prompt="reply with the single word ok")


def resume_action(probe: dict, *, cause: str, ok_streak: int, now: float,
                  until: float, streak_required: int | None = None) -> tuple[str, int]:
    """暂停期间探活之后往哪走：返回 (动作, 新的连续通过次数)。

    动作：
      wait            继续暂停（还没连续通过，或者还没冻够时间）
      resume          探活连续通过，恢复正常并发
      resume_soft     探活连续通过，按当前档位恢复（因基础设施故障暂停过的；升档交给
                      健康探针与冲顶试探，不再顺手降一档）
      resume_limited  探活直接报限流：结束暂停并按降档并发继续
      give_up         冻满 INFRA_PAUSE_MAX_SECONDS，照常排队（不 mass defer）
    """
    required = INFRA_PROBE_OK_STREAK if streak_required is None else max(1, streak_required)
    if probe.get("rate_limited"):
        return "resume_limited", 0
    if probe.get("ok"):
        streak = int(ok_streak or 0) + 1
        if streak < required:
            return "wait", streak
        return ("resume_soft" if cause else "resume"), 0
    if now > until:
        return "give_up", 0
    return "wait", 0


class DownstreamRunner:
    """推送完成后滚动执行：录屏 → 事实卡 → 待写清单。

    每条侧各一个 worker：A / B 可以并行录屏，同一侧仍然严格串行，避免两个录制
    进程抢同一组端口和浏览器资源。一侧录屏失败只记下来继续下一个。
    """

    def __init__(self, parent: Path, tasks: dict, args) -> None:
        self.parent = parent
        self.tasks = tasks
        self.args = args
        self.ready: list[str] = []
        self.results: list[dict] = []
        self.reason_ready: list[dict] = []
        self._pushed: dict[str, set[str]] = {}
        self._queued: set[tuple[str, str]] = set()
        self._queues: dict[str, deque[tuple[str, str]]] = {
            side: deque() for side in C.SIDES
        }
        self._recorded_sides: dict[str, set[str]] = {}
        self._facts_done: set[str] = set()
        self._side_results: dict[tuple[str, str], dict] = {}
        # 验收队列：一侧推完就立刻按提示词对代码，必要时起服务按点验（不必等另一侧）
        self._accept_queue: deque[tuple[str, str]] = deque()
        self._accept_seen: set[tuple[str, str]] = set()
        self.accept_results: list[dict] = []
        self._lock = threading.Lock()
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._threads = {
            side: threading.Thread(target=self._loop, args=(side,), daemon=True)
            for side in C.SIDES
        }
        self._accept_thread = threading.Thread(target=self._accept_loop, daemon=True)

    def start(self) -> None:
        for thread in self._threads.values():
            thread.start()
        self._accept_thread.start()

    def stop(self, timeout: float = 1800.0) -> None:
        self._stop.set()
        self._wake.set()
        for thread in self._threads.values():
            thread.join(timeout=timeout)

    def note_pushed(self, folder: str, side: str) -> None:
        """记下这一侧已经落地，并立刻把它排进单侧下游队列。

        判定不只看本进程见过谁：延迟推送之下，对侧可能是**另一条命令**推上去的
        （例如上一轮只跑到一侧 ready、这次 resume 把另一侧补完），所以还要读一眼
        state.json，否则上一进程留下的 ready / pushed 侧会漏掉。

        录屏与页面验收都只依赖单侧 workspace，因此一侧落地就推进；事实卡等两侧
        录屏结论齐了再合并，避免最后一条把全部下游都卡在队尾。
        """
        with self._lock:
            self._pushed.setdefault(folder, set()).add(side)
            self._pushed[folder].add(side)
            key = (folder, side)
            if key not in self._accept_seen:
                self._accept_seen.add(key)
                self._accept_queue.append(key)
            ready_sides = set(self._pushed[folder])
            for other in C.SIDES:
                if other in ready_sides:
                    continue
                state = C.read_json(side_paths(self.parent, folder, other)["state"], {}) or {}
                if state.get("status") in ("ready", "pushed"):
                    ready_sides.add(other)
                    peer = (folder, other)
                    if peer not in self._accept_seen:
                        self._accept_seen.add(peer)
                        self._accept_queue.append(peer)
                    if peer not in self._queued:
                        self._queued.add(peer)
                        self._queues[other].append(peer)
            self._pushed[folder] = ready_sides
            if key not in self._queued:
                self._queued.add(key)
                self._queues[side].append(key)
        self._wake.set()

    def _accept_loop(self) -> None:
        """交付完整性验收：一侧推完就做这一侧的，代码优先、页面兜底。"""
        scripts = Path(__file__).resolve().parent
        tool = scripts / "gsb_acceptance.py"
        while True:
            with self._lock:
                item = self._accept_queue.popleft() if self._accept_queue else None
            if item is None:
                if self._stop.is_set():
                    return
                time.sleep(5)
                continue
            folder, side = item
            task = self.tasks.get(folder)
            if not task:
                continue
            number = str(task.get("编号"))
            entry: dict = {"folder": folder, "side": side}
            for command in ("audit", "accept"):
                try:
                    proc = subprocess.run(
                        [sys.executable, str(tool), command, "--parent", str(self.parent),
                         "--range", number, "--side", side, "--execute"],
                        capture_output=True, text=True, timeout=1800)
                    entry[command] = "ok" if proc.returncode == 0 else f"exit {proc.returncode}"
                    if proc.returncode != 0:
                        entry[command + "_err"] = (proc.stderr or proc.stdout)[-300:]
                except Exception as exc:  # noqa: BLE001 - 验收失败不能拖垮批次
                    entry[command] = f"failed: {str(exc)[:200]}"
                    break
            self.accept_results.append(entry)
            print(f"[integrity] {folder}-{side} 验收 {entry}", flush=True)

    def pending_reason(self) -> list[dict]:
        return list(self.reason_ready)

    def _loop(self, side: str) -> None:
        while True:
            with self._lock:
                item = self._queues[side].popleft() if self._queues[side] else None
            if item is None:
                if self._stop.is_set():
                    return
                self._wake.wait(5)
                self._wake.clear()
                continue
            folder, queued_side = item
            try:
                self._process_side(folder, queued_side)
                self._finish_folder(folder)
            except Exception as exc:  # noqa: BLE001 - 下游失败不能拖垮整批
                self.results.append({"folder": folder, "side": queued_side,
                                     "error": str(exc)[:300]})
                print(f"[downstream] {folder}-{queued_side} 处理失败："
                      f"{str(exc)[:200]}", flush=True)

    def _process_side(self, folder: str, side: str) -> None:
        import gsb_recorder as REC

        task = self.tasks[folder]
        started = time.time()
        target = C.side_dir(self.parent, folder, side, "records") / "recording.mp4"
        if target.exists() and not self.args.rerun:
            entry: dict = {"folder": folder, "side": side, "recording": "已有",
                           "seconds": 0.0}
        else:
            entry = {"folder": folder, "side": side, "recording": {}}
            prepared = None
            try:
                plan = REC.load_plan(self.parent, folder)
                if str(plan.get("setup_cmd", "")).strip() and plan.get("prepare_parallel") is not False:
                    prepared = REC.prepare_side(
                        self.parent, task, side, plan,
                        setup_timeout=REC.DEFAULT_SETUP_TIMEOUT)
            except Exception as exc:  # noqa: BLE001 - 预准备失败退回录制阶段自己准备
                entry["prepare_error"] = str(exc)[:200]
                print(f"[downstream] {folder}-{side} 预准备跳过：{str(exc)[:160]}", flush=True)
            try:
                info = REC.record_side(self.parent, task, side, execute=True,
                                       prepared=prepared)
                entry["recording"] = {
                    "ok": bool(info.get("recording")),
                    "duration": (info.get("recording") or {}).get("duration"),
                    "size_ok": info.get("size_ok"),
                    "page_error": info.get("page_error", ""),
                }
            except Exception as exc:  # noqa: BLE001 - 一侧录屏失败不拖累另一侧
                entry["recording"] = f"failed: {str(exc)[:200]}"
                # 录屏失败只留 attempt，不覆盖已有的合格 recording.json 与 mp4
                REC.note_failed_attempt(self.parent, folder, side, str(exc))
                print(f"[downstream] {folder}-{side} 录屏失败：{str(exc)[:160]}", flush=True)
            entry["seconds"] = round(time.time() - started, 1)
        with self._lock:
            self._side_results[(folder, side)] = entry
            self._recorded_sides.setdefault(folder, set()).add(side)
        print(f"[downstream] {folder}-{side} 完成：{entry.get('recording')}", flush=True)

    def _finish_folder(self, folder: str) -> None:
        import gsb_facts as FACTS

        with self._lock:
            recorded = set(self._recorded_sides.get(folder) or set())
            if folder in self._facts_done or recorded < set(C.SIDES):
                return
            # 两个侧 worker 可能同时收尾；先占事实卡名额，避免重复构建。
            self._facts_done.add(folder)
        task = self.tasks[folder]
        started = time.time()
        entry: dict = {"folder": folder, "recording": {}, "facts": ""}
        for side in C.SIDES:
            side_entry = self._side_results.get((folder, side), {})
            entry["recording"][side] = side_entry.get("recording", "missing")
        try:
            facts = FACTS.build_facts(self.parent, task)
            C.write_json(C.task_paths(self.parent, folder)["verify"] / "round-1.facts.json", facts)
            entry["facts"] = "ok"
            self.reason_ready.append({"编号": task["编号"], "folder": folder})
            self._write_reason_todo()
        except Exception as exc:  # noqa: BLE001
            entry["facts"] = f"failed: {str(exc)[:200]}"
            with self._lock:
                self._facts_done.discard(folder)
        try:
            # 这一条要是理由与复核都齐了，就当场写进结果表：验收完一条写一条，
            # 不等整批跑完（没写理由时这里只是个便宜的 no-op，跳过原因会记下来）。
            import gsb_result as RES

            landed = RES.append_ready(Path(self.parent), [task["编号"]], execute=True)
            entry["result_row"] = landed["appended"] or landed["skipped"]
        except Exception as exc:  # noqa: BLE001 - 写表失败不能拖垮这一条的下游
            entry["result_row"] = f"failed: {str(exc)[:160]}"
        entry["seconds"] = round(time.time() - started, 1)
        with self._lock:
            self.results.append(entry)
        print(f"[downstream] {folder} 完成：{entry['recording']} {entry['facts']}", flush=True)

    def _write_reason_todo(self) -> None:
        """三类都列出来：缺理由 / 事实卡过期 / 被闸门拦下。"""
        import gsb_reason as R

        try:
            R.write_reason_todo(Path(self.parent), list(self.tasks.values()))
        except Exception as exc:  # noqa: BLE001 - 清单写不出来不能拖垮批次
            C.write_json(Path(self.parent) / "runs" / "reason-todo.json", {
                "updated_at": C.now_iso(),
                "pending": sorted(self.pending_reason(), key=lambda item: item["编号"]),
                "error": str(exc)[:200],
            })


def pressure_path(parent: Path) -> Path:
    return Path(parent) / "runs" / "gateway-pressure.json"


class GatewayPressure:
    """网关并发档位：撞限流就降一档，安静够久再放回去。

    2026-09-21 起档位落在**整机共享**的
    `<运行时目录>/gateway-pressure-<网关>-<key>.json`：同一把 key 的额度是整台机器
    共享的，按项目各存一份时，一个项目撞限流另一个项目照样满速起（实测 cc-01685
    记了 18 次限流、cc-01709 记了 11 次，两个文件互不知情）。项目目录下仍然同步
    一份，`status` 与老口径读得到。

    `base_parallel` 是**整机基准**：并发由整机定，不再由各项目自己传 2 或 3。
    本项目自己的 `--parallel` 只是一道上限（`capacity` 取两者较小的那个）。
    `side_parallel` 再给 A / B 分侧上限；两侧同模型后该上限恒等于整机上限，
    模型组限流直接降整机（见 `SIDES_SHARE_MODEL`），不把整机额度按侧切开。
    """

    def __init__(self, parent: Path, parallel: int, *,
                 shared_path: Path | None = None,
                 machine_parallel: int | None = None,
                 auto_parallel: bool = False,
                 parallel_ceiling: int | None = None) -> None:
        self.path = pressure_path(parent)
        self._shared_warned = False
        self.shared_path = (Path(shared_path) if shared_path is not None
                            else C.shared_pressure_path())
        try:
            stored = C.read_json(self.shared_path, None)
        except OSError:
            stored = None
        if not isinstance(stored, dict) or not stored:
            # 迁移：老版本把档位写在项目目录里，第一次跑新逻辑时继承过来
            stored = C.read_json(self.path, {}) or {}
            if stored:
                stored = {**stored, "migrated_from": str(self.path)}
        self.cli_base = max(1, int(parallel or 1))
        self.auto_parallel = bool(auto_parallel)
        self.auto_floor = 1
        if machine_parallel:
            C.write_machine_parallel(int(machine_parallel), note="由 --machine-parallel 写入")
        policy = C.read_machine_parallel()
        self.policy_parallel = policy
        requested_ceiling = int(parallel_ceiling or 0) or AUTO_PARALLEL_CEILING
        self.auto_ceiling = min(
            GATEWAY_CONCURRENCY_CEILING,
            AUTO_PARALLEL_CEILING,
            requested_ceiling,
            int(machine_parallel or policy or GATEWAY_CONCURRENCY_CEILING),
        ) if self.auto_parallel else self.cli_base
        if machine_parallel:
            self.base = max(1, int(machine_parallel))
        elif policy:
            # 整机政策优先于快照里的 base_parallel：政策是"这台机器许跑几路"，
            # 快照里的那份可能是还在跑的旧进程写回来的
            self.base = max(1, min(int(policy), GATEWAY_CONCURRENCY_CEILING))
        else:
            self.base = max(1, int(stored.get("base_parallel") or self.cli_base))
        if self.auto_parallel:
            # 新批次从默认/显式起点开始；旧快照只保留限流计数与来源，不把上次降到
            # 5 或 4 的状态带到这一轮，避免用户明确要求 5 起步却仍从旧档开跑。
            self.base = max(1, min(self.cli_base, self.auto_ceiling))
        self.level = 0 if self.auto_parallel else int(stored.get("level") or 0)
        self.level = max(0, min(self.level, len(PRESSURE_STEPS) - 1))
        self.last_throttle = float(stored.get("last_throttle") or 0.0)
        self.throttle_hits = int(stored.get("throttle_hits") or 0)
        self.successes = int(stored.get("successes") or 0)
        self.last_ramp = float(stored.get("last_ramp") or 0.0)
        # 稳定窗口：只有「并发类限流」才把它拨到当前时间（见 throttle）；
        # 网关自己吐的 5xx 只降档，不清这个时钟。老快照没有这一项就从现在起算。
        self.stable_since = float(stored.get("stable_since") or 0.0) or time.time()
        # 2026-09-30 二次调整：降档去重、健康探针与冲顶试探的现场。
        # 试探是一次进程内冲刺，新进程的 base 本来就会回到满速，所以载入时把已经
        # 过期的观察窗直接判为结束，不把上一次的试探状态带进新一轮。
        self.soft_floor = max(1, min(AUTO_SOFT_FLOOR, int(self.auto_ceiling)))
        self.last_downgrade = float(stored.get("last_downgrade") or 0.0)
        self.downgrades_skipped = int(stored.get("downgrades_skipped") or 0)
        self.probe_ok_streak = int(stored.get("probe_ok_streak") or 0)
        self.probe_failures = int(stored.get("probe_failures") or 0)
        self.last_probe = float(stored.get("last_probe") or 0.0)
        self.last_probe_ok = stored.get("last_probe_ok")
        self.next_spike_at = float(stored.get("next_spike_at") or 0.0)
        self.last_spike = float(stored.get("last_spike") or 0.0)
        self.spike_failures = int(stored.get("spike_failures") or 0)
        self.spike_passes = int(stored.get("spike_passes") or 0)
        self.last_spike_result = stored.get("last_spike_result") or ""
        self.spike_from = int(stored.get("spike_from") or 0)
        self.spike_until = float(stored.get("spike_until") or 0.0)
        self.spike_active = (bool(stored.get("spike_active"))
                             and self.spike_until > time.time())
        if self.auto_parallel:
            # 新批次的 base 已经回到满速，降档去重窗、试探时钟与观察窗都从这一轮
            # 重新起算：否则一次重启撞上的第一次 5xx 会被"去重"吃掉、不降档。
            self.last_downgrade = 0.0
            self.next_spike_at = 0.0
            self.spike_active = False
            self.spike_from = 0
            self.spike_until = 0.0
        self.limit = stored.get("limit")
        self.last_source = stored.get("last_source") or ""
        hits = stored.get("hits_by_source")
        self.hits_by_source = dict(hits) if isinstance(hits, dict) else {}
        stored_sides = stored.get("side_parallel")
        stored_sides = stored_sides if isinstance(stored_sides, dict) else {}
        self.side_parallel = {
            side: max(1, min(
                int(stored_sides.get(side) or ceiling),
                int(SIDE_PARALLEL_CEILINGS.get(side) or ceiling),
            ))
            for side, ceiling in SIDE_PARALLEL_CEILINGS.items()
        }
        if SIDES_SHARE_MODEL:
            # 两侧同模型：分侧额度不参与降档，直接钉在分侧上限。这同时会把旧快照里
            # 被按侧压低的值（实测 A=4/B=1）拉回来，避免一侧一直排不上。
            self.side_parallel = {
                side: int(SIDE_PARALLEL_CEILINGS.get(side) or self.auto_ceiling)
                for side in SIDE_PARALLEL_CEILINGS
            }
        elif self.auto_parallel:
            # 分侧额度与整机基准同口径：新批次从分侧上限起步，不把上一批降下来的
            # 侧值带进来，否则旧的 A2/B3 快照会让新的分侧上限形同虚设。
            self.side_parallel = {
                side: int(SIDE_PARALLEL_CEILINGS.get(side) or self.auto_ceiling)
                for side in SIDE_PARALLEL_CEILINGS
            }
        side_successes = stored.get("side_successes")
        side_successes = side_successes if isinstance(side_successes, dict) else {}
        self.side_successes = {
            side: max(0, int(side_successes.get(side) or 0))
            for side in SIDE_PARALLEL_CEILINGS
        }
        side_last_throttle = stored.get("side_last_throttle")
        side_last_throttle = (
            side_last_throttle if isinstance(side_last_throttle, dict) else {})
        self.side_last_throttle = {
            side: float(side_last_throttle.get(side) or 0.0)
            for side in SIDE_PARALLEL_CEILINGS
        }
        side_last_ramp = stored.get("side_last_ramp")
        side_last_ramp = side_last_ramp if isinstance(side_last_ramp, dict) else {}
        self.side_last_ramp = {
            side: float(side_last_ramp.get(side) or 0.0)
            for side in SIDE_PARALLEL_CEILINGS
        }
        side_stable = stored.get("side_stable_since")
        side_stable = side_stable if isinstance(side_stable, dict) else {}
        self.side_stable_since = {
            side: float(side_stable.get(side) or 0.0) or self.stable_since
            for side in SIDE_PARALLEL_CEILINGS
        }
        self.migrated_from = stored.get("migrated_from")
        self.save()   # 建/更新共享文件，并把整机基准写进去

    @property
    def parallel(self) -> int:
        return max(1, int(round(self.base * PRESSURE_STEPS[self.level])))

    @property
    def capacity(self) -> int:
        """本项目实际能用的并发：auto 模式允许爬到 auto_ceiling。"""
        limit = self.auto_ceiling if self.auto_parallel else self.cli_base
        return max(1, min(limit, self.parallel, sum(self.side_parallel.values())))

    def side_limit(self, side: str) -> int:
        ceiling = int(SIDE_PARALLEL_CEILINGS.get(side) or GATEWAY_CONCURRENCY_CEILING)
        value = int(self.side_parallel.get(side) or ceiling)
        return max(1, min(ceiling, value))

    def snapshot(self) -> dict:
        payload = {
            "base_parallel": self.base, "level": self.level, "parallel": self.parallel,
            "throttle_hits": self.throttle_hits,
            "last_throttle": round(self.last_throttle, 1) if self.last_throttle else 0,
            "limit": self.limit, "updated_at": C.now_iso(),
            "cli_parallel": self.cli_base, "capacity": self.capacity,
            "last_source": self.last_source, "hits_by_source": dict(self.hits_by_source),
            "shared_path": str(self.shared_path),
            "policy_parallel": self.policy_parallel,
            "auto_parallel": self.auto_parallel,
            "auto_floor": self.auto_floor if self.auto_parallel else None,
            "auto_ceiling": self.auto_ceiling if self.auto_parallel else None,
            "configured_ceiling": self.auto_ceiling if self.auto_parallel else self.cli_base,
            "successes": self.successes,
            "last_ramp": round(self.last_ramp, 1) if self.last_ramp else 0,
            "stable_since": round(self.stable_since, 1) if self.stable_since else 0,
            "soft_floor": self.soft_floor if self.auto_parallel else None,
            "last_downgrade": round(self.last_downgrade, 1) if self.last_downgrade else 0,
            "downgrades_skipped": self.downgrades_skipped,
            "probe_ok_streak": self.probe_ok_streak,
            "probe_failures": self.probe_failures,
            "last_probe": round(self.last_probe, 1) if self.last_probe else 0,
            "last_probe_ok": self.last_probe_ok,
            "next_spike_at": round(self.next_spike_at, 1) if self.next_spike_at else 0,
            "last_spike": round(self.last_spike, 1) if self.last_spike else 0,
            "spike_active": self.spike_active,
            "spike_until": round(self.spike_until, 1) if self.spike_until else 0,
            "spike_from": self.spike_from,
            "spike_failures": self.spike_failures,
            "spike_passes": self.spike_passes,
            "last_spike_result": self.last_spike_result,
            "side_parallel": {side: self.side_limit(side)
                              for side in SIDE_PARALLEL_CEILINGS},
            "side_ceilings": dict(SIDE_PARALLEL_CEILINGS),
            "side_successes": dict(self.side_successes),
            "side_stable_since": {
                side: round(value, 1) if value else 0
                for side, value in self.side_stable_since.items()
            },
            "side_last_throttle": {
                side: round(value, 1) if value else 0
                for side, value in self.side_last_throttle.items()
            },
            "side_last_ramp": {
                side: round(value, 1) if value else 0
                for side, value in self.side_last_ramp.items()
            },
        }
        if self.migrated_from:
            payload["migrated_from"] = self.migrated_from
        return payload

    def save(self) -> None:
        policy = C.read_machine_parallel()
        self.policy_parallel = policy
        if policy:
            if self.auto_parallel:
                # 整机政策是硬上限：auto 可以继续升，但不能突破共享额度。
                self.auto_ceiling = min(
                    self.auto_ceiling,
                    int(policy),
                    GATEWAY_CONCURRENCY_CEILING,
                )
                self.base = max(1, min(self.base, self.auto_ceiling))
            else:
                # 每次都按整机政策对齐，免得一个持有旧内存值的进程把整机口径写回去
                self.base = max(1, min(int(policy), GATEWAY_CONCURRENCY_CEILING))
        payload = self.snapshot()
        # 整机共享的是权威档位：换个项目、换个进程读到的都是同一份
        try:
            C.write_json(self.shared_path, payload)
        except OSError as exc:
            # 共享目录写不了（权限/磁盘）不该把整批跑挂：退回项目内那一份，
            # 整机槽位那边也有同样的兜底。
            if not self._shared_warned:
                self._shared_warned = True
                print(f"[pressure] 整机档位写不进去（{exc}），这次退回项目内档位继续跑",
                      flush=True)
        # 项目内同步一份，`status` 与老口径读得到，不改变判据
        C.write_json(self.path, payload)

    def throttle(self, *, limit: int | None = None, source: str = "throttle",
                 side: str | None = None, global_scope: bool | None = None) -> dict:
        """撞限流/网关压力：降整机额度。

        两侧跑同一个模型时（`SIDES_SHARE_MODEL`），模型组限流对两侧是同一个原因，
        只按侧降档会把撞上的那一侧压死、另一侧占满额度，所以统一降整机；只有两侧
        真的用不同模型时才保留「模型额度只降对应侧」。
        """
        self.throttle_hits += 1
        self.last_source = source
        self.hits_by_source[source] = int(self.hits_by_source.get(source) or 0) + 1
        if limit:
            self.limit = int(limit)
        source_lower = str(source or "").lower()
        if global_scope is None:
            global_scope = (
                SIDES_SHARE_MODEL
                or side not in SIDE_PARALLEL_CEILINGS
                or not source_lower
                or any(marker in source_lower
                       for marker in GLOBAL_THROTTLE_SOURCE_MARKERS)
            )
        now = time.time()
        # 冲顶试探期间撞限流：判这次试探没站住，回到试探前的档位。这一刀只记证据、
        # 不叠加进生产降档——否则"试一下"会变成"再罚一次"，一次抖动直接掉到谷底。
        if self.auto_parallel and self.spike_active:
            self.spike_active = False
            self.spike_until = 0.0
            self.spike_failures += 1
            self.last_spike_result = "failed"
            self.base = max(self.auto_floor,
                            min(int(self.spike_from or self.base), self.auto_ceiling))
            self.next_spike_at = now + SPIKE_FAIL_BACKOFF_SECONDS
            self.save()
            return self.snapshot()
        # 只有并发类限流才把「稳定窗口」清零重算；网关自己的 5xx 只降档。
        concurrency_fault = any(marker in source_lower
                                for marker in CONCURRENCY_THROTTLE_MARKERS)
        if global_scope:
            if concurrency_fault:
                self.successes = 0
                self.stable_since = now
            self.last_throttle = now
            if self.auto_parallel:
                # 5xx / unknown / infra 这类证据不能证明是我们并发打高了，最多降到
                # 软下限；只有明确的并发类限流才允许一路降到 1。
                floor = self.auto_floor if concurrency_fault else self.soft_floor
                if now - self.last_downgrade >= DOWNGRADE_DEDUP_SECONDS:
                    if self.base >= self.auto_ceiling:
                        # 第一次从满档掉下来：冲顶试探的时钟从这里开始走
                        self.next_spike_at = now + SPIKE_INTERVAL_SECONDS
                    self.last_downgrade = now
                    self.base = max(floor, self.base - 1)
                else:
                    # 同一波抖动里的第二次起只记证据：一次 5xx 不该连扣两三档
                    self.downgrades_skipped += 1
                self.level = 0
            elif self.level < len(PRESSURE_STEPS) - 1:
                self.level += 1
        elif side in SIDE_PARALLEL_CEILINGS:
            current = self.side_limit(side)
            self.side_parallel[side] = max(1, current - 1)
            if concurrency_fault:
                self.side_successes[side] = 0
                self.side_stable_since[side] = now
            self.side_last_throttle[side] = now
        self.save()
        return self.snapshot()

    def note_success(self, side: str | None = None) -> dict | None:
        """记录一次成功；全局与分侧都按「稳定窗口 + 攒够成功数」放回一档。

        升档条件（2026-09-30 二次调整）：距上次并发类限流至少 AUTO_RAMP_STABLE_SECONDS，
        距上次升档至少 AUTO_RAMP_COOLDOWN_SECONDS，且这段时间里成功了
        AUTO_RAMP_SUCCESSES 个侧。网关自己的 5xx 不清稳定窗口，只降档。
        冲顶试探期间由真实流量判定，这里不再重复升档。
        """
        if not self.auto_parallel:
            return None
        now = time.time()
        changed = False
        if self.level <= 0 and not self.spike_active:
            self.successes += 1
            if (self.base < self.auto_ceiling
                    and self.successes >= AUTO_RAMP_SUCCESSES
                    and now - self.stable_since >= AUTO_RAMP_STABLE_SECONDS
                    and now - max(self.stable_since, self.last_ramp)
                    >= AUTO_RAMP_COOLDOWN_SECONDS):
                self.base += 1
                self.successes = 0
                self.last_ramp = now
                changed = True
        if side in SIDE_PARALLEL_CEILINGS and not SIDES_SHARE_MODEL:
            ceiling = int(SIDE_PARALLEL_CEILINGS[side])
            self.side_successes[side] = self.side_successes.get(side, 0) + 1
            if (self.side_limit(side) < ceiling
                    and self.side_successes[side] >= AUTO_RAMP_SUCCESSES
                    and now - self.side_stable_since.get(side, 0.0)
                    >= AUTO_RAMP_STABLE_SECONDS
                    and now - max(self.side_stable_since.get(side, 0.0),
                                  self.side_last_ramp.get(side, 0.0))
                    >= AUTO_RAMP_COOLDOWN_SECONDS):
                self.side_parallel[side] += 1
                self.side_successes[side] = 0
                self.side_last_ramp[side] = now
                changed = True
        self.save()
        return self.snapshot() if changed else None

    def needs_probe(self) -> bool:
        """只在降档期发健康探针：满档没得升，冲顶试探窗口由真实流量判。"""
        return (self.auto_parallel and not self.spike_active
                and self.base < self.auto_ceiling)

    def note_probe(self, ok: bool) -> dict | None:
        """健康探针结果：连续通过就 +1 档；失败只清连续计数，绝不降档。

        探针是一次几十 token 的真实生成，比一条侧便宜几个数量级，用来回答
        "网关已经好了但我们还没有侧跑完"这一个问题；它证明不了长请求的并发额度，
        所以每次只 +1 档，真正的满档判断交给冲顶试探。
        """
        if not self.auto_parallel:
            return None
        now = time.time()
        self.last_probe = now
        self.last_probe_ok = bool(ok)
        if not ok:
            self.probe_failures += 1
            self.probe_ok_streak = 0
            self.save()
            return None
        self.probe_ok_streak += 1
        changed = False
        if (self.base < self.auto_ceiling
                and not self.spike_active
                and self.probe_ok_streak >= HEALTH_PROBE_OK_STREAK
                and now - self.stable_since >= AUTO_RAMP_STABLE_SECONDS
                and now - max(self.stable_since, self.last_ramp)
                >= AUTO_RAMP_COOLDOWN_SECONDS):
            self.base += 1
            self.successes = 0
            self.probe_ok_streak = 0
            self.last_ramp = now
            changed = True
        self.save()
        return self.snapshot() if changed else None

    def maybe_start_spike(self, now: float | None = None) -> dict | None:
        """降档满 SPIKE_INTERVAL_SECONDS 就把档位冲回满速，试一次满档。

        试探的时钟在「第一次从满档掉下来」时上弦，之后的抖动不会把它一直往后推；
        试探中撞到的限流由 `throttle()` 判失败并退回试探前的档位。
        """
        if not self.auto_parallel or self.spike_active:
            return None
        if self.base >= self.auto_ceiling:
            return None
        now = time.time() if now is None else now
        if not self.next_spike_at or now < self.next_spike_at:
            return None
        self.spike_active = True
        self.spike_from = int(self.base)
        self.spike_until = now + SPIKE_WATCH_SECONDS
        self.last_spike = now
        self.last_spike_result = "running"
        self.base = self.auto_ceiling
        self.successes = 0
        self.save()
        return self.snapshot()

    def settle_spike(self, now: float | None = None) -> dict | None:
        """观察窗过完还在满档就算试探成功；还在窗内返回 None。"""
        if not self.auto_parallel or not self.spike_active:
            return None
        now = time.time() if now is None else now
        if now < self.spike_until:
            return None
        self.spike_active = False
        self.spike_until = 0.0
        self.spike_from = 0
        self.spike_passes += 1
        self.last_spike_result = "passed"
        self.probe_ok_streak = 0
        self.save()
        return self.snapshot()

    def relax(self) -> bool:
        """安静够久就把并发放回一档，返回档位有没有变。"""
        if self.level <= 0:
            return False
        if time.time() - self.last_throttle < THROTTLE_COOLDOWN_SECONDS:
            return False
        self.level -= 1
        self.last_throttle = time.time()   # 每放回一档再等一个冷却，别一步跳回满速
        self.save()
        return True


def _clock_parts(text, fallback: tuple[int, int]) -> tuple[int, int]:
    return C.parse_clock(text, fallback)


def evening_guard_hold_at(args, now: float) -> float | None:
    """这一会儿起的侧会不会落进危险收尾窗口；会就返回要等到的时间戳。

    危险窗口 = [CUTOFF - MARGIN, CUTOFF)：侧预计在这里收尾，就意味着这一对两侧都
    赶在 20:00 前封口，只有十几分钟到一小时去跑完录屏、事实卡、写稿、落表、建单。
    """
    if not bool(getattr(args, "evening_guard", True)):
        return None
    hour, minute = _clock_parts(getattr(args, "evening_cutoff", EVENING_CUTOFF), (20, 0))
    cutoff = datetime.fromtimestamp(now).replace(
        hour=hour, minute=minute, second=0, microsecond=0).timestamp()
    if now >= cutoff:
        return None
    margin = max(0, int(getattr(args, "evening_margin_minutes", EVENING_MARGIN_MINUTES) or 0))
    estimate = max(1, int(getattr(args, "evening_estimate_minutes",
                                  EVENING_ESTIMATE_MINUTES) or 1))
    if now + estimate * 60 < cutoff - margin * 60:
        return None
    return cutoff


def evening_guard_holds_side(args, side: str, unstarted_sides: set[str],
                             now: float) -> float | None:
    """这一侧该不该压到 CUTOFF 之后再起；返回要等到的时间戳，None 表示照常起跑。

    只压一对里较晚起跑的那一侧就够（截止取两侧较晚的收尾时间）：两侧都还没起跑时放
    EVENING_HOLD_SIDE 走另一条先跑；只剩这一侧没起跑时，压的就是它。
    """
    hold_at = evening_guard_hold_at(args, now)
    if not hold_at:
        return None
    hold_side = str(getattr(args, "evening_hold_side", EVENING_HOLD_SIDE) or "B").upper()
    if len(unstarted_sides) > 1 and side != hold_side:
        return None
    return hold_at


def _evening_hold_snapshot(holds: dict[str, float], *, now: float | None = None) -> list[str]:
    """心跳里只留"此刻还压着"的侧：压过但已经到点、只是排队的不算。"""
    moment = time.time() if now is None else now
    return sorted(key for key, until in holds.items() if until > moment)


def evening_catchup_side(args, committed: dict, now: float) -> str:
    """过了当日截止以后该优先起哪一侧；返回空串表示两侧持平、照常同步推进。

    晚间避让会把一侧压到截止之后再起，于是这一侧就落在后面：A 一个个落地、B 还没起跑，
    一条完整数据都攒不出来。过了截止就反过来补：谁的侧数（已落地 + 在跑）少就优先起谁，
    「A 收一个，就补一个落下的 B」，直到两边持平再恢复同步推进。
    """
    if not bool(getattr(args, "evening_catchup", True)):
        return ""
    hour, minute = _clock_parts(getattr(args, "evening_cutoff", EVENING_CUTOFF), (20, 0))
    cutoff = datetime.fromtimestamp(now).replace(
        hour=hour, minute=minute, second=0, microsecond=0).timestamp()
    if now < cutoff:
        return ""      # 避让窗口里本来就该压着那一侧，不补
    ahead, behind = C.SIDES[0], C.SIDES[-1]
    lead = int(committed.get(ahead, 0)) - int(committed.get(behind, 0))
    if lead > 0:
        return behind
    if lead < 0:
        return ahead
    return ""


def run_batch(parent: Path, units: list[tuple[dict, str]], args, *, post: bool,
              downstream: bool = False) -> dict:
    """滚动调度：一轮一提交，失败侧排队尾，重推不重跑模型。"""
    started = time.time()
    deadline = started + max(0, args.batch_budget_minutes) * 60
    board = ProgressBoard()
    tasks_by_folder = {task["子文件夹名称"]: task for task, _ in units}
    results: dict[str, dict] = {}
    deferred: dict[str, str] = {}
    side_seconds: dict[str, float] = {}
    attempts_used: dict[str, int] = {}
    no_change_rounds: dict[str, int] = {}
    fingerprints: dict[str, list[str]] = {}
    infra_rounds: dict[str, int] = {}
    throttle_rounds: dict[str, int] = {}
    push_retries: dict[str, int] = {}
    # 被晚间避让压住的侧 → 它的解锁时刻。心跳只报"此刻还压着的"，压过但已经放行、
    # 只是还在排队的不算，免得看状态的以为它们还卡着。
    evening_hold_until: dict[str, float] = {}
    # 过截止后的补平：本批每一侧的"已落地"计数（批次开始时已有 + 本轮落地的），
    # 再叠上正在跑的侧，谁少就优先起谁。
    batch_sides = selected_sides(args)
    landed: dict[str, int] = {side: 0 for side in C.SIDES}
    if len(batch_sides) > 1:
        for batch_task in tasks_by_folder.values():
            for batch_side in C.SIDES:
                state = load_side_state(parent, batch_task["子文件夹名称"], batch_side)
                if state.get("status") in ("pushed", "ready"):
                    landed[batch_side] = landed.get(batch_side, 0) + 1
    catchup_side = ""
    # 已经落地（pushed/ready）或在跑的侧。配对调度靠它判断"这道题的另一侧是不是已经有着落"：
    # 有一侧在跑/落地的题，另一侧排在新题前面先起，让这条数据尽快凑齐两侧。
    active_keys: set[str] = {unit_key(task, side)
                             for task in tasks_by_folder.values()
                             for side in C.SIDES
                             if load_side_state(parent, task["子文件夹名称"],
                                                side).get("status") in ("pushed", "ready")}
    metrics = {
        "model_attempts": 0,
        "model_failures": 0,
        "throttle_retries": 0,
        "infra_retries": 0,
        "gateway_waits": 0,
        "gateway_wait_seconds": 0.0,
    }
    pause_count = {"value": 0}
    pause = {"active": False, "until": 0.0, "last_probe": 0.0, "disabled": False,
             "cause": "", "ok_streak": 0}
    pressure = GatewayPressure(parent, args.parallel,
                               machine_parallel=getattr(args, "machine_parallel", 0) or None,
                               auto_parallel=bool(getattr(args, "auto_parallel", False)),
                               parallel_ceiling=getattr(args, "parallel_ceiling", 0) or None)

    def pressure_side_limit(side: str) -> int:
        getter = getattr(pressure, "side_limit", None)
        if callable(getter):
            return max(1, int(getter(side)))
        fallback = int(getattr(pressure, "capacity", 0)
                       or getattr(pressure, "parallel", 1)
                       or 1)
        return max(1, fallback)

    def pressure_machine_limit() -> int:
        return max(1, int(getattr(pressure, "auto_ceiling", None)
                          or getattr(pressure, "capacity", None)
                          or max(1, int(args.parallel))))
    # 队列项：(任务, 侧, 第几轮, 模式, 最早可起跑时间)；最后一项给退避重排用
    queue: deque[tuple[dict, str, int, str, float]] = deque(
        (task, side, 1, "run", 0.0) for task, side in units)
    running: dict = {}
    downstream_runner = (DownstreamRunner(parent, tasks_by_folder, args)
                         if downstream else None)

    def requeue(task: dict, side: str, attempt: int, mode: str, *, scale: float = 1.0) -> None:
        """重排到队尾，带一点抖动，避免整个批次同一秒再撞网关。

        `scale` 给网关压力用：档位越深退避越久（退避本身就是降压力的一部分）。
        取队列的顺序不再靠数组次序，而是 `unit_priority` 现算——所以这里 append 到队尾
        只是把"这一侧暂时没在跑"记下来，不会把同一条数据的 A/B 拆开。
        """
        delay = float(uuid.uuid4().int % 1000) / 1000.0
        delay = REQUEUE_JITTER_SECONDS[0] + delay * (REQUEUE_JITTER_SECONDS[1]
                                                     - REQUEUE_JITTER_SECONDS[0])
        delay *= max(1.0, float(scale))
        queue.append((task, side, attempt, mode, time.time() + delay))
        if mode != "push":
            # 只推不跑的重排里这一侧仍然是"已落地"，配对判断不该把它算掉
            active_keys.discard(unit_key(task, side))

    def state_snapshot() -> dict:
        return {
            "phase": "running",
            "queued": len(queue),
            "running_count": len(running),
            "paused": pause["active"],
            "gateway": pressure.snapshot(),
            "done": sorted(results),
            "deferred": sorted(deferred),
            "evening_hold": _evening_hold_snapshot(evening_hold_until),
            "catch_up": catchup_side,
            "batch_deadline": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(deadline)),
        }

    heartbeat = Heartbeat(parent, board, state_snapshot)
    heartbeat.start()
    if downstream_runner:
        downstream_runner.start()

    def defer(task: dict, side: str, reason: str) -> None:
        key = unit_key(task, side)
        deferred[key] = reason
        active_keys.discard(key)
        C.kill_side_claude(C.container_name(task["子文件夹名称"], side))
        save_side_state(parent, task["子文件夹名称"], side,
                        {"status": "deferred", "reason": reason, "deferred_at": C.now_iso()})
        print(f"[{key}] 转 deferred：{reason}", flush=True)

    def try_resume() -> bool:
        now = time.time()
        if now < pause["last_probe"] + INFRA_PROBE_SECONDS:
            return False
        pause["last_probe"] = now
        probe = probe_gateway_quick(args)
        print(f"[pause] 探活: {probe}", flush=True)
        action, streak = resume_action(probe, cause=pause.get("cause", ""),
                                       ok_streak=int(pause.get("ok_streak") or 0),
                                       now=now, until=pause["until"])
        pause["ok_streak"] = streak
        if action == "wait":
            if probe.get("ok"):
                print(f"[pause] 探活通过 {streak}/{INFRA_PROBE_OK_STREAK} 次，"
                      "再确认一次才放行（单次探活过得去不等于长请求过得去）", flush=True)
            return False
        if action == "resume_limited":
            # 限流不是网关挂了：结束暂停、降并发继续跑，别整批冻着
            pause["active"] = False
            snapshot = pressure.throttle(limit=probe.get("limit"), source="probe_limited")
            print(f"[pause] 网关限流（并发上限 {snapshot.get('limit')}），"
                  f"暂停结束，并发降到 {snapshot['parallel']}", flush=True)
            return True
        if action == "give_up":
            # 等够了就继续排队：不把没跑的侧一次性 deferred。
            # 旧口径在这里 mass defer，实测把整批剩下的侧全推倒重来。
            pause["active"] = False
            print(f"[pause] 等网关恢复已超过 {INFRA_PAUSE_MAX_SECONDS // 60} 分钟，"
                  "暂停结束、未跑的侧照常排队（按侧重排，不再整批 deferred）", flush=True)
            return True
        # 探活确实连续通过了：不再顺手再降一档。恢复之后要不要往上走交给健康探针
        # 与冲顶试探判，「恢复了反而先罚一档」只会让本来就慢的升档更慢。
        pause["active"] = False
        if action == "resume_soft":
            print(f"[pause] 网关连续 {INFRA_PROBE_OK_STREAK} 次探活通过，"
                  f"按当前并发 {pressure.parallel} 继续排队"
                  "（升档交给健康探针与冲顶试探）", flush=True)
        else:
            print("[pause] 网关已恢复，继续排队", flush=True)
        return True

    # 线程池只是"工人"，真正的模型并发由槽位管：收轨迹与推送走网络，可能几十上百秒，
    # 不该继续占着 claude 的并发额度（2026-09-19 实测单次推送最慢 108 分钟）。
    lease_dir = (None if getattr(args, "no_machine_lease", False)
                 else C.shared_slots_dir(getattr(args, "image", None),
                                         getattr(args, "key_file", None)))
    slot_limit = max(
        1,
        int(getattr(pressure, "auto_ceiling", 0) or args.parallel),
    )
    claude_slots = ClaudeSlots(
        slot_limit,
        lease_dir=lease_dir,
        label=f"{parent.name}-{os.getpid()}",
        side_limits={side: pressure_side_limit(side) for side in C.SIDES},
        side_limit_getter=pressure_side_limit,
    )
    args.claude_slots = claude_slots
    # 网关等待会释放模型槽位但仍然占着一个 future worker；池子要同时容纳
    # “等待中的侧”和重新跑起来的模型槽位，真正限流仍由 claude_slots 控制。
    pool_capacity = max(1, slot_limit) * 2 + PUSH_WORKERS
    pool = ThreadPoolExecutor(max_workers=pool_capacity)

    # 2026-09-30 二次调整：降档期的两条主动通道。
    #   * 健康探针每 HEALTH_PROBE_SECONDS 发一次真实生成，连续通过就 +1 档。探针走
    #     线程池的空闲工人，不占模型槽位；失败也不降档（几十 token 的短请求证明不了
    #     长请求的并发额度）。
    #   * 冲顶试探把档位直接送回满速跑一个观察窗，用真实流量判满档能不能站住。
    probe_slot: dict = {"future": None, "last_start": 0.0}

    def probe_gateway_health() -> None:
        needs_probe = getattr(pressure, "needs_probe", None)
        note_probe = getattr(pressure, "note_probe", None)
        if not callable(needs_probe) or not callable(note_probe):
            return
        now = time.time()
        future = probe_slot["future"]
        if future is not None and future.done():
            probe_slot["future"] = None
            try:
                result = future.result()
            except Exception as exc:  # noqa: BLE001 - 探针自己出错按未通过处理
                result = {"ok": False, "reason": f"probe_crashed:{type(exc).__name__}"}
            ok = bool(result.get("ok"))
            ramp = note_probe(ok)
            if ok:
                print(f"[probe] 网关健康探针通过（连续 {pressure.probe_ok_streak}"
                      f"/{HEALTH_PROBE_OK_STREAK} 次）", flush=True)
                if ramp:
                    print(f"[parallel] 探针连续通过，自动升档到 {ramp['parallel']}"
                          f"（基准 {ramp['base_parallel']}）", flush=True)
            else:
                print(f"[probe] 网关健康探针未通过："
                      f"{result.get('reason') or result.get('detail') or '未知原因'}"
                      "（只清连续计数，不降档）", flush=True)
        if (probe_slot["future"] is None
                and needs_probe()
                and not pause["active"]
                and claude_slots.in_use < pressure_machine_limit()
                and now - probe_slot["last_start"] >= HEALTH_PROBE_SECONDS):
            probe_slot["last_start"] = now
            probe_slot["future"] = pool.submit(probe_gateway_quick, args)

    def pressure_spike_tick() -> None:
        """降档够久就直接冲回满档，用真实流量判满档能不能站住。"""
        start_spike = getattr(pressure, "maybe_start_spike", None)
        settle_spike = getattr(pressure, "settle_spike", None)
        if not callable(start_spike) or not callable(settle_spike):
            return
        if pause["active"] or not queue:
            return
        started = start_spike()
        if started:
            print(f"[spike] 已降档超过 {SPIKE_INTERVAL_SECONDS // 60} 分钟，直接冲回满档 "
                  f"{started['parallel']}（试探前 {started['spike_from']}），"
                  f"观察 {SPIKE_WATCH_SECONDS // 60} 分钟", flush=True)
            return
        settled = settle_spike()
        if settled:
            print(f"[spike] 观察窗内没有再撞限流，保留满档 {settled['parallel']}", flush=True)

    side_retry_after = {side: 0.0 for side in C.SIDES}
    drain_honored = False
    # 启动前就躺着的哨兵是留给更早那个进程的（它可能还不认这个文件，没消费掉）。
    # 清掉它，只认本轮运行期间新放的排空请求，免得下一轮一开跑就把自己排空。
    if drain_requested(parent):
        drain_path(parent).unlink(missing_ok=True)
        print(f"[drain] 忽略启动前遗留的 {DRAIN_FILE_NAME}", flush=True)
    try:
        while queue or running:
            pressure.relax()
            # 降档期的主动恢复通道：先收健康探针结果，再看要不要冲顶。
            probe_gateway_health()
            pressure_spike_tick()
            # 协作式排空：收到 runs/runner.drain 后不再起新轮，在跑的侧照常跑完并
            # 走完录屏/事实卡，这一轮结束后下一轮自然换新代码、新口径。
            if not drain_honored and drain_requested(parent):
                drain_honored = True
                drain_path(parent).unlink(missing_ok=True)
                while queue:
                    task, side, _attempt, _mode, _ready = queue.popleft()
                    defer(task, side, "收到排空请求，未启动；等下一轮按最新规则跑")
                print(f"[drain] 收到 {DRAIN_FILE_NAME}：不再起新轮，"
                      f"等 {len(running)} 个在跑的侧落地后退出", flush=True)
            while queue:
                if len(running) >= pool_capacity:
                    # 工人都派出去了：等一个回来再继续起
                    break
                if time.time() >= deadline:
                    while queue:
                        task, side, _attempt, _mode, _ready = queue.popleft()
                        defer(task, side, "整批预算到点，未启动")
                    break
                if pause["active"]:
                    break
                # 过截止后的补平只做播报：真正决定起谁的是下面的配对优先级——哪道题还有
                # 一侧没跑完，就把另一侧排在新题前面，天然把落后的那一侧补上来。
                running_by_side = {side: 0 for side in C.SIDES}
                for info in running.values():
                    running_by_side[info["side"]] = running_by_side.get(info["side"], 0) + 1
                committed = {side: landed.get(side, 0) + running_by_side.get(side, 0)
                             for side in C.SIDES}
                want_side = evening_catchup_side(args, committed, time.time())
                if want_side != catchup_side:
                    catchup_side = want_side
                    if want_side:
                        print(f"[catchup] 过 {getattr(args, 'evening_cutoff', EVENING_CUTOFF)} 后"
                              f" {want_side} 侧落后（已落地+在跑 A={committed['A']} "
                              f"B={committed['B']}）：按配对优先级先把只差一侧的题凑齐，"
                              "落下的那一侧自然补上", flush=True)
                    elif len(batch_sides) > 1:
                        print(f"[catchup] 两侧已经持平（A={committed['A']} B={committed['B']}），"
                              f"按配对优先级继续成对推进", flush=True)

                def unit_priority(item: tuple) -> tuple:
                    """起跑优先级：先把只差一侧的题凑齐，再按编号升序，最后 A 在 B 前。

                    2026-10-02：以前靠 `queue.rotate()` 跳过不能起跑的项，20:00 后的补平
                    还会优先挑某一侧，队列顺序被反复打乱——现场 ft10054 出现过 5 个在跑的
                    侧分属 5 道题（t7 的 B 已经第 2 轮、A 还没起跑），一条数据都攒不齐，
                    流水线要等所有题都跑完才出第一条。现在改成"配对优先"：某道题已经有一侧
                    在跑或落地（`active_keys`）时，它的另一侧排在新题前面；同一档里编号小的
                    先起，短退避重试不插队（attempt 小的先起，保留"失败侧排队尾"的语义）。
                    """
                    task, side = item[0], item[1]
                    peer = C.SIDES[1] if side == C.SIDES[0] else C.SIDES[0]
                    paired = 0 if unit_key(task, peer) in active_keys else 1
                    return (paired, int(item[2]), task_number_sort_key(task),
                            C.SIDES.index(side) if side in C.SIDES else len(C.SIDES))

                def take_side() -> tuple | None:
                    """挑现在能起跑、且最该起的一项；只读不重排队列顺序。"""
                    now = time.time()
                    best_index, best_key = None, None
                    for index, head in enumerate(queue):
                        if head[4] > now:
                            continue
                        if head[3] == "run":
                            head_side = head[1]
                            if (now < side_retry_after[head_side]
                                    or claude_slots.side_in_use(head_side)
                                    >= pressure_side_limit(head_side)):
                                continue
                        key = unit_priority(head)
                        if best_key is None or key < best_key:
                            best_index, best_key = index, key
                    if best_index is None:
                        return None
                    picked = queue[best_index]
                    del queue[best_index]
                    return picked

                picked = take_side()
                if picked is None:
                    # 队列里全是还没到退避时间、或者 A/B 分侧额度都占满的侧。
                    # 不要在这里硬转圈，等已有任务释放槽位。
                    break
                task, side, attempt, mode, _ready_at = picked
                key = unit_key(task, side)
                if mode == "run":
                    # 晚间避让：让这一对里较晚起跑的那一侧跨过 20:00，整条落到次日 14:00
                    # （平台按两侧较晚的收尾时间判时效，只压一侧就够）。
                    unstarted_sides = {item_side for item_task, item_side, *_rest in queue
                                       if item_task["子文件夹名称"] == task["子文件夹名称"]}
                    unstarted_sides.add(side)
                    hold_at = evening_guard_holds_side(args, side, unstarted_sides, time.time())
                    if hold_at:
                        if key not in evening_hold_until:
                            print(f"[evening] {key} 压到 "
                                  f"{time.strftime('%Y-%m-%d %H:%M', time.localtime(hold_at))} "
                                  f"之后再起：现在起跑会落在 "
                                  f"{getattr(args, 'evening_cutoff', EVENING_CUTOFF)} 前的"
                                  f"危险收尾窗口，那一对会被逼成当天提交", flush=True)
                        evening_hold_until[key] = hold_at
                        queue.append((task, side, attempt, mode, hold_at))
                        continue
                    if key in evening_hold_until:
                        evening_hold_until.pop(key, None)
                        print(f"[evening] {key} 过了 {getattr(args, 'evening_cutoff', EVENING_CUTOFF)}"
                              f"，按次日 14:00 的截止起跑", flush=True)
                used = side_seconds.get(key, 0.0)
                if used >= max(0, args.side_budget_minutes) * 60:
                    defer(task, side, f"单侧预算 {args.side_budget_minutes} 分钟用尽")
                    continue
                timeout = args.timeout if attempt == 1 else args.retry_timeout
                if mode == "run":
                    # 三道闸都要过：整机总额度、A/B 分侧额度、整机共享槽位。
                    # 分侧满了不能让队首的 A 挡住后面的 B，所以看 acquire_status
                    # 返回的是 side_full 还是 global_full。
                    capacity = max(
                        1,
                        int(getattr(pressure, "capacity", 0)
                            or min(int(pressure.parallel), max(1, int(args.parallel)))),
                    )
                    if claude_slots.in_use >= capacity:
                        queue.appendleft(picked)
                        break
                    status, _detail = claude_slots.acquire_status(
                        side=side,
                        side_limit=pressure_side_limit(side),
                        machine_limit=pressure_machine_limit(),
                    )
                    if status == "side_full":
                        side_retry_after[side] = time.time() + 1
                        queue.append(picked)
                        continue
                    if status != "ok":
                        # 整机共享槽位满：任何侧都起不来，等已有任务释放。
                        queue.appendleft(picked)
                        break
                try:
                    future = pool.submit(run_attempt, parent, task, side, args, attempt,
                                         post=post, timeout=timeout, board=board, mode=mode,
                                         slots=claude_slots if mode == "run" else None)
                except BaseException:
                    if mode == "run":
                        claude_slots.release(side)
                    raise
                # 记成"这一侧已经在推进"：它的对侧从此按配对优先级排在新题前面。
                active_keys.add(key)
                running[future] = {"task": task, "side": side, "attempt": attempt,
                                   "mode": mode, "key": key}

            if not running:
                if not queue:
                    break
                if pause["active"]:
                    try_resume()
                    time.sleep(PAUSE_POLL_SECONDS)
                    continue
                # 兜底：不该出现"没在跑又没暂停"还排着队的情况，真出现就歇一下重试。
                # 晚间避让会把整队压到 20:00（可能压住一两个小时），所以按队里最早的
                # 可起跑时间睡，别拿 0.2 秒空转一整晚。
                next_ready = min((item[4] for item in queue), default=0.0)
                time.sleep(max(0.2, min(next_ready - time.time(), float(PAUSE_POLL_SECONDS))))
                continue
            done, _ = wait(list(running), timeout=30, return_when=FIRST_COMPLETED)
            if not done:
                if pause["active"]:
                    try_resume()
                continue
            for future in done:
                info = running.pop(future)
                key, task, side = info["key"], info["task"], info["side"]
                try:
                    record = future.result()
                except Exception as exc:  # noqa: BLE001
                    record = {"attempt": info["attempt"], "mode": info["mode"], "seconds": 0.0,
                              "verdict": "crashed", "error": str(exc)[:300], "ok": False,
                              "kind": "model", "fingerprint": f"crashed|{type(exc).__name__}"}
                append_attempt_log(parent, task["子文件夹名称"], side, record)
                waits = record.get("gateway_waits") or []
                wait_seconds = sum(float(item.get("seconds") or 0.0) for item in waits)
                side_seconds[key] = side_seconds.get(key, 0.0) + max(
                    0.0, float(record.get("seconds") or 0.0) - wait_seconds)
                metrics["gateway_waits"] += len(waits)
                metrics["gateway_wait_seconds"] += wait_seconds
                print(f"[{key}] 第 {info['attempt']} 轮结束：{record.get('verdict')} "
                      f"{record.get('seconds')}s", flush=True)

                if record.get("ok"):
                    results[key] = record
                    # 补平用的"已落地"计数：这一侧成了，就把它从落后名单里划掉
                    landed[side] = landed.get(side, 0) + 1
                    throttle_rounds.pop(key, None)
                    infra_rounds.pop(key, None)
                    note_success = getattr(pressure, "note_success", None)
                    if callable(note_success):
                        ramp = note_success(side)
                        if ramp:
                            print(f"[parallel] 连续稳定，自动升档到 {ramp['parallel']}"
                                  f"（基准 {ramp['base_parallel']}，"
                                  f"A={ramp.get('side_parallel', {}).get('A')} "
                                  f"B={ramp.get('side_parallel', {}).get('B')}）", flush=True)
                    # 一次收尾会把两侧一起推（自己 + 刚落地的对侧）：对侧那条推送失败时
                    # record 是别人的、ok 仍是 True，不在这里补排队，对侧就永远停在 ready
                    # （2026-09-23 实测：B 的 push 撞上 github TLS 抖动，之后没人再碰它，
                    # 而 run/pipeline 见到 ready 直接跳过，远端 B 分支一直是基准提交）。
                    for item in (record.get("flush") or []):
                        peer = item.get("side")
                        if not peer or peer == side or item.get("ok"):
                            continue
                        if item.get("readback_failed"):
                            # 推送其实发出去了，只是回读没读到：留着让复核处理，不算失败
                            continue
                        peer_key = unit_key(task, peer)
                        if peer_key in results or peer_key in deferred:
                            continue
                        busy = ({entry["key"] for entry in running.values()}
                                | {unit_key(entry[0], entry[1]) for entry in list(queue)})
                        if peer_key in busy:
                            continue
                        if load_side_state(parent, task["子文件夹名称"],
                                           peer).get("status") != "ready":
                            continue
                        push_retries[peer_key] = push_retries.get(peer_key, 0) + 1
                        if push_retries[peer_key] >= MAX_PUSH_RETRIES:
                            defer(task, peer,
                                  f"推送连续失败 {push_retries[peer_key]} 次")
                            continue
                        print(f"[{peer_key}] 跟着对侧收尾一起推时失败（"
                              f"{str(item.get('error', ''))[:120]}），重排一次只推不跑",
                              flush=True)
                        requeue(task, peer, 0, "push")
                    if downstream_runner:
                        # 延迟推送后，一次收尾可能把两侧都推上去（自己 + 刚落地的对侧），
                        # 下游按真正推送成功的侧排队，别按"这一轮跑的是谁"记
                        for pushed_side in (record.get("pushed_sides") or [side]):
                            downstream_runner.note_pushed(task["子文件夹名称"], pushed_side)
                    continue

                kind = record.get("kind", "model")
                if kind == "push":
                    readback_only = bool((record.get("push") or {}).get("readback_failed"))
                    if readback_only:
                        # 推送其实发出去了，只是回读没读到：只复核，不算失败次数
                        print(f"[{key}] 推送已发出但回读失败，稍后只复核一次，不计失败次数",
                              flush=True)
                    else:
                        push_retries[key] = push_retries.get(key, 0) + 1
                    if push_retries[key] >= MAX_PUSH_RETRIES:
                        defer(task, side, f"推送连续失败 {push_retries[key]} 次")
                        continue
                    requeue(task, side, info["attempt"] + 1, "push")
                    continue
                if kind == "throttle":
                    metrics["throttle_retries"] += 1
                    throttle_rounds[key] = throttle_rounds.get(key, 0) + 1
                    if throttle_rounds[key] >= MAX_THROTTLE_ROUNDS:
                        defer(task, side,
                              f"连续 {throttle_rounds[key]} 轮限流，先搁下等网关恢复")
                        continue
                    snapshot = pressure.throttle(
                        limit=record.get("gateway_limit"),
                        source=str(record.get("fingerprint") or ""),
                        side=side,
                    )
                    print(f"[throttle] {key} 撞上网关压力（{record.get('fingerprint')}），"
                          f"并发降到 {snapshot['parallel']}（整机基准 {snapshot['base_parallel']}，"
                          f"A={snapshot.get('side_parallel', {}).get('A')} "
                          f"B={snapshot.get('side_parallel', {}).get('B')}），"
                          "退避后重排", flush=True)
                    requeue(task, side, info["attempt"] + 1, "run",
                            scale=1 + int(snapshot.get("level") or 0))
                    continue
                if kind == "infra":
                    metrics["infra_retries"] += 1
                    # 真·断网也要收一档：网关已经在出问题，没道理继续拿满并发去撞。
                    # 安静够久 relax() 会自己放回去，不会一直缩着。
                    snapshot = pressure.throttle(source=f"infra|{record.get('fingerprint')}")
                    infra_rounds[key] = infra_rounds.get(key, 0) + 1
                    if infra_rounds[key] >= MAX_INFRA_ROUNDS:
                        defer(task, side,
                              f"连续 {infra_rounds[key]} 次撞上基础设施故障，先搁下等环境稳定")
                        continue
                    if not pause["disabled"] and pause_count["value"] < MAX_INFRA_PAUSES:
                        pause_count["value"] += 1
                        pause.update({"active": True,
                                      "until": time.time() + INFRA_PAUSE_MAX_SECONDS,
                                      "last_probe": time.time(),
                                      "cause": str(record.get("fingerprint") or "infra"),
                                      "ok_streak": 0})
                        print(f"[{key}] 判定为基础设施故障，暂停开新轮"
                              f"（最长 {INFRA_PAUSE_MAX_SECONDS // 60} 分钟），"
                              f"并发先降到 {snapshot['parallel']}，等网关恢复",
                              flush=True)
                    else:
                        if not pause["disabled"]:
                            pause["disabled"] = True
                            print(f"[pause] 整批暂停次数到 {MAX_INFRA_PAUSES} 次上限，"
                                  "之后只按侧退避重排，不再冻结整批", flush=True)
                        print(f"[{key}] 基础设施故障，只把这一侧退避重排", flush=True)
                    requeue(task, side, info["attempt"] + 1, "run",
                            scale=1 + int(snapshot.get("level") or 0))
                    continue

                # 模型侧失败：同类连续多次就熔断，零改动另算
                attempts_used[key] = attempts_used.get(key, 0) + 1
                metrics["model_attempts"] += 1
                metrics["model_failures"] += 1
                seen = fingerprints.setdefault(key, [])
                seen.append(str(record.get("fingerprint") or "?"))
                if record.get("verdict") == "no_changes":
                    no_change_rounds[key] = no_change_rounds.get(key, 0) + 1
                    if no_change_rounds[key] >= C.MAX_NOCHANGE_ATTEMPTS:
                        defer(task, side, f"连续 {no_change_rounds[key]} 次没有任何代码变更")
                        continue
                elif len(seen) >= MAX_SAME_FAILURE and seen[-1] == seen[-2]:
                    defer(task, side, f"连续 {MAX_SAME_FAILURE} 次同类失败：{seen[-1]}")
                    continue
                if attempts_used.get(key, 0) >= C.MAX_ATTEMPTS_PER_SIDE:
                    defer(task, side, f"同一侧尝试次数达到上限 {C.MAX_ATTEMPTS_PER_SIDE}")
                    continue
                requeue(task, side, info["attempt"] + 1, "run")
    finally:
        pool.shutdown(wait=True)
        # 收尾再刷一次推送：对侧可能是在另一个进程/另一条命令里落地的，
        # 或者上一次推送撞上网络失败；这里把"两侧都 ready"的条目补推掉，
        # 不让它们一直挂在本地等。
        try:
            for task in tasks_by_folder.values():
                for item in flush_task_push(parent, task, execute=True):
                    print(f"[{task['子文件夹名称']}-{item.get('side')}] 收尾补推 "
                          f"{'成功' if item.get('ok') else '失败'}", flush=True)
                    if item.get("ok") and downstream_runner:
                        downstream_runner.note_pushed(task["子文件夹名称"], item["side"])
        except Exception as exc:  # noqa: BLE001 - 补推失败不能拖垮整批
            print(f"[push] 收尾补推出错：{str(exc)[:200]}", flush=True)
        if downstream_runner:
            downstream_runner.stop()
        heartbeat.stop({"phase": "finished", "done": sorted(results), "deferred": sorted(deferred)})

    return {
        "skill_fingerprint": C.skill_fingerprint(),
        "results": results,
        "deferred": deferred,
        "downstream": downstream_runner.results if downstream_runner else [],
        "reason_todo": downstream_runner.pending_reason() if downstream_runner else [],
        "seconds": round(time.time() - started, 1),
        "metrics": metrics,
    }


def cmd_run(args) -> None:
    parent = Path(args.parent).expanduser().resolve()
    if args.parallel > GATEWAY_CONCURRENCY_CEILING:
        C.die(f"--parallel {args.parallel} 超过实测的网关共享次数上限 "
              f"{GATEWAY_CONCURRENCY_CEILING}：同一把 key 的并发是整台机器共享的，"
              "超了只会互相挤成 429，并不会更快")
    machine_parallel = int(getattr(args, "machine_parallel", 0) or 0)
    if machine_parallel > GATEWAY_CONCURRENCY_CEILING:
        C.die(f"--machine-parallel {machine_parallel} 超过实测的网关共享次数上限 "
              f"{GATEWAY_CONCURRENCY_CEILING}：整机额度就是这台机器能同时跑的 claude 数，"
              "调大只会把共享账号的额度打满、长请求开始 504")
    # --detach 只有和 --execute 一起才真的起后台；单独给 --detach 仍然只出计划
    if args.detach and args.execute:
        return _detach_self(args)
    tasks = ordered_tasks([
        t for t in C.select_tasks(parent, C.parse_range(args.range) if args.range else None)
        if not C.is_skipped(t)
    ])
    units, already = [], []
    for task, side in _side_units(tasks, selected_sides(args)):
        state = load_side_state(parent, task["子文件夹名称"], side)
        # ready = 本地已提交、等对侧一起推，属于"这一侧已经干完"，不能重跑
        if state.get("status") in ("pushed", "ready") and not args.rerun:
            already.append(unit_key(task, side))
            continue
        units.append((task, side))
    if not args.execute:
        thin = difficulty_floor_problems(
            parent, tasks, {task["子文件夹名称"] for task, _ in units})
        C.print_json({"parent": str(parent), "dry_run": True, "units": len(units),
                      "parallel": args.parallel, "post": args.post,
                      "downstream": bool(getattr(args, "downstream", False)
                                         or getattr(args, "with_downstream", False)),
                      "timeout": args.timeout, "retry_timeout": args.retry_timeout,
                      "stall_minutes": args.stall_minutes,
                      "retry_budget": args.retry_budget,
                      "side_budget_minutes": args.side_budget_minutes,
                      "batch_budget_minutes": args.batch_budget_minutes,
                      "plan": [unit_key(t, s) for t, s in units],
                      "already_pushed": already,
                      # 出题阶段的难度校验结果，这里只回显提示；跑题不再因它拦停
                      "题面难度提示": [{"编号": item["编号"], "folder": item["folder"]}
                                       for item in thin]})
        return
    if not units:
        C.print_json({"parent": str(parent), "units": 0, "already_pushed": already,
                      "note": "范围内两侧都已经推送过了；要重跑加 --rerun"})
        return
    t2_assets = t2_asset_problems(parent, tasks)
    C.write_json(parent / "runs" / "preflight-t2.json", {
        "updated_at": C.now_iso(),
        "problems": t2_assets,
        "allow_t2_assets": bool(getattr(args, "allow_t2_assets", False)),
    })
    if t2_assets and not getattr(args, "allow_t2_assets", False):
        sample = "；".join(
            f"{item['folder']} {item['side_root']} {item['path']}" for item in t2_assets[:5])
        C.die(f"跑前 T2 检查拦下 {len(t2_assets)} 处 skill / memory 资产：{sample}。"
              "这些轮次即使跑完也会被平台判不可返修；先从基线移除，"
              "确认要冒险跑再加 --allow-t2-assets")
    thin_prompts = difficulty_floor_problems(
        parent, tasks, {task["子文件夹名称"] for task, _ in units})
    C.write_json(parent / "runs" / "preflight-difficulty.json", {
        "updated_at": C.now_iso(),
        "problems": thin_prompts,
        # 2026-09-30 起难度闸门下移到出题阶段：这份记录只留档，不再拦停跑题
        "enforced": False,
        "note": "题面难度在出题阶段（$gsb-prompt-create）校验；生产阶段只留档提示",
    })
    if thin_prompts:
        sample = "；".join(
            f"{item['编号']} {item['folder']}" for item in thin_prompts[:6])
        print(f"[preflight] 题面难度提示 {len(thin_prompts)} 条：{sample}。"
              "难度校验在出题阶段（$gsb-prompt-create）做，这里只留档、不拦跑题；"
              "明细见 runs/preflight-difficulty.json。", flush=True)
    budget_warnings = warn_budget_overrides(args)
    preflight = {"ok": True, "skipped": True} if args.skip_preflight else preflight_gateway(args)
    if preflight.get("rate_limited"):
        # 限流不是故障：等一小会儿再探两次，仍然限流就按降档并发起跑，别把批次停在原地
        for attempt in (1, 2):
            wait_seconds = 20 * attempt
            print(f"[preflight] 网关在限流，{wait_seconds} 秒后再探一次"
                  f"（第 {attempt}/2 次）", flush=True)
            time.sleep(wait_seconds)
            preflight = preflight_gateway(args)
            if preflight.get("ok") or not preflight.get("rate_limited"):
                break
        if preflight.get("rate_limited"):
            snapshot = GatewayPressure(parent, args.parallel).throttle(
                limit=preflight.get("limit"))
            print(f"[preflight] 网关仍在限流（并发上限 {snapshot.get('limit')}），"
                  f"按降档并发 {snapshot['parallel']} 起跑", flush=True)
            preflight = {**preflight, "ok": True, "proceed_limited": True,
                         "parallel": snapshot["parallel"]}
    if not preflight.get("ok"):
        C.print_json({"parent": str(parent), "units": len(units), "preflight": preflight,
                      "budget_warnings": budget_warnings})
        C.die(f"开跑前探活没过：{preflight.get('reason')} {preflight.get('detail', '')}".strip())
    batch = run_batch(parent, units, args, post=args.post,
                      downstream=bool(getattr(args, "downstream", False)
                                      or getattr(args, "with_downstream", False)))
    results = list(batch["results"].values())
    C.print_json({"parent": str(parent), "already_pushed": already,
                  "preflight": preflight,
                  "budget_warnings": budget_warnings,
                  "elapsed_seconds": batch["seconds"],
                  "delivered": sorted(batch["results"]),
                  "deferred": batch["deferred"],
                  "downstream": batch["downstream"],
                  "reason_todo": batch["reason_todo"],
                  "metrics": batch["metrics"],
                  "failed": [r for r in results if not r.get("ok")],
                  "results": results})


def cmd_resume(args) -> None:
    """只把没交付的侧重新排一遍：deferred / failed / no_changes 都会被捡回来。"""
    parent = Path(args.parent).expanduser().resolve()
    tasks = ordered_tasks([
        t for t in C.select_tasks(parent, C.parse_range(args.range) if args.range else None)
        if not C.is_skipped(t)
    ])
    pending = []
    for task, side in _side_units(tasks, selected_sides(args)):
        state = load_side_state(parent, task["子文件夹名称"], side)
        # ready 的侧已经跑完并落本地提交，只是在对侧，别把它当待补的再跑一遍
        if state.get("status") not in ("pushed", "ready"):
            pending.append({"unit": unit_key(task, side),
                            "status": state.get("status", "未跑"),
                            "reason": state.get("reason", "")})
    args.resume = True
    if not args.execute:
        C.print_json({"parent": str(parent), "dry_run": True, "pending": pending})
        return
    print(f"[resume] 待补 {len(pending)} 侧：{[item['unit'] for item in pending]}", flush=True)
    cmd_run(args)


def preflight_gateway(args) -> dict:
    """起容器之前分别探活 A/B 模型，key 失效 / 模型不可达都直接停。"""
    try:
        key_file = C.require_key_file(args.key_file)
    except C.GsbError as exc:
        return {"ok": False, "reason": "key 文件有问题", "detail": str(exc)}
    models: dict[str, dict] = {}
    for side, model in C.SIDE_MODEL_NAMES.items():
        # 网关忙的时候一次 1 token 的调用也可能要几十秒，给两次机会，别把“慢”误判成“不可达”
        result = {"ok": False, "reason": "网关不可达", "detail": "没有尝试"}
        for attempt in (1, 2):
            result = C.check_gateway(key_file, args.image, timeout=150, model=model)
            result.update({"attempt": attempt, "side": side, "model": model})
            print(f"[preflight] {result}", flush=True)
            if result.get("ok") or result.get("rate_limited") or result.get("status") in (401, 403):
                break
            time.sleep(5)
        models[side] = result
        if not result.get("ok"):
            return {**result, "models": models}
    return {"ok": True, "models": models}


def warn_budget_overrides(args) -> list[str]:
    """把明显放大默认预算的调用显式警告一次，别让墙钟时间悄悄翻几倍。

    2026-09-19 实测：项目里手写的 supervisor 用 `--timeout 7200 --stall-minutes 30
    --batch-budget-minutes 1080` 跑了一整晚，一条卡住的侧能占住一个槽位两小时。
    """
    warnings: list[str] = []
    pairs = (("timeout", DEFAULT_FIRST_TIMEOUT, "第 1 轮超时"),
             ("retry_timeout", DEFAULT_RETRY_TIMEOUT, "重试轮超时"),
             ("stall_minutes", DEFAULT_STALL_MINUTES, "卡住判定"),
             ("side_budget_minutes", DEFAULT_SIDE_BUDGET_MINUTES, "单侧预算"),
             ("batch_budget_minutes", DEFAULT_BATCH_BUDGET_MINUTES, "整批预算"))
    for key, default, label in pairs:
        value = getattr(args, key, None)
        if value and default and value > default * 1.5:
            warnings.append(f"{label} {value} 是默认 {default} 的 {value / default:.1f} 倍")
    for line in warnings:
        print(f"[budget] 警告：{line}，会显著拉长墙钟时间；确认是有意为之再继续", flush=True)
    return warnings


def _detach_self(args) -> None:
    # 子进程跑同一个子命令；只有 pipeline 自带下游（录屏 + 事实卡）
    command = args.command
    argv = [sys.executable, os.path.abspath(__file__), command]
    for key in ("parent", "range", "image", "key_file", "timeout", "retry_timeout",
                "stall_minutes", "retry_budget", "side_budget_minutes",
                "batch_budget_minutes", "machine_parallel"):
        value = getattr(args, key, None)
        if value:
            argv += [f"--{key.replace('_', '-')}", str(value)]
    if getattr(args, "no_machine_lease", False):
        argv.append("--no-machine-lease")
    if str(getattr(args, "side", "") or "both").strip().upper() in C.SIDES:
        argv += ["--side", str(args.side).upper()]
    if getattr(args, "post", False) and command != "pipeline":
        argv.append("--post")
    if getattr(args, "with_downstream", False) and command != "pipeline":
        argv.append("--with-downstream")
    argv += ["--parallel", str(args.parallel), "--execute",
             "--confirm", "PIPELINE" if command == "pipeline" else "RUN"]
    if getattr(args, "rerun", False):
        argv.append("--rerun")
    parent = Path(args.parent).expanduser().resolve()
    log = parent / "runs" / "gsb-runner.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    with log.open("a", encoding="utf-8") as handle:
        process = subprocess.Popen(argv, stdout=handle, stderr=subprocess.STDOUT,
                                   stdin=subprocess.DEVNULL, start_new_session=True)
    C.print_json({"detached": True, "pid": process.pid, "log": str(log), "argv": argv})


def cmd_collect(args) -> None:
    parent = Path(args.parent).expanduser().resolve()
    tasks = C.select_tasks(parent, C.parse_range(args.range) if args.range else None)
    results = []
    for task in tasks:
        if C.is_skipped(task):
            continue
        for side in C.SIDES:
            entry = collect_side(parent, task, side, execute=args.execute)
            if entry.get("ok") and args.execute and not args.skip_push:
                entry["commit"] = commit_side(parent, task, side, execute=True)
                entry["push"] = flush_task_push(parent, task, execute=True)
            results.append(entry)
    C.print_json({"parent": str(parent), "execute": args.execute, "results": results})


def cmd_push(args) -> None:
    """显式推送：不等对侧，把已经落地的侧单独推上去。

    正常流程用不到（`pipeline` / `run` 会在两侧都落地时自动推）。只在
    对侧已经废掉、不会再产出时人工放行用；推完远端就又能被后来的跑题读到，
    所以这里会明确打一行告警。
    """
    parent = Path(args.parent).expanduser().resolve()
    tasks = C.select_tasks(parent, C.parse_range(args.range) if args.range else None)
    results = []
    for task in tasks:
        if C.is_skipped(task):
            continue
        folder = task["子文件夹名称"]
        states = {side: load_side_state(parent, folder, side).get("status", "未跑")
                  for side in C.SIDES}
        if "ready" not in states.values():
            results.append({"folder": folder, "skipped": f"没有待推的侧（{states}）"})
            continue
        if not args.execute:
            results.append({"folder": folder, "dry_run": True,
                            "plan": f"推送 ready 的侧：{[s for s, v in states.items() if v == 'ready']}",
                            "states": states})
            continue
        print(f"[{folder}] 显式推送：{states}；不等对侧，推完远端即可被后续跑题读到",
              flush=True)
        results.extend(flush_task_push(parent, task, execute=True, force=True, note="显式推送"))
    C.print_json({"parent": str(parent), "execute": bool(args.execute), "results": results})


def cmd_cleanup(args) -> None:
    parent = Path(args.parent).expanduser().resolve()
    tasks = C.select_tasks(parent, C.parse_range(args.range) if args.range else None)
    removed = []
    for task in tasks:
        folder = task["子文件夹名称"]
        for side in C.SIDES:
            name = C.container_name(folder, side)
            if C.container_exists(name):
                if args.execute:
                    C.remove_container(name)
                removed.append(name)
    C.print_json({"parent": str(parent), "execute": args.execute, "containers": removed})


def cmd_pipeline(args) -> None:
    args.post = True
    args.downstream = True
    cmd_run(args)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="CC GSB 跑题与产物推送")
    sub = parser.add_subparsers(dest="command", required=True)

    def common(p):
        p.add_argument("--parent", required=True)
        p.add_argument("--range", default="")
        p.add_argument("--image", default=C.DEFAULT_IMAGE)
        p.add_argument("--key-file", default=C.DEFAULT_KEY_FILE)
        p.add_argument("--parallel", type=int, default=DEFAULT_PARALLEL)
        p.add_argument("--timeout", type=int, default=DEFAULT_FIRST_TIMEOUT,
                       help="单侧第 1 轮的硬上限秒数")
        p.add_argument("--retry-timeout", type=int, default=DEFAULT_RETRY_TIMEOUT,
                       help="单侧第 2 轮起的硬上限秒数")
        p.add_argument("--stall-minutes", type=int, default=DEFAULT_STALL_MINUTES,
                       help="这么久没有任何干活事件就判这一轮卡住")
        p.add_argument("--retry-budget", type=int, default=DEFAULT_RETRY_BUDGET,
                       help="单轮累计这么多次 api_retry 就判网关这会儿不可用")
        p.add_argument("--side-budget-minutes", type=int, default=DEFAULT_SIDE_BUDGET_MINUTES,
                       help="单侧累计墙钟预算，超了转 deferred")
        p.add_argument("--batch-budget-minutes", type=int, default=DEFAULT_BATCH_BUDGET_MINUTES,
                       help="整批墙钟预算，到点不再开新轮")
        C.add_evening_guard_options(p)
        p.add_argument("--skip-preflight", action="store_true", help="跳过开跑前的网关探活")
        p.add_argument("--allow-thin-difficulty", action="store_true",
                       help="（已废弃，保留兼容）跑前难度闸门 2026-09-30 起下移到出题阶段，"
                            "生产阶段不再因题面难度拦停，这个参数已无作用")
        p.add_argument("--machine-parallel", type=int, default=0,
                       help="整机共享的网关并发额度（写进整机政策文件，0=沿用已设的；"
                            "所有项目共用这一份；当前整机安全上限为 5）")
        p.add_argument("--auto-parallel", action="store_true", default=True,
                       help="默认从 5 起跑；整机最高 5，不再按侧拆额度（默认开）")
        p.add_argument("--no-auto-parallel", action="store_false", dest="auto_parallel",
                       help="固定使用 --parallel，不自动向上探档")
        p.add_argument("--parallel-ceiling", type=int, default=0,
                       help="auto 模式允许探到的上限；0=硬上限 5。多项目共享时传本项目份额")
        p.add_argument("--no-machine-lease", action="store_true",
                       help="不参与整机槽位占位（只在排查时用；正常不要加）")
        p.add_argument("--allow-t2-assets", action="store_true",
                       help="明知仓库自带 skill / memory 仍继续跑；只用于排查，不用于生产")
        p.add_argument("--execute", action="store_true")
        p.add_argument("--confirm", default="")
        p.add_argument("--detach", action="store_true")

    for name in ("status", "seed", "run", "collect", "cleanup", "pipeline", "resume", "push"):
        p = sub.add_parser(name)
        common(p)
        if name in ("run", "pipeline", "resume"):
            p.add_argument("--post", action="store_true", help="跑完就地收轨迹并推送")
            p.add_argument("--with-downstream", action="store_true",
                           help="推送完接着录屏 + 生成事实卡（pipeline 默认开）")
            p.add_argument("--rerun", action="store_true", help="已经推送过的也重跑")
            p.add_argument("--side", choices=("both", "A", "B", "a", "b"), default="both",
                           help="只跑指定的一侧，默认两侧都跑。重跑单侧用于解开"
                                "已错过提交截止的那条（新轨迹的收尾时间会把它带进下一个窗口）")
        if name == "collect":
            p.add_argument("--skip-push", action="store_true")
        if name == "status":
            p.add_argument("--watch", action="store_true", help="持续刷新在跑进度")
            p.add_argument("--interval", type=int, default=20, help="--watch 的刷新间隔秒数")
    return parser


def main() -> None:
    args = build_parser().parse_args()
    command = args.command
    if getattr(args, "execute", False):
        # 跑的是哪一版脚本留个痕：改了脚本之后在跑的批次不会互相误判
        print(f"[skill] 脚本指纹 {C.skill_fingerprint()}（scripts/*.py）", flush=True)
    if command in ("run", "collect", "pipeline", "cleanup", "resume", "push") and args.execute:
        expected = {"run": "RUN", "pipeline": "PIPELINE", "collect": "COLLECT",
                    "cleanup": "CLEANUP", "resume": "RUN", "push": "PUSH"}[command]
        if args.confirm != expected:
            C.die(f"{command} --execute 需要 --confirm {expected}")
    handler = {
        "status": cmd_status, "seed": cmd_seed, "run": cmd_run, "collect": cmd_collect,
        "cleanup": cmd_cleanup, "pipeline": cmd_pipeline, "resume": cmd_resume,
        "push": cmd_push,
    }[command]
    try:
        handler(args)
    except C.GsbError as exc:
        C.die(str(exc))


if __name__ == "__main__":
    main()
