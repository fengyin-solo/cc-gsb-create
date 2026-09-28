# 录屏：720p、90 秒以内、含启动与功能演示

两次跑各录一段，落 `records/A/recording.mp4` 与 `records/B/recording.mp4`。
录的是产物实际运行，跑不起来也要录，把报错过程录出来，不要剪掉失败片段。

默认启动段用 **headless PTY**：在伪终端里跑真实 `serve_cmd`，把真实 stdout / stderr
与回车换行按时间渲染成终端画面，再用 Playwright 录成视频；原始 ANSI 控制序列保留在
raw log 里用于复核。整个过程不打开
Terminal.app、不占当前桌面，也不需要屏幕录制权限。旧的 Terminal 窗口录制保留为
`--terminal-capture window`，只在需要核对窗口画面时显式使用。

## 起不来分两种，别混在一起

**setup 没过**（`setup_cmd` 退出码非 0：装依赖超时、构建失败这类）是**我们自己的**
准备步骤没跑通，不是产物的事实，所以按无效轮处理：

- `recording.json` 记 `setup_failed` 与 `startup_failed`，`ok=false`；
- 这一版不再白等 150 秒启动复核，直接录一小段报错现场（默认 14 秒）；
- 守护脚本会按"缺录屏"自动补录，最多 3 次（`MAX_AUTO_RECORD_ATTEMPTS`），
  补不动就写进 `stuck_recordings` 报给人工，不再空转；
- `gsb_reason.py check` 也会拦住不给写理由（事实卡里 `setup_rc != 0`）；
  补录成功后 `setup_rc` 归 0，理由照常可以写。

存量项目里 2026-09-19 之前写的记录没有 `setup_failed` 字段，按 `startup_failed`
的写法认（`setup_cmd 退出码 …`），口径同上。

**产物起不来**（setup 正常、启动命令跑完端口没起来）时，这是产物的事实，照实录：

1. 录到的就到这里，保留启动失败那一段，不再补录、不再重试；
2. **不修代码、不改配置、不换启动命令**去把它跑起来——录屏阶段只读，改了就换了产物；
3. `recording.json` 里落 `startup_failed` 与 `failed_reason`，`startup.listening=false`，
   页面段直接跳过（没有服务可演示）；
4. 这一侧的启动失败照实写进 GSB 理由，口径是产物起不来，不许写录制或验收时起不来
   （见 [gsb-reason.md](gsb-reason.md) 的「产物起不来怎么写」）。

`gsb_recorder.py check` 只把第 2 种当合格数据（可以有 `startup_failed`），第 1 种会
作为问题列出来；守护脚本判断"缺不缺录屏"走的是同一套口径（`recording_state`），
不再只看 `recording.mp4` 在不在。

## 准备与录制分开：setup 并行、录制串行

`setup_cmd`（`docker compose down -v` + 重建镜像，实测一条 350 秒左右）不碰屏幕，
所以现在拆成两步：

1. **预准备**（`prepare_side`）：录制之前先把 A / B 两侧的 `setup_cmd` **并行**跑完；
2. **录制**（`record_side`）：一次只录一个侧，带上预准备的结论，不再跑第二遍 setup。

一条 382.5 秒的录屏里，可用素材只有 30 秒，其余都在 setup；拆开以后串行段就只剩
录终端与录页面那几十秒。两侧共用一个 compose 项目名或共享数据卷的项目，在
`recording-plan.json` 里写 `"prepare_parallel": false` 关掉并行准备。

`--retry-failed` 只用于环境类抖动（比如上次窗口录制挂了），**默认跳过 `startup_failed` 的侧**：
产物起不来就按事实写进理由，不是等它被修好再录一遍；确实要重录得显式加
`--retry-startup-failed`。

重录不会覆盖已有的合格录屏：新的一版先录到 `recording.new.mp4`，验完才替换
`recording.mp4`；这一版没录到东西时，旧录屏原样保留，失败现场写进
`records/<侧>/attempts/<时间>.json`（最新一次同时写 `attempts/latest.json`）。
`gsb_recorder.py check` 会把缺页面段、启动段太短、启动段没录到就绪时刻、上次重录失败
都列出来，另外把没有两段记录的老格式录屏标成 `old_format` 提醒重录（重录用 `--force`，
产物起不来的那侧要显式加 `--retry-startup-failed`）。

