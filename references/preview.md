# 验收数据预览页

用户要看这批数据长什么样时用，命令只有三条：

```bash
python3 scripts/gsb_preview.py run    --parent "$PARENT" --port 8899 --detach   # 渲染 + 起服务
python3 scripts/gsb_preview.py render --parent "$PARENT"                        # 只刷新 HTML
python3 scripts/gsb_preview.py stop   --parent "$PARENT"                        # 关服务
```

`run` 先渲染 `<父目录>/solo-gsb-result.html`，再在 `127.0.0.1:<port>` 上起静态服务，打印
`http://127.0.0.1:<port>/solo-gsb-result.html`；`--range 6-23` 只渲染指定编号，默认整表。
服务信息写到 `runs/gsb-preview.json`（pid / port / url / 页面路径），日志在 `runs/gsb-preview.log`。
拿到地址后用内置浏览器打开并 `markDeliverable`，不要让用户自己拼路径。

## 页面里有什么

一条数据一张卡：

- 头部：编号、任务目录、任务类型、难度、结论徽标（A 更好／Same／B 更好）、数据状态、
  已提交冻结的会额外挂一个提交状态标签、更新时间；
- 题面：默认收两行，点「展开」看全；
- A／B 两侧并排：SessionID、`traces/<侧>/round-1.jsonl` 链接、产物快照的 GitHub 链接、
  内嵌录屏（点开即播）；
- 交付完整性（甲方 2026-09-23 新增）：A／B 两侧并排显示打分（5 到 1 分带不同底色）与描述，
  各带复制按钮；还没打分的记录显示「未打分／未填写」，一眼能看出缺哪几条；
- GSB 理由（带复制按钮，方便粘到别处）与备注；
- 页脚：语言/框架、Harness 与版本、操作系统、环境可复现等级、初始环境快照。

顶部工具栏：全文搜索（编号／目录／题面／理由／备注／两侧完整性描述）、按结论筛选、按任务类型筛选、按数据状态
筛选、编号升序/降序、一键展开全部题面，右侧实时显示「显示 N / 总数 条」。

## 为什么必须用它起服务

录屏要能点进度条跳到任意时间，前提是服务支持 HTTP Range：浏览器加载媒体时先发
`Range: bytes=0-`，服务端要回 `206 Partial Content` 加 `Content-Range`。`python3 -m http.server`
不支持 Range，会把整份文件用 200 返回，Chrome 于是把录屏当成不可随机访问的资源，原生进度条
直接置灰——点不动、拖不动。`gsb_preview.py` 里自带 Range 处理，别退回 `http.server`。

页面里的媒体用相对路径，所以直接双击 HTML（`file://`）也能播、能拖；内置浏览器出于策略不允许
打开 `file://`，给用户看的时候走这个本地服务。

## 收尾

- 结果表加了行，重跑 `run`（或 `render`）就刷新页面，不用手工改 HTML；
- 预览服务是常驻进程，不用了就 `stop`，别让它一直占着端口；
- **往平台写会自动停**：`gsb_submit.py submit / fix / audit` 加 `--execute` 时先停掉这一批
  的预览服务（页面是渲染时的快照，提交时留着会误导），停在输出的 `预览服务` 字段；
  想保留就加 `--keep-preview`，停完要再看重新 `run` 一份；
- 页面只读本地 Excel 与任务目录，不写结果表、不碰产物、不动录屏。
