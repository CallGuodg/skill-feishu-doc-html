#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""飞书云文档 → 离线 HTML｜阶段二：组装单文件 HTML

读阶段一采集的素材，产出**一个 .html 文件**（无外部依赖，双击即用）：
  · 画板 → SVG 矢量以 data URI 内嵌，可无限放大不失真
  · 插图 → 原图 base64 内嵌
  · 内嵌表格 → 从 xlsx 重建为 HTML 表格（保留合并单元格/加粗/对齐/列宽）
  · 左侧目录、代码式灯箱缩放、宽表横向滚动、画板批注编辑器

用法：
  python build.py --work ./work --out "文档名_高清HTML版.html"
"""
from __future__ import annotations

import argparse
import base64
import datetime
import glob
import html
import json
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
FONT_FALLBACK = "Noto Sans SC, Microsoft YaHei, PingFang SC, Source Han Sans SC, sans-serif"

DOC_TITLE = "飞书文档"
TOK2WB: dict = {}
WB_DIR = ""
IMG_DIR = ""
BOOK = ""
FIG_NO = {"n": 0}
SHEET_NO = {"n": 0}


# ---------------------------------------------------------------- 基础工具
def b64(path: str) -> str:
    return base64.b64encode(open(path, "rb").read()).decode()


def img_mime(path: str) -> str:
    head = open(path, "rb").read(12)
    if head[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if head[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if head[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image/webp"
    return "image/png"


def svg_data_uri(name: str) -> str:
    s = open(os.path.join(WB_DIR, name + ".svg"), encoding="utf-8").read()
    # 兜底再补一次字体回退（collect 已处理，这里防手工替换素材时漏掉）
    s = re.sub(r'font-family="([^"]*)"',
               lambda m: 'font-family="%s"' % (m.group(1) if "," in m.group(1)
                                               else m.group(1) + ", " + FONT_FALLBACK), s)
    return "data:image/svg+xml;base64," + base64.b64encode(s.encode("utf-8")).decode()


def find_img(idx: int) -> str | None:
    hit = sorted(glob.glob(os.path.join(IMG_DIR, "img%02d.*" % idx)))
    return hit[0] if hit else None


# ---------------------------------------------------------------- 内嵌表格
WB = None
BOOK_CACHE: dict = {}


def render_sheet(sheet_id: str) -> str:
    if sheet_id in BOOK_CACHE:
        return BOOK_CACHE[sheet_id]
    if WB is None or sheet_id not in WB.sheetnames:
        return '<p class="warn">[内嵌表格 %s 未找到]</p>' % sheet_id
    from openpyxl.utils import get_column_letter
    ws = WB[sheet_id]

    max_r, max_c = ws.max_row, ws.max_column

    def empty_row(r):
        return all(ws.cell(r, c).value in (None, "") for c in range(1, max_c + 1))

    def empty_col(c):
        return all(ws.cell(r, c).value in (None, "") for r in range(1, max_r + 1))

    while max_r > 1 and empty_row(max_r):
        max_r -= 1
    while max_c > 1 and empty_col(max_c):
        max_c -= 1

    merged, covered = {}, set()
    for rng in ws.merged_cells.ranges:
        if rng.min_row > max_r or rng.min_col > max_c:
            continue
        merged[(rng.min_row, rng.min_col)] = (rng.max_row - rng.min_row + 1,
                                              rng.max_col - rng.min_col + 1)
        for r in range(rng.min_row, min(rng.max_row, max_r) + 1):
            for c in range(rng.min_col, min(rng.max_col, max_c) + 1):
                if (r, c) != (rng.min_row, rng.min_col):
                    covered.add((r, c))

    cols = []
    for c in range(1, max_c + 1):
        w = ws.column_dimensions[get_column_letter(c)].width
        cols.append(max(72, min(int((w or 9) * 7 + 6), 460)))  # 上下限防过窄/过宽
    colgroup = "<colgroup>" + "".join('<col style="width:%dpx">' % w for w in cols) + "</colgroup>"

    rows_html = []
    for r in range(1, max_r + 1):
        cells = []
        for c in range(1, max_c + 1):
            if (r, c) in covered:
                continue
            rs, cs = merged.get((r, c), (1, 1))
            if (r, c) in merged:
                cs, rs = min(cs, max_c - c + 1), min(rs, max_r - r + 1)
            cell = ws.cell(r, c)
            v = cell.value
            if v is None:
                txt = ""
            elif isinstance(v, float) and v == int(v):
                txt = str(int(v))
            else:
                txt = str(v)
            txt = html.escape(txt).replace("\n", "<br>")
            attrs = ""
            if rs > 1:
                attrs += ' rowspan="%d"' % rs
            if cs > 1:
                attrs += ' colspan="%d"' % cs
            cls = []
            if cell.font and cell.font.bold:
                cls.append("b")
            al = (cell.alignment.horizontal or "") if cell.alignment else ""
            if al == "center":
                cls.append("c")
            elif al == "right":
                cls.append("r")
            if cls:
                attrs += ' class="%s"' % " ".join(cls)
            cells.append("<td%s>%s</td>" % (attrs, txt))
        rows_html.append("<tr>%s</tr>" % "".join(cells))

    SHEET_NO["n"] += 1
    out = ('<div class="sheet-wrap"><div class="sheet-tag">内嵌表格 %d</div>'
           '<div class="tbl-box sheet-box"><div class="sheet-scroll">'
           '<table class="sheet">%s<tbody>%s</tbody></table></div>'
           '<div class="tbl-shade l"></div><div class="tbl-shade r"></div>'
           '<span class="tbl-hint">← 可左右滑动 →</span></div></div>'
           % (SHEET_NO["n"], colgroup, "".join(rows_html)))
    BOOK_CACHE[sheet_id] = out
    return out


# ---------------------------------------------------------------- 各类块替换
img_seq = {"n": 0}
IMG_SLOT: dict = {}          # 占位符：先埋点、最后展开，避免后续正则二次吞掉自己生成的 <img>


def do_whiteboard(m):
    tok = re.search(r'token="([^"]+)"', m.group(1))
    if not tok:
        return ""
    name = TOK2WB.get(tok.group(1))
    if not name:
        return '<p class="warn">[画板未导出：%s]</p>' % tok.group(1)
    FIG_NO["n"] += 1
    return ('<figure class="wb" id="fig%d" data-name="%s"><div class="fig-body">'
            '<img src="%s" alt="画板">'
            '<span class="anno-badge">✎ 有标注</span>'
            '<div class="fig-tools"><button type="button" class="ft-edit">✎ 编辑画板</button>'
            '<button type="button" class="ft-zoom">⤢ 放大</button></div>'
            '</div></figure>' % (FIG_NO["n"], name, svg_data_uri(name)))


def do_img(m):
    tag = m.group(0)
    if not re.search(r'src="([^"]+)"', tag):
        return ""
    alt = re.search(r'alt="([^"]*)"', tag)
    img_seq["n"] += 1
    k = img_seq["n"]
    f = find_img(k)
    if not f:
        return '<p class="warn">[插图 %d 缺失]</p>' % k
    uri = "data:%s;base64,%s" % (img_mime(f), b64(f))
    alt_txt = html.escape(alt.group(1)) if alt else ""
    FIG_NO["n"] += 1
    IMG_SLOT[k] = ('<figure class="ill" id="fig%d" data-name="%s"><div class="fig-body">'
                   '<img src="%s" alt="%s">'
                   '<span class="anno-badge">✎ 有标注</span>'
                   '<div class="fig-tools"><button type="button" class="ft-edit">✎ 标注</button>'
                   '<button type="button" class="ft-zoom">⤢ 放大</button></div>'
                   '</div></figure>' % (FIG_NO["n"], os.path.basename(f), uri, alt_txt))
    return "\x01IMG%d\x01" % k


def do_sheet(m):
    sid = re.search(r'sheet-id="([^"]+)"', m.group(0))
    return render_sheet(sid.group(1)) if sid else ""


def do_figure(m):
    """附件块：<figure view-type="..."><source name token size/></figure>"""
    chips = []
    for a in re.findall(r"<source\b([^>]*)/>", m.group(1)):
        nm = re.search(r'name="([^"]*)"', a)
        tk = re.search(r'token="([^"]*)"', a)
        sz = re.search(r'size="([^"]*)"', a)
        chips.append('<span class="file-chip" data-token="%s">%s%s</span>'
                     % (tk.group(1) if tk else "",
                        html.escape(nm.group(1) if nm else "附件"),
                        ' <i>%s KB</i>' % (int(sz.group(1)) // 1024) if sz else ""))
    return '<div class="files">附件：%s</div>' % " ".join(chips)


def do_cite(m):
    tag = m.group(0)
    if 'type="user"' in tag:
        nm = re.search(r'user-name="([^"]*)"', tag)
        return '<span class="mention">@%s</span>' % html.escape(nm.group(1)) if nm else ""
    if 'type="doc"' in tag:
        t = re.search(r'title="([^"]*)"', tag)
        return '<span class="doclink">%s</span>' % html.escape(t.group(1)) if t else ""
    return ""


# ---------------------------------------------------------------- 主流程
def main() -> None:
    global DOC_TITLE, TOK2WB, WB_DIR, IMG_DIR, BOOK, WB

    ap = argparse.ArgumentParser(description="把采集到的素材组装成单文件 HTML")
    ap.add_argument("--work", default="work", help="素材目录（collect.py 的 --work）")
    ap.add_argument("--out", default="", help="输出 HTML 路径")
    ap.add_argument("--title", default="", help="覆盖封面标题")
    ap.add_argument("--no-editor", action="store_true", help="不内嵌画板批注编辑器")
    ap.add_argument("--no-toc", action="store_true", help="不生成左侧目录")
    a = ap.parse_args()

    work = os.path.abspath(a.work)
    doc_json = os.path.join(work, "doc.json")
    if not os.path.exists(doc_json):
        sys.exit("缺少 %s，请先运行 collect.py" % doc_json)
    j = json.load(open(doc_json, encoding="utf-8"))
    CONTENT = ((j.get("data") or {}).get("document") or {}).get("content") or j.get("content") or ""

    TOK2WB = json.load(open(os.path.join(work, "token2wb.json"), encoding="utf-8")) \
        if os.path.exists(os.path.join(work, "token2wb.json")) else {}
    WB_DIR = os.path.join(work, "wb", "svg_final")
    IMG_DIR = os.path.join(work, "html_assets", "img")
    BOOK = os.path.join(work, "html_assets", "sheet", "book.xlsx")
    if os.path.exists(BOOK):
        import openpyxl
        WB = openpyxl.load_workbook(BOOK, data_only=True)

    title_m = re.search(r"<title>(.*?)</title>", CONTENT, re.S)
    DOC_TITLE = a.title or (html.unescape(title_m.group(1)) if title_m else "飞书文档")

    body = CONTENT
    body = re.sub(r"<title>(.*?)</title>", "", body, flags=re.S)
    # 顺序很关键：
    #  1) 附件块先吃掉（只留文件名 chip，不含 <img>）
    #  2) 正文插图换成占位符 —— 此时 body 里只有原文的 <img>，不会误伤后面生成的标签
    #  3) 画板/表格（会生成 <img src="data:image/svg+xml...">，绝不能再被 img 规则扫一遍）
    body = re.sub(r"<figure\b[^>]*view-type[^>]*>(.*?)</figure>", do_figure, body, flags=re.S)
    body = re.sub(r"<img\b[^>]*?/?>", do_img, body)
    body = re.sub(r"<whiteboard\b([^>]*)>.*?</whiteboard>", do_whiteboard, body, flags=re.S)
    body = re.sub(r"<sheet\b[^>]*>\s*</sheet>", do_sheet, body)
    body = re.sub(r"<cite\b[^>]*>\s*</cite>", do_cite, body)
    for k, v in IMG_SLOT.items():
        body = body.replace("\x01IMG%d\x01" % k, v)

    # 清掉飞书专有属性（保留 class/style/colspan 等）
    body = re.sub(r'\s(?:seq|seq-level|seq-marker|comment-refs|view-type|sheet-id|token|mime|scale)="[^"]*"', "", body)
    body = re.sub(r'\sid="(?!fig\d+")[^"]*"', "", body)  # 飞书块 id 无用；但不能误删本脚本的 figN（编辑器靠它定位）
    body = re.sub(r"<col\b(?![^>]*\bstyle=)[^>]*>", "", body)   # 删飞书的 <col/>、<col width="147"/>，保留内嵌表格自带的 <col style="width:..px">（否则列会被压成竖排）
    body = re.sub(r"<colgroup>\s*</colgroup>", "", body)
    body = re.sub(r'\svertical-align="[^"]*"', "", body)
    body = re.sub(r"<p></p>", "", body)

    # 原生表格包一层横向滚动容器（内嵌 xlsx 表格自带 .sheet-scroll，不重复包）
    body = re.sub(r'<table\b(?![^>]*\bclass="sheet")[^>]*>.*?</table>',
                  lambda m: ('<div class="tbl-box"><div class="tbl-scroll">%s</div>'
                             '<div class="tbl-shade l"></div><div class="tbl-shade r"></div>'
                             '<span class="tbl-hint">← 可左右滑动 →</span></div>') % m.group(0),
                  body, flags=re.S)

    # 标题锚点 + 目录
    toc, hid = [], {"n": 0}

    def add_anchor(m):
        tag, attrs, text = m.group(1), m.group(2), m.group(3)
        if tag not in ("h1", "h2", "h3"):
            return m.group(0)
        hid["n"] += 1
        aid = "h%d" % hid["n"]
        toc.append((tag, aid, re.sub(r"<[^>]+>", "", text).strip()))
        return '<%s id="%s"%s>%s</%s>' % (tag, aid, attrs, text, tag)

    body = re.sub(r"<(h[1-6])([^>]*)>(.*?)</\1>", add_anchor, body, flags=re.S)
    toc_html = "".join('<a class="t-%s" href="#%s">%s</a>' % (t, i, html.escape(x))
                       for t, i, x in toc if t in ("h1", "h2", "h3"))

    stats = ('<div class="cover"><div class="doctitle">%s</div><div class="meta">'
             '来源：飞书云文档　·　画板 <b>%d</b> 个（矢量内嵌，可无限放大）　·　插图 <b>%d</b> 张　·　'
             '内嵌表格 <b>%d</b> 个　·　生成于 %s<br>'
             '<span class="flow">画板/插图悬停可「✎ 编辑画板」就地批注；右下角 <b>＋</b> 新建空白画板，'
             '标注自动保存在本机浏览器</span></div></div>'
             % (html.escape(DOC_TITLE), body.count('class="wb"'), body.count('class="ill"'),
                body.count('class="sheet"'), datetime.datetime.now().strftime("%Y-%m-%d %H:%M")))
    body = stats + body

    css, js = BASE_CSS, BASE_JS
    if not a.no_editor:
        for fn, attr in (("wb_editor.css", "css"), ("wb_editor.js", "js")):
            p = os.path.join(HERE, fn)
            if not os.path.exists(p):
                sys.exit("缺少 %s" % p)
            if attr == "css":
                css += open(p, encoding="utf-8").read()
            else:
                js += open(p, encoding="utf-8").read()

    out = HTML_TMPL % dict(title=html.escape(DOC_TITLE), css=css, toc=toc_html,
                           body=body, js=js,
                           nav_class="" if not a.no_toc else ' class="notoc"')
    out_path = a.out or os.path.join(work, (DOC_TITLE or "feishu-doc") + "_高清HTML版.html")
    out_path = os.path.abspath(out_path)
    open(out_path, "w", encoding="utf-8").write(out)

    print("输出 %s  %.2f MB" % (out_path, os.path.getsize(out_path) / 1048576))
    print("目录项 %d | 画板 %d | 插图 %d | 表格 %d"
          % (len(toc), body.count('class="wb"'), body.count('class="ill"'), body.count('class="sheet"')))


BASE_CSS = """
:root{--ink:#1f2329;--ink2:#4e5969;--ink3:#86909c;--line:#e5e6eb;--bg:#fff;--accent:#2f6fed;}
*{box-sizing:border-box}
html{scroll-behavior:smooth}
body{margin:0;background:#f3f4f6;color:var(--ink);
 font:16px/1.85 "Noto Sans SC","Microsoft YaHei","PingFang SC",system-ui,sans-serif;
 -webkit-font-smoothing:antialiased}
#toc{position:fixed;left:0;top:0;bottom:0;width:288px;overflow:auto;background:#fff;
 border-right:1px solid var(--line);padding:22px 14px 60px}
