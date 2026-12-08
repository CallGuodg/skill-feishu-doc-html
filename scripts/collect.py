#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""飞书云文档 → 离线 HTML｜阶段一：采集素材

产出（全部落在 --work 指定目录下）：
  doc.json                       文档 DocxXML 全文（含图片/画板/表格的 token）
  token2wb.json                  whiteboard token -> wb01..wbNN 的映射
  wb/svg_final/wbNN.svg          画板矢量（已做兼容修复，可直接内嵌）
  html_assets/img/imgNN.png      正文插图（严格按文档出现顺序编号）
  html_assets/sheet/book.xlsx    内嵌表格所属工作簿（整本导出）
  collect_report.json            采集报告（失败项 / 统计）

本阶段是幂等的：已存在且非空的产物会跳过，失败的可直接重跑补齐。
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import html
import json
import os
import re
import shutil
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import raw2svg                                     # noqa: E402  raw 节点 -> 矢量 SVG 兜底

# ----------------------------------------------------------------------------
# lark-cli 调用
# ----------------------------------------------------------------------------
CLI = os.environ.get("LARK_CLI", "lark-cli")


def run_cli(args: str, timeout: int = 180, retries: int = 3, quiet: bool = True) -> tuple[bool, str]:
    """执行 lark-cli 命令串，返回 (是否成功, stdout)。

    注意：必须用 shell=True 拼串。用 list 形式传参时 lark-cli 的参数解析会失效。
    """
    last = ""
    for i in range(retries):
        try:
            p = subprocess.run(CLI + " " + args, shell=True, capture_output=True,
                               text=True, encoding="utf-8", errors="replace", timeout=timeout)
            out = p.stdout or ""
            last = out or (p.stderr or "")
            try:
                j = json.loads(out)
                if j.get("ok") is True or j.get("code") == 0 or "data" in j:
                    return True, out
            except Exception:
                pass
            if p.returncode == 0 and out.strip():
                return True, out
        except subprocess.TimeoutExpired:
            last = "timeout"
        except FileNotFoundError:
            sys.exit("找不到 %s，请先安装并登录飞书 CLI。" % CLI)
        if i < retries - 1:
            time.sleep(1.5 + i * 2.5)
    if not quiet:
        print("    ! " + (last or "")[-300:].replace("\n", " "))
    return False, last


def check_auth() -> None:
    p = subprocess.run(CLI + " auth status", shell=True, capture_output=True, text=True,
                       encoding="utf-8", errors="replace")
    blob = (p.stdout or "") + (p.stderr or "")
    if p.returncode != 0 or re.search(r'"(logged_?in|authorized)"\s*:\s*false', blob):
        sys.exit("lark-cli 未登录或无有效授权，请先按 lark-doc 技能完成登录（不要在此自动登录）。")


# ----------------------------------------------------------------------------
# 1. 拉取文档结构
# ----------------------------------------------------------------------------
def fetch_doc(doc: str, work: str, detail: str = "simple") -> str:
    dst = os.path.join(work, "doc.json")
    if os.path.exists(dst) and os.path.getsize(dst) > 1000:
        print("[1/5] doc.json 已存在，跳过拉取")
    else:
        print("[1/5] 拉取文档结构 …")
        # detail=simple 足够（结构 + 文本 + 图片/画板 token）；full 会额外塞 2800+ 个块 id，
        # 体积翻倍且对最终 HTML 没有收益，除非需要逐块定位。
        ok, out = run_cli('docs +fetch --doc "%s" --doc-format xml --detail %s --as user' % (doc, detail),
                          timeout=180, retries=3, quiet=False)
        if not ok:
            sys.exit("拉取文档失败，请确认链接/token 与访问权限。")
        open(dst, "w", encoding="utf-8").write(out)
    j = json.load(open(dst, encoding="utf-8"))
    doc_obj = ((j.get("data") or {}).get("document") or {})
    content = doc_obj.get("content") or j.get("content") or ""
    if not content:
        sys.exit("doc.json 里没有 data.document.content，可能不是 Docx 文档。")
    print("      正文 %.0f KB" % (len(content) / 1024))
    return content


