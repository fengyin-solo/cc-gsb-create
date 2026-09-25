# 本地结果表字段契约

文件名 `<父目录>/solo-gsb-result.xlsx`，一个工作表，一行 = 一条数据（一个任务目录、一个编号）。
第一次写表时按下面的列顺序建表，列名不要改。

| 列 | 来源 |
|---|---|
| 编号 | 提示词工作簿 |
| 子文件夹名称 | 提示词工作簿 |
| User Prompt | 提示词工作簿，原文粘贴 |
| 任务类型 | 提示词工作簿，经 `gsb_result.py` 的类型映射 |
| 任务难度 | 验收时逐条判定，只允许 `困难` / `地狱`；判定与依据写在 `verify/round-1.meta.json`，见下 |
| 语言/框架 | `project_profile` 按项目判一次，全批复用 |
| Harness | 固定 `Claude Code` |
| Harness 版本 | 容器内 `claude --version` 取到的主版本号，A/B 必须一致；只填纯版本号（如 `2.1.197`），不能带 `(Claude Code)` 等后缀 |
| 操作系统 | 沿用旧口径，填 `MacOS/Linux` |
| 环境可复现等级 | 按项目判一次全批复用；由 `gsb_result.py profile --detect` 从仓库实际内容判定，见下 |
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
| GSB 理由 | 对比文案，200 到 500 汉字 |
| A-完整性打分 | A 侧的交付完整性打分，1 到 5 的整数；来源 `verify/round-1.integrity.json` |
| A-完整性描述 | A 侧的交付完整性描述，80 到 260 汉字、通常两句话；只评这一次跑的交付，写成验收人自己的话（不写改动落在、这一侧、反例这类内部口径，也不写探针动作原文），不写过程维度；5 分那格不许出现缺口 |
| B-完整性打分 | 同上，B 侧 |
| B-完整性描述 | 同上，B 侧 |
| 备注 | 重跑次数、异常、难度判定依据等 |
| 数据状态 | 内部列：`有效` / `废弃（原因）`，不对外提交 |
| 更新时间 | 内部列 |
| 提交状态 | 内部列，第一次提交时由 `gsb_submit.py` 补在表头最右侧：`已提交 #3057（质检通过）` |

`提交状态` 只在提交环节写入，`gsb_result.py append` 不填它；`数据状态` 标了「废弃」的记录
永远不会被提交，两个列都不用上传到平台。

## 一条一条进表，不等整批

写表只有一个入口：`gsb_result.append_ready()`。它按条过闸门，够条件的当场写进表，
不够的把「缺什么」列出来（缺 GSB 理由 / 事实卡过期 / 被闸门拦下 / 表里已有）。
所以**不需要等项目跑完**，三条路径都会自动往表里补：

| 触发 | 什么时候写 |
|---|---|
| `gsb_reason.py review --execute` | 复核通过（可疑句为 0）的记录**当场落表**，这是主路径；不想自动写加 `--no-append` |
| `gsb_runner.py pipeline` 的下游 | 一条跑完、事实卡刷新后立刻试写这一条（理由没写时是个便宜的 no-op） |
| `gsb_supervise.py` 每轮 | 兜底补写：理由早就写好、复核也过了但当时没落表的历史记录 |

已经进表的编号默认跳过，要改加 `--overwrite`。批级查重（句首雷同 / 整句重复 / 长度差）
只在 `gsb_reason check` 与 `gsb_result validate` 里跑，收口时记得各跑一次不带 `--range` 的。

### 收口重算：批级信号变了要回头补

有两类信号**随整批变化**，一条一条写表时早期那几行可能是"当时够、后来不够"：

- 难度相对档取「本批改动与需求最重的前 15%」，事实卡越写越多，早写的行可能后来才够
  地狱，于是那一行不再通过闸门；
- 批级查重（句首雷同 / 整句重复 / 长度差）只在两条以上之间成立，新写的行可能让旧行命中。

