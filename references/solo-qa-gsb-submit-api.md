# SOLO-QA GSB 提交口径（2026-09-17 实测）

本期 GSB 数据**不在旧满意度表单里提交**，平台给 pair-wise 数据单开了一个模块。
登录、会话、CSRF 与旧项目完全一致，换掉的只是表单、路由与字段。凭据沿用
`~/.codex/coding-agent-satisfaction/solo-qa.json`（600 权限），会话沿用同目录的
`solo-qa-sessions/<username>.json`，任何输出都不打印密码、cookie 与 CSRF 值。

**默认不提交**：`scripts/gsb_submit.py` 全部子命令默认 dry-run，
只有 `--execute --confirm SUBMIT|FIX` 才真的写平台。

## 页面与接口换了什么

| 项 | 旧满意度表单 | 本期 GSB |
|---|---|---|
| 页面 | `/app/submit` | `/app/gsb/submit` |
| 列表 / 详情 | `/app/submissions` | `/app/gsb/submissions`、`/app/gsb/submissions/{id}` |
| 返修页 | `/app/submissions/{id}/fix` | `/app/gsb/submissions/{id}/fix` |
| 表单 schema | `GET /api/v1/submissions/form-schema` | `GET /api/v1/gsb/form-schema` |
| 建单 | `POST /api/v1/submissions` | `POST /api/v1/gsb/submissions` |
| dataset / fingerprint | `cc4da53236368ac2`（24 字段） | `dataset=gsb`、`9a410bc6e129339b`（25 字段，2026-09-29 实测） |

旧表单接口仍然活着，两套数据互不覆盖。GSB 单条数据 = 一道题跑两次（A / B）：
两份轨迹、两份产物快照、两段录屏，加一份对比理由，没有五维打分。

## 接口清单（实测）

| 用途 | 请求 | 实测结果 |
|---|---|---|
| 登录 | `POST /api/v1/auth/login` | 200，下发 `solo_qa_session` 与 `solo_qa_csrf`，响应体含 `csrf_token` |
| 当前用户 | `GET /api/v1/auth/me` | 200，返回 `id/username/role/team/is_leader` |
| GSB 表单 schema | `GET /api/v1/gsb/form-schema` | 200，`groups[] + fields[] + fingerprint`，`attachment_max_mb=27`、`video_max_mb=500` |
| 我的 GSB 数据 | `GET /api/v1/gsb/submissions?page=N&page_size=M` | 200，`items[] + meta{page,page_size,total,total_pages}` |
| GSB 详情 | `GET /api/v1/gsb/submissions/{id}` | 同列表字段，另带 `qc_checks`、`dedup_hits`、`timeline`、`review_logs`、`versions` |
| 概览统计 | `GET /api/v1/gsb/overview` | 200，`by_status`、`by_stage`、`by_verdict`、`by_hit_rule` 等 |
| 上传（轨迹与录屏共用） | `POST /api/v1/submissions/upload` | multipart 必带 `file`；缺 `file` 返回 422 `{"detail":[{"type":"missing","loc":["body","file"]}]}` |
| 建单 | `POST /api/v1/gsb/submissions` | body `{data:{...}, schema_fingerprint}`；空 data 返回 422 + `errors[{field,message}]` |
| 返修 | `PUT /api/v1/gsb/submissions/{id}` | 同构 body，锁字段见下 |
| 版本 | `GET /api/v1/gsb/submissions/{id}/versions` | 每次返修 `current_version` +1 |
| 质检批次 | `POST /api/v1/gsb/qc/batches`、`GET /api/v1/gsb/qc/batches` | 管理端/自动触发，提交后会自动质检 |
| 飞书同步 | `GET /api/v1/gsb/lark/status`、`POST /api/v1/gsb/lark/sync` | 平台后置动作，本地不管 |

写操作必须带 `X-CSRF-Token`（取 cookie `solo_qa_csrf`）：不带时实测 403
`缺少 CSRF 令牌，请刷新页面后重试`。每次建单前重取一次 `form-schema`，
`schema_fingerprint` 会随平台表单配置变化。

## 字段契约（25 个）

`R` 必填、`L` 返修时锁定（不可改）。

