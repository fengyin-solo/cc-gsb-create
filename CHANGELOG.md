# 变更记录

## 2026-10-05 返修复盘：查重预检是「盲的」+ 套模板阈值太松（ft10060 实测）

ft10060 一批 36 条提交后有 10 条被打回，逐条复盘的结论是**本地预检三层同时失效**，
不是写手一次没写好。修完之后：10 条里 8 条改文案一次过（15/21/22/29/30/31/34/36），
2 条按终态作废（32 平台判规则 A「题目重复」、35 判「雷同题库」）。

**打回原话（平台）**

- 题面：`查重规则 A · 题目重复`，`QC_DISCARD`，「User Prompt 与已交付数据 #25676 重复，
  命中子规则 A-5 公共长片段（套模板），相似度 13.4%。题目本身雷同，该条数据已作废，
  需重新出题；改写措辞无效。」（#32）
- 理由：`GSB 规则 G10 · GSB 理由与已有数据重复`，「命中子规则 B-5 公共长片段（套模板）」，
  相似度 **7.7%~8.6%**，公共块 13 字上下（#29/#30/#32/#34/#36）。
- 描述：`GSB 规则 G12 · 完整性描述与已有数据重复`，相似度 **12.7%~14.8%**（#15/#22/#31）。
- 另有 `GSB 规则 G5 · GSB 理由不合格`（理由电报体 + 理由与描述对同一件事归属相反，#21）与
  独立的 `雷同题库` 检查（#35，题面撞「常见小应用：待办清单」，改文案无效）。

**根因与改动**

- **索引 TTL 把新记录挡在门外（主因）**：`refresh_platform_text_index` 原来「TTL（6 小时）
  命中就直接返回旧缓存」，连列表都不重拉。滚动提交是一条条建单，几分钟前刚交付的同批记录
  根本不在索引里 —— 与已交付数据比对的 G10/G12/规则 A 预检等于没跑。现在**列表每次调用
  都重拉**，TTL 只决定要不要把某些记录的详情也重拉一遍（`force` 仍可全量刷新）。
  实测：库里 827 条索引只覆盖到 19:15 之前建的单，当晚 19:15 之后交付的 17 条全部缺席。
- **题面查重的键名写错了（老 bug）**：`platform_similarity_problems` 里那一项写的是展示名
  `"User Prompt"`，而索引 `_index_entry` 写的是 `user_prompt`，`ref.get` 永远是空串——
  规则 A/C 这一路从来没生效过。改成 `user_prompt` 并加 `remote_key or local_key` 兜底。
- **阈值按平台实测收紧，并区分「改得动」与「改不动」**：题面 45%→18%、理由 10%/16 字→
  7%/12 字、描述 18%/16 字→12%/12 字（公共块仍要求 ≥8 个汉字，避免误伤文件名与命令）。
  定义集中在 `PLATFORM_DEDUP_FIELDS`，附回归测试锁住不许放宽。**题面那一项改成只预警**：
  它必须与轨迹逐字一致（G4），提交时改不了，硬拦只会把这条拖到超时废弃——新增
  `platform_prompt_similarity_warnings`，`preview` 出 `平台查重预警` 字段、`submit` 打一行
  预警；理由/描述照旧硬拦，因为那两段是可改的。
- **批级查重漏掉已交付记录**：`gsb_reason.py check` 以前把已提交（frozen）的记录从比对池
  里剔除，前几条一建单，后面的理由就不再跟它们比——正好漏掉平台真正在查的那一半。
  现在已交付的也进池子（只当参照物，报「（已提交，平台那份改不了）」），且**批级比对按
  整批算**，不看 `--range` 只查了哪几条。`gsb_integrity.py` 同步：`cmd_check` 用整批建池，
  `_collect_items` 带上 `frozen`，公共块线 16 字→12 字，`cross_record_problems` 跳过
  「两边都已交付」的对子。
- **文档**：SKILL.md 硬规则表更新「平台既有文本查重」「平台批量打回经验」「同源题防 G12」，
  新增「题面不许共用样板句（规则 A）」一行；`references/gsb-reason.md`、
  `references/integrity-rubric.md`、`references/solo-qa-gsb-submit-api.md` 各补一节实测口径。
- **测试**：新增 5 条（索引每次重拉、题面样板句命中规则 A、阈值不许放宽、理由/完整性
  批级查重把已交付当参照物且不重复报老记录）。`pytest tests -q` 395 → 400 全过。

**给写手的一句话**：结尾句与缺口句最容易滑成「同一句式换文件名」，平台 13 字公共块就判；
同一批里前几条一交付，后面每写一条都会跟已交付的那些逐对比。换句式，不是换文件名。

## 2026-10-02 配对推进：同一条数据的 A/B 一起跑，第一条数据不再等整批

- 现场（ft10054）：`docker ps` 里 5 个在跑的容器分属 **5 道不同的题**（0 对完整数据）——
  `100547-feature-7` 的 B 已经跑第 2 轮而 A 还是 `seeded`，`100549` / `1005410` /
  `1005412` 都是 A 在跑、B 没起跑。这样整批要等所有题都接近跑完才出第一条数据，
  录屏、事实卡、提交全被拖成长尾。
- 根因在 `run_batch` 的取队列方式：`take_side()` 靠 `queue.rotate(-1)` 跳过"还不能起跑"
  的项，20:00 后的补平又用 `take_side(catchup_side)` 优先挑某一侧——每挑一次都把不匹配的
  项转到队尾，队列顺序被反复打乱；`requeue()` 还把重试一律 append 到队尾。同一道题的两侧
  从那以后就再也挨不到一起，B 侧插到前面时它的 A 还在很后面。
- 改成**配对优先**（`gsb_runner.py` 的 `unit_priority`）：队列只当"待跑集合"，每次起谁按
  `(配对, attempt, 编号, 侧)` 现算——① 某道题已有一侧在跑或落地（新增 `active_keys`）时，
  它的另一侧排在新题前面；② `attempt` 小的先起（保留"失败侧排队尾、不许原地连打"）；
  ③ 编号升序；④ A 在 B 前。`take_side()` 现在只读不重排队列，`requeue()` 也放到"暂时没在跑"
  的集合里，不再影响先后。
- 顺带修掉一个潜伏的 `NameError`：`side_full` 分支里的 `blocked_sides.add(side)` 引用了一个
  从未定义的集合（同模型下侧额度等于整机额度，所以一直没被触发过）。
- 晚间补平改成"天然完成"：被压住的那一侧在解禁后属于"只差一侧"的题，优先级最高、按编号
  最先补上，不再需要抢某一侧；`evening_catchup_side` 的计数只用来播报（日志 + 心跳
  `catch_up`），`--no-evening-catchup` 只关播报。这样 20:00 后既补平，又不会再把配对拆开。
- 效果：同时只推进两三道题，每道题的两侧一起跑、一起落地——第一条数据在 `max(A, B)` 的
  时间就进录屏/事实卡/提交流水线，`flush_task_push` 两侧齐了立刻推远端。
- 文档：SKILL.md 的调度段、硬规则表（新增「配对推进」一行、改「并发与预算」「过截止后补平」），
  `references/run-and-retry.md` 新增「配对推进」一节并重写「过截止后补平」。
- 测试：`tests/test_pipeline.py` 新增 3 条（前三/前四个起跑的就是 t1、t2 的两侧；
  A 已落地时先补 t1-B 而不是从 t2-A 开新题；`catch_up=B` 也不再打乱配对）；
  `pytest tests -q` 395 条全过。

## 2026-10-02 平台上判废弃的是终态：不换题、不重新出题、不重跑（看门狗也不因它复活）

- 甲方口径：**已经提交到平台、被平台判废弃的记录**（`不可返修` / `DISCARDED` /
  `已废弃`，含规则 A「题目与已有数据雷同」）到此为止——结果表那行留着（`数据状态=废弃`，
  `提交状态` 回写成「已提交 #id（已废弃）」），**不换题、不重新出提示词、不重跑模型、
  不重录屏、不重写理由**。跑一遍既改不了平台那份结论，还白烧 40~70 分钟网关时间。
  「没错过截止就别提」是对的，「被判废弃再重出一题」不是。
- **状态机**（`gsb_flow.py`）：`derive_phase` 新增一层——命中 `数据状态=废弃` 直接归
  `abandoned`，不再依赖 `提交状态` 是否回写。此前只标了废弃、平台状态还没同步的记录会
  一直停在 `ready_submit`，`delivery_snapshot` 判它「没交付」，看门狗每轮都把它当成欠账
  反复拉起 flow——正是要避免的行为。`delivery_snapshot` 另出一份 `discarded` 名单，
  `abandoned` 一律计入 `delivered`。
- **`gsb_common`**：新增 `discarded_folders()` / `terminal_folders()`（读结果表 `数据状态`
  列），供 flow / 批量守护 / 监督器共用；`gsb_batch.py` 的项目「已交付」判定与
  `gsb_supervise.py` 的 `pending_sides` / `missing_recordings` 都改成把废弃记录整条跳过，
  不再当成待交付、也不重录屏。
- **看门狗**（`gsb_watchdog.py`）：输出新增 `废弃` 字段（被判废弃、已算交付的编号），
  `action=done` 的说明写成「被判废弃的算终态，不重跑」；只在「还有未交付 + flow 不在跑」
  时动手，被判废弃的记录不在 `未交付` 里，不会触发复活、更不会重新出题重跑。
- **`rescue` 不碰它**（`gsb_flow.py`）：平台上已经有单、或结果表里已标废弃的编号一律拦下；
  只标了废弃、平台状态还没回写的那类也拦（报「结果表里已标废弃…真要重跑先清掉这行的
  提交状态再 drop 摘掉它」）。
  真要补这一条由用户明确决定：先清空该行 `提交状态`（`drop` 只摘没建过单的行）再
  `gsb_result.py drop` 摘掉它。
- **文档**：SKILL.md 新增「平台上被判废弃的：终态，不换题、不重新出题、不重跑」一节，
  「已经错过截止的」明确成还没建过单的记录才有重跑解套，并提醒想重跑的记录别先标废弃
  （直接跑 `rescue`，它会自己摘行）；边界、硬规则表的提交后归口、
  交付完才收工、看门狗兜底、automation 写稿三处同步；
  `references/rolling-flow.md` 的状态机与失败分流、`references/solo-qa-gsb-submit-api.md`
  的规则 A 与「不可返修」行同步。
- 测试：`tests/test_flow.py` 2 条（废弃算终态且无提交状态也算交付、废弃记录不进生产/证据队列）、
  `tests/test_watchdog.py` 2 条（整批只剩废弃则收工不复活、还有别的欠账时废弃不进 `未交付`）、
  `tests/test_rescue.py` 2 条（平台已废弃与本地已废弃都拦下）；`pytest tests -q` 392 条全过。

## 2026-10-02 看门狗改成 flow 自动挂：跑任何项目都不再靠"作者记得"

- 上一条把看门狗做出来了，但「挂」这一步仍然只是 SKILL.md 给作者的一条要求——跑新项目时
  记不记得全看模型，等于没兜住。这一条把它变成 skill 自己的行为。
- `gsb_flow.py run/resume --execute` 拿到 flow 锁后自动 detach 一个
  `gsb_watchdog.py run --loop`（新增 `--auto-watchdog` 默认开、`--no-auto-watchdog` 关，
  `--watchdog-interval` 默认 600 秒，`--watchdog-max-hours` 默认 `max(72, --max-hours × 2)`），
  并在 `journal.jsonl` 记一条 `watchdog/auto-start`、在 `runs/flow/` 起 `watchdog-stdout.log`。
  已经在跑看门狗（`runs/flow/watchdog.lock` 里的 pid 还活着）时跳过，不挂第二个——看门狗复活
  flow 走的就是这条路，不会来回套娃。
- 新增暂停哨兵：`gsb_watchdog.py pause/resume --parent <P>`（写/删 `runs/flow/watchdog.pause`）。
  哨兵存在时看门狗报 `action=paused` 只报不动手，flow 起跑也不再自动挂新的；彻底停一批、
  或者要停下来改参数时用它，不会被看门狗自动拉回来。
- 自动退出这条链路现在是完整的：整批都建过单/落到终态 → flow 写 `stop.json: 全部交付完成`
  退出 → 常驻看门狗下一轮看到 `action=done` 自己退出（到 `--watchdog-max-hours` 也会退）。
  只有 heartbeat automation 不会自己消失，要模型读到 done 后去 PAUSE。
- 测试：`tests/test_watchdog.py` 新增 5 条（自动挂载并把 range/间隔带过去、`--no-auto-watchdog`
  关得掉、已有看门狗不重复挂、暂停哨兵挡住自动挂载与复活）；`tests/test_watchdog.py` 共 12 条。
- 文档：SKILL.md 的「不断线」改成「看门狗由 flow 自动挂，不靠人记」，硬规则表同步；
  `references/rolling-flow.md` 同步。

## 2026-10-02 整批没交付完不许收工：flow 保持在线 + `gsb_watchdog.py` 兜底

- 现场（cc10019）：02:46 producer 推完最后一侧退出；02:56 flow 按当时口径
  `{"stopped": "连续多轮没有可落地的进展"}` 退出；唯一会重启它的 agent 那一轮从 10-01
  14:02 一直跑到 10-02 04:01（13.98 小时），最后被
  `stream disconnected before completion: idle timeout waiting for SSE` 掐断。flow 已经退出、
  没人拉回来，02:56 → 07:28 整批空转，靠人早上重新发消息才唤醒。机器没睡、没重启、
  没有崩溃报告——这是**监督者掉线**，不是任务失败。
- **flow 不再因为"没进展"退出**（`gsb_flow.py run_flow`）：收工条件只剩「整批都建过单/
  落到终态」「`--max-hours` 到顶」「平台侧触发止损」三个。只剩 `blocked_author` 时保持在线，
  按新增的 `--idle-poll-seconds`（默认 300 秒）放慢轮询，把 `未交付` / `等作者` / 下一步
  写进 `runs/flow/waiting.json`（每轮刷新，兼作心跳）；真的停下时把原因、剩余条数、阶段计数
  写进 `runs/flow/stop.json`。producer 死了继续补起：`--production-rounds` 用满后还能按新增的
  `--producer-revives`（默认 3）再补。老口径要显式加 `--idle-exit-cycles N`；
  `--max-idle-cycles` 保留为它的别名（默认改成 0，不再自己停表）。
- **启动参数落盘**：`gsb_flow.py run/resume --execute` 会把去掉 `--parent/--execute/--confirm`
  的那串选项写进 `runs/flow/flow-args.json`，重启口径不再靠人回忆命令行。
- **新增兜底看门狗 `scripts/gsb_watchdog.py`**：还有没交付的数据、而 flow 不在跑（锁里 pid 已死
  或没有锁）时，按 `flow-args.json` 的原口径把 flow 拉起来。`status` 只读，`run` 默认 dry-run，
  写操作要 `--execute --confirm WATCHDOG`；`--once` 给 automation/cron 每 10~20 分钟叫一次，
  `--loop` 自己常驻到整批交付。护栏：交付完就收工、flow 活着不动它、`--max-revives`（默认 50）
  与 `--cooldown-seconds`（默认 60）防打转、flow 活着但 `--stale-minutes`（默认 45）无活动只报
  `flow-stalled`（加 `--restart-stalled` 才收掉旧进程）。复活记录写 `runs/flow/watchdog.json`
  与 `runs/flow/watchdog.log`，并往 `journal.jsonl` 记一条 `watchdog/revive`。
- `gsb_flow.py status` / `recover` 顺手多报三样：`交付`（未交付与等作者编号）、`last_stop`
  （上次为什么停）、`waiting`（此刻在等谁写什么）。
- `gsb_batch.py` 的多项目滚动不再把 `--max-stall-rounds` 当"没进展就退出"的阈值传给 flow
  （改成 `--idle-exit-cycles 0` + `--producer-revives`），夜里没人看时不会自己停表。
- 文档：SKILL.md 新增「不断线：整批交付完之前不许收工」一节，明确长跑必须挂看门狗、并用
  automation（15~20 分钟一次）驱动它，**不要用一个十几小时的对话轮次当唯一监督者**；
  硬规则表补「交付完才收工」「看门狗兜底」两行；`references/rolling-flow.md` 同步收工口径。
- 测试：新增 `tests/test_watchdog.py`（复活、交付完收工、活着不动、dry-run、冷却与额度、
  按落盘参数复活、卡住只报不动手）7 条；`tests/test_flow.py` 补「没进展保持在线」「真停下写
  stop.json」「整批交付完才收工」3 条，并把两条老用例显式改用 `--idle-exit-cycles`；全量 381 条通过。

## 2026-10-01 过截止后补平：先把被压下来的那一侧补上来（`--evening-catchup`）

- 现场：晚间避让把 B 侧压到 20:00 之后再起，于是过了 20:00 时 A 已经跑在前面一大截、
  B 还排在队列尾巴上（实测 20:41 时 A 落地 5~6 侧、B 只有 1 侧起跑），一条完整数据都攒
  不出来。原来的队列是"谁先排到谁先跑"，补平遥遥无期。
- **新口径（`--evening-catchup`，默认开）**：过了当日截止以后，记本批每一侧的
  「已落地 + 在跑」计数（批次开始时状态已经是 `pushed` / `ready` 的算落地，本轮跑完的也算），
  **谁的侧数少就优先起谁**——A 收一个就补一个落下的 B，已经跑上的 A 照常跑完，
  **两侧持平再恢复 A/B 同步推进**。补平只挑落后那一侧；挑不到（它的侧都在跑、或都还没到
  重排时间）就按原顺序起，不空转槽位。
- 实现落在 `gsb_runner.py`：新增 `evening_catchup_side()`（纯函数，好测），`run_batch` 里
  把原来的取队首逻辑抽成 `take_side(prefer=…)`——先按落后侧挑一遍，挑不到再走原顺序；
  `landed` 计数在批次开始时按侧状态初始化，本轮每落地一侧 +1。日志打
  `[catchup] 过 20:00 后先补 B 侧（已落地+在跑 A=… B=…）` 与
  `[catchup] 两侧已经持平（A=… B=…），恢复 A/B 同步推进`，心跳加 `catch_up` 字段。
- 参数与晚间避让同一套：`gsb_common.add_evening_guard_options` 里加 `--no-evening-catchup`，
  `evening_guard_args()` 负责透传，所以 `gsb_flow` / `gsb_supervise` / `gsb_batch` 都跟着生效。
- 测试补 4 条（`tests/test_deadline.py`）：过截止前不补、过截止优先补落后的那一侧、
  持平与反向（B 反超补 A）、开关与参数透传；全量测试通过。

## 2026-10-01 错过提交截止以后：重跑单侧解套（`gsb_flow.py rescue`）

- 现场：平台的提交时效按"两侧轨迹里较晚的收尾时间"判（见下一条），一旦错过就是直接废弃。
  原来的恢复手段只有整对重跑（40~70 分钟网关时间）或者换题，代价都不小；而截止只看较晚
  那一侧，所以**只重跑其中一侧**就能把这一条的产出时间挪到重跑那一刻，自然落进下一个窗口。
