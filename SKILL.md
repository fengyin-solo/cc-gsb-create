---
name: cc-gsb-create
description: "CC 用户反馈 Pair-wise GSB 数据生产流水线：对父目录下每个任务目录，用 originA/workspaceA 与 originB/workspaceB 各起一个独立容器、用同一提示词只跑首轮，每轮起跑前强制销毁并重建容器，两侧都跑完以后再把 A/B 产物一起提交推送到固定分支并校验产物快照的父提交，录制 720p 90 秒以内的启动与功能演示，再从过程与产物两方面对比写成 GSB 结论与理由，写入父目录的本地 Excel。默认先把整批跑完、人工验收并落本地结果表，用户明确要求后再提交平台；另有一个显式开启的可选模式，在生产过程中滚动验收，每条数据验收无误就立即提交平台（平台会拒收产出很久才提交的数据）。无代码变更的轮次重跑，代码理解类任务跳过，不做模型修复轮；也支持在项目父级目录下把多个项目（例如 cc-01642 与 cc-02051）排队挨着跑完。用于 GSB 标注项目的数据生产，不用于旧的五维满意度标注或通用代码评审。"
---

# CC GSB Pair-wise 数据生产

一条数据 = 一道题跑两次。A、B 用同一个提示词、同一个 Harness 与版本、同一台机器，
但新跑模型两侧固定用 `auto_model/urm`（2026-09-30 起 `ark/urm-03` 暂不可用，B 侧随之
改回同一模型）。两个会话都只跑首轮，
不做任何追加交互，也不存在修复轮。两侧都跑完以后，把两次产物一起
提交推送到 A、B 两条固定分支（单侧先落地只算 `ready`，见下），各录一段 720p 90 秒以内的运行录屏，
再从过程与产物两方面判断哪一次更好，
写成 GSB 结论与理由，最后落进父目录的本地结果表。

出题、建仓库、建 A/B 分支、生成提示词由 `$gsb-prompt-create` 完成，本 skill 从跑开始。

## 运行模式

默认流程保持不变：

1. 用 `gsb_runner.py pipeline` / `gsb_supervise.py` 或 `gsb_batch.py` 把题目跑到
   A/B 推送、录屏、验收、事实卡和本地结果表完成；
2. 人工检查理由、完整性与结果表；
3. 用户明确说「请帮我批量提交数据」后，再运行 `gsb_submit.py` 提交平台。

为了减少生产结束后的等待，默认也可以使用
`gsb_flow.py run`（不加 `--auto-submit`）做**本地滚动验收**：生产继续跑，已经出事实卡
的记录同步做理由复核、完整性复核和结果落表；平台仍不会写。多项目对应
`gsb_batch.py run --rolling-local`。**网关那侧模型只用于跑 A/B 提示词**：滚动模式不会
再借那把 key 生成理由或完整性草稿，事实卡做完就报 `blocked_author`，等作者（跑 skill
的模型）手写 `round-1.reason.json` 与 `round-1.integrity.json`，再由流程跑规则档复核。
`--parallel` 只表示 Claude 跑题侧的并发，写稿与复核都不占这个额度。

只有用户明确要「一边开展任务，一边质检，一边提交平台」时，才使用可选的滚动模式：
`gsb_flow.py run --auto-submit`，多项目则用
`gsb_batch.py run --auto-submit`。`--auto-submit` 不是默认值，不加时不会写平台。
这个模式下的提交口径是**即时提交**（2026-09-30 起）：一条数据验收无误就立刻建单，
不再攒窗口、不等前一批质检出结论——平台会拒收产出很久还没提交的数据。旧口径的
账号级窗口 + 探路批次仍在，用 `--submit-policy windowed` 显式开。

**长跑一律按「交付完才收工」来跑**（2026-10-02 起）：flow 不再因为"连续几轮没进展"退出，
只剩作者手写的活时它保持在线等（`runs/flow/waiting.json` 里写清等谁写哪几条）；**flow 起跑时
会自动挂一个常驻看门狗**（`--no-auto-watchdog` 可关），所以不需要你记着去挂，也不要用一个
十几个小时的对话轮次当唯一监督者——那种 turn 一旦被流式超时（`idle timeout waiting for SSE`）
掐断，整批就没人管了（凌晨那次空转 4.5 小时）。用法见下面「不断线：整批交付完之前不许收工」。
`gsb_supervise.py` 的 `--max-stall-rounds` 仍然保留，那是本地守护自己的口径；flow 这一路
已经不看它了。

## 提交时效（平台 G15，2026-10-01 起）

平台按**轨迹封口时间**卡提交：一条数据的产出时间 = A / B 两侧轨迹里最后一个带
timestamp 的执行时间**取较晚的那个**（轨迹尾部 `last-prompt` / `ai-title` 这类没有
时间戳，不算），产出在 20:00 之前**当天 20:00 前必须提交**，产出在 20:00 及以后顺延到
**次日 14:00**；超时判词是「超出提交时间，拒收数据」，记录直接 `DISCARDED`、**不可
返修**。时限按**首次提交**时间判。这条公式拿平台 69 条 G15 判词逐条回测过，0 反例；
边界（正好 20:00:00）没有实测样本，按「20:00 及以后算次日」处理，实操留 15 分钟缓冲。

三条推论决定了怎么安排生产：

1. **截止由轨迹封口那一刻定死**，后面录屏、写稿、建单跑得再快也改不了；能动的只有
   「什么时候让轨迹封口」。
2. **危险窗口是 `[截止-75 分钟, 截止)`**：两侧都在这里收尾，只剩十几分钟到一小时要跑完
   录屏、事实卡、理由、完整性、落表、建单。实测链路本身只要 5~13 分钟，卡点是手写稿
   （一条 8~12 分钟），所以这个窗口里的记录基本救不回来。
3. **只要一侧跨过 20:00，整条就落到次日 14:00**（取较晚的那个）——这是"几分钟变十几
   小时"的开关，也是避让闸门的依据。

于是脚本按两条来兜：

- **跑题侧避让**（`gsb_runner.py`，`--evening-guard` 默认开）：要起跑的侧如果预计会落在
  危险收尾窗口里，就把它压到截止之后再起。**只压这一对里较晚起跑的那一侧**，对侧照跑，
  产能不掉；两侧都还没起跑时放 `--evening-hold-side`（默认 B）走另一条先跑，只剩一侧
  没起跑时压的就是它。可调 `--evening-cutoff`（20:00）、`--evening-margin-minutes`（75）、
  `--evening-estimate-minutes`（30，单侧实测中位 29 分钟）；`--no-evening-guard` 关掉，
  就是"宁可跑完当场赶提交"。被压住的侧会打 `[evening]` 日志并进心跳的 `evening_hold`。
- **过截止后补平**（`--evening-catchup` 默认开）：避让把一侧压到截止之后再起，这一侧就
  落在后面——A 一个个落地、B 还没起跑，一条完整数据都攒不出来。所以过了截止就反过来补：
  谁的侧数（**已落地 + 在跑**）少就优先起谁，**A 收一个就补一个落下的 B**，已经跑上的 A
  照常跑完；两侧持平就交回正常调度（日志打 `[catchup] … 恢复 A/B 同步推进`）。补平期间
  只挑落后那一侧，挑不到（它的侧都在跑或都还没到重排时间）就照旧按原顺序起，不空转槽位。
  `--no-evening-catchup` 关掉；心跳的 `catch_up` 字段能看到此刻优先补哪一侧。
- **提交侧按截止倒排**：`gsb_flow.py status` / `report` 直接给「当天截止 / 当天待提交 /
  临期 / 超时未提交 / 最近一条还剩多久」；提交队列**最早截止优先**（`submit-order.json`
  里也记了截止）；`gsb_submit.py preview` 每行带产出时间、提交截止、剩余与时效，
  `submit` 的探路那条也会是队列里最急的。**已超截止的记录默认拦下不提交**——提上去必废，
  还会进平台查重库连坐后面的重跑；真要提加 `--allow-late-submit`。
- **止损给临期让路**：`_qc_brake` 撞上「终态打回过半」时，如果这批里有离截止只剩
  `--qc-brake-holdoff-minutes`（默认 90）分钟的记录，就降级成预警、只放行临期那几条，
  其余照旧停手。截止窗口里「打回率高先别提」是错的：不提交是必废，提交还有机会。

还没建过单就超时的记录**不要提交**，直接按下面「重跑单侧解套」跑 `rescue`（它会自己
把结果表那行摘掉，再重跑单侧）；重跑一对的代价是 40~70 分钟网关时间，比把废数据送进
平台查重库便宜。**别只在表里把这类记录标成「废弃」**——那是终态标记，一标 flow 就把它
算成交付，不再有欠账；要重跑就走 `rescue`。夜间的常态节奏是：20:00 之后起的侧轨迹一定
在 20:00 后封口，整批落到次日 14:00 窗口，次日上午写稿提交即可。

### 平台上被判废弃的：终态，不换题、不重新出题、不重跑（2026-10-02 甲方口径）

**已经提交到平台、被平台判废弃的记录（`不可返修` / `DISCARDED` / `已废弃`，含规则 A
「题目与已有数据雷同」）到此为止**：结果表那行留着（`数据状态` 写「废弃」，`提交状态`
由 `sync-status` / `audit` 回写成「已提交 #id（已废弃）」），
**不换题、不重新出提示词、不重跑模型、不重录屏、不重写理由**。跑一遍既改不了平台那份
结论，还会把这条从「一条作废」拖成「反复生产」，白烧 40~70 分钟网关时间。

- **flow / 看门狗都把它算成已交付**：`derive_phase` 见 `数据状态=废弃` 或提交状态里带
  「已废弃 / 不可返修 / DISCARDED」就归 `abandoned`，`delivery_snapshot` 计入
  `delivered`（输出里另有一份 `discarded` 名单）。看门狗只在「还有未交付 + flow 不在跑」
  时动手，**不会因为一条被判废弃就重新出提示词再跑一遍**。
- **`rescue` 不碰它**：`gsb_flow.py rescue` 对平台上已经有单的编号、以及结果表里已标
  废弃的编号一律拦下，报「不需要解套」。
- **真要补这一条**：由用户明确决定——先把该行的 `提交状态` 清空（`drop` 只摘没建过单的
  行），再 `gsb_result.py drop` 摘掉它或在 Excel 里直接删掉那一行，然后按新题或重跑走；
  平台上那条已废弃的记录本身不会消失。skill 默认不做这件事。

`数据状态=废弃` 是终态标记，一标就不再算欠账。**想重跑的记录不要先标废弃**——直接跑
`rescue`（它自己会摘行），标完再想重跑就得先手工把行摘回来。

### 已经错过截止的：重跑单侧解套

截止只看"较晚那一侧"的收尾时间，所以**只重跑其中一侧**就能把这一条的产出时间挪到重跑
那一刻，自然落进下一个窗口（20:00 之后重跑 → 次日 14:00 截止）——不用整对重跑，也不用
换题、不用重新出题：

```bash
# 先看计划（默认 dry-run，不动任何东西）
python3 scripts/gsb_flow.py rescue --parent "$PARENT" --range 12

# 现在跑还会落在同一个当日窗口里时：先等过了 20:00 再起跑
python3 scripts/gsb_flow.py rescue --parent "$PARENT" --range 12 \
  --wait-until-cutoff --execute --confirm RESCUE
```

它按 `--side`（默认 `auto` = 后收尾的那一侧）**只重跑这一侧**：容器重建、工作区重铺、
这一侧的轨迹与产物快照整体换成新的一次，紧接着重录屏、重验收、重出事实卡。同时它会把
这一条的旧对比文案归档、把复核文件清掉、把结果表里那行摘掉，因为那行记的轨迹、快照和
两段描述都指向旧那一次：

- 旧 `round-1.reason.json` / `round-1.integrity.json` → `*.prev-<时间戳>`（作者照着改）；
- `round-1.reason-review.json` / `round-1.integrity-review.json` / `round-1.same-adversarial.json` 删掉；
- 结果表那一行用 `gsb_result.py drop --range N --execute --confirm DROP` 摘掉（含备份
  `runs/result-dropped-<时间戳>.json`），后面按新证据重新落表。

跑完它会报新的产出时间与截止，并列出下一步：按这一侧的新轨迹重写理由与这一侧的完整性
描述，然后让 flow 正常推进（`gsb_flow.py resume`，或者等正在跑的 flow 下一轮）——复核、
落表、按新截止提交都由 flow 接手。护栏：平台上已经建过单的编号不碰（那边已经有单）、
结果表里已标废弃的编号不碰（判废弃是终态，不重跑不重出题）、两侧没都推上去的不碰、
还没过截止的默认不碰（要提前解套加 `--force`）、现在跑还是落在
同一个当日窗口且来不及的默认拦下（给 `--wait-until-cutoff` 或 `--allow-tight-deadline`）。

## 边界

- **代码理解类任务跳过**：不建容器、不跑、不录屏、不占结果表行，只在提示词工作簿的状态列留痕。
- **只跑首轮**：没有模型修复轮，不生成修复提示词，不存在第二轮。平台质检判为
  `可返修` 时改的是结果表里的证据与说明，不是重新跑模型。