#toc h2{font-size:13px;letter-spacing:.08em;color:var(--ink3);text-transform:uppercase;margin:0 0 12px 8px}
#toc a{display:block;padding:5px 8px;border-radius:6px;color:var(--ink2);text-decoration:none;
 font-size:13.5px;line-height:1.5;border-left:2px solid transparent}
#toc a:hover{background:#f2f4f8;color:var(--ink)}
#toc a.t-h1{font-weight:600;color:var(--ink);margin-top:10px;font-size:14px}
#toc a.t-h2{padding-left:20px}
#toc a.t-h3{padding-left:34px;font-size:12.8px;color:var(--ink3)}
#toc a.active{background:#eef4ff;color:var(--accent);border-left-color:var(--accent)}
main{margin-left:288px;padding:36px 40px 120px;max-width:1500px}
body.notoc main{margin-left:0}
.doc{background:#fff;border:1px solid var(--line);border-radius:14px;padding:44px 56px 64px;
 box-shadow:0 2px 14px rgba(20,30,60,.05)}
.doc h1{font-size:26px;line-height:1.45;margin:46px 0 16px;padding-bottom:10px;border-bottom:2px solid var(--ink)}
.doc h1:first-of-type{margin-top:8px}
.doc h2{font-size:21px;margin:38px 0 12px}
.doc h3{font-size:17.5px;margin:28px 0 10px;color:#111}
.doc h4{font-size:16px;margin:22px 0 8px}
.doc h5,.doc h6{font-size:15px;margin:18px 0 6px;color:var(--ink2)}
.doc p{margin:10px 0}
.doc td p,.doc th p{margin:0}
.doc table{border-collapse:collapse;width:100%;margin:14px 0;font-size:14.5px}
.doc th,.doc td{border:1px solid #d5d8dd;padding:7px 10px;vertical-align:top;text-align:left}
.doc thead th{background:#f4f6f9;font-weight:600}
.doc td.b,.doc th.b{font-weight:600}
.doc td.c{text-align:center}
.doc td.r{text-align:right}
.doc ul,.doc ol{padding-left:26px}
.doc li{margin:4px 0}
.doc b{font-weight:600}
figure{margin:20px 0}
.fig-body{position:relative;background:#fbfcfd;border:1px solid var(--line);border-radius:10px;padding:12px;overflow:hidden}
.fig-body::after{content:"单击放大 · 悬停可批注";position:absolute;right:12px;bottom:12px;font-size:12px;
 background:rgba(20,26,38,.62);color:#fff;padding:3px 9px;border-radius:6px;opacity:0;transition:opacity .15s}
figure:hover .fig-body::after{opacity:1}
#top{position:fixed;right:26px;bottom:26px;width:42px;height:42px;border-radius:50%;border:1px solid var(--line);
 background:#fff;box-shadow:0 4px 14px rgba(20,30,60,.12);cursor:pointer;display:none;place-items:center;
 color:var(--ink2);font-size:16px;z-index:50}
#top.on{display:grid}
figure img{display:block;width:100%;height:auto;cursor:zoom-in;background:#fff;border-radius:4px}
figure.ill .fig-body img{width:auto;max-width:100%;margin:0 auto}
figcaption{margin-top:8px;font-size:12.5px;color:var(--ink3);text-align:right}
.cover{border-bottom:1px solid var(--line);padding-bottom:18px;margin-bottom:8px}
.cover .doctitle{font-size:28px;line-height:1.4;margin:0 0 10px;border:0;padding:0}
.cover .meta{font-size:13px;color:var(--ink3)}
.cover .meta b{color:var(--ink2);font-weight:600}
.cover .meta .flow{display:inline-block;margin-top:6px;color:#2f6fed;background:#eef4ff;
 border:1px solid #dbe7ff;border-radius:6px;padding:2px 9px;font-size:12.5px}
.zoom-tip{color:var(--accent);margin-left:8px;font-size:12px}
.sheet-wrap{margin:18px 0}
.sheet-tag{font-size:12px;color:var(--ink3);margin-bottom:6px}
.sheet-scroll{overflow:auto;border:1px solid var(--line);border-radius:10px;background:#fff;max-height:70vh}
table.sheet{border-collapse:collapse;font-size:13px;margin:0;width:auto;table-layout:fixed}
table.sheet td{border:1px solid #dfe3e8;padding:5px 8px;vertical-align:top;
 word-break:break-word;white-space:normal;line-height:1.65}
.files{margin:14px 0;font-size:14px;color:var(--ink2)}
.file-chip{display:inline-block;background:#f2f4f8;border:1px solid var(--line);border-radius:6px;
 padding:3px 10px;margin:2px 6px 2px 0}
.file-chip i{color:var(--ink3);font-style:normal;font-size:12px}
.mention{color:var(--accent);background:#eef4ff;border-radius:4px;padding:0 4px;font-size:.94em}
.doclink{color:#0e7a5f;background:#e8f7f1;border-radius:4px;padding:0 4px;font-size:.94em}
.warn{color:#b42318;background:#fef3f2;border:1px solid #fecdca;padding:8px 12px;border-radius:8px}
#lb{position:fixed;inset:0;background:rgba(15,20,30,.93);display:none;z-index:99;overflow:hidden}
#lb.on{display:block}
#lb img{position:absolute;left:0;top:0;transform-origin:0 0;background:#fff;box-shadow:0 10px 60px rgba(0,0,0,.5)}
#lb .bar{position:absolute;left:0;right:0;top:0;padding:10px 16px;display:flex;gap:10px;align-items:center;
 color:#e6e8eb;font-size:13px;background:linear-gradient(rgba(0,0,0,.55),transparent);z-index:2}
#lb .bar button{font:inherit;font-size:12px;padding:4px 12px;border-radius:6px;border:1px solid rgba(255,255,255,.35);
 background:rgba(255,255,255,.12);color:#fff;cursor:pointer}
#lb .bar button:hover{background:rgba(255,255,255,.22)}
#lb .bar .x{margin-left:auto}
@media (max-width:1100px){#toc{display:none}main{margin-left:0;padding:18px}.doc{padding:24px 18px}}
@media print{
 #toc,#lb{display:none!important}body{background:#fff}main{margin:0;padding:0;max-width:none}
 .doc{border:0;box-shadow:none;padding:0}.fig-body{border:0;background:#fff;padding:0}
 figure{break-inside:avoid}table{break-inside:auto}
 .tbl-scroll,.tbl-box.tall .tbl-scroll{max-height:none!important;overflow:visible!important}
 .tbl-hint,.tbl-shade{display:none!important}
}
"""

BASE_JS = """
(function(){
  var toc=document.querySelectorAll('#toc a');
  var map={};toc.forEach(function(a){map[a.getAttribute('href').slice(1)]=a;});
  var hs=[].slice.call(document.querySelectorAll('.doc h1,.doc h2,.doc h3'));
  var io=new IntersectionObserver(function(es){
    es.forEach(function(e){
      if(!e.isIntersecting)return;
      var a=map[e.target.id];if(!a)return;
      toc.forEach(function(x){x.classList.remove('active');});
      a.classList.add('active');
    });
  },{rootMargin:'-10% 0px -80% 0px'});
  hs.forEach(function(h){io.observe(h);});

  var topBtn=document.getElementById('top');
  window.addEventListener('scroll',function(){topBtn.classList.toggle('on',window.scrollY>700);});
  topBtn.addEventListener('click',function(){window.scrollTo({top:0,behavior:'smooth'});});

  /* 宽表格：横向滚动提示 + 边缘阴影；超高表格限高并吸附首行 */
  function syncTbl(){
    document.querySelectorAll('.tbl-box').forEach(function(box){
      var sc=box.querySelector('.tbl-scroll,.sheet-scroll'); if(!sc) return;
      var t=sc.querySelector('table');
      box.classList.toggle('tall', !!t && t.getBoundingClientRect().height > window.innerHeight*1.4);
      var can=sc.scrollWidth-sc.clientWidth>2;
      box.classList.toggle('scrollable',can);
      box.classList.toggle('can-l',can&&sc.scrollLeft>2);
      box.classList.toggle('can-r',can&&sc.scrollLeft<sc.scrollWidth-sc.clientWidth-2);
    });
  }
  document.querySelectorAll('.tbl-scroll,.sheet-scroll').forEach(function(sc){
    sc.addEventListener('scroll',function(){
      var box=sc.closest('.tbl-box'); if(!box) return;
      var max=sc.scrollWidth-sc.clientWidth;
      box.classList.toggle('can-l',sc.scrollLeft>2);
      box.classList.toggle('can-r',sc.scrollLeft<max-2);
    },{passive:true});
  });
  window.addEventListener('resize',syncTbl);
  window.addEventListener('load',syncTbl);
  setTimeout(syncTbl,300);setTimeout(syncTbl,1500);

  var lb=document.getElementById('lb'),limg=lb.querySelector('img');
  var s=1,tx=0,ty=0;
  function apply(){limg.style.transform='translate('+tx+'px,'+ty+'px) scale('+s+')';}
  function open(src,fig){
    window.__lbFig=fig||null;
    limg.src=src;lb.classList.add('on');
    limg.onload=function(){
      var W=window.innerWidth,H=window.innerHeight;
      var k=Math.min((W-80)/limg.naturalWidth||1,(H-110)/limg.naturalHeight||1);
      s=k;tx=(W-(limg.naturalWidth||W)*k)/2;ty=(H-(limg.naturalHeight||H)*k)/2+20;apply();
    };
  }
  function close(){lb.classList.remove('on');limg.removeAttribute('src');}
  window.__lbOpen=open;
  document.addEventListener('click',function(e){
    var img=e.target.closest('figure img');
    if(img){e.preventDefault();open(img.src,(img.closest('figure')||{}).id);}
  });
  lb.addEventListener('wheel',function(e){
    e.preventDefault();
    var f=Math.exp(-e.deltaY*0.0016),ns=Math.max(.03,Math.min(12,s*f));
    tx=e.clientX-(e.clientX-tx)*(ns/s);ty=e.clientY-(e.clientY-ty)*(ns/s);s=ns;apply();
  },{passive:false});
  var drag=false,lx=0,ly=0;
  lb.addEventListener('mousedown',function(e){drag=true;lx=e.clientX;ly=e.clientY;});
  window.addEventListener('mousemove',function(e){if(!drag)return;tx+=e.clientX-lx;ty+=e.clientY-ly;lx=e.clientX;ly=e.clientY;apply();});
  window.addEventListener('mouseup',function(){drag=false;});
  lb.querySelector('.x').addEventListener('click',close);
  document.addEventListener('keydown',function(e){if(e.key==='Escape')close();});
  lb.querySelector('[data-z="fit"]').addEventListener('click',function(){open(limg.src);});
  lb.querySelector('[data-z="1"]').addEventListener('click',function(){s=1;tx=20;ty=60;apply();});
  lb.querySelector('[data-z="4"]').addEventListener('click',function(){
    s=4;var iw=limg.naturalWidth,ih=limg.naturalHeight;
    tx=(window.innerWidth-iw*s)/2;ty=(window.innerHeight-ih*s)/2;apply();
  });
  lb.querySelector('[data-anno]').addEventListener('click',function(){
    var id=window.__lbFig;
    if(!id||!window.WB){return;}
    close();setTimeout(function(){window.WB.open(id);},50);
  });
})();
"""

HTML_TMPL = """<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>%(title)s</title>
<style>%(css)s</style></head>
<body%(nav_class)s>
<nav id="toc"><h2>目录</h2>%(toc)s</nav>
<main><article class="doc">%(body)s</article></main>
<button id="top" title="回到顶部">↑</button>
<div id="fab">
<button id="newboard" class="primary" title="新建画板">＋</button>
<button id="expanno" title="导出标注（换电脑可再导入）">⇩</button>
<button id="impanno" title="导入标注">⇧</button>
</div>
<div id="lb"><div class="bar"><b>点击拖动平移 · 滚轮缩放</b>
<button data-z="fit">适应窗口</button><button data-z="1">100%%</button><button data-z="4">400%%</button>
<button data-anno="1">✎ 在此图上批注</button>
<button class="x">关闭 (Esc)</button></div><img alt=""></div>

<div id="wbe" aria-hidden="true">
 <div class="wbe-top">
  <div class="wbe-brand">✎ 画板编辑<small id="wbe-title"></small></div>
  <div class="wbe-tools" id="wbe-tools">
   <button class="wbe-btn" data-tool="pan" title="移动画布（空格/中键）">✋</button>
   <button class="wbe-btn on" data-tool="pen" title="画笔 (1)">✏️</button>
   <button class="wbe-btn" data-tool="hl" title="荧光笔 (2)">🖍️</button>
   <button class="wbe-btn" data-tool="line" title="直线 (3)">／</button>
   <button class="wbe-btn" data-tool="arrow" title="箭头 (4)">↗</button>
   <button class="wbe-btn" data-tool="rect" title="矩形 (5)">▭</button>
   <button class="wbe-btn" data-tool="ellipse" title="椭圆 (6)">◯</button>
   <button class="wbe-btn" data-tool="text" title="文字 (7)，Shift+Enter 换行">T</button>
   <button class="wbe-btn" data-tool="erase" title="橡皮 (8)">🧽</button>
  </div>
  <div class="wbe-sep"></div>
  <div class="wbe-colors" id="wbe-colors"></div>
  <div class="wbe-sep"></div>
  <div class="wbe-widths" id="wbe-widths"></div>
  <select id="wbe-size" class="wbe-sel" title="文字字号">
   <option value="0.014">字号 小</option>
   <option value="0.02" selected>字号 中</option>
   <option value="0.03">字号 大</option>
  </select>
  <div class="wbe-spacer"></div>
  <button class="wbe-btn" id="wbe-undo" title="撤销 (Ctrl+Z)">↶</button>
  <button class="wbe-btn" id="wbe-redo" title="重做 (Ctrl+Shift+Z)">↷</button>
  <button class="wbe-btn" id="wbe-clear" title="清空当前画板">清空</button>
  <button class="wbe-btn" id="wbe-png" title="导出为 PNG，可直接贴进 Word/PPT">导出 PNG</button>
  <button class="wbe-btn primary" id="wbe-close" title="完成 (Esc)">完成</button>
 </div>
 <div class="wbe-stage" id="wbe-stage">
  <div class="wbe-world" id="wbe-world"><img id="wbe-bg" alt=""><canvas id="wbe-cv"></canvas></div>
 </div>
 <div class="wbe-foot"><span id="wbe-info"></span>
  <span>滚轮缩放 · 空格/中键拖动平移 · 数字键 1-8 切换工具 · Ctrl+Z 撤销 · Esc 完成</span></div>
</div>
<div id="wbe-toast"></div>
<script>%(js)s</script>
</body></html>"""

if __name__ == "__main__":
    main()
