# 跑题：状态机、并发与无效轮

## 容器

- 镜像：`adminfather/benzhi-claude-code2:20260919`（2026-09-19 官方更新版）。这是**多架构**
  镜像，Intel 与 Apple 芯片用同一个镜像名、同一组命令，Docker 自己挑 `linux/amd64` 或
  `linux/arm64`；网关（`https://llm2.jzxhnh.com`）与 Git 都装在镜像里，宿主机不需要装
  Claude Code 或 Git，也没有启动脚本要下。新跑模型两侧都用 `auto_model/urm`（2026-09-30
  起 `ark/urm-03` 暂不可用，B 侧改回同一模型）。
- 官方镜像自带的 `entrypoint.sh` 要求"一次任务一个全新容器"（会话标记 + 空轨迹目录）。
  本 skill 也遵守这个边界：每次 attempt 在铺工作区前调用 `docker rm -f` 删除同侧旧容器，
  铺完工作区再新建容器；启动时用 `--entrypoint bash` 覆盖镜像 entrypoint，flags 与官方
  逐字一致（`C.CLAUDE_FLAGS` / `C.PRINT_FLAGS`）。这样模型留下的后台服务、端口监听
  与进程内存都不可能跨 attempt 存在。
- 容器名 `<任务目录名>-A` / `<任务目录名>-B`，宿主 `workspaceA|B` 挂到容器 `/workspace`。
- 同名容器不论镜像是否相同都先删掉再建，不能从容器层穿过 attempt。仅杀 `claude`
  不够：模型用 Bash 启动的 `node`、`npm`、`vite`、`esbuild` 会挂到 PID 1 下继续活着，
  工作区重置后仍持有上一轮内存代码并监听端口，下一轮可通过 `EADDRINUSE` 或请求响应
  探测到旧实现。2026-09-25 实测已出现一次：B 上轮失败后留下 `node server.js`，下一轮
  把它当成参考实现，最终命中 T2 memory 作弊。
- 新建容器后仍调 `clear_container_run_artifacts()` 清 `/home/node/.claude/projects`、
  `shell-snapshots`、`todos` 与 `/tmp`；这从主隔离机制降为验证和双保险，防止外部脚本
  在 `run_attempt` 之外提前复用容器。
- 启动方式与旧项目一致：`docker run -d --init --cap-drop ALL --security-opt no-new-privileges
  --env-file <key> --mount type=bind,src=<workspace>,dst=/workspace --entrypoint bash <image> -lc <keepalive>`。
- 跑题用 `docker exec -i -w /workspace -e HOME=/home/node <容器> claude <flags> -p < prompt`
  把流式输出写到 `runs/<侧>/round-1.stream.jsonl`，退出码写 `round-1.exitcode`。
- 网关 key 复用 `~/.codex/coding-agent-satisfaction/docker.env`。key 只进 `--env-file`，任何输出都不打印。
- 只跑首轮：`claude -p` 一次调用就是一轮，不要追加第二次输入，不要 `--resume`。

## seed：铺工作区

跑之前每个任务都要铺一次，两侧独立：

1. `rsync -a --exclude .DS_Store <origin>/ <workspace>/`，把 `.git` 一起带过去。
2. 校验 `git -C workspace rev-parse HEAD` 等于 `base_commit`。
3. 校验 `git -C workspace status --porcelain` 为空。
4. 校验 `git -C workspace remote get-url origin` 指向本任务的仓库。

任何一条不过就停在那一条，不要继续跑。

## 并发：令牌池

全局同时跑 claude 的容器默认从 5 起，一个任务的两侧各占一个令牌。
整机总额度 5；2026-09-30 起两侧都跑 auto_model/urm，不再按侧把额度拆开，
哪一侧有活就用整机额度，账号级上限统一收口。
其余环节按下面的上限并起来：

| 环节 | 占令牌 | 并行度 |
|---|---|---|
| seed（rsync + 校验） | 否 | 6 |
| 跑 claude | 是 | 整机默认/上限 5；不按侧拆额度；两侧同模型时限流也降整机 |
| 采集轨迹 + 校验 | 否 | 6 |
| 提交推送 + 回读 | 否 | 4 |
| 装依赖 + 构建 | 否 | 2 |
| 起服务 + 录屏 | 否 | 1（串行） |
| 写事实卡 / 文案 / 结果表 | 否 | 1 |

调度用滑动窗口：先起满 5 个令牌，谁先跑完释放令牌就补下一个，直到范围内全部起过。
**取队列不按数组次序、按"配对优先级"现算**（2026-10-02 起，见下面「配对推进」）：
同一条数据的 A/B 一起起跑，让两次跑的环境条件最接近，也让这条数据尽快凑齐两侧进下游。