- **平台上被判废弃的记录是终态**（2026-10-02）：不换题、不重新出提示词、不重跑模型、
  不重录屏、不重写理由；结果表留一行（`数据状态=废弃` + `提交状态=…（已废弃）`），
  flow / 看门狗把它算作已交付，不会因为它再拉起生产。要补这一条由用户明确决定，
  先清空那行的 `提交状态`（`drop` 只摘没建过单的行）再 `gsb_result.py drop` 摘掉它。
- **没有任何代码变更的轮次不算有效数据**：重置工作区后重跑，同一侧最多 3 次，超过按异常报给用户。
- **产物快照必须推得上去**：push 之前预检、push 之后回读比对远端 SHA，失败就重试并报错。
- 结果表先落本地 Excel，轨迹与录屏先填本地绝对路径；提交时才把这两个文件传到平台换成平台链接。
- 录制与取证期间不改业务代码：装依赖、跑构建、起服务只产生被 `.gitignore` 覆盖的文件。
- **理由不许与轨迹相悖**：理由里每一句与轨迹有关的描述（模型做了什么、跑过哪条命令、结果如何、
  卡在哪、返工过没有）都必须从那一侧的轨迹原文来，逐句能回查。轨迹里没有的不许推测补写，
  轨迹里是失败的不许写成通过，某一侧做的事不许安到另一侧头上。平台按 G6「理由与轨迹对不上」
  拿轨迹逐条核，对不上直接打回。
- **过程描述不许写成轨迹分析报告**：过程证据以 `traces/A/round-1.jsonl`、
  `traces/B/round-1.jsonl` 的 `tool_use` / `tool_result` 原文为准，`facts.json` 与
  `reason-brief.json` 只用于定位。写出来要像验收人比较两次运行，不像 AI 在复述工具日志：
  只挑能影响结论的一两个事件，写成自然的时间顺序，不摆命令清单、不做 A/B 逐句对仗，
  也不用「过程上」「分别执行」「收尾时又」这类分析器口吻。轨迹里没有的过程不补。
  **改动次数一律不写**：「同一个文件改了 3 次」「某处返工两次」「验证第 2 次才通过」
  这类计数只有对着轨迹数才数得出来，验收人看两个提交时并不知道；写成「反复改同一个文件」
  「第一次报错、后来重新跑通」这类行为描述，`check` 会把改动次数与「第几次才通过」直接拦下。
- **实际过程问题必须写进理由，但不能暴露取证方式**：验证第一次失败后修正、反复改同一处、
  报错后继续处理这类事，要在对应侧写成自然经过和结果，不能只写最后交付了什么。
  同时不许出现「轨迹」「日志」「执行记录」「工具记录」「从记录分析」「过程上」这类
  分析器口径；`brief` 的「必须写的过程问题」列出的事件，理由里没有写到会被 `check` 拦。
- **过程句不许套模板**：一批 40 多条连写最容易滑向「同一句式换文件名」，例如
  「A 把 X 改完才让那条验证命令通过。B 的验证命令第一次没过，改完 Y 之后才通过。」
  这种句子读起来像机器对账，`check` 会按模板腔与**骨架归一化**（文件名/命令/数字换成
  占位符）逐句比对，骨架在两条以上出现就拦下来。写之前先跑
  `gsb_reason.py digest`（按题列出两侧轨迹里真实的验证、编辑与报错事件，带事件 ID），
  照那一两条事件写人话，再跑 `bind-process` 绑定；句式和素材都要跟着这一条自己的轨迹走。
- **理由只写场内证据**：录屏与验收现场，以及验收人自己在本地做的验证（本地跑测试、起服务看结果、
  临时写的校验或复现脚本、没提交进 git 的脚本），一句都不许进理由。这些是场外环境的动作，
  不是 A、B 两次模型运行的产物与过程。轨迹里真跑过、产物里真有的测试与验证照旧可以写。
- **交付完整性单独写，只评这一次跑的交付**（甲方 2026-09-23 新增字段）：A、B 两侧各一份
  `完整性打分`（1 到 5，5 分满分）与 `完整性描述`，写在 `<任务目录>/verify/round-1.integrity.json`。
  描述按 2026-09-24 甲方定稿的写法：**顺着题面的需求点走一遍，说人话**——做到的点写成用户能看到
  的结果，没做到或做偏的点写清是哪一步、什么条件、用户会碰到什么；**做到的点不必点文件，
  只有那一处问题才要点名文件、命令、报错原文或实测数值**（2026-09-25 甲方定稿：没问题的地方
  堆文件位置会读成实现清单，问题处不点名又没法复查）。不要写成证据清单、核对表或过程说明（改前改后对照见
  [references/integrity-rubric.md](references/integrity-rubric.md) 的「怎么写」一节）。
  只判需求功能点是否完整实现、代码能不能跑、有没有虚假成功；规划、推理、工具调用这些过程维度
  写进 GSB 理由，不写在这里。**描述要像验收人自己写的一段话**：不许出现「改动落在」
  「触发点在」「实际行为是」「后果是」「另做的三类反例」「逐条核对」这类内部核对格式，
  也不要把我们验证的方法与模式写进去；**过程维度一句都不许进来**（模型宣称过什么、我们怎么
  核对、还没验到哪一步、能不能复核都写进 GSB 理由），描述里只留交付事实：需求做到哪一步、
  哪里没做对、用户会碰到什么。**我们探针的检查项也不许进描述**：端口正常监听、返回码、
  连点两次、空态触发检测、把场景列成一串（刷新重进、重复操作、空态……）都会被判清单式写法；
  场景只能写成「在什么条件下、用户看到什么」，比如「刷新重进之后勾选还在」。
  **启动失败或页面空白不能先写已可用**（2026-09-25 定稿）：只要这一侧的启动复核是
  `startup_failed` 或 `page_error`，描述前半句就不能写“已经可用、已经接入、可以看到、
  能正常使用”这类完成态；先说明这次交付没有形成可用结果，再在问题句里点明失败入口、
  报错或未监听端口和用户后果。否则 `gsb_integrity.py check` 直接拦。
  **构建失败或服务起不来必须写进对应侧的完整性描述正文**：模型最后留下的代码如果
  构建/编译不通过，或服务无法启动、页面空白，不能只在打分里降档；描述必须明确写出
  “构建/编译失败、没有编译成功”或“服务启动失败、无法正常启动、端口未监听、页面打不开”，
  以及用户因此无法完成什么。这些失败句本身就是缺口句，不会再被通用“非 5 分要写缺口”
  规则二次误伤。
  `gsb_integrity.py check` 会按对应侧的事实卡逐条核，漏写直接拦。
  **5 分只留给挑不出毛病的交付**：默认给 4 分并写清那一处小问题；反例里有报错、没变化、
  超时这类不好的证据就别给 5 分。反过来，给了 5 分那格就不许出现缺口，描述里写着缺口
  `gsb_integrity.py check` 直接拦。判虚假成功要写清宣称改了什么与实际改了什么。
  **运行失败和明确缺项有硬上限**：界面起不来、页面空白或最终构建不通过时不得超过 3 分，
  没有形成可用结果时优先打 2 分；提示词明确要求没有实现时也不得超过 3 分，缺项原始要求写进
  `未实现需求`。这两条由 `gsb_integrity.py check` 硬拦。
  描述 80 到 260 汉字、通常两句话；做到的点带上跑出来的具体值即可，5 分那格没有问题时
  至少要有实测数值撑着，非 5 分则看那一处问题句有没有点名文件、命令、报错原文或实测数值。
  允许与 GSB 分析有少量重复，**严禁整段照抄**（公共块 >= 16 字直接拦），A、B 两侧互相也
  查重（>= 24 字直接拦，12 到 23 字提示）。口径见
  [references/integrity-rubric.md](references/integrity-rubric.md) 与
  [references/integrity-samples.md](references/integrity-samples.md)。
- **默认不自动提交平台**。只有用户明确授权批量提交才提交：可以直接说「请帮我批量提交数据」，也可以在认可
  `gsb_flow.py run --auto-submit ... --execute --confirm FLOW` 后由本次 `--auto-submit`
  代表这一批的授权。`--auto-submit` 只负责放行平台写操作，不绕过任何本地质量闸门。
  默认流程和普通 `gsb_flow.py run` 都不建单；接口与字段口径见
  [references/solo-qa-gsb-submit-api.md](references/solo-qa-gsb-submit-api.md)。

## 目录与仓库约定

```text
<父目录>/solo-create-prompts.xlsx      题目与提示词，8 列，行数 = 任务目录数
<父目录>/gsb-task-repos.json           任务目录 → 仓库 / A-B 分支 / 基准提交
<父目录>/solo-gsb-result.xlsx          结果表，一行 = 一条数据
<父目录>/<任务目录>/
    originA     A 分支的克隆，跑 A 前由它铺出 workspaceA
    workspaceA  A 的运行目录，容器挂到 /workspace
    originB     B 分支的克隆
    workspaceB  B 的运行目录
    runs/A  runs/B      命令行、流式输出、exitcode、session_id、尝试记录
    traces/A  traces/B  导出的轨迹 jsonl
    records/A  records/B 录屏文件与录制日志
    verify/             事实卡、对比文案草稿、结果行草稿
```

`A` / `B` 是固定分支名，两侧基准提交相同（`gsb-task-repos.json` 的 `base_commit`）。
容器名是 `<任务目录名>-A` / `<任务目录名>-B`。

## 一条数据的节拍