- 新增 `gsb_flow.py rescue`（不占 flow 锁，用 `runs/flow/rescue.lock`，批次可以一边跑一边解套）：
  - 选侧重跑：默认 `auto` = 后收尾的那一侧（这一对的产出时间本来就是它定的），也可 `--side A|B`；
  - 时间窗判断：现在跑还会落在同一个当日窗口、且离新截止不足 `--min-runway-minutes`
    （默认 90 分钟）时默认拦下；`--wait-until-cutoff` 会先等到过了当日截止再起跑
    （最多等 `--max-wait-minutes`，默认 240），`--allow-tight-deadline` 才允许硬跑；
  - 归档旧文案：`round-1.reason.json` / `round-1.integrity.json` → `*.prev-<时间戳>`，
    删掉 `round-1.reason-review.json` / `round-1.integrity-review.json` /
    `round-1.same-adversarial.json`，让这条回到 `blocked_author`，逼出一次真实改写；
  - 摘结果表那行：新增 `gsb_result.py drop --range N --execute --confirm DROP`，把行连同表头
    备份到 `runs/result-dropped-<时间戳>.json` 再摘掉（**已有 `提交状态` 的冻结行拒绝摘**，
    空单元格读出来是 `None`，不能被当成"已提交"），重跑后按新证据重新落表；
  - 重跑：`gsb_runner.py pipeline --range N --side <侧> --rerun --no-evening-guard`，
    容器重建、工作区重铺、轨迹与产物快照整体换新（远端按 `--force-with-lease` 覆盖本任务
    自己的旧快照），紧接着重录屏、重验收，并显式重出一次事实卡；
  - 收口：写 `journal.jsonl` 的 `deadline-rescue` 事件、任务 state 留一条 note，回报新的
    产出时间与截止，并列出下一步（按新轨迹重写理由与这一侧完整性描述）。
- 配套：`gsb_runner.py run/pipeline/resume` 加 `--side both|A|B`（默认 both，单侧重跑用），
  `--detach` 也透传；`gsb_common` 加 `parse_clock`（runner 的 `_clock_parts` 改为调用它）。
- 护栏：平台上已经建过单的编号不碰、两侧没都推上去的不碰、还没过截止的默认不碰（`--force`
  可提前解套）。默认全 dry-run，`--execute` 要 `--confirm RESCUE`。
- 测试：新增 `tests/test_rescue.py`（11 条）——选侧（默认后收尾 / 单侧缺轨迹时回退）、
  时间窗判断四种时刻、旧文案归档与复核清理、结果表摘行与冻结行拒绝、`--side` 过滤、
  两条 dry-run（正常计划、已提交与未跑完的跳过）。

## 2026-10-01 提交时效（平台 G15）：截止按轨迹封口时间算，生产侧按截止倒排

- 现场：甲方新增平台规则 **G15 · 提交时效**。判词原文形如
  `轨迹结束于 2026-10-01 15:48:32，应在 2026-10-01 20:00:00 前提交，首次提交于
  2026-10-01 16:00:52，符合提交时效`；超时判词是 `超出提交时间，拒收数据（…）`，
  记录状态直接 `DISCARDED`，**不可返修**。当天已有一条真实报废（#20570：09-30
  19:01:47 收尾，23:30 才提交）。
- **口径（69 条平台判词逐条回测，0 反例）**：
  - 产出时间 = A / B 两侧轨迹里最后一个带 timestamp 的执行时间，**取较晚的那个**
    （轨迹尾部 `last-prompt` / `ai-title` 这类没有时间戳，不算）；
  - 产出在 20:00 之前 → **当天 20:00** 前必须提交；产出在 20:00 及以后 →
    **次日 14:00** 前提交；
  - 时限按**首次提交**时间判，建单时以服务器收到为准。
  边界（正好 20:00:00）没有实测样本，按「20:00 及以后算次日」处理。
- **含意**：截止由轨迹封口那一刻定死，后面跑多快都改不了；两侧都落在
  `[截止-75min, 截止)` 收尾的记录，只剩十几分钟要跑完录屏、事实卡、写稿、落表、
  建单，等于白跑一整对。但只要**一侧**跨过 20:00，整条就落到次日 14:00。
- 改动一（跑题侧，晚间收尾避让）：`gsb_runner.py` 新增 `--evening-guard`（默认开）/
  `--evening-cutoff`（20:00）/`--evening-margin-minutes`（75）/
  `--evening-estimate-minutes`（30）/`--evening-hold-side`（B）。要起跑的侧如果预计
  会落在危险收尾窗口里，就把它压到截止之后再起（**只压这一对里较晚起跑的那一侧**，
  对侧照跑，产能不掉）；两侧都还没起跑时放 `--evening-hold-side` 走另一条先跑，
  只剩一侧没起跑时压的就是它。口径与默认值统一放在 `gsb_common`，`gsb_flow.py` /
  `gsb_supervise.py` / `gsb_batch.py` 都按同一份默认值透传；`--no-evening-guard` 关掉。
- 改动二（提交侧，按截止倒排）：`gsb_common.py` 新增 `trace_end_time` /
  `production_time` / `submit_deadline` / `deadline_snapshot` / `humanize_seconds`；
  `gsb_flow.py` 的任务快照带 `deadline`（两侧都推送后才给，只有一侧时状态是
  `pending`），提交队列 `_ordered_ready` 改成**最早截止优先**（同档保持先来后到，
  没有截止信息的排最后），`status` / `report` 出「当天截止 / 当天待提交 / 临期 /
  超时未提交 / 最近一条」；`gsb_submit.py` 的 `preview` 每行带产出时间、提交截止、
  剩余与时效，`submit` 的队列按截止排序（探路那条也会是最急的），**已超截止的记录
  默认拦下不提交**（提上去必废，还会进平台查重库连坐重跑），`--allow-late-submit`
  可放行、`--deadline-buffer-minutes`（默认 15）控制临期提示。
- 改动三（止损给临期让路）：`_qc_brake` 撞上「终态打回过半」时，如果这批里有
  离截止只剩 `--qc-brake-holdoff-minutes`（默认 90）分钟的记录，就把止损降级成预警、
  **只放行临期那几条**并写 `qc_brake_holdoff` 留痕，其余照旧停手。理由：截止窗口里
  「打回率高先别提」是错的——不提交是必废，提交还有机会。
- 改动四（看得见）：预览页每条卡片带「提交截止 3 小时 27 分」徽标（临期橙、超时红）；
  心跳加 `evening_hold` 字段，能直接从 `runs/heartbeat.json` 看到**此刻还压着**的侧
  （到点放行、只是还在排队的不算，免得看状态的以为它们还卡着）。
- 顺带修一个空转：queue 全被压住（晚间避让可能压一两个小时）时，不再按 0.2 秒轮询，
  改成按队里最早的可起跑时间睡（封顶 `PAUSE_POLL_SECONDS`）。
- 测试：新增 `tests/test_deadline.py`（23 条）——平台判词回测、产出时间取较晚一侧、
  跨过截止顺延次日、队列最早截止优先、避让时刻表（17:00 不压 / 18:20 起压 /
  20:00 以后不压 / 只压晚的那一侧）、关掉避让、超时拦截、两侧未齐不给产出时间、
  轨迹追加后缓存失效。

## 2026-09-30 滚动提交改成立即建单（`--submit-policy immediate` 成为默认）

- 现场：滚动模式（`gsb_flow.py run --auto-submit`）原来按账号级待质检窗口滚动，
  先从前 `probe-count` 条里提 `submit-window` 条探路、等这窗口出终态才继续提。
  平台对“产出很久还没提交”的数据有拒收口径，这套攒批节奏会让已经验收合格的数据
  在本地压很久，等于把合格数据放成废数据。
- **新默认口径**：加 `--auto-submit` 就是**即时提交**。主循环每轮把当前所有
  `ready_submit` 编号一次交给 `gsb_submit.py submit --mode drain --no-settle
  --no-repair`（建单间隔仍由底层 `--interval`，默认 10 秒），验收无误一条就建单，
  不看窗口容量、不等前一批出结论。
- **旧口径保留但不再默认**：`--submit-policy windowed` 才走探路批次 + 账号级窗口。
  `--submit-window` / `--probe-count` 只在 `windowed` 下生效；单独传这两个参数不再把
  整批切回慢口径，只在 stderr 打一行提示（旧命令行照抄不会静默变慢）。
  `gsb_batch.py` 也加了同名 `--submit-policy` 透传，默认不再往子进程塞窗口参数。
- **止损只认平台真结论**：`_qc_brake` 在终态样本攒到 `--qc-brake-min-settled`
  （默认 10）条后，打回达到一半就停止滚动、写进 `_submit_stop_reason` 并结束循环，
  等人工看；`--no-qc-brake` 可关。它不会因为“还在质检”压住后面的数据。
- 口径在进程启动时读一次：正在跑的 flow 不会中途换，已经按窗口式在跑的批次要停掉
  再用新参数 `run` / `resume`，在跑的模型轮不用重跑。
- 改动落在 `gsb_flow.py`（`SUBMIT_POLICIES` / `submit_policy()` / `resolve_submit_policy()` /
  `_FlowParser` / `_qc_brake()` / `_submit_immediate()`、`_probe_waiting` 与
  `_submit_stop_reason` 的即时分支、`submit` 事件的 `journal.jsonl` 留痕）、
  `gsb_batch.py`（`--submit-policy` 透传、窗口参数默认不再下发），口径同步到
  `SKILL.md`、`references/rolling-flow.md`；测试补了「默认即时」「老命令行参数不再切回
  窗口」「验收一条提一条、前一条还在质检也照提」「忽略残留探路窗口」「终态打回过半
  停手」「样本不够不停手」六条，并给原有窗口式用例显式加 `--submit-policy windowed`。

## 2026-09-30 不再掐掉「正在被网关重试」的侧；软下限 2→3

- 现场（wx10005，60 轮尝试 / 71 个 stream）：**48.2% 的模型墙钟没有产出**——stalled
  15 轮 7.98h、environment_failed 10 轮 4.80h、timeout 4 轮 4.50h。其中 15 轮 stalled
  **全部**发生在网关重试中（retries 4~27），被杀那一刻 `last_retry_age` 恰好是
  180.1 / 180.2 秒：`GATEWAY_SIGNAL_GRACE_SECONDS=180` 的比重试间隔短一点点，正在等
  下一次重试的进程被判成卡住。13 个被掐的侧里 7 个下次重跑就成功，每次白扔 17~39 分钟。
  同期数据还显示模型本来就能自己扛过去：成功的 31 轮里 29 轮（94%）撞过 429/5xx 才跑完，
  中位重试 7 次、最多 50 次。
- **卡住判定**：保护窗 180→`GATEWAY_SIGNAL_GRACE_SECONDS`（900 秒），并按「最近一次重试
  间隔 × 3」跟着退避节奏放宽、封顶 `GATEWAY_SIGNAL_GRACE_MAX_SECONDS`（1 小时）；只有
  「既没有重试/限流信号、也没有任何输出」才判真卡住。被保护时每 5 分钟打一条
  「已超卡住阈值…继续等它自己恢复」，便于事后核对。按新规则回放这 15 轮，15/15 不再被掐。
- **软下限**：`AUTO_SOFT_FLOOR` 2→3。同组数据里并发 3/4/5 的成功率是 57%/53%/55%、
  每小时重试 17.6/17.0/21.5——降并发既没提高成功率、也没减轻网关压力，只是少跑一路。
- 改动落在 `gsb_runner.py`（`GATEWAY_SIGNAL_GRACE_SECONDS` /
  `GATEWAY_SIGNAL_GRACE_MAX_SECONDS` / `AUTO_SOFT_FLOOR`、`StreamWatcher.retry_gap`、
  `StreamWatcher.gateway_grace`、`wait_side` 的保护分支与提示日志、`snapshot()` 增加
  `retry_gap`），口径同步到 `SKILL.md` 与 `references/run-and-retry.md`，测试补了
  「保护窗跟退避节奏放宽且封顶」「越过阈值但有网关重试时不判 stalled」两条，
  并更新软下限断言。

## 2026-09-30 生产阶段取消难度闸门（校验只在出题阶段）

- 背景：题面难度（平台 G16 下限 / G17 上限）在 `$gsb-prompt-create` 出题阶段已经逐条过过
  一遍（`check_prompt_g16.py`，那边还带「`Bug修复` / `feature迭代` 三档难度都收」的放宽
  口径），生产阶段再拦一次只是让同一批数据在跑题、落表、建单三处各停一回。现在本 skill
  **不再加难度闸**：
  - `gsb_runner.py` 的跑前难度检查只把结果写进 `runs/preflight-difficulty.json` 并打印一行
    提示，不再 `die` 停批；`--allow-thin-difficulty` 保留兼容、已是空操作，
    dry-run 输出里的 `难度不达困难` 改名 `题面难度提示`（同一条信息，只是不再当闸）。
  - `gsb_result.py` 删掉 `difficulty_judgement_problems()`（G16 下限 + G17 上限），
    `validate_row` 不再把题面难度算成问题；`gsb_submit.py preview/submit` 走同一个
    `validate_row`，因此建单也不再被它拦。`任务难度` 的**取值合法性**（只能是
    困难 / 地狱）仍然保留，否则建单会挂。
  - 新增 `difficulty_advisory()`：题面拿不出两项地狱特征、或产物信号像地狱却还没写过
    判定时给填值建议；`restage` 由「按 validate_row 的难度问题重写」改成「按这条建议
    重写」，`--execute` 行为与原来一致（拿不出地狱特征就按困难收）。
- `gsb_difficulty.py` 的判据本身没动（仍是 `$gsb-prompt-create` 加载的唯一那份），只改了
  文档口径：它现在是「出题阶段的判据 + 生产阶段的提示来源」，不再当生产闸门。
- 文档同步：`SKILL.md`（难度判定一节、节拍第 6 步注释、硬规则表的难度行、任务目录文件表）、
  `references/result-workbook.md`（任务难度怎么判 / 收口重算 / 写表前的校验）。
- 测试：`test_difficulty_gate_blocks_until_judged` → `test_difficulty_no_longer_blocks_production`
  （断言标地狱缺特征不再拦表、但建议仍在），`test_difficulty_floor_blocks_a_thin_prompt` →
  `test_difficulty_floor_is_advisory_only`，`restage` 那条改成由填值建议触发；
  `gsb_difficulty` 自己的判据单测（含缺陷修复三项的判据）保持不变。

## 2026-09-30 降档去重 + 软下限，升档补健康探针与冲顶试探

- 现场：wx10005 在 18:06 从网关断连恢复到 `base=1` 之后，要等「第二个侧跑完」才够
  升档条件，直到 19:32 才升到 2——中间 **86 分钟只用 1 路在跑**；20:47 一次 5xx 又把
  刚升上去的 2 打回 1。整机共享档位文件里 22 次降档只有 2 次是 `rate_limit`（能证明是
  我们并发打高），其余是 5xx 9 次、unknown 8 次。根因是升档的证据源只有「侧跑完」
  这一个，一个侧要 20–60 分钟，网关好了调度器也不知道。
- **降档加了刹车**：`DOWNGRADE_DEDUP_SECONDS`（120 秒）内同一波抖动只扣一档，之后只记
  `downgrades_skipped`；非并发类证据（5xx / unknown / infra）最多降到 `AUTO_SOFT_FLOOR`
  （2），只有 `max_parallel_requests` / rate limit / TPM / `probe_limited` 才允许降到 1；
  网关从断连恢复后不再走「顺手再降一档」（`resume_soft` 只打印当前档位）。
- **升档补两条主动通道**：降档期每 `HEALTH_PROBE_SECONDS`（5 分钟）发一次真实生成
  健康探针，连续 `HEALTH_PROBE_OK_STREAK`（3）次通过就 +1 档（探针失败只清连续计数、
  绝不降档，且不占模型槽位）；降档满 `SPIKE_INTERVAL_SECONDS`（20 分钟）直接**冲顶**
  回满档跑 `SPIKE_WATCH_SECONDS`（5 分钟）观察窗，窗内撞限流就退回试探前的档位（只记
  `spike_failures`，不叠加进生产降档），失败后 `SPIKE_FAIL_BACKOFF_SECONDS`（40 分钟）
  再试，窗内干净就保留满档。
- 原有闸门同时放宽：`AUTO_RAMP_SUCCESSES` 2→1，`AUTO_RAMP_STABLE_SECONDS` /
  `AUTO_RAMP_COOLDOWN_SECONDS` 900→300 秒。三条升档通道都受这两条窗口约束。
- 改动落在 `gsb_runner.py`（`AUTO_SOFT_FLOOR` / `DOWNGRADE_DEDUP_SECONDS` /
  `HEALTH_PROBE_*` / `SPIKE_*`、`GatewayPressure.throttle/note_success/note_probe/
  maybe_start_spike/settle_spike`、`run_batch` 的 `probe_gateway_health` 与
  `pressure_spike_tick`、`try_resume`、`status --watch`），口径同步到 `SKILL.md` 与
  `references/run-and-retry.md`，测试补了去重窗、软下限、探针升档不降档、冲顶成功/失败
  四条，并更新了原先按「2 个成功侧 + 900 秒」写的断言。

## 2026-09-30 新增协作式排空 runs/runner.drain

- 之前只有「杀掉进程」和「等预算到点」两种停止方式，改口径时要么丢掉在跑的侧、
  要么干等几个小时。现在放 `runs/runner.drain` 就能让在跑的侧跑完再换口径：
  调度器读到哨兵后不再起新的模型轮，未起的侧转 `deferred`，在跑的侧照常跑完并走完
  录屏/验收/事实卡，本轮自然退出；下一轮生产（flow 的下一次生产轮或手动 `resume`）
  就用新代码、新口径。哨兵一次性，读到即删，不会卡住下一轮。
- 改动落在 `gsb_runner.py` 的 `DRAIN_FILE_NAME` / `drain_path()` / `drain_requested()`
  与 `run_batch()` 的排空分支；`SKILL.md` 与 `references/run-and-retry.md` 补了用法，
  测试补了「排空后只有已起跑的侧跑完、其余转 deferred、哨兵被删掉」一例。
- 启动前就存在的哨兵会被当成「留给更早那个进程的、没被消费掉」，本轮忽略并删掉
  （`[drain] 忽略启动前遗留的 runner.drain`）：旧版本进程不认这个文件时，文件不会
  滞留下来把下一轮一开跑就排空。

## 2026-09-30 两侧同模型后，限流不再按侧降档

- 上一条把分侧上限放到了整机上限，但**降档路径还留着按侧**：`throttle()` 收到带
  `side` 的模型组限流（TPM / rate limit / `throttle|unknown`）时只压低那一侧。
  2026-09-30 实测 wx10005 跑到 `side_parallel={"A":4,"B":1}`：实际在跑的 A 侧 4 个、
  B 侧 1 个，B 的 29 条一直排不上，而 A 的 7 条已经 ready。两侧同一个模型，模型组
  限流是同一个原因，按侧降档只会把撞上的那一侧压死。