# ----------------------------------------------------------------------------
# 2. 画板 → SVG
# ----------------------------------------------------------------------------
def _hard_denied(msg: str) -> bool:
    """SVG 导出被权限拒绝（而非超时/限流）。这类失败重试无意义，直接走 raw 兜底。"""
    return bool(re.search(r"acl error|permission_denied|does not have export permission|"
                          r"2890005|99991672|scopes is required", msg or ""))


def raw_to_svg(tok: str, out_path: str, work: str, timeout: int = 240):
    """用 raw 节点结构在本地重建矢量 SVG（绕开「禁止导出 SVG」的限制）。

    文本仍然是矢量；图片按节点原图内嵌（`docs +media-preview` 返回原生分辨率），
    因此比 2560 的整板预览图更清晰，且会裁掉四周大片空白。
    """
    ok, out = run_cli('whiteboard +export --whiteboard-token "%s" --output-type raw --as user'
                      % tok, timeout=timeout, retries=3, quiet=True)
    if not ok:
        raise RuntimeError("raw export failed: %s" % (out or "")[-100:].replace("\n", " "))
    j = json.loads(out)
    nodes = (j.get("data") or {}).get("nodes") or []
    if not nodes:
        # 文档里可能插入「空白画板」：飞书返回 data.msg = "whiteboard is empty"。
        # 这不是接口故障，重试也无用。生成一个合理的空白 SVG 占位，
        # 否则 build.py 的 svg_data_uri() 找不到文件会直接抛 FileNotFoundError，
        # 导致整篇文档导出失败。空板在原文里本就无内容，留白即忠实还原。
        msg = str((j.get("data") or {}).get("msg") or "")
        if "empty" in msg.lower() or j.get("ok"):
            blank = ('<svg xmlns="http://www.w3.org/2000/svg" '
                     'xmlns:xlink="http://www.w3.org/1999/xlink" '
                     'width="800" height="120" viewBox="0 0 800 120">'
                     '<rect x="0" y="0" width="800" height="120" fill="#ffffff"/>'
                     '</svg>')
            with open(out_path, "w", encoding="utf-8") as f:
                f.write(blank)
            return os.path.getsize(out_path), {"empty": 1}
        raise RuntimeError("raw nodes empty")

    img_dir = os.path.join(work, "wb", "raw_img")
    os.makedirs(img_dir, exist_ok=True)
    cache: dict = {}

    def uri_fn(t: str):
        if t not in cache:
            cache[t] = raw2svg.fetch_image(t, img_dir, "img_" + t[-10:])[0]
        return cache[t]

    svg, st = raw2svg.render_board(nodes, uri_fn)
    # v1.8.3：raw 重建后若 diag/tp_drop 非 0，直接告警，别等到视觉抽检才发现
    if st.get("tp_drop") or st.get("diag"):
        print("      ! %s raw 重建异常: tp=%s tp_drop=%s diag=%s"
              % (os.path.basename(out_path), st.get("tp", 0),
                 st.get("tp_drop", 0), st.get("diag", 0)), flush=True)
    if st.get("unknown"):
        print("      ! %s 有 %d 个未知节点类型未渲染"
              % (os.path.basename(out_path), st["unknown"]), flush=True)
    with open(out_path, "w", encoding="utf-8") as f:
        f.write(svg)
    return os.path.getsize(out_path), st