```bash
PARENT="/path/to/<父目录>"          # 例如 ccGsb/cc-9900003

# 0) 现状：哪些跑过、哪些跳过、哪些还缺录屏
python3 scripts/gsb_runner.py status --parent "$PARENT"

# 1) 铺工作区：originA → workspaceA、originB → workspaceB，并校验基线
python3 scripts/gsb_runner.py seed --parent "$PARENT" --range 1-21 --execute

# 2) 跑 A / B：滚动调度，一轮一提交；整机默认并发 5，不再按侧拆额度
#    （撞网关限流或网关 5xx 都会整机降档，不会再整批暂停；并发基准由整机定，
#      见 --machine-parallel）
python3 scripts/gsb_runner.py run --parent "$PARENT" --range 1-21 \
  --parallel 5 --detach --execute --confirm RUN
# 盯进度（一行一个侧：状态、第几轮、跑了多久、空闲多久）
python3 scripts/gsb_runner.py status --parent "$PARENT" --watch

# 3) 收轨迹 + 校验 + 提交到本地（状态 ready）；两侧都落地后才一起推
python3 scripts/gsb_runner.py collect --parent "$PARENT" --range 1-21 --execute

# 4) 录屏：先体检，再录无窗口 PTY 启动段 + 页面功能段，720p、90 秒以内
python3 scripts/gsb_recorder.py doctor --parent "$PARENT"
python3 scripts/gsb_recorder.py run --parent "$PARENT" --range 1-21 --side both \
  --execute --confirm RECORD
# 校验两段齐全、时长分辨率、启动段录到就绪；缺页面段/启动段太短的会被点出来
python3 scripts/gsb_recorder.py check --parent "$PARENT"

# 5) 机械取证，再按事实卡写对比文案；重录或重跑过就先重跑 facts，否则 check 会报事实卡过期
python3 scripts/gsb_facts.py --parent "$PARENT" --range 1-21 --execute
python3 scripts/gsb_reason.py brief --parent "$PARENT" --range 1-21 --execute
# 写之前先看原料：每条列出两侧轨迹里真实的验证命令（通过/失败）、改过的文件与报错事件，
# 每条都带 tool_use ID；过程句只从这里面挑一两件写，句式和内容都跟着这一条自己的轨迹走
python3 scripts/gsb_reason.py digest --parent "$PARENT" --range 1-21
# 已有过程句要绑定原始轨迹事件：自动按文件、命令和成功/失败结果匹配，写 schema_version=2
python3 scripts/gsb_reason.py bind-process --parent "$PARENT" --range 1-21 --execute
# check 会拦：过程句没绑定（schema v1）、模板腔（「把 X 改完才让那条验证命令通过」这类）、
# 整批骨架雷同（文件名换掉、句式照抄）、与轨迹相悖、场外环境、长度与查重等
# 只用 facts.json 的 anchors 当素材（A.diff / A.trace / A.startup），把文案写进
# <任务目录>/verify/round-1.reason.json，格式
# {"结论": "A 更好|Same|B 更好", "理由": "...", "备注": "", "依据": ["A.diff", "A.startup", ...]}
# 理由开头直接从两边产物的差异写起（不要用这条、这道题指代题目），收尾写比较结果
# （整体上 A 更好这类说法，不写所以给 A）；初始环境问题一条都不写
# 轨迹相关的话逐句回那一侧的轨迹原文核：以 traces/<侧>/round-1.jsonl 的 tool_use /
# tool_result 为准，facts.json 与 brief 只用来定位；轨迹里没有的不许推测补写，轨迹里是
# 失败的不许写成通过（平台按 G6 拿轨迹逐条核），与轨迹相悖的描述一句都不能进理由
# 只写场内素材：录屏与验收现场、验收人自己在本地跑的测试、临时校验脚本、
# 没提交进 git 的脚本、在宿主机上起服务实测的结果，一律不写
# brief 会额外给出每侧的「验证过程」「必须写的过程问题」与「过程素材」：
# 某侧第一次是报错退出的就不许写「一次通过」，要写成先失败后修正；实际发生过的
# 验证失败、反复返工或报错后修正必须写进对应侧。过程段只挑有结论价值的事件写
# WHEN／WHAT／IMPACT，不写轨迹、日志、执行记录，也不写「过程上 A……B……」的分析报告；
# 改动次数同样不写：同一个文件改了 N 次、某处返工 N 次、第 N 次才通过都拦
# 想照平台口径自查覆盖度：gsb_reason.py coverage --parent "$PARENT" --range 1-21
# （A / B 各自的 WHEN／WHAT／IMPACT 会留档；有缺口时 check 会硬拦）
# Same 只做兜底：先按需求覆盖 / 可运行性 / 改动质量 / 过程四个角度逐条找可证差异，
# 找得到就判 A 更好或 B 更好；确实分不出才写 Same，并写清为什么分不出高下
python3 scripts/gsb_reason.py todo --parent "$PARENT" --execute   # 缺理由/事实卡过期/被拦下，分三类
python3 scripts/gsb_reason.py check --parent "$PARENT" --range 1-21
# 交付完整性：A / B 各一份打分与描述（甲方新增字段），写进 verify/round-1.integrity.json
# 先看原料：按侧列出需求点、改过的文件、轨迹里真跑过的验证命令与报错、启动复核、模型自述
python3 scripts/gsb_integrity.py digest --parent "$PARENT" --range 1-21
# 写之前先拿素材卡：只有交付事实（需求点、这一侧产物真改过的文件、轨迹里落过笔的文件）
# 与不能出现的写法；探针的检查项（刷新重进、连点两次、空态触发、端口监听、返回码）不进描述
python3 scripts/gsb_integrity.py brief --parent "$PARENT" --range 1-21
# 5 分要先做至少三类反例（场景/动作/观察）并写核对依据；非 5 分写触发节点/实际行为/后果
python3 scripts/gsb_integrity.py todo --parent "$PARENT" --execute    # 缺哪几条
python3 scripts/gsb_integrity.py review --parent "$PARENT" --range 1-21 --execute
python3 scripts/gsb_integrity.py check  --parent "$PARENT" --range 1-21
# 判 Same 的还要交两份东西，缺一件写不进表、提交不出去：四角度留痕 + 独立复核
python3 scripts/gsb_reason.py same-check  --parent "$PARENT" --range 1-21 --execute
python3 scripts/gsb_reason.py adversarial --parent "$PARENT" --range 1-21 --execute
# 独立复核不再调网关模型，一律记「模型复核不可用」，Same 必须靠作者
# confirm-same 留痕才算过；口径见 references/gsb-reason.md
# 逐句复核：抓第一人称、核对动作、演示过程与素材外的具体对象，落 round-1.reason-review.json
# 复核通过的记录会**当场写进结果表**（验收完一条写一条，不等整批）；不想自动写加 --no-append
# （固定规则模式：网关模型只用于跑题，复核不占那把 key 的并发额度）
python3 scripts/gsb_reason.py review --parent "$PARENT" --range 1-21 --execute

# 6) 写本地结果表：按条落盘，随时可以只补几条；已经写过的编号自动跳过
#    难度校验在出题阶段做（$gsb-prompt-create 已逐条过过 G16 / G17），这里只按机器信号
#    起草建议值（困难 / 地狱），不拦写表；拿不准就写「困难」，平台两档都收
python3 scripts/gsb_result.py difficulty --parent "$PARENT" --range 1-21 --verbose
python3 scripts/gsb_result.py difficulty --parent "$PARENT" --range 1-21 --execute
python3 scripts/gsb_result.py append --parent "$PARENT" --range 1-21 \
  --execute --confirm APPEND
python3 scripts/gsb_result.py validate --parent "$PARENT"
# 收口重算：难度相对档（本批最重的前 15%）与批级查重随整批变化，
# 早写的行可能后来才够得上地狱；这条会把受影响的行补判定并覆盖重写
python3 scripts/gsb_result.py restage --parent "$PARENT" --execute

# 7) 想看这批数据长什么样：渲染预览页 + 起本地服务（细节见「预览验收数据」一节）
python3 scripts/gsb_preview.py run --parent "$PARENT" --port 8899 --detach
```

批量用一条流水线，它把跑题、收轨迹、推送、录屏、事实卡串起来，谁先跑完谁先收轨迹、先落
本地提交（状态 `ready`）；两侧都落地后一起推送，紧接着进下游队列录屏取证，不等最后一条：

```bash
python3 scripts/gsb_runner.py pipeline --parent "$PARENT" --range 1-21 \
  --parallel 5 --detach --execute --confirm PIPELINE
```

`pipeline` 与 `run` 会跳过状态已经是 `pushed` 的两侧，要重跑就加 `--rerun`
（它先归档旧证据，再重新铺工作区）。

新启动的容器按侧写入模型，并把容器内实际值记到 `runs/A/state.json`、
`runs/B/state.json` 的 `model` 字段。结果表和平台提交读取这一侧的实际模型，不按新默认值
追溯覆盖历史数据；旧任务当时两侧都用 `auto_model/urm`，就继续按两侧同模型提交。

调度器**配对推进**（2026-10-02 起）：同一条数据的 A/B 一起起跑、一起落地，先把这条
数据送进录屏/事实卡/提交流水线，再往下开新题；同一档里按编号升序，重试的侧不插队
（保持"失败侧排队尾"）。取谁起跑不再依赖队列数组次序，20:00 后的补平也不再抢某一侧，
所以不会再出现"5 个在跑的侧分属 5 道题、一条都攒不齐"。A、B 两个录屏 worker
并行处理各自侧，同一侧仍然串行，不会抢端口。网关连续重试时保持当前 Claude 进程
等待恢复，不再销毁容器后从头跑。

整批要一直推到全部交付，用 skill 自带的守护脚本，**不要自己写外壳去循环调 `pipeline`**
（2026-09-19 那批就是被手写 supervisor 的 2 小时超时把墙钟从 8 小时拉到 25 小时）：

```bash
python3 scripts/gsb_supervise.py --parent "$PARENT" --range 1-21 \
  --parallel 5 --execute --confirm SUPERVISE    # 加 --detach 后台跑
```

它每轮用 skill 默认预算起 `pipeline`、跑完补缺的录屏、重跑事实卡；连续两轮待交付数没减少
就停下来报用户。守护与录屏各有单实例锁，同一把网关 key 同一时间只跑一个批次。
每轮结束和整批收口时还会做一次**理由体检**（`gsb_reason.py check` 的严格档）：没绑定原始
轨迹、模板腔、骨架雷同、批级查重这些都不算交付完成，按类计数写进 `runs/reason-gate.json`，
并在结束语里报「理由未过 N 条」。所以整批不会在理由还没写好时看着"跑完了"。
同一时刻也做一次**完整性体检**（`gsb_integrity.py check`）：A / B 两侧缺打分或缺描述、
5 分没做反例、描述照抄 GSB 理由或两侧撞车，都算没交付完，计数写进 `runs/integrity-gate.json`，
结束语里报「完整性未过 N 条」。

被预算砍掉、熔断或被网关拖住而转成 `deferred` 的侧，用 `resume` 单独补，已交付的不动：

```bash
python3 scripts/gsb_runner.py resume --parent "$PARENT" --range 1-21 \
  --parallel 5 --detach --execute --confirm RUN
```

**规则改了、又不想杀掉正在跑的侧**（例如换了模型口径或并发口径）：放一个排空哨兵，
让在跑的侧先跑完，下一轮再换新代码：

```bash
touch "$PARENT/runs/runner.drain"      # 一次性；被调度器读到后自动删除
```

调度器收到后不再起新的模型轮，正在跑的侧照常跑完并走完录屏与事实卡，这一轮结束后
自然退出；下一轮生产（flow 的下一次生产轮，或手动 `resume`）就用新代码、新口径。
没被排空的侧会写成 `deferred`，`resume` 会把它们捡回来。

## 可选滚动模式：一边生产，一边验收，一边即时提交

默认到本地结果表为止，继续用上面的 `gsb_supervise.py`。只有当用户明确要一边生产、
一边验收、一边提交平台时，才用 `gsb_flow.py` 把生产、录屏/事实卡、理由与完整性复核、
结果落表和平台提交串成一条状态机。它不会等整批跑完才处理：后台 `pipeline` 继续生产，
主循环只推进已经满足前置条件的那几条。

```bash
python3 scripts/gsb_flow.py run \
  --parent "$PARENT" \
  --range 1-36 \
  --parallel 5 \
  --auto-submit \
  --submit-mode drain \
  --execute --confirm FLOW
```

生产通道由后台 `gsb_runner.py pipeline` 负责，和原守护一样单侧推完就录屏、页面验收，
两侧齐了再生成事实卡；编排层先挂住这个子进程，不会重复起录屏或验收。验收通道只处理
`local_review`：绑定原始轨迹事件、跑理由逐句复核（固定规则模式，不再调网关模型）、
跑完整性复核，再调用结果表校验与 `append`。作者还没写 `round-1.reason.json` 或
`round-1.integrity.json` 时只报 `blocked_author`，不会拿空文件硬提、也不会代写。
每轮最多复核 `--review-window` 条（默认 10），让先完成的记录尽快进入提交队列，
不被后面几十条长复核挡住。

一条数据必须同时满足以下条件才进入提交队列：

1. A、B 两侧状态都是 `pushed`；
2. 两侧录屏、验收与事实卡齐全；
3. 理由、完整性描述已写，理由与完整性逐句复核都没有可疑句；
4. `gsb_result.validate_row()` 通过，结果行已落表；
5. `gsb_submit.py preview` 的 `will_submit` 为真。

五条都满足就**立刻建单**：不攒窗口、不等前一批出结论。每条数据在平台上能不能被收，
和它离产出的时间有关，验收无误的数据压在本地就是在把它放成废数据（2026-09-30 甲方
口径）。所以 flow 默认 `--submit-policy immediate`：主循环每轮把已经 `ready_submit`
的编号一次性交给 `gsb_submit.py submit --mode drain --no-settle --no-repair`，
建单间隔由底层脚本的 `--interval`（默认 10 秒）兜着。

即时提交只留一条止损：平台上已经出终态的样本攒到 `--qc-brake-min-settled` 条（默认
10）后，打回超过一半就停止滚动并在日志里报出来，等人工看（`--no-qc-brake` 可关）。
这条只看平台真结论，不会因为“还在质检”把后面的数据压住。

想看老口径（探路批次 + 账号级待质检窗口）加 `--submit-policy windowed`：那套最多
`submit-window` 条待质检，先从前 `probe-count` 条里试投，等窗口出终态再继续提，
窗口容量按 `qc-status` 给出的全账号在途数算，多个项目并排时也不会各自占满一份。
`strict` / `guarded` 仍然是底层
[references/solo-qa-gsb-submit-api.md](references/solo-qa-gsb-submit-api.md) 的口径，
两个口径下都能用。

改动生效时间点：`--submit-policy` 在进程启动时读一次，正在跑的 flow 不会中途换口径。
已经在跑窗口式提交的批次要改成立即提交，得停掉这个 flow 再用新参数起（`resume`
会沿用新命令行的口径），已经在生产的模型轮不用重跑。

运行状态落在 `<父目录>/runs/flow/`：

- `state.json`：这次范围里每条数据的阶段快照；
- `tasks/<folder>.json`：单条 generation、证据、quality、平台状态；
- `submit-order.json`：稳定的滚动提交顺序，新完成的数据只追加；
- `probe.json`：探路窗口、已提交编号与是否关闭（只在 `--submit-policy windowed` 下用）；
- `producer.json`：后台生产进程，flow 重启后能认领；
- `waiting.json`：flow 还活着但推不动时写这里——`reason`、`未交付`、`等作者`（等谁写哪几条），
  每个轮询周期刷新一次心跳时间；
- `stop.json`：flow 真的停下时写这里——停止原因、停止时间、还剩多少条没交付、当时的阶段计数；
- `flow-args.json`：这次的启动参数（`options` 就是去掉 `--parent/--execute/--confirm` 的那串），
  看门狗按它原样复活 flow；
- `journal.jsonl`：阶段迁移和生产启动事件。

常用恢复命令：

```bash
python3 scripts/gsb_flow.py status --parent "$PARENT" --range 1-36
python3 scripts/gsb_flow.py report --parent "$PARENT" --range 1-36
python3 scripts/gsb_flow.py resume --parent "$PARENT" --range 1-36 \
  --auto-submit --submit-mode drain --execute --confirm FLOW
python3 scripts/gsb_flow.py qc --parent "$PARENT" --range 1-36 --execute
python3 scripts/gsb_flow.py repair --parent "$PARENT" --range 1-36 \
  --execute
python3 scripts/gsb_flow.py recover --parent "$PARENT" --execute
```

### 不断线：整批交付完之前不许收工（2026-10-02）

现场：凌晨 02:46 producer 推完最后一侧退出，02:56 flow 因为「连续多轮没有可落地的进展」
退出（当时的口径就是把台面交回作者），而唯一会重启它的 agent 那一轮在 04:01 被
`stream disconnected before completion: idle timeout waiting for SSE` 掐断——flow 已经退出、
没人拉回来，整批空转到早上 07:28 才靠人重新发消息唤醒。**所以「谁来看住 flow」不能挂在
对话轮次上。** 三条一起做：

