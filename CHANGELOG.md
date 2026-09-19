# 变更记录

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