**已提交的记录冻结**：结果表里写了提交状态的编号不再自动重录、重写或重新取证；
要动得先清掉表里的提交状态，或者显式加 `--force`。理由校验对这类记录也只查风格，
不再要求重跑事实卡（平台那份证据不能换）。

## 开跑前先体检

```bash
python3 scripts/gsb_recorder.py doctor
```

按当前采集模式一次把缺的东西说清，避免跑到一半才发现依赖不足。
`run --execute` 之前会自动跑一遍，没过就停下（确实要跳过加 `--skip-doctor`）。

默认 `--terminal-capture headless` 时，体检只检查 ffmpeg、Playwright 与 PTY 启动能力，
不要求 Terminal 自动化权限或屏幕录制权限。

只有显式切回 `--terminal-capture window` 时，才检查终端开窗。窗口模式有两条路：

- `applescript`：`do script` 开窗再按窗口号录，需要把 Apple 事件发给 Terminal 的自动化权限；
- `document`：写一个 `.terminal` 文档用 `open -a Terminal` 打开，**不需要自动化授权**，
  本机就是走这条；
- `--window-mode auto`（默认）先试前一条，失败自动退回后一条，日志里会写明用的是哪条。

## 硬约束

- 分辨率 1280×720，编码 H.264 + yuv420p，时长 90 秒以内。
- 画面里只允许出现终端画面与产品页面，不许把桌面、聊天软件、通知录进去。
- 内容必须包含两段：终端启动（一直录到服务就绪，或者录到启动失败的报错）
  与页面上的功能运行。服务起得来却没有页面段的录屏直接判不合格。
- 启动段至少录 10 秒、压完不超过 50 秒；启动慢的按比例快放，就绪那一刻不能丢。
  收上来的启动段短于 8 秒判不合格；启动等待上限默认 150 秒，到点还没监听就按启动失败录。
- 页面段最少 8 秒，超 90 秒时压页面段，绝不在超时的时侯把页面段整段丢掉。
- 演示步骤 1~2 步。
- 两次录制都用同一套步骤，便于对比。

## 失败隔离与时间上限

录屏是整条链路里最容易卡住的一段（装依赖、起服务、窗口录制、无头浏览器都可能挂住），
所以每一侧都单独设上限，失败了只记这一侧，不拖住后面的条目：

| 参数 | 默认 | 含义 |
|---|---|---|
| `--setup-timeout` | 600 秒 | `setup_cmd`（装依赖、初始化数据库）的硬上限 |
| `--total-timeout` | 900 秒 | 单侧录屏的总墙钟上限，超了在 `recording.json` 里记 `failed_reason` |

窗口录制自己还有一层保护：`screencapture` 在 `TERMINAL_SECONDS + 45` 秒内不返回就直接 kill
并报错。任何一步失败都会写进 `records/<侧>/recording.json` 的 `failed_reason`，
接着录下一侧。

```bash
# 只补缺的（跳过已经有 recording.mp4 的侧）
python3 scripts/gsb_recorder.py run --parent "$PARENT" --range 1-21 --side both \
  --only-missing --execute --confirm RECORD

# 补缺的 + 上次失败的
python3 scripts/gsb_recorder.py run --parent "$PARENT" --range 1-21 --side both \
  --retry-failed --execute --confirm RECORD

# 检查哪些侧还缺 / 尺寸时长不合格 / 缺页面段 / 启动段太短 / 没录到就绪 / 上次重录失败
python3 scripts/gsb_recorder.py check --parent "$PARENT"
```

`--parallel` 默认 1（串行）。headless 模式不占桌面，但仍会同时启动服务与浏览器，
只有确认真实项目之间不会互抢端口、数据卷或 CPU 时才考虑调大。

录屏是**独占资源**：`run --execute` 会在 `<父目录>/runs/recorder.lock` 上拿单实例锁，
已经有一个 recorder 在跑就直接退出并报出对方 pid。headless 不抢屏幕，但会让两侧服务、
构建缓存和 Chromium 互抢资源；窗口模式还额外抢屏幕与 Terminal 窗口。
确认要并行再加 `--allow-concurrent`。

`gsb_runner.py pipeline` 自带的下游队列是例外：A、B 各有一个录屏 worker，可以同时
处理不同侧；同一侧仍严格串行。这样不会让两个进程抢同一个端口，也不会因为等待一侧而
把另一侧拖到最后。