1. **flow 自己不再因为"没进展"退出。** 只剩作者手写的活（`blocked_author`）时它保持在线，
   按 `--idle-poll-seconds`（默认 300 秒）放慢轮询，把「在等谁写哪几条」写进
   `waiting.json`；只有整批都建过单/落到终态、`--max-hours` 到顶、或平台侧触发止损才停，
   并把原因写进 `stop.json`。producer 死了会补起（`--production-rounds` 用满后还能按
   `--producer-revives`，默认 3 次，继续补）。要恢复老口径加 `--idle-exit-cycles N`。
2. **看门狗由 flow 自动挂，不靠人记。** `gsb_flow.py run/resume --execute` 拿到锁之后会自己
   detach 一个 `gsb_watchdog.py run --loop`（默认每 600 秒检查一次，`--watchdog-interval` /
   `--watchdog-max-hours` 可调，`--no-auto-watchdog` 关掉）：还有没交付的数据、而 flow 不在跑，
   它照 `flow-args.json` 记的原命令行把 flow 拉起来；**整批交付完它自己退出**。已经在跑看门狗
   时不会重复挂。生产、复核、落表、提交仍然是 flow 的活，看门狗不碰数据和平台。
   想彻底停一批：`gsb_watchdog.py pause --parent "$PARENT"`（写 `runs/flow/watchdog.pause`，
   看门狗只报不动手、flow 也不会再自动挂新的），恢复用 `gsb_watchdog.py resume`。
3. **automation 只负责"写稿"这一件事。** 起跑后注册一条 heartbeat automation（15~20 分钟
   一次），prompt 里只放这件事：跑 `gsb_watchdog.py run --parent "$PARENT" --once
   --execute --confirm WATCHDOG`；输出里 `等作者` 非空就把那几条的理由与完整性描述写掉，
   **输出里 `废弃` 非空只说明那几条已经判废、算交付完成，不要去重新出题或重跑**，
   `action=done` 说明整批交付完成、把这条 automation 停掉（automation 不会自己消失），
   其余情况保持安静不要刷屏。机器那一侧的兜底已经由常驻看门狗负责，automation 断一整晚
   也不会让整批停摆。

```bash
# 单发（automation/cron 用这个）
python3 scripts/gsb_watchdog.py run --parent "$PARENT" --once \
  --execute --confirm WATCHDOG
# 只看不动（默认就是 dry-run）
python3 scripts/gsb_watchdog.py status --parent "$PARENT"
# 常驻（flow 起跑时会自动挂这一条，也可以手动起）
python3 scripts/gsb_watchdog.py run --parent "$PARENT" --loop --interval 600 \
  --execute --confirm WATCHDOG
# 彻底停一批 / 恢复
python3 scripts/gsb_watchdog.py pause  --parent "$PARENT"
python3 scripts/gsb_watchdog.py resume --parent "$PARENT"
```

看门狗的动作与它看到的东西都在 `runs/flow/watchdog.json`（复活次数、上次复活时间与命令）
和 `runs/flow/watchdog.log`（常驻进程自己的输出在 `runs/flow/watchdog-stdout.log`）。
它只在「flow 不在跑 + 还有未交付」时动手，默认
`--max-revives 50` / `--cooldown-seconds 60`；flow 进程活着但超过 `--stale-minutes`
（默认 45 分钟）没有任何活动时，默认只报 `flow-stalled` 不动手，确认要它自己收掉旧进程、
再拉一个新的时加 `--restart-stalled`。

`generation` 由提示词、基准提交和 repo 三者计算。提示词或基准变更后，
非终态旧记录会标成 `superseded`，避免把旧证据带进新题。`recover` 只回收已经死掉的
flow 锁和残留容器，不碰活着的生产进程。同一项目不要同时再起 `gsb_supervise.py`、
`gsb_runner.py pipeline` 或第二个 `gsb_flow.py run`。完整状态机和失败分流见
[references/rolling-flow.md](references/rolling-flow.md)。

## 多项目批量（在项目父级目录下按额度叠着跑）

两个层次的名字先分清：`--parent` 是**一个项目**（`solo-create-prompts.xlsx` 所在的那层），
`--root` 是**项目的父级目录**（例如 `ccGsb/`，里面是 `cc-01642/`、`cc-02051/`）。
默认本地生产或多项目排队仍用 `gsb_supervise.py` / `gsb_batch.py`；只有用户明确要
单个项目或多项目滚动提交平台时，才用上一节的 `gsb_flow.py` 或下面的
`gsb_batch.py --auto-submit`：

```bash
ROOT="/path/to/ccGsb"
python3 scripts/gsb_batch.py status --root "$ROOT"                    # 只读看每个项目跑到哪了
python3 scripts/gsb_batch.py plan   --root "$ROOT" --projects cc-01642,cc-02051
python3 scripts/gsb_batch.py run    --root "$ROOT" --projects cc-01642,cc-02051 \
  --parallel 5 --detach --execute --confirm BATCH
python3 scripts/gsb_batch.py run    --root "$ROOT" --projects all \
  --parallel 5 --detach --execute --confirm BATCH     # 父级目录下全部项目
# 推荐：本地滚动验收，不提交平台；跑完由用户手动发起提交
python3 scripts/gsb_batch.py run    --root "$ROOT" --projects all \
  --parallel 5 --rolling-local --detach --execute --confirm BATCH
# 可选：多项目一边生产一边提交；验收过一条立刻建单，不加 --auto-submit 时仍只跑到本地结果表
python3 scripts/gsb_batch.py run    --root "$ROOT" --projects all \
  --parallel 5 --auto-submit \
  --submit-mode drain --detach --execute --confirm BATCH
```

- 顺序就是 `--projects` 给的顺序（不写 = 父级目录下全部项目，按目录名排序）；
  项目之间叠着跑（跑题 → 推送 → 补录屏 → 事实卡各自推进，不等前一个整条走完）。
- 每个项目的编号范围用 `--range-map` 分开写，条目用分号隔断、范围内部照旧用逗号：
  `--range-map "cc-01642=1-10;cc-02051=1,3-5"`；不写就各自按工作簿里的全部主提示词跑。
- 全局 `--range` 会套到每个项目上：哪个项目没有这些编号，会在开跑前一次性报出来
  （各项目编号集合不一样，别指望一个 `--range` 通吃）。
- **并发额度整批共享，不让一个项目吃满**：`--parallel`（默认 5；账号级硬上限 6，保留 1 路余量，见「实测容量」）是整个批次共用的网关额度；
  两侧都跑 `auto_model/urm`，不再按侧拆额度，整机 5 路由账号级额度统一收口；模型组限流也按整机降档，不再只压住某一侧。
  下一个项目还有余额时就并排起。在跑项目的占用按
  `min(它拿到的额度, 它还剩多少侧)` 实时算——只剩一两侧在重试的项目再怎么也不会超过 1~2 个槽，
  剩下的额度立刻让给下一个项目。2026-09-21 踩过的坑：cc-01685 只剩 1 侧在重试，
  5 个额度空转、cc-01709 的 40 侧干等，所以默认改成叠着跑；
  回到老口径（一个项目整条走完再起下一个）加 `--no-overlap`。
- 批次之间仍然排他：`<root>/runs/gsb-batch.lock` 上有全局锁，第二个批次直接退出；
  某个项目上已经有别的守护或录屏在跑时，默认最多等 10 分钟（`--wait-live-minutes`）。
- 已经全部交付的项目默认跳过，`--no-skip-done` 才重排；`--stop-on-error` 让某个项目失败后
  不再跑后面的项目（默认是记下退出码继续排下一个）。
- 只有显式加 `--auto-submit` 后，每个项目内部才改用 `gsb_flow.py`，项目之间仍共享 `--parallel`
  生产额度。提交通道默认也是即时提交：验收无误一条就建单，账号级窗口只是不同项目
  之间不能同时伸手（flow 的共享调度锁把“读 QC 状态、preview、建单”串起来）；要回老
  的窗口口径加 `--submit-policy windowed`。已交付判定也要求结果表里的记录已经有提交
  状态，不再只看两侧 pushed 和录屏。
- `--flow-poll-seconds`、`--flow-max-hours`、`--review-window` 分别控制滚动检查频率、
  单项目墙钟上限和每轮自动复核条数；`--probe-timeout` 只在 `windowed` 口径下有用。
  `--timeout` 等 runner 预算参数会继续透传到项目内部的 `pipeline`。
- 每个项目的 `solo-create-prompts.xlsx`、`gsb-task-repos.json`、`solo-gsb-result.xlsx`、
  `.gsb-runtime/`、录屏方案都各归各的；父级目录只多三样：
  `runs/gsb-batch.lock`、`runs/gsb-batch.log`、`runs/gsb-batch-summary.json`。
- 跨项目的任务目录同名会让容器名互撞，`plan` / `run` 先拦一遍，命中就报出来改名。
- 项目还没准备好 `.gsb-runtime`（`verify/recording-plan.json` 没生成）时，跑题照样能跑、
  产物照样能推，但录屏会录不成；`status` / `plan` 会把缺方案的编号直接列出来，先补齐再排录屏。

## 预览验收数据（本地页面）

用户说「预览验收数据」「把结果表打开看看」「我要看这批数据」这类话时，直接跑：

```bash
python3 scripts/gsb_preview.py run --parent "$PARENT" --port 8899 --detach
# 只看一部分：加 --range 6-23；只想刷新 HTML 不起服务：gsb_preview.py render
python3 scripts/gsb_preview.py stop --parent "$PARENT"      # 关掉预览服务
```

它把 `solo-gsb-result.xlsx` 渲染成 `<父目录>/solo-gsb-result.html`：一条数据一张卡，卡片上是
编号／目录／任务类型／难度／结论／数据状态，题面可展开，A、B 两侧并排给出 SessionID、轨迹文件
链接、产物链接与**可直接播放的录屏**，再下面是完整的 GSB 理由（带复制）与备注；顶部能按结论／
任务类型／数据状态筛选，能全文搜，能切编号升降序。渲染完在 127.0.0.1 上起一个**带 HTTP Range**
的静态服务并打印地址，拿到地址后用内置浏览器打开并标成交付页，别让用户自己去拼路径。

页面里的录屏用相对路径，双击 HTML（`file://`）也能看；但**预览必须走这个脚本起的服务**：
`python3 -m http.server` 不支持 Range，浏览器会把录屏当成不可跳转的资源，进度条点了不动。
结果表加了行就重跑一次 `run`／`render` 刷新页面；服务信息（pid、端口、地址）落在
`runs/gsb-preview.json`，`stop` 用它的 pid 收干净。细节见 [references/preview.md](references/preview.md)。

## 可选：提交到 SOLO-QA（只在用户明确要求时做）

### 难度判定：校验只在出题阶段（先看这节）

**2026-09-30 起本 skill 不再加难度闸。** 题面难度（平台 G16 下限 / G17 上限）在
`$gsb-prompt-create` 出题阶段已经逐条校验过一遍（`check_prompt_g16.py`，那边还区分
「`Bug修复` / `feature迭代` 三档难度都收」的放宽口径），生产阶段再拦一次只会让同一批数据
在跑题、落表、建单三处各停一回。现在的口径是：

- `gsb_runner.py run/pipeline` 跑前仍会算一遍题面难度并写进
  `runs/preflight-difficulty.json`，但**只留档提示，不再拦停**（只打印一行提示）；
  `--allow-thin-difficulty` 保留兼容、已经是空操作。
- `gsb_result.py validate/append` 与 `gsb_submit.py preview/submit` **不再因为题面难度拦表、
  拦单**；`任务难度` 这一列仍要在 `困难` / `地狱` 两档里取合法值（取值非法还是会拦，否则
  建单会挂）。
- `gsb_result.py difficulty` 与 `restage` 仍然给建议：产物规模像地狱、题面又拿不出两项
  `地狱特征` 的，建议按 `困难` 填（平台两档都收，困难不会被 G17 打回）；这是填值建议，
  不是闸门。

平台在 2026-09-29 约 11:00 更新了难度质检，规则变严了，cc10016 在更新之后提交的
**5 条全部出问题**：4 条按 G16 直接废弃（不可返修），1 条按 G17 打回返修，一条都没过。
平台口径本身没变，所以写题面时仍要按下面的特征来（校验在出题阶段执行）：

| 规则 | 判什么 | 处置 |
|---|---|---|
| G16 题目难度达不到「困难」 | 题面真实难度只到「中等」 | **直接废弃、不可返修**，改措辞或调高难度字段都没用 |
| G17 难度标「地狱」实为「困难」 | 题面够困难但没到地狱 | 可返修：把 `任务难度` 改成「困难」重提 |

平台判「困难」看三项特征。2026-09-29 的原口径是普通任务类型**至少成立两项**、
`缺陷修复`（含 `Bug修复` / `bugfix` 别名）必须**三项全部成立**；

1. **多模块整合**：需求逼着另一个业务面一起变（看板/概览/统计/审批/待办/导出/初始化…），
   不只是本模块的列表与详情保持一致；
2. **关键设计取舍**：逼出一次设计判断（冲突时的优先级、口径以谁为准、兼容既有数据、
   幂等、历史按当时口径留痕、迁移回填）；