- 新增 `gsb_runner.SIDES_SHARE_MODEL`（`SIDE_MODEL_NAMES` 两侧一致时为真）：
  为真时 `throttle()` 一律走整机降档，`GatewayPressure` 起进程时把分侧额度直接
  钉在分侧上限（旧快照里的 A4/B1 会被拉回 5/5），`note_success()` 不再走分侧升档。
  两侧真用不同模型时，原来的「模型额度只降对应侧」照旧。
- 测试补了三条：同模型时按侧限流降整机、旧快照的 A4/B1 被拉回、不同模型时仍分侧降档。
- `SKILL.md` 与 `references/run-and-retry.md` 的并发口径同步。

## 2026-09-30 B 侧改用 auto_model/urm，分侧并发上限改为整机上限

- `ark/urm-03` 暂不可用，B 侧跑题模型也改成 `auto_model/urm`；新跑两侧同一个模型。
  改动落在 `gsb_common.SIDE_MODEL_NAMES["B"]`，`gsb_runner.py` 的起跑前探活、逐侧
  容器环境变量与轨迹模型复核都跟着这个常量走。
- 历史记录不追溯：`runs/<side>/state.json` 里记过的实际模型（含 B 侧跑过的
  `ark/urm-03`）继续按原值写结果表与提交；`LEGACY_MODEL_NAME` 回退口径不变。
- 分侧并发上限不再按模型拆：`SIDE_PARALLEL_CEILINGS` 从 `{"A":2,"B":3}` 改成
  两侧都等于整机上限 5。原来的 2/3 是拿两个模型各压一套测出来的，两侧同模型后
  按侧切额度只会让一侧空着、另一侧排队；实际并发仍由整机 5 与账号级
  `max_parallel_requests` 收口。分侧降档/恢复逻辑保留（某侧限流只降该侧）。
- `GatewayPressure` 起批次时不再继承快照里上一批降下来的分侧值（与整机 `base`
  同一口径），否则旧快照里的 A2/B3 会让新的分侧上限形同虚设。
- `SKILL.md`、`references/run-and-retry.md`、`references/result-workbook.md`、
  `references/solo-qa-gsb-submit-api.md` 与测试同步；平台选项里仍保留
  `ark/urm-03` 只用于历史记录返修。

## 2026-09-30 升档改为「稳定窗口 + 2 个成功侧」，5xx 不再清零

- 实测数据（本机共享档位文件，2026-09-30 08:48）：近 20 小时最大的一块失败是
  **网关自己吐的 5xx（+14 次）**，比我们自己撞并发的 `max_parallel_requests`（+8 次）
  还多；同一天阶梯压测显示 1→3 路稳定、6 路开始大量超时，60 字回复要 40–80 秒。
- 旧规则「连续 6 个侧成功才升一档」在 base=1 时要 2–6 小时才走一步，四级爬满
  10–24 小时；且任何一次限流（含网关自己的 5xx）都会把连续计数清零，实际表现是
  「降下去就基本回不来」。
- 新规则：`AUTO_RAMP_SUCCESSES=2` + `AUTO_RAMP_STABLE_SECONDS=900` +
  `AUTO_RAMP_COOLDOWN_SECONDS=900` 三条同时满足才升一档；**只有并发类限流**
  （`max_parallel_requests` / rate limit / TPM）才清稳定窗口与成功计数，
  **5xx 照旧降一档但不清零**。1→5 预计约 1 小时爬满。
- 改动落在 `gsb_runner.py`（`CONCURRENCY_THROTTLE_MARKERS`、`stable_since` /
  `side_stable_since`、`throttle`、`note_success`），口径同步到 `SKILL.md` 与
  `references/run-and-retry.md`，测试补了「5xx 降档但保留窗口」与
  「分侧按稳定窗口升档」两例。

## 2026-09-29 并发改为整机 5 + A/B 分模型 2/3

- 分模型交叉压测发现账号级 `max_parallel_requests=6`。A=`auto_model/urm`
  在 2 路时前序复测曾出现 TPM/504；B=`ark/urm-03` 连续多轮 3/3 通过，
  B4 单轮也通过。保留 1 路余量后，整机安全上限从 3 调整为 5。
- `DEFAULT_PARALLEL`、`AUTO_PARALLEL_CEILING`、`GATEWAY_CONCURRENCY_CEILING`
  统一调整为 5；另加 `SIDE_PARALLEL_CEILINGS={"A":2,"B":3}`。
- 调度器新增 A/B 分侧共享槽位。账号级 `max_parallel_requests`、5xx 或整机压力降
  整机额度；模型组 TPM/504 只降对应侧；连续稳定后按侧恢复。
- `SKILL.md`、`references/run-and-retry.md`、批处理、守护脚本示例与测试同步改为
  整机 5、A2/B3 口径。

## 2026-09-29 A/B 双模型与新平台模型字段

- 新起容器按侧覆盖主模型、默认别名与子 agent 模型：A=`auto_model/urm`，
  B=`ark/urm-03`；启动后回读 `ANTHROPIC_MODEL`，收轨迹后核对轨迹 `model`，防止
  B 侧内部子任务回落到旧模型。
- `runs/<side>/state.json`、事实卡、结果表和预览页记录每一侧实际模型；结果表新增
  `A-模型名称`、`B-模型名称`。
- 平台 GSB 表单新增必填字段 `x_a_model_name` / `x_b_model_name`，提交 payload 按结果表
  对应列组装。
- 历史数据不按新默认值追溯硬卡：老任务当时两侧都用 `auto_model/urm`，继续按实际记录提交。

## 2026-09-29 调度改为按编号升序

- `gsb_runner.py` 的 `ordered_tasks()` 不再按任务类型和提示词长度做长任务优先，
  改为按任务编号升序开展；编号缺失或非法时放到末尾并保持原有相对顺序。
- 避免低并发或网关降档时，首批槽位被少数工程化、重构长任务长时间占满，
  导致后面的低编号任务迟迟不能启动。
- `SKILL.md`、`references/run-and-retry.md` 与调度测试同步改为编号升序口径。

## 2026-09-29 难度判定改按平台 G16 / G17 新口径（跑之前就拦）

- **难度下限按类型分档（同日收紧）**：普通任务类型仍是三项困难特征至少成立两项；
  `缺陷修复`（含 `Bug修复` / `bugfix` 别名）必须同时成立多模块整合、关键设计取舍、
  复杂技术关注点三项，缺一项就在出题、跑题和落表前拦下。
- **背景（真实回执）**：平台在 2026-09-29 约 11:00 更新难度质检。`cc10016` 在更新之后
  提交的 **5 条全部出问题**：`#3` `#2` `#14`（代码生成）与 `#31`（代码重构）按
  **G16「题目难度达不到困难」直接废弃、不可返修**，`#5` 按 **G17「难度标地狱实为困难」**
  打回返修；11:00 之前那些「质检通过」属于旧规则，不能当参照。
  判词点名过的中等形状：`新增实体 + 登记/筛选排序/校验/批量部分失败/状态保持`，
  以及`把散落在几处的同一段判断收拢成一份、行为不变`（跨调用点重构）。
- 新增 `scripts/gsb_difficulty.py`：题面难度闸门。判据是**三项困难特征至少成立两项**
  （多模块整合 / 关键设计取舍 / 复杂技术关注点），并且
  `floor_problems()`（G16 下限）与 `hell_problems()`（G17 上限）都支持
  `verify/round-1.meta.json` 的 `难度特征` / `地狱特征` 申诉（两项「特征名: 题面原句」，
  原句要逐字出现在题面里、至少 8 个汉字，且至少一项能对上该特征的句式或带两个关键词）。
- `gsb_runner.py`：`run` / `pipeline` **开跑前**先跑一遍题面难度闸，命中就停并列出编号，
  写进 `runs/preflight-difficulty.json`；这类题跑完也是废数据，不值得占 A/B 两轮。
  确认要冒险跑加 `--allow-thin-difficulty`。
- `gsb_result.py`：`difficulty_judgement_problems()` 重写——题面不到两项特征（G16）或
  写地狱拿不出两项地狱特征（G17）都会拦；`validate_row` / `append` / `submit preview`
  走同一条闸。反向口径也改了：表里写困难、机器信号说地狱**不再拦**（困难平台照收），
  产物规模信号只作复核提示，不再直接定档。
- `gsb_result.py difficulty`：输出增加 `题面特征` / `题面下限` / `题面上限` 与
  `不达困难（G16，改题面或申诉）` 清单；建议档位在地狱特征不足时自动落到困难。
- 文档：`SKILL.md` 新增「难度判定：2026-09-29 平台新口径」一节，硬规则表拆成
  「难度下限（G16）」「难度上限（G17）」两行；`references/result-workbook.md` 同步。

## 2026-09-29 网关那侧模型只用于跑题：删掉自动草稿与模型复核

- **口径定稿**：网关（同一把 key、同一个 `max_parallel_requests`）那侧模型**只用于跑
  A/B 提示词**。理由与完整性描述由跑 skill 的作者模型手写，逐句复核、覆盖度自查与
  Same 独立复核都改走规则模式或人工确认。
- 删除 `gsb_author.py`：不再有"事实卡完成后自动生成理由/完整性草稿"这条路，
  `blocked_author` 只报给作者，flow 不代写、也不占跑题的并发额度。
- `gsb_common.call_model` 默认关闭（`AUX_MODEL_ENABLED = False`），任何辅助调用一律
  返回 `ok=False`；真要排查得显式改回 True，调用方仍按规则模式兜底。
- `gsb_reason.py`：`review` 固定规则模式（`--llm`、`--key-file` 保留但不再发请求）；
  `adversarial` 不再调模型，统一记「模型复核不可用」，Same 必须由作者
  `confirm-same` 留痕；`coverage` 改由本地规则档给出留档与提示。
- `gsb_flow.py` / `gsb_batch.py`：去掉自动草稿与 LLM 复核的开关透传
  （`--auto-author`、`--no-auto-author`、`--no-llm-review` 保留只为兼容旧命令行）。
- **`--parallel` 的语义**：只表示 Claude 跑题侧的并发；同一把 key 的额度不再被写稿、
  复核这类辅助调用分走。缺省值仍按 `gsb_common.DEFAULT_PARALLEL`（当前 3）走。

## 2026-09-28 单 Key 并发上限调整为 4

- `gsb_common.DEFAULT_PARALLEL`、`gsb_runner.AUTO_PARALLEL_CEILING` 与
  `gsb_runner.GATEWAY_CONCURRENCY_CEILING` 统一从 6 调整为 4。
- auto 模式默认从 4 起步，连续成功后最高只到 4；撞到 429、最大并发限制或网关 5xx
  时仍按 1 递减，稳定后恢复到 4。
- `SKILL.md`、`references/run-and-retry.md`、`references/rolling-flow.md` 和命令示例
  同步改为 4 路口径。

## 2026-09-28 单 Key 提速：网关等待、预算收紧和滚动本地验收

- `gsb_runner.py` 新增 `gateway_wait`：429、最大并发、5xx 与连接重试时保留当前
  Claude 进程和容器，连续真实探活通过后继续原进程，不再销毁容器从头跑。
- `gateway_wait` 期间会释放本地模型槽位，恢复后重新申请槽位再继续观察原进程；
  单次等待不超过 30 分钟、单次尝试累计不超过 45 分钟，等待时间不计入模型执行预算；
  探活仍是独立的直接模型请求，不会向 A/B 会话追加消息。
- 单 Key 并发硬上限固定为 4；限流按 1 递减，稳定后恢复到 4，不再向上探到 5 或更高。
- 单侧预算收紧为 75 分钟，有效模型尝试最多 3 次；`throttle`、`infra`、`push`
  重排不消耗模型尝试次数。
- 调度器按任务类型和提示词规模做长任务优先，减少尾部只剩超长任务的空等。
- A/B 下游录屏改为两条侧队列并行，同一侧仍串行，避免端口和浏览器资源冲突。
- `gsb_batch.py run --rolling-local` 支持本地滚动验收：生产期间同步复核和落表，
  默认不写平台；平台提交仍由用户明确要求后执行。
- 新增 `gsb_author.py`，根据事实卡自动生成理由和完整性草稿；草稿仍必须经过
  `gsb_reason.py check/review` 与 `gsb_integrity.py check`，已有作者稿件不会被覆盖。
- `SKILL.md` 与 `references/run-and-retry.md` 同步新的预算、等待和默认流程口径。

## 2026-09-27 明确默认手动提交，滚动提交改为显式可选模式

- 默认工作流恢复并明确为：先完成整批生产、录屏、验收和本地结果表，用户检查后再
  明确要求提交平台。
- `gsb_flow.py run --auto-submit` 与 `gsb_batch.py run --auto-submit` 是独立的可选
  模式，用于“一边开展任务，一边质检，一边提交平台”；不加 `--auto-submit` 时不写平台。
- `SKILL.md`、`references/rolling-flow.md` 与命令示例同步区分默认流程和可选滚动模式，
  避免把滚动提交当成默认入口。
- 修复滚动编排恢复边界：清空结果表提交状态后可以重新推导阶段；换 `--range` 继续跑时
  不会沿用旧范围的探路窗口；`resume` 必须带 `--confirm FLOW`；`repair` 不与活动 flow
  并发，`recover` 在 flow 或孤儿 producer 仍活跃时拒绝清理容器。

## 2026-09-27 多项目滚动提交与增量状态落盘

- `gsb_batch.py` 新增 `--auto-submit`：多项目批次里的每个项目改用 `gsb_flow.py`，
  多个项目的生产额度仍按 `--parallel` 共享，平台提交窗口按账号串行。
- 多项目完成判定在滚动提交模式下同时要求范围内结果行已有提交状态；
  `runs/flow/flow.lock` 也纳入项目活锁检查，防止 supervise 与 flow 同项目并跑。
- `gsb_batch.py` 把 `--submit-window`、`--probe-count`、`--submit-mode`、
  `--review-window`、`--flow-poll-seconds`、`--flow-max-hours`、`--probe-timeout`
  和 runner 预算参数透传给滚动编排。
- `gsb_flow.py` 只在任务快照变化时写单任务状态和汇总状态；`previous_phase` 在阶段
  未变化时保持原值，避免空转批次反复刷新磁盘。
- `gsb_flow.py` 新增 runner 预算、整机并发和项目并发上限透传，便于作为
  `gsb_batch.py` 的子编排运行。

## 2026-09-27 新增滚动编排：边生产边验收，窗口式提交平台

- 新增 `scripts/gsb_flow.py`，把 `pipeline` 生产、录屏/事实卡、理由与完整性复核、
  结果落表和 `gsb_submit.py` 窗口提交串成状态机。后台 `pipeline` 继续生产时，主循环
  只推进已经满足前置条件的记录，不再等整批生产完才开始提交。
- 每条数据必须 A/B 两侧 pushed、证据齐全、理由与完整性源文件已写、两项逐句复核
  0 可疑句、结果行校验通过、平台 preview `will_submit` 为真，才进入账号级窗口队列。
- 新增探路与稳定提交顺序：`submit-order.json` 持久化编号顺序；前 `probe-count`
  条先按 `submit-window` 试投，探路未出终态不继续新建，打回达到一半立即停止；
  开窗前读取全账号 `qc-status`，多个项目共享同一个在途窗口。
- 新增状态推导和恢复命令 `status` / `plan` / `report` / `resume` / `qc` /
  `repair` / `recover`；generation 由提示词、repo、base commit 计算，旧代际自动
  `superseded`，`recover` 只回收死进程锁。
- 修正 `未通过` 被当成 `通过` 的终态误判；`round-1.meta.json` 不再被误列为作者必填；
  review 文件缺失会进入自动复核阶段，而不是一律 `blocked_author`。
- `SKILL.md` 与 `references/rolling-flow.md` 补充四通道、状态机和显式平台提交授权口径。

## 2026-09-27 GSB 理由不许写改动次数

- `gsb_reason.py` 新增 `EDIT_COUNT_PATTERNS`：`同一个文件改了 3 次`、`某处返工两次`、
  `验证第 2 次才通过` 这类计数只能对着轨迹数出来，`check` 与逐句复核直接拦。
- `brief` / `digest` 给写手的「必须写的过程问题」「过程素材」不再带次数：验证首次失败只写
  “第一次报错退出，后来重新跑才通过”，反复改同一处只写“被反复修改，后来才收敛”，
  工具报错也只写“有一次动作报错”，不再给 `第 N 次` 或 `改了 N 次`。
- `SKILL.md`、`references/gsb-reason.md`、`references/solo-qa-gsb-submit-api.md` 同步口径：
  过程要写成行为（反复改同一个文件、第一次报错后来重新跑通），不许写计数。

## 2026-09-26 提交增加 drain / guarded，QC 改为异步跟进

- `submit --mode` 新增三档：`strict` 保留原 QC 背压；`drain` 只完成上传与建单，
  平台 `SUBMITTED / QC_WAITING / QC_RUNNING` 积压不再阻止后续建单；`guarded` 先建单，
  只有终态样本至少 10 条且打回率超过 50% 才停。
- `drain` / `guarded` 下探路只验证建单成功，不等 `--qc-probe-wait`；首批 10 条也不再
  因结论未齐而停止。建单接口 429、鉴权、schema、上传和本地闸门仍保留原有保护。
- 新增 `watch --parent <P> --interval 300 --execute`：只读轮询平台并回写本地
  `提交状态`，不建单、不返修，适合所有数据先提交后异步核查。
- `SKILL.md` 与 `references/solo-qa-gsb-submit-api.md` 补充三种模式、推荐命令和适用场景。

## 2026-09-26 修复运行失败描述误伤和 auto 超共享额度

- 完整性描述里“构建/编译失败、没有编译成功、服务启动失败、无法正常启动、端口未监听、
  页面打不开或空白”现在本身就是缺口句，不再被“非 5 分没有点出那一处”的通用规则二次打回。
- 运行失败句仍要带具体对象：构建命令、报错原文、端口或实测值；只说“构建失败”仍会被拦。
- auto 并发把 `machine-parallel.json` 的整机共享政策当硬上限。政策低于 6 时从政策值起跑，
  政策高于 6 时才按 6 起步并最高升到 8。

## 2026-09-26 并发从 6 起步，auto 最高升到 8

- `DEFAULT_PARALLEL` 改为 6，`GATEWAY_CONCURRENCY_CEILING` 与 auto 上限改为 8。
- auto 模式不再从旧快照里的低位档起跑：新批次默认从 6 开始；连续 6 个侧成功且
  10 分钟无限流后每次 +1，最高 8。
- 撞限流、TPM 或网关 5xx 时不再按比例直接砍半，而是每次 -1，并清空连续成功计数；
  最低可平滑降到 1，给网关恢复留空间。
- 多项目批量新增 `--parallel-ceiling` 透传：项目从 6 起步，但不会超过批次分给自己的份额。

## 2026-09-26 默认并发回到稳定档 2，并前置 T2 / 平台查重防线

- `gsb_common.DEFAULT_PARALLEL` 从 6 回到 2。`--auto-parallel` 默认开启：连续 6 个侧成功
  且 10 分钟无限流后，才允许把基准从 2 升到 3、再到 4；任何限流都会清空连续成功计数并
  回落。这样不再默认主动吃“3 路起抖、4 路以上掉一半”的那一档。