调度粒度是"一轮"而不是"一侧"：每轮跑完就释放槽位、立刻补下一个，
失败的侧排到队尾再跑下一轮，不允许原地连打。一条卡住最多占一个槽位的一轮时长，
其余任务照常推进，不会出现"最后 35 分钟全批只剩一条在跑"的长尾。

### 配对推进：同一条数据的 A/B 一起跑（2026-10-02）

以前 `take_side()` 靠 `queue.rotate()` 找"下一个能起跑的项"，20:00 后的补平还会优先挑
某一侧——队列顺序被反复打乱，同一道题的两侧再也挨不到一起。现场 ft10054 实测：5 个在跑
的容器分属 5 道**不同**的题（`100547-feature-7` 的 B 已经第 2 轮，A 还是 `seeded`；
`100549` / `1005410` / `1005412` 都是 A 在跑、B 没起跑），0 对完整数据，流水线要等
所有题跑完才出第一条。

现在改成：队列只当"待跑集合"，每次起谁由 `unit_priority()` 按这个顺序算：

1. **配对优先**：某道题已经有一侧在跑或落地（`active_keys`）时，它的另一侧排在新题前面——
   先把这条数据凑齐；
2. **少重试优先**：`attempt` 小的先起，保留"失败侧排队尾、不许原地连打"的语义；
3. **编号升序**：同一档里编号小的先起；
4. A 在 B 前。

效果是"同时只推进两三道题、每道题的两侧一起落地"：第一条数据在 `max(A, B)` 的时间就
凑齐进录屏/事实卡/提交，而不是等整批。`take_side()` 现在只读不重排队列，`requeue()`
也不再靠数组次序决定先后。晚间避让（压一侧）之后的补平由第 1 条天然完成：被压下的 B
在解禁后是"只差一侧"的题，按编号最先被补上。

## 有效轮判定

一轮算有效要同时满足：

1. `round-1.exitcode` 存在且为 `0`；
2. 流式输出里有 result 事件（说明模型给出了回答）；
3. `git -C workspace status --porcelain` 非空，也就是真有代码变更。

判无效的两种情况分开处理：

- **网络与工程故障**（API 报错、连接失败、镜像或依赖服务不可用）：不算模型责任，重跑，
  证据归档到 `runs/<侧>/attempts/try-N/`。
- **模型跑通但零改动**：重置工作区后重跑，同一侧最多 3 次。
- **动手改代码之前先被环境挡住**：轨迹里在第一次 Edit/Write 之前反复撞到装依赖失败、
  找不到 pip 或 node、源不可达这类报错（`round-1.facts.json` 里 `env_noise.before_edit_count`
  到 3 次及以上），这一轮不算模型的差异，修好项目共用的运行环境再重跑，不要写成 GSB 理由。
  `gsb_reason.py check` 与 `gsb_result.py validate` 都会拦这种记录。

同一侧有效模型尝试上限 3。`throttle` / `infra` / `push` 重排不占这 3 次；
超过模型上限不要继续烧额度，把这一条标成异常报给用户，写清每轮尝试的退出码与改动状态。

## 一轮结束时必须停干净

`claude -p` 不会因为 `wait_side` 超时就自己退出。超时或中断后如果直接开下一轮，
容器里会同时跑两个 claude：它们改同一份工作区，旧进程还会往共享的
`runs/<侧>/round-1.exitcode` 写退出码，让新的一轮被误判成已经跑完
（实测出现过旧轮把新轮进程 kill 掉、退出码写成 143 的情况）。

所以每轮开跑前必须销毁整只旧容器并在工作区铺好之后重建：

1. 先归档上一轮 stream / exitcode / session 等原始证据；
2. `docker rm -f <容器>`，确认同名容器已经不存在；
3. 重新铺工作区并校验 HEAD 与基准提交；
4. `docker run` 新建一次性容器，再检查运行现场目录为空。

`claude` 的 TERM/KILL 只用于当前轮超时后的即时止血，不再是下一轮隔离手段。

`wait_side` 另外用启动时间戳挡一层：比本轮启动时间旧的 `round-1.exitcode` 一律不认。

## 失败归类的两个补丁（2026-09-21 实测）

**判完之后落盘的网关报错要能翻案**：本批 cc-01709 有 10 次尝试被判成
`model|stalled|exit=None`，可归档流尾部 40KB 里明明有 `"error_status":504`
（最后一次只在文件尾前 123 字节）——网关报错是在判完、掐掉残留进程之后才刷进流里的。
同类失败连撞两次就熔断这一侧（`MAX_SAME_FAILURE = 2`，日志里 4 次
「连续 2 次同类失败：model|stalled|exit=None」就是这么来的）。现在 `run_attempt`
在判成 model 且 verdict 是 stalled / timeout / gateway_degraded 时，杀完进程再等
`RECLASSIFY_SETTLE_SECONDS`（8 秒）重读一次流，出现网关现场就把归类改成
throttle / infra，并在 `attempts.jsonl` 里留 `reclassified` 说明。