3. **复杂技术关注点**：状态机跳级拦截、权限与越权、事务与落库一致性、断点续做、
   失败链路、性能与分页一致。

2026-09-30 起平台又放宽了 `Bug修复` / `feature迭代` 两类：**三档难度（中等 / 困难 / 地狱）
都收**，这两类不再受下面的下限约束；仍然受闸的只有 `代码生成` / `代码重构` / `工程化`
（至少两项），判据与出题阶段的执行方式见 `$gsb-prompt-create` 的 `5.0`。

**硬证据层（出题阶段判据）**：三项特征要至少有一项落到硬证据上才算数。累计 15 条
被判废（cc10016 13 条 + cc10017 2 条）时，本地词面闸门把下面五种写法都当成了困难特征，
平台判词里逐条点名否定过：

| 弱证据写法（不算困难） | 平台判词 |
|---|---|
| 本模块概览/看板/统计数字与列表一致 | #14「保持概览一致，属常规局部到跨层实现」 |
| 以后端返回为准、前端不再各自重算 | #14「无架构取舍」 |
| 单独一句历史按当时口径保留 | #3「需理解跨视图数据流并处理若干业务规则」 |
| 批量逐条回执、只跳过那一条 | #2「批量部分失败等边界」不算 |
| 把散落在几处的判断收拢成一份 | #31「跨调用点重构，无架构级取舍」 |

硬证据组只有九类：状态机与单向推进、并发与幂等、权限与归属、事务与落库一致性、
断点续做与失败链路、口径版本化与重算、迁移与存量回填、另一个业务面跟着变、
冲突口径与优先级裁决（正则与标定语料见 `scripts/gsb_difficulty.py` 的
`HARD_EVIDENCE_PATTERNS` 与 `$gsb-prompt-create` 的 `tests/fixtures/g16-corpus.json`）。

判词明确否定过、**不算**困难特征的两件事，别当依据：

- 「新增一个实体 + 登记 + 列表 + 校验 + 批量部分失败 + 状态保持」——批量部分失败不算
  （cc10016 #2 判词原话）；
- 「把散落在几处的同一段判断收拢成一份、行为保持不变」——跨调用点重构不算关键取舍
  （cc10016 #31 判词原话）。

本地怎么落地（判据实现在 [scripts/gsb_difficulty.py](scripts/gsb_difficulty.py)，
出题阶段的闸门在 `$gsb-prompt-create` 的 `scripts/check_prompt_g16.py`）：

- **出题阶段拦**：写题面时按上面的特征与硬证据逐条过，命中就换切入点重出，不要留到生产。
- **生产阶段只看建议**：`gsb_result.py difficulty --verbose` 会列出每条的题面特征、
  题面下限 / 上限提示与建议档位；`restage` 在收口时按机器信号补一次判定（题面拿不出两项
  地狱特征就按困难收）。跑题、写表、建单都不再被这些提示拦住。
- **申诉通道（出题阶段用）**：确认这道题确实到困难、只是词面读不出来时，按对应类型的项数
  把特征按「特征名: 题面原句」写进该任务的 `verify/round-1.meta.json`：

  ```json
  {"任务难度": "困难",
   "难度特征": {
     "多模块整合": "租金台账要能另存成清单，清单里的合计与页面上的数字要一致",
     "关键设计取舍": "同一账期重复送进来时，逐行提示并只跳过那一行"}}
  ```

  原句要逐字出现在题面里（至少 8 个汉字），两项里至少一项能对上该特征的句式或带两个关键词；
  受闸类型申诉两项，而且**至少一项要落在硬证据组上**
  （拿「概览与列表一致」这种弱证据申诉会被直接驳回）。这份 `难度特征` 现在只用于
  `gsb_result.py difficulty --verbose` 的展示与填值建议，不再当闸用。
- **标地狱的建议**：写「地狱」最好另给两项 `地狱特征`（需求高度开放或约束隐蔽 /
  需要架构级判断 / 多步复杂的调试验证 / 正确性依赖大量边界场景）；`gsb_result.py
  difficulty` / `restage` 拿不出特征时会建议按「困难」收（平台两档都收，困难不会被打回），
  但这条只是填值建议——`difficulty` 默认不动人写过的判定，`restage` 收口时才会把这类
  「地狱」重写成「困难」，两种情况都不会拦住落表与建单。
- 产物规模信号（单侧改了多少文件、工具调用多少次）只用来提示"要不要复核"，**不直接定档**：
  机器信号测的是改动有多大，不是题目设计得有多难，cc10016 就是这么把中等题标成地狱被 G17 打回的。

### 提交命令

平台给 pair-wise 数据单开了模块：页面 `/app/gsb/submit`，接口 `/api/v1/gsb/*`，
字段是 A / B 两份轨迹、两份产物快照、两段录屏加一份 GSB 理由，没有五维打分。
凭据与会话沿用旧标注项目的 `~/.codex/coding-agent-satisfaction/`。多个账号各自保存完整档案，
当前账号写在 `solo-qa.json`，会话按账号独立存放；切换只改当前账号指针，不把密码写进
skill 或 git，也不会复用另一账号的 cookie。

```bash
python3 scripts/gsb_submit.py accounts                                 # 看已保存账号与当前账号
python3 scripts/gsb_submit.py accounts --use <account-name>            # 切换账号，账号名从 accounts 列表里取
python3 scripts/gsb_submit.py login                                    # 登录当前账号并保存会话
python3 scripts/gsb_submit.py probe                                     # 只读体检：schema / 记录数 / 上传闸
python3 scripts/gsb_submit.py preview --parent "$PARENT" --range 1-5    # 组装 + 本地校验 + 上传清单，不写平台
python3 scripts/gsb_submit.py dedup-index --refresh                     # 刷新平台既有文本索引
python3 scripts/gsb_submit.py submit  --parent "$PARENT" --range 1-21   # dry-run，看要传哪几个文件
python3 scripts/gsb_submit.py submit  --parent "$PARENT" --range 1-21 \
  --execute --confirm SUBMIT                                            # 真正提交（探路 + 账号级 QC 背压）
python3 scripts/gsb_submit.py submit  --parent "$PARENT" --range 1-21 \
  --mode drain --no-settle --no-repair --execute --confirm SUBMIT       # 平台 QC 积压时：只建单，异步看结论
python3 scripts/gsb_submit.py watch --parent "$PARENT" --interval 300 --execute
                                                                        # 只读平台状态并回写本地，不建单、不返修
python3 scripts/gsb_submit.py qc-status                                 # 看在途质检、滚动窗口与停滞情况
python3 scripts/gsb_submit.py resume-qc --parent "$PARENT" --execute    # 只跟进已有待质检，不重复建单
python3 scripts/gsb_submit.py audit  --parent "$PARENT"                 # 统一核查：通过/可返修/不可返修
python3 scripts/gsb_submit.py audit  --parent "$PARENT" \
  --execute --confirm AUDIT                                             # 核查 + 统一处理返修
python3 scripts/gsb_submit.py sync-status --parent "$PARENT" --execute  # 回写质检结论
python3 scripts/gsb_submit.py fix --parent "$PARENT" --range 3 --execute --confirm FIX
```

`submit` 现在有三种模式：

- `strict`：保留原来的账号级 QC 背压。在途 5 条、窗口 10 条、超龄 1800 秒或
  停滞 600 秒都会阻塞建单，适合平台质检稳定时。
- `drain`：只负责上传和建单。平台待质检、超龄或停滞只记为积压，不阻止继续建单；
  第一条只确认建单成功，不等质检。建单仍然有 10 秒间隔，429 会退避，鉴权、
  schema、上传和本地闸门仍会停止。
- `guarded`：与 `drain` 一样先建单；只有已经出终态的样本至少 10 条且打回率超过
  50% 时才停止继续建单。

平台确实积压时应使用：

```bash
python3 scripts/gsb_submit.py submit --parent "$PARENT" --range 1-21 \
  --mode drain --no-settle --no-repair --execute --confirm SUBMIT
python3 scripts/gsb_submit.py watch --parent "$PARENT" --interval 300 --execute
```

`watch` 只读平台并回写本地 `提交状态`，不会建单或返修。等平台结论积累后再跑
`sync-status`、`audit` 或 `fix`。

`submit` / `fix` / `audit` 加 `--execute` 时会**先停掉这一批的数据预览服务**（页面上那份
是渲染当时的快照，留在一边既占端口又容易对着旧数据核对），停在输出里的 `预览服务` 字段；
就想开着看加 `--keep-preview`。停完要再看，重新跑 `gsb_preview.py run` 即可。

1. **先提一条探路**：`strict` 下等它离开在途质检；`drain` / `guarded` 下只确认建单成功，
   不等质检结论。首条建单失败或连续 3 条建不上才停下报用户。
2. 每条建单前按模式判断是否等待。`strict` 拉全账号 QC 状态并在在途、时间窗、停滞时
   暂停；`drain` / `guarded` 忽略这些在建单阶段，只保留建单接口限流和本地质量闸门。
   建单最小间隔默认 10 秒（`--interval`），明确回 429 时退避重投。
3. **整批提完再统一收口**（`submit` 在末尾自动做，事后也能用 `audit` 补）：
   1. **等结论**：`--settle-timeout`（默认 900 秒）内把这一批等出终态，回写 `提交状态`；
      不想等用 `--no-settle`，之后用 `sync-status` 或 `audit` 补。
   2. **统一核查**：把这一批（不只是这次提的）在平台上的结论收下来，分成
      `通过` / `可返修` / `不可返修` / `未出结论`，每条带上平台命中的规则码、
      规则说明、质检小结，以及没过质检的那几条具体检查项（读详情里的 `qc_checks`）。
   3. **统一处理返修**：`可返修` 的当场统一走一遍 `fix`（返修完再核查一遍，还打回就按
      `--repair-rounds` 再来一轮，默认 1 轮）；不能用 `--no-repair` 关掉。
      `不可返修` 的（规则 A / C / P1 / P3 / T2 / T3、平台已废弃、本地标了废弃）**不试 fix**，
      在报告里列出来即可——改哪几列都过不了；其中**平台已判废弃的是终态**，不换题、
      不重新出提示词、不重跑（见上面「平台上被判废弃的」一节）。要补这一条得先清空
      该行 `提交状态` 再 `drop` 摘掉它。
   4. 报告里还会给出可直接执行的 `fix --range <编号,...>` 命令，用于人工改完本地内容后重提。

账号级提交锁保证同一个平台账号同一时间只有一个调度器。几个常用调整项：
`--qc-max-active`、`--qc-window`、`--qc-window-limit`、`--qc-poll-interval`、
`--qc-stall-timeout`、`--qc-max-pending-age`；要退回旧的固定间隔全速提交才加
`--legacy-fast-submit`，不推荐。`qc-status` 只读看全局队列，`resume-qc` 只轮询已有待质检，
不会重复建单。

默认全部 dry-run。`数据状态` 标了「废弃」的记录永不提交；轨迹（≤27MB）与录屏（≤500MB）
在建单前先上传，录屏拿到对象存储链接再写进 `a_screencast` / `b_screencast`。
`--delay` 是 `--interval` 的旧叫法，两者同义（默认 10 秒）；要退回提一条等一条的旧行为加 `--poll`
（`--poll-timeout` 是单条等待上限）。整批提完脚本自己等结论、核查并处理返修，平台结论晚到
再用 `audit --execute --confirm AUDIT`（或 `sync-status --execute`）补一遍。
备注只在本地结果表留档，建单不带 `remark` 字段，别把备注里的内容送上平台。
同一仓库的近似题先提交的当基准，后提交的会被规则 C 判废弃且不可返修，所以近似题要
挑差异最大的那一条先提。`preview` 与 `submit` 都会先跑一遍本地闸门，没过的记录直接跳过并列原因；
结果表里已经有提交状态的编号冻结，不会再被重录或重写。

## 每条任务目录里要准备的文件