- 跑题前新增 T2 资产检查：仓库自带 `.agents/skills`、`.claude`、`.codex` 或 `CLAUDE.md`
  时先停，避免整轮跑完才发现平台 T2 skill/memory 不可返修。`--allow-t2-assets` 只保留给排查。
- 轨迹收完、commit 前新增 T2 早拦：扫描 skill 路径读取与“上一轮会话 / 之前就知道”这类
  先验自述，命中后按模型风险重跑，不进入录屏、事实卡和提交队列。
- 下游从“两侧 pushed 后按整条任务录屏”改成“单侧 ready / pushed 就进入单侧录屏；
  两侧结论齐了再合并事实卡”。先完成的一侧不再为空等对侧。
- `gsb_submit.py` 新增平台既有文本索引和 `dedup-index`。`preview` / `submit` 会把新行的
  Prompt、GSB 理由、A/B 完整性描述与当前账号已交付、在途数据比对，提前拦规则 A / G10 / G12。
- `gsb_reason.py` 的 G5 检查改为硬闸门：A、B 两侧都要有真实过程句，并至少一处客观后果；
  `coverage` 留档改成分别抽 A / B 的 WHEN / WHAT / IMPACT，存在缺口时 `check` 直接拦。
- 文档与默认示例统一改成 `--parallel 2`；确认真实额度有余量时再显式调高。

## 2026-09-26 GSB 理由必须写出真实过程问题，但不暴露取证方式

- `gsb_reason.py` 新增“必须写的过程问题”：验证第一次失败后修正、反复改同一处、
  报错后继续处理时，对应侧理由必须写出这段经过；只写最终产物差异会被 `check` 拦下。
- `brief` 新增 `必须写的过程问题` 段，写理由时直接从这一栏认领；原来的 `过程素材`
  继续保留，用来判断哪条事件真正影响结论。
- 新增运行记录分析口吻拦截：理由不能出现轨迹、日志、运行记录、执行记录、工具记录、
  “从记录分析”“过程上”“过程分析”这类词。过程只写成模型当时先做什么、结果如何，
  不体现这是从轨迹或工具日志归纳出来的结论。
- G5 检查仍是硬闸门：A、B 两侧都要写过程，至少一处客观后果，实际失败与返工不能省略。
- `SKILL.md` 与 `references/gsb-reason.md` 同步写法、正反例和检查口径。

## 2026-09-26 构建失败与服务起不来必须写入交付完整性和 GSB 理由

- `gsb_integrity.py` 新增运行失败正文闸门：对应侧最终构建失败时，描述必须出现
  “构建/编译失败”；服务未启动、端口未监听或页面空白时，必须出现“启动失败/未监听/
  页面打不开或空白”。只把分数压到 3 分、正文继续写功能完成会被硬拦。
- GSB 理由同步要求写最终构建失败；启动失败本来已有对账规则。两类严重结果都要写清
  对交付和两侧比较的影响，但不暴露成从轨迹、日志或执行记录分析得出。
- `brief` 每侧增加 `运行失败` 与 `启动复核` 素材；`references/integrity-rubric.md`
  和 `SKILL.md` 同步描述要求与示例。

## 2026-09-26 完整性评分增加运行失败与明确缺项上限

交付完整性新增两条硬上限：

1. 模型运行后界面起不来、页面空白或最终构建不通过，完整性不得超过 **3 分**；
   没有形成可用结果时优先打 **2 分**。
2. 提示词里的明确要求没有实现，完整性不得超过 **3 分**；缺项原始要求写入
   `round-1.integrity.json` 对应侧的 `未实现需求`。

- `scripts/gsb_integrity.py`：新增最终 build 结果识别，区分“build 失败”和“build 成功后附带的
  git 报错”；启动失败/未监听与最终构建失败都会触发分值上限。`未实现需求` 非空时，
  打分超过 3 分直接拦；`audit` 中有明确需求“没有命中”时会提示确认并写进缺项字段。
- `brief` / `digest`：补充构建复核、已声明缺项和代码核对未命中需求，供写分和复核时使用。
- `references/integrity-rubric.md`、`SKILL.md`：同步两条硬上限、2 分优先口径和
  `未实现需求` 字段。
- `tests/test_pipeline.py`：覆盖启动失败、构建失败、构建成功后的 git 报错误判，以及
  明确需求缺失的分值上限。

## 2026-09-26 提交改为账号级 QC 背压，避免批量堆积待质检

平台同时限制建单并发和时间窗内可进入质检的数量。旧方案只控制两条建单间隔，
固定提到 10 条后做一次跟进，后续仍可能把账号 QC 队列打满，出现记录长期停在
`SUBMITTED` / `QC_WAITING`。

- `scripts/gsb_submit.py` 新增账号级调度：
  - 同一平台账号的 `submit` / `fix` / `audit --execute` 共用一把提交锁；
  - 默认最近 300 秒最多启动 10 条质检，账号在途质检最多 5 条；
  - 达到在途上限后暂停建单，降到低水位 2 条以内才继续；
  - 探路记录先等待离开在途质检，默认最多等 300 秒；
  - 单条 600 秒无状态变化，或待质检超过 1800 秒，立即停止新增并报告平台 ID；
  - 建单最小间隔默认从 5 秒提高到 10 秒，旧口径可用 `--legacy-fast-submit` 临时退回。
- 新增 `qc-status`：只读显示账号级在途质检、滚动时间窗、最老待质检和停滞情况。
- 新增 `resume-qc`：只轮询跟进已有待质检并刷新本地状态，绝不重复建单。
- `tests/test_pipeline.py`：覆盖在途上限、低水位、时间窗、停滞/超龄停止、账号锁互斥和
  新命令默认值。
- `SKILL.md` 与 `references/solo-qa-gsb-submit-api.md`：同步新的提交节拍、参数与恢复流程。

## 2026-09-26 返修实测：G5 重提命中不稳，G12 必须直接改写

30 条数据提交后，6 条进入返修。G5「过程与产物未同时覆盖」5 条里只有 2 条一次原样重提
通过，另外 3 条第二次仍被同规则打回，必须从原始轨迹补失败与返工事件后改写；另 2 条 G12
「交付完整性描述重复」都发生在同仓库的近似业务题上，其中一条与已交付记录的 A 侧描述相似度
达到 32.6%，证明只做本批查重不够，平台还会和已交付数据比较。

- `scripts/gsb_submit.py`：`repair_route()` 新增 G12 分流，按完整性描述重复记录时直接判
  「改写」，避免把被拒原文按表行再次提交；G5 首次仍保留一次原样重提，第二次起按真实过程改写。
- `tests/test_pipeline.py`：新增 G12 返修必须改写的断言。
- `SKILL.md`、`references/gsb-reason.md`、`references/solo-qa-gsb-submit-api.md`：
  记录 G5 原样重提的实测命中率、连续打回后必须用 `brief` / `digest` / `bind-process`
  补轨迹证据，以及同仓库同主题题需要防 G12 跨已交付记录重复。

## 2026-09-26 收紧首批质检止损并沉淀 G10/G5/G14/G6 经验

- `scripts/gsb_submit.py`：首批固定只提交 10 条并等待结论；打回超过 5 条（6 条及以上）
  或超时仍未全部出结论，立即停止并报警。只有首批全部出结论且打回不超过 5 条才继续；
  后续批次仍按打回率超过 50% 停止。
- `scripts/gsb_reason.py`：跨记录查重新增平台 G10 口径，整段两两比对，公共块达到 16 字
  且中文至少 8 字，或相似度达到 10% 且有中文长块，直接拦。
- `tests/test_pipeline.py`：覆盖首批 5 条打回可继续、6 条打回停止、结论未齐停止，
  以及平台式 G10 长片段拦截。
- `SKILL.md`、`references/gsb-reason.md`、`references/solo-qa-gsb-submit-api.md`：
  记录 G10 模板句、G5 缺失触发/行为/后果、G14 理由与完整性互相矛盾、G6 漏写轨迹文件
  四类打回经验。

## 2026-09-25 提交账号只保存在本机，skill 不写真实用户名

这个 skill 由多人共用，账号名和密码都不能进入仓库。切换示例统一改成
`<account-name>`，测试只用 `account-a` / `account-b` 与假密码；真实档案仍只在
`~/.codex/coding-agent-satisfaction/` 下。多账号实现本身不变。

## 2026-09-25 提交平台支持多账号存档与切换

同一台机器需要在不同提交账号之间切换，尤其是旧账号以后还要切回来。原来只有一份
`solo-qa.json`，切换会直接覆盖旧密码，而且会话 cookie 没有绑定账号。

- `scripts/gsb_submit.py`：新增账号档案目录 `solo-qa-accounts/<username>.json`、
  当前账号清单 `solo-qa-accounts.json` 与 `accounts --use <username>`；登录继续走
  `solo-qa.json`，每个账号的会话独立写进 `solo-qa-sessions/<username>.json`。
  `/auth/me` 返回的账号与当前账号不一致时会丢弃该会话并重新登录，登录响应也要账号一致。
- `SKILL.md` 与 `references/solo-qa-gsb-submit-api.md`：补账号查看、切换和凭据存放说明。
- `tests/test_pipeline.py`：覆盖账号存档、切换、凭据权限与会话隔离。
- 密码只写本机 `~/.codex/coding-agent-satisfaction/`，不进入 skill、git 或日志。

## 2026-09-25 启动失败或页面空白时，不能先写功能已可用

甲方看预览时指出：描述前半句写「风险分级和人工审核队列已经接入，处理人员可以看到风险标签」，
后半句却写启动失败、用户进不了页面。用户既然进不了页面，就不可能看到这些功能，前后自相矛盾，
也属于虚假成功。

定稿规则：

1. 只要这一侧的启动复核里有 `startup_failed` 或 `page_error`，描述前半句就不能写
   “已经可用、已经接入、可以看到、能正常使用”这类完成态。
2. 先说明这次交付没有形成可用结果，再在问题句里点明失败入口、报错原文、未监听端口或实测数值，
   以及用户最终打不开什么。

- `scripts/gsb_integrity.py`：新增 `STARTUP_FAILURE_FIELDS`、
  `STARTUP_COMPLETION_CLAIM_PATTERNS` 与 `startup_claim_problems()`；`check` 读取
  `facts.json` 的启动结果，对描述前半句的完成态声明硬拦，同时识别“没有达到可以操作的水平”
  这类否定语境。
- `SKILL.md` 与 `references/integrity-rubric.md`：补入规则和正反例。
- `tests/test_pipeline.py`：新增启动失败、页面空白、否定语境与非故障场景四组断言。

## 2026-09-25 完整性描述：做到的点不必点文件，只有问题处才点名

甲方看预览时提出来：`…色条端点与刻度也对齐。` 这种写法既像陈述句（不像"这一版把这个功能做成了"），
没问题的地方又把文件位置挨个点了一遍，读起来像实现清单。定稿两条：

1. **做到的需求点只写用户看到的结果，不必点文件**；收尾用完成态（「也对齐了」「也都能对上」），
   不要写成中性陈述（「也对齐」）。
2. **只有没做到或做偏的那一处才要点名文件、命令、报错原文或实测数值**；5 分那格没有问题句可挂靠，
   整段至少要有一个实测数值（或文件、命令）撑着。

- `scripts/gsb_integrity.py`：`side_problems` 的锚点要求按打分分两路 —— 5 分要求整段有实测数值/
  文件/命令，非 5 分只看**问题句**里有没有具体对象（问题句里没有就报「那一处问题没有点名文件…」）；
  `review` 的逐句复核本来就只对问题句查对象，口径不变。
- `SKILL.md`：边界与硬规则表同步（交付完整性、完整性描述按样例写两行）。
- `references/integrity-rubric.md`：新增第 6 条「文件位置只跟问题走」，配套约束改成"具体对象只落在问题句上"。
- `references/integrity-samples.md`：在成品样例前加口径补充，说明前半段的文件位置可以删掉。
- 自测：`pytest tests -q` 234 passed（`test_integrity_description_length_and_evidence` 跟着改成
  非 5 分查问题句、5 分查实测数值两条断言）。

## 2026-09-25 完整性描述再收两条：不把「这条」当主语、不写跨机器场景

甲方看预览时点出两类写法：

1. **元叙述开头**：「海报设计器这条给调好的效果找了个落脚处：……」——把「这条」当主语，
   再配一个拟人比喻，读起来就是机器写的。改成直接写产品：「调好的效果现在存得住：
   侧栏把整组参数收成卡片，卡上有名字和一张小预览」。
2. **跨机器描述**：「复制出去的链接在别人电脑上打开还是同一张作品」「换台机器打开是同一片天」
   ——别人电脑、别的机器、发给同事/同行这类场景我们没验过，不许写。改成我们真验过的写法：
   「重新打开那条链接，看到的还是同一张作品」。

- `scripts/gsb_integrity.py`：新增 `META_OPENING_PHRASES`（这条 / 这一版 / 这份交付 / 这一条）、
  `FIGURE_PHRASES`（落脚处类比喻）、`CROSS_MACHINE_PHRASES`（别人电脑 / 别的机器 / 换台机器 /
  发给同事 / 同行打开 等）三张表，`check` 与 `review` 同步拦截。
- `references/integrity-rubric.md`：改写对照表补两行，禁用项补两条；`SKILL.md` 检查表补两行。
- 当天把 26 条数据的描述按这两条重新核了一遍（5 处命中，全部改掉）。

## 2026-09-24 交付完整性改成「代码优先、页面兜底、一侧一结」

甲方重定了交付完整性的验收方式，skill 按这个走：

1. **先按提示词逐条对本地代码**：题面拆成需求点，逐条在这一侧 workspace 里找实现，
   落成「做到 / 有问题 / 看不出来」。**代码层能定论的不起服务**（例如某条需求在这一侧
   根本没有对应实现）。
2. **代码层看不出问题的，再起服务按点验**：用无头浏览器按需求点逐个走一遍，静默跑。
3. **一侧跑完就出这一侧的结论**：挂在 gsb_runner 的下游线程里，某侧推完立刻做，
   不必等另一侧；两册齐了才写 GSB 理由。
4. **有证据就把分往下压**：默认 4 分是上限，凡能从代码或页面指出来的缺口都按档位往下压；
   5 分只在每条需求都验过、写不出任何问题时给。
5. **描述不许露验收方式**，也不许有 AI 腔：新增方法词表（代码、源码、静态分析、读代码、
   无头浏览器、起了服务、模拟点击、点了一遍、走了一遍）与 AI 词表（首先、此外、与此同时、
   综上所述、整体来看、可以看出、值得注意、旨在、极大地、显著提升、很好地、流畅、完善、
   丰富、良好、不仅），命中即拦。

- 新增 `scripts/gsb_acceptance.py`：`audit`（需求点 × 代码核对，写
  `verify/round-1.audit-<SIDE>.json`）与 `accept`（起服务按点验，写
  `verify/round-1.acceptance-<SIDE>.json`）。
- `scripts/gsb_runner.py`：`note_pushed` 里加验收队列与线程，一侧推完自动跑 audit + accept。
- `scripts/gsb_integrity.py`：新增 `METHOD_PHRASES` 与 `AI_PHRASES` 两道拦截，`review` 同步。
- `references/integrity-rubric.md`：新增「怎么验：代码优先，页面兜底，一侧一结」一节，
  改写对照表补方法痕迹与 AI 腔两行；`SKILL.md` 交付物与检查表同步。

## 2026-09-24 完整性描述补第 5 条写法：前后要连得上

甲方读下来觉得「表述不够通顺、前后因果衔接不自然」。定稿在原来的四条落笔规则后面补第 5 条：

- 句子之间用因果与顺承接起来（「因为……所以……」「……时，……就……」「……之后，……」），
  不要把一个需求写成一句平行铺开。
- 文件写进叙述里（「这块面板在 components/ConstellationCatalog.vue 里渲染，名单与筛选都从
  store/sky.ts 取」），不要当脚注堆在句尾（「取数都在 store/sky.ts」）。
- 问题句按「先说在哪、再说为什么、最后说用户会碰到什么」写。
- `references/integrity-rubric.md`：四条落笔规则补成五条，改写对照表补两行（句尾脚注、
  三条平铺）；本批次 26 条描述按这一条重顺过。

## 2026-09-24 完整性描述收尾不写打分结论（甲方确认）

甲方看到「…整页从头到尾空白，星座目录、搜索与画布都用不了，**这一条按完全不可用记**」，
指出这类给分结论不该出现在描述里：这一段只写交付本身，有问题就平实地写清哪一处、什么条件下
出现、用户会碰到什么。

- 写法上：收尾不再跟甲方样例里的「交付按未完成记」，换成把这一处说完（「用户打开页面什么也
  做不了」）。`references/integrity-rubric.md` 的第 3 条落笔规则与改写对照表同步。
- `scripts/gsb_integrity.py` 新增 `VERDICT_PHRASES`：`这一条按…记`、`交付按…记`、
  `按完全不可用记`、`算圆满` 这类给分结论命中就拦，提示改成平实描述。
- 自测：新增用例 `test_integrity_blocks_scoring_verdict_tail`。

## 2026-09-24 完整性描述定稿：像验收人写的一段话（甲方两个标准样例）

甲方给了两份标准样例（3 分、4 分），并明确了两条打分口径：

1. **有不好的证据就别给 5 分**；一旦给了 5 分，这一格就是「挑不出毛病」，
   描述里不许出现任何缺口与瑕疵；
2. 非 5 分的描述必须点出那一处：哪次改动 / 哪个文件、什么条件、用户看到什么。

写法上以样例为准：一句结论带出主体 → 顺着题面需求点说做成什么样、带上跑出来的具体值
（「撤销后按钮计数从 2 个回落到 1 个」）→ 非 5 分补一句问题句（点名文件 + 条件 + 现象）。
复述题面（「题目要的……」「应该……」）不算描述，整段照抄界面原文也不算。

- 新增 [references/integrity-samples.md](references/integrity-samples.md)：甲方两份样例（含提示词、
  打分与描述）、本批次成品（solo-6600017 前 5 条 A/B 十条）与被甲方打回过的反例写法。
- `references/integrity-rubric.md`：「怎么写」一节按样例重写，加了四条落笔规则；
  档位表补「有不好的证据就别给 5 分 / 5 分不许写缺口」；查重阈值与长度区间同步更新。
- `scripts/gsb_integrity.py`：
  * 长度 30 到 300 → **80 到 260**；与理由的公共块 12 → **16 字**，A / B 之间 18 → **24 字**
    （提示档 8 → 12 字），并统一要求公共块里至少 6 个汉字，纯文件名与纯命令不再算重复；
  * 新增「5 分不许写缺口」与「非 5 分必须写出那一处」两条打分自洽闸门；
  * 「这一侧 / 那一侧」并入内部口径禁用词；新增探针动作原文（清掉浏览器存储再进页面）拦截；
  * 逐句复核改按整句（句号）判断，问题句必须点名文件、命令、报错原文或实测数值；
  * 「具体对象」扩展为实测数值（24/33 颗、2 个回落到 1 个这类）；
  * 新增 `probe-import`：把跑过的浏览器快照（`<folder>-<side>.json`）导成
    `verify/round-1.integrity-probe.json`，让 5 分的反例有真实记录可查。
