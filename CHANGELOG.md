# 变更记录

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