| 文件 | 谁写 | 内容 |
|---|---|---|
| `verify/recording-plan.json` | 跑题前写 | `serve_cmd`（支持 `{port}` 占位）、`url`、`steps`（1~2 步演示动作） |
| `verify/round-1.reason.json` | 读完轨迹与产物 diff 后写 | `结论`、`理由`、`备注`、`依据`；平台允许 200 到 500 汉字，本 skill 目标 200 到 260 汉字，复杂题最多写到约 280，只写模型运行差异 |
| `verify/round-1.audit-<SIDE>.json` | 这一侧推完立刻跑 `gsb_acceptance.py audit` | 提示词拆成的需求点 × 代码核对：每条需求落到「做到 / 有问题 / 看不出来」并记下命中的文件名；代码层能定论的点直接下结论，不必起服务 |
| `verify/round-1.acceptance-<SIDE>.json` | 代码层看不出问题时跑 `gsb_acceptance.py accept` | 起服务后用无头浏览器按需求点走的动作与观察（静默跑，只留结构化记录）；自动挂在「这一侧推完」之后，不等另一侧 |
| `verify/round-1.integrity.json` | 读完这一侧的需求点核对与页面观察后写 | A / B 各一份 `打分`（1 到 5）与 `描述`（80 到 260 汉字，通常两句话）；**描述要像验收人写的一段话**：一句结论带出主体，再顺着题面的需求点说做成什么样、带上跑出来的具体值（「撤销后按钮计数从 2 个回落到 1 个」），非 5 分再补一句「问题出在哪次改动 / 哪个文件、什么条件、用户看到什么」；5 分带 `核对依据` 与至少三类 `反例`，非 5 分带 `触发节点` / `实际行为` / `后果`，且缺口要写进描述正文；**5 分表示挑不出毛病，描述里不许出现缺口**，反例里有不好的证据就往下调档；默认 4 分是上限，有证据就把分往下压；不许出现「改动落在」「触发点在」「反例」「这一侧」这类内部核对格式，不许写探针动作原文（清掉浏览器存储再进页面），也不许露出验收方式（代码、读代码、无头浏览器、模拟点击、点了一遍）或「首先/此外/整体来看」这类 AI 腔（写法与正反例见 [references/integrity-samples.md](references/integrity-samples.md)） |
| `verify/round-1.integrity-review.json` | `gsb_integrity.py review --execute` 写 | 完整性描述的逐句复核结果，可疑句必须为 0 才允许写表与提交 |
| `verify/round-1.same-adversarial.json` | `gsb_reason.py adversarial --execute` 写 | 判 Same 的独立复核结果（判定、说明、用到的锚点），判定不是"确实等价"就拦住 |
| `verify/round-1.reason-review.json` | `gsb_reason.py review --execute` 写 | 逐句复核结果，可疑句必须为 0 才允许写表与提交 |
| `verify/round-1.meta.json`（可选） | 按题判定 | `任务难度` + `判定依据`、`语言/框架` 等，用来覆盖父目录 `gsb-project-profile.json` 的默认值。模型不从 meta 覆盖，新的固定口径是两侧都用 `auto_model/urm`（B 侧自 2026-09-30 起随 `ark/urm-03` 暂不可用改回）。`难度特征` / `地狱特征`（「特征名: 题面原句」，受闸类型两项、`地狱` 两项）只在出题阶段当闸用，生产阶段用来支撑 `gsb_result.py difficulty --verbose` 的展示与填值建议，写不写都不影响落表，见「难度判定」一节 |

判 `Same` 的记录还必须在 `round-1.reason.json` 里带 `Same核查`（`需求覆盖` / `可运行性` /
`改动质量` / `过程` 四项，每项 ≥30 汉字、合计 ≥120，至少两项落到锚点里的具体对象）；
复核与人工判断不一致时用 `gsb_reason.py confirm-same --execute` 写 `runs/same-approved.json` 留痕。

`pipeline` 每跑完一条会顺手写 `runs/reason-todo.json`，`gsb_reason.py todo --execute`
也能单独刷：分 `missing`（还没写）、`stale`（事实卡缺或过期）、`blocked`（写了但被闸门拦下）
三类，写文案时从这里开始，不用自己数。已提交冻结的记录不在里面。

结果表里的 `环境可复现等级` 是平台 `select`，只收 `无外部依赖` /
`有外部依赖，未容器化` / `已容器化，可一键起环境` 三个值，**由仓库实际内容判定，不许凭印象填**：

```bash
# 有 compose（且带 service）→ 已容器化，可一键起环境；否则按外部服务依赖分档
python3 scripts/gsb_result.py profile --parent "$PARENT" --detect --execute
```

`append` 会在这一列缺失时自动判定后写入，`validate` 会把取值不合法、或与仓库对不上的值拦下来。
判定规则与依据示例见 [references/result-workbook.md](references/result-workbook.md) 的「环境可复现等级怎么判」。

录屏方案示例：

```json
{
  "serve_cmd": "npm run dev -- --port {port}",
  "url": "http://127.0.0.1:{port}/",
  "steps": [
    {"action": "wait_for", "selector": "#app"},
    {"action": "click", "selector": "text=收藏"}
  ]
}
```

## 硬规则

闸门都在脚本里，命中就停，不要绕过。详细口径见对应 reference。

