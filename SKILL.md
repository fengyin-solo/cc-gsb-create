---
name: cc-gsb-create
description: "CC 用户反馈 Pair-wise GSB 数据生产流水线：对父目录下每个任务目录，用 originA/workspaceA 与 originB/workspaceB 各起一个独立容器、用同一提示词只跑首轮，跑完把 A/B 产物分别提交推送到固定分支、校验产物快照的父提交，录制 720p 90 秒以内的启动与功能演示，再从过程与产物两方面对比写成 GSB 结论与理由，写入父目录的本地 Excel；无代码变更的轮次重跑，代码理解类任务跳过，不做修复轮、不提交平台。用于 GSB 标注项目的数据生产，不用于旧的五维满意度标注或通用代码评审。"
---

# CC GSB Pair-wise 数据生产

一条数据 = 一道题跑两次。A、B 用同一个提示词、同一个 Harness 与版本、同一台机器，
两个会话都只跑首轮，不做任何追加交互，也不存在修复轮。跑完把两次产物分别提交推送到
A、B 两条固定分支，各录一段 720p 90 秒以内的运行录屏，再从过程与产物两方面判断哪一次更好，
写成 GSB 结论与理由，最后落进父目录的本地结果表。

出题、建仓库、建 A/B 分支、生成提示词由 `$gsb-prompt-create` 完成，本 skill 从跑开始。

## 边界

- **代码理解类任务跳过**：不建容器、不跑、不录屏、不占结果表行，只在提示词工作簿的状态列留痕。
- **只跑首轮**：没有修复轮，不生成修复提示词，不存在第二轮。
- **没有任何代码变更的轮次不算有效数据**：重置工作区后重跑，同一侧最多 3 次，超过按异常报给用户。
- **产物快照必须推得上去**：push 之前预检、push 之后回读比对远端 SHA，失败就重试并报错。
- 结果表先落本地 Excel，轨迹与录屏先填本地绝对路径；提交时才把这两个文件传到平台换成平台链接。
- 录制与取证期间不改业务代码：装依赖、跑构建、起服务只产生被 `.gitignore` 覆盖的文件。
- **只有用户明确说「请帮我批量提交数据」才提交**，平时不自动提；提交走平台的 GSB 专用模块，
  不是旧的满意度表单，接口与字段口径见 [references/solo-qa-gsb-submit-api.md](references/solo-qa-gsb-submit-api.md)。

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

# 2) 跑 A / B：滚动调度，一轮一提交，全局同时跑 claude 的容器数不超过 6
python3 scripts/gsb_runner.py run --parent "$PARENT" --range 1-21 \
  --parallel 6 --detach --execute --confirm RUN
# 盯进度（一行一个侧：状态、第几轮、跑了多久、空闲多久）
python3 scripts/gsb_runner.py status --parent "$PARENT" --watch

# 3) 收轨迹 + 校验 + 提交推送，谁先跑完先收谁
python3 scripts/gsb_runner.py collect --parent "$PARENT" --range 1-21 --execute

# 4) 录屏：终端启动段 + 页面功能段，720p、90 秒以内
python3 scripts/gsb_recorder.py run --parent "$PARENT" --range 1-21 --side both \
  --execute --confirm RECORD

# 5) 机械取证，再按事实卡写对比文案
python3 scripts/gsb_facts.py --parent "$PARENT" --range 1-21 --execute
python3 scripts/gsb_reason.py brief --parent "$PARENT" --range 1-21 --execute
# 只用 facts.json 的 anchors 当素材（A.diff / A.trace / A.startup），把文案写进
# <任务目录>/verify/round-1.reason.json，格式
# {"结论": "A 更好|Same|B 更好", "理由": "...", "备注": "", "依据": ["A.diff", "A.startup", ...]}
python3 scripts/gsb_reason.py check --parent "$PARENT" --range 1-21
# 逐句复核：抓第一人称、核对动作、演示过程与素材外的具体对象，落 round-1.reason-review.json
python3 scripts/gsb_reason.py review --parent "$PARENT" --range 1-21 --llm --execute

# 6) 写本地结果表
python3 scripts/gsb_result.py append --parent "$PARENT" --range 1-21 \
  --execute --confirm APPEND
