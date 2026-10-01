#!/usr/bin/env python3
"""验收数据预览：把父目录的 solo-gsb-result.xlsx 渲染成单文件页面，并起一个本地服务。

用法：
  python3 scripts/gsb_preview.py run    --parent <P> [--port 8899] [--detach] [--range 6-23]
  python3 scripts/gsb_preview.py render --parent <P> [--range 6-23]
  python3 scripts/gsb_preview.py stop   --parent <P>

`run` 会先渲染 `<P>/solo-gsb-result.html`，再在 127.0.0.1 上起带 HTTP Range 的静态服务
（Range 是录屏能拖动进度条的前提，python3 -m http.server 不支持），打印可访问地址。
页面里录屏用相对路径，所以直接双击 HTML（file://）也能看。
"""

from __future__ import annotations

import argparse
import http.server
import html
import json
import os
import re
import signal
import socketserver
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import gsb_common as C  # noqa: E402

PAGE_NAME = "solo-gsb-result.html"
PORT_FILE = "gsb-preview.json"
RANGE_RE = re.compile(r"bytes=(\d*)-(\d*)")
SIDE_COLUMNS = {
    "A": {"model": "A-模型名称", "session": "A-SessionID", "trace": "A-轨迹文件",
          "commit": "A-产物快照", "video": "A-运行录屏"},
    "B": {"model": "B-模型名称", "session": "B-SessionID", "trace": "B-轨迹文件",
          "commit": "B-产物快照", "video": "B-运行录屏"},
}
PROFILE_COLUMNS = ("任务难度", "语言/框架", "Harness", "Harness 版本", "操作系统", "环境可复现等级", "初始环境快照")


# ---------------------------------------------------------------- 渲染

def load_rows(parent: Path, numbers: list[int] | None = None) -> list[dict]:
    import openpyxl

    path = parent / C.RESULT_NAME
    if not path.exists():
        raise C.GsbError(f"找不到结果表: {path}")
    workbook = openpyxl.load_workbook(path, read_only=True)
    sheet = workbook["gsb"] if "gsb" in workbook.sheetnames else workbook.worksheets[0]
    rows = list(sheet.iter_rows(values_only=True))
    if not rows:
        raise C.GsbError(f"{path} 是空的")
    header = [str(cell).strip() if cell is not None else "" for cell in rows[0]]
    out = []
    for raw in rows[1:]:
        record = {header[i]: raw[i] for i in range(min(len(header), len(raw)))}
        if record.get("编号") in (None, ""):
            continue
        if numbers and int(record.get("编号") or 0) not in numbers:
            continue
        record = {key: ("" if value is None else value) for key, value in record.items()}
        folder = str(record.get("子文件夹名称") or "").strip()
        if folder:
            for side in ("A", "B"):
                column = f"{side}-模型名称"
                if not str(record.get(column) or "").strip():
                    record[column] = C.side_model_name(parent, folder, side)
        out.append(record)
    return out


def media_href(path_text: str, base: Path) -> str:
    """页面就放在父目录里，任务目录下的文件用相对路径：file:// 与 http:// 都能播。"""
    text = str(path_text or "")
    if not text:
        return ""
    try:
        return str(Path(text).resolve().relative_to(base))
    except Exception:
        return "file://" + text