**撞满一轮上限时给一次宽限**：本批 14 次 timeout 的平均耗时正好 3600 秒，全是
"还在干活被到点掐掉"，整侧重跑一次均值 25 分钟以上。现在到点那一刻如果这一侧
的空闲时间 ≤ `TIMEOUT_GRACE_IDLE`（180 秒，说明还在出进展），就再等
`TIMEOUT_GRACE_SECONDS`（15 分钟）；只宽限一次，超时判定仍然有界，
`attempts.jsonl` 里记 `timeout_grace`。

## 凭据失效直接停

流式输出里连续出现 `api_retry` 且 `error_status` 是 401 / `authentication_failed`，
或者直接打网关拿到 401，说明 `docker.env` 里的 key 在服务端已经不存在，
不是模型的锅也不是能靠重跑绕开的问题。这时停下来报用户换 key，
不要继续重跑把模型尝试机会耗光。

`run` / `pipeline` 现在起容器之前会先用 key 打一次 1 token 的探活（`--skip-preflight` 可跳过）：

- 401 / 403：key 失效，直接停；
- 超时、TLS 被重置、连接失败：网关这会儿不可达，也直接停；
- 200：放行。

**暂停期间的探活不是这一套**（2026-09-21）：那时改用一次几十 token 的真实生成
（`PROBE_TOKENS`，默认 48），而且要求**连续通过 `INFRA_PROBE_OK_STREAK` 次**才放行。
原因是实测教训——账号 TPM 打满时，1 token 探针照样返回 200，而真实请求持续 504；
13 次暂停里有 11 次只探一次就宣告"网关已恢复"，暂停实际只花了几秒，等于没暂停，
满并发直接送回去接着撞。

换 key 之后要记得把旧容器删掉再跑（`cleanup --execute --confirm CLEANUP`）：
`--env-file` 只在 `docker run` 建容器时读一次，`docker start` 不会把新 key 注入进去。

## 判活与预算：别用一个 90 分钟的大超时兜底

2026-09-17 实测：同题两侧同时起跑，A 侧 23 分钟跑完并推送，B 侧第 1 轮烧满 90 分钟还没结束
（流式输出里 43 次 `api_retry`、其中 33 次 504，退避累计 166 秒，另外还有 4.2 万条 thinking
事件）。之后才轮到超时判定，白白占了一台机器一个半小时。现在的口径是三条一起管：

| 参数 | 默认 | 含义 |
|---|---|---|
| `--timeout` | 60 分钟 | 每侧每轮的硬上限，到点就停 |
| `--retry-timeout` | 60 分钟 | 重试轮同样额度：第几轮不说明还剩多少活 |
| `--stall-minutes` | 8 分钟 | 这么久没有任何 `assistant` / `tool_use` / `thinking_tokens` / `result` 事件就判卡住 |
| `--retry-budget` | 15 次 | **距上次落地动作之后连续**这么多次 `api_retry` 才判网关这会儿不可用 |
| `--side-budget-minutes` | 75 分钟 | 单侧累计墙钟预算，含重试；用尽转 `deferred` |
| `--batch-budget-minutes` | 420 分钟 | 整批墙钟预算；到点不再开新轮，只收尾已完成的 |

超时额度为什么给到 60 / 60（2026-09-19 用 cc-02051 的 51 次成功轮复算）：

- 成功轮时长中位 33.7 分钟，**超过 25 分钟的占 41/51（80%）**——旧口径"重试轮只给
  25 分钟"等于让绝大多数重试注定再失败一次，而重跑一轮的中位成本是 34 分钟，
  比多占 15 分钟槽位贵；
- 超过 45 分钟的占 15/51（29%），所以第 1 轮的 45 分钟同样偏紧；
- 真正防"卡住占位"的是两条 stall 判据（8 分钟没事件 / 16 分钟只有 thinking），
  硬超时只兜底"一直在动但永远做不完"的病态轮，不该按轮次打折。

`--retry-budget` 看的是**连续重试**，不是整轮累计。2026-09-19 实测：一个跑了 60~90 分钟、
做了一两百次工具调用的轮次，累计重试到 15 次几乎必然发生；按累计判会把这些有进展的轮
直接杀掉重跑，那一晚光这一条就烧掉几十个容器小时。只要模型还在出
`assistant` / `tool_use` / `result`，连续计数就清零，不会被误杀。

三种判定都算这一轮失败、走重排（网络类失败不算模型责任），日志里会打成
`stalled` / `gateway_degraded` / `timeout`，并把耗时、工具调用次数、重试次数、空闲秒数
一起记进 `runs/<侧>/attempts.jsonl` 与 `state.json`，方便事后看这一轮到底卡在哪。