| 闸门 | 由谁拦 | 拦什么 |
|---|---|---|
| 同基准提交 | `gsb_runner.py` seed/push | 两侧 HEAD 不等于 `base_commit`、工作区不干净；零改动按无效轮重跑 |
| 同提示词 / 同 Harness / 分侧模型 | `gsb_runner.py` run、`gsb_result.py validate` | 提示词逐字取自工作簿同一行；两侧使用同一个跑题镜像 `adminfather/benzhi-claude-code2:20260919`、网关 `https://llm2.jzxhnh.com` 与同一个 `claude --version`，新跑模型两侧固定为 `auto_model/urm`（2026-09-30 起 B 侧随 `ark/urm-03` 暂不可用改回）；容器实际模型和轨迹里的模型必须与这一侧记录一致。历史记录按当时实际模型提交，B 侧跑过的 `ark/urm-03` 不追认新默认值 |
| 跑前 T2 资产 | `gsb_runner.py` preflight | 仓库自带 `.agents/skills`、`.claude`、`.codex` 或 `CLAUDE.md` 时先停；这些内容一旦被模型读取，平台按 T2 skill/memory 作弊判不可返修。确认要排查才加 `--allow-t2-assets` |
| 轨迹 T2 早拦 | `gsb_runner.py` trace_safety_problems | 收轨迹后、commit 前扫 skill 路径读取与先验知识自述；命中按 model 风险重跑，不进录屏、不提交 |
| 容器现场干净 | `gsb_runner.py` run_attempt | 每次 attempt 先归档旧证据，再 `docker rm -f` 删除整只同侧容器，重铺工作区后新建容器；旧 `claude`、`node`、`vite`、端口监听与内存代码都不可能跨轮保留。起跑后仍检查 `/home/node/.claude/projects`、`shell-snapshots`、`todos` 与 `/tmp`，作为发现外部复用容器的双保险 |
| 提交先于录屏 | `gsb_runner.py collect` | 先推产物快照再做装依赖与录屏，构建产物不许进 commit |
| 两侧都落地才推 | `gsb_runner.py` flush | 单侧跑完只落本地提交（状态 `ready`），等对侧也落地才一次推两侧；远端是同仓库公开分支、容器能匿名访问，先推会让还在跑的那侧读到对面答案。对侧已废掉时用 `push --execute --confirm PUSH` 显式放行 |
| 产物体积 | `gsb_runner.py` push | 排除依赖/工具目录与压缩包后，暂存变更超过 200 个文件或 50 MB 判 `too_large`，不提交不推送，报出来重跑 |
| 父提交校验 | `gsb_runner.py` push、`gsb_result.py validate` | 产物快照的父提交必须等于初始环境快照，本地仓库能核就核 |
| 配对推进（同一条数据的 A/B 一起跑） | `gsb_runner.py run_batch` 的 `unit_priority` | 起谁不按队列数组次序，按「配对优先 + 少重试优先 + 编号升序 + A 在 B 前」现算：某道题已有一侧在跑/落地时，它的另一侧排在新题前面。第一条数据在 `max(A,B)` 的时间就凑齐两侧进下游，不用等整批；晚间避让后的补平由这条规则天然完成，不再抢某一侧。2026-10-02 前是 `queue.rotate()` 扫队列 + 20:00 后优先挑某侧，实测把同一道题的 A/B 拆散（ft10054 五个在跑的侧分属五道题、0 对完整数据） |
| 并发与预算 | `gsb_runner.py run` | claude 容器整机默认 5，两侧同模型后不再按侧拆额度；账号级实测硬上限 6，整机保留 1 路余量。任务按上面的配对优先级起跑（同档按编号升序）。两侧同一个模型时，模型组 TPM/504 与账号级 `max_parallel_requests` 都按整机降档（`SIDES_SHARE_MODEL`，不再只压撞上的那一侧），稳定后整机恢复；只有两侧真用不同模型时才保留「只降对应侧」。限流连续重试进入 `gateway_wait`，释放本地模型槽位但保留当前 Claude 进程、容器和现场；探活连续通过后重新申请槽位继续观察，不从头重跑；单次等待最多 30 分钟、单次尝试累计最多 45 分钟，等待不计入模型执行预算；有效模型尝试最多 3 次。实测容量见 [references/run-and-retry.md](references/run-and-retry.md)；单侧 75 分钟、整批 7 小时、一轮 60 分钟（重试同额）、空闲 8 分钟判真实卡住；超时转 `deferred` 用 `resume` 补；放大默认预算会打警告。撞满一轮上限时若这一侧还在出进展（空闲 ≤180 秒）给一次 15 分钟宽限再等；掐掉残留后等 8 秒重读一次流，出现网关现场就把 `model` 归类修正成 `throttle`/`infra` |
| 限流 / 网关压力降并发 | `gsb_runner.py run` | 网关 429 / `max_parallel_requests` / TPM 打满，**以及网关自己吐的 5xx**（`"error_status":5xx`、502/503/504）都判 `throttle`：整机并发降一档后按档位放大退避重排，不冻整批、不算模型失败；**同一波抖动 `DOWNGRADE_DEDUP_SECONDS`（120 秒）内只扣一档**，5xx / unknown / infra 这类证据最多降到 `AUTO_SOFT_FLOOR`（**3**，2026-09-30 从 2 抬高：实测并发 3/4/5 的成功率是 57%/53%/55%、每小时重试 17.6/17.0/21.5，降并发既没提高成功率也没减轻网关压力，只是少跑一路），只有 `max_parallel_requests` / rate limit / TPM / 探针直接报限流才允许降到 1。档位落在整机共享的 `~/.codex/cc-gsb-create/runtime/gateway-pressure-*.json`，项目目录下镜像一份供 `status` 看。**爬回来有三条通道**（2026-09-30 二次调整）：① 稳定窗口（`AUTO_RAMP_STABLE_SECONDS` 300 秒）里成功 1 个侧；② 降档期每 5 分钟一次真实生成健康探针，连续 3 次通过 +1（探针失败只清计数、不降档）；③ 降档满 20 分钟**冲顶试探**——直接送回满档跑 5 分钟观察窗，窗内撞限流退回试探前档位且不叠加进生产降档，失败后退避 40 分钟再试。三条都受 `AUTO_RAMP_COOLDOWN_SECONDS`（300 秒）约束；网关自己的 5xx 只降档、不清稳定窗口与成功计数，只有并发类限流才清零；网关从断连恢复后不再顺手降一档 |
| 卡住判定只看进展 | `gsb_runner.py wait_side` | `api_retry` 预算按「距上次落地动作之后的连续重试」算；只要还在出 assistant/tool_use/result 就不熔断。**越过 8 分钟卡住阈值时，只要网关还在重试就不掐**（2026-09-30 定）：保护窗从 180 秒抬到 `GATEWAY_SIGNAL_GRACE_SECONDS`（900 秒），并按「最近一次重试间隔 × 3」跟着退避节奏放宽，封顶 1 小时；只有「既没有重试/限流信号、也没有任何输出」才判真卡住。依据：wx10005 有 15 轮被判卡住掐掉，全部处于重试中，被杀那一刻 `last_retry_age` 恰好 180.1/180.2 秒；13 个被掐的侧里 7 个下次重跑就成功，等于每次白扔 17~39 分钟。被保护时日志每 5 分钟打一条「已超卡住阈值…继续等它自己恢复」，可用来核对救回了多少次 |
| 网关不可用 | `gsb_runner.py run` | 真·断网（TLS / DNS / 连接被拒 / 401）才暂停开新轮：先降一档并发，探活 45 秒一次、**发一次真实生成**、连续 2 次通过才算恢复且恢复时再降一档，最多冻 10 分钟；到点继续排队，不把剩下的侧一次性 `deferred` |
| 整机额度共享 | `gsb_runner.py run` | `base_parallel` 由整机定：`--machine-parallel`（批次用 `--parallel` 下发）写进整机政策 `~/.codex/cc-gsb-create/runtime/machine-parallel.json`，优先于档位快照里的值，持有旧内存值的进程也覆盖不回去；所有进程在同一份档位文件与共享槽位目录里抢整机额度——同一把 key 的并发不由各项目自己传 2 或 3 决定 |
| 单实例 | `gsb_recorder.py run`、`gsb_supervise.py` | 录屏与守护各有 `runs/recorder.lock` / `runs/supervise.lock`，第二个进程直接退出（确要并行加 `--allow-concurrent`） |
| 录屏体检 | `gsb_recorder.py doctor` | 默认 headless PTY 只查 ffmpeg / playwright / PTY；显式 `--terminal-capture window` 时才查 Terminal 开窗、屏幕录制权限与屏幕状态，`run --execute` 前自动跑 |
| 录屏两段齐全 | `gsb_recorder.py check` | 服务起得来必须有页面段；启动段要录到就绪那一刻且不少于 8 秒；超 90 秒压段不丢段；setup 没过（装依赖/构建没跑通）算无效录屏、自动补录最多 3 次，产物起不来则照实录进理由 |
| 录屏可复现 | `gsb_recorder.py run` | 只起服务、只点界面，不改代码不改配置；失败不覆盖已有合格录屏，现场落 `attempts/` |
| 环境噪声 | `gsb_reason.py check` | 动手改代码前反复撞网络/依赖报错、或 setup 没过：这条按无效轮重跑，不写理由 |
| 证据指纹 | `gsb_reason.py check`、`gsb_result.py validate` | 轨迹、产物 commit、启动结果、录屏分段变过就先重跑 `gsb_facts.py --execute` |
| 证据锚点 | `gsb_reason.py check` | `facts.json` 的 `anchors`（`A.diff` / `A.trace` / `A.startup`）是唯一素材清单，`reason.json` 必须写 `依据`；理由里的文件名与命令在引用的锚点里找不到就拦 |
| 不许编造 | `gsb_reason.py check` | 说某侧跑过某条验证命令要有这条命令且不是报错退出；文件、报错原文、文件数与用例数要对得上；某侧起不来必须写到 |
| 轨迹相关描述以原始轨迹为准 | `gsb_reason.py check`、`gsb_reason.py review`、`gsb_submit.py` | 与轨迹有关的每一句（做了什么、跑过哪条命令、结果如何、卡在哪、返工过没有）都要以 `traces/<侧>/round-1.jsonl` 的 `tool_use` / `tool_result` 原文逐句回查；`facts.json` 与 brief 只用于定位，不能替代原轨迹。轨迹里没有的不许推测补写，轨迹里是失败的不许写成通过。平台按 G6「理由与轨迹对不上」拿轨迹逐条核，本地先对账命令、文件、报错与启动结论，逐句复核再抓一遍与轨迹矛盾的叙述 |
| 过程叙述像验收人写 | `gsb_reason.py review`、人工复核 | 过程段只保留能影响 GSB 判断的一到三个事件，按自然时间顺序写，不写成「过程上 A……B……」、命令清单或工具日志摘要；避免 A/B 逐句对仗和统计式收口，也不得用分析器口吻掩盖轨迹里没有的过程。 |
| 过程句不许套模板 | `gsb_reason.py check` | 模板腔句式（「X 的验证命令第一次没过，改完 Y 之后才通过」「把 X 改完才让那条验证命令通过」等）逐句抓；批级再按骨架归一化比对，两条以上共用同一骨架（只换文件名）就拦下来。写之前先看 `gsb_reason.py digest` 的原始事件。 |
| 改动次数不许写 | `gsb_reason.py check`、`gsb_reason.py review` | 「同一个文件改了 3 次」「某处返工两次」「验证第 2 次才通过」这类计数只能对着轨迹数出来，人看两个提交时不知道；`EDIT_COUNT_PATTERNS` 直接拦，改成「反复改同一个文件」「第一次报错、后来重新跑通」这类行为描述 |
| 过程句必须绑定轨迹 | `gsb_reason.py check`、`gsb_submit.py` | 理由里有过程句却没有 `过程依据`（schema v1）直接拦；跑 `bind-process --execute` 生成绑定，事件不存在、侧别不符、与成功/失败结果对不上都会报出来。绑定按「侧 + 事件ID」解析，两侧 ID 撞车也不会串。 |
| 实际过程问题必须写 | `gsb_reason.py check` | 事实里存在验证首次失败、反复改同一处或报错后处理时，对应侧过程句必须写出这段经过；只写静态产物差异会拦下 |
| 不暴露运行记录分析 | `gsb_reason.py check`、`gsb_reason.py review` | 理由不能出现轨迹、日志、运行记录、执行记录、工具记录、从记录分析、过程上、过程分析这类口径；过程事实只能写成模型当时先做什么、结果怎样 |
| 场外环境不写 | `gsb_reason.py check`、`gsb_reason.py review`、`gsb_submit.py` | 理由里不许出现录屏与验收现场（录屏、录制、分辨率、演示步骤、页面无报错），也不许出现验收人自己在本地做的验证：本地跑测试、临时校验或复现脚本、没提交进 git 的脚本、在宿主机上起服务实测的结果。这些是场外环境的动作，不是 A、B 两次模型运行的差异；备注是本地留档，不受这条限制 |
| 理由口径 | `gsb_reason.py check` | 平台允许 200 到 500 汉字，本 skill 目标 200 到 260、复杂题最多约 280；不写录屏读数、机械统计、改动次数、增删行数、退出码、网络与依赖现场、harness 词；初始环境问题一条都不写；开头不指代题目，收尾写比较结果而不是判给谁；**验证结论要和轨迹对得上**（写某侧「一次通过」，那侧第一次就得真是跑通的，见 `brief` 的「验证过程」），这条硬拦 |
| G5 过程覆盖 | `gsb_reason.py check`、`gsb_reason.py coverage` | A、B 两侧都要有真实过程句，并至少有一处客观后果；`coverage` 留档存在时，再按每侧 WHEN／WHAT／IMPACT 硬拦。以前只提示、靠平台翻转，实测 30 条命中过程覆盖、15 条缺少后果，改为生成阶段补证据 |
| 平台既有文本查重 | `gsb_submit.py preview/submit/fix` | 每次调用都重拉当前账号已交付与在途记录的列表（**不许再用 TTL 命中就返回旧缓存**——滚动提交是一条条建单，几分钟前刚交付的同批记录必须在索引里），详情按 status / current_version 复用。**改得动的两段硬拦、改不动的只预警**：GSB 理由与 A/B 完整性描述命中 G10 / G12 阈值时不进提交队列（`platform_similarity_problems`）；题面命中规则 A/C 阈值时只出 `平台查重预警`（`platform_prompt_similarity_warnings`）——题面要与轨迹逐字一致（G4），提交时改不了，拦下来只会把这条拖到超时废弃。阈值取平台实测触发点再紧一档（题面 13.4% 就判 A-5 作废、理由 7.7%、描述 12.7%，公共块 13 字上下就判），定义在 `PLATFORM_DEDUP_FIELDS`。`dedup-index` 看缓存状态，离线排查才加 `--skip-platform-dedup` |
| 平台批量打回经验 | `gsb_reason.py check`、`gsb_reason.py review`、`gsb_integrity.py check`、`gsb_submit.py` | 逐题写，不许套批量模板：平台 A-5 / B-5「公共长片段（套模板）」的触发点比想象低得多——2026-10-05 ft10060 实测理由在 7.7%、描述在 12.7%、题面在 13.4% 上就被判重，公共块只有 13 字上下。本地门槛同步收紧：理由公共块 ≥12 字且 ≥8 汉字、或相似度 ≥7%；描述公共块 ≥12 字。**批级比对的参照物要含已提交记录**（`cmd_check` 把 frozen 的也放进去，只是不当被检对象，并且批级比对按整批算、不看 `--range`），否则前几条一建单后面的理由/描述就在盲写。G5 要求每侧交代触发点、实际行为和客观后果，不能只写功能概括，也不许把七八条规则用逗号串成一长句清单；G14 要求 GSB 理由与完整性描述对同一缺陷口径一致，不能一边写“按钮不同步”一边写“已同步”，也不能把同一件事在理由与描述里写成相反的归属（理由说 A 的页面只按统一结论渲染、描述说 A 的页面还各拼一遍，就是这条）；G6 写到文件或命令时必须与轨迹逐项对上，漏写实际改过的关键文件也会打回 |
| 两侧不许都给满分 | `gsb_integrity.py check`、`gsb_result.py validate`、`gsb_submit.py preview/submit` | 平台 G18 按「当日两侧满分占比超过 10%」把整条作废（2026-10-01 实测：当天 29 条提交里 5 条两侧满分＝17.2%，其中 3 条被整条丢掉，而且作废的也照样进当天分母，越堆越难翻身）。已经跑完的数据不能因为打分方式丢，所以**产出两侧都是满分是不允许的**：走到 5/5 时必须回到本条自己的轨迹与产物里找一处有证据的小缺口，按档位表把较弱那一侧记 4 分并在那格点名文件、命令或实测值；实在两边都挑不出缺口，也要把两侧做法上的真实差异（谁在哪一步更稳、更省事、边界更全）写实，取其一记 4 分。`pair_problems` 直接把 5/5 拦成问题，改到 4 分才放行 |
| 返修分流 | `gsb_submit.py audit/fix` | 返修按规则分三路：**G5「过程与产物未同时覆盖」先原样重提一次**，同一条文案被这条连拒两次才改判「改写」；**G6「理由与轨迹对不上」直接改写**；**G12「完整性描述重复」直接改写**，原样重提不可能改变与已有数据的相似度。2026-09-26 实测中 5 条 G5 只有 2 条一次重提通过，另外 3 条必须按 `digest` 补真实失败与返工事件后改写。「改写」类如果表里文案与平台上被拒的那份一字不差，`fix` 直接停下报 `need-rewrite`，不发这个 PUT |
| 同源题防 G12 | `gsb_integrity.py check`、`gsb_submit.py` | 同一仓库里会同时出现功能题、重构题或缺陷题，描述同一业务对象时不能共用一套句式。**已交付记录也要当参照物**：`gsb_integrity.py check` 的批级比对按整批算（不管 `--range` 只查了哪几条），已提交的文本进比对池但只作参照，报出来的问题只要求还没提交的那条改写。提醒、排序、阶段流转等同主题的记录要分别写这一条自己的用户结果、边界行为和实测值；像「问题出在 X 的表头：清单同时挂了状态与当前状态两列，两列的值一样，一行里看着重复」这种缺口句式只换文件名/列名，平台按 B-5 公共长片段直接判重复。G12 被点名后直接改对应 A/B 完整性描述，不要原样重提 |
| 题面不许共用样板句（规则 A） | `gsb_submit.py preview/submit` 的 `平台查重预警`、`gsb_prompt_create` 的跨目录防撞 | 平台会把题面本身与已交付数据比：**A-5 公共长片段一旦命中就判「题目重复、整条作废」，改措辞无效**（2026-10-05 ft10060 实测两条题面共用一段 45 字收尾样板「必须同源。要求同时改到两个技术面：外层的交互动作与内层的数据读写，任何一边漏了都不算修好。」，本地口径相似度 20.6%、平台判 13.4% 就作废）。提交时会出 `平台查重预警`（阈值 18%，比实测紧一档），但**预警不是可执行的**：题面必须与轨迹逐字一致，改不了，只能盯这一条的结果。所以真正要防的是出题那一步——同一批的题面逐条换收尾与提法，别让「必须同源」「两个技术面」这类样板句在两条里原样出现。平台上另有独立的「雷同题库（常见小应用）」检查，命中同样不可返修——出题时就别往待办清单、计算器这类公共小应用形状上靠 |
| Same 兜底 | `gsb_reason.py check`、`gsb_result.py validate`、`gsb_submit.py preview/submit` | Same 至少 260 汉字、点到两处具体对象、收尾写明为什么分不出高下；必须带 `Same核查` 四角度留痕（每项 ≥30 汉字、合计 ≥120、至少两项落到锚点对象）；必须过 `adversarial` 独立复核，判定"确有差异"或模型不可用都拦，人工确认写 `runs/same-approved.json`；整批 Same 超过一半直接拦（提交链路整批停下不建单），超过三成给提示 |
| 逐句复核 | `gsb_reason.py review`、`gsb_result.py validate`、`gsb_submit.py` | 抓第一人称、核对动作、演示过程与素材外的具体对象，落 `round-1.reason-review.json`；可疑句不为 0 不许写表、不许提交 |
| 交付完整性 | `gsb_integrity.py check`、`gsb_result.py validate`、`gsb_submit.py` | A / B 两侧缺失或打分不在 1 到 5、描述不在 80 到 260 汉字、非 5 分那一处问题没点名文件/命令/报错原文/实测数值、5 分整段没有任何实测数值或文件名、出现录屏与验收现场口径，都拦 |
| 完整性评分硬上限 | `gsb_integrity.py check`、`gsb_result.py validate`、`gsb_submit.py` | 界面起不来、页面空白或最终构建不通过，最高 3 分，没有可用主流程时优先 2 分，并必须在对应侧描述正文里写明失败；提示词明确要求没有实现，最高 3 分。缺项要写进同侧 `未实现需求`；验收代码核对有“没有命中”时也会提示确认并降分 |
| 运行失败必须写入理由 | `gsb_reason.py check`、`gsb_integrity.py check` | 最终构建失败时，对应侧 GSB 理由要写出构建/编译失败对比较的影响；启动失败或页面空白本来就必须写。两处都不许暴露成“从轨迹/日志分析得出” |
| 完整性描述要像人话 | `gsb_integrity.py check`、`gsb_integrity.py review` | 描述里出现「改动落在 / 落点是 / 触发点在 / 实际行为是 / 后果是 / 反例 / 逐条核对 / 核对依据 / 本侧 / 该侧 / 这一侧 / 那一侧」这类内部核对格式，直接拦 |
| 完整性描述不露验收方式 | `gsb_integrity.py check`、`gsb_integrity.py review` | 出现「代码 / 源码 / 静态分析 / 读代码 / 无头浏览器 / 起了服务 / 模拟点击 / 点了一遍 / 走了一遍」这类词直接拦：描述只写产品事实，不写我们是怎么查出来的 |
| 完整性描述不许 AI 腔 | `gsb_integrity.py check`、`gsb_integrity.py review` | 出现「首先 / 其次 / 此外 / 与此同时 / 综上所述 / 整体来看 / 可以看出 / 值得注意 / 旨在 / 极大地 / 显著提升 / 很好地 / 流畅 / 完善 / 丰富 / 良好 / 不仅」这类词直接拦，换成人话 |
| 完整性描述不把「这条」当主语 | `gsb_integrity.py check`、`gsb_integrity.py review` | 出现「这条 / 这一版 / 这份交付 / 这一条」当主语，或拟人化比喻（落脚处、找到归宿）直接拦；写成「调好的效果现在存得住：侧栏把整组参数收成卡片」 |
| 完整性描述不写跨机器场景 | `gsb_integrity.py check`、`gsb_integrity.py review` | 出现「别人电脑 / 别的机器 / 换台机器 / 发给同事 / 同行打开」直接拦：我们只验过这条链接在本机重新打开的结果，写成「重新打开那条链接，看到的还是同一张作品」 |
| 完整性验收代码优先 | `gsb_acceptance.py audit`、`gsb_acceptance.py accept` | 先按提示词逐条对代码，代码层能定论的不起服务；看不出问题的才起服务、用无头浏览器按点验；每侧推完就做这一侧，不等另一侧 |
| 完整性描述不抄探针脚本 | `gsb_integrity.py check`、`gsb_integrity.py review` | 出现探针的动作原文（清掉浏览器存储再进页面这类）直接拦；换成用户视角的结果——「重新打开后目录照常展开」 |
| 完整性描述不写核对清单 | `gsb_integrity.py check`、`gsb_integrity.py review` | 出现「端口正常监听 / 返回码 / 连点两次 / 空态触发检测 / 探针 / 复测」这些我们探针的检查项，或者把核对场景列成一串（刷新重进、重复操作、空态……），直接拦；场景要写成「在什么条件下、用户看到什么」 |
| 完整性描述只写交付 | `gsb_integrity.py check`、`gsb_integrity.py review` | 出现「它最后写成 / 宣称 / 自己写了…跑过 / 真跑过 / 跑过一遍 / 验证 / 复核 / 没有在页面上点过 / 可复核 / 还没被确认 / 只停在逐行看代码」这类过程口径，直接拦；这一段只评交付本身 |
| 完整性描述收尾不许套模板 | `gsb_integrity.py check` | 收尾反复用「漏做或做偏的地方没有看到」这类同一句结论，或者一列里多条用同一句收尾，直接拦；收尾要跟着这一条的内容写，或者不写结论句 |
| 完整性描述按样例写 | `gsb_integrity.py check`、逐句复核 | 一句结论 + 顺着需求点说做成什么样 + （非 5 分）问题出在哪次改动 / 哪个文件、什么条件、用户看到什么；**做到的点不必点文件，只有问题句没点名文件、命令、报错原文或实测数值才会被拦**；通篇复述题面（「题目要的……」「应该……」）或只罗列产物证据的退回重写（正反例见 [references/integrity-samples.md](references/integrity-samples.md)） |
| 5 分要克制 | `gsb_integrity.py check` | 一列里 5 分占比超过四成给提示；5 分的反例观察里出现「没有变化 / 报错 / 失败 / 无法」这类信号，或反例期间控制台有报错，提示回头按档位表往下调 |
| 打分与描述要对得上 | `gsb_integrity.py check`、逐句复核 | 5 分的描述里出现「缺口 / 问题出在 / 没做到 / 没实现」这类说法直接拦（5 分＝挑不出毛病）；非 5 分的描述里一处缺口都没点出同样拦 |
| 5 分先做反例 | `gsb_integrity.py check` | 打 5 分必须留至少三类反例（场景 / 动作 / 观察）与至少两条核对依据；反例不足、只写「没问题」都不给过 |
| 完整性与理由不重复（G12 本地口径） | `gsb_integrity.py check`、`gsb_submit.py` | 与同一条 GSB 理由的公共块 >= 16 字直接拦（严禁照抄对比文案）；A 与 B 两侧描述的公共块 >= 24 字直接拦、12 到 23 字提示；公共块里至少要有 6 个汉字（纯文件名与命令不算重复）；同一列句首前 6 字雷同或整句重复也拦 |
| 完整性与结论不自相矛盾 | `gsb_integrity.py check` | 结论判 A 更好但 A 的完整性分低于 B、或判 Same 而两侧分差 >= 2，给提示要求核对 |
| 难度（G16 / G17） | 生产阶段**无人拦**（2026-09-30 起） | 题面难度只在出题阶段校验（`$gsb-prompt-create` 的 `check_prompt_g16.py`）。生产阶段跑题、写表、建单都不再因题面难度停人：`gsb_runner.py` 只把结果写进 `runs/preflight-difficulty.json` 并打印一行提示（`--allow-thin-difficulty` 已成空操作），`gsb_result.py` / `gsb_submit.py` 只保留填值建议。`任务难度` 仍须是 `困难` / `地狱` 之一，取值非法照样拦 |
| 提交前复检 | `gsb_submit.py preview/submit` | 走同一套本地闸门，没过的记录不建单 |
| 滚动模式即时提交 | `gsb_flow.py run --auto-submit` | 默认 `--submit-policy immediate`：一条数据本地闸门全过就立刻建单，不看账号窗口容量、不等前一批出结论（平台会拒收产出很久才提交的数据）。`--submit-window` / `--probe-count` 只在 `--submit-policy windowed` 下生效，单独传这两个参数不再把整批切回慢口径 |
| 提交时效 G15 | `gsb_common.py` 的 `trace_end_time` / `production_time` / `submit_deadline`，`gsb_flow.py`、`gsb_submit.py preview/submit` | 产出时间取 A / B 两侧轨迹较晚的收尾时间（尾部无时间戳的记录不算）：20:00 前产出当天 20:00 前必须提交，20:00 及以后顺延次日 14:00，超时直接废弃、不可返修（2026-10-01 实测 69 条判词 0 反例）。提交队列按最早截止优先；**已超截止的默认拦下不提交**（`--allow-late-submit` 才放行），`--deadline-buffer-minutes`（默认 15）控制临期提示 |
| 晚间收尾避让 | `gsb_runner.py run/pipeline` | `--evening-guard` 默认开：预计落在 `[截止-75 分钟, 截止)` 收尾的侧压到截止之后再起（**只压这一对里较晚起跑的那一侧**，对侧照跑），让整条落到次日 14:00 窗口；两侧都没起跑时放 `--evening-hold-side` 先跑，只剩一侧时压的就是它。`--evening-cutoff` / `--evening-margin-minutes` / `--evening-estimate-minutes` 可调，`--no-evening-guard` 关掉 |
| 过截止后补平 | `gsb_runner.py run/pipeline` | `--evening-catchup` 默认开：过了当日截止以后，原来被压住的那一侧按**配对优先级**先补——**A 收一个就补一个落下的 B**（同一道题的另一侧），已经跑上的 A 照常跑完，不再抢某一侧插队；`--no-evening-catchup` 只关播报，配对行为不变。心跳 `catch_up` 可见此刻哪一侧落后 |
| 即时提交止损给临期让路 | `gsb_flow.py _qc_brake` | 终态打回过半本该停手，但这批里有离截止只剩 `--qc-brake-holdoff-minutes`（默认 90）分钟的记录时降级成预警、只放行临期那几条并写 `qc_brake_holdoff` 留痕：截止窗口里不提交是必废，提交还有机会 |
| 错过截止以后重跑单侧解套 | `gsb_flow.py rescue`、`gsb_runner.py --side`、`gsb_result.py drop` | 截止只看较晚那一侧，**只重跑一侧**就能把产出时间挪进下一个窗口（20:00 后重跑 → 次日 14:00）。`rescue` 先归档旧理由与完整性描述（`.prev-<时间戳>`）、删复核文件、摘掉结果表那行，再 `--rerun --side` 重跑这一侧并重录屏/重验收/重出事实卡；平台上已有单、结果表已标废弃（判废弃是终态，不重跑不重出题）、两侧未齐、还没过截止（`--force` 可越过）、现在跑仍在同一当日窗口且来不及（`--wait-until-cutoff` / `--allow-tight-deadline`）都会被拦下 |
| 交付完才收工 | `gsb_flow.py run_flow` | 收工条件只有三个：整批都建过单/落到终态（写 `stop.json: 全部交付完成`）、`--max-hours` 到顶、平台侧触发止损。**"连续几轮没进展"不再是退出理由**：只剩 `blocked_author` 时 flow 保持在线，按 `--idle-poll-seconds`（默认 300 秒）放慢轮询，并把 `未交付` / `等作者` / 下一步写进 `runs/flow/waiting.json`；producer 死了会补起（`--producer-revives`，默认 3）。老口径要显式加 `--idle-exit-cycles N`。**被判废弃的记录是终态，算「已交付」**（`derive_phase` → `abandoned`），不换题、不重新出提示词、不重跑 |
| 看门狗兜底（自动挂） | `gsb_flow.py cmd_run`、`gsb_watchdog.py` | `gsb_flow.py run/resume --execute` 拿到锁后自动 detach 一个常驻看门狗（`--watchdog-interval` 默认 600 秒，`--watchdog-max-hours` 默认 max(72, flow 的 --max-hours × 2)，`--no-auto-watchdog` 关掉）；已有活着的看门狗或存在 `runs/flow/watchdog.pause` 时跳过，不重复挂。看门狗本身：还有没交付的数据、flow 不在跑（锁里的 pid 已死或没有锁）时，按 `runs/flow/flow-args.json` 记的原命令行把 flow 拉起来，复活次数与命令写 `runs/flow/watchdog.json`、流水写 `runs/flow/watchdog.log`；只在「flow 不在跑 + 还有未交付」时动手，默认 `--max-revives 50` / `--cooldown-seconds 60`；flow 活着但 `--stale-minutes`（默认 45）没有活动只报 `flow-stalled`，加 `--restart-stalled` 才收掉旧进程；**整批交付完（或到自己的 --max-hours）它自己退出**。默认 dry-run，写操作要 `--execute --confirm WATCHDOG`；彻底停一批用 `gsb_watchdog.py pause/resume`。**平台上判废弃的记录在 `未交付` 之外**（输出里的 `废弃` 字段），看门狗不会因为它们重新出题重跑 |
| 即时提交止损 | `gsb_flow.py _qc_brake` | 即时提交只看平台真结论止损：终态样本攒到 `--qc-brake-min-settled`（默认 10）条后，打回达到一半就停止滚动并在日志里报出来；它不会因为“还在质检”把后面的数据压住，要关加 `--no-qc-brake` |
| 账号级 QC 背压 | `gsb_submit.py submit/fix/audit` | 同一账号只允许一个写平台调度器；按全账号在途质检和滚动时间窗暂停建单，默认最多 5 条在途、300 秒最多 10 条；达到上限后降到 2 条以内才继续。探路未离开质检、单条 600 秒无变化或待质检超过 1800 秒都停止新增并报平台 ID |
| 批量质检止损 | `gsb_submit.py submit` | 探路后首批固定只提 10 条，等这 10 条出结论；打回 6 条及以上，或超时仍没有全部出结论，立即停止并输出 `质检预警`。只允许“全部出结论且打回不超过 5 条”继续；后续每 10 条仍按超过 50% 停止 |
| 提交后归口 | `gsb_submit.py audit`、`submit` 收口 | 整批提完统一核查：按平台规则码分成 `通过` / `可返修` / `不可返修` / `未出结论` 并回写 `提交状态`；`可返修` 的统一走 `fix` 并复查，`不可返修`（A / C / P1 / P3 / T2 / T3、平台废弃、本地废弃）一个 PUT 都不发，只列出来——其中平台上判废弃的是终态，不换题、不重新出提示词、不重跑（要补由用户明确决定：先清空该行 `提交状态` 再 `gsb_result.py drop` 摘掉它） |
| 冻结 | `gsb_recorder.py run`、`gsb_reason.py check`、`gsb_result.py validate` | 结果表里有提交状态的记录不再自动重录、重写、要求重跑事实卡；要改先清提交状态或显式 `--force` |

