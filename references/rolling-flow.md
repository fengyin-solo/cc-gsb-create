# GSB 可选滚动编排

`scripts/gsb_flow.py` 是生产、验收、结果落表和平台提交之间的上层状态机。它不替代
`gsb_runner.py`、`gsb_recorder.py`、`gsb_reason.py`、`gsb_integrity.py`、
`gsb_result.py` 或 `gsb_submit.py`，只负责判断每条数据现在能做哪一步、哪些步骤可以
并行，以及平台提交的账号级窗口顺序。

这不是默认工作流。默认仍是先跑完整批、人工验收、落本地结果表，等用户明确要求后再
运行 `gsb_submit.py`。只有用户明确要求“一边开展任务，一边质检，一边提交”时，才给
`gsb_flow.py run` 或 `gsb_batch.py run` 加 `--auto-submit`；不加这个参数时，
flow 也只做生产、验收和本地落表，不写平台。

**提交口径（2026-09-30 起）**：加了 `--auto-submit` 就是**即时提交**
（`--submit-policy immediate`，默认）——一条数据本地闸门全过就立刻建单，不攒窗口、
不等前一批质检出结论。平台会拒收产出很久还没提交的数据，压着不交等于把验收合格的
数据放成废数据。旧口径（探路批次 + 账号级待质检窗口）用 `--submit-policy windowed`
显式开；`--submit-window` / `--probe-count` 只在 `windowed` 下生效，单独传这两个参数
不再把整批切回慢口径（只会在 stderr 打一行提示）。口径在进程启动时读一次，正在跑的
flow 不会中途换，要换得停掉再用新参数 `run` / `resume`。

## 核心边界

一条数据必须同时满足以下条件，才会进入平台提交队列：

1. A、B 两侧的 side state 都是 `pushed`；
2. 两侧录屏、验收结果和事实卡完整；
3. `round-1.reason.json` 与 `round-1.integrity.json` 已由作者写好；
4. 理由和完整性的逐句复核文件存在，且可疑句数为 0；
5. `gsb_result.validate_row()` 没有报错，结果行已经写入本地 Excel；
6. `gsb_submit.py preview` 返回 `will_submit: true`。

任何一项不满足都只在本地阻塞或等待，不会提前建平台记录。

## 四通道

### 生产

`flow run --execute` 在 `production` 非空时后台启动：

```text
gsb_runner.py pipeline --parent <P> --parallel <N> \
  --execute --confirm PIPELINE
```

`pipeline` 已经包含单侧推送后的录屏、页面验收，以及两侧录完后的合并事实卡。
flow 不并起第二份录屏或事实卡，只在主循环中轮询生产进度。生产进程的 pid、命令
和日志写在 `runs/flow/producer.json`，`runs/gsb-flow-producer.log` 是子进程日志。

`--production-rounds` 默认是 2：第一次 pipeline 结束后，如果还有未推送的侧，flow
最多再补一轮，专门捡前一轮被 deferred / failed 的部分。已经 pushed / ready 的侧不会
重跑。

### 验收

生产后台运行时，flow 仍然持续处理已经两侧就绪的记录：

```text
gsb_reason.py bind-process --execute
gsb_reason.py check
gsb_reason.py review --execute --no-append
gsb_integrity.py review --execute
gsb_integrity.py check
gsb_result.py append --execute --confirm APPEND
```

`round-1.reason.json` 或 `round-1.integrity.json` 缺失时阶段是 `blocked_author`，
由作者（跑 skill 的模型）写好后流程才继续；flow 不会代写。逐句复核固定走规则模式，
复核文件只是自动产物，缺失不会把人工作品误判成“作者没写”。
`round-1.meta.json` 是可选的难度 / profile 覆盖项，不是作者必填文件。每轮最多从
`local_review` 里取 `--review-window` 条（默认 10），避免一次长复核挡住第一批评审。

**网关那侧模型只用于跑 A/B 提示词**（2026-09-29 定稿）：同一把 key 的并发额度是给跑题
用的，写理由、写完整性、逐句复核、覆盖度自查、Same 独立复核一律不再调它。
事实卡做完就报 `blocked_author`，等作者手写 `round-1.reason.json` 与
`round-1.integrity.json`，再跑规则档的 `bind-process` / `check` / `review` / 完整性复核。
`--parallel` 只表示 Claude 跑题侧的并发；`--auto-author`、`--no-auto-author`、
`--no-llm-review` 这些旧开关保留只为兼容命令行，传了也不再有任何模型调用。

