# -*- coding: utf-8 -*-
"""
硬盘目录索引器 (DirIndexer)
============================
选择一个硬盘 / 目录，把它里面的全部子目录（可选：连文件一起）
整理成一份层级清晰的索引清单，输出 .txt（可全文搜索）和 .docx（可折叠）。

设计要点：
1. 目录级输出是默认，体积小、扫得快；需要时勾选"展开到文件级"。
2. 属性（创建时间 / 修改时间 / 子文件夹数 / 文件数 / 合计大小）随扫描顺带统计，
   不需要二次遍历。
3. 全程迭代式遍历，避免深层目录触发递归上限；扫描在主线程外的独立线程里跑，
   界面不卡死，可随时取消。
"""

from __future__ import annotations

import datetime
import os
import queue
import sys
import threading
import time
import traceback
import zipfile
from xml.sax.saxutils import escape

APP_NAME = "硬盘目录索引器"
APP_VERSION = "1.0"

TXT_SUFFIX = ".txt"
DOCX_SUFFIX = ".docx"

# 目录树绘制的连接符（全角空格对齐中文宽度差异，用半角更稳妥）
CONN_LAST = "└─ "
CONN_MID = "├─ "
INDENT_LAST = "   "
INDENT_MID = "│  "


class ScanCancelled(Exception):
    """用户在扫描过程中点了取消。"""


# ---------------------------------------------------------------------------
# 基础工具
# ---------------------------------------------------------------------------

def human_size(num_bytes: int) -> str:
    """把字节数转成人看的大小。"""
    if num_bytes is None:
        return "未知"
    if num_bytes < 1024:
        return f"{num_bytes} B"
    value = float(num_bytes)
    for unit in ("KB", "MB", "GB", "TB", "PB"):
        value /= 1024.0
        if value < 1024.0:
            return f"{value:.1f} {unit}"
    return f"{value:.1f} EB"


def fmt_day(ts: float | None) -> str:
    if not ts:
        return "未知"
    try:
        return datetime.datetime.fromtimestamp(ts).strftime("%Y-%m-%d")
    except (OSError, OverflowError, ValueError):
        return "未知"


def fmt_stamp(ts: float | None) -> str:
    if not ts:
        return "未知"
    try:
        return datetime.datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M")
    except (OSError, OverflowError, ValueError):
        return "未知"


def _entry_is_dir(entry: os.DirEntry) -> bool:
    try:
        return entry.is_dir(follow_symlinks=False)
    except OSError:
        return False


def list_dir_entries(path: str) -> list[os.DirEntry]:
    """列出目录内容，文件夹在前、文件在后，各自按名称排序（忽略大小写）。"""
    dirs: list[os.DirEntry] = []
    files: list[os.DirEntry] = []
    with os.scandir(path) as it:
        for entry in it:
            (dirs if _entry_is_dir(entry) else files).append(entry)
    key = lambda e: e.name.casefold()
    dirs.sort(key=key)
    files.sort(key=key)
    dirs.extend(files)
    return dirs


def list_files_of(path: str) -> list[tuple[str, int, float | None]]:
    """返回目录下的文件列表：(名称, 字节数, 修改时间)。读不到时返回空列表。"""
    result: list[tuple[str, int, float | None]] = []
    try:
        with os.scandir(path) as it:
            for entry in it:
                if _entry_is_dir(entry):
                    continue
                try:
                    st = entry.stat(follow_symlinks=False)
                    result.append((entry.name, st.st_size, st.st_mtime))
                except OSError:
                    result.append((entry.name, 0, None))
    except OSError:
        return []
    result.sort(key=lambda item: item[0].casefold())
    return result


# ---------------------------------------------------------------------------
# 扫描：把磁盘目录读成一棵树
# ---------------------------------------------------------------------------

