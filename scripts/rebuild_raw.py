#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""v1.8.4：批量重画 raw 兜底导出的画板。

只挑 `wb/svg_final/*.svg` 里含 `id="arrowraw"` 的（说明是 raw 重建，
官方 SVG 导出失败），重拉 raw 节点 → 用修复后的 raw2svg 重画 →
复用 collect.fix_svg 做兼容修复。官方导出成功的画板不动。

图片直接取 `wb/raw_img` 里已缓存的原图，不联网。

用法：
    python rebuild_raw.py --work ./work_A --work ./work_B   # 重画+重出 HTML
    python rebuild_raw.py --all                              # 所有 work_* 目录
    python rebuild_raw.py --work ./work_A --dry-run          # 只看会改哪些
    python rebuild_raw.py --work ./work_A --no-build         # 只重画 SVG，不重出 HTML

覆盖前自动备份为 `wb/svg_final.bak_<时间戳>`，HTML 备份为
`<项目根>/_bak_rebuild_raw_<时间戳>/`。
"""
from __future__ import annotations

import argparse
import base64
import datetime
import glob
import json
import os
import shutil
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import collect                                     # noqa: E402
import raw2svg                                     # noqa: E402

STAMP = datetime.datetime.now().strftime("%m%d_%H%M")


def uri_fn_from_cache(work: str, img_uri_cache: dict):
    img_dir = os.path.join(work, "wb", "raw_img")

    def uri_fn(tok):
        if not tok:
            return None
        if tok in img_uri_cache:
            return img_uri_cache[tok]
        tag = "img_" + tok[-10:]
        hits = [f for f in os.listdir(img_dir) if f.startswith(tag + ".")] \
            if os.path.isdir(img_dir) else []
        val = None
        if hits:
            p = os.path.join(img_dir, hits[0])
            mime = raw2svg._sniff(p)
            val = "data:%s;base64,%s" % (mime, base64.b64encode(open(p, "rb").read()).decode())
        img_uri_cache[tok] = val
        return val

    return uri_fn


def raw_nodes_of(tok: str):
    ok, out = collect.run_cli(
        'whiteboard +export --whiteboard-token "%s" --output-type raw --as user' % tok,
        timeout=240, retries=3, quiet=True)
    if not ok:
        raise RuntimeError("raw export failed: %s" % (out or "")[-100:])
    nodes = (json.loads(out).get("data") or {}).get("nodes") or []
    if not nodes:
        raise RuntimeError("raw nodes empty")
    return nodes


def rebuild_one(work: str, name: str, dry: bool = False, emb_dir: str = ""):
    svg_dir = os.path.join(work, "wb", "svg_final")
    svg_path = os.path.join(svg_dir, name + ".svg")
    if not os.path.exists(svg_path):
        return False, "no svg"
    s = open(svg_path, encoding="utf-8", errors="replace").read()
    if 'id="arrowraw"' not in s:
        return False, "not raw"
    if dry:
        return True, "dry-run"

    tok_map = json.load(open(os.path.join(work, "token2wb.json"), encoding="utf-8"))
    toks = [k for k, v in tok_map.items() if v == name]
    if not toks:
        return False, "no token"

    nodes = raw_nodes_of(toks[0])
    uri_fn = uri_fn_from_cache(work, {})
    svg2, st = raw2svg.render_board(nodes, uri_fn)
    svg2 = collect.fix_svg(svg2, emb_dir)

    if st.get("tp_drop") or st.get("diag") or st.get("unknown"):
        print("    ! %s %s tp_drop=%s diag=%s unknown=%s"
              % (os.path.basename(work), name, st.get("tp_drop"), st.get("diag"), st.get("unknown")))
    with open(svg_path, "w", encoding="utf-8") as f:
        f.write(svg2)
    return True, "%d KB %s" % (len(svg2) // 1024, st)


def main():
    ap = argparse.ArgumentParser(description="批量重画 raw 兜底画板（v1.8.4）")
    ap.add_argument("--work", action="append", default=[], help="素材目录，可多次指定")
    ap.add_argument("--all", action="store_true", help="处理当前目录下所有 work_* 目录")
    ap.add_argument("--dry-run", action="store_true", help="只列出会重画的画板")
    ap.add_argument("--no-build", action="store_true", help="只重画 SVG，不重出 HTML")
    ap.add_argument("--out", default="", help="重出 HTML 的输出路径（单 work 目录时有效）")
    a = ap.parse_args()

    root = os.getcwd()
    works = [os.path.abspath(w) for w in a.work]
    if a.all:
        works += sorted(glob.glob(os.path.join(root, "work_*")))
    if not works:
        sys.exit("请指定 --work 或 --all")
    works = list(dict.fromkeys(works))

    todo = []
    for work in works:
        svg_dir = os.path.join(work, "wb", "svg_final")
        if not os.path.isdir(svg_dir):
            continue
        for f in sorted(glob.glob(os.path.join(svg_dir, "wb*.svg"))):
            s = open(f, encoding="utf-8", errors="replace").read()
            if 'id="arrowraw"' in s:
                todo.append((work, os.path.basename(f)[:-4]))
    print("待重画 %d 张（来自 %d 个目录）" % (len(todo), len(works)), flush=True)
    if not todo:
        return

    # 覆盖前备份 SVG
    if not a.dry_run:
        for work in sorted({w for w, _ in todo}):
            svg_dir = os.path.join(work, "wb", "svg_final")
            bak = os.path.join(work, "wb", "svg_final.bak_" + STAMP)
            if not os.path.exists(bak):
                shutil.copytree(svg_dir, bak)
    print("备份: wb/svg_final.bak_%s" % STAMP, flush=True)

    emb_cache = {}
    ok_n, fail = 0, []
    for i, (work, name) in enumerate(todo, 1):
        emb = emb_cache.setdefault(work, os.path.join(work, "wb", "embed"))
        os.makedirs(emb, exist_ok=True)
        try:
            ok, info = rebuild_one(work, name, a.dry_run, emb)
            if ok:
                ok_n += 1
            print("  [%d/%d] %-34s %-6s %s"
                  % (i, len(todo), os.path.basename(work) + "/" + name,
                     "OK" if ok else "SKIP", info), flush=True)
        except Exception as e:
            fail.append((work, name, str(e)[:120]))
            print("  [%d/%d] %-34s FAIL %s"
                  % (i, len(todo), os.path.basename(work) + "/" + name, str(e)[:120]),
                  flush=True)
    print("\n重画完成 %d/%d，失败 %d" % (ok_n, len(todo), len(fail)))

    if a.dry_run or a.no_build:
        return
    # 重出 HTML
    touched = sorted({w for w, _ in todo})
    build_py = os.path.join(HERE, "build.py")
    if a.out:
        if len(touched) != 1:
            sys.exit("--out 只能用于单个 --work 目录")
        out = os.path.abspath(a.out)
        bak_dir = os.path.join(root, "_bak_rebuild_raw_" + STAMP)
        os.makedirs(bak_dir, exist_ok=True)
        if os.path.exists(out):
            shutil.copy2(out, os.path.join(bak_dir, os.path.basename(out)))
        cmd = 'python "%s" --work "%s" --out "%s"' % (build_py, touched[0], out)
        print("重出 HTML:", out, flush=True)
        r = subprocess.run(cmd, shell=True, capture_output=True, text=True,
                           encoding="utf-8", errors="replace")
        print((r.stdout or "")[-800:])
        if r.returncode:
            print((r.stderr or "")[-500:])
        return

    # 无 --out：按 doc.json 里的标题匹配现有 HTML，沿用原文件名（可能是「空格+_高清HTML版」）
    import html as htmllib
    import re
    htmls = glob.glob(os.path.join(root, "*.html"))
    for work in touched:
        doc_path = os.path.join(work, "doc.json")
        title = ""
        if os.path.exists(doc_path):
            try:
                j = json.load(open(doc_path, encoding="utf-8"))
                c = ((j.get("data") or {}).get("document") or {}).get("content") or j.get("content") or ""
                m = re.search(r"<title>(.*?)</title>", c, re.S)
                title = htmllib.unescape(m.group(1)).strip() if m else ""
            except Exception:
                pass
        cand = [p for p in htmls if title and title in os.path.basename(p)] if title else []
        if not cand:
            print("! %s 找不到对应 HTML（标题=%r），请手工用 build.py 重出"
                  % (os.path.basename(work), title))
            continue
        out = cand[0]
        bak_dir = os.path.join(root, "_bak_rebuild_raw_" + STAMP)
        os.makedirs(bak_dir, exist_ok=True)
        shutil.copy2(out, os.path.join(bak_dir, os.path.basename(out)))
        cmd = 'python "%s" --work "%s" --out "%s"' % (build_py, work, out)
        print("重出 HTML:", out, flush=True)
        r = subprocess.run(cmd, shell=True, capture_output=True, text=True,
                           encoding="utf-8", errors="replace")
        print((r.stdout or "")[-500:])
        if r.returncode:
            print((r.stderr or "")[-400:])


if __name__ == "__main__":
    main()
