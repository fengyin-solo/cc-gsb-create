# 目录、仓库与工作簿口径

## 父目录里有什么

```text
solo-create-prompts.xlsx    题目与提示词
gsb-task-repos.json         任务目录 → 仓库 / 分支 / 基准提交
solo-gsb-result.xlsx        结果表（第一次 append 时按字段契约自动建）
<任务目录>/                 一个提示词一条数据
.gsb-migration-backup/      早期建法的备份，只读，不要动
```

任务目录里固定四个子目录：`originA` `workspaceA` `originB` `workspaceB`。
`originA` / `originB` 是同一个任务仓库的两个克隆，分别停在 `A` / `B` 分支上，两边基准提交相同。
`workspaceA` / `workspaceB` 是运行目录，由 `gsb_runner.py seed` 从同侧 `origin` 铺出来。

每个任务目录里还会长出这些运行痕迹：

| 路径 | 内容 |
|---|---|
| `runs/<侧>/state.json` | 这一侧当前状态：`seeded` / `running` / `collected` / `ready`（本地已提交、等对侧一起推）/ `pushed` / `no_changes` / `deferred` / `failed` |
| `runs/<侧>/attempts.jsonl` | 每轮一行的历史：轮次、run 还是 push、verdict、耗时、错误指纹、归档目录 |
| `runs/<侧>/attempts/try-N/` | 被作废那一轮的流式输出与退出码 |
| `records/<侧>/recording.json` | 录屏参数、时长尺寸、失败原因（`failed_reason`） |
| `verify/round-1.facts.json` | 机械事实卡，事实卡就绪后自动生成 |

父目录的 `runs/` 下另有三个全局文件：`heartbeat.json`（每 30 秒刷新在跑进度）、
`reason-todo.json`（事实卡已就绪、还缺理由的题）、`gsb-runner.log`（detach 出来的日志）。

## 再上一层：项目父级目录

一个「项目」就是上面那层父目录（`solo-create-prompts.xlsx` 所在的地方）。多个项目
（例如 `ccGsb/cc-01642/`、`ccGsb/cc-02051/`）放在同一个目录下时，用
`gsb_batch.py --root <项目父级目录>` 排队跑，脚本里叫 `--root` 的就是这一层。

```text
<项目父级目录>/                 == gsb_batch.py 的 --root
    runs/gsb-batch.lock         全局单实例锁：同一把网关 key 只允许一个批次
    runs/gsb-batch.log          批次日志（--detach 时子进程 stdout 就指这里）
    runs/gsb-batch-summary.json 每个项目的退出码、耗时、剩余待交付与理由待办
    <项目>/                      == 原来的 --parent
        solo-create-prompts.xlsx / gsb-task-repos.json / solo-gsb-result.xlsx
```

项目之间的东西一律不共享：工作簿、仓库清单、结果表、`.gsb-runtime/`、录屏方案、
容器（名字是 `<任务目录名>-A/B`，所以跨项目任务目录**不能重名**）都各归各的；
每次 attempt 都会删除同名旧容器并重建，保证进程和端口不跨轮复用。
项目级锁（`runs/supervise.lock`、`runs/recorder.lock`）只看自己那一层，
批次脚本额外在外面看一圈：某个项目上已有活着的守护或录屏，就等它跑完再排。

## 提示词工作簿

固定 8 列，别改列名：`子文件夹名称` `任务类型` `编号` `提示词` `提示词类型` `状态` `备注` `更新时间`。

- 一行 = 一个任务目录；`编号` 是结果表与 `--range` 用的编号。
- `提示词` 就是两次跑共用的 prompt 原文，A、B 都逐字取这一列，不做任何改写。
- 出题侧只写主提示词；本期没有修复提示词行。
- 跳过、异常之类的留痕写进 `状态` 与 `备注`，不要新增列。

## 任务类型

工作簿里的任务类型是这几个中文值：`代码生成` `缺陷修复` `功能迭代` `代码重构` `工程化` `代码理解`。
历史结果表里还出现过 `Bug 修复`（旧流程修复轮的固定值），本期没有修复轮，正常不会用到。

写结果表时按 `gsb_result.py` 的类型映射表取值，默认是原样透传；等平台给出字段枚举，
只改映射表一处，不要散在脚本里硬编码。

## 跳过规则

- `任务类型 = 代码理解`：直接跳过，不建容器、不跑、不录屏、不占结果表行。
- 跳过要在工作簿 `状态` 列写 `跳过（代码理解类，不符合本期交付规范）`，让"任务目录数 − 数据条数 = 跳过数"能对上。
- 出题侧仍会生成代码理解类时，向用户报一次，建议在出题配比里把这一类权重调成 0。

## gsb-task-repos.json

由 `$gsb-prompt-create` 写入，本 skill 只读。关键字段：

| 字段 | 用途 |
|---|---|
| `source_repo` | 原始仓库，出题来源 |
| `base_commit` | 两侧共同的基准提交，必须是 40 位完整 SHA |
| `branch_a` / `branch_b` | 固定分支名，默认 `A` / `B` |
| `tasks[].folder` | 任务目录名，与工作簿 `子文件夹名称` 一致 |
| `tasks[].task_type` | 出题侧记的任务类型 |
| `tasks[].repo` / `repo_url` | 本任务自己的仓库 |

`base_commit`、`branch_a`、`branch_b` 三处对不上时停下来报错，不要自己改这份文件。

## 初始环境快照

初始环境快照 = `https://github.com/<owner>/<repo>/commit/<base_commit>`，
用 40 位完整 SHA，两条记录共用同一个起点。不要为某一侧另造一个起点。