| field_key | 标签 | 类型 | 标记 | 本 skill 的来源列 |
|---|---|---|---|---|
| `user_prompt` | User Prompt | textarea | R L | `User Prompt`（逐字，两份轨迹要能对上） |
| `question_type` | 任务类型 | select | R | `任务类型`（需映射，见下） |
| `difficulty` | 任务难度 | select | R | `任务难度`（只收 `困难` / `地狱`） |
| `languages` | 语言/框架 | text | R | `语言/框架` |
| `harness` | Harness | select | R L | `Harness`（固定 `Claude Code`） |
| `harness_version` | Harness 版本 | text | R L | `Harness 版本`（只填纯版本号，如 `2.1.197`；不能带 `(Claude Code)`） |
| `x_a_model_name` | A-模型名称 | select | R | `A-模型名称`（新跑 `auto_model/urm`；历史任务按实际值） |
| `x_b_model_name` | B-模型名称 | select | R | `B-模型名称`（新跑 `auto_model/urm`；历史任务按实际值） |
| `os_platform` | 操作系统 | select | R L | `操作系统`（`MacOS/Linux` 或 `Windows`） |
| `repro_level` | 环境可复现等级 | select | R | `环境可复现等级` |
| `env_snapshot` | 初始环境快照 | url | R | `初始环境快照`（40 位 SHA permalink） |
| `a_session_id` | A-SessionID | text | R L | `A-SessionID` |
| `a_trace_file` | A-轨迹文件 | attachment | R | `A-轨迹文件`（上传后写入） |
| `a_artifact_snapshot` | A-产物快照 | url | R | `A-产物快照` |
| `a_screencast` | A-运行录屏 | video | R | `A-运行录屏`（上传后写入 URL） |
| `b_session_id` | B-SessionID | text | R L | `B-SessionID` |
| `b_trace_file` | B-轨迹文件 | attachment | R | `B-轨迹文件` |
| `b_artifact_snapshot` | B-产物快照 | url | R | `B-产物快照` |
| `b_screencast` | B-运行录屏 | video | R | `B-运行录屏` |
| `gsb_verdict` | GSB 结论 | select | R | `GSB 结论`（`A 更好` / `Same` / `B 更好`） |
| `gsb_reason` | GSB 理由 | textarea | R | `GSB 理由` |
| `a_score_delivery` | A-完整性打分 | score / select | R | `A-完整性打分`（1 到 5） |
| `a_desc_delivery` | A-完整性描述 | textarea | R | `A-完整性描述`（80 到 260 汉字，5 分那格不许写缺口） |
| `b_score_delivery` | B-完整性打分 | score / select | R | `B-完整性打分` |
| `b_desc_delivery` | B-完整性描述 | textarea | R | `B-完整性描述` |

**交付完整性四列的字段名以平台为准**（当前实测叫 `a_score_delivery` / `a_desc_delivery` /
`b_score_delivery` / `b_desc_delivery`）：`gsb_submit.py` 在 `INTEGRITY_FIELDS` 里按候选顺序
取第一个在当前 schema 里存在的名字，四个字段一个都对不上就直接报错停下，不猜名字硬发。
模型名称两列的选项当前都是 `auto_model/urm` / `ark/urm-03`（`ark/urm-03` 只留给历史
记录返修，新跑两侧都用 `auto_model/urm`），返修时不锁定。表单字段数和
`schema_fingerprint` 会随平台配置变化，每次建单前都要重新取一次 schema
（`gsb_submit.py` 本来就这么做），别用旧的指纹。

平台没有 `x_iteration`、没有五维分数与描述列——本期 GSB 表单不接收这些。
备注只在本地结果表留档：建单时整条字段不带，`payload` 里不会出现 `remark`。

### 任务类型映射（GSB 口径）

| 本地工作簿 | 平台枚举 |
|---|---|
| `代码生成` | `0-1代码生成` |
| `功能迭代` | `feature迭代` |
| `缺陷修复` / `Bug 修复` | `Bug修复` |
| `代码重构` | `代码重构` |
| `工程化` | `工程化` |
| `代码理解` | 不出数据，跳过 |

**注意大小写**：GSB 表单里是 `feature迭代`，旧满意度表单里是 `Feature迭代`，
服务端实测报错也回的是 `feature迭代`。写死旧值会被 422 拦下。

### 本地校验（服务端同口径）

- 三个快照字段都必须是 `https://github.com/<org>/<repo>/commit/<40 位 SHA>`，
  短 SHA、分支名、tag 一律拒绝（schema 里的 pattern，服务端同款）。