限流类 `gateway_degraded` 不再按失败轮处理。调度器保留当前 Claude 进程，按
`GATEWAY_WAIT_POLL_SECONDS` 做真实生成探活；连续两次通过后继续观察原进程，最长等待
单次 `GATEWAY_WAIT_MAX_SECONDS`（30 分钟），单次尝试累计等待上限
`GATEWAY_WAIT_TOTAL_MAX_SECONDS`（45 分钟）。这段时间不销毁容器、不重铺工作区、
不从头跑模型，且从单侧模型执行预算中扣除。
只有没有任何重试/限流信号，并持续 `--stall-minutes` 没有事件时，才判真实 stalled。
2026-09-30 把这条保护做实了：保护窗从 180 秒抬到 `GATEWAY_SIGNAL_GRACE_SECONDS`
（900 秒），并按「最近一次重试间隔 × 3」跟着网关退避节奏放宽（封顶
`GATEWAY_SIGNAL_GRACE_MAX_SECONDS`，1 小时）。依据是 wx10005 的实测：15 轮被判卡住
掐掉的侧**全部**处于网关重试中（retries 4~27），被杀那一刻 `last_retry_age` 恰好是
180.1 / 180.2 秒——固定窗比重试间隔短一点点；13 个被掐的侧里有 7 个下次重跑就成功，
每次白扔 17~39 分钟。按新规则回放这 15 轮，15/15 都不再被掐。被保护时
`wait_side` 每 5 分钟打一条「已超卡住阈值…继续等它自己恢复」，方便事后核对。

有效模型尝试上限是 3 次。`throttle`、`infra` 与 `push` 重排不消耗这 3 次，
避免网关抖动把可靠任务误判成模型失败。

还有一种卡住是 `stalled` + `stall_reason=thinking_only`：thinking 事件一直在刷，
但 2 倍 stall 阈值（默认 16 分钟）内没有一次 `assistant` / `tool_use` / `result` 落地动作。
2026-09-17 那轮出现过 4.2 万条 thinking 事件磨掉一小时的情况，光看"有没有事件"是看不出来的。

单侧最坏墙钟 = 75 分钟预算封顶，而不是 5 轮 × 60 分钟。网关连续重试时进入
`gateway_wait`，保留当前 Claude 进程与容器，不再把进程杀掉后从头跑。

`attempt` 只管"这是第几次尝试"（写进 `attempts.jsonl`、决定要不要清理归档），
不再决定预算额度：2026-09-19 之前 infra / throttle 重排队沿用旧轮次号，152 次跑里
149 次都按"第 1 轮"处理，失败轮的 stream 被下一轮直接覆盖，取证丢了一大半。
现在只要桌上有上一轮的 stream / 退出码 / 会话号，就先 `settle` 再 `archive`，
与轮次号无关；重排队一律 `attempt + 1`。

## 失败分三类：别拿模型的命赔基础设施

一轮结束先算指纹（verdict + 退出码 + 错误尾部关键字 + 有没有工具调用），再决定怎么办：

| 类型 | 判据 | 处理 |
|---|---|---|
| 限流 / 网关压力 | 429 / `max_parallel_requests` / `RateLimitError` / TPM 打满，**以及网关自己吐的 5xx**（`"error_status":5xx`、502 / 503 / 504） | 不是网关挂了：**整机并发降一档**，但同一波抖动 120 秒内只扣一档，5xx / unknown 最多降到 2（见下面「降档也要有刹车」）；这一侧按档位放大抖动退避后重排。不停批、不算模型失败次数 |
| 基础设施 | TLS / SSL_ERROR / 401 / 403 / 网关不可达 / 镜像拉不到 / 全程没有工具调用且重试刷满 | 不算模型失败次数：同样先降一档并发，这一侧按原轮次重排队；暂停开新轮、每 45 秒探活一次，**连续 2 次真实生成探活通过**才算恢复，按当前档位继续排队（不再顺手降一档，往上走交给健康探针与冲顶试探）；**最多冻 10 分钟**，到点直接继续排队（不再把剩下的侧一次性 `deferred`） |
| 推送 | `push_failed`（预检、推送、回读失败） | 只重推，不重跑模型；**回读失败（推送已发出但读不到）不计失败次数**，只复核一次；连续 4 次真失败才转 `deferred` 等 `resume` |
| 模型 | `timeout` / `stalled` / `no_changes` / 非基础设施的 `environment_failed` | 排到队尾重试；同类指纹连续 2 次就熔断这一侧转 `deferred` |

5xx 归到限流这一边是 2026-09-21 的实测结论：cc-01709 一轮里 297 次 504 / 276 次 429，
其中"只有 5xx、没有 429"的 24 次失败（累计 14.1 小时，占全部尝试耗时的 40%）原来走
基础设施分支——只暂停 + 探活、全程不降并发，探针一过就满速重排，于是接着撞。
根因是共享账号 TPM 打满：短探针 200、长请求 504，同一个原因的两副面孔。

