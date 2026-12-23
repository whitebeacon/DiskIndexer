"""清单编辑、目录浏览、下载前查重和目录查重窗口。"""

from __future__ import annotations

import os
import queue
import re
import sqlite3
import threading
import time
from collections import Counter
from contextlib import closing

from comparison import (
    _disk_rule, collect_all_dir_items, collect_all_dir_trees, find_duplicate_groups,
    find_same_folders, search_titles,
)
from library import (
    APP_NAME, DEFAULT_STOPWORDS, SIMILARITY_LEVELS, TREE_PAGE, IndexDB, ScanCancelled,
    _CLOUD_TYPES, fmt_stamp, format_custom_outline, human_size, parse_custom_text,
    read_text_auto, volume_info,
)
from widgets import (
    _BLUE, _FONT, _LINE, _MUTED, _CellTip, _Tooltip, _ellipsize, _error_note,
    _library_label, _table,
)


def _where(row):
    name = row["disk_name"]
    if row["kind"] == "cloud":
        return name if "网盘" in name else name + "（网盘）"
    if row["lib_idx"]:
        return name + "（附加）"
    return name if row["online"] else name + "（离线）"


class CustomListDialog:
    """在同一份 Tab 大纲上编辑、预览和导出，只在点保存时写入索引库。"""

    PREVIEW_LIMIT = 500

    def __init__(self, app, existing, outline):
        tk, ttk = app.tk, app.ttk
        self.app = app
        self.existing = existing
        self.timer = None
        self.top = top = tk.Toplevel(app.root)
        top.title("编辑清单 · " + existing["name"] if existing else "添加网盘 / 自定义清单")
        app._dialog_geometry(top, 1060, 720)
        top.minsize(780, 420)
        top.transient(app.root)
        top.grab_set()
        frame = ttk.Frame(top, padding=(16, 14))
        frame.pack(fill="both", expand=True)

        info = ttk.Frame(frame)
        info.pack(fill="x", pady=(0, 12))
        disk = existing or {}
        self.name = tk.StringVar(value=disk.get("name", ""))
        self.total = tk.StringVar(value=disk.get("custom_total_space") or "")
        self.free = tk.StringVar(value=disk.get("custom_free_space") or "")
        fields = (("名称", self.name), ("总空间（选填）", self.total), ("剩余空间（选填）", self.free))
        for i, (label, var) in enumerate(fields):
            ttk.Label(info, text=label).grid(row=0, column=2 * i, padx=(12 if i else 0, 5))
            entry = ttk.Entry(info, textvariable=var, width=7)
            entry.grid(row=0, column=2 * i + 1, sticky="ew")
            info.columnconfigure(2 * i + 1, weight=3 if i == 0 else 1)
            if i == 0:
                name_entry = entry

        ctrl = ttk.Frame(frame)
        ctrl.pack(side="bottom", fill="x", pady=(12, 0))
        for label, action in (("追加 TXT…", self.import_txt),
                              ("替换内容…", lambda: self.import_txt(replace=True)),
                              ("导出可编辑 TXT…", self.export_txt)):
            ttk.Button(ctrl, text=label, command=action).pack(
                side="left", padx=(0, 6))
        ttk.Button(ctrl, text="保存", command=self.save, style="Primary.TButton",
                   width=9).pack(side="right")
        ttk.Button(ctrl, text="取消", command=self.close, width=8).pack(side="right", padx=(0, 6))

        pane = ttk.Panedwindow(frame, orient="horizontal")
        pane.pack(fill="both", expand=True)
        left, right = ttk.Frame(pane, padding=(0, 0, 5, 0)), ttk.Frame(pane, padding=(5, 0, 0, 0))
        pane.add(left, weight=3)
        pane.add(right, weight=2)
        self.status = tk.StringVar()
        for panel, label in ((left, "清单内容"), (right, "目录预览")):
            # 长目录名只扩展横向滚动范围，不挤占另一侧的编辑区。
            panel.grid_propagate(False)
            heading = ttk.Frame(panel)
            heading.grid(row=0, column=0, columnspan=2, sticky="ew", pady=(0, 5))
            ttk.Label(heading, text=label, font=("微软雅黑", 10, "bold")).pack(side="left")
            if panel is right:
                ttk.Label(heading, textvariable=self.status, foreground="#21567C").pack(side="right")
            panel.rowconfigure(1, weight=1)
            panel.columnconfigure(0, weight=1)
        self.body = body = tk.Text(left, wrap="none", width=1, height=1, undo=True,
                                    font=("微软雅黑", 10), padx=8, pady=6, spacing3=1,
                                    tabs=("0.7c",), relief="flat", borderwidth=0,
                                    highlightthickness=1, highlightbackground=_LINE, highlightcolor=_BLUE)
        self.tree = tree = ttk.Treeview(right, show="tree", height=1, selectmode="browse",
                                        style="Outline.Treeview")
        tree.column("#0", width=1)
        tree.tag_configure("branch", foreground="#175782")
        for panel, widget in ((left, body), (right, tree)):
            ys = ttk.Scrollbar(panel, orient="vertical", command=widget.yview)
            xs = ttk.Scrollbar(panel, orient="horizontal", command=widget.xview)
            widget.configure(yscrollcommand=ys.set, xscrollcommand=xs.set)
            widget.grid(row=1, column=0, sticky="nsew")
            ys.grid(row=1, column=1, sticky="ns")
            xs.grid(row=2, column=0, sticky="ew")
        ttk.Label(frame, text="Enter 同级换行　Tab 缩进　Shift+Tab 退一级　支持多行一起调整",
                  foreground="#47596B").pack(fill="x", pady=(7, 0))

        body.insert("1.0", outline)
        body.edit_reset()
        body.edit_modified(False)
        body.bind("<<Modified>>", self.changed)
        body.bind("<Tab>", lambda e: self.indent(False))
        body.bind("<Shift-Tab>", lambda e: self.indent(True))
        body.bind("<Return>", self.newline)
        top.bind("<Control-s>", lambda e: self.save())
        top.bind("<Escape>", lambda e: self.discard())
        top.protocol("WM_DELETE_WINDOW", self.discard)
        self.original = self._values()
        self.preview()
        (body if existing else name_entry).focus_set()

    def _values(self):
        return self.name.get(), self.total.get(), self.free.get(), self.body.get("1.0", "end-1c")

    def discard(self):
        from tkinter import messagebox
        if self._values() == self.original or messagebox.askyesno(
                "放弃修改", "清单尚未保存。要放弃本次修改吗？", parent=self.top, default="no"):
            self.close()

    def close(self):
        if self.timer is not None:
            self.top.after_cancel(self.timer)
        self.top.destroy()

    def indent(self, outdent):
        """移动光标所在行或整组选中行，不在目录名中间插入 Tab。"""
        body = self.body
        selected = body.tag_ranges("sel")
        first = body.index("sel.first linestart" if selected else "insert linestart")
        last = body.index("sel.last" if selected else "insert")
        if selected and last.endswith(".0"):
            last = body.index(last + "-1c")
        last = body.index(last + " lineend")
        lines = body.get(first, last).split("\n")
        if outdent:
            shifted = [re.sub(r"^(?:\t| {1,4})", "", line) for line in lines]
        else:
            shifted = ["\t" + line for line in lines]
        cursor = body.index("insert")
        body.edit_separator()
        body.replace(first, last, "\n".join(shifted))
        body.edit_separator()
        if selected:
            body.tag_add("sel", first, last.split(".")[0] + ".end")
        else:
            delta = len(shifted[0]) - len(lines[0])
            col = max(0, int(cursor.split(".")[1]) + delta)
            body.mark_set("insert", first.split(".")[0] + "." + str(col))
        body.see("insert")
        return "break"

    def newline(self, event):
        body = self.body
        if body.tag_ranges("sel"):
            body.delete("sel.first", "sel.last")
        prefix = re.match(r"[ \t]*", body.get("insert linestart", "insert")).group()
        body.insert("insert", "\n" + prefix)
        body.see("insert")
        return "break"

    def changed(self, _event):
        if self.body.edit_modified():
            self.body.edit_modified(False)
            if self.timer is not None:
                self.top.after_cancel(self.timer)
            self.timer = self.top.after(250, self.preview)

    def preview(self):
        self.timer = None
        tree = self.tree
        scroll = tree.yview()[0]
        tree.delete(*tree.get_children())
        try:
            nodes = parse_custom_text(self.body.get("1.0", "end-1c"))
        except ValueError:
            self.status.set("无法解析报表")
            return
        shown = nodes[:self.PREVIEW_LIMIT]
        text = f"{len(nodes):,} 个目录"
        if len(shown) < len(nodes):
            text += f" · 预览前 {len(shown)} 个"
        self.status.set(text)
        parents = {n["parent"] for n in shown}
        font = self.app._tree_fonts()[0]
        width = 100
        for n in shown:
            tree.insert(str(n["parent"] or ""), "end", iid=str(n["id"]), text=n["name"],
                        open=True, tags=("branch",) if n["id"] in parents else ())
            width = max(width, font.measure(n["name"]) + 50 + 24 * n["rel"].count("\\"))
        tree.column("#0", width=width, minwidth=width)
        tree.yview_moveto(scroll)

    def import_txt(self, replace=False):
        from tkinter import filedialog, messagebox
        path = filedialog.askopenfilename(
            parent=self.top, title="从 TXT 替换清单" if replace else "追加 TXT 到清单末尾",
            filetypes=[("文本清单", "*.txt"), ("所有文件", "*.*")])
        if not path:
            return
        try:
            nodes = parse_custom_text(read_text_auto(path))
            if not nodes:
                raise ValueError("文件里没有可导入的目录。")
            content = format_custom_outline(nodes)
        except (OSError, ValueError) as exc:
            messagebox.showerror(APP_NAME, str(exc), parent=self.top)
            return
        body = self.body
        current = body.get("1.0", "end-1c")
        if current.strip():
            if not replace:
                content = current.rstrip() + "\n" + content
            elif not messagebox.askyesno(
                    "替换清单内容", f"用「{os.path.basename(path)}」中的 {len(nodes):,} 个目录替换当前内容？\n"
                    "确认后仍可撤销，点击「保存」才会更新索引库。", parent=self.top, default="no"):
                return
        body.edit_separator()
        body.replace("1.0", "end-1c", content)
        body.edit_separator()
        body.mark_set("insert", "end-1c")
        body.see("insert")
        body.focus_set()

    def export_txt(self):
        from tkinter import filedialog, messagebox
        safe = re.sub(r'[\\/:*?"<>|]', "", self.name.get()).strip() or "目录清单"
        try:
            nodes = parse_custom_text(self.body.get("1.0", "end-1c"))
            if not nodes:
                raise ValueError("请先输入要导出的目录。")
            path = filedialog.asksaveasfilename(
                parent=self.top, title="导出可编辑 TXT（Tab 缩进）", initialfile=safe + "_可编辑.txt",
                defaultextension=".txt", filetypes=[("文本清单", "*.txt")])
            if path:
                with open(path, "w", encoding="utf-8-sig", newline="\r\n") as f:
                    f.write(format_custom_outline(nodes) + "\n")
        except (OSError, ValueError) as exc:
            messagebox.showerror(APP_NAME, str(exc), parent=self.top)

    def save(self):
        from tkinter import messagebox
        name = self.name.get().strip()
        disk = self.existing
        if not name:
            messagebox.showwarning(APP_NAME, "请填写清单名称。", parent=self.top)
            return
        if any(r["name"] == name and (not disk or r["id"] != disk["id"])
               for r in self.app.disk_rows.values()):
            messagebox.showwarning(APP_NAME, "名称已被使用，请输入其他名称。", parent=self.top)
            return
        text = self.body.get("1.0", "end-1c")
        try:
            count = len(parse_custom_text(text))
            before = disk["total_nodes"] - 1 if disk else 0
            if count < before or count == 0:
                note = f"目录数将从 {before:,} 减少到 {count:,} 个。" if before else "清单是空的。"
                if not messagebox.askyesno("保存清单", note + "确认保存吗？", parent=self.top, default="no"):
                    return
            args = (name, self.total.get().strip(), self.free.get().strip(), text)
            if disk:
                did = disk["id"]
                self.app.db.update_custom_disk(did, *args)
            else:
                did, _ = self.app.db.add_custom_disk(*args)
        except (ValueError, sqlite3.Error) as exc:
            messagebox.showerror(APP_NAME, f"保存失败：{exc}", parent=self.top)
            return
        self.close()
        self.app.refresh_disks()
        self.app.disk_tree.selection_set(str(did))
        self.app.disk_tree.see(str(did))
        self.app.scope_box.set(self.app.primary_labels[did])
        self.app._invalidate_results()
        self.app._show_view("manage")
        self.app.status_var.set(f"已保存「{name}」：{count:,} 个目录。")