```bash
python3 scripts/gsb_result.py restage --parent "$PARENT"            # 只列影响面
python3 scripts/gsb_result.py restage --parent "$PARENT" --execute   # 补判定并覆盖重写
```

`--execute` 只会自动处理"只差难度"的行：按机器信号补 `verify/round-1.meta.json` 的判定，
再用 `append_ready(overwrite=True)` 重写那一行；查重命中的、以及还有别的问题的行原样列出来
等人判断。

## 写表前的校验

`gsb_result.py validate` 逐条核对：

- 编号在提示词工作簿里，`User Prompt` 与工作簿逐字一致；
- `初始环境快照` 与两个产物快照都是 40 位 SHA 的 permalink，且两个产物的父提交都等于基准提交；
- `A-SessionID` 与 `B-SessionID` 都存在且不相等；
- 轨迹文件与录屏文件真实存在（本地路径模式下）；
- 轨迹文件路径属于对应那一侧（`traces/A` 不能填成 `traces/B`），
  `A-SessionID` / `B-SessionID` 与事实卡一致；
- 两个产物快照的父提交都等于初始环境快照（本地仓库里核，仓库不在时跳过）；
- `GSB 结论` 取值合法、`GSB 理由` 通过风格与查重检查；
- A / B 两侧的 `完整性打分` 与 `完整性描述` 齐全、打分在 1 到 5、描述 80 到 260 汉字，
  5 分带反例与核对依据、非 5 分写清触发节点与实际行为与后果且缺口要写进描述正文；
  描述与同一条 GSB 理由、
  以及对侧描述都不许撞车（口径见 [integrity-rubric.md](integrity-rubric.md)）；
- 事实卡的证据指纹与当前轨迹、产物 commit、启动复核结果、录屏分段一致（变过就先重跑
  `gsb_facts.py --execute`），理由里的验证动作、文件、报错、文件数与用例数都能在证据里核到；
- 网络与依赖类问题、增删行数、退出码不在理由里；初始环境问题一条都不写；
- `警告` 列只提示不拦（措辞像依赖或网络、断言归属不清），人工核一遍；
- 任一必需字段为空就不写表，并指出缺哪一列。

结果表里已经写了 `提交状态` 的记录冻结：`validate` 不再要求它的事实卡是最新的，
`gsb_recorder.py` 也不会自动重录这一侧。要改先清掉提交状态，或显式 `--force`。
冻结记录的风格问题降级成 `警告`（平台上那份证据改不了，拦也修不动）。

## 历史口径参考

写表前可以先翻旧项目的结果表对齐用词：`Harness` 填 `Claude Code`，
`Harness 版本` 历史上 391 条都是 `2.1.197`，`操作系统` 填 `MacOS/Linux`，
`环境可复现等级` 用 `有外部依赖，未容器化` / `已容器化，可一键起环境` / `无外部依赖` 三选一。

## 环境可复现等级怎么判

这列在平台上是 `select`，只收上面三个值，凭印象填会出事：2026-09-20 那批把 cc-01642
（仓库里带 `docker-compose.yml` + `Dockerfile`，一条 `docker compose up -d` 就能起整个站点）
填成了 `无外部依赖`——只看到"不依赖后端"，漏掉了"已经容器化"。

现在口径由 `gsb_common.detect_env_level()` 从**基准提交的仓库内容**推出来，顺序固定、命中即停：

| 仓库里有什么 | 判定 |
|---|---|
| compose 文件（`docker-compose.yml/.yaml`、`compose.yml/.yaml`）且有至少一个 service | `已容器化，可一键起环境` |
| 只有 Dockerfile，没有 compose，同时命中外部服务依赖 | `有外部依赖，未容器化`（镜像只包了一部分，一条命令起不全，需人工确认） |
| 只有 Dockerfile，没有 compose，也没有外部服务依赖 | `已容器化，可一键起环境`（需 `docker build` + `docker run` 两步，需人工确认） |
| 没有容器文件，但命中外部服务依赖 | `有外部依赖，未容器化` |
| 都没有 | `无外部依赖` |