- `a_session_id != b_session_id`；`a_artifact_snapshot != b_artifact_snapshot`。
- `gsb_reason` 至少 60 字（去空白后），本地口径仍按 200 到 500 汉字写。
- 轨迹字段只收 1 个 `.jsonl`；一次跑多个文件会被前端拦，服务端同样只留 1 个。

## 上传契约

两条上传都打同一个接口，区别只在 `kind`：

| 字段类型 | multipart | 返回 | 表单里的值 |
|---|---|---|---|
| `attachment`（轨迹） | `file=@round-1.jsonl` | `{name, path, size}` | `[{"name":...,"path":...,"size":...}]`，只能 1 个 |
| `video`（录屏） | `file=@recording.mp4` + `kind=video` | `{url, name}` | URL 字符串，直接写进 `a_screencast` / `b_screencast` |

上限：轨迹 27MB（`attachment_max_mb`），录屏 500MB（`video_max_mb`）。
视频“上传完成即存入对象存储，提交时不会再传一次”，所以建单时只带 URL。

## 提交后：状态、质检与返修

- 建单后平台自动跑质检，页面提交完会自己轮询详情；`status` 终态有
  `QC_PASSED`（质检通过）、`PENDING_FIX`（待返修）、`DISCARDED`（已废弃）。
- 列表筛选维度：`stage`（`QC_WAITING` / `QC_RUNNING` / `QC_PASSED` / `PENDING_FIX` / `DISCARDED`）、
  `verdict`、`git_state`（分支核验 `OK` / `FAILED` / `UNVERIFIED`）、`difficulty`、
  `needs_review`、`keyword`、`question_type`、日期区间。
- 返修走 `PUT /api/v1/gsb/submissions/{id}`，整行覆盖 + 全列重新质检；
  表单标了锁定的六项平时原样回填。2026-09-25 实测 `harness_version` 可以从
  `2.1.197 (Claude Code)` 改为纯 `2.1.197` 并触发重新质检，所以本 skill 的 `fix`
  单独允许修正这一项；其余五项仍保持原值。轨迹与录屏字段没锁，可以重传。
- 连带废弃：平台有 `QC_CASCADE_DISCARD`（整题连带废弃），同一题被打废会带倒同一仓库的近似题。

### GSB 质检规则码（平台前端文案原文）

| 码 | 含义 | 可返修 |
|---|---|---|
| A | 题目本身与已有数据雷同，该条作废 | 否（2026-10-02 起：作废即终态，不换题、不重新出题、不重跑） |
| C | 同一仓库下已有语义高度接近的题目，该条作废 | 否 |
| P1 | User Prompt 只是「继续」这类承接语 | 否 |
| P3 | 题面达不到本期难度要求 | 否 |
| G1 | 难度不在「困难 / 地狱」里 | 是 |
| G2 | 仓库分支不是「主分支 + A、B 三个」 | 是 |
| G3 | 产物快照的父提交不是初始环境快照 | 是 |
| G4 | 两份轨迹里的 prompt 不一致或与填写的不符 | 是 |
| G5 | GSB 理由不合格（没分别写 A/B 的优劣；也会查「过程与产物未同时覆盖：缺少对过程层面的具体描述」） | 是 |
| G6 | GSB 理由与轨迹对不上（提到的文件/报错找不到；也会查「验证结论与轨迹不符」，例如写某一侧一次通过、轨迹里那条命令第一次是报错退出的） | 是 |
| G7 | 选了 Same 但没写清等价点与取舍 | 是 |
| G8 | 运行录屏缺失 | 是 |
| G9 | A 与 B 的 SessionID 相同 | 是 |
| G10 | GSB 理由与已有数据重复 | 是 |
| G11 | 两次跑的改动量都够不上本期难度 | 是 |
| G12 | 完整性描述与已有数据、或与对侧那一段重复（甲方 2026-09-23 新增字段带出来的新规则） | 是 |
| G16 | 题目难度达不到「困难」（2026-09-29 新增口径：题面真实难度判成「中等」；普通类型未成立 `困难` 三项特征中的两项，或缺陷修复未三项全备——多模块整合 / 关键设计取舍 / 复杂技术关注点） | 否 |
| G17 | 难度标「地狱」实为「困难」（2026-09-29 新增口径：题面只到困难档，改标 `困难` 后重提即可） | 是 |
| T1 | 轨迹文件不是有效的 CC / Codex 会话记录 | 是 |
| T2 | 轨迹中检出违规操作（技能、记忆、外部资料不当使用） | 否 |
| T3 | 轨迹中出现质检标准或评分模板，属标准外泄 | 否 |
| T4 | 一次跑提交了多个轨迹文件 | 是 |
| T5 | 本期只收首轮，轨迹里真人输入超过一轮 | 是 |

