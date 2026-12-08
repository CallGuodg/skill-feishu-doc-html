#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""raw2svg —— 把白板 raw 节点结构渲染成矢量 SVG。

飞书对部分文档会关闭「导出为 SVG」权限（API 报 2890005 export acl error），
但 `whiteboard +export --output-type raw` 仍可读。本模块把 raw 节点
重建为 SVG：文字是真正的矢量，图片按节点原始像素内嵌，因此比 2560 的
预览图更清晰。

支持节点类型（v1.8.6）：
    text_shape / composite_shape / mind_map / table / image /
    connector / svg / paint / group

对外接口：
    render_board(nodes, img_uri_fn, pad=24) -> (svg_text, stats)
        nodes: raw 节点列表
        img_uri_fn: token -> data URI 字符串（None 表示取不到）

v1.8.3～v1.8.6 修复（对照 references/PITFALLS.md）：
  - connector.turning_points 是相对包围盒左上角的偏移，不是绝对坐标
  - 自由端点 position 是绝对坐标；attached_object 是 0~1 比例 + snap_to
  - 非 CJK 字宽按 Microsoft YaHei 实测上调，避免文字溢出方框
  - 独立 text_shape 不强制折行；形状内文字加 padding
  - stats 提供 tp / tp_drop / diag / unknown 供对账
  - svg / paint 节点不再静默丢弃；未知类型记账
  - 表格长文本按 \n 拆段 + 缩字号，料号优先单行