class DirNode:
    """一个目录节点，附带聚合统计。"""

    __slots__ = (
        "name", "path", "created", "modified",
        "dir_count", "file_count", "total_files", "total_size", "error", "children",
    )

    def __init__(self, name: str, path: str, created: float | None, modified: float | None):
        self.name = name
        self.path = path
        self.created = created
        self.modified = modified
        self.dir_count = 0        # 直接下级文件夹数
        self.file_count = 0       # 本级文件数
        self.total_files = 0      # 含所有子孙目录的文件总数
        self.total_size = 0       # 含所有子孙目录的字节总数
        self.error = ""           # 无权限 / 读取失败说明
        self.children: list[DirNode] = []


class ScanStats:
    def __init__(self):
        self.dirs = 0
        self.files = 0
        self.inaccessible = 0
        self.elapsed = 0.0


def scan_tree(root_path: str, cancel: threading.Event | None = None,
              on_progress=None) -> tuple[DirNode, ScanStats]:
    """迭代式扫描整棵目录树，返回根节点与统计结果。"""
    root_path = os.path.abspath(root_path)
    try:
        root_stat = os.stat(root_path)
        created, modified = root_stat.st_ctime, root_stat.st_mtime
    except OSError:
        created, modified = None, None

    root_name = os.path.basename(root_path.rstrip("\\/")) or root_path
    root = DirNode(root_name, root_path, created, modified)

    stats = ScanStats()
    stats.dirs = 1
    started = time.time()

    try:
        root_entries = list_dir_entries(root_path)
    except OSError as exc:
        root.error = exc.strerror or str(exc)
        root_entries = []
        stats.inaccessible += 1

    tick = 0
    stack: list[tuple[DirNode, "os._ScandirIterator"]] = [(root, iter(root_entries))]

    while stack:
        if cancel is not None and cancel.is_set():
            raise ScanCancelled()

        node, it = stack[-1]
        entry = next(it, None)

        if entry is None:
            stack.pop()
            if stack:
                parent = stack[-1][0]
                parent.total_size += node.total_size
                parent.total_files += node.total_files
            continue

        if _entry_is_dir(entry):
            stats.dirs += 1
            node.dir_count += 1
            try:
                st = entry.stat(follow_symlinks=False)
                child_created, child_modified = st.st_ctime, st.st_mtime
            except OSError:
                child_created, child_modified = None, None

            child = DirNode(entry.name, entry.path, child_created, child_modified)
            node.children.append(child)
            try:
                child_entries = list_dir_entries(child.path)
            except OSError as exc:
                child.error = exc.strerror or str(exc)
                child_entries = []
                stats.inaccessible += 1
            stack.append((child, iter(child_entries)))
        else:
            stats.files += 1
            node.file_count += 1
            node.total_files += 1
            try:
                node.total_size += entry.stat(follow_symlinks=False).st_size
            except OSError:
                pass

        tick += 1
        if on_progress is not None and tick % 400 == 0:
            on_progress(stats.dirs, stats.files, node.path)

    stats.elapsed = time.time() - started
    if on_progress is not None:
        on_progress(stats.dirs, stats.files, root_path)
    return root, stats


# ---------------------------------------------------------------------------
# 统一的遍历器：TXT 和 DOCX 共用同一份遍历逻辑
# ---------------------------------------------------------------------------

def walk_index(root: DirNode, expand_files: bool, cancel: threading.Event | None = None,
               on_step=None):
    """
    按显示顺序逐条产出：

        (kind, depth, prefix, connector, node_or_file)

    kind: "dir" / "file"；depth 从 1 开始（根目录 = 1）。
    """
    stack = [("dir", root, "", "", True, 1)]
    steps = 0

    while stack:
        if cancel is not None and cancel.is_set():
            raise ScanCancelled()

        kind, obj, prefix, conn, is_last, depth = stack.pop()
        yield kind, depth, prefix, conn, obj

        steps += 1
        if on_step is not None and steps % 600 == 0:
            on_step(steps)

        if kind != "dir":
            continue

        node: DirNode = obj
        child_prefix = "" if depth == 1 else prefix + (INDENT_LAST if is_last else INDENT_MID)

        items: list[tuple[str, object]] = [("dir", child) for child in node.children]
        if expand_files:
            for f in list_files_of(node.path):
                items.append(("file", f))

        total = len(items)
        for idx in range(total - 1, -1, -1):
            sub_kind, sub_obj = items[idx]
            stack.append((
                sub_kind, sub_obj, child_prefix,
                CONN_LAST if idx == total - 1 else CONN_MID,
                idx == total - 1, depth + 1,
            ))