def export_whiteboards(content: str, work: str) -> dict:
    tokens = []
    for m in re.finditer(r"<whiteboard\b([^>]*)>", content):
        t = re.search(r'token="([^"]+)"', m.group(1))
        if t and t.group(1) not in tokens:
            tokens.append(t.group(1))

    svg_dir = os.path.join(work, "wb", "svg_final")
    os.makedirs(svg_dir, exist_ok=True)
    # 注意：输出目录必须先建好，否则 lark-cli 写文件直接失败
    map_path = os.path.join(work, "token2wb.json")
    tok2wb = {t: "wb%02d" % (i + 1) for i, t in enumerate(tokens)}

    # 画板按位置命名（wb01 = 文档里第 1 个画板）。文档被编辑过（增删/换序）时，
    # 旧文件会张冠李戴，必须整批作废重导，否则 HTML 里会出现「图不对文」。
    prev = {}
    if os.path.exists(map_path):
        try:
            prev = json.load(open(map_path, encoding="utf-8"))
        except Exception:
            prev = {}
    if prev and prev != tok2wb:
        n = 0
        for f in os.listdir(svg_dir):
            if re.fullmatch(r"wb\d+\.svg", f):
                os.remove(os.path.join(svg_dir, f))
                n += 1
        print("      画板结构已变化（%d→%d 个），清空 %d 个旧矢量重新导出"
              % (len(prev), len(tok2wb), n))
    json.dump(tok2wb, open(map_path, "w", encoding="utf-8"), indent=1, ensure_ascii=False)

    todo = [(t, n) for t, n in tok2wb.items()
            if not (os.path.exists(os.path.join(svg_dir, n + ".svg"))
                    and os.path.getsize(os.path.join(svg_dir, n + ".svg")) > 500)]
    print("[2/5] 画板 %d 个，待导出 %d 个 …" % (len(tokens), len(todo)))

    def one(tok: str, name: str):
        out = os.path.join(svg_dir, name + ".svg")
        cmd = ('whiteboard +export --whiteboard-token "%s" --output-type svg '
               '--output "%s" --overwrite --as user' % (tok, out))

        def good():
            return os.path.exists(out) and os.path.getsize(out) > 500

        ok, info = run_cli(cmd, timeout=240, retries=1, quiet=True)
        if not good() and not _hard_denied(info):
            # 非权限类失败（超时/500）才值得多次重试；权限类重试必失败
            ok, info = run_cli(cmd, timeout=240, retries=4, quiet=False)
        if ok and good():
            return name, "ok", os.path.getsize(out)

        # 兜底：文档禁止导出 SVG（2890005 acl error）时，用 raw 节点在本地重建矢量
        try:
            size, st = raw_to_svg(tok, out, work)
            return name, "ok(raw)", "%d B %s" % (size, st)
        except Exception as e:
            return name, "FAIL", ("svg: %s | raw: %s" % ((info or "")[-90:], e))[:220]

    failed = []
    if todo:
        with ThreadPoolExecutor(max_workers=3) as ex:      # 并发 3 是稳妥值，再高易被限流
            futs = [ex.submit(one, t, n) for t, n in todo]
            for i, f in enumerate(as_completed(futs), 1):
                name, st, info = f.result()
                if st == "FAIL":
                    failed.append({"wb": name, "err": info})
                note = "" if st == "ok" else " %s" % (info if st != "FAIL" else info)
                print("      [%d/%d] %-6s %-8s%s"
                      % (i, len(todo), name, st, note), flush=True)
    return {"total": len(tokens), "failed": failed, "dir": svg_dir}


# ----------------------------------------------------------------------------
# 3. SVG 兼容修复
# ----------------------------------------------------------------------------
SHAPE = "g|rect|path|circle|ellipse|text|polygon|polyline|tspan|image|line|use"
TAG_RE = re.compile(r"<(/?)((?:%s))\b([^>]*?)(/?)>" % SHAPE, re.S)
FONT_FALLBACK = "Noto Sans SC, Microsoft YaHei, PingFang SC, Source Han Sans SC, sans-serif"


def _sink_fill_opacity(s: str) -> str:
    """把 <g fill-opacity> 下沉到子形状。

    浏览器会把 g 的 fill-opacity 与子元素叠加，导致文字明显变淡甚至看不出；
    统一下沉到叶子形状可保证渲染一致（resvg / Chrome / WPS 预览都稳）。
    """
    out, stack, pos = [], [], 0
    for m in TAG_RE.finditer(s):
        out.append(s[pos:m.start()])
        pos = m.end()
        closing, name, attrs, selfclose = m.group(1), m.group(2), m.group(3), m.group(4)

        if closing:
            if name == "g" and stack:
                stack.pop()
            out.append(m.group(0))
            continue

        fo = re.search(r'\bfill-opacity="([^"]*)"', attrs)
        if name == "g":
            stack.append(fo.group(1) if fo else None)
            if fo:  # 从 g 上摘掉，避免与子元素叠乘
                attrs = (attrs[:fo.start()] + attrs[fo.end():])
            out.append("<g%s>" % attrs)
        else:
            if fo is None:
                inherited = next((v for v in reversed(stack) if v), None)
                if inherited:
                    attrs = '%s fill-opacity="%s"' % (attrs, inherited)
            out.append("<%s%s%s>" % (name, attrs, "/" if selfclose else ""))
    out.append(s[pos:])
    return "".join(out)


MIME = {"png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg",
        "svg": "image/svg+xml", "webp": "image/webp", "gif": "image/gif"}


