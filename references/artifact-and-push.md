# 提交、推送与产物快照

## 顺序不能变

```text
跑完 claude → 采集轨迹 → 提交到本地（状态 ready）→ 两侧都落地 → 一起推 + 回读校验
  → 装依赖 → 起服务 → 录屏
```

提交必须排在装依赖和录屏之前。反过来做的话，`node_modules`、`dist/` 这类文件会被
`git add -A` 带进产物 commit，产物快照就不干净了。

**为什么不是"谁先跑完谁先推"**：A、B 是同一个仓库里的两条公开分支，容器又能匿名访问
GitHub（实测 `git ls-remote` 匿名可读、容器内 `info/refs` 返回 200）。先跑完的一侧立刻
推送，还在跑的对面那一侧就能把它的产物拉下来读，等于把答案递过去。所以现在拆成两步：

1. `commit_side()`：这一侧跑完只提交到本地，状态落 `ready`（不是 `pushed`）；
2. `flush_task_push()`：**对侧也是 `ready` 或 `pushed` 时**，一次把两侧都推上去。

对侧还没跑完就原地等，等它落地那一刻由它那侧的收尾再调一次 flush。收尾时（`run` /
`pipeline` 结束前）还会对范围内的任务再补刷一次，覆盖"对侧是在另一条命令里落地"的情况。
`ready` 的侧不会被 `run` / `resume` 当待补的侧重跑。

对侧已经废掉（`failed` / `deferred`）不会再产出时，用显式命令人工放行：

```bash
python3 scripts/gsb_runner.py push --parent "$PARENT" --range 3 --execute --confirm PUSH
```

它会把 `ready` 的侧单独推上去，并在日志里写明"不等对侧，推完远端即可被后续跑题读到"。

## 提交内容

- 在 `workspaceA` / `workspaceB` 里提交，`git add -A`。
- `.gitignore` 已经覆盖的（`node_modules/` `target/` `logs/` `.env` `.trae/`）自动排除。
- 再加一层产物目录黑名单：`dist/` `build/` `out/` `.vite/` `coverage/` `.next/` `target/`
  `node_modules/` `.tools/` `.m2/` `.gradle/` `vendor/` `.venv/` `__pycache__/` 等，
  以及 `.jar` `.war` `.zip` `.tar.gz` 这类压缩包与二进制后缀。命中就排除，并把命中路径记进运行记录。
- **体积闸门**：排除之后，暂存的变更超过 `ARTIFACT_MAX_FILES`（200 个文件）或
  `ARTIFACT_MAX_BYTES`（50 MB）就判 `too_large`，不提交、不推送、直接报错重跑。
  确实有大改动要用 `GSB_ARTIFACT_MAX_FILES` / `GSB_ARTIFACT_MAX_BYTES` 显式放宽。
  2026-09-19 实测：模型把 1.9 GB 的 Maven 工具链装进 `.tools/` 并提交，`.git` 涨到 1.4 GB，
  push 变成 180 秒超时 + SSL 报错，一条数据卡了几个小时。
- 提交信息用 `A: <任务目录名> <SessionID>` / `B: ...`，方便回查。
- 提交前再确认一次 `HEAD` 的父提交是 `base_commit`，不是就先重置工作区重跑。

## 产物快照

1. 推送分支：`git push origin HEAD:<分支名>`，明确写 refspec，不依赖当前分支名。
2. push 之前先 `git push --dry-run origin HEAD:<分支名>` 预检。
3. 如果远端这条分支已经是本地这一版（SHA 相同），就当**已经交付**，不再重推。
4. push 之后 `git ls-remote --heads origin refs/heads/<分支名>` 回读，远端 SHA 必须等于本地 HEAD。
5. 产物快照写成 `https://github.com/<owner>/<repo>/commit/<sha>`。
6. 校验这个 commit 的父提交等于 `base_commit`：`git rev-parse <sha>^` 要等于 `base_commit`。

## 失败怎么办

- 单侧落在本地（状态 `ready`）但推送还没发生时失败（网络、凭据、保护分支）：
  这一侧不会被重跑模型，调度器把它按 `mode="push"` 重排；重排同样走
  `flush_task_push()`，仍然要等对侧落地，不会退化成"只推这一侧"。
- 提交阶段就失败（产物过大、父提交不等于基准、git 报错）判 `commit_failed`，
  归到 `model` 类重跑这一侧——这时候本地没有可推的提交，重推没有意义。
- push 失败（网络、凭据、保护分支）重试 3 次，退避 3/6/12 秒。
- **回读失败 ≠ 推送失败**：推送已经发出去了，回读读不到只是读的问题。回读要重试
  （0/2/5/10 秒），一直读不到就报「推送已发出但回读失败（先别重推）」，
  调度器只复核一次、不计失败次数。旧实现把读不到当推送失败，结果本地被重置、
  远端已经前进，后面每一次重推都撞 `non-fast-forward`，一条数据卡到 `deferred`。
- **远端已有本任务上一轮的快照**（远端那条的父提交也是 `base_commit`）时，
  用 `git push --force-with-lease=refs/heads/<分支>:<刚读到的 SHA> origin HEAD:<分支>`
  覆盖成最新一版，并在结果里记 `forced` 与 `replaced_remote_sha`。
  别人在这期间动过分支就拒绝，绝不盲推。
- 重试仍失败就停在这一条并报错，**不允许**"跑完了但没推上去"就往下走：
  产物快照是这条数据的必需字段，缺了整条不写表。
- 回读的远端 SHA 与本地不一致时按失败处理，不要用旧的远端 SHA 顶替。
- 推送成功但父提交校验不过，说明起点错了，退回 seed 重新铺工作区再跑。

## 常见坑

- **零改动**：不要用 `--allow-empty` 凑一个 commit。零改动属于无效轮，回 run-and-retry 重跑。
- **两侧互相影响**：只推自己那一侧的分支，`git push` 时永远写全 refspec。
- **originA 只是基线**：`originA` / `originB` 是克隆，不要往里提交，提交只发生在 `workspaceA` / `workspaceB`。
- **不要改别人的历史**：不 rebase、不删分支；唯一的例外是上面那条
  `--force-with-lease` —— 只覆盖**本任务自己同一侧**的上一轮快照，而且必须钉住刚读到的 SHA。
