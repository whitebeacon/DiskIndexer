# -*- coding: utf-8 -*-
"""dir_indexer 的自检脚本：造一棵假目录树，验证扫描统计、TXT、DOCX 是否都对。"""

import os
import shutil
import sys
from pathlib import Path
import tempfile
import threading
import zipfile
import xml.etree.ElementTree as ET

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import dir_indexer as di  # noqa: E402

FAILS = []


def check(name, cond, extra=""):
    print(("  PASS  " if cond else "  FAIL  ") + name + ("" if cond else f"   <- {extra}"))
    if not cond:
        FAILS.append(name)


def make_tree(base):
    os.makedirs(os.path.join(base, "研报数据集", "2023"))
    os.makedirs(os.path.join(base, "实验数据", "深层", "更深"))
    os.makedirs(os.path.join(base, "empty_dir"))
    with open(os.path.join(base, "研报数据集", "2023", "1.txt"), "w", encoding="utf-8") as f:
        f.write("a" * 100)
    with open(os.path.join(base, "研报数据集", "2023", "2.txt"), "w", encoding="utf-8") as f:
        f.write("b" * 200)
    with open(os.path.join(base, "研报数据集", "说明.md"), "w", encoding="utf-8") as f:
        f.write("c" * 50)
    with open(os.path.join(base, "实验数据", "深层", "更深", "data.bin"), "wb") as f:
        f.write(b"\0" * 1024)
    with open(os.path.join(base, "root_file.log"), "w", encoding="utf-8") as f:
        f.write("d" * 10)


def main():
    work = tempfile.mkdtemp(prefix="idx_test_")
    try:
        src = os.path.join(work, "实验室数据")
        os.makedirs(src)
        make_tree(src)

        print("[1] 扫描")
        root, stats = di.scan_tree(src)
        check("文件夹数 = 7", stats.dirs == 7, stats.dirs)
        check("文件数 = 5", stats.files == 5, stats.files)
        check("文件总数聚合 = 5", root.total_files == 5, root.total_files)
        check("总大小 = 1384", root.total_size == 1384, root.total_size)

        sub = next(c for c in root.children if c.name == "研报数据集")
        check("子目录大小聚合 = 350", sub.total_size == 350, sub.total_size)
        check("子目录直接下级 = 1（文件不算文件夹）", sub.dir_count == 1, sub.dir_count)
        check("无权限目录 = 0", stats.inaccessible == 0, stats.inaccessible)

        print("[2] TXT（目录级）")
        header = di.header_lines(root, stats, True, False, True)
        txt_only_dirs = os.path.join(work, "index_dirs.txt")
        di.render_txt(root, txt_only_dirs, True, False, header)
        with open(txt_only_dirs, "r", encoding="utf-8-sig") as f:
            body = f.read()
        raw = open(txt_only_dirs, "rb").read()
        check("UTF-8 BOM 开头", raw[:3] == b"\xef\xbb\xbf", raw[:3])
        check("CRLF 换行", "\r\n" in raw.decode("utf-8-sig"))
        check("含根目录", os.path.basename(src) + "\\" in body)
        check("含二级目录", "研报数据集\\" in body)
        check("含树形连接符", "├─ " in body and "└─ " in body)
        check("目录级不列文件", "1.txt" not in body, "文件被意外列出")
        check("空目录也在清单里", "empty_dir\\" in body)
        check("有属性字段", "建 20" in body and "GB" in body or "KB" in body)
        check("有统计行", "文件夹 7 个" in body, body[:400])

        print("[3] TXT（展开到文件级）")
        txt_files = os.path.join(work, "index_files.txt")
        di.render_txt(root, txt_files, True, True, header)
        with open(txt_files, "r", encoding="utf-8-sig") as f:
            body2 = f.read()
        check("含 1.txt", "1.txt" in body2)
        check("含文件大小", "100 B" in body2)
        line_1txt = next(l for l in body2.splitlines() if "├─ 1.txt" in l)
        check("文件行缩进在目录之下", line_1txt.startswith("│  │  ├─ "), line_1txt)

        print("[4] DOCX")
        docx_path = os.path.join(work, "index.docx")
        di.render_docx(root, docx_path, True, True, header)
        check("docx 非空", os.path.getsize(docx_path) > 1000, os.path.getsize(docx_path))
        with zipfile.ZipFile(docx_path) as zf:
            names = set(zf.namelist())
            for required in ("[Content_Types].xml", "_rels/.rels", "word/document.xml",
                             "word/_rels/document.xml.rels", "word/styles.xml"):
                check(f"包含 {required}", required in names, sorted(names))
            doc_xml = zf.read("word/document.xml").decode("utf-8")
            sty_xml = zf.read("word/styles.xml").decode("utf-8")
            ET.fromstring(doc_xml)
            ET.fromstring(sty_xml)
            check("Heading1 用了", '<w:pStyle w:val="Heading1"/>' in doc_xml)
            check("Heading3 用了", '<w:pStyle w:val="Heading3"/>' in doc_xml)
            check("大纲级别定义齐全", sty_xml.count("outlineLvl") >= 9, sty_xml.count("outlineLvl"))
            check("heading 名称是内置名", 'w:val="heading 1"' in sty_xml)
            check("中文没被转义坏", "研报数据集" in doc_xml)

        print("[5] python-docx 交叉打开")
        try:
            import docx  # type: ignore
            d = docx.Document(docx_path)
            check("段落数 > 10", len(d.paragraphs) > 10, len(d.paragraphs))
            styles_used = {p.style.name for p in d.paragraphs}
            check("含 Heading 1 段落", "Heading 1" in styles_used, styles_used)
            check("含 Heading 2 段落", "Heading 2" in styles_used, styles_used)
            check("正文有中文", any("研报数据集" in p.text for p in d.paragraphs))
        except ImportError:
            print("  SKIP  python-docx 未安装，跳过交叉校验")

        print("[6] 深层目录 & 取消")
        deep = os.path.join(work, "deeproot")
        p = deep
        for i in range(40):
            p = os.path.join(p, f"level{i:02d}")
        os.makedirs(p)
        with open(os.path.join(p, "leaf.txt"), "w", encoding="utf-8") as f:
            f.write("x" * 5)
        droot, dstats = di.scan_tree(deep)
        check("40 层目录全部读到", dstats.dirs == 41, dstats.dirs)
        check("深层叶子文件统计到", droot.total_files == 1, droot.total_files)

        ev = threading.Event()
        ev.set()
        try:
            di.scan_tree(src, cancel=ev)
            check("取消能生效", False, "没有抛出 ScanCancelled")
        except di.ScanCancelled:
            check("取消能生效", True)

        print("")
        if FAILS:
            print(f"共 {len(FAILS)} 项失败：{FAILS}")
            return 1
        print("全部通过")
        return 0
    finally:
        shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