class LibraryBrowser:
    """只读目录树。只保留展开过且仍可见的分支，不访问原硬盘。"""

    def __init__(self, app, preferred):
        tk, ttk = app.tk, app.ttk
        self.app = app
        self.top = tk.Toplevel(app.root)
        self.top.title("浏览目录 · 硬盘索引库")
        app._dialog_geometry(self.top, 1100, 720)
        self.top.transient(app.root)
        self.top.protocol("WM_DELETE_WINDOW", self.close)
        self.top.bind("<Escape>", lambda e: self.close())
        frame = ttk.Frame(self.top, padding=18)
        frame.pack(fill="both", expand=True)
        bar = ttk.Frame(frame)
        bar.pack(fill="x", pady=(0, 8))
        ttk.Label(bar, text="索引源").pack(side="left")
        self.choice = ttk.Combobox(bar, state="readonly")
        self.choice.pack(side="left", fill="x", expand=True, padx=(8, 12))
        self.choice.bind("<<ComboboxSelected>>", lambda e: self.load_root())
        ttk.Button(bar, text="全部折叠", command=self.collapse).pack(side="left")
        ttk.Button(bar, text="复制路径", style="Primary.TButton", command=self.copy_path).pack(side="left", padx=(6, 0))
        self.info = tk.StringVar()
        ttk.Label(frame, textvariable=self.info, foreground="#365874").pack(
            fill="x", pady=(0, 8))
        self.path = tk.StringVar()
        ttk.Entry(frame, state="readonly", textvariable=self.path).pack(
            side="bottom", fill="x", pady=(8, 0))
        table = ttk.Frame(frame)
        table.pack(fill="both", expand=True)
        tree = self.tree = ttk.Treeview(table, columns=("kind", "size", "count", "time"),
                                        selectmode="browse")
        for col, label, width, anchor in (
                ("#0", "名称", 485, "w"), ("kind", "类型", 105, "center"),
                ("size", "大小", 130, "e"), ("count", "文件数", 110, "e"),
                ("time", "修改时间", 195, "center")):
            tree.heading(col, text=label, anchor=anchor)
            tree.column(col, width=width, anchor=anchor, stretch=col == "#0",
                        minwidth=280 if col == "#0" else width)
        _table(table, tree)
        tree.tag_configure("root", background="#E3EDF8", foreground="#153855",
                           font=(_FONT, -16, "bold"))
        tree.tag_configure("folder", foreground="#185782")
        tree.tag_configure("more", foreground="#175EA4", background="#EDF5FA")
        tree.bind("<Control-c>", lambda e: self.copy_path())
        tree.bind("<<TreeviewOpen>>", self.expand)
        tree.bind("<<TreeviewClose>>", self.release)
        tree.bind("<<TreeviewSelect>>", self.show_path)
        tree.bind("<Double-1>", self.more)
        tree.bind("<Return>", self.more)
        self.tip = _CellTip(tree)
        self.reload(preferred)

    def reload(self, preferred=None):
        if preferred is None:
            preferred = self.selected
        self.entries = [(src, disk) for src in self.app._sources()
                        for disk in src["disks"].values()]
        self.choice.set("")
        self.choice.configure(values=[f"{_library_label(src['name'])} / {d['name']}" for src, d in self.entries])
        if self.entries:
            idx = next((i for i, (src, d) in enumerate(self.entries)
                        if (src["db"].path, d["id"]) == preferred), 0)
            self.choice.current(idx)
        self.load_root()

    def load_root(self):
        self.tree.delete(*self.tree.get_children())
        self.path.set("")
        self.selected = None
        if not self.entries:
            self.info.set("库里还没有索引源。请先添加硬盘、目录或网盘清单。")
            return
        src, disk = self.entries[self.choice.current()]
        self.db = src["db"]
        self.did = disk["id"]
        self.selected = self.db.path, self.did
        self.cloud = disk["source_type"] in _CLOUD_TYPES or disk["kind"] == "custom"
        self.base = (disk["name"] if self.cloud else
                     disk.get("resolved_root") or disk.get("root") or disk["name"])
        state = "只读附加库" if not src["primary"] else disk["state"]
        self.info.set(f"{state}　·　上次更新 {fmt_stamp(disk['updated_ts'])}　·　"
                      f"{disk['total_nodes']:,} 个条目　·　展开文件夹查看下一级")
        try:
            roots = self.db.child_page(self.did, 0)
        except sqlite3.Error as exc:
            self.info.set(f"读取索引失败：{exc}")
            return
        if not roots:
            self.info.set("这个索引源还没有目录记录。")
            return
        row = roots[0]
        root = self.insert("", row, self.base)
        self.tree.selection_set(root)
        self.tree.focus(root)
        if row["has_children"]:
            self.tree.item(root, open=True)
            self.load_children(root)

    def insert(self, parent, row, title=None):
        folder = bool(row["is_dir"])
        size = row["dir_total_size"] if folder else row["size"]
        count = row["dir_file_count"]
        iid = str(row["id"])
        self.tree.insert(parent, "end", iid=iid, text=title or row["name"],
                         image=self.app.icons["folder" if folder else "file"],
                         values=("文件夹" if folder else "文件", human_size(size),
                                 f"{count:,}" if count is not None else "-",
                                 "-" if self.cloud else fmt_stamp(row["mtime"])),
                         tags=("root" if not parent else "folder" if folder else "file",))
        if row["has_children"]:
            self.tree.insert(iid, "end", iid="pending" + iid)
        return iid

    def load_children(self, parent, after=0):
        marker = ("more" if after else "pending") + parent
        try:
            rows = self.db.child_page(self.did, int(parent), after)
        except sqlite3.Error as exc:
            self.info.set(f"读取目录失败：{exc}")
            return
        self.tree.delete(marker)
        for row in rows[:TREE_PAGE]:
            self.insert(parent, row)
        if len(rows) > TREE_PAGE:
            self.tree.insert(parent, "end", iid="more" + parent,
                             text=f"双击加载更多（每次 {TREE_PAGE} 项）", tags=("more",))
        if after and rows:
            first = str(rows[0]["id"])
            self.tree.focus(first)
            self.tree.selection_set(first)
            self.tree.see(first)

    def expand(self, _event=None):
        iid = self.tree.focus()
        if self.tree.exists("pending" + iid):
            self.load_children(iid)

    def release(self, _event=None):
        iid = self.tree.focus()
        if iid and self.tree.get_children(iid):
            self.tree.delete(*self.tree.get_children(iid))
            self.tree.insert(iid, "end", iid="pending" + iid)

    def collapse(self):
        for root in self.tree.get_children():
            self.tree.selection_set(root)
            self.tree.focus(root)
            self.tree.item(root, open=False)
            self.release()

    def more(self, event):
        iid = (self.tree.identify_row(event.y) if event.type == self.app.tk.EventType.ButtonPress
               else self.tree.focus())
        if iid.startswith("more"):
            self.load_children(self.tree.parent(iid), int(self.tree.prev(iid)))
            return "break"

    def show_path(self, _event=None):
        sel = self.tree.selection()
        if not sel or not sel[0].isdigit():
            self.path.set("")
            return
        parts = []
        iid = sel[0]
        while self.tree.parent(iid):
            parts.append(self.tree.item(iid, "text"))
            iid = self.tree.parent(iid)
        components = [self.base, *reversed(parts)]
        self.path.set("\\".join(components) if self.cloud else os.path.join(*components))

    def copy_path(self):
        if self.path.get():
            self.top.clipboard_clear()
            self.top.clipboard_append(self.path.get())
            self.info.set("已复制完整路径。")

    def close(self):
        self.app.browser = None
        self.tip._hide()
        self.top.destroy()