这样做的理由是 2026-09-17 的真实教训：当天网关 TLS 全断，几个侧各自连续空转多次
`environment_failed`，每次约 4 分钟，全是空转；另一侧推送被 SSL 打断，
旧实现会把 54 分钟的模型轮整轮作废重跑，实际只差一次 `git push`。

## 心跳与实时进度

调度器每 30 秒把在跑状态写进 `runs/heartbeat.json`：
在跑的侧、第几轮、已跑秒数、空闲秒数、工具调用数、重试数、队列长度、是否暂停、已 defer 的侧、
整批 deadline，以及网关并发的当前档位（`gateway`）。
当前并发档位同时落在 `runs/gateway-pressure.json`，换进程也不会把并发重新拉满。看进度用：

```bash
python3 scripts/gsb_runner.py status --parent "$PARENT" --watch
```

一行一个侧，卡住的侧会露出很大的空闲秒数，不用去 tail 日志猜。

## 批量守护：一轮一轮推到全部交付

不要自己写外壳脚本去循环调 `pipeline`——2026-09-19 那批就是这么把墙钟拉长的：
手写的 supervisor 用 `--timeout 7200 --stall-minutes 30 --batch-budget-minutes 1080`
覆盖了默认预算。skill 自带守护脚本，按默认预算推：

```bash
python3 scripts/gsb_supervise.py --parent "$PARENT" --range 1-26 \
  --parallel 5 --execute --confirm SUPERVISE
# 后台跑：加 --detach，日志落在 <父目录>/runs/gsb-supervise.log
```

每一轮：还有没推送的侧就起一轮 `pipeline`（默认预算），跑完补缺的录屏，再重跑事实卡；
待交付数连续 `--max-stall-rounds`（默认 2）轮没有减少就停下来报用户，不空转。
守护进程本身有单实例锁（`runs/supervise.lock`），录屏也有（`runs/recorder.lock`）：
两个 recorder 抢同一个屏幕只会两边都变慢。

同一把 key 同一时间只跑一个批次。网关的并发额度按 key 在多个批次/项目之间共享，
默认按 5 路跑，`--auto-parallel` 开启后最高仍然是 5。2026-09-29 分模型实测时，
网关返回的账号级硬上限是 `max_parallel_requests=6`；保留 1 路给生产侧内部请求和
抖动余量，整机按 5 收口。

分侧额度原来是按模型差异定的：2026-09-29 分模型压测时 `auto_model/urm` 在高并发下
更容易先出 TPM/504，`ark/urm-03` 更稳，当时定的是 A 最多 2、B 最多 3。2026-09-30 起
`ark/urm-03` 暂不可用、B 侧也改用 `auto_model/urm`，两侧同一个模型，按侧拆额度就不
成立了（那样只会让一侧空着、另一侧排长队）。所以分侧上限直接放到整机上限：任一侧都
可以用满整机 5 路，真正并发由整机 5 与账号级 `max_parallel_requests` 管。
**两侧同一个模型时，模型组限流（TPM / rate limit）和账号级限流一样按整机降档**，
不再只压撞上的那一侧：2026-09-30 实测按侧降档把 B 压到 1 路、A 还有 4 路，B 几十条
一直排不上（`SIDES_SHARE_MODEL` 就是为这件事加的闸）。只有两侧真用不同模型时，
才保留「模型额度只降对应侧」。

**降档之后怎么爬回来（2026-09-30 二次调整）**：升档不再要求「连续 6 个侧成功」，也不再
只靠「侧跑完」这一个证据。一个侧要 20–60 分钟，实测 wx10005 在 18:06 从断连恢复到
base=1 之后，一直等到 19:32 才有第二个侧跑完凑够升档条件——中间 86 分钟只用 1 路在跑，
20:47 一次 5xx 又把刚升上去的 2 打回 1。现在恢复有三条通道：

- **侧成功**：稳定窗口里攒够 `AUTO_RAMP_SUCCESSES`（1）个成功的侧；
- **健康探针**：降档期每 `HEALTH_PROBE_SECONDS`（5 分钟）发一次真实生成（几十 token，
  不占模型槽位、不算模型失败），连续 `HEALTH_PROBE_OK_STREAK`（3）次通过就 +1 档；
  探针失败只清连续计数，**不降档**；
- **冲顶试探**：降档满 `SPIKE_INTERVAL_SECONDS`（20 分钟）直接把档位送回满速，跑
  `SPIKE_WATCH_SECONDS`（5 分钟）观察窗，用真实流量判断满档能不能站住。窗内撞限流就
  退回试探前的档位（这一刀只记 `spike_failures`，不叠加进生产降档），下次试探退避到
  `SPIKE_FAIL_BACKOFF_SECONDS`（40 分钟）之后；窗内干净就保留满档。

