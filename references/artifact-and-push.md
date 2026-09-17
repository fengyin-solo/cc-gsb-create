# 提交、推送与产物快照

## 顺序不能变

```text
跑完 claude → 采集轨迹 → 提交 + 推送 + 回读校验 → 装依赖 → 起服务 → 录屏
```

提交必须排在装依赖和录屏之前。反过来做的话，`node_modules`、`dist/` 这类文件会被
`git add -A` 带进产物 commit，产物快照就不干净了。

## 提交内容

- 在 `workspaceA` / `workspaceB` 里提交，`git add -A`。
- `.gitignore` 已经覆盖的（`node_modules/` `target/` `logs/` `.env` `.trae/`）自动排除。
- 再加一层产物目录黑名单：`dist/` `build/` `out/` `.vite/` `coverage/` `*.log`。
  命中就排除，并把命中路径记进运行记录。
- 提交信息用 `A: <任务目录名> <SessionID>` / `B: ...`，方便回查。
- 提交前再确认一次 `HEAD` 的父提交是 `base_commit`，不是就先重置工作区重跑。

## 产物快照

1. 推送分支：`git push origin HEAD:<分支名>`，明确写 refspec，不依赖当前分支名。
2. push 之前先 `git push --dry-run origin HEAD:<分支名>` 预检。
3. push 之后 `git ls-remote origin refs/heads/<分支名>` 回读，远端 SHA 必须等于本地 HEAD。
4. 产物快照写成 `https://github.com/<owner>/<repo>/commit/<sha>`。
5. 校验这个 commit 的父提交等于 `base_commit`：`git rev-parse <sha>^` 要等于 `base_commit`。

## 失败怎么办

- push 失败（网络、凭据、保护分支）重试 3 次，退避 3/6/12 秒。
- 重试仍失败就停在这一条并报错，**不允许**"跑完了但没推上去"就往下走：
  产物快照是这条数据的必需字段，缺了整条不写表。
- 回读的远端 SHA 与本地不一致时按失败处理，不要用旧的远端 SHA 顶替。
- 推送成功但父提交校验不过，说明起点错了，退回 seed 重新铺工作区再跑。

## 常见坑

- **零改动**：不要用 `--allow-empty` 凑一个 commit。零改动属于无效轮，回 run-and-retry 重跑。
- **两侧互相影响**：只推自己那一侧的分支，`git push` 时永远写全 refspec。
- **originA 只是基线**：`originA` / `originB` 是克隆，不要往里提交，提交只发生在 `workspaceA` / `workspaceB`。
- **不要改历史**：不 force push、不 rebase、不删分支。