# ---------------------------------------------------------------------------
# 文本格式化
# ---------------------------------------------------------------------------

def dir_title(node: DirNode) -> str:
    return node.name + "\\"


def dir_meta(node: DirNode, show_attrs: bool) -> str:
    if not show_attrs:
        if node.error:
            return f"  ⚠ 无法完全读取: {node.error}"
        return ""
    parts = [
        f"建 {fmt_day(node.created)}",
        f"改 {fmt_day(node.modified)}",
        f"子文件夹 {node.dir_count}",
        f"文件 {node.total_files}",
        human_size(node.total_size),
    ]
    text = "  ｜ " + " ｜ ".join(parts)
    if node.error:
        text += f"  ⚠ 无法完全读取: {node.error}"
    return text


def file_line(name: str, size: int, mtime: float | None) -> str:
    return f"{name}    {human_size(size)}    {fmt_stamp(mtime)}"


def header_lines(root: DirNode, stats: ScanStats, show_attrs: bool,
                 expand_files: bool, word_too: bool) -> list[str]:
    bar = "=" * 78
    return [
        bar,
        f" {APP_NAME} · 目录索引清单",
        bar,
        f"扫描根目录 : {root.path}",
        f"生成时间   : {datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
        f"扫描耗时   : {stats.elapsed:.1f} 秒",
        f"统计结果   : 文件夹 {stats.dirs} 个 ｜ 文件 {stats.files} 个 ｜ 合计 {human_size(root.total_size)}",
        f"展开到文件 : {'是' if expand_files else '否（只列到目录层）'}",
        f"目录属性   : {'已输出（创建/修改时间 · 子文件夹数 · 文件数 · 合计大小）' if show_attrs else '未输出'}",
        f"Word 版本  : {'已同时生成，可用 视图→大纲视图 折叠层级' if word_too else '未生成'}",
    ] + ([f"无权限目录 : {stats.inaccessible} 个（在清单中标注 ⚠）"] if stats.inaccessible else []) + [
        bar,
        "说明：名称后带 \"\\\" 的是文件夹；\"子文件夹\"指直接下级；"
        "\"文件\"含该目录下所有子孙目录里的文件。",
        bar,
        "",
    ]


# ---------------------------------------------------------------------------
# 输出：TXT
# ---------------------------------------------------------------------------

def render_txt(root: DirNode, out_path: str, show_attrs: bool, expand_files: bool,
               header: list[str], cancel: threading.Event | None = None,
               on_step=None) -> int:
    """写 txt 索引，返回写入条数。失败时不会留下半截文件。"""
    tmp_path = out_path + ".part"
    count = 0
    try:
        with open(tmp_path, "w", encoding="utf-8-sig", newline="\r\n") as f:
            for line in header:
                f.write(line + "\n")
            for kind, depth, prefix, conn, obj in walk_index(root, expand_files, cancel, on_step):
                if kind == "dir":
                    line = prefix + conn + dir_title(obj) + dir_meta(obj, show_attrs)
                else:
                    name, size, mtime = obj
                    line = prefix + conn + file_line(name, size, mtime)
                f.write(line + "\n")
                count += 1
        os.replace(tmp_path, out_path)
    finally:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass
    return count


# ---------------------------------------------------------------------------
# 输出：DOCX（手写最小 OOXML，样式带大纲级别，Word 里可折叠）
# ---------------------------------------------------------------------------

_W_NS = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'

_HEADING_SPECS = [
    # (styleId, 名称, outlineLvl, 字号(半磅), 是否加粗)
    ("Heading1", "heading 1", 0, 32, True),
    ("Heading2", "heading 2", 1, 28, True),
    ("Heading3", "heading 3", 2, 25, True),
    ("Heading4", "heading 4", 3, 23, True),
    ("Heading5", "heading 5", 4, 22, True),
    ("Heading6", "heading 6", 5, 21, True),
    ("Heading7", "heading 7", 6, 21, False),
    ("Heading8", "heading 8", 7, 21, False),
    ("Heading9", "heading 9", 8, 21, False),
]