实测（2026-09-20，帐号 gonghao 名下 97 条记录）：平台在列表与详情里给的是
`qc_hit_rule`（规则码，如 `T2`）、`qc_hit_rule_label`（如 `轨迹规则 T2 · memory 作弊`）、
`qc_conclusion`（`PASS` / `REJECT`）、`qc_summary`（质检人写的一句话）、

2026-09-21 又补了两条实测口径（cc-01685 / cc-01709 共 46 条）：

- **G6 会拿轨迹逐条核验证结论**：理由里写「B 的 test-mock.js 一次通过」，平台读轨迹发现
  那句命令第一次是 `Exit code 1`、返工过才跑通，直接判 G6 打回。
  本地闸门：`gsb_reason.py check` 的「验证结论对账」（`FIRST_TRY_CLAIMS` + 轨迹首次结果），
  `brief` 里的「验证过程」给出每侧第一次是不是就报错退出、后来有没有重新跑通。
  理由里也不许写「同一个文件改了 3 次」「验证第 2 次才通过」这类改动次数，只有对着轨迹
  才数得出来；写成「反复改同一个文件」「第一次报错、后来重新跑通」这类行为描述。
  同一类还包括**场外环境的验证结果**：验收人自己在本地跑测试、起服务看结果、写临时校验或
  复现脚本（含没提交进 git 的脚本、落在 `/tmp` 的一次性脚本），这些动作轨迹里没有，
  写进理由同样对不上。本地闸门：`gsb_reason.py check` 的「场外环境」词表与
  `gsb_reason.py review` 的逐句复核；`brief` 的「写前必读」也写明了这条。
- **G5 会查过程覆盖，但这条本地不做闸门**：平台判的是「过程与产物未同时覆盖：缺少对过程
  层面的具体描述」，按 WHEN／WHAT／IMPACT 三个槽位抽。证据摆在这——**同一文案会被翻转**：
  记录 4881 的 v1／v2／v3 理由、结论、录屏、产物快照、提示词全部一致（平台 versions 接口
  可查），前两次判 REJECT，第三次原样 PASS；4887 同样一字未改、重提即过。本地两版文本
  判据（过程词命中、轨迹有过程事件而理由没提）拿 46 条**平台已通过**的理由回测，分别
  误伤 18 与 24 条，且都漏掉真被打回的那条。所以：写作端给原料（`brief` 的「过程素材」），
  自查端按平台口径抽槽位（`gsb_reason.py coverage`，只留档提示），返修端见下一条。
- **覆盖度打回先原样重提，与轨迹打回分开处理**：`gsb_submit.repair_route()` 按打回原话
  分两路。G5（覆盖度）判「原样重提」，同一条文案被这条**连拒两次**才改判「改写」——
  实测 4881 拒两次、第三次原样过，4887 拒一次、重提即过；G6（与轨迹对不上）直接判
  「改写」，因为平台每次都点名轨迹里的具体位置（5013 的四次拒绝逐次给出 `#16 Exit code 1`、
  之后又改了 6 处），同一文案连提 4 次全挂。「改写」类若表里文案与平台上被拒的那份
  一字不差，`fix` 直接停下报 `need-rewrite`，不发这个 PUT。
- **G12 必须直接改写，不能按表行原样重提**：G12 判的是交付完整性描述与已有数据重复。
  2026-09-26 实测两条 G12 都发生在同一仓库的近似业务题上，其中一条与已交付记录的
  A 侧描述相似度达到 32.6%。`repair_route()` 现在识别 G12 后直接要求改写；
  被点名的那一侧描述要按这一条自己的用户结果、边界行为和实测值重写，不能只换几个词。
  本地 `gsb_integrity.py` 只拿当前批次做块级/句级查重，平台还会和已交付数据比较，
  所以同仓库的同主题题要逐条防重。