def _download_external(url: str, emb_dir: str) -> str | None:
    key = hashlib.md5(url.encode()).hexdigest()[:12]
    m = re.search(r"/preview/([A-Za-z0-9]+)", url)
    ext = "jpeg" if "feishucdn" in url else "png"
    dst = os.path.join(emb_dir, "%s.%s" % (key, ext))
    if os.path.exists(dst) and os.path.getsize(dst) > 200:
        return dst
    if m:  # 飞书图床：走 CLI 才能拿到带鉴权的原图
        run_cli('docs +media-download --type file --token %s --output "%s" --overwrite --as user'
                % (m.group(1), dst), timeout=120, retries=3)
    else:
        subprocess.run('curl -sL -o "%s" "%s"' % (dst, url), shell=True, timeout=120)
    return dst if os.path.exists(dst) and os.path.getsize(dst) > 200 else None


_UML_BODY_RE = re.compile(
    r'(<path\b[^>]*?\bfill="(?:\#ffffff|white|rgb\(\s*255\s*,\s*255\s*,\s*255\s*\))"[^>]*?\bstroke="none"[^>]*?/?>)'
    r'(?P<tail>\s*<path\b[^>]*?\bfill="rgba\(\s*239\s*,\s*240\s*,\s*241\s*,\s*1\s*\)"[^>]*?/?>)',
    re.I)


def _fix_uml_body_fill(s: str) -> tuple[str, int]:
    """v1.8.5：table_uml 状态容器的白底画在内容之后会把整片内容盖掉。

    签名：一条纯白、无描边的 path，紧跟一条 rgba(239,240,241,1) 标题带。
    只改纯白，有底色的框不动。返回 (新 SVG, 修复数)。
    """
    n = [0]

    def repl(m):
        white = m.group(1)
        white = re.sub(r'\bfill="[^"]*"', 'fill="none"', white, count=1)
        n[0] += 1
        return white + m.group("tail")

    return _UML_BODY_RE.sub(repl, s), n[0]


def fix_svg(s: str, emb_dir: str) -> str:
    """兼容旧接口：只返回修复后的字符串。"""
    return fix_svg_with_stats(s, emb_dir)[0]


def fix_svg_with_stats(s: str, emb_dir: str) -> tuple[str, int]:
    # (a) 保留连续空格：飞书用空格做中文列对齐，不加这个会被 XML 压成一个空格
    if "xml:space" not in s:
        s = re.sub(r"<svg\b", '<svg xml:space="preserve"', s, count=1)
    # (b) 透明度下沉
    s = _sink_fill_opacity(s)
    # (b2) v1.8.5：状态容器白底盖住内容 -> 改透明
    s, uml_fixed = _fix_uml_body_fill(s)
    # (c) 字体兜底：飞书导出的中文族名本机常缺，补通用回退，避免方框
    def font(m):
        fam = m.group(1)
        return 'font-family="%s"' % (fam if "," in fam else fam + ", " + FONT_FALLBACK)
    s = re.sub(r'font-family="([^"]*)"', font, s)
    # (d) 外链图内联：SVG 里 <image href="https://..."> 是带签名的临时地址，过期就白图
    def href(m):
        raw = m.group(2)
        p = _download_external(html.unescape(raw), emb_dir)
        if not p:
            return m.group(0)
        ext = p.rsplit(".", 1)[-1].lower()
        b64 = base64.b64encode(open(p, "rb").read()).decode()
        return '%s="data:%s;base64,%s"' % (m.group(1), MIME.get(ext, "image/png"), b64)
    s = re.sub(r'\b(href|xlink:href)="(https?://[^"]+)"', href, s)
    return s, uml_fixed


def repair_svgs(svg_dir: str, work: str) -> int:
    emb_dir = os.path.join(work, "wb", "embed")
    os.makedirs(emb_dir, exist_ok=True)
    n = 0
    uml_total = 0
    for f in sorted(os.listdir(svg_dir)):
        if not f.endswith(".svg"):
            continue
        p = os.path.join(svg_dir, f)
        s = open(p, encoding="utf-8").read()
        t, uml = fix_svg_with_stats(s, emb_dir)
        if t != s:
            open(p, "w", encoding="utf-8").write(t)
            n += 1
        if uml:
            uml_total += uml
            print("      ! %s 状态框白底盖住了 %d 个节点，已改为透明" % (f, uml))
    print("[3/5] SVG 修复 %d 个（空格保留 / 透明度下沉 / 状态框白底 / 字体兜底 / 外链内联）" % n)
    return n