### 提交

只有 `ready_submit` 的记录可以进入提交队列。`submit-order.json` 保存稳定顺序：旧记录
保持原位置，新完成记录追加，临时掉出 `ready_submit` 的编号不占位，恢复后再回到队尾。
**2026-10-01 起按最早截止优先排序**：平台 G15 按轨迹封口时间卡提交（20:00 前产出当天
20:00 前必须提交，20:00 及以后顺延次日 14:00，超时直接废弃不可返修），所以谁的截止近
谁排前面；同档之间保持先来后到，还没有产出时间（两侧未齐）的排最后，
`submit-order.json` 里同时留一份 `deadlines` 快照。

每条任务的快照带 `deadline`（产出时间 / 提交截止 / 剩余秒 / 状态），但**只在两侧都
推送以后才给**——只落地一侧时产出时间只会更晚，那时标 `pending`，不能拿来当截止。
`gsb_flow.py status` / `report` 直接给「当天截止 / 当天待提交 / 临期 / 超时未提交 /
最近一条还剩多久」，预览页每条卡片也带一个「提交截止 3 小时 27 分」的徽标。

`immediate`（默认）下每轮把当前所有 `ready_submit` 编号一次交给
`gsb_submit.py submit --mode drain --no-settle --no-repair`：验收无误一条就建单，
建单间隔由底层 `--interval`（默认 10 秒）兜着。`windowed` 下才走下面那套窗口逻辑。

平台提交由 `gsb_submit.py` 自己处理账号级锁、上传、schema、重试和记录去重。flow 只控制
节奏：同一账号的窗口读取、预览和建单用一把共享调度锁串行，避免两个项目同时伸手。
`preview` 每行带产出时间、提交截止、剩余与时效；`submit` 的队列按截止排序（探路那条
也会是队列里最急的），**已超截止的记录默认拦下不提交**（提上去必废，还会进平台查重库
连坐后面的重跑），要硬提加 `--allow-late-submit`。
`windowed` 口径下开窗前再读一次 `qc-status` 的全账号在途数，项目本地待质检与账号其他
项目在途取最大值计算剩余容量：

```text
gsb_submit.py sync-status --execute
gsb_submit.py preview
gsb_submit.py submit --mode <mode> --no-settle --no-repair --execute --confirm SUBMIT
```

`preview` 即使 flow 是 dry-run 也会跑，因为它只读平台，能提前发现本地字段问题、平台
重复 Session、文本相似度和上传文件问题。

两个口径都写 `journal.jsonl` 的 `submit` 事件（`policy` + 本次建单编号），事后可以按
事件时间核对“产出→提交”的间隔。

### 质检

`immediate` 只留一条止损（`_qc_brake`）：平台上已经出终态的样本攒到
`--qc-brake-min-settled`（默认 10）条后，打回达到一半就停止滚动、把原因写进
`_submit_stop_reason` 并结束循环，等人工看；`--no-qc-brake` 可以关掉。它不会因为
“还在质检”压住后面的数据。

**止损给临期让路**（2026-10-01 起）：打回率高确实该缓一缓，但截止就在眼前的记录缓不起。
这时 `_qc_brake` 降级成预警，只放行离截止不足 `--qc-brake-holdoff-minutes`（默认 90）
分钟的那几条，其余照旧停手，并在 `journal.jsonl` 写一条 `qc_brake_holdoff`。理由是
截止窗口里「先别提」等于把数据直接放废：不提交是必废，提交还有机会。

### 错过截止以后：重跑单侧解套

`rescue` 是给"产出时间过了截止、本地被拦下没提交"的记录用的（2026-10-01 起）。因为
产出时间取 A / B 两侧较晚的那个，**只重跑一侧**就能把它挪进下一个窗口，不用整对重跑：

```bash
python3 scripts/gsb_flow.py rescue --parent "$PARENT" --range 12          # 先看计划
python3 scripts/gsb_flow.py rescue --parent "$PARENT" --range 12 \
  --wait-until-cutoff --execute --confirm RESCUE
```