python3 scripts/gsb_result.py validate --parent "$PARENT"
```

批量用一条流水线，它把跑题、收轨迹、推送、录屏、事实卡串起来，谁先跑完谁先走完自己那一条，
跑完的条目立刻进下游队列录屏取证，不等最后一条：

```bash
python3 scripts/gsb_runner.py pipeline --parent "$PARENT" --range 1-21 \
  --parallel 6 --detach --execute --confirm PIPELINE
```

`pipeline` 与 `run` 会跳过状态已经是 `pushed` 的两侧，要重跑就加 `--rerun`
（它先归档旧证据，再重新铺工作区）。

被预算砍掉、熔断或被网关拖住而转成 `deferred` 的侧，用 `resume` 单独补，已交付的不动：

```bash
python3 scripts/gsb_runner.py resume --parent "$PARENT" --range 1-21 \
  --parallel 6 --detach --execute --confirm RUN
```

## 可选：提交到 SOLO-QA（只在用户明确要求时做）

平台给 pair-wise 数据单开了模块：页面 `/app/gsb/submit`，接口 `/api/v1/gsb/*`，
字段是 A / B 两份轨迹、两份产物快照、两段录屏加一份 GSB 理由，没有五维打分。
凭据与会话沿用旧标注项目的 `~/.codex/coding-agent-satisfaction/solo-qa.json`。

```bash
python3 scripts/gsb_submit.py login                                    # 登录并保存会话
python3 scripts/gsb_submit.py probe                                     # 只读体检：schema / 记录数 / 上传闸
python3 scripts/gsb_submit.py preview --parent "$PARENT" --range 1-5    # 组装 + 本地校验 + 上传清单，不写平台
python3 scripts/gsb_submit.py submit  --parent "$PARENT" --range 1-5    # dry-run，看要传哪几个文件
python3 scripts/gsb_submit.py submit  --parent "$PARENT" --range 1-5 \
  --execute --confirm SUBMIT                                            # 真正提交
python3 scripts/gsb_submit.py sync-status --parent "$PARENT" --execute  # 回写质检结论
python3 scripts/gsb_submit.py fix --parent "$PARENT" --range 3 --execute --confirm FIX
```

默认全部 dry-run。`数据状态` 标了「废弃」的记录永不提交；轨迹（≤27MB）与录屏（≤500MB）
在建单前先上传，录屏拿到对象存储链接再写进 `a_screencast` / `b_screencast`。
备注只在本地结果表留档，建单不带 `remark` 字段，别把备注里的内容送上平台。
平台当前 GSB 记录数为 0，建议先提 1 条等判词回来再放整批；同一仓库的近似题先提交的当基准，
后提交的会被规则 C 判废弃且不可返修。

## 每条任务目录里要准备的三份文件

| 文件 | 谁写 | 内容 |
|---|---|---|
| `verify/recording-plan.json` | 跑题前写 | `serve_cmd`（支持 `{port}` 占位）、`url`、`steps`（1~2 步演示动作） |
| `verify/round-1.reason.json` | 读完轨迹与产物 diff 后写 | `结论`、`理由`、`备注`、`依据`，理由 200 到 600 汉字，只写模型运行差异 |
| `verify/round-1.reason-review.json` | `gsb_reason.py review --execute` 写 | 逐句复核结果，可疑句必须为 0 才允许写表与提交 |
| `verify/round-1.meta.json`（可选） | 按题判定 | `任务难度` 等，用来覆盖父目录 `gsb-project-profile.json` 的默认值 |

`pipeline` 每跑完一条会顺手写 `runs/reason-todo.json`：事实卡已就绪、还缺
`verify/round-1.reason.json` 的题都列在里面，写文案时从它开始，不用自己数。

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

- **两侧工作区必须来自同一个基准提交**：`originA` / `originB` 的 HEAD 都要等于 `base_commit`，
  铺完还要校验工作区干净。对不上就停，不要按目录名猜。
- **两次跑必须同提示词、同 Harness、同版本、同机器**：A、B 的提示词逐字取自工作簿同一行，
  SessionID 必须不同，容器镜像与 claude 版本必须一致。
- **提交必须排在装依赖与录屏之前**：先提交推送拿到干净的产物快照，再起服务录屏，
  否则依赖目录与构建产物会被带进产物 commit。
- **产物快照的父提交必须是初始环境快照**：零改动按无效轮重跑，不用空提交凑数。
- **并发边界**：同时跑 claude 的容器不超过 6 个；录屏串行；装依赖与构建最多并行 2 个。
- **卡住不许拖住全批**：调度粒度是一轮，不是一侧。单侧预算 75 分钟、整批 6 小时，
  一轮超时 45 分钟（重试轮 25 分钟）、空闲 8 分钟判卡住（thinking 空转 16 分钟同样算）；
  到点或熔断的侧转 `deferred`，
  用 `resume` 补，已经交付的侧不受影响。网关 / TLS / 401 这类基础设施故障暂停批次、
  每 5 分钟探活、恢复后自动续跑，不吃模型的重试次数；推送失败只重推，不重跑模型。
- **录制只读，起不来就停**：只起服务、只操作界面，不改业务代码、不改配置、不换启动命令；
  启动复核不过关（setup 失败或端口没起来）就录到启动失败那一段为止，不补录、不重试、
  更不许先修好再录。这一侧的启动失败要写进理由，口径是产物起不来，不许写成录制或验收时起不来。
- **GSB 理由与备注只写两次模型运行的产物与过程差异**：素材只有轨迹与产物 diff。
- **理由要挂在证据锚点上**：`facts.json` 的 `anchors` 是唯一素材清单（`A.diff` / `A.trace` /
  `A.startup`），`reason.json` 必须写 `依据`；理由里的文件名与命令找不到出处会被 `check` 拦下。
  写完还要过一遍 `gsb_reason.py review` 的逐句复核，可疑句不为 0 不许写表、不许提交。
  录屏里的时长、分辨率、帧率、演示步骤路径、页面无报错这类验收现场读数一律不许进，
  轨迹里的工具调用次数、失败次数、事件条数、token、session id 这类机械统计也不许进，
  过程要写成发生了什么。理由是模型差异说明，不是验收记录，也不是统计报表。
  口吻也要像人在说话：先说用户看到的变化和坏掉的地方，再点两边的差异，不要罗列属性名、
  类名、函数名和 px 值，也不要反复用 A 在……；B 只在…… 这种对仗句，闸门见
  [references/gsb-reason.md](references/gsb-reason.md) 的口吻一节。
  比喻和行业黑话（把门关上、踩坑、临门一脚、链路、闭环）也不写，直接说哪一步失败、结果是什么。
  跑题环境同样不许进文案：容器、镜像、宿主机、挂载、网关、env-file 这些是 harness 的词，
  装依赖失败就写它跑了什么、报了什么错。
  能用中文就写中文，page_error 写成页面报错，
  console 写成控制台；文件名、命令、报错原文、代码标识与结论枚举 Same 保留原样。
  `gsb_reason.py check` 与 `gsb_result.py validate` 都会拦这两类问题。
- **不许编造**：结论与理由里的每一次工具调用、每一条报错、每一处改动都要能在轨迹切片或产物里找到。

## 细节放这里

- 目录、仓库、分支、工作簿口径与跳过规则：[references/layout-and-repos.md](references/layout-and-repos.md)
- 跑题调度、预算与熔断、心跳、无效轮重跑与重置：[references/run-and-retry.md](references/run-and-retry.md)
- 提交推送、产物快照与父提交校验：[references/artifact-and-push.md](references/artifact-and-push.md)
- 录屏三段式做法与 720p / 90 秒约束：[references/recording.md](references/recording.md)
- 对比分析与 GSB 理由写法、风格闸门：[references/gsb-reason.md](references/gsb-reason.md)
- 本地结果表字段契约：[references/result-workbook.md](references/result-workbook.md)
- SOLO-QA GSB 提交接口、字段映射与质检规则码：[references/solo-qa-gsb-submit-api.md](references/solo-qa-gsb-submit-api.md)

## 自测

```bash
python3 -m pytest tests -q
```

改了脚本先跑它，再动真实数据。