前两条都要求距上次「并发类限流」（`max_parallel_requests` / rate limit / TPM）至少安静
`AUTO_RAMP_STABLE_SECONDS`（300 秒）、距上次升档也满 `AUTO_RAMP_COOLDOWN_SECONDS`
（300 秒）。每次 +1 档；只有冲顶试探会一步回到满档。关键区别是
**网关自己吐的 5xx 照旧立刻降一档，但不清稳定窗口与成功计数**；只有并发类限流才清零。

**降档也要有刹车（同一次调整）**：只用「撞一次降一档」会把一次网关抖动放大成谷底——

- **去重窗** `DOWNGRADE_DEDUP_SECONDS`（120 秒）：同一波抖动里第一次扣一档，之后的
  throttle 只记 `downgrades_skipped`，不再继续扣；
- **软下限** `AUTO_SOFT_FLOOR`（**3**，2026-09-30 从 2 抬高）：5xx / unknown / infra
  这些证明不了"是我们并发打高了"的证据最多降到 3；只有 `max_parallel_requests` /
  rate limit / TPM / 探针直接报限流这类并发证据才允许降到 1。依据：wx10005 同组数据里
  并发 3 / 4 / 5 的成功率是 57% / 53% / 55%，每小时重试 17.6 / 17.0 / 21.5——降并发
  既没提高成功率、也没减轻网关压力，只是少跑一路，所以四档里的 1、2 两档基本不用；
- 另外，成功轮次里 94%（29/31）都曾撞过 429/5xx 又跑完，中位重试 7 次、最多 50 次：
  网关抖动是常态，靠 CLI 自己重试恢复比降并发更划算；
- 网关从断连恢复后不再"顺手再降一档"（旧 `resume_soft` 行为）。

档位、探针连续次数与冲顶试探的状态都写进 `runs/gateway-pressure.json`，
`status --watch` 一行里能看到当前档位、去重挡下几次、下次冲顶时间与探针连续通过次数。

**额度状态是整机共享的**（2026-09-21）：并发档位与整机槽位都落在
`~/.codex/cc-gsb-create/runtime/`（按网关 + key 文件命名，`CC_GSB_RUNTIME_HOME` 可改），
项目目录下仍然镜像一份 `runs/gateway-pressure.json` 供 `status` 查看。
`base_parallel` 是整机基准，由 `--machine-parallel`（或批次自己的 `--parallel`）决定，
项目自己传的 `--parallel` 只是自己那道上限——一个项目降档，另一个项目立刻看到；
所有进程还要在共享目录里抢整机槽位，谁占满了就别想再超。

整机基准单独存在 `machine-parallel.json` 里，**优先于档位快照里的 `base_parallel`**：
快照是"现在压到几档"的瞬时状态、每个进程都会重写，政策是"这台机器一共许跑几路"。
不分开存的话，一个持有旧内存值的进程下一次降档就会把调小的整机基准写回去
（2026-09-21 实测踩到）。

**实测容量**（2026-09-29 分模型与交叉压测，流式真实生成；测时生产侧另有 1 路 A）：

| 组合 | 结果 | 结论 |
|---|---|---|
| A1 | 1/1 | A 单路可用 |
| A2 | 2/2，但前序复测曾出现 TPM/504 | A 的稳定上限按 2，异常时降到 1 |
| B3 | 多轮 3/3 | B 至少 3 路稳定 |
| B4 | 4/4（单轮） | B 仍有余量，但生产按 3 收口 |
| A2+B2，叠加生产 1 路 = 5 | 连续两轮全过 | 整机按 5 可用 |
| A2+B3，或 A1+B4，叠加生产 1 路 = 6 | 各出现 1 个 429 | 账号级 `max_parallel_requests=6`，不要顶满 |

上面 B 侧的几行是 2026-09-29 用 `ark/urm-03` 测的；2026-09-30 起 B 侧也改用
`auto_model/urm`，两侧同模型后的稳定并发应重新压测再调整机档位。分侧不再限额，
所以这几行只用来定整机 5 这个基准。

结论：**整机默认并发 5，不按侧拆额度（哪侧有活就用整机额度）；两侧同模型时限流一律
降整机，稳定后整机恢复；只有两侧用不同模型才分侧降档。**
要固定并发用 `--no-auto-parallel`；多项目共享时 `--parallel-ceiling` 会限制到
本项目拿到的份额，避免一个项目探满整机额度。`machine-parallel.json` 里的整机政策
始终是硬上限：政策若低于 5，本批次就从政策值起跑，auto 也不会再升过政策。

调度按「配对优先 + 编号升序」开展（见上面「配对推进」），不再按任务类型把长任务提前，
也不再让某一侧单独插队。A、B 仍绑定在同一条任务生命周期里，同一条数据的两次跑尽量同时
在跑、同时落地。录屏使用 A / B 两条侧队列并行，同一侧串行；这样不会为了缩短录屏尾部
而让两个 worker 抢同一端口。