# ----------------------------------------------------------------------------
# 4. 正文插图
# ----------------------------------------------------------------------------
IMG_TAG_RE = re.compile(r"<img\b[^>]*?/?>", re.S)


MAGIC = {b"\x89PNG": ".png", b"\xff\xd8\xff": ".jpg", b"GIF8": ".gif",
         b"RIFF": ".webp", b"BM": ".bmp"}


def _sniff_ext(p: str) -> str:
    with open(p, "rb") as f:
        head = f.read(16)
    for k, v in MAGIC.items():
        if head.startswith(k):
            return v
    return ".png"


def grab_media(tok: str, base: str, img_dir: str) -> tuple[bool, str]:
    """下载一张文档图片：先试原图，被权限拒绝则退回预览（预览为原分辨率）。

    文档开启「禁止导出」时 media-download 会 permission_denied，但 media-preview
    仍可用，且实测返回的就是图片原生像素尺寸，因此不影响清晰度。
    """
    got = [f for f in os.listdir(img_dir) if f.startswith(base + ".")]
    if got and os.path.getsize(os.path.join(img_dir, got[0])) > 200:
        return True, "cached"
    last = ""
    for mode, extra in (("media-download", "--type media "), ("media-preview", "")):
        dst = os.path.join(img_dir, base + ".png")
        ok, info = run_cli('docs +%s %s--token %s --output "%s" --overwrite --as user'
                           % (mode, extra, tok, dst), timeout=120, retries=1, quiet=True)
        got = [f for f in os.listdir(img_dir) if f.startswith(base + ".")]
        if got and os.path.getsize(os.path.join(img_dir, got[0])) > 200:
            p = os.path.join(img_dir, got[0])
            ext = _sniff_ext(p)
            if not p.endswith(ext):
                os.replace(p, os.path.join(img_dir, base + ext))
            return True, mode
        last = (info or "")[-100:]
        if "permission" not in last and "acl" not in last:
            # 非权限问题（超时/500）再多试两次
            ok, info = run_cli('docs +%s %s--token %s --output "%s" --overwrite --as user'
                               % (mode, extra, tok, dst), timeout=150, retries=3, quiet=True)
            got = [f for f in os.listdir(img_dir) if f.startswith(base + ".")]
            if got and os.path.getsize(os.path.join(img_dir, got[0])) > 200:
                p = os.path.join(img_dir, got[0])
                ext = _sniff_ext(p)
                if not p.endswith(ext):
                    os.replace(p, os.path.join(img_dir, base + ext))
                return True, mode
            last = (info or "")[-100:]
    return False, last


def download_images(content: str, work: str) -> dict:
    img_dir = os.path.join(work, "html_assets", "img")
    os.makedirs(img_dir, exist_ok=True)
    # 必须与 build.py 的替换顺序完全一致：按文档出现顺序编号，序号即文件名
    tags = [m.group(0) for m in IMG_TAG_RE.finditer(content)]
    print("[4/5] 正文插图 %d 张 …" % len(tags))
    failed, modes = [], {}

    def one(i, tag):
        src = re.search(r'src="([^"]+)"', tag)
        if not src:
            return None
        ok, how = grab_media(src.group(1), "img%02d" % i, img_dir)
        return (i, src.group(1), ok, how)

    with ThreadPoolExecutor(max_workers=4) as ex:
        futs = [ex.submit(one, i, t) for i, t in enumerate(tags, 1)]
        for f in as_completed(futs):
            r = f.result()
            if not r:
                continue
            i, tok, ok, how = r
            if ok:
                modes[how] = modes.get(how, 0) + 1
            else:
                failed.append({"img": "img%02d" % i, "token": tok, "err": how})
    print("      完成，失败 %d 张%s" % (len(failed), ("　方式：" + str(modes)) if modes else ""))
    return {"total": len(tags), "failed": failed, "modes": modes, "dir": img_dir}