**headless 模式不依赖屏幕解锁**：PTY 与无头浏览器都不调用 `screencapture`，锁屏时也能跑。
只有显式切到 `--terminal-capture window` 时，`record_side` 才会在跑 setup 之前检查屏保状态，
锁着直接报「先解锁再录屏」。

## 三段式做法

### 第一段：终端启动

默认在 PTY 里直接运行项目启动命令，不需要 Terminal.app。录制不再按固定秒数掐断，
而是一边采集真实输出一边探端口：端口起来后再多录 2 秒把就绪日志收进去，起不来就录到
等待上限。这样启动成功的 done 与启动失败的报错都在画面里，不会只录到前半截。

PTY 原始字节（含 ANSI 控制序列）同时写到 `records/<侧>/segments/terminal.raw.log`，
视频里的命令、输出和时间顺序都可以用这份原始记录复核。启动段录完后服务进程继续运行，页面段访问同一个进程，
页面录完才按进程组统一停服务。

```bash
# 默认：PTY 启动 + 终端画面录制，不开窗口
python3 scripts/gsb_recorder.py run --parent "$PARENT" --range 1-21 \
  --side both --terminal-capture headless --execute --confirm RECORD
```

启动段超过 50 秒的按比例快放压到 50 秒以内，页面演示段照旧完整保留。
`--terminal-mode auto` 会一直录到服务就绪；显式 `--terminal-mode fixed` 按固定秒数录。

需要保留旧窗口画面时才显式加 `--terminal-capture window`。窗口模式优先用 AppleScript
操作 Terminal（要自动化权限），没有授权就自动退回 `.terminal` 文档方式；
`gsb_recorder.py doctor --terminal-capture window` 会先告诉你走哪条路。

### 第二段：页面功能演示

用后台浏览器打开服务地址，按这道题写好的演示步骤走 1~2 步，同时录页面视频
（浏览器上下文开 `recordVideo`，尺寸设 1280×720）。这一段不占用用户桌面。

### 第三段：拼接

两段合并成一个文件，统一到 720p：

```bash
# 启动段慢的话先按比例快放（setpts），整段仍在 50 秒以内，就绪那一刻不丢
<ffmpeg> -y -i start.mov -vf setpts=PTS/<ratio>,scale=1280:720:force_original_aspect_ratio=decrease,pad=1280:720:-1:-1 \
  -r 30 -c:v libx264 -pix_fmt yuv420p /tmp/start-720p.mp4
# 页面段按 90 秒减去启动段后的余额裁，然后两段拼起来
<ffmpeg> -y -f concat -safe 0 -i list.txt -c copy records/A/recording.new.mp4
```

拼接后校验：时长 ≤ 90 秒、分辨率正好 1280×720、两段都在（`gsb_recorder.py check`）。
启动段与页面段都固定保留，超预算时先压启动段再压页面段，不做「丢掉页面段」这种截断。

## 本机实测过的事实，别重复踩

- **headless PTY 不弹终端、不占桌面**：`serve_cmd` 在伪终端中运行，真实 stdout / stderr
  写到 `terminal.raw.log`，Playwright 只录渲染后的终端画面。页面段仍使用无头 Chromium，
  服务在页面录完后按进程组停止；实测 66000019-bug-9-A 全程无可见窗口。
- **屏幕睡着时窗口录制会假死**：`CGDisplayIsAsleep` 为 1 的时候，`screencapture -v` 和
  `-v -V <秒>` 都会一直挂着、连输出文件都不建（实测挂满 25 秒仍未结束，SIGINT 也退不出来），
  而同一时刻 `screencapture -x` 单张截图照样成功，所以只看截图会误判成权限没问题。
  录屏前必须先用 `caffeinate -u -t <秒>` 把屏幕叫醒并按住；脚本里已经这么做了，
  `screencapture` 超时不再无限等，超时就直接报错。
- `screencapture -l <窗口号>` 录的是那个窗口自身的内容。**实测把窗口完全盖住，录出来仍是窗口自己的画面**，
  所以录制期间用户可以照常用电脑，只要被录的窗口不最小化、不改尺寸、不关掉。