流程：选侧（默认 `auto` = 后收尾的那一侧）→ 时间窗判断（现在跑还会落回同一个当日窗口
就等过截止，或者明确拦下）→ 归档旧 `reason` / `integrity` 成 `.prev-<时间戳>`、删掉
`*-review.json` / `same-adversarial.json`、把结果表那行摘掉（`gsb_result.py drop`，
备份在 `runs/result-dropped-<时间戳>.json`）→ `gsb_runner.py pipeline --rerun --side <侧>`
重跑这一侧（容器重建、工作区重铺、轨迹与快照整体换新）并重录屏、重验收 → 重出事实卡 →
回报新的产出时间与截止，并提醒作者按新轨迹重写理由与这一侧的完整性描述。

之后记录回到 `blocked_author`（reason 被归档了就缺文件），作者写完再由 flow 正常复核、
落表、按新截止提交。它不占 flow 锁（用 `runs/flow/rescue.lock`），所以批次可以一边跑
一边解套；重跑的这一侧会走整机共享并发额度，不会把网关打爆。

**`rescue` 不碰平台上判废弃的记录**（2026-10-02）：已经有提交状态的编号、以及结果表里
`数据状态=废弃` 的编号都会被拦下报「不需要解套」。判废弃是终态，要补这一条得由用户明确
决定：先清空那行的 `提交状态`（`drop` 只摘没建过单的行），再 `gsb_result.py drop` 摘掉
它，然后按新题或重跑走。

反过来也要注意：**想重跑的记录别先标 `数据状态=废弃`**。`abandoned` 在 flow / 看门狗那
一侧算已交付，标上去就不再有欠账提示了；错过截止但想重跑的直接跑 `rescue`，它会先把
结果表那行摘掉，再重跑单侧。

**收工条件只有三个**（2026-10-02 起）：整批都建过单或落到终态、`--max-hours` 到顶、
平台侧触发止损。**"连续几轮没进展"不再是退出理由**——凌晨那次就是 flow 02:56 因为没进展
退出，而唯一会重启它的 agent 轮次 04:01 被 `idle timeout waiting for SSE` 掐断，整批空转
到早上才被人唤醒。现在只剩 `blocked_author` 时 flow 保持在线，按 `--idle-poll-seconds`
（默认 300 秒）放慢轮询，把 `未交付` / `等作者` / 下一步写进 `runs/flow/waiting.json`；
真的停下时把原因写进 `runs/flow/stop.json`。老口径要显式加 `--idle-exit-cycles N`。

没有 `ready_submit`、生产也停了，flow 收工后不等平台把在途质检跑完。结论跟进用
`gsb_flow.py qc`（只读回写）或 `gsb_submit.py watch` / `sync-status` / `audit`。
兜底的那一层是 `gsb_watchdog.py`，而且**由 flow 自己挂**：`gsb_flow.py run/resume --execute`
拿到锁后会 detach 一个常驻看门狗（每 600 秒检查一次，`--watchdog-interval` /
`--watchdog-max-hours` 可调，`--no-auto-watchdog` 关掉），还有没交付的数据、flow 不在跑，
就按 `runs/flow/flow-args.json` 记的原命令行把 flow 拉起来；整批交付完它自己退出。手动跑
时默认 dry-run，写操作要 `--execute --confirm WATCHDOG`；想彻底停一批用
`gsb_watchdog.py pause --parent <P>`（恢复用 `resume`）。

`windowed` 仍从 `probe-count` 个候选里先提 `submit-window` 条探路：

1. 探路窗口还没出终态时，不再新建记录；
2. 探路窗口全部出终态后，继续提交探路批次剩余编号；
3. 探路终态样本里打回达到一半时，立刻停止滚动提交；
4. 探路全部通过后，再按普通提交顺序滚动开窗。

`submit_mode=drain` 只完成建单；`strict` 和 `guarded` 保留底层的账号级 QC 背压。
`qc_passed` 和 `abandoned` 是终态；`未通过` 只是一条否定状态，不会被当成通过。

## 状态机