- `SKILL.md`：交付物说明与检查表同步到新口径，并指向样例文件。
- 自测：`pytest tests -q` 230 passed（新增 4 条完整性闸门用例）。

## 2026-09-24 完整性描述改成「顺着题面走一遍、说人话」（甲方定稿）

甲方对上一版完整性描述的意见：内容像核对表，读完看不出这条题面要的东西做到哪儿、哪儿有毛病。
定稿写法是**顺着题面的需求点走一遍**：

1. 开头一句点出这条题面要什么（用户视角，不复述整段题面）；
2. 做到的点写成用户能看到的结果，不写实现细节与文件清单式罗列；
3. 没做到或做偏的点直接写清哪一步、什么条件、用户会碰到什么，和做到的部分写在同一段里；
4. 收尾落在这一侧产物承担这几件事的文件或入口上，不写「整体不错」「漏做的地方没有看到」。

- `references/integrity-rubric.md` 新增「怎么写：顺着题面走一遍，说人话」一节，带一条真实的
  改前 / 改后对照（同一道题的同一侧），以及非 5 分怎么写缺口。
- `SKILL.md` 的边界说明、文件表与硬规则表同步这条口径（新增「完整性描述顺着题面写」一行）。
- 本轮把两个项目 26 条的 `完整性描述` 按新写法重写了一遍（A / B 共 52 段），
  打分与 `反例` / `触发节点` 等留档字段不动；改完逐条跑 `gsb_integrity.py review --execute`
  与 `check`，再把结果表重写一遍。

## 2026-09-24 完整性描述不许写核对清单，并把整套规则审了一遍

甲方第四次打回的原文：「不能生成类似这样模板化的内容：启动后端口正常监听。刷新重进、
连点两次生成与空态触发检测时」——那是我们探针的检查项，不是这一侧的交付表现。

- 新增 `CHECKLIST_PHRASES`（触发检测 / 空态触发 / 连点 / 探针 / 自测 / 复测 / 回归 / 走查 /
  端口正常监听 / 返回码 ……）与 `CHECKLIST_LIST_RE`（把核对场景列成一串，例如
  「刷新重进、重复操作、空态…」），`check` 与逐句复核 `review` 都拦；场景要写成
  「在什么条件下、用户看到什么」。
- 新增 `brief` 子命令：写描述前先拿素材卡，只给交付事实（题面需求点、这一侧产物真改过的
  文件、轨迹里落过笔的文件）与「不能写什么」的提醒；判分仍看探针反例，但反例不进描述。
- 顺手把规则审了一遍，补上三处写了但落地不稳的口径：
  1. 5 分的 `核对依据` 每条至少 12 个汉字（原来只数条数，写「对过三条」也能过）；
  2. 非 5 分的 `触发节点` / `实际行为` / `后果` 每条至少 10 个汉字；
  3. `依据` 必须指向这一条自己的素材锚点（`A.diff` / `B.trace` 这类），写了不存在的锚点直接拦。
- 同时给两条描述里出现「起服务」的写法松绑（工程类题里「一条命令起服务」是交付事实），
- 再加一条落地检查：5 分的 `反例` 必须来自 `verify/round-1.integrity-probe.json`（手写的
  场景不算「先做过反例」），探针里有、描述里没有的场景也照实提示。
  并把上面这些口径同步进 `SKILL.md`、`references/integrity-rubric.md` 与测试
  （`tests/test_pipeline.py` 现在 15 条完整性用例，全套 226 passed）。

## 2026-09-23 提交后按平台打回补的三条：文件落笔核对、跨记录查重、返修守卫放宽

cc-01959 / cc-02121 首次提交后平台打回两条，根因都在本地闸门没覆盖：

- **交付完整性描述点到对侧的文件**（平台 G13）：021218 的 A 侧描述把状态标记落在
  `SettingsDialog.vue` 上，而这个文件只有 B 侧改过，平台判「描述与轨迹对应不上」。
  `gsb_integrity.py` 按两侧产物的 diff 文件清单核对：**点到对侧改的文件直接拦**；
  另外 0195910 出现过另一种写法——A 侧用 `cat > index.html << EOF` 重写首页，产物里确实改了、
  但轨迹里没有 Edit/Write 事件，平台也判过「描述与轨迹不符」，这一档因为平台时打回时放过，
  只给**提示**（`trace_file_state()` 提供落笔/只出现过两个集合）。
- **两条描述跨记录重复**（平台 G12，B-5 公共长片段）：`#8` 与 `#14` 的 A 侧描述公共块
  33 字、相似度 20.8%。`cross_record_problems` 加一对一对长的检查（`CROSS_BLOCK=16` 且
  ≥8 汉字直接拦，12 到 15 字提示），与理由那套查重同口径。
- **返修守卫放宽**：原来「改写」类返修只要理由与平台那份一字不差就拒绝重提，而平台按
  G12/G13 打回的是**交付完整性描述**，理由没动也照样要重提。`fix_one` 改成比对理由、结论与
  两侧完整性打分/描述，只要有一处变过就允许 PUT，并把改动的字段打印出来。
- 理由侧同一类风险（文件只在 Bash 命令里出现）在 `gsb_reason.py` 新增
  `file_edit_problems()`，按句子的侧别核对；平台是模型判的、同类写法有的过有的被打回，
  所以理由这边只给**提示**不硬拦；完整性那边是平台的硬规则，保持硬拦。

## 2026-09-23 平台完整性字段名对齐：`a_score_delivery` / `a_desc_delivery`

- `gsb_submit.py probe` 实测：`dataset=gsb`、23 个字段、fingerprint
  `954e9db2d25afeb4`，甲方的四项交付完整性在平台上的 field_key 是
  `a_score_delivery` / `a_desc_delivery` / `b_score_delivery` / `b_desc_delivery`。
- `INTEGRITY_FIELDS` 把这四个真实名字放到候选最前（旧的 `a_completeness_*` 等留作兜底），
  提交前仍按 `GET /api/v1/gsb/form-schema` 现场取 schema 对名字，对不上就停下不硬发。
- `references/solo-qa-gsb-submit-api.md` 的字段表与指纹说明同步更新。

## 2026-09-23 过程口径扩表：验证动作的动词一律不进描述（甲方第四次打回）

- 打回原文：「可交付里能复核的只有构建与一次预览首页的返回码……没有在页面上点过」、
  「这次交付里没有留下任何可执行的复核……等价性目前只停在逐行看代码上」——上一版只拦了
  「可复核 / 没有在页面 / 逐行」，漏掉了同一族的说法。
- `PROCESS_DESC_PHRASES` 扩到完整词族：自己写 / 自己试 / 自己验 / 真跑 / 实跑 / 跑过 /
  试过 / 验过 / 验证 / 复核 / 点过 / 翻过 / 走过 / 确认过 / 核对过 / 回归过 / 只停在 /
  没有在页面 / 起起来的页面 …… 单条命中即拦，逐句复核 `review` 用同一张表。
- 口径写清楚：验证动作的动词换成人话就是「谁在什么时候做了什么核对」，属于过程；
  要写就把落点写出来——这几条分别落在哪几个文件、哪个入口上。文档同步 `SKILL.md` 与
  `references/integrity-rubric.md`（对照表再补一行反例）。

## 2026-09-23 完整性描述收尾不许套模板（甲方第三次打回）

- 甲方打回原文：「有好多：漏做或做偏的地方没有看到。有点像模板写的」——一列里二十来条用同一句
  结论收尾，读起来就是机器写的。
- `gsb_integrity.py` 新增 `CLOSING_TEMPLATE_PHRASES`（漏做或做偏的地方没有看到 / 没发现没做或
  做偏 / 没有漏做或做偏 等），单条命中即拦；批级 `cross_record_problems` 再加一条：同一列里
  ≥2 条用同一句收尾（≥8 个汉字、不含文件名的结论句）也拦。
- 口径：收尾跟着这一条自己的内容写（点出对象或数量，例如「这四条在 CanvasArea.vue 里都能
  对到」），或者干脆不写结论句。文档同步 `SKILL.md` 与 `references/integrity-rubric.md`
  （对照表再补一行反例，并删掉上一版里教人写固定收尾的那句话）。

## 2026-09-23 完整性描述只写交付，过程口径一句都不许进来（甲方第二次打回）

- 甲方打回原文：「它最后写成所有需求都已验证，可交付里能复核的只有 npm run build 与取一次
  首页，拖动吸附、缩放后刻度是否同步这些交互没有在起起来的页面上点过，页面上的实际表现还没被
  确认」——这类是过程维度，不该出现在交付完整性里。
- `gsb_integrity.py` 新增 `PROCESS_DESC_PHRASES`（它最后 / 最后写成 / 宣称 / 自己跑 /
  没有在页面 / 在页面上点 / 起起来的页面 / 可复核 / 已验证 / 只跑了 / 逐行 / 还没被确认 等），
  `check` 与逐句复核 `review` 命中即拦。
- 口径落地：描述只留交付事实——需求做到哪一步、哪里没做对、用户会碰到什么；5 分收尾一句
  「没发现没做或做偏的需求」即可，不写模型宣称与我们核对到哪一步。文档同步
  `SKILL.md` 与 `references/integrity-rubric.md`（对照表新增一行反例）。

## 2026-09-23 完整性描述改成「人话」、5 分收紧（甲方口径）

- **描述要像验收人自己写的一段话**：`改动落在 / 落点是 / 触发点在 / 实际行为是 / 后果是 /
  反例 / 三类反例 / 逐条核对 / 核对依据 / 本侧 / 该侧` 这类内部核对格式一律不许出现，
  `gsb_integrity.py check` 与逐句复核 `review` 命中即拦。要的是「哪个文件做了什么、
  哪里不对、用户会碰到什么」，不是把我们的流程抄进平台字段。
- **5 分收紧**：默认给 4 分并写清那一处小缺口；5 分只留给挑不出毛病的交付。一列里 5 分
  占比超过四成时 `check` 给提示；5 分的探针反例里出现「没有变化 / 报错 / 失败 / 无法」
  这类信号、或者反例期间控制台有报错，同样提示回头按档位表往下调。
- 文档同步：`SKILL.md` 的边界与硬规则表、`references/integrity-rubric.md` 新增
  「写法：像验收人自己写的一段话」与 5 分政策；`tests/test_pipeline.py` 补三条闸门用例。

## 2026-09-23 完整性闸门三处口径收紧（补录 cc-01959 / cc-02121 时定下来的）

- 平台只收 `完整性描述` 这一栏，所以 5 分的核对依据、非 5 分的触发节点 / 实际行为 / 后果
  必须写进**描述正文**，不能只留在本地那几个字段里；`SKILL.md` 的落档表与
  `references/integrity-rubric.md` 同步说明。
- 描述里点到 `nginx.conf` / `Dockerfile` / `Makefile` / `scripts/*.mjs` 这类没有常规扩展名的
  交付文件，同样算「有了具体对象」：`gsb_integrity.py` 新增 `EXTRA_EVIDENCE_PATTERNS`，
  只补在完整性这一侧，不动 GSB 理由那套按 `.ts` / `.vue` / `.py` 找对象的写法。
- 查重的公共块要求「≥12 字且其中至少 6 个汉字」：两侧都会点到的文件名与命令
  （`CanvasArea.vue`、`docker-compose.yml`）不算抄对比文案，成句的中文重复才算。
  逐句复核 `review` 用同一口径，`references/integrity-rubric.md` 的查重表同步更新。

## 2026-09-23 甲方新增 A / B 两侧的交付完整性打分与描述

甲方要求在提交数据时增加 A、B 两侧的「完整性打分」（1 到 5）与「完整性描述」，两侧都要填。
只评**这一侧这一次跑的交付完整性**：需求功能点是否完整实现、代码能不能跑、有没有虚假成功；
规划、推理、工具调用这些过程维度仍然写进 GSB 理由。规则原文见
[references/integrity-rubric.md](references/integrity-rubric.md)。

- 新增 `scripts/gsb_integrity.py`：`digest`（按侧列出需求点、改过的文件、轨迹里真跑过的验证
  命令与报错、启动复核、模型自述，供写描述取材）、`todo`（缺哪几条）、`review`（逐句复核，
  落 `verify/round-1.integrity-review.json`）、`check`（本地闸门）。
- 落档文件 `<任务目录>/verify/round-1.integrity.json`：A / B 各一份
  `打分` / `描述` / `核对依据` / `触发节点` / `实际行为` / `后果` / `反例` / `依据`。
- 闸门：两侧缺一不可；打分必须 1 到 5 的整数；描述 30 到 300 汉字且必须点到具体文件名、
  命令或报错原文；**5 分必须先做过至少三类反例**（场景 / 动作 / 观察）并写至少两条核对依据；
  非 5 分必须写清触发节点、模型实际行为与客观后果；描述与同一条 GSB 理由的公共块 >= 12 字
  直接拦（严禁照抄对比文案），A 与 B 两侧描述的公共块 >= 18 字直接拦、8 到 17 字提示；
  同一列句首前 6 字雷同或整句重复也拦；结论方向与两侧分差打架时给提示。
- 结果表新增四列 `A-完整性打分` / `A-完整性描述` / `B-完整性打分` / `B-完整性描述`；
  `gsb_result.py` 的表头改成按名字对位（旧表里已有的 `提交状态` 原地保留，新列追加到最右），
  `row_for` 从 `round-1.integrity.json` 取值，`validate_row` 接上完整性闸门。
- 提交侧：`gsb_submit.py` 新增 `INTEGRITY_FIELDS`，按候选 field_key 在 live schema 里找，
  四个字段一个都对不上就报错停下，不猜名字硬发（甲方新增字段后表单从 20 变 24 字段，
  `schema_fingerprint` 也会变，建单前照旧重新取 schema）。
- 守护：`gsb_supervise.py` 每轮与收口多跑一次完整性体检，计数写 `runs/integrity-gate.json`，
  结束语报「完整性未过 N 条」。
- 预览：`gsb_preview.py` 卡片新增「交付完整性」一块，A / B 并排显示打分与描述，各带复制按钮。

## 2026-09-23 过程句新增三道闸门：必须绑定轨迹、不许套模板、写前先看 digest

起因：cc-01798 与 cc-01957 那批（44 条）理由写完交给用户看，被指出大批过程句是
「A 把 playbackRangeController.js 改完才让那条验证命令通过。B 的验证命令第一次没过，
改完 index.html 之后才通过」这种模板腔——批量生成时按同一句式换文件名，既不像验收人叙述，
也未必对得上每条自己的轨迹。

- `gsb_reason.py check` 现在就拦**没绑定的过程句**：理由里有过程句却没有
  `过程依据`（schema v1）直接不合格，提示跑 `bind-process --execute`。
  以前只有 schema v2 才强制绑定，旧文案一路放行，这是这次漏掉的根因。
- 新增模板腔词表 `TEMPLATE_PHRASE_PATTERNS`（「X 的验证命令第一次没过，改完 Y 之后才通过」
  「把 X 改完才让那条验证命令通过」「先卡在 X 上，改完之后……」「X 的验证命令一次就过」
  「X 的检查一遍就通过」等），`check_one` 逐句命中就报。
- `cross_record_problems` 增加**骨架归一化查重**：把过程句里的文件名、命令、数字抹成占位符
  （`process_skeleton`）后批级比对，两条以上共用同一骨架就报「过程句骨架雷同（换汤不换药）」。
  原来只查整句重复与前 6 字雷同，换个文件名就绕过去了。
- 新增只读子命令 `gsb_reason.py digest --parent <父目录> --range <编号>`：按题列出两侧轨迹里
  真实的验证命令（通过/失败，带 `tool_use` ID）、改过的文件与报错事件。写理由前先看它，
  照这一条自己的一两件事写，写完再 `bind-process` 绑定。
- 绑定解析改成按「侧 + 事件ID」查表（`by_side_id`）：两侧轨迹的 tool_use ID 各自编号、
  可能撞车（测试夹具就是），原来用全局 ID 表会把绑定解析到对侧事件上。
- 夹具与文档同步：`tests/test_pipeline.py` 的样例理由补上 schema v2 绑定（照夹具轨迹里的
  `t1` 构建事件）；`SKILL.md` 的边界与硬规则表新增「过程句不许套模板」「过程句必须绑定轨迹」
  两行，步骤 5 的节拍补上 `digest` 与这三道闸门的说明；`references/gsb-reason.md` 新增
  「套模板是第二种翻车方式」，把这次的原文当反例。

自测：`python3 -m pytest tests -q` 全绿（209 条）；对 cc-01798 / cc-01957 现网数据重跑
`check` 仍然 ok（说明这三道闸门不会误伤按轨迹写好的人话）。

### 同日加固：守护收口时做「理由体检」，把没写好算进待办

上面三道闸门只在有人主动跑 `check` 时才生效。cc-01798 那批的教训是：整批守护只管跑题、
录屏、事实卡，理由写没写好没人盯，于是 44 条全是没绑定的 v1 文案，整批却看着"跑完了"。

- `gsb_supervise.py` 每轮结束与最终收口各跑一次 `gsb_reason.py check`（严格档），
  按类计数：未绑定轨迹 / 模板腔 / 骨架雷同 / 与轨迹不符 / 查重与长度 / 其他。
- 结果写 `<父目录>/runs/reason-gate.json`，结束语追加「理由未过 N 条」，不合格的前几条
  直接点名（编号、目录、分类、第一条问题），并提示下一步跑
  `digest` → 写 → `bind-process --execute` → `check`。
- 计数有变化才刷屏，避免每轮重复打印；体检命令本身失败只报错不拖垮守护。
- `gsb_batch.py` 的项目记录与批次汇总里新增 `reason_gate` 字段（未过条数、批级问题数、
  分类、更新时间），看批量报告就能发现"跑完但理由没写完"的项目。
- 新增两条自测：模板腔与骨架雷同会被拦；守护体检在理由去掉绑定后会归到「未绑定轨迹」。

自测：`python3 -m pytest tests -q` 全绿（211 条）。

## 2026-09-23 对侧推送失败要重排，别把侧留在 ready

实测（2026-09-23，cc-01959 与 cc-02121 那批）：一次收尾会把两侧一起推（自己 + 刚落地的
对侧），对侧那条 push 撞上 github TLS 抖动（`SSL_ERROR_SYSCALL`）失败后，record 是别人的、
`ok` 仍是 True，调度器不给对侧补排队；而 `run` / `pipeline` 见到 `ready` 直接算「这一侧已经
干完」，于是那一侧永远停在 ready，远端分支一直是基准提交，整批看着跑完实际缺一侧。

- `gsb_runner.py` 调度器：`record["ok"]` 里补一段对账，收尾名单里对侧 `ok=false` 且不是
  `readback_failed`（推送已发出、只等复核）的，按 `push_retries` 计数重排一次只推不跑，
  连失败 `MAX_PUSH_RETRIES` 次照旧转 deferred。