def render_card(record: dict, base: Path) -> str:
    number = html.escape(str(record.get("编号", "")))
    folder = html.escape(str(record.get("子文件夹名称", "")))
    verdict = str(record.get("GSB 结论", "")).strip()
    state = str(record.get("数据状态", "")).strip()
    task_type = html.escape(str(record.get("任务类型", "")))
    difficulty = html.escape(str(record.get("任务难度", "")))
    prompt = html.escape(str(record.get("User Prompt", "")))
    reason = html.escape(str(record.get("GSB 理由", "")))
    remark = html.escape(str(record.get("备注", "")))
    updated = html.escape(str(record.get("更新时间", "")))
    submit = html.escape(str(record.get("提交状态", "")))
    deadline = {}
    try:
        deadline = C.deadline_for_task(base, str(record.get("子文件夹名称", "")))
    except Exception:  # noqa: BLE001 - 预览页不该因为时效算不出来整页崩掉
        deadline = {}
    deadline_chip = ""
    if deadline.get("剩余秒") is not None:
        css = {"missed": "chip-late", "urgent": "chip-due"}.get(deadline["状态"], "chip-submit")
        label = html.escape(C.humanize_seconds(deadline["剩余秒"]))
        deadline_chip = (f'<span class="chip {css}" title="产出 '
                         f'{html.escape(str(deadline.get("产出时间", "")))} / 截止 '
                         f'{html.escape(str(deadline.get("提交截止", "")))}">提交截止 {label}</span>')
    integrity = {}
    for side in ("A", "B"):
        integrity[side] = {
            "score": str(record.get(f"{side}-完整性打分", "") or "").strip(),
            "text": html.escape(str(record.get(f"{side}-完整性描述", "") or "")),
        }
    search_blob = " ".join(str(record.get(key, "")) for key in
                           ("编号", "子文件夹名称", "User Prompt", "GSB 理由", "备注",
                            "A-模型名称", "B-模型名称",
                            "A-完整性描述", "B-完整性描述")).lower()

    sides = []
    for side, columns in SIDE_COLUMNS.items():
        session = html.escape(str(record.get(columns["session"], "")))
        model = html.escape(str(record.get(columns["model"], "")))
        trace = str(record.get(columns["trace"], ""))
        commit = str(record.get(columns["commit"], ""))
        video = str(record.get(columns["video"], ""))
        commit_short = html.escape(commit.rsplit("/", 1)[-1][:12]) if commit else ""
        commit_href = html.escape(commit, quote=True)
        commit_html = (f'<a href="{commit_href}" target="_blank" rel="noopener">{commit_short}</a>'
                       if commit else '<span class="muted">-</span>')
        trace_href = html.escape(media_href(trace, base), quote=True)
        trace_html = (f'<a href="{trace_href}" title="{html.escape(trace)}">round-1.jsonl</a>'
                      if trace else '<span class="muted">-</span>')
        if video:
            video_href = html.escape(media_href(video, base), quote=True)
            video_html = (f'<video controls preload="none" src="{video_href}"></video>'
                          f'<a class="path" href="{video_href}" title="{html.escape(video)}">'
                          f'{html.escape(video.split("/")[-1])}</a>')
        else:
            video_html = '<span class="muted">-</span>'
        sides.append(f"""
        <div class="side side-{side.lower()}">
          <div class="side-head"><span class="side-tag">{side}</span>
            <span class="session" title="{session}">{session or '-'}</span></div>
          <div class="kv"><span>模型</span><span>{model or '-'}</span></div>
          <div class="kv"><span>轨迹</span>{trace_html}</div>
          <div class="kv"><span>产物</span>{commit_html}</div>
          <div class="kv video-row"><span>运行录屏</span><div class="video-box">{video_html}</div></div>
        </div>""")

    profile = "".join(
        f'<span class="chip chip-soft">{html.escape(name)}：{html.escape(str(record.get(name, "")))}</span>'
        for name in PROFILE_COLUMNS if str(record.get(name, "")).strip())
    integrity_parts = []
    for side in ("A", "B"):
        score = integrity[side]["score"]
        body = integrity[side]["text"] or '<span class="muted">未填写</span>'
        score_html = (f'{html.escape(score)} / 5' if score
                      else '<span class="muted">未打分</span>')
        integrity_parts.append(
            f'<div class="integrity-side">'
            f'<div class="integrity-head"><span class="side-tag">{side}</span>'
            f'<span class="integrity-score score-{html.escape(score) or "x"}">'
            f'{score_html}</span>'
            f'<button class="copy" type="button">复制</button></div>'
            f'<p class="pre">{body}</p></div>')
    integrity_html = "".join(integrity_parts)
    verdict_class = {"A 更好": "v-a", "B 更好": "v-b", "Same": "v-same"}.get(verdict, "v-other")
    state_class = "s-ok" if state == "有效" else "s-bad"

    return f"""
<article class="card" data-number="{number}" data-verdict="{html.escape(verdict)}"
         data-type="{task_type}" data-state="{html.escape(state)}"
         data-search="{html.escape(search_blob, quote=True)}">
  <header class="card-head">
    <div class="head-left">
      <span class="number">#{number}</span>
      <span class="folder">{folder}</span>
      <span class="chip">{task_type}</span>
      <span class="chip">{difficulty}</span>
    </div>
    <div class="head-right">
      <span class="verdict {verdict_class}">{html.escape(verdict or '未判定')}</span>
      <span class="state {state_class}">{html.escape(state or '-')}</span>
      {f'<span class="chip chip-submit">{submit}</span>' if submit else ''}
      {deadline_chip}
      <span class="muted small">{updated}</span>
    </div>
  </header>

  <section class="block prompt">
    <div class="block-title">题面</div>
    <p class="clamp">{prompt}</p>
    <button class="toggle" type="button">展开</button>
  </section>

  <section class="sides">{''.join(sides)}</section>

  <section class="block integrity">
    <div class="block-title">交付完整性（A / B 各自评这一次跑的交付）</div>
    <div class="integrity-grid">
      {integrity_html}
    </div>
  </section>

  <section class="block reason">
    <div class="block-title">GSB 理由<button class="copy" type="button">复制</button></div>
    <p class="pre">{reason}</p>
  </section>

  {f'<section class="block remark"><div class="block-title">备注</div><p class="pre">{remark}</p></section>' if remark else ''}

  <footer class="card-foot"><div class="chips">{profile}</div></footer>
</article>"""


