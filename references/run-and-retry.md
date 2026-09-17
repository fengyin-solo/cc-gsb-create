# 跑题：状态机、并发与无效轮

## 容器

- 镜像沿用旧项目：`adminfather/benzhi-claude-code:20260909-isolated-git`。
- 容器名 `<任务目录名>-A` / `<任务目录名>-B`，宿主 `workspaceA|B` 挂到容器 `/workspace`。
- 启动方式与旧项目一致：`docker run -d --init --cap-drop ALL --security-opt no-new-privileges
  --env-file <key> --mount type=bind,src=<workspace>,dst=/workspace --entrypoint bash <image> -lc <keepalive>`。
- 跑题用 `docker exec -i -w /workspace -e HOME=/home/node <容器> claude <flags> -p < prompt`
  把流式输出写到 `runs/<侧>/round-1.stream.jsonl`，退出码写 `round-1.exitcode`。
- 网关 key 复用 `~/.codex/coding-agent-satisfaction/docker.env`。key 只进 `--env-file`，任何输出都不打印。
- 只跑首轮：`claude -p` 一次调用就是一轮，不要追加第二次输入，不要 `--resume`。

## seed：铺工作区

跑之前每个任务都要铺一次，两侧独立：

1. `rsync -a --exclude .DS_Store <origin>/ <workspace>/`，把 `.git` 一起带过去。
2. 校验 `git -C workspace rev-parse HEAD` 等于 `base_commit`。
3. 校验 `git -C workspace status --porcelain` 为空。
4. 校验 `git -C workspace remote get-url origin` 指向本任务的仓库。

任何一条不过就停在那一条，不要继续跑。

## 并发：令牌池

全局同时跑 claude 的容器数不超过 6（模型网关的并发额度），一个任务的两侧各占一个令牌。
其余环节按下面的上限并起来：

| 环节 | 占令牌 | 并行度 |
|---|---|---|
| seed（rsync + 校验） | 否 | 6 |
| 跑 claude | 是 | 6（全局） |
| 采集轨迹 + 校验 | 否 | 6 |
| 提交推送 + 回读 | 否 | 4 |
| 装依赖 + 构建 | 否 | 2 |
| 起服务 + 录屏 | 否 | 1（串行） |
| 写事实卡 / 文案 / 结果表 | 否 | 1 |

调度用滑动窗口：先起满 6 个令牌，谁先跑完释放令牌就补下一个，直到范围内全部起过。
同一任务的两侧尽量相邻入队，让两次跑的环境条件最接近。

## 有效轮判定

一轮算有效要同时满足：

1. `round-1.exitcode` 存在且为 `0`；
2. 流式输出里有 result 事件（说明模型给出了回答）；
3. `git -C workspace status --porcelain` 非空，也就是真有代码变更。

判无效的两种情况分开处理：

- **网络与工程故障**（API 报错、连接失败、镜像或依赖服务不可用）：不算模型责任，重跑，
  证据归档到 `runs/<侧>/attempts/try-N/`。
- **模型跑通但零改动**：重置工作区后重跑，同一侧最多 3 次。

同一侧总尝试次数上限 5。超过上限不要继续烧额度，把这一条标成异常报给用户，
写清每轮尝试的退出码与改动状态。

## 重置工作区

重跑之前必须重置，否则上一次尝试的残留会被算进这一轮：

1. `git -C workspace reset --hard <base_commit>`；
2. `git -C workspace clean -fdx`；
3. 再校验 HEAD 与 `base_commit` 一致、工作区干净、远端地址没变。

## 收轨迹

`gsb_runner.py collect` 负责：

1. 从容器 `/home/node/.claude/projects/-workspace` 把该会话的 jsonl `docker cp` 出来，
   落到 `traces/<侧>/round-1.jsonl`；
2. 从流式输出里取 SessionID，写 `runs/<侧>/session_id`；
3. 校验轨迹里的逐字提示词与工作簿同一行一致、A/B 两个 SessionID 不同；
4. 校验两侧用的镜像与 claude 版本一致；
5. 跑完就接着走提交推送（见 artifact-and-push）。

对不上就停，不要按文件名猜，也不要把上一轮的轨迹当成这一轮的证据。

## 断点续跑

每个阶段把状态写进 `runs/<侧>/state.json`：`seeded`（已铺工作区）、`running`（容器在跑）、
`collected`（轨迹已收）、`pushed`（已推送）、`no_changes`（零改动，待重跑）、`failed`（超限失败）。

`run` / `pipeline` 会跳过状态是 `pushed` 的两侧；要重来就显式加 `--rerun`，
它先把旧证据归档到 `attempts/`，再重新铺工作区。