- **平台侧打分偶尔漏一轮**：会出现 `未出结论`（原话「理由 AI 化打分未完成，数据保持已提交
  等待重跑：模型返回的维度结构不完整」），同一条内容重跑即通过；
  `settle_submissions` 现在会自己隔 60 秒再收 3 轮，不直接甩给人工。
- **2026-10-05 ft10060 实测：A-5 / B-5「公共长片段（套模板）」的触发点很低，而且比的是当前账号的「已交付数据」**（不只本批）。36 条里 10 条被打回，判词清一色「与已交付数据 #xxxxx 重复，命中子规则 B-5 公共长片段（套模板）」：题面 13.4%（规则 A-5）、理由 7.7%~8.6%（G10）、完整性描述 12.7%~14.8%（G12），公共块只有 13 字上下。题面那条直接升级成 `QC_DISCARD`（规则 A「题目重复」，原话「题目本身雷同，该条数据已作废，需重新出题；改写措辞无效」）。由此定了三条本地口径（见 `PLATFORM_DEDUP_FIELDS` 与 `cross_record_problems`）：① 题面 / 理由 / 描述的相似阈值分别收到 18% / 7% / 12%，公共块线收到 12 字——**理由与描述硬拦，题面只出预警**（题面要与轨迹逐字一致，提交时改不了；`platform_prompt_similarity_warnings`，`preview` 里叫 `平台查重预警`）；② 索引**每次 preview / submit / fix 都重拉列表**，TTL 只决定详情要不要重拉——以前 6 小时 TTL 一命中就直接返回旧缓存，几分钟前刚交付的同批记录不在索引里，预检等于没跑（顺带修掉 `user_prompt` 键名写成展示名、题面查重从未生效的老 bug）；③ 理由 / 完整性的批级查重把已提交（frozen）的记录也放进比对池，只当参照物。
- **另有独立的「雷同题库」检查**（同一批里 1 条命中）：`qc_checks[]` 里那条 `check_name=雷同题库` 没过，判词形如「命中雷同题库「常见小应用」：待办清单」。它不看理由也不看描述，**改文案无效**——题面撞上公共小应用形状（待办清单、计算器这类）就过不了，重提一次仍是同一条 REJECT。这一条只能从出题侧避免，或按终态作废处理。
`qc_risk_flag`（如 `MEMORY_CHEAT`）、`qc_needs_review`；
详情里还有 `qc_checks[]`，每条带 `check_name` / `conclusion` / `passed` / `summary`，
没过的是哪一项一眼能看到——**别从 `qc_risk_flag` 里抠规则码**，
`MEMORY_CHEAT` 里那个下划线后面的 C 不是规则 C。

### 统一核查与返修（提交完之后）

整批数据提完之后要统一收口，不要提一条处理一条：同一道题被打回会带倒同仓库的近似题
（`QC_CASCADE_DISCARD`），等整批结论都回来再一起判更准。`submit` 在末尾自动做这件事，
事后补跑用 `audit`：

```bash
python3 scripts/gsb_submit.py audit --parent "$PARENT"                     # 只读核查
python3 scripts/gsb_submit.py audit --parent "$PARENT" --execute --confirm AUDIT
python3 scripts/gsb_submit.py audit --parent "$PARENT" --no-repair         # 只核查不返修
python3 scripts/gsb_submit.py audit --parent "$PARENT" --repair-rounds 2   # 最多返修两轮
```

1. **核查**：把这一批（按 `--range`，不写就是整批）在平台上的结论按 `a_session_id` /
   `b_session_id` 对上，回写 `提交状态`，归成四类并列出规则码、规则说明、质检小结与不符项：

| 分类 | 判据 | 处理 |
|---|---|---|
| 通过 | `status=QC_PASSED` | 不动 |
| 可返修 | `PENDING_FIX` / `REJECTED`，且规则码不是不可返修的 | 统一走 `fix`，返修完再核查一遍 |
| 不可返修 | 规则码 A / C / P1 / P3 / T2 / T3，或平台状态是 `DISCARDED` / `CANCELLED` / `QC_FAILED` | 不发 PUT，只列出来。**判废弃即终态（2026-10-02）：不换题、不重新出题、不重跑轨迹**，结果表留一行（`数据状态=废弃`）；要补这一条由用户明确决定：先清空该行 `提交状态`，再 `gsb_result.py drop` 摘掉它 |
| 未出结论 | 还在 `QC_WAITING` / `QC_RUNNING`，或平台上找不到这条 | 之后再跑一次 `audit` |