每次起容器时同时覆盖 `ANTHROPIC_MODEL`、三个默认别名和
`CLAUDE_CODE_SUBAGENT_MODEL`，避免某一侧主请求用了指定模型、Claude Code 内部子任务
又掉回旧模型。容器启动后回读 `ANTHROPIC_MODEL`，收轨迹后再按轨迹里的 `model` 值复核；
不一致按这一侧失败处理。`runs/<side>/state.json` 保存实际值，结果表与平台提交只认这个值，
历史记录缺字段时按当时的 `auto_model/urm` 回退。

另外两点：**非流式长生成必在 5 秒被切断**，任何探针都得走流式；
降档梯子是事后兜底（要等一整侧被判死才动，而且 5 秒掐断这类失败在分类里归 infra，
不走"撞限流立刻降档"那条快路），所以它能防止一直硬撞，但不能替代把默认并发定小。
按项目各存一份档位的旧口径已经废掉：实测 cc-01685 记了 18 次限流、cc-01709 记了 11 次，
两个文件互不知情，各自都能爬回满速，最后把共享账号的 TPM 打满。

## 重置工作区

重跑之前必须重置，否则上一次尝试的残留会被算进这一轮：

1. `git -C workspace reset --hard <base_commit>`；
2. `git -C workspace clean -fdx`；
3. 再校验 HEAD 与 `base_commit` 一致、工作区干净、远端地址没变。

## 收轨迹

`gsb_runner.py collect` 负责：

1. 从容器 `/home/node/.claude/projects/-workspace` 把该会话的 jsonl `docker cp` 出来，
   落到 `traces/<侧>/round-1.jsonl`；
2. 从流式输出里取 SessionID，写 `runs/<侧>/session_id`；
3. 校验轨迹里的逐字提示词与工作簿同一行一致；
4. 记下这一侧的 harness 指纹（镜像 tag / 镜像 ID / 仓库摘要 + 容器里 `claude --version`），
   两侧的指纹必须同版：`gsb_result.py validate` 拿两边 `runs/<侧>/state.json` 的
   `harness` 字段比对，镜像、摘要或 claude 版本任一对不上就拦下这条记录；
   两边 SessionID 必须不同（同样在 validate 里核）；
5. 跑完就接着收轨迹、提交到本地（状态 `ready`）；推送要等对侧也落地，两侧一起推
   （见 artifact-and-push 的顺序一节）。

对不上就停，不要按文件名猜，也不要把上一轮的轨迹当成这一轮的证据。

## 断点续跑

每个阶段把状态写进 `runs/<侧>/state.json`：`seeded`（已铺工作区）、`running`（容器在跑）、
`collected`（轨迹已收）、`ready`（本地已提交，等对侧一起推）、`pushed`（已推送）、
`no_changes`（零改动，待重跑）、
`deferred`（预算用尽或熔断，待补）、`failed`（超限失败）。

`ready` 只表示"这一侧的活干完了、提交落在本地"，不代表已经推到远端：真正的推送要等
对侧也落地（原因见 [artifact-and-push.md](artifact-and-push.md) 的顺序一节）。所以
`run` / `resume` 都不会把它当待补的侧重跑，守护脚本算待交付数时也把它当已完成。

`run` / `pipeline` 会跳过状态是 `pushed` 或 `ready` 的两侧；要重来就显式加 `--rerun`，
它先把旧证据归档到 `attempts/`，再重新铺工作区。

`state.json` 只存当前真相，历史全在 `runs/<侧>/attempts.jsonl`：每轮一行，
含轮次、模式（run / push）、verdict、耗时、错误指纹、归档目录。复盘时看它，不要看 state。

补跑被 deferred 或失败的侧：

```bash
python3 scripts/gsb_runner.py resume --parent "$PARENT" --range 1-21 \
  --parallel 5 --detach --execute --confirm RUN
```

`resume` 只挑状态不是 `pushed` 的侧，先打印要补哪些，再走同一套滚动调度；
已经交付的侧不会再动。批次到点或等网关超时被 defer 的侧，第二天直接跑 `resume` 就行。

### 协作式排空：让在跑的侧跑完再换口径

改了口径（模型、并发、调度逻辑）又不想杀掉正在跑的侧时，放一个哨兵文件：

```bash
touch "$PARENT/runs/runner.drain"
```

调度器在每一轮开工前检查它：一旦发现就**不再起新的模型轮**，把还没起的侧标成
`deferred`（下一轮 `resume` 会捡回来），正在跑的侧照常跑完，该走的录屏、验收与事实卡
也照常走完，然后这一轮自然退出。哨兵是一次性的，被读到就删掉，不会卡住下一轮。
下一轮生产（flow 的下一次生产轮，或手动 `resume`）自然用新代码、新口径。
判断排空是否已经生效：日志里出现 `[drain] 收到 runner.drain：不再起新轮，等 N 个
在跑的侧落地后退出`，之后不再有新容器起跑。