- `-V <秒>` 是定时录制，不需要手动停。实测录 3 秒得到 3.02 秒。
- `-o` 去掉窗口阴影，画面尺寸更干净。
- Retina 屏上录制输出是点数的 2 倍：`-R 100,100,320,180` 得到 640×360 像素。
  要用区域录制凑 720p，就录 640×360 点。
- 窗口模式需要的屏幕录制权限本机已具备（能读到窗口标题、录到真实画面）；headless 不需要。
- 本机没有把 Apple 事件发给 Terminal 的授权（`-1743`），所以切回窗口模式时实际走的是
  `.terminal` 文档 + `open -a Terminal` 这条路。2026-09-18 实测：文档方式下
  `screencapture -v` 收到 SIGINT 会正常收尾落盘（录 6.58 秒得到 7.35 秒的文件），
  自适应录制拿到的就绪时刻也能记进 `segments.ready_seconds`。
- 本机没有 Homebrew。ffmpeg 用 `imageio-ffmpeg` 自带的静态二进制，
  `python3 -c "import imageio_ffmpeg;print(imageio_ffmpeg.get_ffmpeg_exe())"` 取路径。
- 窗口号用 pyobjc 的 `Quartz.CGWindowListCopyWindowInfo` 枚举，按进程名与窗口标题筛。

## 演示步骤

每道题单独写一份演示步骤（打开哪个地址、点哪里、看到什么），落在
`verify/recording-plan.json`，两次录制共用。写不出来就说明这道题没有可演示的用户路径，
报给用户处理，不要随便点两下凑时长。

## 录制方案里可以写什么

```json
{
  "setup_cmd": "npm --prefix backend install && npm --prefix frontend install && npm --prefix backend run seed",
  "serve_cmd": "(npm --prefix backend run dev > /tmp/gsb-backend.log 2>&1 &) ; npm --prefix frontend run dev -- --port {port}",
  "url": "http://127.0.0.1:{port}/",
  "steps": [
    {"action": "wait_for", "selector": "#app"},
    {"action": "click", "selector": "text=收藏"}
  ]
}
```

- `setup_cmd`：录屏前跑一次，用来装依赖、初始化数据库。它在工作区里跑，失败就直接停下报错。
  这一步必须在**提交推送之后**才有机会执行，依赖目录不会进产物 commit。
- `serve_cmd`：在 headless PTY（或显式选择的终端窗口）里跑，`{port}` 会替换成分配到的端口。要同时起多个服务就写在一个
  shell 命令里（前端的端口由 `{port}` 决定，后端的固定端口写死在命令里）。
- 支持的动作：`click`、`fill`、`set_files`（上传本地文件，写 `path` 或 `files`）、
  `press`、`wait`、`wait_for`、`reload`、`goto`（写 `url` 或 `path`），除 `wait`、
  `reload`、`goto` 外都需要 `selector`。
- 单页应用里有些数据只在首屏挂载时取（例如房间详情），从列表点进详情页只换路由、
  不重新挂载就会停在半成品页面。遇到这种路径先照实点进去，再补一步 `reload`，
  让页面走一遍完整的首次加载；录出来的是产品真实表现，不是我们替它补数据。

## 停服务与收尾

headless 模式按**PTY 进程组**停：前端、后端和它们拉起的子进程都在同一个进程组里，
先发 SIGTERM，超时再 SIGKILL，最后回读端口确认已释放。

`--terminal-capture window` 仍按**终端会话的 tty** 停：录屏窗口里的所有进程一次性收掉。
两种模式都不要按端口杀进程，也不能碰到用户自己终端里的进程。

窗口模式关窗口只用自己那个窗口 id，先给 tab 发 `exit` 再关，关完回读窗口列表确认。
headless 模式没有窗口可关，收尾结果记 `window_closed: not_applicable`。

## 约束

- 独立 `gsb_recorder.py run` 串行；pipeline 下游按 A/B 两条侧队列并行，同一侧串行。
- 起服务用项目自己的启动命令，端口按 `5100 + 编号`（B 侧从 `5500 + 编号` 起），
  被占用就顺延到下一个空闲端口，只改启动参数，不动项目配置。
- 录完把服务停干净并确认端口释放；只停自己起的进程组，不许按端口杀进程。
- 产物起不来属于这道题的结论，照录不误，并在事实卡里记下失败命令与报错原文。