PAGE_TEMPLATE = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>CC GSB 验收数据预览 · __PARENT_NAME__</title>
<style>
  :root { --bg:#f5f6f8; --card:#fff; --line:#e5e7eb; --text:#1f2329; --muted:#8a9099;
          --a:#2563eb; --b:#d97706; --same:#6b7280; --ok:#16a34a; --bad:#dc2626; }
  * { box-sizing:border-box; }
  body { margin:0; background:var(--bg); color:var(--text);
    font:14px/1.6 -apple-system,"PingFang SC","Helvetica Neue",Arial,sans-serif; }
  a { color:var(--a); text-decoration:none; }
  a:hover { text-decoration:underline; }
  header.page { position:sticky; top:0; z-index:10; background:#fff;
    border-bottom:1px solid var(--line); padding:14px 20px 10px; }
  .title-row { display:flex; align-items:baseline; gap:12px; flex-wrap:wrap; }
  h1 { font-size:18px; margin:0; }
  .sub { color:var(--muted); font-size:12px; }
  .summary { display:flex; gap:8px; flex-wrap:wrap; margin-top:8px; }
  .toolbar { display:flex; gap:10px; flex-wrap:wrap; align-items:center; margin-top:10px; }
  input[type=search], select { height:32px; border:1px solid var(--line); border-radius:8px;
    padding:0 10px; background:#fff; font-size:13px; color:var(--text); }
  input[type=search] { min-width:260px; }
  .filters { display:flex; gap:6px; }
  .chip { display:inline-block; padding:2px 8px; border-radius:20px; font-size:12px;
    background:#f1f3f5; color:#4b5563; border:1px solid transparent; }
  .chip-soft { background:#fff; border-color:var(--line); }
  .chip-submit { background:#eff6ff; color:#1d4ed8; }
  .chip-due { background:#fff7ed; color:#c2410c; font-weight:600; }
  .chip-late { background:#fef2f2; color:var(--bad); font-weight:600; }
  button.chip { cursor:pointer; }
  button.chip.active { background:#1f2329; color:#fff; }
  main { padding:18px 20px 60px; max-width:1500px; margin:0 auto; }
  .card { background:var(--card); border:1px solid var(--line); border-radius:14px;
    padding:16px 18px; margin-bottom:16px; }
  .card-head { display:flex; justify-content:space-between; gap:12px; flex-wrap:wrap;
    align-items:center; padding-bottom:10px; border-bottom:1px dashed var(--line); }
  .head-left,.head-right { display:flex; gap:8px; align-items:center; flex-wrap:wrap; }
  .number { font-weight:700; font-size:15px; }
  .folder { font-family:ui-monospace,SFMono-Regular,Menlo,monospace; font-size:12px; color:#374151; }
  .verdict { padding:3px 12px; border-radius:20px; font-weight:600; color:#fff; font-size:13px; }
  .v-a { background:var(--a); } .v-b { background:var(--b); } .v-same { background:var(--same); }
  .v-other { background:#9ca3af; }
  .state { padding:2px 10px; border-radius:20px; font-size:12px; }
  .s-ok { background:#ecfdf5; color:var(--ok); } .s-bad { background:#fef2f2; color:var(--bad); }
  .block { margin-top:12px; }
  .block-title { font-size:12px; color:var(--muted); margin-bottom:4px;
    display:flex; align-items:center; gap:8px; }
  .clamp { margin:0; display:-webkit-box; -webkit-line-clamp:2; -webkit-box-orient:vertical;
    overflow:hidden; color:#374151; }
  .clamp.open { -webkit-line-clamp:unset; display:block; }
  .toggle,.copy { font-size:12px; border:1px solid var(--line); background:#fff;
    border-radius:6px; padding:1px 8px; cursor:pointer; color:#4b5563; }
  .copy.copied { color:var(--ok); border-color:var(--ok); }
  .pre { margin:0; white-space:pre-wrap; }
  .reason .pre { background:#fbfcfd; border:1px solid var(--line); border-radius:10px; padding:10px 12px; }
  .remark .pre { color:#4b5563; }
  .integrity-grid { display:grid; grid-template-columns:1fr 1fr; gap:12px; }
  .integrity-side { border:1px solid var(--line); border-radius:10px; padding:10px 12px; background:#fcfcfd; }
  .integrity-head { display:flex; align-items:center; gap:8px; margin-bottom:6px; }
  .integrity-head .copy { margin-left:auto; }
  .integrity-score { font-weight:700; font-size:12px; border-radius:999px; padding:1px 10px;
    border:1px solid var(--line); }
  .score-5 { color:#0f766e; border-color:#99f6e4; background:#f0fdfa; }
  .score-4 { color:#1d4ed8; border-color:#bfdbfe; background:#eff6ff; }
  .score-3 { color:#b45309; border-color:#fde68a; background:#fffbeb; }
  .score-2 { color:#c2410c; border-color:#fed7aa; background:#fff7ed; }
  .score-1 { color:#b91c1c; border-color:#fecaca; background:#fef2f2; }
  .score-x { color:var(--muted); }
  .sides { display:grid; grid-template-columns:1fr 1fr; gap:12px; margin-top:12px; }
  .side { border:1px solid var(--line); border-radius:10px; padding:10px 12px; background:#fcfcfd; }
  .side-a { border-left:4px solid var(--a); } .side-b { border-left:4px solid var(--b); }
  .side-head { display:flex; justify-content:space-between; align-items:center; margin-bottom:6px; gap:8px; }
  .side-tag { font-weight:700; }
  .session { font-family:ui-monospace,SFMono-Regular,Menlo,monospace; font-size:11px;
    color:var(--muted); overflow:hidden; text-overflow:ellipsis; }
  .kv { display:flex; gap:8px; font-size:12px; color:#4b5563; }
  .kv > span:first-child { color:var(--muted); min-width:56px; }
  .video-box { display:flex; flex-direction:column; gap:4px; flex:1; }
  video { width:100%; max-height:210px; background:#000; border-radius:8px; }
  .path { font-size:11px; color:var(--muted); }
  .card-foot { margin-top:12px; padding-top:10px; border-top:1px dashed var(--line); }
  .chips { display:flex; gap:6px; flex-wrap:wrap; }
  .muted { color:var(--muted); } .small { font-size:12px; }
  .empty { text-align:center; color:var(--muted); padding:60px 0; }
  @media (max-width:980px) { .sides { grid-template-columns:1fr; } }
</style>
</head>
<body>
<header class="page">
  <div class="title-row">
    <h1>CC GSB 验收数据预览</h1>
    <span class="sub">__PARENT__ · 共 __TOTAL__ 条 · 生成于 __GENERATED__</span>
  </div>
  <div class="summary">
    <span class="chip chip-soft">总条数：__TOTAL__</span>
    <span class="chip chip-soft">A 更好：__COUNT_A__</span>
    <span class="chip chip-soft">Same：__COUNT_SAME__</span>
    <span class="chip chip-soft">B 更好：__COUNT_B__</span>
  </div>
  <div class="toolbar">
    <input id="q" type="search" placeholder="搜索 编号 / 目录 / 题面 / 理由 / 备注…">
    <div class="filters" id="verdict-filters">
      <button class="chip active" data-verdict="">全部</button>
      <button class="chip" data-verdict="A 更好">A 更好</button>
      <button class="chip" data-verdict="Same">Same</button>
      <button class="chip" data-verdict="B 更好">B 更好</button>
    </div>
    <select id="type"><option value="">全部任务类型</option>__TYPE_OPTIONS__</select>
    <select id="state"><option value="">全部数据状态</option><option value="有效">有效</option><option value="废弃">废弃</option></select>
    <select id="sort"><option value="asc">编号升序</option><option value="desc">编号降序</option></select>
    <button class="chip" id="expand-all" type="button">全部展开题面</button>
    <span class="muted small" id="count"></span>
  </div>
</header>
<main id="list">__CARDS__</main>
<div class="empty" id="empty" hidden>没有符合条件的记录</div>
<script>
const cards = [...document.querySelectorAll('.card')];
const q = document.getElementById('q');
const typeSel = document.getElementById('type');
const stateSel = document.getElementById('state');
const sortSel = document.getElementById('sort');
const countLabel = document.getElementById('count');
const empty = document.getElementById('empty');
const list = document.getElementById('list');
let verdict = '';

document.querySelectorAll('#verdict-filters .chip').forEach(btn => {
  btn.addEventListener('click', () => {
    document.querySelectorAll('#verdict-filters .chip').forEach(b => b.classList.remove('active'));
    btn.classList.add('active');
    verdict = btn.dataset.verdict;
    apply();
  });
});
[q, typeSel, stateSel, sortSel].forEach(el => el.addEventListener('input', apply));

function apply() {
  const text = q.value.trim().toLowerCase();
  let shown = 0;
  cards.forEach(card => {
    const ok = (!text || (card.dataset.search || '').includes(text))
      && (!verdict || card.dataset.verdict === verdict)
      && (!typeSel.value || card.dataset.type === typeSel.value)
      && (!stateSel.value || (card.dataset.state || '').startsWith(stateSel.value));
    card.hidden = !ok;
    if (ok) shown += 1;
  });
  countLabel.textContent = `显示 ${shown} / ${cards.length} 条`;
  empty.hidden = shown !== 0;
  const desc = sortSel.value === 'desc';
  [...cards].sort((a, b) => desc
      ? Number(b.dataset.number) - Number(a.dataset.number)
      : Number(a.dataset.number) - Number(b.dataset.number))
    .forEach(card => list.appendChild(card));
}

cards.forEach(card => {
  const toggle = card.querySelector('.toggle');
  const text = card.querySelector('.clamp');
  if (toggle) toggle.addEventListener('click', () => {
    text.classList.toggle('open');
    toggle.textContent = text.classList.contains('open') ? '收起' : '展开';
  });
  // 卡片里现在有多个复制按钮（完整性 A / B、GSB 理由）：各自复制自己那一块的正文
  card.querySelectorAll('.copy').forEach(copy => {
    copy.addEventListener('click', async () => {
      const scope = copy.closest('.integrity-side') || copy.closest('.block') || card;
      const target = scope.querySelector('.pre') || scope;
      try { await navigator.clipboard.writeText(target.innerText); } catch (e) {}
      copy.textContent = '已复制'; copy.classList.add('copied');
      setTimeout(() => { copy.textContent = '复制'; copy.classList.remove('copied'); }, 1500);
    });
  });
});

document.getElementById('expand-all').addEventListener('click', event => {
  const open = event.target.textContent.includes('全部展开');
  cards.forEach(card => {
    card.querySelector('.clamp').classList.toggle('open', open);
    const toggle = card.querySelector('.toggle');
    if (toggle) toggle.textContent = open ? '收起' : '展开';
  });
  event.target.textContent = open ? '全部收起题面' : '全部展开题面';
});

// 录屏默认按需加载，点开播放时把整段读进来，避免个别静态服务不支持 Range 时拖不动进度条
document.querySelectorAll('video').forEach(video => {
  video.addEventListener('play', () => { video.preload = 'auto'; }, { once: true });
});

apply();
</script>
</body>
</html>
"""


def build_page(parent: Path, numbers: list[int] | None = None) -> Path:
    records = load_rows(parent, numbers)
    cards = "\n".join(render_card(record, parent) for record in records)
    counts: dict[str, int] = {}
    types: dict[str, int] = {}
    for record in records:
        counts[str(record.get("GSB 结论", "")).strip()] = counts.get(str(record.get("GSB 结论", "")).strip(), 0) + 1
        types[str(record.get("任务类型", "")).strip()] = types.get(str(record.get("任务类型", "")).strip(), 0) + 1
    type_options = "".join(
        f'<option value="{html.escape(name)}">{html.escape(name)}（{count}）</option>'
        for name, count in sorted(types.items(), key=lambda item: -item[1]))
    page = (PAGE_TEMPLATE
            .replace("__PARENT_NAME__", html.escape(parent.name))
            .replace("__PARENT__", html.escape(str(parent)))
            .replace("__GENERATED__", datetime.now().strftime("%Y-%m-%d %H:%M"))
            .replace("__CARDS__", cards)
            .replace("__TYPE_OPTIONS__", type_options)
            .replace("__TOTAL__", str(len(records)))
            .replace("__COUNT_A__", str(counts.get("A 更好", 0)))
            .replace("__COUNT_SAME__", str(counts.get("Same", 0)))
            .replace("__COUNT_B__", str(counts.get("B 更好", 0))))
    target = parent / PAGE_NAME
    target.write_text(page, encoding="utf-8")
    return target


# ---------------------------------------------------------------- 本地服务

class RangeRequestHandler(http.server.SimpleHTTPRequestHandler):
    """带 206 Partial Content 的静态服务：录屏要能拖进度条就得支持 Range。"""

    def __init__(self, *args, directory: str = ".", **kwargs):
        super().__init__(*args, directory=directory, **kwargs)

    def end_headers(self) -> None:
        try:
            buffered = b"".join(getattr(self, "_headers_buffer", []) or [])
            if b"Accept-Ranges" not in buffered:
                self.send_header("Accept-Ranges", "bytes")
        except Exception:
            pass
        super().end_headers()

    def send_head(self):
        header = self.headers.get("Range")
        path = self.translate_path(self.path)
        if not header or os.path.isdir(path):
            return super().send_head()
        match = RANGE_RE.fullmatch(header.strip())
        if not match:
            return super().send_head()
        try:
            handle = open(path, "rb")
        except OSError:
            self.send_error(404, "File not found")
            return None
        size = os.fstat(handle.fileno()).st_size
        start = int(match.group(1)) if match.group(1) else 0
        end = int(match.group(2)) if match.group(2) else size - 1
        end = min(end, size - 1)
        if start > end or start >= size:
            handle.close()
            self.send_response(416)
            self.send_header("Content-Range", f"bytes */{size}")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return None
        self.send_response(206)
        self.send_header("Content-Type", self.guess_type(path))
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.send_header("Content-Length", str(end - start + 1))
        self.end_headers()
        handle.seek(start)
        return _LimitedReader(handle, end - start + 1)


class _LimitedReader:
    def __init__(self, handle, remaining: int) -> None:
        self._handle = handle
        self._remaining = remaining

    def read(self, size: int = -1) -> bytes:
        if self._remaining <= 0:
            return b""
        if size is None or size < 0:
            size = self._remaining
        chunk = self._handle.read(min(size, self._remaining))
        self._remaining -= len(chunk)
        return chunk

    def close(self) -> None:
        self._handle.close()


class PreviewServer(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True


def port_file(parent: Path) -> Path:
    return parent / "runs" / PORT_FILE


def serve(parent: Path, port: int) -> None:
    run_dir = parent / "runs"
    run_dir.mkdir(parents=True, exist_ok=True)
    with PreviewServer(("127.0.0.1", port), lambda *args, **kwargs: RangeRequestHandler(
            *args, directory=str(parent), **kwargs)) as httpd:
        C.write_json(port_file(parent), {"pid": os.getpid(), "port": port,
                                         "url": f"http://127.0.0.1:{port}/{PAGE_NAME}",
                                         "page": str(parent / PAGE_NAME),
                                         "started_at": C.now_iso()})
        print(f"预览地址：http://127.0.0.1:{port}/{PAGE_NAME}", flush=True)
        try:
            httpd.serve_forever()
        finally:
            try:
                port_file(parent).unlink()
            except OSError:
                pass


def stop(parent: Path) -> dict:
    info = C.read_json(port_file(parent), {}) or {}
    pid = int(info.get("pid") or 0)
    if not pid:
        return {"stopped": False, "note": "没有记录在跑的预览服务"}
    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        pass
    for _ in range(20):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            break
        time.sleep(0.2)
    try:
        port_file(parent).unlink()
    except OSError:
        pass
    return {"stopped": True, "pid": pid, "port": info.get("port")}


# ---------------------------------------------------------------- 入口

def cmd_run(args) -> None:
    parent = Path(args.parent).expanduser().resolve()
    numbers = C.parse_range(args.range) if args.range else None
    page = build_page(parent, numbers)
    if args.detach:
        argv = [sys.executable, os.path.abspath(__file__), "serve",
                "--parent", str(parent), "--port", str(args.port)]
        log = (parent / "runs" / "gsb-preview.log")
        log.parent.mkdir(parents=True, exist_ok=True)
        with log.open("a", encoding="utf-8") as handle:
            process = subprocess.Popen(argv, stdout=handle, stderr=subprocess.STDOUT,
                                       stdin=subprocess.DEVNULL, start_new_session=True)
        time.sleep(1.2)
        C.print_json({"parent": str(parent), "page": str(page),
                      "url": f"http://127.0.0.1:{args.port}/{PAGE_NAME}",
                      "pid": process.pid, "log": str(log)})
        return
    C.print_json({"parent": str(parent), "page": str(page), "rows": len(load_rows(parent, numbers))})
    serve(parent, args.port)


def cmd_render(args) -> None:
    parent = Path(args.parent).expanduser().resolve()
    numbers = C.parse_range(args.range) if args.range else None
    records = load_rows(parent, numbers)
    page = build_page(parent, numbers)
    C.print_json({"parent": str(parent), "page": str(page), "rows": len(records)})


def cmd_serve(args) -> None:
    serve(Path(args.parent).expanduser().resolve(), args.port)


def cmd_stop(args) -> None:
    C.print_json({"parent": str(args.parent), **stop(Path(args.parent).expanduser().resolve())})


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="CC GSB 验收数据预览")
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("run", "render", "serve", "stop"):
        p = sub.add_parser(name)
        p.add_argument("--parent", required=True)
        if name in ("run", "serve"):
            p.add_argument("--port", type=int, default=8899)
        if name in ("run", "render"):
            p.add_argument("--range", default="", help="只预览指定编号，例如 6-23")
        if name == "run":
            p.add_argument("--detach", action="store_true", help="后台起服务并打印地址")
    return parser


def main() -> None:
    args = build_parser().parse_args()
    handler = {"run": cmd_run, "render": cmd_render, "serve": cmd_serve, "stop": cmd_stop}[args.command]
    try:
        handler(args)
    except C.GsbError as exc:
        C.die(str(exc))


if __name__ == "__main__":
    main()