2. **返修**：`可返修` 的一条条 `PUT`（锁字段按平台原值回填，轨迹与录屏默认沿用平台上那份），
   每条返修完等新结论（`--settle-timeout`，逐条等过的用 `--poll-timeout`），
   整轮走完再核查一遍；还有可返修的就按 `--repair-rounds` 再来一轮（默认 1 轮）。
   本地闸门没过的记录会带着问题清单返回（`stage=local-check`），要先改本地内容再返修。
3. **本地废弃的记录不参与返修**，但照样列在核查报告的 `本地废弃` 里——平台上可能还挂着
   待返修，核对时别以为整批都干净。

## 本 skill 的提交方案

一条命令一条记录，全部默认 dry-run：

```bash
cd ~/.codex/skills/cc-gsb-create
PARENT="/path/to/<父目录>"

python3 scripts/gsb_submit.py accounts                               # 看已保存账号与当前账号
python3 scripts/gsb_submit.py accounts --use <account-name>          # 切换当前账号
python3 scripts/gsb_submit.py login                                  # 登录当前账号并保存会话
python3 scripts/gsb_submit.py probe                                   # 只读体检：schema / 记录数 / 上传闸
python3 scripts/gsb_submit.py preview --parent "$PARENT" --range 1-5  # 组装 + 本地校验 + 列上传清单，不写平台
python3 scripts/gsb_submit.py submit  --parent "$PARENT" --range 1    # dry-run
python3 scripts/gsb_submit.py submit  --parent "$PARENT" --range 1-21 --execute --confirm SUBMIT
python3 scripts/gsb_submit.py audit   --parent "$PARENT" --execute --confirm AUDIT  # 核查 + 处理返修
python3 scripts/gsb_submit.py sync-status --parent "$PARENT" --execute  # 回写质检结论
python3 scripts/gsb_submit.py fix --parent "$PARENT" --range 3 --execute --confirm FIX
```

账号档案放在 `~/.codex/coding-agent-satisfaction/solo-qa-accounts/<username>.json`，
每个文件都含完整凭据且权限为 600；`solo-qa.json` 只保存当前账号的副本，
`solo-qa-accounts.json` 记录当前账号名。每个账号的会话单独放在
`solo-qa-sessions/<username>.json`，切换账号不会覆盖另一账号的 cookie；
`/auth/me` 返回的账号与当前账号不一致时会丢弃该会话并重新登录。
`accounts` 只打印账号名与平台地址，不打印密码、cookie 或 CSRF。

节拍：

1. `preview` 读 `solo-gsb-result.xlsx`，只取 `数据状态` 不是「废弃」的行，按上表组装 payload，
  复用 `gsb_result.validate_row` 再补平台侧枚举与长度校验，打印「缺什么、要传哪几个文件」。
  备注不进 payload，预览里也看不到这一栏。
   这道本地闸同时拦 GSB 理由与备注里的禁写内容：录屏、录制时长、分辨率、演示步骤、页面无报错
   这类验收现场读数，以及 page_error、console、browser 这类本可以写成中文的英文词，命中就不放行。