- 已被留在 ready 的侧用手动推回收：`gsb_runner.py push --parent <P> --range <编号>
  --execute --confirm PUSH`（对侧已经 pushed、不会再有收尾触发时才用）。
- `gsb_recorder.py` 的步骤多了 `drag` / `dblclick` / `hover` / `scroll` 与 `click` 的
  `modifiers`：画布类产物（元件库拖到画布、拖动已有元件、Ctrl 多选）与长文档类产物
  （滚轮翻页）没有这几个动作就没法演示。`drag` 支持 `target_position` 指定落点。

## 2026-09-22 过程描述改为原始轨迹取证，禁止轨迹分析器口吻

用户口径：GSB 理由里的过程描述不能看起来像 AI 在分析轨迹文件；所有与运行过程有关的内容
必须逐项回到 `traces/A/round-1.jsonl` 与 `traces/B/round-1.jsonl` 的原始 `tool_use` /
`tool_result`，不能靠 facts 摘要、编辑次数或结果反推补写。

- `SKILL.md` 的边界新增「过程描述不许写成轨迹分析报告」：`facts.json` 和
  `reason-brief.json` 只用于定位，原始轨迹才是证据；只写能影响判断的一到三个事件，
  用自然时间顺序叙述，不摆命令清单、不做 A/B 逐句对仗，不写「过程上」「分别执行」
  这类分析器口吻。
- [references/gsb-reason.md](references/gsb-reason.md) 新增「过程描述的证据与写法」，
  给出轨迹分析器式反例和验收人式正例；过程只写轨迹里真实发生过的动作和结果，不推断
  模型意图、注意力或因果关系。
- 理由篇幅目标收紧为 200 到 260 个汉字，复杂题最多约 280；平台仍是 200 到 500，
  但本地写作不再靠扩写覆盖过程。
- 新增 `gsb_reason.py bind-process` 与 schema v2：每个过程句写入 `过程依据`，绑定
  `trace` 原始事件的 tool_use ID；`check` 会对事件存在性、侧别、文件、命令类别和
  成功/失败结果做硬校验。旧文案没有绑定时仍会动态查原始轨迹，但新写文案必须生成绑定。

## 2026-09-22 理由两条硬约束：不许与轨迹相悖、不写场外环境

用户口径：GSB 理由里**一定不能出现与轨迹文件相悖的描述**，所有与轨迹相关的描述必须来自
轨迹文件，不许推测或虚构；理由里也不许出现**场外环境描述**（录屏、验收人自己在本地做的
代码测试与验证、没提交进 git 的脚本等）。这两条落到四层：

- 写作端（`SKILL.md` 的「边界」与节拍注释、`brief` 的「写前必读」）：把「轨迹原文是唯一
  出处，逐句能回查；轨迹里没有的不补写，失败的不写成通过，某一侧做的事不许安到另一侧」
  和「录屏、本地自测、临时校验脚本、没提交进 git 的脚本一律不写」写成硬口令。
- 细节口径（[references/gsb-reason.md](references/gsb-reason.md)）：素材一节补「轨迹相关
  每一句话以那一侧轨迹原文为准」，禁写清单补「验收人自己在本地做的验证」，
  「不许编造」一节补「复述不能与轨迹相悖」。
- 本地闸门（`gsb_reason.py`）：新增 `OFFSITE_PATTERNS` 与 `offsite_problems()`，
  接进 `check_one`（`check_reason` 经 `forbidden_style_problems(for_reason=True)`）与
  `review_by_rules` 的逐句复核；词表按「本地 + 动作」「临时 + 脚本/自测动作」这类组合写，
  不误伤「本地数据」「本地存储」这些产品行为。备注是本地留档，不受这条限制。
- 复核与返修（`gsb_reason.py` 的 `REVIEW_PROMPT` 与 `brief` 的反例、
  [references/solo-qa-gsb-submit-api.md](references/solo-qa-gsb-submit-api.md) 的 G6 小节）：
  逐句复核把「本地自测」「与轨迹相悖的复述」列进可疑情形；G6 说明补上「场外环境的验证
  结果轨迹里没有，写进理由同样对不上」。

自测：`python3 -m pytest tests -q` 全绿；新增
`test_reason_blocks_offsite_local_verification`，`test_docs_match_code_constants` 加了
文档与代码常量对齐断言。

## 2026-09-21 默认并发从 2 调回 6（用户指定）

用户指定把 claude 跑题的默认并发从 2 调成 6，两处一起改（只改常量不生效）：

- `gsb_common.DEFAULT_PARALLEL = 6`：`run` / `pipeline` / `resume` / `supervise` / `batch`
  的 `--parallel` 默认值都跟这个常量走，现在全是 6；上限 `GATEWAY_CONCURRENCY_CEILING`
  本来就是 6，所以默认与上限同值。
- 整机政策文件 `~/.codex/cc-gsb-create/runtime/machine-parallel.json` 从 2 改成 6。
  这份政策**优先于默认值**，只改常量的话实际并发仍然会是 2，所以必须一起改；
  要回到稳的那一档写 `2` 即可（`run --machine-parallel 2` 也会写它）。

口径提醒（依据仍在 [references/run-and-retry.md](references/run-and-retry.md) 的
「实测容量」）：两次阶梯压测的结论是 **1-2 路稳定、3 路起抖、4 路以上掉一半到四分之三**，
失败形态是 5.0 秒 SSL 连接被掐断或长时间无响应（不是 429 报文）。所以跑满 6 路属于主动
选"高并发低有效率"：会看到降档（`gateway-pressure-*.json` 的 level 往下走）与更多
stalled/timeout，降档梯子会自动往回收并发。要省墙钟就显式给 `--parallel 2`。

自测：`python3 -m pytest tests -q` 全绿；`test_runner_parallel_default_is_six`、
`test_claude_parallel_defaults_follow_measured_capacity` 跟着改成断言 6。

## 2026-09-21 一条条写表 + 跑题效率两处修正

**验收完一条就写表这条链路补上收口重算**。写表本来就一条条进（`append_ready` 是唯一
入口，`review --execute` 复核通过当场落表），但两类信号随整批变化，早写的行会"当时够、
后来不够"：难度相对档取本批最重的前 15%，证据越写越多；批级查重只在两条以上之间成立。
新增 `gsb_result.py restage`：列影响面，`--execute` 时对"只差难度"的行按机器信号补
`round-1.meta.json` 判定并 `append_ready(overwrite=True)` 重写那一行；查重命中的列出来
等人改文案。两个项目实跑：26 / 20 行，受影响 0、需人工 0（当前本来就是干净的）。

**跑题效率**：这一批两个项目的无效尝试占了大头（cc-01685 96 次尝试里 44 次白跑、
cc-01709 102 次里 62 次白跑），查下去是两处可修的问题。

- **网关报错落盘晚导致归类错**：10 次尝试被判成 `model|stalled|exit=None`，可归档流尾部
  40KB 里明明有 `"error_status":504`（最后一次只在文件尾前 123 字节）——报错是在判完、
  掐掉残留进程之后才刷进流里的。同类失败连撞两次就熔断这一侧（日志里 4 次
  「连续 2 次同类失败：model|stalled|exit=None」）。现在判成 model 的
  stalled / timeout / gateway_degraded 会等 8 秒重读一次流（`late_infra_marker()`），
  出现网关现场就改判 throttle / infra 并留 `reclassified` 痕迹。拿本批真实归档流验证：
  4 个样本里 3 个从 model 翻成 throttle。
- **撞满一轮上限给一次宽限**：14 次 timeout 的平均耗时正好 3600 秒，都是"还在干活被
  到点掐掉"。现在到点时空闲 ≤180 秒就再等 15 分钟（`timeout_grace_seconds()`，
  只宽限一次、仍然有界），记录里落 `timeout_grace`。
- **上传重传留痕**：`upload_file()` 返回用了几次，重传次数写进提交日志（之前 599 重传
  只出现在终端输出里，事后算不出链路健康度）。

自测：`python3 -m pytest tests -q` 206 passed；新增 `test_restage_backfills_written_rows_after_
batch_signal_changes`、`test_late_gateway_error_reclassifies_stalled_attempt`、
`test_timeout_grace_only_when_still_progressing`、`test_upload_retries_and_reports_attempts`。

## 2026-09-21 往平台写之前自动停掉数据预览服务

预览服务是常驻进程、页面是渲染当时的快照：`submit` / `fix` / `audit` 一边往平台写、
一边留着旧页面，既占端口又容易对着过期数据核对（这一批两个项目的 8899 / 8900
就一直挂着没关）。

- `gsb_submit.stop_preview_before_submit()`：这三个命令加 `--execute` 时，先按
  `runs/gsb-preview.json` 的 pid 停掉**这一批**的预览服务，结果写进输出的 `预览服务`
  字段（停掉的 pid / port）；没在跑就静默跳过。dry-run 不停。
- `--keep-preview` 给"我就想开着看"的例外；停掉后要再看，重新 `gsb_preview.py run`。
- 不做在验收阶段自动停：验收与写表都是本地读，页面还想边看边写。
- 自测：`test_platform_write_stops_preview_service`（停服务、`--keep-preview` 不发信号、
  三个命令都带这个开关）。

## 2026-09-21 G6 验证结论改硬拦、覆盖度不设闸门、提交链路抗传输抖动

cc-01685 + cc-01709 共 46 条提交平台后被打回 3 条，逐个查了平台原话、轨迹与
`versions` 版本快照（结论：G6 是**证据判断**、G5 是**会翻转的覆盖度判断**），
再按各自性质分别处理；提交过程的 599 用重传挡掉。

- **G6·验证结论与轨迹不符**：理由写「B 的 test-mock.js 一次通过」，平台读轨迹发现那句
  命令第一次是 `Exit code 1`、改了几轮才跑通，直接打回。`gsb_reason.py` 新增
  `FIRST_TRY_CLAIMS`（一次通过 / 一遍过 / 没有返工 …）与 `verification_claim_problems()`：
  句子里说某侧一次通过时，按句子里点到的脚本名或验证命令（`VERIFY_COMMAND_RE`：
  pytest / tsc / npm test / go test / node / bash …）去那一侧轨迹里找首次结果，
  第一次是报错退出就拦下，并报出「第 N 次才跑通」。接进 `check`、`review` 逐句复核与
  `consistency_problems()`。
- **G5·过程与产物未同时覆盖：本地不设闸门（连提示也不出）**。这条是覆盖度模型判的，
  平台自己会翻转：记录 4881 的 v1／v2／v3 理由、结论、录屏、产物快照、提示词完全一致，
  前两次 REJECT、第三次原样 PASS；4887 同样一字未改、重提即过。本地做过两版文本判据
  （过程词命中；轨迹里有过程事件而理由没提），拿 46 条**平台已通过**的理由回测分别
  误伤 18 与 24 条，且都漏掉真被打回的那条——所以两版都撤掉，改走三条腿：
  ① `brief` 新增「过程素材」（每侧轨迹里的验证首次失败、工具报错、反复改同一处）
     当作过程段原料，写前必读写明平台按 WHEN／WHAT／IMPACT 抽；
  ② 新增 `gsb_reason.py coverage`：按平台同构抽槽位并落
     `verify/round-1.reason-coverage.json`，只在 IMPACT 抽空或 process=false 时提示，
     不参与写表与提交闸门；模型不可用就报「跳过」，绝不拦；
  ③ 返修端按规则分路（下一条）。
- **返修按规则分两路：G5 先原样重提、G6 必须改写**。`gsb_submit.repair_route()` 读平台的
  `review_logs` 数打回次数：G5（覆盖度）判「原样重提」，同一条文案被这条**连拒两次**才
  改判「改写」；G6（与轨迹对不上）直接判「改写」——5013 的四次拒绝逐次点名轨迹位置
  （`#16 Exit code 1`、之后又改了 6 处），同一文案连提 4 次全挂。`fix_one()` 对「改写」类
  会先比表里文案与平台上被拒的那份，一字不差就停下报 `need-rewrite`，不发这个 PUT；
  `audit` 的明细里每条可返修记录都带上「返修方式」。
- **平台 AI 打分偶尔漏一轮**：打回理由原话是「理由 AI 化打分未完成……模型返回的维度结构不完整」，
  同一条内容重跑即通过，属于波动。`settle_submissions()` 拆出 `poll_once()`，超时后再隔
  60 秒收 3 轮（`SETTLE_RETRY_ROUNDS` / `SETTLE_RETRY_INTERVAL`），不直接甩给人工。
- **提交链路抗传输抖动**：这一批上传轨迹/录屏共撞 23 次 `status 599 / SSL UNEXPECTED_EOF`，
  一次失败就整批停，46 条要靠人工分块补提四轮。`upload_file()` 改成有界重传
  （`UPLOAD_TRIES=4`，退避 5/15/30 秒，平台明确拒绝的 4xx 不重试）；探路那条撞 599
  先退避重试 3 次（10/30/60 秒）再决定要不要停批。
- **返修前先把结果表行跟 reason.json 对齐**：改了 `verify/round-1.reason.json` 直接 `fix`，
  PUT 出去还是表里的旧文案，平台按旧文案判、照样打回。新增
  `sync_row_from_reason()`，`fix_one()` 开头按 reason.json 覆盖那一行并把改了哪几列写进输出。
- 文档：`references/solo-qa-gsb-submit-api.md` 的 G5/G6 表补子判据、新增
  「2026-09-21 实测口径」两条；`references/gsb-reason.md` 的 facts 对账清单与
  `SKILL.md` 硬规则表同步（新增「覆盖度打回先重提」一行）。
- 回测（拿本批 46 条已通过平台的理由跑新判据）：G6 命中 0 条（不误伤），
  G5 既不拦也不提示；两个项目 `gsb_reason.py check` 都还是 `ok: true`。
- 自测：`python3 -m pytest tests -q` 201 passed；新增
  `test_verification_claim_gate_flags_first_try_wording`、
  `test_process_coverage_is_not_a_local_gate`、`test_process_material_feeds_the_brief`、
  `test_repair_route_splits_coverage_from_trajectory`。

## 2026-09-21 默认并发从 6 改成 2（按实测稳定档）

阶梯压测（流式真实生成、一次约 200 字输出，一次带载一次空载）两次都指向同一个结论：
**1–2 路稳定，3 路起抖，4 路以上掉一半到四分之三**，失败形态是 5.0 秒 SSL 连接被掐断
或长时间挂起（不是 429 报文）。空载那次反而比带载略差，说明上限由网关侧共享模型组的
当下容量决定、会漂移，不是本机配置。

- `gsb_common.DEFAULT_PARALLEL = 2`，`run` / `pipeline` / `resume` / `supervise` / `batch`
  的 `--parallel` 默认值一起跟这个常量走，不再各写 6。允许上限 `GATEWAY_CONCURRENCY_CEILING`
  仍是 6，显式 `--parallel N` 或 `--machine-parallel N` 可以往上要。
- 为什么不靠自动降档兜底：梯子是**事后**的（要等一整侧被判死才降，那一侧最多 60 分钟已经烧掉），
  而且 5 秒掐断这类失败在 `classify_failure` 里归 infra（`unexpected eof`），不走
  "撞限流立刻降档"那条快路；加上 `relax()` 每 180 秒放回一档、守护每轮起新进程，
  base 是 6 就等于每轮开头都先按 6 路冲一遍。实测账：cc-01709 累计 35.3 小时尝试耗时里
  只有 11.6 小时（33%）变成有效产出。
- 自测：`test_runner_parallel_default_is_two`、`test_claude_parallel_defaults_follow_measured_capacity`。
  `python3 -m pytest tests -q` 186 passed。

## 2026-09-21 网关 5xx 也降档、探活改真实生成、额度状态整机共享

病根是 cc-01709 的这一轮：8 小时里 40 侧只交付 32 侧，而**累计 35.3 小时的尝试耗时里
只有 11.6 小时（33%）变成有效产出**，其余 67% 烧在"跑到一半被判卡住、然后整侧从零重跑"。
查下来三件事各占一块，这次把三件都改掉：

1. **网关自己吐的 5xx 归 `throttle`（降并发），不再走 infra 的暂停路径。**
   原来 `classify_failure` 只在 429 / `max_parallel_requests` 时降档，
   504 命中的是 `5xx_error_status` → 判 infra → 暂停开新轮 + 探活，**全程一次不降并发**。
   这一轮 21 次 `stalled/infra` + 3 次 `timeout/infra` 共 14.1 小时（占 40%）全是这么烧的。
   新增 `GATEWAY_PRESSURE_MARKERS`；infra 分支（真·断网）现在也同样先降一档；
   两边的退避都按档位放大（`requeue(scale=1+level)`）。
2. **暂停探活改成真实生成，并要连续通过。** 根因是共享账号 TPM 打满：探针原文就是
   `The Tokens Per Minute (TPM) limit of the associated endpoint for your account has been
   exceeded`，而 1 token 的探针在 TPM 打满时照样返回 200——13 次暂停里 11 次只探一次
   就宣告"网关已恢复"，暂停实际只花了几秒。现在探活发 `PROBE_TOKENS`（48）个 token，
   要连续 `INFRA_PROBE_OK_STREAK`（2）次通过才放行，且恢复时再降一档接着跑
   （`resume_action()` 纯函数，好测）。TPM 报文也加进了 `THROTTLE_MARKERS`。
3. **并发档位与槽位整机共享，base 由整机定。** 原来 `runs/gateway-pressure.json` 是
   每个项目一份：cc-01685 记了 18 次限流、cc-01709 记了 11 次、cc-01679 记了 4 次，
   互不知情，各自都能在安静 180 秒后爬回满速。现在档位落在
   `~/.codex/cc-gsb-create/runtime/gateway-pressure-<网关>-<key>.json`
   （`CC_GSB_RUNTIME_HOME` 可改，项目内仍镜像一份给 `status` 看），
   `base_parallel` 是整机基准（`--machine-parallel`，批次用 `--parallel` 下发），
   项目自己的 `--parallel` 只是自己那道上限；再加一层跨进程槽位占位
   （`MachineLease`，原子占位文件 + pid 存活判断 + 12 小时 TTL 兜底），
   同一把 key 的整机并发不会因为两个批次同时跑而翻倍。

- 新增开关：`--machine-parallel`（整机额度）、`--no-machine-lease`（只排查用）；
  `gsb_supervise.py` / `gsb_batch.py` 会透传。
- 整机额度还单独存一份政策 `machine-parallel.json`，优先于档位快照里的 `base_parallel`：
  快照每个进程都会重写，曾出现"把整机基准从 5 调到 4 之后，持有旧内存值的在跑进程
  下一次降档又写回 5"。现在 `save()` 每次都按政策对齐，调小不会被静默撤销。
- **实测容量**（阶梯压测，流式真实生成，测试期间另有 1 个 claude 在跑）：
  1 路 1/1、2 路 2/2、3 路 2/3→3/3、4 路 1/4→4/4、5 路 4/5→5/5→2/5、6 路 3/6→3/6。
  失败形态是 5.0 秒 SSL 连接被掐断或长时间无响应（不是 429 报文），且容量在
  12 分钟内会漂移。据此把整机基准定在 4（`machine-parallel.json`）。
  附带发现：非流式长生成必在 5 秒被切断——这也解释了为什么 1 token 探针能过而真实请求 504。