"外部服务依赖"= 服务端框架（express / koa / nest / django / spring-boot / gin …）、
外部数据库与消息队列客户端（mysql2 / pg / redis / mongoose / celery / gorm …），
或者仓库里存在独立的 `backend/` `server/` `api/` 服务目录。只调 HTTP 接口（axios 之类）不算，
很多纯前端项目把数据放在源码或本地存储里，自己就能跑。

用法与闸门：

```bash
# 从仓库自动判定并写进 profile（会打印判定依据）
python3 scripts/gsb_result.py profile --parent "$PARENT" --detect --execute

# 没有任务目录时显式指定仓库
python3 scripts/gsb_result.py profile --parent "$PARENT" --detect --repo /path/to/repo --execute
```

- `gsb_result.py append`：profile / `round-1.meta.json` 里没有这一列时**自动判定后写入**；
- `gsb_result.py validate`：取值不在三选一里、或与仓库内容对不上，都会作为问题拦下来
  （带上是哪个文件、哪条依赖作为依据），已提交冻结的记录降级成警告；
- 人工判定优先（`round-1.meta.json` > `gsb-project-profile.json`），但要改得说得清为什么，
  否则 `validate` 会把差异报出来。

## 任务难度怎么判

平台这一列是 `select`，只收 `困难` / `地狱` 两个值。选题难度天然有高有低，
**不许整批一律填困难**：验收时要逐条判一次，特别复杂的那几道判成地狱。

判定落在 `verify/round-1.meta.json`（难度与依据成对写，人工判定优先）：

```json
{
  "任务难度": "地狱",
  "判定依据": "看板与产品列表、案例入口三处联动且回来要保持所选行业；空行业与缺满意度都要说明；条数与列表实际展示一致"
}
```

机器只负责把「像地狱」的挑出来逼人判一次，`gsb_result.py difficulty --detect` 给建议：

| 信号 | 说明 |
|---|---|
| 跨前后端且单侧改动 ≥ 30 个文件 | 一次改动同时落在前端与后端（按顶层目录名与文件后缀分档，`src/api/x.ts` 这类前端接口层不算后端） |
| 单侧改动 ≥ 40 个文件，或两侧合计 ≥ 70 个 | 改动规模本身就到了 |
| 题面语义 ≥ 3 组、并列需求 ≥ 5 件、单侧改动 ≥ 8 个 | 语义六组：状态与生命周期 / 统计与聚合 / 权限与范围 / 订阅与提醒 / 联动与口径 / 批量与上限 |
| 状态、权限、订阅这三类里命中 ≥ 2 组，且并列需求 ≥ 5 件、单侧 ≥ 10 个文件 | 状态流转、有效期、配额上限这类组合逻辑 |
| 单侧工具调用 ≥ 150 次或失败 ≥ 10 次，且单侧改动 ≥ 15 个文件 | 过程曲折 |
| 本批改动与需求最重的前 15%（至少 1 条，单侧 ≥ 8 个文件且语义 ≥ 2 组） | 小项目里也有相对最复杂的那道 |

口径与闸门：

```bash
# 看建议与依据（只读）
python3 scripts/gsb_result.py difficulty --parent "$PARENT" --verbose
# 把"建议地狱又没判定过"的题起草成判定（人写过的判定默认不动；加 --all 每条都写）
python3 scripts/gsb_result.py difficulty --parent "$PARENT" --execute
```

- 落表的值：`round-1.meta.json` 的 `任务难度` > `gsb-project-profile.json` 的默认值；
- `validate` 会把「表里写困难、机器信号是地狱」**拦下**，除非 meta 里用 `判定依据` 写清
  为什么按困难处理（写清理由的人工判定优先，这是唯一的口径）；
- 表里写地狱、机器信号只到困难时，要求有判定记录；表里与判定不一致会提示核对；
- 整批一条地狱都没有会提示一句（复杂的那几道是不是漏判了）；
- 已提交冻结的记录不再翻旧账，闸门只作用在还没提交的数据上。