class TitleSearchDialog:
    """下载前查重：贴一段资源标题，自动挑关键词去搜，按「资源」汇总可能已经有的。

    在已收录的目录中查找资源，不访问分享链接。
    """

    def __init__(self, app):
        self.app = app
        tk, ttk = app.tk, app.ttk
        self.tk, self.ttk = tk, ttk
        self.top = tk.Toplevel(app.root)
        self.top.title("下载前查重 · 硬盘与网盘清单")
        app._dialog_geometry(self.top, 1220, 815)
        self.top.minsize(860, 560)
        self.top.transient(app.root)
        self.q: queue.Queue = queue.Queue()
        self.rows: dict[str, dict] = {}
        self.busy = False
        self.cancel = threading.Event()
        self.status = tk.StringVar(
            value="仅搜索已收录的目录和文件名，不访问分享链接。")
        self._build()
        self._poll()

    def _build(self):
        tk, ttk = self.tk, self.ttk
        outer = ttk.Frame(self.top, padding=(18, 16))
        outer.pack(fill="both", expand=True)
        head = ttk.Frame(outer)
        head.pack(fill="x", pady=(0, 6))
        ttk.Label(head, text="资源标题", style="Title.TLabel").pack(side="left")
        ttk.Label(head, text="每行一个标题，可带分享链接。多个关键词用空格分隔。",
                  style="Note.TLabel").pack(side="left", padx=14)
        box = ttk.Frame(outer)
        box.pack(fill="x", pady=(4, 6))
        self.text = tk.Text(box, height=4, wrap="word", undo=True, font=(_FONT, -16),
                            padx=9, pady=7, spacing3=2, relief="flat", borderwidth=0,
                            highlightthickness=1, highlightbackground=_LINE, highlightcolor=_BLUE)
        sb = ttk.Scrollbar(box, orient="vertical", command=self.text.yview)
        self.text.configure(yscrollcommand=sb.set)
        sb.pack(side="right", fill="y")
        self.text.pack(side="left", fill="x", expand=True)

        row = ttk.Frame(outer)
        row.pack(fill="x")
        self.paste_btn = ttk.Button(row, text="粘贴标题", command=self._paste)
        self.paste_btn.pack(side="left")
        self.clear_btn = ttk.Button(row, text="清空", command=self._clear)
        self.clear_btn.pack(side="left", padx=(8, 0))
        self.text.bind("<Control-Return>", self._shortcut)
        self.text.focus_set()
        self.find_btn = ttk.Button(row, text="开始查找", style="Primary.TButton", command=self.run)
        self.find_btn.pack(side="right")
        ttk.Label(row, text="Ctrl+Enter", style="Note.TLabel").pack(side="right", padx=12)
        ttk.Label(outer, textvariable=self.status, anchor="w", foreground="#21567C").pack(
            fill="x", pady=(8, 0))
        self.location = tk.StringVar(value="选中结果查看完整路径和命中依据，右键可复制路径。")
        foot = ttk.Frame(outer)
        foot.pack(side="bottom", fill="x", pady=(12, 0))
        self.copy_btn = ttk.Button(foot, text="复制路径", command=self.copy_path, state="disabled")
        self.copy_btn.pack(side="right")
        detail = ttk.Label(foot, textvariable=self.location, width=1, style="Note.TLabel")
        detail.pack(side="left", fill="x", expand=True)
        _Tooltip(detail, self.location.get)

        table = ttk.Frame(outer)
        table.pack(fill="both", expand=True, pady=(8, 0))
        self.tree = ttk.Treeview(
            table, columns=("disk", "size", "files", "keys", "ratio"),
            show="tree headings")
        self.tree.heading("#0", text="可能已有的资源")
        for col, label in (("disk", "索引源"), ("size", "大小"), ("files", "文件数"),
                           ("keys", "匹配关键词"), ("ratio", "匹配方式")):
            self.tree.heading(col, text=label)
        for col, width, minimum, anchor in (
                ("#0", 360, 200, "w"), ("disk", 158, 125, "w"), ("size", 100, 92, "e"),
                ("files", 80, 76, "center"), ("keys", 210, 145, "w"), ("ratio", 120, 111, "center")):
            self.tree.heading(col, anchor=anchor)
            self.tree.column(col, width=width, minwidth=minimum, anchor=anchor)
        _table(table, self.tree)
        self.tree.bind("<Control-c>", lambda e: self.copy_path())
        self.tree.tag_configure("cloud", foreground="#2F6FB5")
        self.tree.bind("<Button-3>", self._on_right_click)
        self.menu = tk.Menu(self.tree, tearoff=0)
        self.menu.add_command(label="复制完整路径", command=self.copy_path)
        self.labels = {}
        self.tip = _CellTip(self.tree, lambda iid, col, labels=self.labels: labels.get((iid, col)))
        self.top.protocol("WM_DELETE_WINDOW", self._close)

        self.tree.tag_configure("title", background="#E3EDF8", foreground="#153855",
                                font=(_FONT, -16, "bold"))
        self.tree.tag_configure("empty", background="#F1F4F7", foreground="#57677B")
        self.tree.bind("<<TreeviewSelect>>", self._show_path)

    def _show_path(self, _event=None):
        selected = self.tree.selection()
        hit = self.rows.get(selected[0]) if selected else None
        self.copy_btn.configure(state="normal" if hit else "disabled")
        if hit:
            note = "命中文件：" + hit["evidence"] if hit["evidence"] else "命中目录名"
            self.location.set(f"{_library_label(hit['lib_name'])}   ·   {hit['path']}\n{note}   ·   "
                              + "、".join(hit["matched"]))
        elif selected:
            self.location.set(self.labels.get((selected[0], "#0"), ""))

    def _clear(self):
        if not self.busy:
            self.text.delete("1.0", "end")
            self.tree.delete(*self.tree.get_children())
            self.rows.clear()
            self.location.set("")
            self.status.set("请粘贴资源标题或输入关键词。")

    def _shortcut(self, event):
        if not self.busy:
            self.run()
        return "break"

    def _paste(self):
        if self.busy:
            return
        try:
            clipped = self.top.clipboard_get().strip()
        except self.tk.TclError:
            clipped = ""
        if not clipped:
            self.status.set("剪贴板没有可用的文字，请先复制资源标题。")
            return
        prefix = "\n" if self.text.get("1.0", "end-1c").strip() else ""
        self.text.insert("end-1c", prefix + clipped)
        self.text.see("end-1c")
        self.text.focus_set()

    def run(self):
        if self.busy:
            self.cancel.set()
            self.find_btn.configure(state="disabled")
            self.status.set("正在取消…")
            return
        text = self.text.get("1.0", "end").strip()
        if not text:
            self.status.set("请输入资源标题或关键词。")
            self.text.focus_set()
            return
        sources = self.app._sources()
        exclude = list(self.app.exclude or [])
        self.busy = True
        self.cancel.clear()
        self.find_btn.configure(text="取消查找", style="TButton")
        self.paste_btn.configure(state="disabled")
        self.clear_btn.configure(state="disabled")
        self.text.configure(state="disabled")
        self.tree.delete(*self.tree.get_children())
        self.rows.clear()
        self.location.set("")
        self.status.set("正在检查标题缓存…")
        self.started = time.perf_counter()
        threading.Thread(target=self._job, args=(sources, text, exclude),
                         daemon=True).start()

    def _job(self, sources, text, exclude):
        try:
            plans = search_titles(sources, text, exclude, cancel=self.cancel,
                                  progress=lambda note: self.q.put(("progress", note)))
            self.q.put(("done", plans, time.perf_counter() - self.started))
        except ScanCancelled:
            self.q.put(("cancelled",))
        except Exception as exc:
            self.q.put(("error", _error_note(exc)))

    def _poll(self):
        from tkinter import messagebox
        try:
            while True:
                msg = self.q.get_nowait()
                if msg[0] == "progress":
                    if not self.cancel.is_set():
                        self.status.set(msg[1])
                    continue
                if msg[0] == "cancelled" or self.cancel.is_set():
                    self.status.set("已取消查找。可修改标题后重试。")
                elif msg[0] == "done":
                    self._render(msg[1])
                    if msg[1]:
                        self.status.set(f"检索用时 {msg[2]:.2f} 秒   ·   {self.status.get()}")
                else:
                    messagebox.showerror(APP_NAME, "查找失败：\n" + msg[1][-600:],
                                         parent=self.top)
                    self.status.set("查找未完成。请检查索引库是否可用。")
                self.busy = False
                self.find_btn.configure(text="开始查找", state="normal", style="Primary.TButton")
                self.paste_btn.configure(state="normal")
                self.clear_btn.configure(state="normal")
                self.text.configure(state="normal")
        except queue.Empty:
            pass
        try:
            self.poll_timer = self.top.after(50, self._poll)
        except Exception:
            pass

    def _render(self, plans):
        self.tree.delete(*self.tree.get_children())
        self.rows.clear()
        self.labels.clear()
        self.location.set("选中结果查看完整路径和命中依据，右键可复制路径。")
        font, bold = self.app._tree_fonts()
        width = self.tree.column("#0", "width")
        found = 0
        for i, plan in enumerate(plans):
            results = plan["results"]
            total = plan["total"]
            found += bool(results)
            parent = ""
            if len(plans) > 1:
                parent = f"t{i}"
                summary = (f"{total} 条" if total <= len(results)
                           else f"前 {len(results)} / {total} 条")
                self.labels[parent, "#0"] = plan["title"]
                self.tree.insert("", "end", iid=parent, open=True,
                                 text=_ellipsize(bold, plan["title"], width - 34),
                                 values=(summary if total else "未找到线索",),
                                 tags=("title" if total else "empty",))
            for j, r in enumerate(results):
                iid = f"r{i}_{j}"
                where = _where(r)
                match = r["match"]
                if r["evidence"]:
                    match = "文件名一致" if match == "标题一致" else "文件名相似"
                self.labels[iid, "#0"] = r["name"]
                self.labels[iid, "#1"] = where
                self.labels[iid, "#4"] = "、".join(r["matched"])
                self.tree.insert(
                    parent, "end", iid=iid, text=_ellipsize(font, r["name"], width - 52),
                    values=(where, human_size(r["size"]) if r["size"] is not None else "-",
                            f"{r['file_count']:,}" if r["file_count"] is not None else "-",
                            _ellipsize(font, self.labels[iid, "#4"],
                                       self.tree.column("keys", "width") - 10), match),
                    tags=("cloud",) if r["kind"] == "cloud" else ())
                self.rows[iid] = r
        if not plans:
            self.status.set("未识别到标题。请粘贴资源名或输入至少两个有效字符。")
        elif len(plans) == 1:
            plan = plans[0]
            summary = f"找到 {plan['total']} 条" if found else "当前索引中未找到线索，可改用关键词重试"
            if plan["total"] > len(self.rows):
                summary += f"，显示前 {len(self.rows)} 条"
            self.status.set(summary + "   ·   关键词：" + "、".join(plan["keys"]))
        else:
            self.status.set(f"{len(plans)} 个标题中，{found} 个有线索，{len(plans)-found} 个未命中。"
                            "   ·   标题一致也请核对文件内容。")

    def _on_right_click(self, event):
        iid = self.tree.identify_row(event.y)
        if not iid or iid not in self.rows:
            return
        self.tree.selection_set(iid)
        try:
            self.menu.tk_popup(event.x_root, event.y_root)
        finally:
            self.menu.grab_release()

    def copy_path(self):
        sel = self.tree.selection()
        if not sel or sel[0] not in self.rows:
            return
        path = self.rows[sel[0]]["path"]
        self.top.clipboard_clear()
        self.top.clipboard_append(path)
        self.status.set("已复制完整路径。")

    def _close(self):
        self.cancel.set()
        self.top.after_cancel(self.poll_timer)
        self.app.title_win = None
        self.top.destroy()