理由与备注的写作口径、口吻闸门与批级查重见
[references/gsb-reason.md](references/gsb-reason.md)；本轮新增了哪些闸门见
[CHANGELOG.md](CHANGELOG.md)。

## 细节放这里

- 目录、仓库、分支、工作簿口径与跳过规则：[references/layout-and-repos.md](references/layout-and-repos.md)
- 跑题调度、预算与熔断、心跳、无效轮重跑与重置：[references/run-and-retry.md](references/run-and-retry.md)
- 提交推送、产物快照与父提交校验：[references/artifact-and-push.md](references/artifact-and-push.md)
- 录屏三段式做法与 720p / 90 秒约束：[references/recording.md](references/recording.md)
- 项目级运行环境与 `.gsb-runtime` 契约：[references/project-runtime.md](references/project-runtime.md)
- 对比分析与 GSB 理由写法、风格闸门：[references/gsb-reason.md](references/gsb-reason.md)
- 交付完整性打分与描述的档位、反例前置与查重口径：[references/integrity-rubric.md](references/integrity-rubric.md)
- 交付完整性描述的正反例（甲方两份标准样例 + 本批次成品）：[references/integrity-samples.md](references/integrity-samples.md)
- 本地结果表字段契约：[references/result-workbook.md](references/result-workbook.md)
- 验收数据预览页与本地服务：[references/preview.md](references/preview.md)
- SOLO-QA GSB 提交接口、字段映射与质检规则码：[references/solo-qa-gsb-submit-api.md](references/solo-qa-gsb-submit-api.md)

## 自测

```bash
python3 -m pytest tests -q
```

改了脚本先跑它，再动真实数据。
