# 本地结果表字段契约

文件名 `<父目录>/solo-gsb-result.xlsx`，一个工作表，一行 = 一条数据（一个任务目录、一个编号）。
第一次写表时按下面的列顺序建表，列名不要改。

| 列 | 来源 |
|---|---|
| 编号 | 提示词工作簿 |
| 子文件夹名称 | 提示词工作簿 |
| User Prompt | 提示词工作簿，原文粘贴 |
| 任务类型 | 提示词工作簿，经 `gsb_result.py` 的类型映射 |
| 任务难度 | 写表时按题面判定，只允许 `困难` / `地狱`，依据写进备注 |
| 语言/框架 | `project_profile` 按项目判一次，全批复用 |
| Harness | 固定 `Claude Code` |
| Harness 版本 | 容器内 `claude --version` 取到的主版本号，A/B 必须一致 |
| 操作系统 | 沿用旧口径，填 `MacOS/Linux` |
| 环境可复现等级 | 按项目判一次全批复用；选填 |
| 初始环境快照 | `https://github.com/<owner>/<repo>/commit/<base_commit>`，40 位完整 SHA |
| A-SessionID | `runs/A/session_id` |
| A-轨迹文件 | `traces/A/round-1.jsonl` 的本地绝对路径（换平台时改为可下载链接） |
| A-产物快照 | A 分支推送后的 commit permalink |
| A-运行录屏 | `records/A/recording.mp4` 的本地绝对路径 |
| B-SessionID | 同上，B 侧 |
| B-轨迹文件 | 同上 |
| B-产物快照 | 同上 |
| B-运行录屏 | 同上 |
| GSB 结论 | `A 更好` / `Same` / `B 更好` |
| GSB 理由 | 对比文案，200 到 600 汉字 |
| 备注 | 重跑次数、异常、难度判定依据等 |
| 数据状态 | 内部列：`有效` / `废弃（原因）`，不对外提交 |
| 更新时间 | 内部列 |

## 写表前的校验

`gsb_result.py validate` 逐条核对：

- 编号在提示词工作簿里，`User Prompt` 与工作簿逐字一致；
- `初始环境快照` 与两个产物快照都是 40 位 SHA 的 permalink，且两个产物的父提交都等于基准提交；
- `A-SessionID` 与 `B-SessionID` 都存在且不相等；
- 轨迹文件与录屏文件真实存在（本地路径模式下）；
- `GSB 结论` 取值合法、`GSB 理由` 通过风格与查重检查；
- 任一必需字段为空就不写表，并指出缺哪一列。

## 历史口径参考

写表前可以先翻旧项目的结果表对齐用词：`Harness` 填 `Claude Code`，
`Harness 版本` 历史上 391 条都是 `2.1.197`，`操作系统` 填 `MacOS/Linux`，
`环境可复现等级` 用 `有外部依赖，未容器化` / `已容器化，可一键起环境` / `无外部依赖` 三选一。