def _docx_styles_xml() -> str:
    styles = [
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>',
        f"<w:styles {_W_NS}>",
        "<w:docDefaults>",
        "<w:rPrDefault><w:rPr>"
        '<w:rFonts w:ascii="Consolas" w:hAnsi="Consolas" w:eastAsia="微软雅黑" w:cs="Consolas"/>'
        '<w:sz w:val="20"/><w:szCs w:val="20"/>'
        "</w:rPr></w:rPrDefault>",
        '<w:pPrDefault><w:pPr><w:spacing w:after="0" w:line="240" w:lineRule="auto"/></w:pPr></w:pPrDefault>',
        "</w:docDefaults>",
        '<w:style w:type="paragraph" w:default="1" w:styleId="Normal">',
        '<w:name w:val="Normal"/><w:qFormat/>',
        '<w:pPr><w:spacing w:after="0" w:line="240" w:lineRule="auto"/></w:pPr>',
        '<w:rPr><w:rFonts w:ascii="Consolas" w:hAnsi="Consolas" w:eastAsia="微软雅黑"/>'
        '<w:sz w:val="20"/><w:szCs w:val="20"/></w:rPr>',
        "</w:style>",
    ]
    for style_id, name, level, size, bold in _HEADING_SPECS:
        bold_xml = "<w:b/><w:bCs/>" if bold else ""
        styles.append(
            f'<w:style w:type="paragraph" w:styleId="{style_id}">'
            f'<w:name w:val="{name}"/><w:basedOn w:val="Normal"/><w:next w:val="Normal"/><w:qFormat/>'
            f'<w:pPr><w:keepNext/><w:outlineLvl w:val="{level}"/>'
            f'<w:spacing w:before="200" w:after="40"/></w:pPr>'
            f'<w:rPr><w:rFonts w:ascii="微软雅黑" w:hAnsi="微软雅黑" w:eastAsia="微软雅黑"/>'
            f'{bold_xml}<w:sz w:val="{size}"/><w:szCs w:val="{size}"/>'
            f'<w:color w:val="1B2432"/></w:rPr>'
            "</w:style>"
        )
    styles.append("</w:styles>")
    return "\n".join(styles)


def _docx_paragraph(text: str, style_id: str | None = None, indent_twips: int | None = None,
                    size: int | None = None, color: str | None = None,
                    bold: bool = False) -> str:
    ppr = []
    if style_id:
        ppr.append(f'<w:pStyle w:val="{style_id}"/>')
    if indent_twips:
        ppr.append(f'<w:ind w:left="{indent_twips}" w:hanging="0"/>')
    rpr = []
    if bold:
        rpr.append("<w:b/>")
    if size:
        rpr.append(f'<w:sz w:val="{size}"/><w:szCs w:val="{size}"/>')
    if color:
        rpr.append(f'<w:color w:val="{color}"/>')
    ppr_xml = f"<w:pPr>{''.join(ppr)}</w:pPr>" if ppr else ""
    rpr_xml = f"<w:rPr>{''.join(rpr)}</w:rPr>" if rpr else ""
    return (f"<w:p>{ppr_xml}<w:r>{rpr_xml}"
            f'<w:t xml:space="preserve">{escape(text)}</w:t></w:r></w:p>')