| 阶段 | 含义 | flow 的动作 |
|---|---|---|
| `production` | 至少一侧还没 push | 后台 pipeline |
| `evidence` | 两侧已 push，缺录屏/验收/事实卡 | recorder + facts + acceptance |
| `blocked_author` | 缺理由或完整性源文件 | 报作者处理（不代写、不调网关模型） |
| `local_review` | 复核文件缺失或还有可疑句 | 自动复查，可疑时等作者改 |
| `ready_submit` | 本地闸门全过，还没建单 | 结果落表后立刻建单（`windowed` 下才进窗口） |
| `submit_queued` | 已记入本地提交队列 | 等 preview（`windowed` 下还等窗口） |
| `qc_pending` | 平台还在质检 | 轮询 sync-status |
| `qc_repairable` | 平台判可返修 | 人工改文案后 `repair` |
| `qc_passed` | 平台通过 | 完成 |
| `abandoned` | 不可返修或已废弃 | 终态：停止重提，不换题、不重新出题、不重跑；算已交付（看门狗不会因它拉 flow） |
| `superseded` | 提示词、repo 或基准提交代际变化 | 不再使用旧证据 |
| `skipped` | 代码理解等不占结果表的任务 | 跳过 |

## 失败分流

- 生产侧 deferred / 失败：先由 pipeline 自己重排；仍失败时进入 `production` 或
  `blocked_infra`，用 `resume` 补。
- 录屏失败：保留失败 attempt，修好环境后重跑 `flow resume`。
- 理由或完整性可疑：先自动复核；复核仍报可疑时留在 `local_review`，由作者按
  `brief` / `digest` 改写，不能绕过。
- Same 的独立复核：不再调网关模型，一律记「模型复核不可用」，由作者跑
  `confirm-same` 留痕才算过。
- 平台可返修：`flow repair` 调用底层 `fix`，仍受平台账号锁和预览闸门约束。
- 平台不可返修：`abandoned`，不发 PUT。**平台上判废弃的是终态**（2026-10-02 甲方口径）：
  不换题、不重新出提示词、不重跑模型、不重录屏，结果表留一行即可；看门狗与 flow 把它
  算作已交付（`delivery_snapshot` 的 `discarded`），不会因此把整批重新跑一遍。真要补
  这一条由用户明确决定：先清空那行的 `提交状态`，再 `gsb_result.py drop` 摘掉它。
- flow 锁残留：`flow recover --execute` 只在 pid 确实死后删除锁，并清理残留容器。

## 恢复命令

```bash
python3 scripts/gsb_flow.py status --parent <P> --range 1-36
python3 scripts/gsb_flow.py report --parent <P> --range 1-36
python3 scripts/gsb_flow.py resume --parent <P> --range 1-36 \
  --auto-submit --submit-mode drain --execute --confirm FLOW
python3 scripts/gsb_flow.py qc --parent <P> --range 1-36 --execute
python3 scripts/gsb_flow.py repair --parent <P> --range 1-36 --execute
python3 scripts/gsb_flow.py recover --parent <P> --execute
```

`status`、`plan`、`report` 是只读推导；只有显式 `--execute` 或 `run` 的实际动作才会
写 `runs/flow/` 和结果表。`resume` 会立即推进并可能提交平台，因此必须带
`--confirm FLOW`。`repair` 的 `--execute` 只用于底层 `fix`，不会重新跑模型；
flow 或孤儿 producer 还在运行时，`recover` 会拒绝清理容器。

## 多项目批量

默认多项目入口只跑 `gsb_supervise.py`。只有显式加 `--auto-submit` 后，每个项目
内部才改用 `gsb_flow.py run`，项目之间仍由 `gsb_batch.py` 按共享 `--parallel`
份额叠着跑：

```bash
python3 scripts/gsb_batch.py run --root <ROOT> --projects all \
  --parallel 5 --auto-submit \
  --submit-mode drain --execute --confirm BATCH
```

`gsb_batch.py` 把 `runs/flow/flow.lock` 也算作项目活锁，避免同一个项目同时出现
supervise 与 flow。滚动提交模式下，`--skip-done` 不再只看本地交付，还要求范围内每条
结果行都已经有提交状态。提交通道默认即时（验收过一条立刻建单），要回窗口口径加
`--submit-policy windowed`；账号级限速由 `gsb_submit.py` 自己收口，不能通过多起项目
绕过。