2. `submit` 先做一遍本地闸，再看平台已有记录（按 `a_session_id` / `b_session_id` 比对）
   跳过重复。`--mode` 决定建单与质检是否耦合：
   - `strict`：保留账号级 QC 背压；
   - `drain`：只建单，平台待质检/超龄/停滞只记录不阻塞；
   - `guarded`：先建单，终态样本至少 10 条且打回超过 50% 才停。

   0. `--execute` 时**先停掉这一批的数据预览服务**（`submit` / `fix` / `audit` 都这样，
      页面是渲染时的快照，一边写平台一边留着会误导；`--keep-preview` 可保留）。
   1. 调度开始先获取账号级提交锁；同一账号同一时间只允许一个 `submit` / `fix` / `audit`
      写平台，避免多个进程一起抢质检额度。
   2. **先提一条探路**：传轨迹 → 传录屏 → 建单。`strict` 下等它离开在途质检；
      `drain` / `guarded` 下只确认建单成功，不等质检结论。首条失败直接停下报用户。
   3. `strict` 下剩余记录按账号级 QC 背压提交。每条建单前重新拉平台列表，按全账号而不是当前项目计算：
      - 最近 `--qc-window` 秒（默认 300）内已启动 `--qc-window-limit` 条（默认 10）时，
        暂停建单，等最早一条滚出时间窗；
      - 在途 `SUBMITTED / QC_WAITING / QC_RUNNING` 达到 `--qc-max-active` 条（默认 5）时，
        暂停建单，降到 `--qc-low-watermark` 条（默认 2）以内才恢复；
      - 单条待质检连续 `--qc-stall-timeout` 秒（默认 600）没有状态变化，或总年龄超过
        `--qc-max-pending-age` 秒（默认 1800）仍未终态，停止新增并报告平台 ID。
      两条建单之间仍至少隔 `--interval`（默认 10 秒），避免把时间窗在几秒内打满。
   4. `strict` 下首批 10 条仍等待全部结论；打回 **6 条及以上**，或到超时仍未全部出结论，
      立即停止继续提交并输出 `质检预警`。只有首批全部出结论且打回不超过 5 条，
      才继续提交后面的记录；后续每 10 条仍按打回超过 **50%** 停止。
      `drain` 不看在途和终态覆盖，继续建单；`guarded` 只在终态样本达到 10 条后才检查
      50% 打回率。
      中间连续 3 条建不上就停下报用户。
      建单只发一次，只有平台明确回 429（限流）才退避 15/30/45 秒重投，重投不会产生重复记录。
      要退回提一条等一条的旧口径就加 `--poll`；`--delay` 是 `--interval` 的旧叫法，两者同义；
      只有明确知道平台不会堆积时才用 `--legacy-fast-submit` 退回旧节拍。
   5. **整批提完再统一收口**：这时才等质检结论（`--settle-timeout`，默认 900 秒）、
      统一核查、并统一处理返修（见上一节）。不想等结论用 `--no-settle`，加 `--no-repair`
      只核查不返修；`--repair` 是旧参数，现在默认就做。
3. `qc-status` 只读显示账号级在途质检、滚动窗口、最老待质检和停滞记录；
   `watch --parent <P> --interval 300 --execute` 只读轮询平台并回写本地状态，
   不建单、不返修，适合 `drain` 后的异步跟进；
   `resume-qc --parent <P> --execute` 只跟进已有待质检并刷新本地状态，不会重复建单。
4. `sync-status` 拉平台列表刷新本地 `提交状态` 并打印分类计数；`audit` 是完整的
   "核查 + 处理返修"入口，提交完之后拿不准、或结论晚到，都跑它。

写表约定：`提交状态` 是本地列，第一次提交时由脚本按表头自动补在最右侧（`数据状态` 与
`更新时间` 的位置不动）。`数据状态` 标了「废弃」的记录永不提交。

## 已知风险与待验证

- **平台当前 GSB 记录数为 0**：这条链路还没有真实数据跑通过，第一次提交等于探路。
  所以批量提交固定先提一条探路：建单成功就说明链路是通的，后面按 5 秒节拍提完，
  不用等这条的判词；探路失败就停下报用户。要确认证据本身没问题再放整批，
  用 `preview` 或先只提交第一条并跑 `sync-status` 看它的判词。
- **建单与质检双重限流**：`strict` 默认由账号级 QC 背压控制建单；平台持续积压时用
  `drain` 让建单与质检解耦，仍保持 10 秒建单间隔和 429 退避。`guarded` 只在高打回率
  已经由终态样本证实后停止。不要并发发起多个提交调度器。
- **网关抖动**：探测期间多次出现 `SSL: UNEXPECTED_EOF_WHILE_READING`。
  `GET` 要重试（脚本已内置 3 次退避），`POST` 不重试以免重复建单；
  断网时按 `提交状态` 与平台已有记录续跑。
- **视频上传未实测**：`kind=video` 与返回 `{url}` 来自平台前端代码，
  接口本身按「缺 file 报 422 / 缺 CSRF 报 403」验证过，但真正传一段 mp4 要到首次提交才算验完。
- **录屏大小**：720p 90 秒以内通常几 MB，远低于 500MB；轨迹 27MB 上限要注意大对话。
- **规则 A / C 不可返修**：同一仓库近似题先提交的当基准，后提交的判废弃。
  提交前先过一遍出题侧的主题闸，宁可少提也不要整批作废。
- 管理员才有的 `GET /api/v1/gsb/form-config` 对标注账号返回 403，属预期，不影响提交。