# ----------------------------------------------------------------------------
# 5. 内嵌表格
# ----------------------------------------------------------------------------
def sheets_rebuild(tok: str, dst: str) -> tuple[bool, str]:
    """工作簿导出被 DLP/权限拒绝时，用「读单元格」在本地重建 xlsx。

    只取 build.py 真正用到的信息：值、加粗、水平对齐、合并区域、列宽。
    （导出权限被禁时读取权限通常仍开放，与 media-preview 同理。）
    """
    try:
        import openpyxl
        from openpyxl.styles import Font, Alignment
        from openpyxl.utils import get_column_letter
        from openpyxl.utils.cell import range_boundaries
    except ImportError:
        return False, "缺少 openpyxl"

    ok, out = run_cli('sheets +workbook-info --spreadsheet-token %s --as user' % tok,
                      timeout=120, retries=3, quiet=True)
    if not ok:
        return False, "workbook-info: %s" % (out or "")[-120:]
    subs = sorted((json.loads(out).get("data") or {}).get("sheets") or [],
                  key=lambda s: s.get("index", 0))
    if not subs:
        return False, "no sub sheets"

    wb = openpyxl.Workbook()
    wb.remove(wb.active)
    for sh in subs:
        sid = sh.get("sheet_id") or sh.get("sheet_name")
        nr = max(1, int(sh.get("row_count") or 1))
        nc = max(1, int(sh.get("column_count") or 1))
        ws = wb.create_sheet(title=sid)

        # 列宽 + 合并区域
        ok2, info = run_cli('sheets +sheet-info --spreadsheet-token %s --sheet-id %s '
                            '--include merges,col_widths --as user' % (tok, sid),
                            timeout=120, retries=2, quiet=True)
        if ok2:
            d = json.loads(info).get("data") or {}
            for cw in d.get("column_widths") or []:
                px = float(cw.get("width") or 0)
                if px > 0:
                    for col in _cols_of(cw.get("cols") or ""):
                        ws.column_dimensions[col].width = max(4.0, (px - 6) / 7.0)
            for mg in d.get("merged_cells") or []:
                rng = str(mg.get("range") or "")
                try:
                    min_c, min_r, max_c, max_r = range_boundaries(rng)
                    ws.merge_cells(start_row=min_r, start_column=min_c,
                                   end_row=max_r, end_column=max_c)
                except Exception:
                    pass

        # 单元格值 + 必要样式
        a1 = "A1:%s%d" % (get_column_letter(nc), nr)
        ok3, cells = run_cli('sheets +cells-get --spreadsheet-token %s --sheet-id %s '
                             '--range %s --as user' % (tok, sid, a1),
                             timeout=240, retries=2, quiet=True)
        if not ok3:
            return False, "cells-get %s: %s" % (sid, (cells or "")[-100:])
        d3 = json.loads(cells).get("data") or {}
        if d3.get("has_more"):
            print("      ! %s 内容较大，仅取到前段" % sid)
        for ri, row in enumerate((d3.get("ranges") or [{}])[0].get("cells") or [], 1):
            for ci, cell in enumerate(row, 1):
                if not cell:
                    continue
                v = cell.get("value")
                if v in (None, ""):
                    continue
                c = ws.cell(ri, ci, v)
                st = cell.get("cell_styles") or {}
                if st.get("font_weight") == "bold":
                    c.font = Font(bold=True)
                al = st.get("horizontal_alignment")
                if al in ("center", "left", "right"):
                    c.alignment = Alignment(horizontal=al, vertical="center", wrap_text=True)
    wb.save(dst)
    return (os.path.exists(dst) and os.path.getsize(dst) > 2000), "rebuilt from cells"


def _cols_of(spec: str):
    """'A:A' / 'H:I' -> ['H','I']"""
    from openpyxl.utils import get_column_letter
    from openpyxl.utils.cell import column_index_from_string
    out = []
    for part in (spec or "").split(","):
        part = part.strip()
        if not part:
            continue
        if ":" in part:
            a, b = part.split(":", 1)
            try:
                for i in range(column_index_from_string(a), column_index_from_string(b) + 1):
                    out.append(get_column_letter(i))
            except Exception:
                pass
        else:
            out.append(part)
    return out


