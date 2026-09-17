# 录屏：720p、90 秒以内、含启动与功能演示

两次跑各录一段，落 `records/A/recording.mp4` 与 `records/B/recording.mp4`。
录的是产物实际运行，跑不起来也要录，把报错过程录出来，不要剪掉失败片段。

## 起不来就停在这里

启动复核不过关（`setup_cmd` 失败，或者启动命令跑完端口没起来）时：

1. 录到的就到这里，保留启动失败那一段，不再补录、不再重试；
2. **不修代码、不改配置、不换启动命令**去把它跑起来——录屏阶段只读，改了就换了产物；
3. `recording.json` 里落 `startup_failed` 与 `failed_reason`，`startup.listening=false`，
   页面段直接跳过（没有服务可演示）；
4. 这一侧的启动失败照实写进 GSB 理由，口径是产物起不来，不许写录制或验收时起不来
   （见 [gsb-reason.md](gsb-reason.md) 的「产物起不来怎么写」）。

`--retry-failed` 只用于环境类抖动（比如上次窗口录制挂了），**默认跳过 `startup_failed` 的侧**：
产物起不来就按事实写进理由，不是等它被修好再录一遍；确实要重录得显式加
`--retry-startup-failed`。

## 硬约束

- 分辨率 1280×720，编码 H.264 + yuv420p，时长 90 秒以内。
- 画面里只允许出现终端窗口与产品页面，不许把桌面、聊天软件、通知录进去。
- 内容包含启动与一次简单功能运行，演示步骤 1~2 步。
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

# 检查哪些侧还缺 / 尺寸时长不合格 / 上次失败原因
python3 scripts/gsb_recorder.py check --parent "$PARENT"
```

`--parallel` 默认 1（串行）。窗口录制会占用用户桌面，只有确认环境干净时才考虑调大。

## 三段式做法

### 第一段：终端启动

开一个终端窗口跑项目启动命令，用窗口录制抓这一段：

```bash
screencapture -x -o -v -V 12 -l <终端窗口号> /tmp/start.mov
```

### 第二段：页面功能演示

用后台浏览器打开服务地址，按这道题写好的演示步骤走 1~2 步，同时录页面视频
（浏览器上下文开 `recordVideo`，尺寸设 1280×720）。这一段不占用用户桌面。

### 第三段：拼接

两段合并成一个文件，统一到 720p：

```bash
<ffmpeg> -y -i start.mov -vf scale=1280:720:force_original_aspect_ratio=decrease,pad=1280:720:-1:-1 \
  -r 30 -c:v libx264 -pix_fmt yuv420p /tmp/start-720p.mp4
# 页面段同样处理，然后
<ffmpeg> -y -f concat -safe 0 -i list.txt -c copy records/A/recording.mp4
```

拼接后校验：时长 ≤ 90 秒、分辨率正好 1280×720。超时就把页面段的操作减到一步重录。

## 本机实测过的事实，别重复踩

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
- 屏幕录制权限本机已具备（能读到窗口标题、录到真实画面）。换机器要重新授权。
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
- `serve_cmd`：在终端窗口里跑，`{port}` 会替换成分配到的端口。要同时起多个服务就写在一个
  shell 命令里（前端的端口由 `{port}` 决定，后端的固定端口写死在命令里）。
- 支持的动作：`click`、`fill`、`set_files`（上传本地文件，写 `path` 或 `files`）、
  `press`、`wait`、`wait_for`，除 `wait` 外都需要 `selector`。

## 停服务与收尾

停服务是按**终端会话的 tty** 停的：录屏窗口里的所有进程（前端、后端、它们拉起的子进程）
都挂在同一个 tty 上，一次性全部收掉，最后回读端口确认已释放。
不要按端口杀进程，也不能碰到用户自己终端里的进程。

关窗口也只用自己那个窗口 id，先给 tab 发 `exit` 再关，关完回读窗口列表确认。

## 约束

- 录屏串行：同一时刻只有一条记录在录，避免多个浏览器与服务抢 CPU。
- 起服务用项目自己的启动命令，端口按 `5100 + 编号`（B 侧从 `5500 + 编号` 起），
  被占用就顺延到下一个空闲端口，只改启动参数，不动项目配置。
- 录完把服务停干净并确认端口释放；只停自己起的进程组，不许按端口杀进程。
- 产物起不来属于这道题的结论，照录不误，并在事实卡里记下失败命令与报错原文。