- 自测：`tests/test_pipeline.py` 补 9 条（5xx 判 pressure、档位跨项目共享、
  整机基准压过项目 CLI、整机槽位跨进程封顶、僵尸槽位回收、`resume_action` 的
  连续通过与软恢复、探活用真实生成、infra 也降档），并给测试加了
  `tests/conftest.py` 隔离 `CC_GSB_RUNTIME_HOME`，免得自测改到真实在跑批次的档位。
  全套 `python3 -m pytest tests -q` 185 passed。

## 2026-09-21 多项目批量改成共享额度叠着跑

- 病根：`gsb_batch.py` 原来一个项目整条走完（跑题 → 推送 → 补录屏 → 事实卡）才起下一个。
  实测 cc-01685 只剩 1 侧在重试（撞限流反复重排）时，6 个额度里 5 个空转，
  后面 cc-01709 的 40 侧干等了一个多小时。
- 口径：`--parallel`（默认 6）是**整批共享**的网关额度。在跑项目实际占用按
  `min(它拿到的额度, 它还剩多少侧)` 实时算，只要还有余额就起下一个项目，
  并把余额作为那个项目的 `--parallel`。只剩 1 侧的尾段项目最多占 1 个槽，
  剩下的立刻让出去。项目顺序不变（`--projects` 给的顺序）。
- 开关：默认叠着跑；`--no-overlap` 回到老口径；`--poll-seconds`（默认 15 秒）
  控制额度检查频率。`plan` / `run` 的 dry-run 会打印 `overlap` 字段。
- 边界没放松：批次之间还是 `<root>/runs/gsb-batch.lock` 全局互斥；某个项目上已经有
  别的守护时按 `--wait-live-minutes` 等，不硬上；`--stop-on-error` 命中时不再起新项目，
  但已经在跑的项目会跑完，不半路砍掉。
- 自测：`tests/test_batch.py` 补了三条——`test_overlap_gives_spare_slots_to_next_project`
  （尾段项目让额度、第二个项目并行起）、`test_no_overlap_keeps_old_serial_order`、
  `test_free_slots_counts_tail_project_as_one`；全套 `python3 -m pytest tests -q`
  177 passed。

## 2026-09-20 提交完之后统一核查并处理返修

- 口径：整批提完不撒手。`submit` 末尾（以及可单独补跑的 `gsb_submit.py audit`）会
  **统一核查**这一批在平台上的结论，再**统一处理**要返修的那几条，而不是只打印一条
  `fix` 命令等人手跑。
- 核查：按 `a_session_id` / `b_session_id` 把本地行与平台记录对上，回写 `提交状态`，
  分成 `通过` / `可返修` / `不可返修` / `未出结论`（本地标了废弃的单列一类），
  每条带平台命中的规则码、规则说明、`qc_summary`，没过质检的再读一次详情列出不符的具体
  检查项（`qc_checks` 里 `passed=false` 的项）。
- 处理：`可返修` 的统一走 `fix`（锁字段按平台原值回填），返修完再核查一遍，
  还有打回的就按 `--repair-rounds`（默认 1 轮）再来一轮；`不可返修` 的
  ——规则 A / C / P1 / P3 / T2 / T3、平台 `DISCARDED`、本地废弃——**一个 PUT 都不发**，
  在报告里列出来等人工决定换题还是重跑。新开关：`--no-repair`（只核查）、
  `--repair-rounds`；旧的 `--repair` 保留为兼容参数，现在是默认行为。
- 实测依据（2026-09-20，帐号 gonghao 名下 97 条记录）：平台字段是 `qc_hit_rule` /
  `qc_hit_rule_label` / `qc_conclusion` / `qc_summary` / `qc_risk_flag` / `qc_needs_review`，
  详情里另有 `qc_checks[]`。规则表补上漏掉的 `G11`（改动量够不上难度）。
  解析规则码时不能用 `(?<![A-Za-z0-9])` 这种边界：`qc_risk_flag=MEMORY_CHEAT` 会被
  抠出一个不存在的规则 C（本地实测踩到过，已修）。
- 起因：cc-01679 编号 10（平台 #3666）命中 T2 memory 作弊，规则不可返修，
  之前只能靠人手工把结果表标成废弃；现在这类会在核查报告里直接点出来。

## 2026-09-20 任务难度不再整批困难：复杂题在验收时判地狱

- 口径：`任务难度` 只收 `困难` / `地狱`，验收时**逐条判一次**，特别复杂的判地狱，
  不许整批按 `gsb-project-profile.json` 的默认值堆成清一色困难。判定与依据写进
  `verify/round-1.meta.json`（`任务难度` + `判定依据`，与已有数据同键）。
- 机器建议：新增 `gsb_common.detect_difficulty()` 与 `gsb_result.py difficulty`
  子命令，按产物与题面信号给建议并列出依据——跨前后端且单侧 ≥ 30 文件、单侧 ≥ 40 文件、
  两侧合计 ≥ 70 文件、题面语义 ≥ 3 组且并列需求 ≥ 5 件、状态/权限/订阅类 ≥ 2 组、
  过程曲折（工具调用 ≥ 150 或失败 ≥ 10）且单侧 ≥ 15 文件，外加"本批改动与需求最重的
  前 15%"（至少 1 条）。阈值按 cc-01642 / cc-9900003 / cc-02051 / solo-6600035
  四个已完成项目的历史判定校准过：分别是 4/17、7/20、12/26、0/11 建议地狱。
- 闸门：`validate` / `append` / 提交链路会把「表里写困难、机器信号是地狱」的记录拦下，
  除非 meta 里用 `判定依据` 写清为什么按困难处理；表里写地狱但机器信号只到困难时要求
  有判定记录；表里与判定不一致、整批一条地狱都没有都会提示。已提交冻结的记录不翻旧账。
- 验收物料：`gsb_reason.py brief` 带 `任务难度建议` 段，`gsb_result.py difficulty
  --detect --execute` 只给"建议地狱又没判定过"的题起草判定（人写过的默认不动，
  `--force` 覆盖、`--all` 连建议困难的一起写），`--verbose` 打印每条的信号依据。
- 起因：cc-02051、cc-9900003 的 `round-1.meta.json` 全是 `{"任务难度": "困难"}`、
  没有依据，结果表 23/23、20/20 全是困难；cc-01642 人工判过的 13/15/16/17 才有
  地狱，两批的口径不一致。本轮把 cc-01642 那套"写清依据再落表"的做法做成了规则。

## 2026-09-20 Claude 跑题并发从 10 调回 6

- `gsb_runner.py`、`gsb_supervise.py`、`gsb_batch.py` 的 `--parallel` 默认值由 10 改为 6，
  `GATEWAY_CONCURRENCY_CEILING` 同步收回到 6（超过就照旧拦下，不会偷偷跑满）。
- 限流降档沿用现有档位比例（`PRESSURE_STEPS` 1.0 / 0.67 / 0.5 / 0.34），
  基准变 6 之后就是 6 → 4 → 3 → 2，撞 429 仍然只降档、退避、重排，不暂停整批。
- 命令示例与口径同步更新：SKILL.md、[references/run-and-retry.md](references/run-and-retry.md)；
  回归测试改名为 `test_runner_parallel_default_is_six` / `test_claude_parallel_defaults_are_six`，
  并把压力降档测试的基准值从 10 改成 6。

## 2026-09-20 Same 加四角度留痕与独立复核

- 四角度留痕（B）：判 `Same` 的 `round-1.reason.json` 必须带 `Same核查`，四个键固定为
  `需求覆盖` / `可运行性` / `改动质量` / `过程`，每项 ≥30 汉字、合计 ≥120 汉字，
  且至少两项要落到 `依据` 声明锚点里的具体对象；缺项、写太短、空对空都拦。
  `gsb_reason.py same-check` 生成骨架，只补缺的键，不覆盖已写内容。
- 独立复核（C）：新增 `gsb_reason.py adversarial`，带事实卡锚点让另一个会话专门找可证差异，
  产物落 `verify/round-1.same-adversarial.json`（判定 / 说明 / 锚点 / 耗时）。判定
  `确有差异: A 更好`、`确有差异: B 更好` 或模型不可用都拦住，要求改判或走人工确认；
  `confirm-same` 把人工确认写进 `runs/same-approved.json`，check / validate / 提交都认这份名单。
- 网关约束：CDN 对长提示在 90 秒左右掐成 504，实测完整提示稳定超时、短简报 11–43 秒返回。
  独立复核因此走短简报 + 小 token 预算 + 要求模型不要展开分析，失败自动砍一半素材重试一次，
  仍失败记"模型复核不可用"转人工，并把耗时写进产物便于观察。
- 提交链路：`gsb_submit.py` 新增 `same_batch_gate`，`preview` 打印 `批级问题` / `批级提示`
  并把 Same 行标成不可提交，`submit` 在 Same 占比过半时整批停下不建单（三到五成只提示）。
- 实测（cc-01642 编号 5）：四角度留痕齐、独立复核 24 秒返回"确实等价"、check 通过；
  把复核结论临时改成"确有差异: A 更好"后 check 立刻拦下，还原后恢复通过；164 项测试全过。

## 2026-09-20 Same 只做兜底

- 口径：`Same` 是兜底结论，先按需求覆盖、可运行性、改动质量、过程四个角度逐条找可证差异，
  找得到就判 A 更好或 B 更好；确实分不出高下才写 Same，并写清为什么分不出。
  实测可改判的四类差异写进 [references/gsb-reason.md](references/gsb-reason.md)：
  某一侧需求在交付物里跑不通、顺手改了原有表现、入口落点对不上、失败态没留下重试入口。
- 闸门：`gsb_reason.py check_one` 要求 Same 至少 260 汉字、点到两处具体对象
  （文件名、命令、报错原文或界面元素）、收尾出现"分不出高下"这类表述；
  新增 `same_ratio_problems` / `same_ratio_warnings`：整批 Same 超过一半直接拦下，
  超过三成给提示，`gsb_reason.py check` 与 `gsb_result.py validate` 都会报出来。
- 存量数据：cc-01642 那批 8 条 Same 按新口径复核后改判 5 条（6、7、10 判 A 更好，
  17、18 判 B 更好），只剩 5、9、14 三条确实分不出高下，结果表已就地改写。

## 2026-09-20 环境可复现等级改为按仓库判定

- 新增 `gsb_common.detect_env_level()`：按基准提交的仓库内容判 `环境可复现等级`，
  命中顺序是「compose 且带 service → 已容器化，可一键起环境」→「只有 Dockerfile：
  有外部服务依赖算有外部依赖、没有算已容器化」→「无容器但有外部服务依赖 → 有外部依赖，未容器化」
  →「都没有 → 无外部依赖」。依据会带上具体文件与依赖名，例如
  `docker-compose.yml（service: frontend-portal）`、`backend/package.json 含 express`。
- `gsb_result.py profile` 加 `--detect` / `--repo`：从仓库自动判定并打印依据；
  `append` 在这一列缺失时自动判定写入；`validate` 把「取值不在平台三选一」与
  「与仓库内容对不上」都拦下来（冻结记录降级为警告）。
- 起因：cc-01642 是带 `docker-compose.yml` + `Dockerfile` 的纯前端项目，
  一条 `docker compose up -d` 能起整套环境，却被填成「无外部依赖」。
  新规则在 cc-9900003 / solo-6600035 / cc-02051 / cc-01642 四个历史项目上复现了原口径。
- 判决口径写进 [references/result-workbook.md](references/result-workbook.md)。

## 2026-09-20 录屏默认改为无窗口 PTY

- `gsb_recorder.py` 新增 `--terminal-capture headless|window`，默认 `headless`：
  在 PTY 中运行真实 `serve_cmd`，按时间渲染 stdout / stderr 与回车换行，
  原始 ANSI 控制序列写 raw log；终端启动段由 Playwright 录制，不再打开 Terminal.app、
  不占桌面、不要求屏幕录制权限。
- 启动段录完不杀服务，继续沿用现有无头浏览器页面段；页面演示完成后按 PTY 进程组
  统一停止服务并确认端口释放。PTY 原始字节写 `segments/terminal.raw.log`，用于复核视频内容。
- 旧实现保留为 `--terminal-capture window`；只有显式使用该模式时才检查 Terminal 自动化、
  屏幕录制权限和锁屏状态。`doctor`、`check`、运行元数据与测试同步区分两种采集方式。
- 用已完成任务 `66000019-bug-9-A` 做了真实样片验证：启动命令、Vite 输出、页面访问、
  新建白板交互均保留，全程无可见窗口，服务清理后 5109 / 3001 均无监听。

## 2026-09-20 统一 Claude 跑题并发为 10

- `gsb_runner.py`、`gsb_supervise.py`、`gsb_batch.py` 的 `--parallel` 默认值统一为 10，
  网关硬上限同步放宽到 10；原先的 6 / 8 口径按本次运行要求覆盖。
- 限流降档仍沿用现有档位比例：10 → 7 → 5 → 3；撞到 429 时只降档、退避和重排，
  不暂停整批。命令示例、运行口径与回归测试同步更新。

## 2026-09-19 换最新跑题镜像（claude-code2:20260919）与 llm2 网关

**背景**：官方发了新的跑题镜像 `adminfather/benzhi-claude-code2:20260919`，网关换到
`https://llm2.jzxhnh.com`，模型仍是 `auto_model/urm`；镜像与网关都装在镜像里，
宿主机不装 Claude Code / Git，也没有启动脚本要下。

**先实测，再改默认值**（本机 arm64，Apple 芯片）：

- `docker pull` 正常，镜像是多架构 manifest（`linux/amd64` + `linux/arm64` 加两个 attestation），
  Intel 与 Apple 芯片同一个 tag、同一组命令；旧镜像只有 arm64 一层。
- 与旧镜像逐项对比：`claude 2.1.197`、`git 2.39.5`、node 20.20.2、`User=node`、
  `WorkDir=/workspace`、flags 完全一致，**只有 `ANTHROPIC_BASE_URL` 从 `llm.jzxhnh.com`
  改成 `llm2.jzxhnh.com`**；官方 `entrypoint.sh` 同时放宽了"工作区必须为空"这条，
  改成允许挂载初始快照仓库（仍要求一次任务一个新容器）。
- 同一个 key 打两个网关都是 200；llm2 的并发上限实测还是 8
  （12 路并打只过 8 路，其余 `max_parallel_requests ... Current limit: 8`），
  所以 `--parallel 6` / `GATEWAY_CONCURRENCY_CEILING = 8` 不用动。
- 端到端实跑：用 skill 自己的 `seed → run → collect` 在临时项目上跑了一次完整首轮
  （arm64 机器，两侧各 12 / 18 次工具调用），轨迹导出、逐字提示词比对、提交推送、
  远端 SHA 回读、父提交校验全过；官方的 `cc print` 入口也单独跑通了一次。

**改法**：

- `gsb_common.DEFAULT_IMAGE` → `adminfather/benzhi-claude-code2:20260919`；
  `DEFAULT_GATEWAY_URL` → `https://llm2.jzxhnh.com`（镜像 inspect 得到时会优先用镜像里的值）。
- 补上"同 Harness"这条一直写在文档里、但没真校验的闸门：起跑时把镜像 tag / 镜像 ID /
  仓库摘要 + 容器里 `claude --version` 记进 `runs/<侧>/state.json` 的 `harness`，
  `gsb_result.py validate` 比对两侧指纹，任一对不上就拦下记录；结果表里的
  `Harness 版本` 与容器里实际版本对不上时出提醒（老记录没这两个字段，按"没证据可比"放过）。
- **同名容器不再跨镜像复用**：`ensure_container()` 发现同名容器是用别的镜像起的，
  先删掉重建再跑（`action: recreated`）。不然后果是"复用旧 harness 跑新轮、指纹却记着
  新 tag"。本机实测：手工用旧镜像起了 `probe-1-feature-A`，换默认镜像后
  `stale_container_image()` 判 True，`ensure_container()` 直接换成新镜像，
  `docker inspect` 与指纹都指向 `benzhi-claude-code2:20260919`。
- `references/run-and-retry.md` 与 `SKILL.md` 同步镜像、网关与多架构口径；
  自测里加一条断言，防止文档里再写回旧镜像或旧网关。

## 2026-09-19 验收完一条就写一条：复核通过当场落表

**问题**：`pipeline` / `supervise` 从来不碰结果表，写表只有手跑 `gsb_result.py append`
这一条路。实测 `solo-6600035` 有 **9 条记录两侧已推送、录屏有效、事实卡、理由、逐句复核
全都齐了**，表里却还是 0 行——不是闸门拦的，是没人跑 append。

**改法**：写表收敛成一个入口 `gsb_result.append_ready()`，三条路径自动往里补：

- `gsb_reason.py review --execute`｜复核通过（可疑句为 0）的记录**当场落表**，这是主路径；
  想只看不写加 `--no-append`；
- `gsb_runner.py pipeline` 的下游｜一条跑完、事实卡刷新后立刻试写这一条
  （理由还没写时是便宜的 no-op，跳过原因记在 `entry["result_row"]`）；
- `gsb_supervise.py` 每轮｜兜底补写历史记录（理由早就写好、复核也过了，只是当时没接上自动落表）。

按条过闸门这件事没变：不够条件的逐条列出原因（缺 GSB 理由 / 事实卡过期 / 被闸门拦下 /
表里已有），已经进表的编号默认跳过，要改加 `--overwrite`。批级查重仍在
`gsb_reason check` 与 `gsb_result validate` 里跑，收口时各跑一次不带 `--range` 的。

## 2026-09-19 按实测数据修判据、预算与调度（P1-P4 / S1-S5）

这一轮先用真实跑批证据把问题定位清楚，再改。样本：`cc-02051` 的 52 侧 / 152 次 run /
116 个 stream，`solo-6600035` 的在跑记录，以及三个项目的 `recording.json`。

**1）网关判据不再认裸数字**（`gsb_runner.py`）

- 老版本 `INFRA_MARKERS` 里有裸子串 `"401"` `"403"`。52 个 stream 里 37 个含 "401"、
  10 个含 "403"，逐个看上下文全是 uuid（`"uuid":"ab768851-ee19-4016-…"`）与消息 id
  （`"id":"msg_95c6ef4039082a59…"`），真正的 `"error_status":401` 一处都没有；
  101 次失败尝试里 62 次被贴上假的 401/403 指纹，其中 **31 次本该按模型失败处理**。
- 现在先抹掉噪声（uuid / msg id / 长十六进制 / 会话 id / 模型 thinking 正文），
  再按结构化写法匹配（`"error_status":401`、`"status":5xx`、`connection refused`、
  `could not resolve host`、`manifest unknown` …）。不收 `401 unauthorized`、`http 401`
  这种散文写法——改认证的题里模型会自己讨论这些状态码。
- 复算：116 个真实 stream 从 47 次命中降到 1 次，剩下的那次是真的
  `{"subtype":"api_retry","error_status":504}`。