"""
from __future__ import annotations

import base64
import html
import json
import os
import subprocess
import xml.sax.saxutils as sx

FONT = ("-apple-system,'PingFang SC','Microsoft YaHei','Segoe UI',"
        "Roboto,'Helvetica Neue',Arial,sans-serif")

ARROW_MARKER = ('<marker id="arrowraw" markerWidth="8" markerHeight="8" refX="6" refY="3" '
                'orient="auto"><path d="M0,0 L6,3 L0,6 Z" fill="%s"/></marker>')

# ---------------------------------------------------------------- 文本度量
_NARROW = set("iIlj.,:;'|![]{}()ftr")
# v1.8.3：Windows 实际落 Microsoft YaHei，拉丁比 Arial 宽 10%+，系数上调
_W_UPPER, _W_DIGIT, _W_LOWER, _W_SPACE, _W_NARROW = 0.75, 0.62, 0.59, 0.31, 0.36


def char_w(ch: str, fs: float) -> float:
    """粗估单字符宽度（单位 px）。用于折行，不追求像素级准确。"""
    o = ord(ch)
    if o > 0x2E7F:                      # CJK / 全角
        return fs * 1.0
    if ch == " ":
        return fs * _W_SPACE
    if ch in _NARROW:
        return fs * _W_NARROW
    if ch.isupper():
        return fs * _W_UPPER
    if ch.isdigit():
        return fs * _W_DIGIT
    return fs * _W_LOWER


def text_w(s: str, fs: float, bold: bool = False) -> float:
    w = sum(char_w(c, fs) for c in s)
    return w * (1.035 if bold else 1.0)


def wrap_runs(runs, fs: float, limit: float):
    """runs=[(text, style_dict)] -> 折好的行列表，每行 = [(text, style)]。

    limit<=0 时不折行。中文可在任意字符处断，英文也按字符断（避免把
    单词劈开由调用方通过 wrap=False 控制）。
    """
    if limit <= 0:
        return [[(r[0], r[1]) for r in runs if r[0]]]
    lines, cur, curw = [], [], 0.0
    for txt, st in runs:
        fs_i = st.get("fs", fs)
        bold = st.get("bold", False)
        buf = ""
        for ch in txt:
            cw = char_w(ch, fs_i) * (1.035 if bold else 1.0)
            if curw + cw > limit and (cur or buf):
                if buf:
                    cur.append((buf, st))
                    buf = ""
                lines.append(cur)
                cur, curw = [], 0.0
            buf += ch
            curw += cw
        if buf:
            cur.append((buf, st))
    if cur:
        lines.append(cur)
    return lines or [[]]


def _spans(line, base_fs, base_bold, color):
    """一行内多个 run -> <tspan> 片段（同一样式合并）。"""
    out = []
    for txt, st in line:
        if not txt:
            continue
        fs = st.get("fs", base_fs)
        attrs = []
        if abs(fs - base_fs) > 0.01:
            attrs.append('font-size="%g"' % round(fs, 2))
        if st.get("bold", base_bold) != base_bold:
            attrs.append('font-weight="%s"' % ("700" if st.get("bold") else "400"))
        if st.get("italic"):
            attrs.append('font-style="italic"')
        c = st.get("color", color)
        if c != color:
            attrs.append('fill="%s"' % c)
        out.append("<tspan %s>%s</tspan>" % (" ".join(attrs), sx.escape(txt)) if attrs
                   else sx.escape(txt))
    return "".join(out)


# ---------------------------------------------------------------- 各节点渲染
def _anchor(halign: str) -> str:
    return {"center": "middle", "right": "end"}.get(halign or "left", "start")


def _tx_for(halign, x, w):
    a = _anchor(halign)
    if a == "middle":
        return a, x + w / 2.0
    if a == "end":
        return a, x + w
    return a, x


BULLET_INDENT = 1.35        # 项目符号的悬挂缩进（单位 em）
PAD_X_EM = 0.40             # v1.8.3：形状内文字左右内边距
PAD_Y_EM = 0.28             # v1.8.3：形状内文字上下内边距


def _runs_of(paragraph, fs, bold, color):
    """一段 -> run 列表。按 \\n 再切成逻辑行，返回 [runs...]。"""
    runs = []
    for e in paragraph.get("elements") or []:
        te = e.get("text_element") or {}
        st = te.get("text_style") or {}
        runs.append((te.get("text") or "", {
            "fs": float(st.get("font_size") or fs),
            "bold": (st.get("font_weight") == "bold") if st.get("font_weight") else bold,
            "italic": bool(st.get("italic")),
            "color": st.get("text_color") or color,
            "bg": st.get("text_background_color"),
        }))
    groups, cur = [], []
    for txt, st in runs:
        bits = txt.split("\n")
        for i, b in enumerate(bits):
            if i:
                groups.append(cur)
                cur = []
            if b:
                cur.append((b, st))
    groups.append(cur)
    return groups


def _body_of(n, fs, bold, color, width, wrap=True, pad_x=0.0):
    """节点 text 字段 -> [(line, bg, bullet)] 列表。"""
    t = n.get("text") or {}
    align = t.get("horizontal_align") or "left"
    paras = (t.get("rich_text") or {}).get("paragraphs") or []
    body = []
    for p in paras:
        bullet = (p.get("paragraph_type") == 1) and align == "left"
        indent = fs * BULLET_INDENT if bullet else 0.0
        for gi, grp in enumerate(_runs_of(p, fs, bold, color)):
            limit = (width - 2 * pad_x - indent) if wrap else 0
            for li, ln in enumerate(wrap_runs(grp, fs, limit)):
                bg = next((st["bg"] for _, st in ln if st.get("bg")), None)
                body.append((ln, bg, bullet and gi == 0 and li == 0))
    if not body:
        body = [([[t.get("text") or "", {"fs": fs}]], None, False)]
    return body


def _render_text_body(n, color_default="#1f2329", wrap=True, pad=False):
    """渲染 text_shape / mind_map / composite_shape 里的文字。

    v1.8.3：独立 text_shape 用 wrap=False，不再把短文本强行拆两行；
    形状内文字加 padding。行数超框高时按框高压行距（≥1.12em）。
    """
    t = n.get("text") or {}
    x, y, w, h = n["x"], n["y"], n["width"], n["height"]
    fs = float(t.get("font_size") or 16)
    bold = (t.get("font_weight") == "bold")
    color = t.get("text_color") or color_default
    align = t.get("horizontal_align") or "left"
    pad_x = fs * PAD_X_EM if pad else 0.0
    pad_y = fs * PAD_Y_EM if pad else 0.0
    body = _body_of(n, fs, bold, color, w, wrap=wrap, pad_x=pad_x)

    lh = fs * 1.47
    if len(body) * lh > h and len(body) > 1:
        lh = max(fs * 1.12, h / len(body))       # v1.8.3：按框高压行距
    total_h = len(body) * lh
    top = y + pad_y
    if (t.get("vertical_align") or "top") == "mid":
        top = y + max(pad_y, (h - total_h) / 2.0)

    anchor, tx = _tx_for(align, x + pad_x, max(1.0, w - 2 * pad_x))
    out = ['<g>']
    for i, (ln, bg, bullet) in enumerate(body):
        base = top + lh * 0.78 + i * lh
        lx = tx + (fs * BULLET_INDENT if bullet else 0.0) if anchor == "start" else tx
        if bullet:
            out.append('<circle cx="%.2f" cy="%.2f" r="%.2f" fill="%s"/>'
                       % (x + pad_x + fs * 0.42, base - fs * 0.28, fs * 0.155, color))
        if bg:
            est = sum(text_w(t_, st.get("fs", fs), st.get("bold", bold)) for t_, st in ln)
            bx = lx if anchor == "start" else (lx - est if anchor == "end" else lx - est / 2)
            out.append('<rect x="%.1f" y="%.1f" width="%.1f" height="%.1f" fill="%s" '
                       'fill-opacity="0.55"/>' % (bx - 1, base - fs * 0.85, est + 2, fs * 1.15, bg))
        out.append('<text x="%.2f" y="%.2f" font-family="%s" font-size="%.2f" fill="%s" '
                   'text-anchor="%s" xml:space="preserve">%s</text>'
                   % (lx, base, FONT, fs, color, anchor,
                      _spans(ln, fs, bold, color)))
    out.append('</g>')
    return "".join(out)


def render_text_shape(n):
    """独立文本框：v1.8.3 起不强制折行。"""
    return _render_text_body(n, wrap=False, pad=False)


_BORDER_W = {"narrow": 0.75, "medium": 1.25, "bold": 2.0, "thick": 2.5}


def render_composite_shape(n):
    """圆角矩形 / 矩形 / 椭圆 + 内部文字。"""
    st = n.get("style") or {}
    x, y, w, h = n["x"], n["y"], n["width"], n["height"]
    fill = st.get("fill_color") or "transparent"
    op = (st.get("fill_opacity") or 100) / 100.0
    stroke = st.get("border_color") or "#000000"
    sw = _BORDER_W.get(st.get("border_width"), 0.75)
    if st.get("border_style") == "none":
        sw = 0
    dash = ""
    if st.get("border_style") in ("dash", "dashed"):
        dash = ' stroke-dasharray="4,3"'
    elif st.get("border_style") in ("dot", "dotted"):
        dash = ' stroke-dasharray="1,3"'
    shp = ((n.get("composite_shape") or {}).get("type") or "round_rect")
    common = ('fill="%s" fill-opacity="%.2f" stroke="%s" stroke-width="%.2f"%s'
              % (fill, op, stroke, sw, dash))
    if shp == "ellipse":
        body = ('<ellipse cx="%.2f" cy="%.2f" rx="%.2f" ry="%.2f" %s/>'
                % (x + w / 2, y + h / 2, w / 2, h / 2, common))
    else:
        rx = 8.0 if shp == "round_rect" else 0.0
        body = ('<rect x="%.2f" y="%.2f" width="%.2f" height="%.2f" rx="%.2f" %s/>'
                % (x, y, w, h, rx, common))
    return body + _render_text_body(n, wrap=True, pad=True)


def render_mind_map(n):
    """思维导图节点：视觉等同带边框文本框，文字用 raw 的 text 字段。"""
    return render_composite_shape(n)


def _table_cell_lines(t, fs, bold, color, cw, ch):
    """v1.8.6：先按 \n 拆段，放不下逐级缩字号，料号优先单行。

    返回 [(line, scale)]，line 已是 run 列表。
    """
    pad_x, pad_y = 7.0, 2.5                 # v1.8.6：pad_y 4 -> 2.5
    paras = (t.get("rich_text") or {}).get("paragraphs") or []
    lines = []
    if paras:
        for p in paras:
            for grp in _runs_of(p, fs, bold, color):
                lines.extend(wrap_runs(grp, fs, cw - 2 * pad_x))
    else:
        lines = wrap_runs([(t.get("text") or "", {"fs": fs, "bold": bold})],
                          fs, cw - 2 * pad_x)
    lh = fs * 1.22                          # v1.8.6：1.42 -> 1.22
    max_lines = max(1, int((ch - 2 * pad_y) / lh + 0.25))   # +0.25 行容差

    def fits(ls, scale):
        return len(ls) * (fs * scale * 1.22) <= (ch - 2 * pad_y) + fs * scale * 0.25

    if not fits(lines, 1.0):
        for sc in (0.94, 0.88, 0.82):
            if fits(lines, sc):
                return lines, sc
        # 料号：不含空格且 <=24 字符，优先压成单行
        joined = "".join(txt for ln in lines for txt, _ in ln)
        if joined and " " not in joined and len(joined) <= 24:
            return [[(joined, {"fs": fs, "bold": bold})]], 0.70
        return lines[:max_lines], 0.82
    return lines, 1.0


def render_table(n):
    """表格：按 meta 的行高列宽精确排布，含单元格底色与网格线。"""
    tb = n.get("table") or {}
    meta = tb.get("meta") or {}
    cols = meta.get("col_sizes") or []
    rows = meta.get("row_sizes") or []
    if not cols or not rows:
        return ""
    cells = {(c["row_index"], c["col_index"]): c for c in tb.get("cells") or []}
    base_style = meta.get("style") or {}
    bc = base_style.get("border_color") or "#000000"
    bw = 1.0 if (base_style.get("border_width") in ("narrow",)) else 0.75
    def_fill = (n.get("style") or {}).get("fill_color") or "#ffffff"
    x0, y0 = n["x"], n["y"]

    xs = [x0]
    for c in cols:
        xs.append(xs[-1] + float(c))
    ys = [y0]
    for r in rows:
        ys.append(ys[-1] + float(r))

    out = ['<g>']
    for ri in range(len(rows)):
        for ci in range(len(cols)):
            cx, cy = xs[ci], ys[ri]
            cw, ch = xs[ci + 1] - cx, ys[ri + 1] - cy
            cell = cells.get((ri + 1, ci + 1)) or {}
            cs = cell.get("style") or {}
            fill = cs.get("fill_color") or def_fill
            op = (cs.get("fill_opacity") or 100) / 100.0
            out.append('<rect x="%.2f" y="%.2f" width="%.2f" height="%.2f" fill="%s" '
                       'fill-opacity="%.2f" stroke="%s" stroke-width="%.2f"/>'
                       % (cx, cy, cw, ch, fill, op, bc, bw))
            t = cell.get("text") or {}
            txt = t.get("text") or ""
            if not txt.strip():
                continue
            fs = float(t.get("font_size") or 15)
            bold = (t.get("font_weight") == "bold")
            color = t.get("text_color") or "#1f2329"
            pad_x, pad_y = 7.0, 2.5
            lines, scale = _table_cell_lines(t, fs, bold, color, cw, ch)
            fs_eff = fs * scale
            lh = fs_eff * 1.22
            total = len(lines) * lh
            top = cy + pad_y
            if (t.get("vertical_align") or "top") == "mid":
                top = cy + max(pad_y, (ch - total) / 2.0)
            anchor, tx = _tx_for(t.get("horizontal_align"), cx + pad_x, cw - 2 * pad_x)
            for li, ln in enumerate(lines):
                base = top + lh * 0.78 + li * lh
                out.append('<text x="%.2f" y="%.2f" font-family="%s" font-size="%.2f" '
                           'fill="%s" text-anchor="%s" xml:space="preserve">%s</text>'
                           % (tx, base, FONT, fs_eff, color, anchor,
                              _spans(ln, fs, bold, color)))
    out.append('</g>')
    return "".join(out)


def render_image(n, uri):
    if not uri:
        return ('<rect x="%.1f" y="%.1f" width="%.1f" height="%.1f" fill="#f2f4f7" '
                'stroke="#dcdfe5"/>' % (n["x"], n["y"], n["width"], n["height"]))
    return ('<image x="%.2f" y="%.2f" width="%.2f" height="%.2f" href="%s" '
            'preserveAspectRatio="none"/>'
            % (n["x"], n["y"], n["width"], n["height"], uri))


def render_svg_node(n):
    """v1.8.6：内联 svg_code，按节点包围盒缩放。"""
    code = ((n.get("svg") or {}).get("svg_code") or "").strip()
    if not code:
        return ""
    import re
    code = re.sub(r'^<svg\b[^>]*>', '', code)
    code = re.sub(r'</svg>\s*$', '', code)
    x, y, w, h = n["x"], n["y"], n["width"], n["height"]
    m = re.search(r'viewBox="0 0 ([\d.]+) ([\d.]+)"',
                  ((n.get("svg") or {}).get("svg_code") or ""))
    sw = float(m.group(1)) if m else w
    sh = float(m.group(2)) if m else h
    sx_, sy_ = (w / sw if sw else 1.0), (h / sh if sh else 1.0)
    return ('<g transform="translate(%.2f,%.2f) scale(%.4f,%.4f)">%s</g>'
            % (x, y, sx_, sy_, code))


def render_paint(n):
    """v1.8.6：paint.lines -> polyline，highlight 半透明。"""
    p = n.get("paint") or {}
    pts = p.get("lines") or []
    if not pts:
        return ""
    color = p.get("color") or "#f54a45"
    sw = p.get("width") or 2
    x, y = n["x"], n["y"]
    d = " ".join("%.2f,%.2f" % (x + float(q.get("x", 0)), y + float(q.get("y", 0)))
                 for q in pts)
    tag = "polyline" if len(pts) > 1 else "circle"
    if tag == "polyline":
        return ('<polyline points="%s" fill="none" stroke="%s" stroke-width="%s" '
                'stroke-opacity="%s" stroke-linecap="round"/>'
                % (d, color, sw, 0.45 if p.get("type") == "highlight" else 1.0))
    return ('<circle cx="%s" r="%.2f" fill="%s" fill-opacity="%s"/>'
            % (d, float(sw) / 2, color, 0.45 if p.get("type") == "highlight" else 1.0))


def _endpoint(side: dict, nodes_by_id: dict, span: float):
    """v1.8.3：区分 attached_object（比例 + snap_to）与自由 position（绝对）。

    返回 (x, y, attached_bool)。
    """
    if not side:
        return 0.0, 0.0, False
    ao = side.get("attached_object")
    if ao and isinstance(ao, dict):
        tid = ao.get("id")
        tgt = nodes_by_id.get(tid)
        if tgt:
            px = float((ao.get("position") or {}).get("x", 0.5))
            py = float((ao.get("position") or {}).get("y", 0.5))
            ax, ay = float(tgt["x"]), float(tgt["y"])
            aw, ah = float(tgt["width"]), float(tgt["height"])
            snap = ao.get("snap_to")
            if snap == "left":
                px = 0.0
            elif snap == "right":
                px = 1.0
            elif snap == "top":
                py = 0.0
            elif snap == "bottom":
                py = 1.0
            return ax + px * aw, ay + py * ah, True
    pos = side.get("position")
    if pos:
        return float(pos.get("x", 0)), float(pos.get("y", 0)), False
    return 0.0, 0.0, False


def render_connector(n, nodes_by_id, span, stats):
    """v1.8.3/v1.8.4/v1.8.6：转折点相对坐标 + 端点分类 + diag 诊断。

    返回 (svg_fragment, needs_arrow_marker)。
    """
    c = n.get("connector") or {}
    st = n.get("style") or {}
    color = st.get("border_color") or "#000000"
    op = (st.get("border_opacity") or 100) / 100.0
    sw = _BORDER_W.get(st.get("border_width"), 0.75)
    x0, y0 = float(n["x"]), float(n["y"])

    x1, y1, att1 = _endpoint(c.get("start"), nodes_by_id, span)
    x2, y2, att2 = _endpoint(c.get("end"), nodes_by_id, span)

    tps = c.get("turning_points") or []
    pts_abs = []
    # v1.8.3：先判定坐标系。实测多数点落在 [0,w]×[0,h] => 相对偏移。
    # 但两端 attached_object 时 connector 包围盒可能不覆盖真实端点，
    # 此时改用端点坐标范围判定，避免把相对偏移误当绝对坐标。
    bx0, bx1 = min(x1, x2), max(x1, x2)
    by0, by1 = min(y1, y2), max(y1, y2)
    EPS = 1e-3                          # raw 里有 -2.5e-05 这种浮点误差
    for tp in tps:
        tx, ty = float(tp.get("x", 0)), float(tp.get("y", 0))
        in_node = (-EPS <= tx <= float(n["width"]) + EPS
                   and -EPS <= ty <= float(n["height"]) + EPS)
        in_span = (bx0 - EPS <= x0 + tx <= bx1 + EPS
                   and by0 - EPS <= y0 + ty <= by1 + EPS)
        if in_node or in_span:
            pts_abs.append((x0 + tx, y0 + ty))
        else:
            pts_abs.append((tx, ty))
    stats["tp"] += len(tps)

    seq = [(x1, y1)] + pts_abs + [(x2, y2)]
    d = "M " + " L ".join("%.2f %.2f" % p for p in seq)
    needs_arrow = any((side or {}).get("arrow_style") in ("line_arrow", "arrow", "triangle")
                      for side in (c.get("start"), c.get("end")))
    ms = ' marker-start="url(#arrowraw)"' if (c.get("start") or {}).get("arrow_style") not in (None, "none") else ""
    me = ' marker-end="url(#arrowraw)"' if (c.get("end") or {}).get("arrow_style") not in (None, "none") else ""
    frag = ('<path d="%s" fill="none" stroke="%s" stroke-opacity="%.2f" stroke-width="%.2f"'
            '%s%s/>' % (d, color, op, sw, ms, me))

    # v1.8.4/v1.8.6：diag 检测「折线退化成斜穿长线」。
    # 关键：检查渲染后的每一段是否斜，而不是首尾端点——带转折点的直角折线
    # 首尾看似斜向，实际路径全是横竖，不该计入。
    threshold = max(280.0, 0.22 * span)
    # 两端都吸附到形状边缘、且无转折点 => 作者手绘的合法斜连线，不算退化
    both_anchored = att1 and att2 and not tps
    if not both_anchored:
        for (ax, ay), (bx, by) in zip(seq, seq[1:]):
            dx, dy = abs(bx - ax), abs(by - ay)
            length = (dx * dx + dy * dy) ** 0.5
            if min(dx, dy) > 1.0 and length > threshold and (att1 or att2 or tps):
                stats["diag"] += 1
    return frag, needs_arrow


def render_board(nodes, img_uri_fn=None, pad=24.0):
    """nodes -> (svg, stats)。stats 提供 tp / tp_drop / diag / unknown 供对账。"""
    if not nodes:
        return "", {"empty": 1}
    xs0 = min(float(n["x"]) for n in nodes)
    ys0 = min(float(n["y"]) for n in nodes)
    xs1 = max(float(n["x"]) + float(n["width"]) for n in nodes)
    ys1 = max(float(n["y"]) + float(n["height"]) for n in nodes)
    W, H = (xs1 - xs0) + 2 * pad, (ys1 - ys0) + 2 * pad
    span = max(W, H)

    stats = {"text": 0, "table": 0, "image": 0, "missing_img": 0,
             "connector": 0, "composite_shape": 0, "mind_map": 0, "svg": 0,
             "paint": 0, "group": 0, "tp": 0, "tp_drop": 0, "diag": 0, "unknown": 0}
    by_id = {n.get("id"): n for n in nodes if n.get("id")}

    parts = ['<rect x="0" y="0" width="%.2f" height="%.2f" fill="#ffffff"/>' % (W, H)]
    has_arrow = False
    for n in sorted(nodes, key=lambda z: (z.get("z_index") or 0)):
        t = n.get("type")
        if t == "text_shape":
            parts.append(render_text_shape(n)); stats["text"] += 1
        elif t == "composite_shape":
            parts.append(render_composite_shape(n)); stats["composite_shape"] += 1
        elif t == "mind_map":
            parts.append(render_mind_map(n)); stats["mind_map"] += 1
        elif t == "table":
            parts.append(render_table(n)); stats["table"] += 1
        elif t == "image":
            tok = (n.get("image") or {}).get("token")
            uri = img_uri_fn(tok) if (img_uri_fn and tok) else None
            if not uri:
                stats["missing_img"] += 1
            parts.append(render_image(n, uri)); stats["image"] += 1
        elif t == "connector":
            frag, arrow = render_connector(n, by_id, span, stats)
            parts.append(frag); stats["connector"] += 1
            has_arrow = has_arrow or arrow
        elif t == "svg":
            parts.append(render_svg_node(n)); stats["svg"] += 1
        elif t == "paint":
            parts.append(render_paint(n)); stats["paint"] += 1
        elif t == "group":
            stats["group"] += 1                 # 纯容器，children 独立存在，跳过
        else:
            stats["unknown"] += 1               # v1.8.6：不再静默丢弃

    defs = ('<defs>%s</defs>' % (ARROW_MARKER % "#000000")) if has_arrow else ""
    svg = ('<svg xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink" '
           'width="%.0f" height="%.0f" viewBox="0 0 %.2f %.2f">'
           '<g transform="translate(%.2f,%.2f)">%s%s</g></svg>'
           % (W, H, W, H, pad - xs0, pad - ys0, defs, "".join(parts)))
    return svg, stats


# ---------------------------------------------------------------- 图片下载
_MIME = {b"\x89PNG": "image/png", b"\xff\xd8\xff": "image/jpeg", b"GIF8": "image/gif",
         b"RIFF": "image/webp", b"BM": "image/bmp"}


def _sniff(p: str) -> str:
    with open(p, "rb") as f:
        head = f.read(16)
    for k, v in _MIME.items():
        if head.startswith(k):
            return v
    return "image/png"


def fetch_image(token: str, out_dir: str, tag: str, timeout=120):
    """取画板内图片的原图。

    1) docs +media-download（原图，但文档禁止导出时会 permission_denied）
    2) docs +media-preview（预览，实测为节点原生分辨率）
    返回 (data_uri | None, 说明)。
    """
    ext_candidates = [".png", ".jpg", ".gif", ".webp", ".bmp", ".bin"]
    cli = os.environ.get("LARK_CLI", "lark-cli")
    for mode in ("media-download", "media-preview"):
        for ext in ext_candidates:
            dst = os.path.join(out_dir, tag + ext)
            if os.path.exists(dst) and os.path.getsize(dst) > 200:
                break
            cmd = ('%s docs +%s --token "%s" --output "%s" --overwrite --as user'
                   % (cli, mode, token, dst))
            subprocess.run(cmd, shell=True, capture_output=True, timeout=timeout)
            if os.path.exists(dst) and os.path.getsize(dst) > 200:
                break
        hit = [f for f in os.listdir(out_dir) if f.startswith(tag + ".")]
        if hit:
            p = os.path.join(out_dir, hit[0])
            mime = _sniff(p)
            b64 = base64.b64encode(open(p, "rb").read()).decode()
            return "data:%s;base64,%s" % (mime, b64), os.path.getsize(p)
    return None, "fetch failed"


def main_cli():
    import argparse
    ap = argparse.ArgumentParser(description="raw 节点结构 -> SVG")
    ap.add_argument("raw", help="raw json 文件（whiteboard +export --output-type raw 的输出）")
    ap.add_argument("--out", required=True)
    ap.add_argument("--img-dir", default="", help="图片缓存目录，默认 <out 同目录>/raw_img")
    a = ap.parse_args()
    j = json.load(open(a.raw, encoding="utf-8"))
    nodes = (j.get("data") or j).get("nodes") or []

    img_dir = a.img_dir or os.path.join(os.path.dirname(os.path.abspath(a.out)), "raw_img")
    os.makedirs(img_dir, exist_ok=True)
    cache = {}

    def uri_fn(tok):
        if tok not in cache:
            cache[tok] = fetch_image(tok, img_dir, "img_" + tok[-8:])[0]
        return cache[tok]

    svg, st = render_board(nodes, uri_fn)
    open(a.out, "w", encoding="utf-8").write(svg)
    print("wrote %s  %.1f KB  %s" % (a.out, len(svg) / 1024, st))


if __name__ == "__main__":
    main_cli()