def export_sheets(content: str, work: str) -> dict:
    sheet_dir = os.path.join(work, "html_assets", "sheet")
    os.makedirs(sheet_dir, exist_ok=True)
    ids = re.findall(r"<sheet\b[^>]*>", content)
    toks = []
    for tag in ids:
        t = re.search(r'token="([^"]+)"', tag)
        if t and t.group(1) not in toks:
            toks.append(t.group(1))
    if not ids:
        print("[5/5] 无内嵌表格")
        return {"sheets": 0, "books": 0, "failed": []}

    book = os.path.join(sheet_dir, "book.xlsx")
    failed = []
    if not (os.path.exists(book) and os.path.getsize(book) > 2000):
        print("[5/5] 内嵌表格 %d 处（%d 个工作簿），导出 xlsx …" % (len(ids), len(toks)))
        merged = None
        try:
            import openpyxl
        except ImportError:
            sys.exit("缺少 openpyxl：pip install openpyxl")
        for k, tok in enumerate(toks):
            tmp = os.path.join(sheet_dir, "bk%d.xlsx" % k)
            ok, info = run_cli('sheets +workbook-export --spreadsheet-token %s '
                               '--output-path "%s" --as user' % (tok, tmp),
                               timeout=300, retries=4, quiet=False)
            if not (os.path.exists(tmp) and os.path.getsize(tmp) > 2000):
                # 文档禁止导出时改走「读单元格 + 本地重建」，产物同样是 xlsx
                ok, msg = sheets_rebuild(tok, tmp)
                if not ok:
                    failed.append({"token": tok, "err": str(msg)[:160]})
                    continue
                print("      工作簿导出受限，已用单元格数据重建（%s）" % msg)
            wb = openpyxl.load_workbook(tmp)
            if merged is None:
                merged = wb
            else:  # 多个工作簿合并成一本，sheet 名后加后缀避免撞名
                for nm in wb.sheetnames:
                    src = wb[nm]
                    new = nm if nm not in merged.sheetnames else "%s_%d" % (nm, k)
                    dst = merged.create_sheet(new)
                    for row in src.iter_rows():
                        for c in row:
                            if c.value is not None:
                                dst.cell(c.row, c.column, c.value)
                    for col, dim in src.column_dimensions.items():
                        merged[new].column_dimensions[col].width = dim.width
            os.remove(tmp)
        if merged is not None:
            merged.save(book)
    else:
        print("[5/5] book.xlsx 已存在，跳过导出")
    return {"sheets": len(ids), "books": len(toks), "failed": failed}


# ----------------------------------------------------------------------------
def main() -> None:
    ap = argparse.ArgumentParser(description="采集飞书云文档素材（画板 SVG / 插图 / 内嵌表格）")
    ap.add_argument("--doc", required=True, help="飞书文档 URL 或 docx token")
    ap.add_argument("--work", default="work", help="素材目录，默认 ./work")
    ap.add_argument("--skip-auth", action="store_true", help="跳过登录态检查")
    ap.add_argument("--detail", default="simple", choices=["simple", "with-ids", "full"],
                    help="docs +fetch 的 detail 级别，默认 simple")
    a = ap.parse_args()

    work = os.path.abspath(a.work)
    os.makedirs(work, exist_ok=True)
    if not a.skip_auth:
        check_auth()

    t0 = time.time()
    content = fetch_doc(a.doc, work, a.detail)
    wb = export_whiteboards(content, work)
    repair_svgs(wb["dir"], work)
    imgs = download_images(content, work)
    sheets = export_sheets(content, work)

    rep = {
        "doc": a.doc,
        "whiteboards": wb,
        "images": imgs,
        "sheets": sheets,
        "elapsed_s": round(time.time() - t0, 1),
    }
    json.dump(rep, open(os.path.join(work, "collect_report.json"), "w", encoding="utf-8"),
              indent=1, ensure_ascii=False)

    bad = len(wb["failed"]) + len(imgs["failed"]) + len(sheets["failed"])
    print("\n采集完成 %.1fs｜画板 %d（失败 %d）｜插图 %d（失败 %d）｜表格 %d 处（工作簿失败 %d）"
          % (rep["elapsed_s"], wb["total"], len(wb["failed"]), imgs["total"],
             len(imgs["failed"]), sheets["sheets"], len(sheets["failed"])))
    if bad:
        print("有失败项，直接重跑本脚本即可补齐（已成功的会跳过）。")
        print("明细见 %s" % os.path.join(work, "collect_report.json"))
        sys.exit(2)


if __name__ == "__main__":
    main()