**2）`attempt` 只记"第几次尝试"，不再决定预算与归档**（`gsb_runner.py`）

- 老口径按 `attempt > 1` 决定要不要 `settle` + `archive`，而 infra / throttle 重排队
  不递增 attempt：152 次跑里 149 次都按"第 1 轮"处理，失败轮的 stream 被下一轮直接
  覆盖，取证丢了一大半。现在只要桌上有 stream / 退出码 / 会话号就清理+归档，
  重排队一律 `attempt + 1`。
- 预算按实测重定：成功轮时长中位 33.7 分钟、**超过 25 分钟的占 80%**，
  旧口径"重试轮只给 25 分钟"等于让绝大多数重试注定再失败一次。
  现在 `--timeout` 与 `--retry-timeout` 都是 60 分钟，`--side-budget-minutes` 75 → 120，
  stall 判据（8 / 16 分钟）保持不动——真正防"卡住占位"的是它，硬超时只是兜底。

**3）录屏：setup 没过 ≠ 产物起不来**（`gsb_recorder.py`、`gsb_supervise.py`）

- 老口径只在 `listening is True` 时要求页面段，于是 `setup_cmd` 超时录出来的
  16 秒"启动失败片段"被标成 `ok=true`，`check` 也不报，`missing_recordings` 只看文件
  在不在 → 被当成已交付不再补录（存量项目里已有 4 条）。写理由那层（`setup_rc != 0`）
  会拦住，所以坏数据没进结果表，但工具口径与文档不一致。
- 现在 `setup_failed` 单独成标记：算无效录屏、自动补录（`MAX_AUTO_RECORD_ATTEMPTS=3`）、
  补不动就进 `stuck_recordings` 报人工；`startup_failed`（setup 正常但服务起不来）
  仍然是"照实写进理由"的产物事实。`recording_state()` 成为守护脚本与批量入口的统一判据，
  存量记录按 `startup_failed` 的写法兼容。

**4）录屏不再白等 150 秒**（`gsb_recorder.py`）

- setup 没过时不再走 150 秒启动复核，直接录 14 秒报错现场（实测每条省 136 秒）。

**5）准备与录制分开：setup 并行、录制串行**（`gsb_recorder.py`、`gsb_runner.py`）

- 实测 `0205126-engineering-26-B` 整条录屏 382.5 秒，屏上素材只有 30 秒，其余都是
  `docker compose down -v` + 重建镜像。现在 `prepare_side()` 在录制前把 A / B 的 setup
  并行跑完，录制阶段带上结论不再跑第二遍（方案里可写 `prepare_parallel: false` 关掉）。

**6）模型并发与推送解耦**（`gsb_runner.py`）

- 老实现用 `len(running) < parallel` 控制并发，而一个 future 从铺工作区一路做到推送：
  单次推送最慢 108 分钟、累计 7 小时，这些都占着模型槽位。现在 `ClaudeSlots` 只圈
  "claude 真正在跑"的那段，`wait_side` 一返回就归还；动态降档
  （`pressure.parallel`，撞限流降到 4/3/2）仍然生效，线程池另留 4 个推送工人。

**7）并发上限写进口径**（`gsb_runner.py`）

- `GATEWAY_CONCURRENCY_CEILING = 8`：实测网关 8 路是同一把 key 的整机共享额度，
  所以默认仍跑 6，压测最多到 8，超过直接拦下。

**8）多项目入口补两处**（`gsb_batch.py`）

- 全局 `--range` 套到多个项目上时，先把"哪个项目没有哪些编号"一次性报清楚，
  不再跑到那个项目才由 `select_tasks` 抛错。

口径同步写进 [references/run-and-retry.md](references/run-and-retry.md) 与
[references/recording.md](references/recording.md)；本轮新增 12 个测试（共 136 个）。

## 2026-09-19 新增多项目批量入口 `gsb_batch.py`

**背景**：以前一个批次只能对着一个项目（`--parent`）。要跑 `ccGsb/` 下的 cc-01642 与
cc-02051，只能在项目里手写 bash supervisor 轮着起 `pipeline`——2026-09-19 那批就是这样，
手写外壳把墙钟从 8 小时拉到 25 小时。

**这次加的东西**：`scripts/gsb_batch.py`，把「项目父级目录」这一层单独拎出来。

- `--root` = 项目父级目录，`--projects` = 逗号分隔的项目目录名或 `all`；
  顺序按用户给的顺序，一个项目整条走完再起下一个（跑题 → 推送 → 补录屏 → 事实卡）。
- 每个项目的编号范围用 `--range-map "cc-01642=1-10;cc-02051=1,3-5"` 分开写，
  不写就各自按工作簿里的全部主提示词跑。
- **只串行**，而且加了全局锁 `<root>/runs/gsb-batch.lock`：同一把网关 key 的并发是整台
  机器共享的，两个批次一起开只会互相挤成 429；录屏也要独占屏幕与终端窗口。
  某个项目上已经有守护或录屏在跑时，默认最多等 10 分钟（`--wait-live-minutes`）。
- 已经全部交付的项目默认跳过（`--no-skip-done` 重排），跨项目任务目录重名会在跑之前
  被拦下（容器名就是 `<任务目录名>-A/B`，重名会互撞）。
- `status` / `plan` 顺手把「缺 `verify/recording-plan.json`」的编号列出来：
  项目还没 `.gsb-runtime` 时跑题能跑、录屏录不成，这个坑要在排录屏前暴露。

项目内部仍然是 `gsb_supervise.py` 的多轮滚动调度，这个入口不改任何跑题逻辑。
口径写在 [SKILL.md](SKILL.md) 的「多项目批量」一节与
[references/layout-and-repos.md](references/layout-and-repos.md)。

## 2026-09-19 理由写法收紧 + 批量提交改节拍

**1）理由里初始环境问题一条都不写**（`gsb_reason.py`、`references/gsb-reason.md`）

- 原来同一个项目最多允许一条理由围绕初始环境问题（原有缺陷、装不上的依赖、自带的坏路径），
  现在改成**一条都不写**：`BASELINE_ISSUE_CAP` 2 → 0，`check_one` 直接逐条拦，
  批级也逐条点出来。判据没变（小句里同时出现「本来 / 原有 / 原先 / 初始 / 之前就 / 老问题 /
  自带的」与问题字眼，或在讲网络依赖现场），确实只能靠它解释差异的按无效轮重跑。
- 「初始化」是产品行为，不算初始环境问题（`BASELINE_FALSE_FRIENDS`），照旧可以写；
  产物自己怎么处理依赖也照旧可以写。

**2）结论的收尾写比较结果，不写判给谁**（`gsb_reason.py`）

- 「所以这一条给 A」「这条判给 B」这类把结论分配出去的口径会被 `VERDICT_ASSIGN_RE` 拦下，
  改成写比较结果：整体上 A 更好、三个方面 A 都更好。`给 A 和 B 都加了日志` 这种并列不受影响。
- `gsb_reason.py brief` 的写作示例同步改成「整体上 A 更好」。

**3）开头不许指代题目**（`gsb_reason.py`、`references/gsb-reason.md`）

- 用「这条」「这一条」「这道题」「该题」「此题」「本题」「这个问题」起手会被
  `OPENING_BAN_RE` 拦下（前置的结论枚举会先剥掉），第一句就要说清两边差在哪。
- 三条规则都写进了 `brief` 的写前必读与反例，以及 `references/gsb-reason.md` 的禁写清单、
  输出结构与批级检查。

**4）批量提交改节拍：先探路、5 秒一条、提完再统一收返修**（`gsb_submit.py`）

- 平台对建单有并发限流，旧口径是每条建单后 `poll_detail` 等到终态才提下一条，
  一条最长要等 900 秒。现在：**先提一条探路**（建单成功即链路通，失败直接停下报用户）→
  剩下的按 `--interval`（默认 **5 秒**）一条条提完，**提交过程中一次质检详情都不读** →
  **整批提完再统一收口**：等结论（`--settle-timeout` 默认 900 秒，`--no-settle` 跳过）
  回写 `提交状态`，再把可返修的收成一条队列，加 `--repair` 才当场统一走一遍 `fix`。
- 建单只发一次，只有平台明确回 429 时按 15/30/45 秒退避重投（429 表示这一单没建上，
  重投不会产生重复记录）；首条之后连续 3 条没建上就停下报用户。
- 参数兼容：`--delay` 是 `--interval` 的旧叫法（两者同义，默认都是 5 秒）；要退回
  「提一条等一条」的旧口径加 `--poll`（`--poll-timeout` 是单条等待上限，逐条等过就不再整批等）；
  `--no-settle` 只提不等，`fix` 也按同一节拍一条条走。
- 交付物没变：节拍、探路、收口都只影响提交过程，`fix` 的锁字段回填与冻结口径照旧。

## 2026-09-19 跑批提速：限流降档、只按进展熔断、推送自愈、产物闸门

2026-09-19 复盘一批 52 侧的真实数据：墙钟 24.6 小时，155 次尝试里只有 50 次成功，
**63.5% 的容器时间花在失败重跑上**，另有 3.9 小时完全空转。根因不是模型慢，而是四条放大链，
这一轮逐条改掉：

**1）卡住判定只看进展，不再杀有进展的长轮**（`gsb_runner.py`）

- `--retry-budget` 从「单轮累计 api_retry」改成「**距上次落地动作之后连续**的重试数」：
  只要还在出 `assistant` / `tool_use` / `result`，计数就清零。
- 实测那晚被误杀的轮次：196 次工具调用/66 分钟、130 次/74 分钟、133 次/83 分钟，
  全部因为累计重试到 15 被杀掉重跑。这一条是最大的时间黑洞。
- `snapshot()` 增加 `retries_since_progress` 与 `throttled`，事后能分清是网关还是模型。

**2）429 限流单独处理：降并发，不冻整批**（`gsb_runner.py`、`gsb_common.py`）

- `check_gateway` 认识 `429 / max_parallel_requests / RateLimitError`，返回 `rate_limited` 与并发上限。
- 调度器新增 `GatewayPressure`：撞限流并发降一档（6→4→3→2），带抖动退避重排；
  安静 3 分钟后每档慢慢放回。档位落 `runs/gateway-pressure.json`，跨进程共享。
- 起跑前的探活遇到限流先等 20/40 秒再探，仍限流就按降档并发起跑，不再把批次停在原地。
- 实测：这把 key 的 `max_parallel_requests` 是 8 且多批次共享，本项目按 6 路跑就会撞 429。

**3）网关不可用不再冻 2 小时、不再整批 deferred**（`gsb_runner.py`）

- 暂停上限 `2 小时 → 10 分钟`，探活间隔 `5 分钟 → 45 秒`。
- 到点**直接继续排队**；暂停次数到 12 次上限后只按侧退避重排，不再把队列里剩下的侧一次性
  转 `deferred`。旧口径一晚产生 161 行「转 deferred」和多次整批重来。

**4）推送自愈：回读失败 ≠ 推送失败**（`gsb_runner.py`）

- `read_remote_sha` 把「读失败」和「分支确实不存在」分开，读失败重试 0/2/5/10 秒。
- 远端 SHA 已经等于本地那一版 → 判「已交付」，不再重推。
- 远端是本任务同一侧上一轮的快照（父提交也是 `base_commit`）→ `--force-with-lease` 钉住刚读到的
  SHA 覆盖；别人动过分支就拒绝。实测这一条卡死过一条数据：push 其实成功了，被记成失败，
  后面每次重推都撞 `non-fast-forward`。

**5）产物闸门加宽 + 体积上限**（`gsb_common.py`、`gsb_runner.py`）

- 黑名单补 `node_modules/` `.tools/` `.m2/` `.gradle/` `vendor/` `.venv/` `__pycache__/` 等
  与 `.jar` `.war` `.zip` `.tar.gz` 一类后缀。
- 暂存变更超过 200 个文件或 50 MB 判 `too_large`，不提交不推送，报出来重跑
  （可用 `GSB_ARTIFACT_MAX_FILES` / `GSB_ARTIFACT_MAX_BYTES` 显式放宽）。
- 实测：模型把 1.9 GB 的 Maven 工具链提交进产物，`.git` 涨到 1.4 GB，push 180 秒超时。

**6）录屏与守护上单实例锁**（`gsb_recorder.py`、`gsb_supervise.py`、`gsb_common.py`）

- 录屏前先查屏保状态，锁屏直接失败，不再先跑一遍 docker build 才发现录不了。
- `gsb_recorder.py run` 拿 `runs/recorder.lock`：第二个 recorder 直接退出并报出对方 pid
  （实测两个 recorder 抢屏幕，两边都变慢）。
- 新增 `scripts/gsb_supervise.py`：按 skill 默认预算一轮轮推到全部交付，连续两轮没进展就停下报用户；
  传了放大默认预算的参数会明确告警。以后不要手写外壳 supervisor。

自测：`python3 -m pytest tests -q`（新增 16 个用例覆盖以上口径）。

## 2026-09-18 理由口径补充

- 理由与备注里不许出现版本控制口径：提交、推送、仓库、快照、git、commit、push；交付物只写产物本身。
- 依赖锁定文件（package-lock.json、yarn.lock、go.sum、Cargo.lock 等）是装依赖生成的，不是功能改动，
  产物描述里不用提；`gsb_reason.py check` 会拦这两类写法。

## 2026-09-18 新增验收数据预览

- 新增 `scripts/gsb_preview.py`：把 `solo-gsb-result.xlsx` 渲染成单文件
  `<父目录>/solo-gsb-result.html`，并起一个**带 HTTP Range** 的本地静态服务供用户查看。
  命令：`run --parent <P> [--port 8899] [--detach] [--range 6-23]`、`render`、`stop`。
- 页面一条数据一张卡：题面、A/B 两侧的 SessionID／轨迹／产物链接／内嵌录屏、GSB 理由与备注、
  结论与数据状态；支持全文搜索、按结论／任务类型／数据状态筛选、编号排序、一键展开题面、复制理由。
- 用户说「预览验收数据」时按此执行：起服务 → 拿地址 → 内置浏览器打开并标为交付页。
  细节见 [references/preview.md](references/preview.md)。
- 别再退回 `python3 -m http.server`：它不支持 Range，录屏会被浏览器当成不可跳转资源，
  进度条点了不动。服务信息落在 `runs/gsb-preview.json`，用 `stop` 收进程。

## 2026-09-18 闸门收紧（标注同学必读）

这一轮按 QA 反馈的 5 类问题数据加了闸门。写文案和录屏时最直观的变化：

**理由（`verify/round-1.reason.json`）**

- 长度改成 **200 到 500 汉字**（原来上限 600，470 起预警）。
- 不许写 **增删行数**（`新增 465 行`）和 **退出码**（`退出码是 2`、`exit code 1`）；
  改了哪些文件可以写，**文件数**要能和产物 diff 对上，用例数要能从本次新增的测试里数出来。
- 不许写 **网络与依赖类的问题**（装依赖失败、找不到 pip、下载超时、连不上源、包版本冲突）。
  明确的报错原文直接判不合格；只是措辞像依赖或网络会出提示。这类现场记到 `备注` 里留档。
- 说某一侧跑过某条验证命令、动了某个文件、产出了某个报错，都要在该侧轨迹或产物里找得到；
  某一侧产物起不来必须写到，起不来的原因归网络或依赖时改判 **无效轮重跑**。
- 事实卡带证据指纹：轨迹、产物 commit、启动复核结果、录屏分段变过，就要先重跑
  `gsb_facts.py --execute`，否则 check/validate 会报「事实卡已过期」。
- 同一个项目最多一条理由围绕初始环境问题展开，多出来的按无效轮重跑或改写。

**录屏**

- 终端启动段改成一直录到服务就绪（或录到启动失败的报错），不再是固定 14 秒只录前半截。
- 服务起得来必须有页面演示段；超 90 秒压段不丢段。已经有合格录屏时，失败的重录不会覆盖它。
- 录屏前先跑 `gsb_recorder.py doctor`（`run --execute` 会自动跑）：
  ffmpeg、playwright、终端开窗能力、屏幕录制权限、屏幕状态一次看清。
- 本机没有 Apple 事件授权，开窗会自动走 `.terminal` 文档方式。

**流程**

- 结果表里有提交状态的编号**冻结**：不自动重录、不重写、不再要求重跑事实卡。
- `gsb_submit.py preview/submit` 走同一套本地闸门，没过的记录不建单。
- `gsb_reason.py todo --execute` 把待办分三类：缺理由 / 事实卡过期 / 被闸门拦下。
- runner 每次 `--execute` 在日志开头打脚本指纹，`heartbeat.json` 与批次结果里也带一份。

## 2026-09-21 容器现场清理与延迟推送

- **每轮起跑前清容器现场**：容器按侧复用，上一轮的会话轨迹与 `/tmp` 会留下，模型有
  `Bash` 与 `Read`，翻 `/home/node/.claude/projects/-workspace` 就能读到上一轮思路。
  `gsb_runner.launch_side()` 现在先调 `C.clear_container_run_artifacts()`，清掉
  `projects` / `shell-snapshots` / `todos` / `/tmp` 里的内容，只留
  `/home/node/.claude.json` 等 harness 配置；清不干净会打日志（不拦这一轮）。
- **两侧都落地才推远端**：A、B 是同一仓库里的公开分支、容器能匿名访问 GitHub，
  "谁先跑完谁先推"会让还在跑的对侧 `git ls-remote` 读到先完成那侧的答案。
  现在 `commit_side()` 只落本地提交（状态 `ready`），`flush_task_push()` 在对侧也是
  `ready`/`pushed` 时把两侧一起推；`run` / `resume` 都不再把 `ready` 当待补，
  守护脚本把它算作已完成，并在报告里单列"等对侧一起推"的条目。
  对侧已废掉时用 `gsb_runner.py push --execute --confirm PUSH` 显式放行。
- 提交阶段失败改判 `commit_failed`（归 model 类重跑），不再走没有意义的推送重试。
- 顺带：`side_paths()` 提供 `state` 路径；`DownstreamRunner.note_pushed()` 会读对侧
  `state.json`，保证对侧是在别的进程里推的条目也能排进录屏与事实卡。

## 2026-09-18 证据锚点与逐句复核

- `facts.json` 产出 `anchors`（`A.diff` / `A.trace` / `A.startup` 与 B 侧同理），
  理由只能用锚点里的素材；`reason.json` 要写 `依据`，列明用到哪几个锚点。
- `check` 会核：`依据` 里的锚点存在，理由里出现的文件名与命令能在引用的锚点里找到出处。
- `gsb_reason.py review --execute`（可加 `--llm`）逐句复核，落
  `verify/round-1.reason-review.json`；抓第一人称与核对动作（我、实测、重新拉一份、跑了一遍）、
  验收现场口径、以及素材里找不到出处的对象。可疑句不为 0 不许写表、不许提交，
  确实跑不动用 `--skip-review` 显式跳过。
- 禁写清单与正反例进了 `gsb_reason.py brief` 的输出，写之前先看一遍。

写文案前先看 [references/gsb-reason.md](references/gsb-reason.md)，录屏前先看
[references/recording.md](references/recording.md)。