def render_docx(root: DirNode, out_path: str, show_attrs: bool, expand_files: bool,
                header: list[str], cancel: threading.Event | None = None,
                on_step=None) -> int:
    """写 docx：目录做成带大纲级别的标题（Word 大纲视图可整层折叠）。"""
    body: list[str] = []
    for line in header:
        if line.strip() == "":
            continue
        body.append(_docx_paragraph(line, size=18, color="6B7686"))
    body.append(_docx_paragraph("", size=18))

    count = 0
    for kind, depth, prefix, conn, obj in walk_index(root, expand_files, cancel, on_step):
        text = prefix + conn + (dir_title(obj) + dir_meta(obj, show_attrs)
                                if kind == "dir" else file_line(*obj))
        if kind == "dir" and depth <= 9:
            body.append(_docx_paragraph(text, style_id=f"Heading{depth}"))
        else:
            indent = 220 * depth if kind == "dir" else 220 * depth
            body.append(_docx_paragraph(text, indent_twips=indent,
                                        size=18 if kind == "file" else None,
                                        color="44506A" if kind == "file" else None))
        count += 1

    sect = ('<w:sectPr><w:pgSz w:w="11906" w:h="16838"/>'
            '<w:pgMar w:top="1134" w:right="1134" w:bottom="1134" w:left="1134" '
            'w:header="851" w:footer="992" w:gutter="0"/></w:sectPr>')
    document_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        f"<w:document {_W_NS}><w:body>" + "".join(body) + sect + "</w:body></w:document>"
    )

    content_types = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/word/document.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
        '<Override PartName="/word/styles.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.styles+xml"/>'
        "</Types>"
    )
    root_rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" '
        'Target="word/document.xml"/></Relationships>'
    )
    doc_rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" '
        'Target="styles.xml"/></Relationships>'
    )

    tmp_path = out_path + ".part"
    try:
        with zipfile.ZipFile(tmp_path, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("[Content_Types].xml", content_types)
            zf.writestr("_rels/.rels", root_rels)
            zf.writestr("word/document.xml", document_xml)
            zf.writestr("word/_rels/document.xml.rels", doc_rels)
            zf.writestr("word/styles.xml", _docx_styles_xml())
        os.replace(tmp_path, out_path)
    finally:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass
    return count


# ---------------------------------------------------------------------------
# 界面
# ---------------------------------------------------------------------------

class IndexerApp:
    def __init__(self, master):
        import tkinter as tk
        from tkinter import ttk

        self.tk = tk
        self.ttk = ttk
        self.root = master
        self.root.title(f"{APP_NAME} v{APP_VERSION}")
        self.root.geometry("900x750")
        self.root.minsize(820, 700)

        self.q: queue.Queue = queue.Queue()
        self.cancel_event = threading.Event()
        self.worker: threading.Thread | None = None
        self.last_out_dir = ""

        default_home = os.path.expanduser("~")
        desktop = os.path.join(default_home, "Desktop")
        out_default = desktop if os.path.isdir(desktop) else default_home

        self.scan_var = tk.StringVar()
        self.out_var = tk.StringVar(value=out_default)
        self.name_var = tk.StringVar(
            value="目录索引_" + datetime.datetime.now().strftime("%Y%m%d"))
        self.status_var = tk.StringVar(value="选择一个目录，然后点“开始扫描”。")

        self.attrs_var = tk.BooleanVar(value=True)
        self.files_var = tk.BooleanVar(value=False)
        self.word_var = tk.BooleanVar(value=True)

        self._build_ui()
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        self._poll_queue()

    # -- 布局 -------------------------------------------------------------
    def _build_ui(self):
        tk, ttk = self.tk, self.ttk
        try:
            style = ttk.Style(self.root)
            if "vista" in style.theme_names():
                style.theme_use("vista")
        except Exception:
            pass

        outer = ttk.Frame(self.root, padding=(16, 14, 16, 12))
        outer.pack(fill="both", expand=True)

        title = ttk.Label(outer, text=APP_NAME, font=("微软雅黑", 16, "bold"))
        title.pack(anchor="w")
        subtitle = ttk.Label(
            outer,
            text="把自己硬盘 / 移动硬盘的目录结构导成一份清单，不插盘也能先知道里面有什么。",
            foreground="#5B6674")
        subtitle.pack(anchor="w", pady=(2, 12))

        # 1 路径
        box1 = ttk.LabelFrame(outer, text="1  选择目录", padding=(12, 8, 12, 12))
        box1.pack(fill="x")
        box1.columnconfigure(1, weight=1)

        ttk.Label(box1, text="要扫描的目录").grid(row=0, column=0, sticky="w", pady=5)
        ttk.Entry(box1, textvariable=self.scan_var).grid(
            row=0, column=1, sticky="ew", padx=(8, 8), pady=5)
        ttk.Button(box1, text="浏览…", width=9, command=self._pick_scan).grid(
            row=0, column=2, pady=5)

        ttk.Label(box1, text="输出到").grid(row=1, column=0, sticky="w", pady=5)
        ttk.Entry(box1, textvariable=self.out_var).grid(
            row=1, column=1, sticky="ew", padx=(8, 8), pady=5)
        ttk.Button(box1, text="浏览…", width=9, command=self._pick_out).grid(
            row=1, column=2, pady=5)

        ttk.Label(box1, text="文件名叫").grid(row=2, column=0, sticky="w", pady=5)
        name_row = ttk.Frame(box1)
        name_row.grid(row=2, column=1, sticky="ew", padx=(8, 8), pady=5)
        ttk.Entry(name_row, textvariable=self.name_var, width=28).pack(side="left")
        ttk.Label(name_row, text="  .txt / .docx 会自动补上",
                  foreground="#5B6674").pack(side="left")

        # 2 选项
        box2 = ttk.LabelFrame(outer, text="2  选项", padding=(12, 8, 12, 10))
        box2.pack(fill="x", pady=(12, 0))
        ttk.Checkbutton(
            box2, variable=self.attrs_var,
            text="输出目录属性（创建时间 · 修改时间 · 子文件夹数 · 文件数 · 合计大小）"
        ).pack(anchor="w", pady=3)
        ttk.Checkbutton(
            box2, variable=self.files_var,
            text="展开到文件级（把每个文件都列出来，清单会明显变大，但能搜到具体文件名）"
        ).pack(anchor="w", pady=3)
        ttk.Checkbutton(
            box2, variable=self.word_var,
            text="同时生成 Word 折叠版（.docx，用“视图 → 大纲视图”可以整层收起/展开）"
        ).pack(anchor="w", pady=3)

        # 3 执行
        box3 = ttk.LabelFrame(outer, text="3  开始", padding=(12, 8, 12, 10))
        box3.pack(fill="both", expand=True, pady=(12, 0))

        btn_row = ttk.Frame(box3)
        btn_row.pack(fill="x")
        self.start_btn = ttk.Button(btn_row, text="开始扫描", command=self._start)
        self.start_btn.pack(side="left")
        self.cancel_btn = ttk.Button(btn_row, text="取消", command=self._cancel, state="disabled")
        self.cancel_btn.pack(side="left", padx=(8, 0))
        self.open_btn = ttk.Button(btn_row, text="打开输出目录", command=self._open_out,
                                   state="disabled")
        self.open_btn.pack(side="left", padx=(8, 0))

        self.progress = ttk.Progressbar(box3, mode="determinate", maximum=100)
        self.progress.pack(fill="x", pady=(10, 4))
        ttk.Label(box3, textvariable=self.status_var, foreground="#334155",
                  wraplength=820, justify="left").pack(anchor="w")

        log_frame = ttk.Frame(box3)
        log_frame.pack(fill="both", expand=True, pady=(8, 0))
        self.log_text = tk.Text(log_frame, height=6, wrap="word", relief="solid",
                                borderwidth=1, font=("Consolas", 9), fg="#25303F")
        scroll = ttk.Scrollbar(log_frame, orient="vertical", command=self.log_text.yview)
        self.log_text.configure(yscrollcommand=scroll.set)
        self.log_text.pack(side="left", fill="both", expand=True)
        scroll.pack(side="right", fill="y")

    # -- 交互 -------------------------------------------------------------
    def _pick_scan(self):
        from tkinter import filedialog
        path = filedialog.askdirectory(title="选择要扫描的硬盘或目录", mustexist=True)
        if path:
            self.scan_var.set(os.path.normpath(path))
            if not self.name_var.get().strip():
                self.name_var.set("目录索引_" + datetime.datetime.now().strftime("%Y%m%d"))

    def _pick_out(self):
        from tkinter import filedialog
        path = filedialog.askdirectory(title="选择输出目录", mustexist=True)
        if path:
            self.out_var.set(os.path.normpath(path))

    def _open_out(self):
        target = self.last_out_dir or self.out_var.get().strip()
        if target and os.path.isdir(target):
            try:
                os.startfile(target)  # noqa: S606
            except OSError as exc:
                self._append_log(f"打开目录失败：{exc}")

    def _append_log(self, text: str):
        self.log_text.configure(state="normal")
        self.log_text.insert("end", text + "\n")
        self.log_text.see("end")
        self.log_text.configure(state="disabled")

    def _set_running(self, running: bool):
        self.start_btn.configure(state="disabled" if running else "normal")
        self.cancel_btn.configure(state="normal" if running else "disabled")

    # -- 启动 / 取消 ------------------------------------------------------
    def _start(self):
        from tkinter import messagebox
        if self.worker is not None and self.worker.is_alive():
            return

        scan_dir = self.scan_var.get().strip().strip('"')
        out_dir = self.out_var.get().strip().strip('"')
        raw_name = self.name_var.get().strip()

        if not scan_dir:
            messagebox.showwarning(APP_NAME, "先选择要扫描的目录。")
            return
        if not os.path.isdir(scan_dir):
            messagebox.showerror(APP_NAME, f"这个目录不存在：\n{scan_dir}")
            return
        if not out_dir:
            messagebox.showwarning(APP_NAME, "先选择输出目录。")
            return
        if not os.path.isdir(out_dir):
            try:
                os.makedirs(out_dir, exist_ok=True)
            except OSError as exc:
                messagebox.showerror(APP_NAME, f"输出目录创建失败：\n{exc}")
                return

        safe = self._safe_name(raw_name)
        if not safe:
            messagebox.showwarning(APP_NAME, "文件名不能为空，也不能全是非法字符。")
            return

        txt_path = os.path.join(out_dir, safe + TXT_SUFFIX)
        docx_path = os.path.join(out_dir, safe + DOCX_SUFFIX)
        targets = [txt_path] + ([docx_path] if self.word_var.get() else [])
        exists = [os.path.basename(p) for p in targets if os.path.exists(p)]
        if exists:
            if not messagebox.askyesno(APP_NAME, "这些文件已经存在，要覆盖吗？\n" + "\n".join(exists)):
                return

        if os.path.abspath(out_dir).lower().startswith(os.path.abspath(scan_dir).lower()):
            self._append_log("提示：输出目录在扫描范围内，生成的清单文件也会被扫进索引。")

        self.cancel_event.clear()
        self.progress.configure(value=0)
        self.status_var.set("开始扫描…")
        self._append_log("=" * 60)
        self._append_log(f"扫描目录：{scan_dir}")
        self._append_log(f"输出目录：{out_dir}")
        self._set_running(True)
        self.open_btn.configure(state="disabled")

        opts = {
            "scan_dir": scan_dir,
            "out_dir": out_dir,
            "txt": txt_path,
            "docx": docx_path if self.word_var.get() else None,
            "name": safe,
            "attrs": self.attrs_var.get(),
            "files": self.files_var.get(),
            "word": self.word_var.get(),
        }
        self.worker = threading.Thread(target=self._run_job, args=(opts,), daemon=True)
        self.worker.start()

    def _safe_name(self, raw: str) -> str:
        for ch in '<>:"/\\|?*':
            raw = raw.replace(ch, "_")
        raw = raw.strip().strip(".")
        for suffix in (TXT_SUFFIX, DOCX_SUFFIX):
            if raw.lower().endswith(suffix):
                raw = raw[: -len(suffix)]
        return raw[:120]

    def _cancel(self):
        self.cancel_event.set()
        self.status_var.set("正在停止…（遇到正忙的目录可能会慢几秒）")

    # -- 后台任务 ---------------------------------------------------------
    def _run_job(self, opts: dict):
        try:
            self.q.put(("stage", "读取目录结构…"))
            root, stats = scan_tree(
                opts["scan_dir"], self.cancel_event,
                on_progress=lambda d, f, p: self.q.put(("progress", d, f, p)))
            self.q.put(("stage", f"目录读完：{stats.dirs} 个文件夹 / {stats.files} 个文件，"
                                 "开始写清单…"))

            header = header_lines(root, stats, opts["attrs"], opts["files"], opts["word"])

            self.q.put(("stage", "正在生成 TXT…"))
            txt_count = render_txt(root, opts["txt"], opts["attrs"], opts["files"],
                                   header, self.cancel_event,
                                   on_step=lambda n: self.q.put(("write", n, "TXT")))

            docx_path = None
            if opts["docx"]:
                self.q.put(("stage", "正在生成 Word 折叠版（条目多时会慢一些）…"))
                render_docx(root, opts["docx"], opts["attrs"], opts["files"],
                            header, self.cancel_event,
                            on_step=lambda n: self.q.put(("write", n, "Word")))
                docx_path = opts["docx"]

            self.q.put(("done", {
                "txt": opts["txt"], "docx": docx_path, "stats": stats,
                "count": txt_count, "out_dir": opts["out_dir"],
                "files": opts["files"], "size": root.total_size,
            }))
        except ScanCancelled:
            self.q.put(("cancelled",))
        except Exception:
            self.q.put(("error", traceback.format_exc()))

    # -- 队列轮询 ---------------------------------------------------------
    def _poll_queue(self):
        from tkinter import messagebox
        try:
            while True:
                msg = self.q.get_nowait()
                tag = msg[0]

                if tag == "progress":
                    _, dirs, files, path = msg
                    self.status_var.set(f"已扫描：文件夹 {dirs} 个 ｜ 文件 {files} 个\n"
                                        f"当前位置：{self._short(path)}")
                elif tag == "stage":
                    self.status_var.set(msg[1])
                    self._append_log(msg[1])
                elif tag == "write":
                    _, n, kind = msg
                    self.status_var.set(f"正在写 {kind}… 已写入 {n} 条")
                elif tag == "done":
                    info = msg[1]
                    self._set_running(False)
                    self.open_btn.configure(state="normal")
                    self.last_out_dir = info["out_dir"]
                    self.progress.configure(value=100)
                    st = info["stats"]
                    self.status_var.set(
                        f"完成：{st.dirs} 个文件夹 ｜ {st.files} 个文件 ｜ "
                        f"{human_size(_root_size(info))} ｜ 耗时 {st.elapsed:.1f} 秒")
                    self._append_log("")
                    self._append_log(f"✓ TXT 已生成：{info['txt']}")
                    if info["docx"]:
                        self._append_log(f"✓ Word 已生成：{info['docx']}")
                    self._append_log(
                        "提醒：TXT 扔进任意笔记/搜索工具就能全文检索；"
                        "Word 打开后切到“大纲视图”可整层折叠。")
                    if not info["files"]:
                        self._append_log("（本次只列到目录层；想搜具体文件名，再勾一次“展开到文件级”重扫。）")
                elif tag == "cancelled":
                    self._set_running(False)
                    self.status_var.set("已取消，没有生成文件。")
                    self._append_log("已取消。")
                elif tag == "error":
                    self._set_running(False)
                    self.status_var.set("出错了，详情见下方日志。")
                    self._append_log("!! 出错：")
                    self._append_log(msg[1])
                    messagebox.showerror(APP_NAME, "扫描出错，详情见日志窗口。")
        except queue.Empty:
            pass
        self.root.after(120, self._poll_queue)

    @staticmethod
    def _short(path: str, limit: int = 78) -> str:
        return path if len(path) <= limit else "…" + path[-(limit - 1):]

    def _on_close(self):
        self.cancel_event.set()
        self.root.after(50, self.root.destroy)


def _root_size(info: dict) -> int:
    return info.get("size", 0) or 0


# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------

def main():
    import tkinter as tk
    try:
        from ctypes import windll
        windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        pass
    root = tk.Tk()
    IndexerApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()