### 晚间收尾避让：别让一对落在提交截止前收尾

平台按**轨迹封口时间**卡提交时效（规则 G15）：产出时间 = A / B 两侧轨迹里最后一个带
timestamp 的执行时间取较晚的那个；产出在 20:00 之前当天 20:00 前必须提交，20:00 及
以后顺延次日 14:00，超时直接废弃、不可返修。两侧都赶在 20:00 前收尾的记录只剩十几分钟
到一小时去跑完录屏、事实卡、写稿、落表、建单，手写稿根本来不及。

但只要**一侧**跨过 20:00，整条就落到次日 14:00。所以调度器默认开着避让闸门
（`--evening-guard`）：预计会落在危险收尾窗口 `[截止 - --evening-margin-minutes(75),
截止)` 里的侧，压到截止之后再起——**只压这一对里较晚起跑的那一侧**，对侧照跑，产能不掉。
两侧都还没起跑时放 `--evening-hold-side`（默认 B）走另一条先跑；只剩一侧没起跑时压的
就是它。单侧时长按 `--evening-estimate-minutes`（默认 30，实测中位 29 分钟）估。

```bash
# 默认就是开的，什么都不用加；下面两条只是示例
python3 scripts/gsb_runner.py pipeline --parent "$PARENT" --range 1-35 \
  --parallel 5 --evening-cutoff 20:00 --evening-margin-minutes 75 \
  --detach --execute --confirm PIPELINE
python3 scripts/gsb_runner.py pipeline --parent "$PARENT" --no-evening-guard \
  --detach --execute --confirm PIPELINE     # 宁可跑完当场赶提交
```

被压住的侧会打 `[evening] <侧> 压到 <时刻> 之后再起…`，过线起跑时打
`[evening] <侧> 过了 20:00，按次日 14:00 的截止起跑`，同时写进
`runs/heartbeat.json` 的 `evening_hold`，`gsb_runner.py status` 也能看到队列里谁被压着。
整队都被压住时（可能压一两个小时）调度器按队里最早的可起跑时间睡，不再 0.2 秒空转。

### 过截止后补平：先把压下来的那一侧补上来

避让的代价是那一侧会落在后面：A 一个个落地、B 还压在队列里。过了截止（默认 20:00）
调度器会自动补上（`--evening-catchup` 默认开），补的机制就是上面「配对推进」的第 1 条：
被压下的那一侧解禁后属于"只差一侧"的题，优先级最高，按编号最先被补：

- 记本批每一侧的"已落地"数（批次开始时状态已经是 `pushed` / `ready` 的算落地，本轮跑完的
  也算），再叠上正在跑的侧，得到"已落地 + 在跑"；
- 这个计数只用来**播报**哪一侧落后（日志与心跳 `catch_up`），不再拿它去插队抢某侧——
  抢某一侧正是打乱配对、把整批拖成长尾的原因；
- 真正起谁由配对优先级决定：**A 收一个就补一个落下的 B**（同一道题的另一侧），已经跑上的
  A 不动，让它正常跑完；两侧持平就按编号成对往下推。

日志里会打 `[catchup] 过 20:00 后 B 侧落后（已落地+在跑 A=… B=…）：按配对优先级先把只差
一侧的题凑齐`，心跳 `catch_up` 字段就是此刻落后的侧（空串=持平）。要关掉播报加
`--no-evening-catchup`（配对行为不受影响）。

## 下游滚动执行

`pipeline` 不只跑题：两侧都推送成功后，这一条会立刻进下游队列（单独线程、串行），
依次做录屏 → 生成事实卡 → 写进 `runs/reason-todo.json` 待写清单。
所以批次还在跑的时候，先跑完的条目已经在录屏和取证了，不会等到最后一条才开工。

文案（`verify/round-1.reason.json`）仍然由模型/人来写，`reason-todo.json` 现在分三类：
`missing` 还没写、`stale` 事实卡缺或过期、`blocked` 写了但被闸门拦下；
`status --watch` 会把它一起打出来，也可以单独跑
`python3 scripts/gsb_reason.py todo --parent <父目录> --execute`。

runner 每次 `--execute` 都会在日志开头打一行脚本指纹（`scripts/*.py` 的哈希），
`heartbeat.json` 与批次结果里也带一份。改了 skill 之后在跑的批次不会和改完之后的记录
混在一起分不清。

事实卡带一枚 `evidence_fingerprint`：两侧轨迹、产物 commit、启动复核结果、录屏分段
任何一处变了，指纹就变。所以重录、补录或重跑之后必须先重跑
`gsb_facts.py --execute` 再写/改文案，否则 `gsb_reason.py check` 和
`gsb_result.py validate` 会直接报「事实卡已过期」。这条是为了挡住
「理由按旧证据写、录屏与启动结果是后来重做的」这类互相矛盾的数据。