class DedupeWindow:
    """目录比对结果仅供核对与定位。"""

    SCOPES = [("网盘与本地", "cloud_local"),
              ("全部索引源", "all"),
              ("指定索引源", "custom")]

    def __init__(self, app):
        self.app = app
        tk, ttk = app.tk, app.ttk
        self.tk, self.ttk = tk, ttk
        self.top = tk.Toplevel(app.root)
        self.top.title("目录查重 · 只读比对")
        app._dialog_geometry(self.top, 1260, 770)
        self.top.minsize(920, 550)
        self.top.transient(app.root)
        self.q: queue.Queue = queue.Queue()
        self.groups: list[dict] = []
        self.rows: dict[str, dict] = {}
        self.disk_filter: set | None = None
        self.busy = False
        self.recalculating = False
        self.close_requested = False
        self.status = tk.StringVar(value=f"当前排除 {len(app.exclude)} 项。比对只读取索引记录，不操作原文件。")
        self._build()
        self._poll()

    def _build(self):
        tk, ttk = self.tk, self.ttk
        outer = ttk.Frame(self.top, padding=(18, 16))
        outer.pack(fill="both", expand=True)
        opt = ttk.Frame(outer)
        opt.pack(fill="x")
        row1 = ttk.Frame(opt)
        row1.pack(fill="x")
        ttk.Label(row1, text="范围").pack(side="left")
        self.scope = ttk.Combobox(row1, state="readonly", width=10, font=(_FONT, -16),
                                  values=[x[0] for x in self.SCOPES])
        self.scope.current(1)
        self.scope.pack(side="left", padx=(6, 12))
        self.pick_btn = ttk.Button(row1, text="选择来源…", command=self.pick_disks)
        self.pick_btn.pack(side="left")
        ttk.Label(row1, text="匹配").pack(side="left", padx=(14, 0))
        self.mode = ttk.Combobox(row1, state="readonly", width=9, font=(_FONT, -16),
                                 values=["整体相同", "名称精确", "名称相似"])
        self.mode.current(0)
        self.mode.pack(side="left", padx=(6, 12))
        ttk.Label(row1, text="相似度").pack(side="left")
        self.level = ttk.Combobox(row1, state="readonly", width=6, font=(_FONT, -16),
                                  values=list(SIMILARITY_LEVELS))
        self.level.current(1)
        self.mode.bind("<<ComboboxSelected>>", lambda e: self.level.configure(
            state="disabled" if self.mode.get() == "名称精确" else "readonly"))
        self.level.pack(side="left", padx=(6, 12))
        self.words_btn = ttk.Button(row1, text="停用词…", command=self.edit_stopwords)
        self.words_btn.pack(side="right")
        self.exclude_btn = ttk.Button(row1, text="排除名单…", command=self.edit_exclude)
        self.exclude_btn.pack(side="right", padx=(0, 8))
        _Tooltip(self.mode, "整体相同：按目录结构和体量比较，优先展示上层目录。\n"
                 "名称精确：比较规范化后的名称。名称相似：按相似度阈值筛选。")

        row2 = ttk.Frame(opt)
        row2.pack(fill="x", pady=(8, 0))
        ttk.Label(row2, text="最少字符数").pack(side="left")
        self.min_len = tk.StringVar(value="2")
        self.length_box = ttk.Spinbox(row2, from_=1, to=12, width=4, textvariable=self.min_len)
        self.length_box.pack(side="left", padx=(6, 12))
        self.cross = tk.BooleanVar(value=False)
        self.cross_btn = ttk.Checkbutton(row2, text="仅比较不同来源", variable=self.cross)
        self.cross_btn.pack(side="left")
        self.stats_btn = ttk.Button(row2, text="重算目录大小", command=self.refresh_stats)
        self.stats_btn.pack(side="left", padx=(14, 0))
        _Tooltip(self.stats_btn, "从主库已有的文件记录重新汇总，不需要接回硬盘。")
        self.stats_bar = ttk.Progressbar(row2, mode="indeterminate", length=110)
        self.run_btn = ttk.Button(row2, text="开始比对", style="Primary.TButton", command=self.run)
        self.run_btn.pack(side="right")
        ttk.Label(outer, textvariable=self.status, style="Note.TLabel").pack(
            fill="x", pady=(14, 10))

        table = ttk.Frame(outer)
        table.pack(fill="both", expand=True)
        self.tree = ttk.Treeview(
            table, columns=("flag", "path", "size", "files", "match"),
            show="tree headings")
        self.tree.heading("#0", text="目录 / 疑似重复组")
        for col, label in (("flag", "来源"), ("path", "比对依据 / 完整路径"),
                           ("size", "目录大小"), ("files", "文件数"),
                           ("match", "匹配类型")):
            self.tree.heading(col, text=label)
        for col, width, minimum, anchor in (
                ("#0", 240, 165, "w"), ("flag", 145, 128, "w"), ("path", 400, 215, "w"),
                ("size", 102, 98, "e"), ("files", 85, 80, "e"), ("match", 117, 112, "center")):
            self.tree.heading(col, anchor=anchor)
            self.tree.column(col, width=width, minwidth=minimum, anchor=anchor)
        _table(table, self.tree)
        self.tree.bind("<Control-c>", lambda e: self.copy_path())
        self.tree.tag_configure("group", background="#E9EFF8",
                                font=(_FONT, -16, "bold"))
        self.tree.tag_configure("cloud", foreground="#2F6FB5")
        self.tree.bind("<Button-3>", self._on_right_click)
        self.menu = tk.Menu(self.tree, tearoff=0)
        self.menu.add_command(label="复制完整路径", command=self.copy_path)
        self.menu.add_command(label="在资源管理器中打开", command=self.open_explorer)
        self.location = tk.StringVar(value="选中目录查看完整路径，右键可复制路径。")
        foot = ttk.Frame(outer)
        foot.pack(side="bottom", fill="x", pady=(10, 0), before=table)
        self.open_btn = ttk.Button(foot, text="打开目录", command=self.open_explorer, state="disabled")
        self.open_btn.pack(side="right")
        self.copy_btn = ttk.Button(foot, text="复制路径", command=self.copy_path, state="disabled")
        self.copy_btn.pack(side="right", padx=8)
        label = ttk.Label(foot, textvariable=self.location, width=1, style="Note.TLabel")
        label.pack(fill="x", side="left", expand=True)
        _Tooltip(label, self.location.get)
        self.tree.bind("<<TreeviewSelect>>", self._show_path)
        self.labels = {}
        self.tip = _CellTip(self.tree, lambda iid, col, labels=self.labels: labels.get((iid, col)))
        self.top.protocol("WM_DELETE_WINDOW", self._close)

    # -- 条件设置 -------------------------------------------------------
    def pick_disks(self):
        tk, ttk = self.tk, self.ttk
        top = tk.Toplevel(self.top)
        top.title("选择参与比对的索引源")
        self.app._dialog_geometry(top, 680, 510)
        top.transient(self.top)
        top.grab_set()
        f = ttk.Frame(top, padding=(14, 12))
        f.pack(fill="both", expand=True)
        ttk.Label(f, text="点击一行或按空格键切换选择，可多选。", style="Note.TLabel").pack(anchor="w")
        row = ttk.Frame(f)
        row.pack(side="bottom", fill="x", pady=(10, 0))
        box = ttk.Frame(f)
        box.pack(fill="both", expand=True, pady=8)
        items = ttk.Treeview(box, columns=("library", "choice"), show="tree headings",
                             selectmode="none", takefocus=True)
        items.heading("#0", text="索引源", anchor="w")
        items.heading("library", text="来源库", anchor="w")
        items.heading("choice", text="选择")
        items.column("choice", width=80, anchor="center", stretch=False)
        items.column("#0", width=345)
        _table(box, items)
        keys = []
        chosen = set()
        for src in self.app._sources():
            for did, disk in src["disks"].items():
                key = src["idx"], int(did)
                iid = str(len(keys))
                keys.append(key)
                if self.disk_filter is None or key in self.disk_filter:
                    chosen.add(iid)
                items.insert("", "end", iid=iid, text=disk["name"], values=(_library_label(src["name"]),))

        def refresh():
            for iid in items.get_children():
                items.set(iid, "choice", "已选" if iid in chosen else "未选")
                items.item(iid, tags=("chosen" if iid in chosen else "skip",))
            apply.configure(state="normal" if chosen else "disabled", text=f"确定（{len(chosen)}）")

        def toggle(event):
            iid = items.focus() if event.keysym == "space" else items.identify_row(event.y)
            if iid:
                items.focus_set()
                items.focus(iid)
                chosen.symmetric_difference_update([iid])
                refresh()
            return "break"

        def ok():
            self.disk_filter = {keys[int(i)] for i in chosen}
            self.scope.current(2)
            top.destroy()
            self.status.set(f"已选择 {len(chosen)} 个索引源。点击「开始比对」查看结果。")

        items.tag_configure("chosen", background="#E3EFFF", foreground="#164996")
        items.tag_configure("skip", foreground=_MUTED)
        if keys:
            items.focus("0")
            items.focus_set()
        items.bind("<Button-1>", toggle)
        items.bind("<space>", toggle)

        def move(event):
            iid = items.next(items.focus()) if event.keysym == "Down" else items.prev(items.focus())
            if iid:
                items.focus(iid)
                items.see(iid)
            return "break"

        items.bind("<Up>", move)
        items.bind("<Down>", move)
        ttk.Button(row, text="全选", command=lambda: (chosen.update(items.get_children()), refresh())).pack(side="left")
        ttk.Button(row, text="全不选", command=lambda: (chosen.clear(), refresh())).pack(side="left", padx=6)
        apply = ttk.Button(row, style="Primary.TButton", command=ok)
        apply.pack(side="right")
        ttk.Button(row, text="取消", command=top.destroy).pack(side="right", padx=8)
        refresh()
        top.bind("<Escape>", lambda e: top.destroy())

    def edit_stopwords(self):
        tk, ttk = self.tk, self.ttk
        from tkinter import messagebox
        top = tk.Toplevel(self.top)
        top.title("目录停用词")
        self.app._dialog_geometry(top, 640, 520)
        top.transient(self.top)
        top.grab_set()
        f = ttk.Frame(top, padding=(12, 10))
        f.pack(fill="both", expand=True)
        # 按钮栏先从底部占位，窗口再小也不会被文本框挤出去
        row = ttk.Frame(f)
        row.pack(side="bottom", fill="x", pady=(8, 0))
        ttk.Label(f, text="每行一个目录名。查重时忽略这些名称和四位年份。"
                  ).pack(anchor="w")
        box = ttk.Frame(f)
        box.pack(fill="both", expand=True, pady=(6, 6))
        text = tk.Text(box, wrap="none", font=("微软雅黑", 10))
        sb = ttk.Scrollbar(box, orient="vertical", command=text.yview)
        text.configure(yscrollcommand=sb.set)
        text.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        text.insert("1.0", "\n".join(self.app.stopwords))

        def save():
            words = [s.strip() for s in text.get("1.0", "end").splitlines() if s.strip()]
            if not self.app.save_comparison_setting(top, "stopwords", words):
                return
            top.destroy()
            self.status.set(f"停用词表已保存（{len(words)} 个）。")

        ttk.Button(row, text="恢复默认", command=lambda: (
            text.delete("1.0", "end"), text.insert("1.0", "\n".join(DEFAULT_STOPWORDS)))
        ).pack(side="left")
        ttk.Button(row, text="保存", style="Primary.TButton", command=save).pack(side="right")
        ttk.Button(row, text="取消", command=top.destroy).pack(side="right", padx=(0, 6))

    def edit_exclude(self):
        """排除名单：整块盘或某个目录不参与比较，存进 查重设置.json，下次打开还在。"""
        from tkinter import filedialog
        if self.busy or (self.app.title_win and self.app.title_win.busy):
            self.status.set("查重正在进行，请在完成后修改排除名单。")
            return
        tk, ttk = self.tk, self.ttk
        top = tk.Toplevel(self.top)
        top.title("排除名单")
        self.app._dialog_geometry(top, 720, 520)
        top.transient(self.top)
        top.grab_set()
        f = ttk.Frame(top, padding=(12, 10))
        f.pack(fill="both", expand=True)
        row = ttk.Frame(f)                 # 按钮栏先占位，窗口再小也看得见
        row.pack(side="bottom", fill="x", pady=(8, 0))
        ttk.Label(f, text="排除项及其子目录不参与目录查重和下载前查重。"
                  ).pack(anchor="w", pady=(0, 6))
        box = ttk.Frame(f)
        box.pack(fill="both", expand=True)
        sb = ttk.Scrollbar(box, orient="vertical")
        sb.pack(side="right", fill="y")
        lst = tk.Listbox(box, font=("微软雅黑", 10), yscrollcommand=sb.set)
        sb.configure(command=lst.yview)
        lst.pack(side="left", fill="both", expand=True)
        items = [dict(e) for e in (self.app.exclude or [])]

        def render():
            lst.delete(0, "end")
            remove_btn.configure(state="disabled")
            for e in items:
                if e.get("kind") == "disk":
                    lst.insert("end", f"［来源］{_library_label(e.get('lib', ''))} / {e.get('disk', '')}")
                else:
                    lst.insert("end", f"［目录］{e.get('path', '')}")

        def save():
            if not self.app.save_comparison_setting(top, "exclude", items):
                return
            self.tree.delete(*self.tree.get_children())
            self.rows.clear()
            self.groups.clear()
            self.location.set("")
            other = self.app.title_win
            if other:
                other.tree.delete(*other.tree.get_children())
                other.rows.clear()
                other.location.set("")
                other.status.set("排除名单已更新，请重新查找。")
            top.destroy()
            self.status.set(f"已保存 {len(items)} 项排除规则。")

        def add_disk():
            pick = tk.Toplevel(top)
            pick.title("选择要排除的索引源")
            self.app._dialog_geometry(pick, 520, 380)
            pick.transient(top)
            pick.grab_set()
            pick.bind("<Destroy>", lambda e: top.grab_set() if e.widget == pick else None)
            pf = ttk.Frame(pick, padding=(12, 10))
            pf.pack(fill="both", expand=True)
            prow = ttk.Frame(pf)
            prow.pack(side="bottom", fill="x", pady=(8, 0))
            psb = ttk.Scrollbar(pf, orient="vertical")
            psb.pack(side="right", fill="y")
            plst = tk.Listbox(pf, font=("微软雅黑", 10), yscrollcommand=psb.set)
            psb.configure(command=plst.yview)
            plst.pack(side="left", fill="both", expand=True)
            choices = []
            for src in self.app._sources():
                for d in (src.get("disks") or {}).values():
                    choices.append(_disk_rule(src, d))
                    plst.insert("end", f"{_library_label(src['name'])} / {d.get('name', '?')}")

            def pick_ok():
                sel = plst.curselection()
                if sel:
                    e = choices[int(sel[0])]
                    if e not in items:
                        items.append(e)
                    render()
                pick.destroy()

            confirm = ttk.Button(prow, text="确定", style="Primary.TButton", command=pick_ok,
                                 state="disabled")
            confirm.pack(side="right")
            plst.bind("<<ListboxSelect>>", lambda e: confirm.configure(
                state="normal" if plst.curselection() else "disabled"))
            ttk.Button(prow, text="取消", command=pick.destroy).pack(
                side="right", padx=(0, 6))

        def add_dir():
            path = filedialog.askdirectory(parent=top, title="选择不参与比较的目录")
            if not path:
                return
            e = {"kind": "dir", "path": os.path.normpath(path)}
            try:
                e["serial"] = volume_info(path)["serial"]
            except OSError:
                pass  # 网络共享等没有卷号，仍可按完整路径排除
            if e not in items:
                items.append(e)
            render()

        def remove():
            for idx in reversed(lst.curselection()):
                items.pop(int(idx))
            render()

        ttk.Button(row, text="排除索引源…", command=add_disk).pack(side="left")
        ttk.Button(row, text="排除目录…", command=add_dir).pack(side="left", padx=(6, 0))
        remove_btn = ttk.Button(row, text="移除选中", command=remove, state="disabled")
        remove_btn.pack(side="left", padx=(6, 0))
        render()
        lst.bind("<<ListboxSelect>>", lambda e: remove_btn.configure(
            state="normal" if lst.curselection() else "disabled"))
        ttk.Button(row, text="保存", style="Primary.TButton", command=save).pack(side="right")
        ttk.Button(row, text="取消", command=top.destroy).pack(side="right", padx=(0, 6))
        top.bind("<Escape>", lambda e: top.destroy())

    def refresh_stats(self):
        if self.recalculating:
            self.app.cancel_event.set()
            self.stats_btn.configure(state="disabled", text="正在取消…")
            self.status.set("正在撤销本次重算…")
            return
        if self.busy:
            return
        if self.app._index_busy():
            self.status.set("正在更新索引，请等待更新结束后再重算。")
            return
        self.busy = self.recalculating = True
        self.app._source_actions()
        self.app.cancel_event.clear()
        self.stats_btn.configure(text="取消重算")
        self.stats_bar.pack(side="left", padx=10)
        self.stats_bar.start(15)
        self.run_btn.configure(state="disabled")
        self.status.set("正在从已有索引汇总目录，可随时取消…")
        self.app.status_var.set("正在后台重算目录，可继续搜索或浏览目录。")
        self.app.worker = threading.Thread(target=self._stats_job, args=(
            self.app.db.path, self.app.cancel_event), daemon=True)
        self.app.worker.start()

    def _stats_job(self, path, cancel):
        try:
            db = IndexDB(path, initialized=True)
            with closing(db.con):
                db.con.execute("PRAGMA busy_timeout=1000")
                count = db.refresh_dir_stats(
                    cancel=cancel, progress=lambda note: self.q.put(("progress", note)))
            self.q.put(("stats", f"已重算 {count:,} 个目录。点「开始比对」查看最新结果。"))
        except ScanCancelled:
            self.q.put(("stats", "已取消重算，保留原有目录统计。"))
        except Exception as exc:
            self.q.put(("stats", f"重算失败：{exc}。请检查库文件是否被占用或磁盘空间是否充足。"))

    # -- 比对 -----------------------------------------------------------
    def _lock_options(self, busy):
        for widget in (self.scope, self.mode, self.level, self.pick_btn, self.words_btn,
                       self.exclude_btn, self.cross_btn, self.length_box):
            widget.state(["disabled" if busy else "!disabled"])
        if not busy:
            self.level.configure(state="disabled" if self.mode.get() == "名称精确" else "readonly")

    def run(self):
        if self.busy:
            return
        idx = self.scope.current()
        scope = self.SCOPES[max(0, idx)][1]
        if scope == "custom" and not self.disk_filter:
            self.pick_disks()
            return
        try:
            min_len = int(self.min_len.get())
            if not 1 <= min_len <= 12:
                raise ValueError
        except ValueError:
            self.status.set("最少字符数请输入 1 到 12 之间的整数。")
            self.length_box.focus_set()
            self.length_box.selection_range(0, "end")
            return
        mode = self.mode.get()
        opts = {
            "scope": "all" if scope == "custom" else scope,
            "disk_filter": self.disk_filter if scope == "custom" else None,
            "mode": {"整体相同": "folder", "名称精确": "exact"}.get(mode, "fuzzy"),
            "level": self.level.get(), "min_len": min_len,
            "stopwords": list(self.app.stopwords),
            "cross_disk": bool(self.cross.get()),
            "exclude": list(self.app.exclude or []),
        }
        sources = self.app._sources()
        self.busy = True
        self._lock_options(True)
        self.run_btn.configure(state="disabled", text="比对中…")
        self.stats_btn.configure(state="disabled")
        self.status.set("正在比对目录。可返回主窗口继续搜索。")
        threading.Thread(target=self._job, args=(sources, opts), daemon=True).start()

    def _job(self, sources, opts):
        exclude = opts["exclude"]
        try:
            if opts["mode"] == "folder":
                trees = collect_all_dir_trees(sources, opts["disk_filter"], exclude)
                groups = find_same_folders(
                    trees, level=opts["level"], min_len=opts["min_len"],
                    stopwords=opts["stopwords"], scope=opts["scope"],
                    cross_disk=opts["cross_disk"])
                n_items = sum(1 for nodes in trees.values()
                              for nd in nodes.values()
                              if not nd["excluded"] and nd["candidate"])
            else:
                items = collect_all_dir_items(sources, opts["disk_filter"], exclude)
                n_items = len(items)
                groups = find_duplicate_groups(
                    items, mode=opts["mode"], level=opts["level"],
                    min_len=opts["min_len"], stopwords=opts["stopwords"],
                    scope=opts["scope"], cross_disk=opts["cross_disk"])
            self.q.put(("done", groups, n_items))
        except Exception as exc:
            self.q.put(("error", _error_note(exc)))

    def _poll(self):
        from tkinter import messagebox
        try:
            while True:
                msg = self.q.get_nowait()
                if msg[0] == "progress":
                    if not self.app.cancel_event.is_set():
                        self.status.set(msg[1])
                    continue
                if msg[0] == "stats":
                    self.stats_bar.stop()
                    self.stats_bar.pack_forget()
                    self.app.status_var.set(msg[1])
                    self.recalculating = False
                    self.app._source_actions()
                    self.app._invalidate_results()
                    self.stats_btn.configure(text="重算目录大小")
                    self.status.set(msg[1])
                    if self.close_requested:
                        self._close()
                        return
                elif msg[0] == "done":
                    self.groups = msg[1]
                    self._render(self.groups, msg[2])
                else:
                    messagebox.showerror(APP_NAME, "比对失败：\n" + msg[1][-600:],
                                         parent=self.top)
                    self.status.set("比对失败，没有改动任何数据。")
                self.busy = False
                self._lock_options(False)
                self.stats_btn.configure(state="normal")
                self.run_btn.configure(state="normal", text="开始比对")
        except queue.Empty:
            pass
        try:
            self.poll_timer = self.top.after(150, self._poll)
        except Exception:
            pass

    def _render(self, groups, n_items):
        self.tree.delete(*self.tree.get_children())
        self.rows = {}
        self.labels.clear()
        self.location.set("选中目录查看完整路径，右键可复制路径。")
        font, bold = self.app._tree_fonts()
        width = self.tree.column("#0", "width")
        path_width = self.tree.column("path", "width")
        self.tree.tag_configure("same", background="#E3F4E6", font=(_FONT, -16, "bold"))
        self.tree.tag_configure("partial", background="#FFF1D6",
                                font=(_FONT, -16, "bold"))
        self.tree.tag_configure("nameonly", background="#EEF1F5",
                                font=(_FONT, -16, "bold"))
        mark = {"基本相同": "疑似相同", "部分相同": "有差异", "仅名称相同": "仅名称相近"}
        for gi, g in enumerate(groups):
            gid = f"g{gi}"
            verdict = g.get("verdict")
            detail = g.get("detail") or f"网盘 {g['cloud_count']} / 本地 {g['local_count']}"
            self.labels[gid, "#0"] = g["rep"]
            self.labels[gid, "#2"] = detail
            tag = {"基本相同": "same", "部分相同": "partial", "仅名称相同": "nameonly"}
            self.tree.insert(
                "", "end", iid=gid, open=True,
                text=_ellipsize(bold, g["rep"], width - 32),
                values=(f"{len(g['members'])} 处", _ellipsize(bold, detail, path_width - 12),
                        "", "", mark.get(verdict, g["mode"])),
                tags=(tag.get(verdict, "group"),))
            for mi, m in enumerate(g["members"]):
                iid = f"{gid}m{mi}"
                self.labels[iid, "#0"] = m["name"]
                self.labels[iid, "#1"] = _where(m)
                self.labels[iid, "#2"] = m["path"]
                self.tree.insert(
                    gid, "end", iid=iid, text=_ellipsize(font, m["name"], width - 50),
                    values=(_where(m), _ellipsize(font, m["path"], path_width - 10, tail=True),
                            human_size(m["size"]) if m.get("size") is not None else "-",
                            f"{m['file_count']:,}" if m.get("file_count") is not None else "-",
                            "" if verdict else m["match"]),
                    tags=("cloud",) if m["kind"] == "cloud" else ())
                self.rows[iid] = m
        if groups and groups[0].get("verdict"):
            count = Counter(g["verdict"] for g in groups)
            self.status.set(
                f"比较了 {n_items:,} 个目录：疑似相同 {count.get('基本相同', 0)} 组、"
                f"有差异 {count.get('部分相同', 0)} 组、"
                f"仅名称相近 {count.get('仅名称相同', 0)} 组"
                f"　·　最多显示 2,000 组，优先展示大目录")
        elif groups:
            self.status.set(
                f"已比较 {n_items:,} 个目录，发现 {len(groups):,} 组疑似重复项。"
                f"请核对原文件。")
        elif n_items:
            self.status.set(f"已比较 {n_items:,} 个目录，未发现疑似重复项。可扩大范围或调整匹配方式。")
        else:
            self.status.set("没有可比对的目录。请检查所选索引源和排除名单。")

    def _show_path(self, _event=None):
        m = self._selected()
        self.copy_btn.configure(state="normal" if m else "disabled")
        self.open_btn.configure(state="normal" if m and m.get("online") else "disabled")
        if m:
            self.location.set(f"{_library_label(m['lib_name'])}   ·   {m['disk_name']}   ·   {m['path']}")
        elif self.tree.selection():
            group = self.tree.selection()[0]
            self.location.set(f"{self.labels[group, '#0']}   ·   {self.labels[group, '#2']}")

    # -- 结果右键 -------------------------------------------------------
    def _on_right_click(self, event):
        iid = self.tree.identify_row(event.y)
        if not iid or iid not in self.rows:
            return
        self.tree.selection_set(iid)
        self.menu.entryconfigure("在资源管理器中打开",
                                 state="normal" if self.rows[iid].get("online") else "disabled")
        try:
            self.menu.tk_popup(event.x_root, event.y_root)
        finally:
            self.menu.grab_release()

    def _selected(self):
        sel = self.tree.selection()
        return self.rows.get(sel[0]) if sel else None

    def copy_path(self):
        m = self._selected()
        if not m:
            return
        self.top.clipboard_clear()
        self.top.clipboard_append(m["path"])
        self.status.set(f"已复制：{m['path']}")

    def open_explorer(self):
        from tkinter import messagebox
        m = self._selected()
        if not m:
            return
        if m["kind"] != "local" or not m.get("online"):
            messagebox.showinfo(
                APP_NAME, "该目录不在已连接的本地设备上。\n"
                "请复制路径，在原设备或网盘中查看。", parent=self.top)
            return
        path = m["path"]
        if os.path.isdir(path):
            os.startfile(path)  # noqa: S606
        elif os.path.isdir(os.path.dirname(path)):
            messagebox.showinfo(APP_NAME, f"这个目录已不在原位置，打开它的上级：\n"
                                          f"{os.path.dirname(path)}", parent=self.top)
            os.startfile(os.path.dirname(path))  # noqa: S606
        else:
            messagebox.showinfo(APP_NAME, f"找不到路径，请更新索引：\n{path}", parent=self.top)

    def _close(self):
        if self.recalculating:
            self.close_requested = True
            self.refresh_stats()
            return
        self.top.after_cancel(self.poll_timer)
        self.app.dedupe_win = None
        self.top.destroy()
