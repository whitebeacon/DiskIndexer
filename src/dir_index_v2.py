"""硬盘索引库：应用入口、索引源管理与名称检索。"""

from __future__ import annotations

import ctypes
import datetime
import json
import os
import queue
import shutil
import sqlite3
import tempfile
import threading
import time
import traceback
from contextlib import closing
from pathlib import Path

from dialogs import CustomListDialog, DedupeWindow, LibraryBrowser, TitleSearchDialog
from library import (
    APP_NAME, APP_VERSION, BACKUP_WARN_DAYS, DB_VERSION, DEDUPE_SETTINGS_NAME,
    DEFAULT_STOPWORDS, RESULT_LIMIT, SETTINGS_NAME, IndexDB, ScanCancelled,
    _CLOUD_TYPES, _dir_part_of, app_dir, db_path_note, default_db_path,
    export_manifest, fmt_date, fmt_stamp, human_size, library_stamp, logical_drives,
    peek_library, portable_db_dir, volume_info, volume_total_bytes,
)
from widgets import (
    _FONT, _CellTip, _Tooltip, _desktop_style, _ellipsize, _error_note,
    _library_label, _table,
)

# 主列表 8 列：名称(#0) + 以下 7 列
DISK_COLUMNS = ("state", "updated", "backup", "total", "used", "free", "items")
DISK_HEADINGS = {
    "state": "状态", "updated": "上次更新", "backup": "备份日期",
    "total": "总空间", "used": "已用", "free": "剩余", "items": "条目",
}
DISK_WIDTHS = {
    "#0": 104, "state": 68, "updated": 110, "backup": 84,
    "total": 66, "used": 66, "free": 66, "items": 62,
}


class IndexerApp:
    def __init__(self, master, db_path: str | None = None):
        import tkinter as tk
        from tkinter import ttk

        self.tk, self.ttk = tk, ttk
        self.root = master
        self.root.title(f"{APP_NAME} v{APP_VERSION}")
        self.icons = _desktop_style(self.root)
        explicit = db_path or os.environ.get("DIRINDEX_DB")
        self.db_auto = not bool(explicit)
        self.import_note = ""
        path = explicit or default_db_path()
        self.settings_path = os.path.join(os.path.dirname(path), SETTINGS_NAME)
        self.ui_settings = self._load_json(self.settings_path, {})
        stamp = library_stamp(path)
        self.quick_open = bool(stamp and self.ui_settings.get("library_stamp") == stamp)
        if self.quick_open:
            self.db = IndexDB(path, initialized=True)
        elif explicit:
            self.db = IndexDB(path)
        else:
            self._open_portable(path)
            # 旧库旁的设置也可能随首次导入复制过来。
            self.ui_settings = self._load_json(self.settings_path, {})
        sw, sh = master.winfo_screenwidth(), master.winfo_screenheight()
        w, h = min(1400, sw - 40), min(850, sh - 100)
        master.geometry(f"{w}x{h}+{(sw-w)//2}+{max(0, (sh-h)//2-15)}")
        master.minsize(min(w, 980), min(h, 610))
        self.extra: list[dict] = []        # 附加检索库（只读，不替换当前库）
        self.lib_scope: dict[str, tuple] = {}
        self.q: queue.Queue = queue.Queue()
        self.cancel_event = threading.Event()
        self.worker: threading.Thread | None = None
        self.disk_rows: dict[int, dict] = {}
        self.search_var = tk.StringVar()
        self.status_var = tk.StringVar(value="正在打开索引库…")
        self.count_var = tk.StringVar(value="")

        # 列宽记忆 / 查重停用词等偏好，跟库放在同一目录
        conf_dir = os.path.dirname(self.db.path)
        self.dedupe_settings_path = os.path.join(conf_dir, DEDUPE_SETTINGS_NAME)
        if self.db_auto:
            self.ui_settings["library_initialized"] = True
        self.dedupe_settings = self._load_json(self.dedupe_settings_path, {})
        self.disk_col_widths = self.ui_settings.get("disk_columns") or {}
        self.disk_col_locked = set(self.ui_settings.get("disk_columns_locked") or [])
        self.cell_full: dict[tuple, str] = {}      # (行iid, 列) -> 未截断的完整文本
        self.cell_tip: dict[tuple, str] = {}       # (行iid, 列) -> 悬停提示（可比显示内容更详细）
        self._fonts_cache = None
        self._col_press = None
        self._marquee = None
        self._marquee_id = None
        self._edit_widget = None             # 正在就地编辑的输入框
        self.stopwords = list(self.dedupe_settings.get("stopwords", DEFAULT_STOPWORDS))
        self.exclude = list(self.dedupe_settings.get("exclude") or [])
        self.dup_disk_filter: set | None = None
        self.dedupe_win = None
        self.title_win = None
        self.browser = None

        self._build_ui()
        self.root.update_idletasks()
        self.load_extra_libs()
        self.refresh_disks()
        if self.import_note:
            self.status_var.set(f"{self.import_note}　·　{self.status_var.get()}")
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        self._poll_queue()

    def _open_portable(self, path):
        """第一次补算大库可能要几十秒，等待期间保持窗口响应。"""
        root = self.root
        panel = self.ttk.Frame(root, padding=22)
        panel.pack(fill="both", expand=True)
        self.ttk.Label(panel, text="正在打开索引库", style="Title.TLabel").pack(anchor="w")
        self.ttk.Label(panel, text="首次打开旧库时会汇总目录大小，无需连接原硬盘。",
                       style="Note.TLabel").pack(pady=(8, 16))
        bar = self.ttk.Progressbar(panel, mode="indeterminate")
        bar.pack(fill="x")
        bar.start(15)
        root.protocol("WM_DELETE_WINDOW", lambda: None)
        done = self.tk.BooleanVar(root)
        errors = []

        def load():
            try:
                self.db = IndexDB(path)
                self.import_note = self._auto_import_library()
            except Exception as exc:
                errors.append(exc)

        worker = threading.Thread(target=load)

        def poll():
            if worker.is_alive():
                root.after(80, poll)
            else:
                done.set(True)

        worker.start()
        root.after(50, poll)
        root.wait_variable(done)
        bar.stop()
        panel.destroy()
        if errors:
            raise errors[0]

    # -- 布局 -----------------------------------------------------------
    def _build_ui(self):
        tk, ttk = self.tk, self.ttk
        icons = self.icons
        self._resize_timer = None
        self.source_summary = self.source_compact = ""
        self._results = {}
        self._scan_active = False
        self._selected_id = None
        self.view = "manage"
        nav = ttk.Frame(self.root, style="Nav.TFrame", padding=(22, 11))
        nav.pack(fill="x")
        ttk.Label(nav, image=icons["logo"], text="  硬盘索引库", compound="left",
                  style="Nav.TLabel").pack(side="left", padx=(0, 30))
        self.tabs = {}
        for view, label in (("manage", "索引管理"), ("results", "搜索结果")):
            button = ttk.Button(nav, style="Nav.TButton", text=label,
                                command=lambda v=view: self._show_view(v))
            button.pack(side="left", padx=2)
            self.tabs[view] = button

        library = ttk.Menubutton(nav, text=" 索引库", image=icons["library"], compound="left",
                                 style="Nav.TMenubutton")
        library.pack(side="right", padx=(8, 0))
        self.library_menu = tk.Menu(library, tearoff=0)
        library.configure(menu=self.library_menu)
        self.library_menu.add_command(label="打开库文件夹", command=self.open_db_folder)
        self.library_menu.add_command(label="导出便携库…", command=self.export_portable)
        self.library_menu.add_separator()
        self.library_menu.add_command(label="切换主库…", command=self.switch_library)
        for label, icon, action in (("下载前查重", "down", self.open_title_search),
                                    ("目录查重", "compare", self.open_dedupe)):
            ttk.Button(nav, text=" " + label, image=icons[icon], compound="left",
                       style="Nav.TButton", command=action).pack(side="right", padx=2)

        bar = ttk.Frame(self.root, padding=(24, 14))
        bar.pack(fill="x")
        ttk.Label(bar, text="搜索范围", style="Note.TLabel").pack(side="left", padx=(0, 10))
        self.scope_box = ttk.Combobox(bar, state="readonly", width=21, font=(_FONT, -16),
                                      values=["全部索引源"])
        self.scope_box.current(0)
        self.scope_box.pack(side="left", padx=(0, 10))
        _Tooltip(self.scope_box, lambda: "搜索范围：" + self.scope_box.get())
        ttk.Button(bar, text="清空", command=self.clear_search).pack(side="right")
        ttk.Button(bar, text="搜索", style="Primary.TButton", width=8,
                   command=self.do_search).pack(side="right", padx=(10, 8))
        field = ttk.Frame(bar)
        field.pack(side="left", fill="x", expand=True)
        self.search_entry = entry = ttk.Entry(field, textvariable=self.search_var,
                                               font=(_FONT, -16))
        entry.pack(fill="x")
        hint = ttk.Label(field, text="  输入文件名或目录名    Ctrl+F", image=icons["lens"],
                         compound="left", style="Note.TLabel")
        hint.bind("<Button-1>", lambda e: entry.focus_set())

        def show_hint(*_):
            if not self.search_var.get() and self.root.focus_get() != entry:
                hint.place(x=9, rely=.5, anchor="w")
            else:
                hint.place_forget()
        self.search_var.trace_add("write", show_hint)
        entry.bind("<FocusIn>", lambda e: hint.place_forget())
        entry.bind("<FocusOut>", show_hint)
        entry.bind("<Return>", lambda e: self.do_search())
        entry.bind("<Escape>", lambda e: self.clear_search())
        self.root.bind("<Control-f>", self._focus_search)
        show_hint()

        foot = ttk.Frame(self.root, style="Page.TFrame", padding=(24, 8, 24, 10))
        foot.pack(side="bottom", fill="x")
        self.progress = ttk.Progressbar(foot, mode="indeterminate", length=126)
        self.cancel_btn = ttk.Button(foot, text="取消扫描", command=self.stop_scan)
        self.db_label = ttk.Label(foot, style="Foot.TLabel")
        self.db_label.pack(side="right", padx=(10, 0))
        _Tooltip(self.db_label, lambda: self.db.path)
        status = ttk.Label(foot, textvariable=self.status_var, width=1, style="Foot.TLabel")
        status.pack(fill="x", expand=True, side="left")
        _Tooltip(status, self.status_var.get)
        page = ttk.Frame(self.root, style="Page.TFrame", padding=(20, 16, 20, 0))
        page.pack(fill="both", expand=True)
        page.columnconfigure(0, weight=1)
        page.rowconfigure(0, weight=1)
        self.manage_page = ttk.Frame(page, style="Page.TFrame")
        self.results_page = ttk.Frame(page, padding=(15, 12))
        for panel in (self.manage_page, self.results_page):
            panel.grid(row=0, column=0, sticky="nsew")
        self._build_sources()
        self._build_results()
        self._show_view("manage")

    def _focus_search(self, event=None):
        self.search_entry.focus_set()
        self.search_entry.selection_range(0, "end")
        return "break"

    def _show_view(self, view):
        self.view = view
        for key, button in self.tabs.items():
            button.configure(style="Active.TButton" if view == key else "Nav.TButton")
        if view == "manage":
            self.results_page.grid_remove()
            self.manage_page.grid()
        else:
            self._stop_row_marquee()
            self.manage_page.grid_remove()
            self.results_page.grid()

    def _build_sources(self):
        tk, ttk = self.tk, self.ttk
        self.manage_page.rowconfigure(0, weight=1)
        self.manage_page.columnconfigure(0, weight=1)
        panel = ttk.Frame(self.manage_page, padding=(15, 12))
        panel.grid(row=0, column=0, sticky="nsew")
        bar = ttk.Frame(panel)
        bar.pack(fill="x", pady=(0, 12))
        ttk.Label(bar, text="我的索引源", style="Title.TLabel").pack(side="left")
        self.source_note = ttk.Label(bar, style="Note.TLabel", width=1)
        self.source_note.pack(side="left", padx=14, fill="x", expand=True)

        self.add_btn = ttk.Menubutton(bar, text=" 添加索引源", style="Primary.TMenubutton",
                                      image=self.icons["plus"], compound="left")
        self.add_btn.pack(side="right")
        self.add_menu = tk.Menu(self.add_btn, tearoff=0)
        self.add_btn.configure(menu=self.add_menu)
        for label, action in (("添加硬盘…", self.add_volume), ("添加目录…", self.add_folder),
                              ("新建网盘 / 自定义清单…", self.add_custom_dialog)):
            self.add_menu.add_command(label=label, command=action)
        self.more_btn = ttk.Menubutton(bar, text="更多操作")
        self.more_btn.pack(side="right", padx=(0, 12))
        menu = self.disk_menu = tk.Menu(self.more_btn, tearoff=0)
        self.more_btn.configure(menu=menu)
        menu.add_command(label="浏览目录…", command=self.open_browser)
        menu.add_command(label="重命名…", command=self.rename_selected)
        menu.add_command(label="设置备份日期…", command=self.edit_backup_date)
        menu.add_command(label="修改空间…", command=self.edit_space_selected)
        menu.add_command(label="编辑清单 / 重新导入…", command=self.edit_custom_disk)
        menu.add_separator()
        menu.add_command(label="更新索引", command=lambda: self.start_update("incr"))
        menu.add_command(label="重建所选索引…", command=lambda: self.start_update("full"))
        menu.add_command(label="重新关联…", command=self.claim_disk)
        menu.add_separator()
        self.expand_var = tk.BooleanVar(value=True)
        menu.add_command(label="导出清单（TXT 和 Word）…", command=self.export_disk)
        menu.add_checkbutton(label="清单包含文件明细", variable=self.expand_var)
        menu.add_command(label="导出所选索引（.db）…", command=self.export_disk_library)
        menu.add_separator()
        menu.add_command(label="移除索引源…", command=self.remove_disk)
        self.update_btn = ttk.Button(bar, compound="left", command=self._update_selected)
        self.update_btn.pack(side="right", padx=(0, 8))
        self.browse_btn = ttk.Button(bar, text="浏览目录", image=self.icons["tree"], compound="left",
                                     command=self.open_browser)
        self.browse_btn.pack(side="right", padx=(0, 8))

        box = ttk.Frame(panel)
        box.pack(fill="both", expand=True)
        tree = self.disk_tree = ttk.Treeview(box, columns=DISK_COLUMNS, show="tree headings",
                                            height=3, selectmode="browse")
        for col, width in DISK_WIDTHS.items():
            saved = self.disk_col_widths.get(col)
            try:
                width = max(40, int(saved)) if saved else width
            except (TypeError, ValueError):
                pass
            anchor = "w" if col == "#0" else "center"
            tree.heading(col, text="名称" if col == "#0" else DISK_HEADINGS[col], anchor=anchor)
            tree.column(col, width=width, anchor=anchor, stretch=False)
        _table(box, tree)
        tree.bind("<<TreeviewSelect>>", self._on_disk_select)
        tree.bind("<Double-1>", self._on_disk_double)
        tree.bind("<Return>", lambda e: self.open_browser() if tree.selection() else None)
        tree.bind("<Button-3>", self._on_disk_right_click)
        tree.bind("<Button-1>", self._on_disk_press, add="+")
        tree.bind("<ButtonRelease-1>", self._on_disk_release, add="+")
        tree.bind("<Leave>", lambda e: self._stop_row_marquee(), add="+")
        tree.bind("<Configure>", self._schedule_fit)
        self.disk_tip = _CellTip(tree, self._disk_cell_full)
        self.source_empty = ttk.Frame(box, padding=(12, 8))
        ttk.Label(self.source_empty, text="添加第一个索引源", style="Title.TLabel").pack()
        ttk.Label(self.source_empty, text="扫描本地文件名，或录入网盘目录。硬盘离线时也能搜索。",
                  style="Note.TLabel").pack(pady=(6, 16))
        starter = ttk.Frame(self.source_empty)
        starter.pack()
        for label, icon, command in (("添加硬盘", "disk", self.add_volume),
                                     ("添加目录", "folder", self.add_folder),
                                     ("新建清单", "cloud", self.add_custom_dialog)):
            ttk.Button(starter, text=label, image=self.icons[icon], compound="left",
                       command=command).pack(side="left", padx=7)

        area = self.extra_frame = ttk.Frame(self.manage_page, padding=(15, 11))
        area.grid(row=1, column=0, sticky="ew", pady=(14, 0))
        header = ttk.Frame(area)
        header.pack(fill="x")
        ttk.Label(header, text="附加库", style="Title.TLabel").pack(side="left")
        self.extra_note = ttk.Label(header, style="Note.TLabel", width=1)
        self.extra_note.pack(side="left", padx=14, fill="x", expand=True)
        ttk.Button(header, text="添加附加库", image=self.icons["add"], compound="left",
                   style="Link.TButton", command=self.add_library).pack(side="right")
        self.detach_btn = ttk.Button(header, text="移除附加库", command=self.remove_library)
        self.extra_browse = ttk.Button(header, text="浏览目录", command=lambda: self.open_browser(True))
        self.extra_area = ttk.Frame(area)
        tree = self.extra_tree = ttk.Treeview(self.extra_area, columns=("disks", "nodes", "path"),
                                             show="tree headings", selectmode="browse", height=2)
        for col, title, width in (("#0", "库名称", 255), ("disks", "索引源", 110),
                                  ("nodes", "条目数", 160), ("path", "库文件位置", 340)):
            anchor = "center" if col in ("disks", "nodes") else "w"
            tree.heading(col, text=title, anchor=anchor)
            tree.column(col, width=width, anchor=anchor, stretch=col in ("#0", "path"))
        _table(self.extra_area, tree)
        tree.bind("<<TreeviewSelect>>", self._extra_selection)
        tree.bind("<Double-1>", lambda e: self.open_browser(True) if tree.identify_row(e.y) else None)
        self.extra_tip = _CellTip(tree)

    def _build_results(self):
        tk, ttk = self.tk, self.ttk
        panel = self.results_page
        head = ttk.Frame(panel)
        head.pack(fill="x", pady=(0, 12))
        ttk.Label(head, text="搜索结果", style="Title.TLabel").pack(side="left")
        summary = ttk.Label(head, textvariable=self.count_var, style="Note.TLabel", width=1)
        summary.pack(side="left", padx=12, fill="x", expand=True)
        _Tooltip(summary, self.count_var.get)
        self.path_var = tk.StringVar()
        footer = ttk.Frame(panel)
        footer.pack(fill="x", side="bottom", pady=(12, 0))
        self.open_btn = ttk.Button(footer, text="打开所在位置", command=self.open_selected,
                                   image=self.icons["open"], compound="left")
        self.open_btn.pack(side="right")
        self.copy_btn = ttk.Button(footer, text="复制路径", command=self.copy_result,
                                   image=self.icons["copy"], compound="left")
        self.copy_btn.pack(side="right", padx=(10, 8))
        detail = ttk.Label(footer, textvariable=self.path_var, style="Note.TLabel", width=1)
        detail.pack(fill="x", expand=True, side="left")
        _Tooltip(detail, self.path_var.get)
        box = ttk.Frame(panel)
        box.pack(fill="both", expand=True)
        tree = self.res_tree = ttk.Treeview(box, columns=("disk", "where", "size", "time", "lib"),
                                            show="tree headings", selectmode="browse")
        for col, title, width, anchor in (
                ("#0", "名称", 208, "w"), ("disk", "索引源", 158, "w"),
                ("where", "所在目录", 220, "w"), ("size", "大小 / 文件数", 160, "center"),
                ("time", "修改时间", 165, "center"), ("lib", "来源库", 123, "w")):
            tree.heading(col, text=title, anchor=anchor)
            tree.column(col, width=width, anchor=anchor, stretch=col in ("#0", "where", "disk"))
        _table(box, tree)
        tree.tag_configure("stripe", background="#F8FAFD")
        self.res_tip = _CellTip(tree, self._res_cell_full)
        tree.bind("<<TreeviewSelect>>", self._result_selection)
        tree.bind("<Double-1>", lambda e: self.open_selected() if tree.identify_row(e.y) else None)
        tree.bind("<Return>", lambda e: self.open_selected())
        tree.bind("<Control-c>", lambda e: self.copy_result())
        self.result_empty = ttk.Label(box, style="Note.TLabel", anchor="center", wraplength=700)
        self._empty_results("输入文件名或目录名，按 Enter 搜索。")

    def _empty_results(self, note):
        self.res_tree.delete(*self.res_tree.get_children())
        self._results.clear()
        self._result_selection()
        self.result_empty.configure(text=note)
        self.result_empty.place(relx=.5, rely=.5, anchor="center")

    def _result_selection(self, event=None):
        sel = self.res_tree.selection()
        hit = self._results.get(sel[0]) if sel else None
        self.copy_btn.configure(state="normal" if hit else "disabled")
        self.open_btn.configure(state="normal" if hit and hit["online"] else "disabled")
        self.path_var.set(hit["path"] if hit else "选择一条结果可查看完整路径。")

    def copy_result(self):
        if self.res_tree.selection():
            self._result_selection()
            self.root.clipboard_clear()
            self.root.clipboard_append(self.path_var.get())
            self.status_var.set("已复制完整路径。")
        return "break"

    def _schedule_fit(self, event):
        if self._resize_timer is not None:
            self.root.after_cancel(self._resize_timer)
        self._resize_timer = self.root.after(70, self._fit_table)

    def _source_summary(self):
        self.source_note.configure(text=self.source_summary if self.root.winfo_width() >= 1120
                                   else self.source_compact)

    def _fit_table(self):
        self._source_summary()
        self._resize_timer = None
        self._autofit_disk_columns()
        self._refit_disk_texts()

    def _extra_selection(self, event=None):
        state = "normal" if self.extra_tree.selection() else "disabled"
        self.detach_btn.configure(state=state)
        self.extra_browse.configure(state=state)

    # -- 盘列表 ---------------------------------------------------------
    def refresh_disks(self):
        try:
            rows = self.db.disks()
        except Exception:
            self._log_err()
            self.status_var.set("无法刷新索引源，请检查主库是否可用。")
            return
        self._stop_row_marquee()
        self._end_edit(commit=False)
        keep = self.disk_tree.selection()
        self.disk_rows = {r["id"]: r for r in rows}
        self.disk_tree.delete(*self.disk_tree.get_children())
        self.cell_full = {}
        self.cell_tip = {}
        names = ["全部索引源"]
        scope_map: dict[str, tuple] = {}
        self.primary_labels = {}

        def add_scope(label, target):
            # 兼容不同磁盘同名、附加库重名、源名恰好为「全部索引源」的旧库。
            base = label
            number = 1
            while label == names[0] or label in scope_map:
                number += 1
                label = f"{base}（{number}）"
            names.append(label)
            scope_map[label] = target
            return label

        for r in rows:
            cloud = r.get("source_type") in _CLOUD_TYPES
            if cloud:
                total = r.get("custom_total_space") or "-"
                used = "-"
                free = r.get("custom_free_space") or "-"
            elif r.get("kind") == "volume" and r.get("total_bytes"):
                total = human_size(r.get("total_bytes"))
                used = human_size(r.get("used_bytes"))
                free = human_size(r.get("free_bytes"))
            else:
                total = used = free = "-"      # 普通文件夹不显示所在分区容量
            tag = "cloud" if cloud else ("offline" if not r["online"] else "")
            if not tag and self._backup_overdue(r.get("backup_date")):
                tag = "backup_old"
            iid = str(r["id"])
            raw = {
                "#0": r["name"],
                "state": r.get("state") or ("在线" if r["online"] else "未连接"),
                "updated": fmt_date(r.get("updated_ts")),
                "backup": r.get("backup_date") or "未记录",
                "total": total, "used": used, "free": free,
                "items": f"{r['total_nodes']:,}",
            }
            for col, val in raw.items():
                self.cell_full[(iid, col)] = str(val)
                self.cell_tip[(iid, col)] = str(val)
            # 「上次更新」列只显示日期，悬停给出精确到分钟的时间
            self.cell_tip[(iid, "updated")] = fmt_stamp(r.get("updated_ts"))
            self.disk_tree.insert(
                "", "end", iid=iid, text=self._fit_text(raw["#0"], "#0"),
                image=self.icons["cloud" if cloud else "folder" if r["kind"] == "folder" else "disk"],
                values=tuple(self._fit_text(raw[c], c) for c in DISK_COLUMNS),
                tags=(tag, "stripe") if len(names) % 2 == 0 else (tag,))
            self.primary_labels[r["id"]] = add_scope(r["name"], ("p", r["id"]))
        try:
            self.disk_tree.tag_configure("stripe", background="#F8FAFD")
            self.disk_tree.tag_configure("offline", foreground="#935512")
            self.disk_tree.tag_configure("cloud", foreground="#2F6FB5")
            self.disk_tree.tag_configure("backup_old", foreground="#D97706")
        except Exception:
            pass
        # 没手动拖过的列按内容自动加宽；再按新宽度把每格文本重新截断/还原
        self._autofit_disk_columns()
        self._refit_disk_texts()
        for iid in keep:
            if iid in self.disk_tree.get_children():
                self.disk_tree.selection_set(iid)
        if self.view == "manage" and self.disk_tree.selection():
            self._start_row_marquee()
        # 附加库的每块盘也能单独作为检索范围，标成「库名 / 盘名」，避免和当前库重名
        for idx, src in enumerate(self.extra, start=1):
            for d in src["disks"].values():
                label = f"{src['name']} / {d['name']}"
                add_scope(label, ("x", idx, d["id"]))
        self.scope_box.configure(values=names)
        if self.scope_box.get() not in names:
            self.scope_box.set(names[0])
        self.lib_scope = scope_map
        self.refresh_extra()
        if self.browser:
            self.browser.reload()
        hint = self._db_where()
        if self.db_auto and "改放本地" in db_path_note():
            hint += "（已退回本地）"
        offline = [r for r in rows
                   if not r["online"] and r.get("source_type") not in _CLOUD_TYPES]
        nodes = sum(r["total_nodes"] or 0 for r in rows)
        note = f"{len(rows)} 个来源   ·   {nodes:,} 条记录"
        if offline:
            note += f"   ·   {len(offline)} 个未连接"
        self.source_summary = note if rows else ""
        self.source_compact = f"{len(rows)} 个来源  ·  {nodes:,} 条记录" if rows else ""
        self._source_summary()
        if rows:
            self.source_empty.place_forget()
        else:
            self.source_empty.place(relx=.5, rely=.55, anchor="center")
        self._source_actions()
        self.db_label.configure(text=f"主库大小  {human_size(self.db.db_size())}")
        self.status_var.set("主" + hint)

    def refresh_extra(self):
        keep = self.extra_tree.selection()
        self.extra_tree.delete(*self.extra_tree.get_children())
        for i, src in enumerate(self.extra):
            self.extra_tree.insert(
                "", "end", iid=str(i), text=src["name"], image=self.icons["db"],
                values=(src["disk_count"], f"{src['nodes']:,}", src["path"]))
        if self.extra:
            self.extra_note.configure(text=f"{len(self.extra)} 个库   ·   只读，参与搜索与查重")
            self.extra_area.pack(fill="x", pady=(9, 0))
            self.extra_tree.configure(height=min(3, len(self.extra)))
            self.detach_btn.pack(side="right", padx=(8, 6))
            self.extra_browse.pack(side="right")
            if keep and self.extra_tree.exists(keep[0]):
                self.extra_tree.selection_set(keep[0])
        else:
            self.extra_note.configure(text="添加其他 .db 索引库，只读搜索，不替换主库。")
            self.extra_area.pack_forget()
            self.detach_btn.pack_forget()
            self.extra_browse.pack_forget()
        self._extra_selection()

    def _sources(self) -> list[dict]:
        """当前库 + 所有附加库，按 iid 里的序号排好。"""
        out = [{"idx": 0, "name": "当前库", "db": self.db,
                "disks": self.disk_rows, "primary": True}]
        for i, src in enumerate(self.extra, start=1):
            out.append({"idx": i, "name": src["name"], "db": src["db"],
                        "disks": src["disks"], "primary": False})
        return out

    def _source_by_scope(self, target) -> dict | None:
        if target[0] == "p":
            return self._sources()[0]
        idx = target[1]
        if 1 <= idx <= len(self.extra):
            src = self.extra[idx - 1]
            return {"idx": idx, "name": src["name"], "db": src["db"],
                    "disks": src["disks"], "primary": False}
        return None

    def _db_where(self) -> str:
        """库路径尽量显示成相对路径，一眼看出是不是软件旁边那个。"""
        try:
            rel = os.path.relpath(self.db.path, app_dir())
        except ValueError:
            rel = ""
        if rel and not rel.startswith(".."):
            return "库：." + os.sep + rel
        return "库：" + self.db.path

    def _selected_disk(self):
        sel = self.disk_tree.selection()
        if not sel:
            return None
        return self.disk_rows.get(int(sel[0]))

    def _on_disk_select(self, event=None):
        disk = self._selected_disk()
        did = disk["id"] if disk else None
        if disk and self._selected_id != did:
            self.scope_box.set(self.primary_labels[did])
        self._selected_id = did
        self._source_actions()
        if self._edit_widget is None and self.view == "manage":
            self._start_row_marquee()

    def _source_actions(self):
        disk = self._selected_disk()
        cloud = bool(disk and disk["source_type"] in _CLOUD_TYPES)
        online = bool(disk and disk["online"])
        busy = self._scan_active or bool(self.dedupe_win and self.dedupe_win.recalculating)
        if cloud:
            label, icon = "编辑清单", "edit"
        elif disk and not online:
            label, icon = "重新关联", "refresh"
        else:
            label, icon = "更新索引", "refresh"
        self.update_btn.configure(text=label, image=self.icons[icon],
                                  state="normal" if disk and not busy else "disabled")
        self.add_btn.configure(state="disabled" if busy else "normal")
        self.browse_btn.configure(state="normal" if disk else "disabled")
        self.more_btn.configure(state="normal" if disk else "disabled")
        for text, allowed in (
                ("重命名…", True), ("设置备份日期…", True), ("修改空间…", cloud),
                ("编辑清单 / 重新导入…", cloud), ("更新索引", online),
                ("重建所选索引…", online), ("重新关联…", not cloud and not online),
                ("移除索引源…", True)):
            self.disk_menu.entryconfigure(text, state="normal" if allowed and not busy else "disabled")
        self.disk_menu.entryconfigure("清单包含文件明细", state="disabled" if cloud else "normal")
        for text in ("导出便携库…", "切换主库…"):
            self.library_menu.entryconfigure(text, state="disabled" if busy else "normal")

    def _update_selected(self):
        disk = self._selected_disk()
        if disk and not disk["online"] and disk["source_type"] not in _CLOUD_TYPES:
            self.claim_disk()
        else:
            self.start_update("incr")

    def _scan_controls(self, active):
        self._scan_active = active
        if active:
            self.db_label.pack_forget()
            self.cancel_btn.configure(state="normal")
            self.cancel_btn.pack(side="right")
            self.progress.pack(side="right", padx=12)
            self.progress.start(12)
        else:
            self.progress.stop()
            self.progress.pack_forget()
            self.cancel_btn.pack_forget()
            self.db_label.pack(side="right", padx=(10, 0))
        self._source_actions()

    # -- 长文本显示：自适应列宽 + 省略号 + 悬停提示 + 选中行滚动 ------------
    def _tree_fonts(self):
        """Treeview 正文 / 表头字体，用来量像素宽度。"""
        if self._fonts_cache is None:
            import tkinter.font as tkfont
            try:
                base = self.ttk.Style(self.root).lookup("Treeview", "font")
                f = (tkfont.Font(root=self.root, font=base) if base
                     else tkfont.Font(root=self.root, family="微软雅黑", size=9))
            except Exception:
                f = tkfont.Font(root=self.root, family="微软雅黑", size=9)
            try:
                fb = tkfont.Font(root=self.root, family=f.cget("family"),
                                 size=f.cget("size"), weight="bold")
            except Exception:
                fb = f
            self._fonts_cache = (f, fb)
        return self._fonts_cache

    @staticmethod
    def _col_name(disp):
        """identify_column 给的是 '#3' 这种显示列号，换成列名。"""
        if not disp:
            return None
        if disp == "#0":
            return "#0"
        try:
            idx = int(disp[1:]) - 1
        except (TypeError, ValueError):
            return None
        return DISK_COLUMNS[idx] if 0 <= idx < len(DISK_COLUMNS) else None

    def _fit_text(self, text, col):
        """按当前列宽把文本截成带省略号的样子（完整值在 cell_full 里）。"""
        text = "" if text is None else str(text)
        try:
            f, _ = self._tree_fonts()
            width = int(self.disk_tree.column(col)["width"]) - (36 if col == "#0" else 12)
        except Exception:
            return text
        if f.measure(text) <= width:
            return text
        if width <= 24:
            return "…"
        lo, hi = 0, len(text)
        while lo < hi:
            mid = (lo + hi + 1) // 2
            if f.measure(text[:mid] + "…") <= width:
                lo = mid
            else:
                hi = mid - 1
        return (text[:lo] + "…") if lo > 0 else "…"

    def _disk_cell_full(self, iid, disp):
        col = self._col_name(disp)
        if not col:
            return None
        return self.cell_tip.get((iid, col)) or self.cell_full.get((iid, col))

    def _res_cell_full(self, iid, disp):
        try:
            if disp == "#0":
                return self.res_tree.item(iid, "text")
            vals = self.res_tree.item(iid, "values")
            idx = int(disp[1:]) - 1
            return vals[idx] if 0 <= idx < len(vals) else None
        except Exception:
            return None

    def _autofit_disk_columns(self, only=None, force=False):
        """按「表头 + 内容」定列宽，并控制在表格可用宽度之内。

        手动拖过的列（locked）保持不动；only 指定时只调那几列（双击分隔线用，
        此时不受预算限制，可能出现横向滚动条）。超出预算时各列按比例压缩到
        「表头刚好放得下」的最小宽度，压缩后仍放不下的内容靠省略号 + 悬停/滚动看全。
        """
        try:
            f, fb = self._tree_fonts()
            avail = int(self.disk_tree.winfo_width()) - 6
        except Exception:
            return
        if avail < 200:
            avail = max(900, self.root.winfo_width() - 70)
        caps = {"#0": 480, "state": 112, "items": 140}
        cols = ("#0",) + DISK_COLUMNS
        if force:
            for c in (only or ()):
                self.disk_col_locked.discard(c)
        need: dict[str, int | None] = {}
        for col in cols:
            head = str(self.disk_tree.heading(col).get("text") or "")
            if only is not None and col not in only:
                need[col] = None
                continue
            if col in self.disk_col_locked:
                need[col] = None
                continue
            n = fb.measure(head) + 20
            for iid in self.disk_tree.get_children():
                full = self.cell_full.get((iid, col))
                if full is not None:
                    n = max(n, f.measure(str(full)) + (44 if col == "#0" else 22))
            need[col] = max(DISK_WIDTHS[col], min(n, caps.get(col, 170)))
        free_cols = [c for c in cols if need[c] is not None]
        if not free_cols:
            return
        if only is None:
            locked_w = sum(int(self.disk_tree.column(c)["width"])
                           for c in cols if need[c] is None)
            budget = max(200, avail - locked_w)
            total = sum(need[c] for c in free_cols)
            if total > budget:
                # 每列最多压回「默认宽度」，保证都还看得清；实在放不下就出横向滚动条
                floor = {c: min(need[c], DISK_WIDTHS[c]) for c in free_cols}
                room = sum(need[c] - floor[c] for c in free_cols)
                ratio = min(1.0, (total - budget) / room) if room > 0 else 0.0
                for c in free_cols:
                    need[c] = int(round(need[c] - (need[c] - floor[c]) * ratio))
                # 压回默认后通常只剩几像素：从最宽的列里各扣一点，避免冒出横向滚动条
                extra = sum(need[c] for c in free_cols) - budget
                for c in sorted(free_cols, key=lambda x: -need[x]):
                    if extra <= 0:
                        break
                    cut = min(extra, max(0, need[c] - 40))
                    need[c] -= cut
                    extra -= cut
            elif "#0" in free_cols and total < budget:
                # 多出的宽度优先留给名称，并让日期和容量列保留间距。
                pad = min(52, (budget - total) // (len(free_cols) + 5))
                for c in free_cols:
                    if c != "#0":
                        need[c] += pad
                need["#0"] += budget - sum(need[c] for c in free_cols)
        for c in free_cols:
            try:
                self.disk_tree.column(c, width=max(40, int(need[c])))
            except Exception:
                pass

    def _apply_row_texts(self, iid, overrides=None):
        """按当前列宽重排某一行；overrides 用来放滚动中的临时文本。"""
        try:
            vals = list(self.disk_tree.item(iid, "values"))
        except Exception:
            return
        over = overrides or {}
        out = []
        for idx, col in enumerate(DISK_COLUMNS):
            full = self.cell_full.get((iid, col), vals[idx] if idx < len(vals) else "")
            out.append(over[col] if col in over else self._fit_text(full, col))
        name = over["#0"] if "#0" in over else self._fit_text(
            self.cell_full.get((iid, "#0"), ""), "#0")
        try:
            self.disk_tree.item(iid, text=name, values=tuple(out))
        except Exception:
            pass

    def _refit_disk_texts(self):
        for iid in self.disk_tree.get_children():
            self._apply_row_texts(iid)

    def _on_disk_press(self, event):
        self._col_press = None
        try:
            region = self.disk_tree.identify_region(event.x, event.y)
        except Exception:
            return
        if region in ("cell", "tree"):
            iid = self.disk_tree.identify_row(event.y)
            if iid and int(iid) == self._selected_id:
                self.scope_box.set(self.primary_labels[int(iid)])
        if region in ("separator", "heading"):
            self._col_press = (event.x,
                               self.disk_tree.identify_column(event.x - 4),
                               self.disk_tree.identify_column(event.x + 4))

    def _on_disk_release(self, event):
        press, self._col_press = self._col_press, None
        if not press or abs(event.x - press[0]) < 3:
            return                      # 只是点了一下表头，没拖动
        for disp in {press[1], press[2]}:
            col = self._col_name(disp)
            if col:
                self.disk_col_locked.add(col)   # 用户拖过的列，以后不再自动改
        self._refit_disk_texts()

    # -- 选中行文字滚动（来回滑动，鼠标移开或换行即停） -------------------
    def _start_row_marquee(self):
        self._stop_row_marquee()
        sel = self.disk_tree.selection()
        if not sel:
            return
        iid = sel[0]
        try:
            f, _ = self._tree_fonts()
        except Exception:
            return
        cols = []
        for col in ("#0",) + DISK_COLUMNS:
            full = str(self.cell_full.get((iid, col), ""))
            try:
                width = int(self.disk_tree.column(col)["width"]) - (36 if col == "#0" else 12)
            except Exception:
                continue
            if full and f.measure(full) > width:
                cols.append(col)
        if not cols:
            return
        self._marquee = {"iid": iid, "cols": cols, "fit": {}, "off": {}, "dir": {}}
        for c in cols:
            self._marquee["off"][c] = 0
            self._marquee["dir"][c] = 1
        self._marquee_tick()

    def _marquee_tick(self):
        m = self._marquee
        if not m:
            return
        iid = m["iid"]
        try:
            sel = self.disk_tree.selection()
            alive = iid in self.disk_tree.get_children()
        except Exception:
            sel, alive = (), False
        if not alive or not sel or sel[0] != iid:
            self._stop_row_marquee()
            return
        try:
            f, _ = self._tree_fonts()
        except Exception:
            self._stop_row_marquee()
            return
        over = {}
        for c in m["cols"]:
            full = str(self.cell_full.get((iid, c), ""))
            try:
                width = int(self.disk_tree.column(c)["width"]) - (36 if c == "#0" else 12)
            except Exception:
                continue
            if not full or f.measure(full) <= width or width <= 24:
                continue
            n = m["fit"].get(c)
            if not n:
                lo, hi = 0, len(full)
                while lo < hi:
                    mid = (lo + hi + 1) // 2
                    if f.measure(full[:mid]) <= width:
                        lo = mid
                    else:
                        hi = mid - 1
                n = max(1, lo)
                m["fit"][c] = n
            span = len(full) - n
            if span <= 0:
                continue
            off, direction = m["off"][c], m["dir"][c]
            if off >= span:
                direction = -1
            elif off <= 0:
                direction = 1
            off = max(0, min(span, off + direction))
            m["off"][c], m["dir"][c] = off, direction
            over[c] = full[off:off + n]
        if over:
            self._apply_row_texts(iid, over)
        try:
            self._marquee_id = self.root.after(230, self._marquee_tick)
        except Exception:
            self._marquee_id = None

    def _stop_row_marquee(self):
        if self._marquee_id:
            try:
                self.root.after_cancel(self._marquee_id)
            except Exception:
                pass
            self._marquee_id = None
        m, self._marquee = self._marquee, None
        if m:
            iid = m["iid"]
            try:
                if iid in self.disk_tree.get_children():
                    self._apply_row_texts(iid)     # 还原成静态截断文本
            except Exception:
                pass

    # -- 设置读写 / 备份日期 ---------------------------------------
    @staticmethod
    def _load_json(path: str, default):
        try:
            with open(path, encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return default

    @staticmethod
    def _save_json(path: str, data) -> None:
        directory = os.path.dirname(os.path.abspath(path))
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=directory,
                                         delete=False) as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        os.replace(f.name, path)

    def save_comparison_setting(self, parent, key, items):
        from tkinter import messagebox
        settings = dict(self.dedupe_settings, **{key: items})
        try:
            self._save_json(self.dedupe_settings_path, settings)
        except OSError as exc:
            messagebox.showerror("设置未保存", str(exc), parent=parent)
            return False
        self.dedupe_settings = settings
        setattr(self, key, items)
        return True

    @staticmethod
    def _backup_overdue(value) -> bool:
        if not value:
            return False
        try:
            d = datetime.date.fromisoformat(str(value))
        except (ValueError, TypeError):
            return False
        return (datetime.date.today() - d).days > BACKUP_WARN_DAYS

    def _on_disk_double(self, event):
        region = self.disk_tree.identify_region(event.x, event.y)
        if region == "separator":
            # 双击列分隔线：强制这一列按内容自适应（并解除它的手动锁定）
            col = (self._col_name(self.disk_tree.identify_column(event.x - 4))
                   or self._col_name(self.disk_tree.identify_column(event.x + 4)))
            if col:
                self._autofit_disk_columns(only={col}, force=True)
                self._refit_disk_texts()
                self.status_var.set("这一列已按内容自动调宽；手动拖动过的列会被记住。")
            return "break"
        if region not in ("cell", "tree"):
            return
        iid = self.disk_tree.identify_row(event.y)
        if not iid:
            return
        disp = self.disk_tree.identify_column(event.x)
        self.disk_tree.selection_set(iid)
        d = self.disk_rows.get(int(iid))
        cloud = bool(d and d.get("source_type") in _CLOUD_TYPES)
        # 显示列号：#0 名称 / #3 备份日期 / #4 总空间 / #6 剩余 / #7 条目
        if disp == "#3":
            self.edit_backup_date()
        elif disp == "#0":
            self._begin_edit(iid, "#0")
        elif cloud and disp in ("#4", "#6"):
            self._begin_edit(iid, self._col_name(disp))
        elif cloud and disp == "#7":
            self.edit_custom_disk()
        else:
            return
        return "break"

    # -- 双击就地编辑：名称（全部）/ 总空间、剩余空间（网盘/自定义） ------------
    def _begin_edit(self, iid, col):
        """在单元格位置盖一个输入框：回车或点别处保存，Esc 取消。"""
        if self._index_busy():
            return
        self._stop_row_marquee()
        try:
            self.disk_tip._hide()
        except Exception:
            pass
        bbox = self.disk_tree.bbox(iid, col)
        if not bbox:
            self.status_var.set("这一格不在可见范围内，先把列表滚动到它再双击。")
            return
        self._end_edit(commit=False)
        x, y, w, h = bbox
        var = self.tk.StringVar(value=self.cell_full.get((iid, col), ""))
        entry = self.ttk.Entry(self.disk_tree, textvariable=var,
                               font=("微软雅黑", 9), width=1)
        entry.place(x=x, y=y, width=max(w, 260), height=h)
        self._edit_widget = {"iid": iid, "col": col, "var": var, "entry": entry}
        entry.focus_set()
        entry.select_range(0, "end")
        entry.bind("<Return>", lambda e: self._end_edit(True))
        entry.bind("<Escape>", lambda e: self._end_edit(False))
        entry.bind("<FocusOut>", lambda e: self._end_edit(True))

    def _end_edit(self, commit=True):
        st, self._edit_widget = self._edit_widget, None
        if st is None:
            return
        value = st["var"].get().strip()
        try:
            st["entry"].destroy()
        except Exception:
            pass
        if not commit:
            return
        iid, col = st["iid"], st["col"]
        if value == self.cell_full.get((iid, col), ""):
            return                      # 没改
        d = self.disk_rows.get(int(iid))
        if d is None:
            return
        try:
            if col == "#0":
                old = self.db.rename_disk(d["id"], value)
                note = f"已将「{old}」重命名为「{value}」。"
            else:
                total = value if col == "total" else d.get("custom_total_space")
                free = value if col == "free" else d.get("custom_free_space")
                self.db.set_custom_space(d["id"], total, free)
                note = f"已更新「{d['name']}」的容量信息。"
        except Exception as exc:
            from tkinter import messagebox
            messagebox.showerror("修改失败", _error_note(exc))
            return
        self.refresh_disks()
        if col == "#0":
            self.scope_box.set(self.primary_labels[d["id"]])
            self._invalidate_results()
        self.status_var.set(note)
        if iid in self.disk_tree.get_children():
            self.disk_tree.selection_set(iid)

    def rename_selected(self):
        sel = self.disk_tree.selection()
        if sel:
            self._begin_edit(sel[0], "#0")

    def edit_space_selected(self):
        sel = self.disk_tree.selection()
        if sel:
            self._begin_edit(sel[0], "total")

    def _on_disk_right_click(self, event):
        iid = self.disk_tree.identify_row(event.y)
        if not iid:
            return
        self.disk_tree.selection_set(iid)
        self._on_disk_select()
        try:
            self.disk_menu.tk_popup(event.x_root, event.y_root)
        finally:
            self.disk_menu.grab_release()

    def edit_backup_date(self):
        """轻量日期选择器 + 设为今天 + 清空。只改库里一个日期字段。"""
        if self._index_busy():
            return
        import calendar
        from tkinter import messagebox
        d = self._selected_disk()
        if not d:
            messagebox.showinfo(APP_NAME, "请先选择索引源。")
            return
        tk, ttk = self.tk, self.ttk
        top = tk.Toplevel(self.root)
        top.title("设置备份日期")
        top.transient(self.root)
        top.grab_set()
        top.resizable(False, False)
        f = ttk.Frame(top, padding=(16, 12))
        f.pack(fill="both", expand=True)
        ttk.Label(f, text=_ellipsize(self._tree_fonts()[1], d["name"], 405),
                  style="Title.TLabel").pack(anchor="w")
        ttk.Label(f, foreground="#5B6674",
                  text=f"手动记录最后一次备份；超过 {BACKUP_WARN_DAYS} 天会标橙提醒。").pack(
                      anchor="w", pady=(2, 10))

        cur = str(d.get("backup_date") or "")
        try:
            cur_date = datetime.date.fromisoformat(cur)
        except (ValueError, TypeError):
            cur_date = None
        today = datetime.date.today()
        date_var = tk.StringVar(value=cur)
        view = {"y": (cur_date or today).year, "m": (cur_date or today).month}

        line = ttk.Frame(f)
        line.pack(fill="x", pady=(0, 8))
        ttk.Label(line, text="日期").pack(side="left")
        ttk.Entry(line, textvariable=date_var, width=14).pack(side="left", padx=(6, 0))
        ttk.Label(line, text="YYYY-MM-DD", foreground="#8A94A6").pack(
            side="left", padx=(6, 0))

        grid = ttk.Frame(f)
        grid.pack(anchor="center", pady=(0, 8))

        def render():
            for w in grid.winfo_children():
                w.destroy()
            head = ttk.Frame(grid)
            head.grid(row=0, column=0, columnspan=7, pady=(0, 4))
            ttk.Button(head, text="‹", width=3, command=lambda: move(-1)).pack(side="left")
            ttk.Label(head, text=f"{view['y']} 年 {view['m']} 月",
                      width=14, anchor="center").pack(side="left")
            ttk.Button(head, text="›", width=3, command=lambda: move(1)).pack(side="left")
            for i, name in enumerate("一二三四五六日"):
                ttk.Label(grid, text=name, width=4, anchor="center",
                          foreground="#8A94A6").grid(row=1, column=i)
            for r, week in enumerate(calendar.monthcalendar(view["y"], view["m"]), start=2):
                for c, day in enumerate(week):
                    if not day:
                        continue
                    txt = f"{view['y']:04d}-{view['m']:02d}-{day:02d}"
                    style = "Primary.TButton" if txt == date_var.get() else "TButton"
                    ttk.Button(grid, text=str(day), width=4,
                               style=style,
                               command=lambda t=txt: pick(t)).grid(
                                   row=r, column=c, padx=1, pady=1)

        def move(delta):
            m = view["m"] + delta
            if m < 1:
                view["y"], view["m"] = view["y"] - 1, 12
            elif m > 12:
                view["y"], view["m"] = view["y"] + 1, 1
            else:
                view["m"] = m
            render()

        def pick(txt):
            date_var.set(txt)
            render()

        render()

        def commit(value):
            try:
                self.db.set_backup_date(d["id"], value)
            except sqlite3.Error as exc:
                messagebox.showerror("无法保存备份日期", _error_note(exc), parent=top)
                return
            top.destroy()
            self.refresh_disks()
            self.status_var.set(
                f"「{d['name']}」的备份日期已设为 {value or '未记录'}。")

        def save():
            val = date_var.get().strip()
            if not val:
                commit(None)
                return
            try:
                if datetime.date.fromisoformat(val).isoformat() != val:
                    raise ValueError
            except ValueError:
                messagebox.showwarning("日期格式有误", "请输入有效日期，格式为 YYYY-MM-DD，例如 2026-12-04。",
                                       parent=top)
                return
            commit(val)

        row = ttk.Frame(f)
        row.pack(fill="x")
        def today_date():
            view.update(y=today.year, m=today.month)
            pick(today.isoformat())

        ttk.Button(row, text="清空", command=lambda: pick("")).pack(side="left")
        ttk.Button(row, text="设为今天", command=today_date).pack(side="left", padx=(6, 0))
        ttk.Button(row, text="保存", style="Primary.TButton", command=save).pack(side="right")
        ttk.Button(row, text="取消", command=top.destroy).pack(side="right", padx=(0, 6))
        top.bind("<Escape>", lambda e: top.destroy())

    # -- 添加盘 ---------------------------------------------------------
    def add_volume(self):
        from tkinter import filedialog
        path = filedialog.askdirectory(title="选择要加入索引库的硬盘（选到盘根即可）")
        if not path:
            return
        self._add_path(path)

    def add_folder(self):
        from tkinter import filedialog
        path = filedialog.askdirectory(title="选择要加入索引库的目录")
        if not path:
            return
        self._add_path(path)

    def _add_path(self, path):
        if self._index_busy():
            return
        from tkinter import messagebox, simpledialog
        try:
            meta = self.db.identify(path)
        except OSError as exc:
            messagebox.showerror(APP_NAME, f"无法读取设备信息，请确认路径可用：\n{exc}")
            return
        default = meta["default_name"]
        name = simpledialog.askstring(APP_NAME, "请输入索引源名称：",
                                      initialvalue=default, parent=self.root)
        if name is None:
            return
        name = name.strip() or default
        try:
            disk_id, created = self.db.add_disk(name, path)
        except (OSError, sqlite3.Error) as exc:
            messagebox.showerror("无法添加索引源", _error_note(exc))
            return
        if not created:
            self.refresh_disks()
            self.disk_tree.selection_set(str(disk_id))
            self.disk_tree.see(str(disk_id))
            self.status_var.set("该位置已收录，已定位到对应索引源。")
            return
        self.refresh_disks()
        self.disk_tree.selection_set(str(disk_id))
        self.disk_tree.see(str(disk_id))
        self._start_scan(disk_id, path, "full")

    # -- 网盘 / 自定义清单 -----------------------------------------
    def add_custom_dialog(self):
        self._custom_dialog(None)

    def edit_custom_disk(self):
        from tkinter import messagebox
        d = self._selected_disk()
        if not d or d.get("source_type") not in _CLOUD_TYPES:
            messagebox.showinfo(APP_NAME, "请选择要编辑的网盘或自定义清单。")
            return
        self._custom_dialog(d)

    def _dialog_geometry(self, top, width, height):
        """弹窗尺寸按屏幕来定，并居中到主窗口上：屏幕小或系统缩放大时自动缩小，不出屏。"""
        try:
            sw, sh = top.winfo_screenwidth(), top.winfo_screenheight()
            w = max(640, min(width, sw - 60))
            h = max(380, min(height, sh - 110))
            px = self.root.winfo_rootx() + (self.root.winfo_width() - w) // 2
            py = self.root.winfo_rooty() + (self.root.winfo_height() - h) // 2
            top.geometry(f"{w}x{h}+{max(0, min(px, sw - w))}+{max(0, min(py, sh - h))}")
            top.minsize(640, 380)
        except Exception:
            top.geometry(f"{width}x{height}")

    def _custom_dialog(self, existing):
        if self._index_busy():
            return
        try:
            outline = self.db.custom_outline(existing["id"]) if existing else ""
        except (ValueError, sqlite3.Error) as exc:
            from tkinter import messagebox
            messagebox.showerror(APP_NAME, f"无法读取原清单：{exc}", parent=self.root)
            return
        return CustomListDialog(self, existing, outline)

    def _index_busy(self):
        """后台写库期间，搜索和目录浏览可用，避免界面线程在写锁上等待。"""
        if self.worker and self.worker.is_alive():
            self.status_var.set("正在更新索引或重算目录，请完成后再修改。现在可以搜索或浏览目录。")
            self.root.bell()
            return True
        return False

    # -- 更新 / 移除 -----------------------------------------------------
    def start_update(self, mode: str):
        if self._index_busy():
            return
        from tkinter import messagebox
        d = self._selected_disk()
        if not d:
            messagebox.showinfo(APP_NAME, "请先选择需要更新的索引源。")
            return
        if d.get("source_type") in _CLOUD_TYPES:
            self.edit_custom_disk()
            return
        if not d["online"]:
            messagebox.showwarning(APP_NAME, f"「{d['name']}」未连接。请连接设备后再更新索引。")
            return
        if mode == "full":
            if not messagebox.askyesno("重建所选索引",
                    f"重新扫描「{d['name']}」的所有目录和文件？\n\n"
                    "完成后将替换该来源的索引。仅同步近期变化，请选择「更新索引」。", default="no"):
                return
        self._start_scan(d["id"], d["resolved_root"], mode)

    def remove_disk(self):
        if self._index_busy():
            return
        from tkinter import messagebox
        d = self._selected_disk()
        if not d:
            return
        impact = ("手动录入的目录将从主库中删除。需要保留时，请先导出可编辑 TXT。"
                  if d["source_type"] in _CLOUD_TYPES else "将移除主库中的索引记录，磁盘上的文件不受影响。")
        if not messagebox.askyesno("移除索引源", f"确认移除「{d['name']}」？\n\n{impact}", default="no"):
            return
        try:
            self.db.delete_disk(d["id"])
        except sqlite3.Error as exc:
            messagebox.showerror("无法移除索引源", _error_note(exc))
            return
        self.refresh_disks()
        self.clear_search()
        self.status_var.set(f"已移除索引源「{d['name']}」。")

    # -- 扫描 -----------------------------------------------------------
    def _start_scan(self, disk_id: int, path: str, mode: str):
        if self.worker is not None and self.worker.is_alive():
            from tkinter import messagebox
            messagebox.showinfo(APP_NAME, "已有扫描任务正在运行，请等待完成。")
            return
        self.cancel_event.clear()
        self._scan_controls(True)
        self.status_var.set("正在准备扫描…")
        self.worker = threading.Thread(
            target=self._scan_job, args=(disk_id, path, mode), daemon=True)
        self.worker.start()

    def _scan_job(self, disk_id: int, path: str, mode: str):
        last = [0.0]

        def progress(counters, current):
            now = time.time()
            if now - last[0] > 0.15:
                last[0] = now
                self.q.put(("progress", counters["dirs"], counters["files"], current))

        try:
            db = IndexDB(self.db.path, initialized=True)
            with closing(db.con):
                result = db.scan(disk_id, path, mode, progress=progress, cancel=self.cancel_event)
            self.q.put(("done", disk_id, mode, result))
        except ScanCancelled:
            self.q.put(("cancelled",))
        except Exception as exc:
            self.q.put(("error", _error_note(exc)))

    def stop_scan(self):
        if self.worker is not None and self.worker.is_alive():
            self.cancel_event.set()
            self.cancel_btn.configure(state="disabled")
            self.status_var.set("正在取消扫描，保留原索引…")

    def _poll_queue(self):
        from tkinter import messagebox
        try:
            while True:
                msg = self.q.get_nowait()
                tag = msg[0]
                if tag == "progress":
                    _, dirs, files, path = msg
                    self.status_var.set(
                        f"扫描中：文件夹 {dirs:,}　文件 {files:,}　→ {self._short(path)}")
                elif tag == "done":
                    _, disk_id, mode, result = msg
                    self._scan_controls(False)
                    self.refresh_disks()
                    self._invalidate_results()
                    self.status_var.set(
                        f"扫描完成（{'增量' if mode == 'incr' else '全量'}）："
                        f"文件夹 {result['dirs']:,}　文件 {result['files']:,}　"
                        f"耗时 {result['elapsed']:.1f} 秒　·　库 {human_size(self.db.db_size())}")
                elif tag == "cancelled":
                    self._scan_controls(False)
                    self.status_var.set("已取消扫描，保留原索引。")
                elif tag == "error":
                    self._scan_controls(False)
                    messagebox.showerror(APP_NAME, "扫描失败：\n" + msg[1][-800:])
                    self.status_var.set("扫描失败，旧索引未改动。")
        except queue.Empty:
            pass
        self.queue_timer = self.root.after(150, self._poll_queue)

    # -- 搜索 -----------------------------------------------------------
    def do_search(self):
        keyword = self.search_var.get().strip()
        if not keyword:
            self.status_var.set("请输入文件名或目录名。")
            self._focus_search()
            return
        self._show_view("results")
        target = self.lib_scope.get(self.scope_box.get())
        t0 = time.time()
        self.root.configure(cursor="watch")
        self.root.update_idletasks()
        hits: list[dict] = []
        bad_libs = 0
        try:
            if target is None:
                for src in self._sources():
                    try:
                        for r in src["db"].search(keyword, limit=RESULT_LIMIT):
                            hits.append(self._pack_hit(src, r))
                    except Exception:
                        # 附加库文件被挪走/删掉了：跳过它，别让整次搜索白跑
                        if src["primary"]:
                            raise
                        bad_libs += 1
            else:
                src = self._source_by_scope(target)
                if src is not None:
                    disk_id = target[-1]
                    for r in src["db"].search(keyword, disk_id=disk_id, limit=RESULT_LIMIT):
                        hits.append(self._pack_hit(src, r))
        except Exception as exc:
            self._log_err()
            self.count_var.set("搜索失败")
            note = _error_note(exc)
            self.status_var.set(f"无法搜索「{self.scope_box.get()}」。{note}")
            self._empty_results(note)
            return
        finally:
            self.root.configure(cursor="")
        hits.sort(key=lambda h: (-h["is_dir"], -(h["size"] or 0), h["name"].casefold()))
        hits = hits[:RESULT_LIMIT]
        self.res_tree.delete(*self.res_tree.get_children())
        self._results = {hit["iid"]: hit for hit in hits}
        for i, h in enumerate(hits):
            self.res_tree.insert("", "end", iid=h["iid"], text=h["name"],
                                 image=self.icons["folder" if h["is_dir"] else "file"],
                                 tags=("stripe",) if i % 2 else (),
                                 values=(h["disk_label"], h["rel_dir"], h["size_txt"],
                                         h["time_txt"], _library_label(h["lib_name"])))
        if hits:
            self.result_empty.place_forget()
            first = hits[0]["iid"]
            self.res_tree.selection_set(first)
            self.res_tree.focus(first)
            self.res_tree.see(first)
            self._result_selection()
        elif bad_libs:
            self._empty_results("可用的索引库中未找到匹配项。请检查附加库的文件位置后重试。")
        else:
            self._empty_results("未找到匹配项。请缩短关键词或将搜索范围改为「全部索引源」。")
        primary = sum(1 for h in hits if h["lib_idx"] == 0)
        extra = f"  ·  主库 {primary} 条，附加库 {len(hits) - primary} 条" if self.extra else ""
        bad = f"  ·  {bad_libs} 个附加库无法读取" if bad_libs else ""
        count = f"命中 {len(hits):,} 条" if len(hits) < RESULT_LIMIT else f"显示前 {RESULT_LIMIT:,} 条"
        self.count_var.set(f"{count}{extra}{bad}  ·  {time.time() - t0:.2f} 秒")
        self.status_var.set(f"搜索范围：{self.scope_box.get()}   ·   关键词：{keyword}{bad}")

    def _pack_hit(self, src: dict, row: dict) -> dict:
        disk = src["disks"].get(row["disk"], {})
        name = disk.get("name", "?")
        cloud = (disk.get("source_type") in _CLOUD_TYPES
                 or disk.get("kind") == "custom")
        if src["primary"]:
            label = name
            if cloud:
                label += "（网盘/自定义）"
            elif not disk.get("online"):
                label += "（未连接）"
            prefix = "r"
        else:
            label = name + ("（网盘清单）" if cloud else "")
            prefix = f"x{src['idx']}r"
        base = name if cloud else disk.get("resolved_root") or disk.get("root") or ""
        return {
            "path": os.path.join(base, row["rel"]) if row["rel"] else base,
            "online": bool(src["primary"] and not cloud and disk.get("online")),
            "iid": f"{prefix}{row['id']}",
            "lib_idx": src["idx"],
            "lib_name": src["name"],
            "name": row["name"],
            "is_dir": bool(row["is_dir"]),
            "size": row["dir_total_size"] if row["is_dir"] else row["size"],
            "rel": row["rel"],
            "rel_dir": _dir_part_of(row["rel"], bool(row["is_dir"])),
            "disk_label": label,
            "size_txt": (human_size(row["size"]) if not row["is_dir"] else
                         "—" if row["dir_total_size"] is None else
                         f"{human_size(row['dir_total_size'])} / {row['dir_file_count']:,} 个"),
            "time_txt": fmt_stamp(row["mtime"]),
        }

    @staticmethod
    def _parse_iid(iid: str) -> tuple[int, int]:
        if iid.startswith("x"):
            idx, nid = iid[1:].split("r", 1)
            return int(idx), int(nid)
        return 0, int(iid.lstrip("r"))

    def _invalidate_results(self):
        self._empty_results("索引已更新，请重新搜索。")
        self.count_var.set("")

    def clear_search(self):
        self.search_var.set("")
        self.scope_box.current(0)
        self._empty_results("输入文件名或目录名，按 Enter 搜索。")
        self.count_var.set("")
        self.status_var.set("主" + self._db_where())
        self._show_view("manage")

    def export_disk(self):
        from tkinter import filedialog, messagebox
        d = self._selected_disk()
        if not d:
            messagebox.showinfo(APP_NAME, "请选择要导出清单的索引源。")
            return
        if not d.get("total_nodes"):
            messagebox.showinfo(APP_NAME, "该来源暂无索引，请先完成扫描。")
            return
        safe = "".join(ch for ch in d["name"] if ch not in '\\/:*?"<>|').strip() or "索引清单"
        path = filedialog.asksaveasfilename(
            title="导出清单（TXT 和 Word）",
            initialdir=os.path.dirname(self.db.path),
            initialfile=safe + "清单",
            defaultextension=".txt",
            filetypes=[("文本清单", "*.txt")])
        if not path:
            return
        base = path
        if base.lower().endswith((".txt", ".docx")):
            base = base.rsplit(".", 1)[0]
        other = base + ".docx"
        if os.path.isfile(other) and not messagebox.askyesno(
                "替换 Word 报表", f"同名 Word 报表已存在：\n{other}\n\n继续导出将替换该文件。是否继续？",
                default="no"):
            return
        self.root.configure(cursor="watch")
        self.root.update_idletasks()
        try:
            res = export_manifest(self.db, d["id"], base,
                                  expand_files=self.expand_var.get())
        except Exception as exc:
            self.root.configure(cursor="")
            messagebox.showerror("无法导出清单", _error_note(exc))
            return
        self.root.configure(cursor="")
        self.status_var.set(
            f"已导出 {res['lines']:,} 行：{os.path.basename(res['txt'])} ／ "
            f"{os.path.basename(res['docx'])}")
        if messagebox.askyesno(APP_NAME,
                               f"已导出清单：\n{res['txt']}\n{res['docx']}\n\n是否打开 TXT 文件？"):
            os.startfile(res["txt"])  # noqa: S606

    def open_selected(self):
        from tkinter import messagebox
        sel = self.res_tree.selection()
        if not sel:
            return
        lib_idx, row_id = self._parse_iid(sel[0])
        if lib_idx > 0:
            src = self.extra[lib_idx - 1]
            entry = src["db"].one_entry(row_id)
            if not entry:
                return
            disk = src["disks"].get(entry["disk"], {})
            root = disk.get("root") or ""
            full = os.path.join(root, entry["rel"]) if root and entry["rel"] else root
            messagebox.showinfo(
                "附加库记录不在本机",
                f"来源：{src['name']} / {disk.get('name', '?')}\n"
                f"记录路径：{full or entry['rel'] or entry['name']}\n\n附加库仅提供索引。请在原设备上打开文件。")
            return
        # 用节点 id 直接定位这条记录
        hit = self.db.one_entry(row_id)
        if not hit:
            return
        disk = self.disk_rows.get(hit["disk"])
        if not disk:
            return
        if disk.get("source_type") in _CLOUD_TYPES:
            messagebox.showinfo("自定义清单", f"清单仅记录目录层级，请在原位置查看。\n\n"
                                f"{disk['name']} / {hit['rel'] or hit['name']}")
            return
        if not disk["online"]:
            messagebox.showinfo("设备未连接", f"请连接「{disk['name']}」。如果位置已变更，"
                                "请在「索引管理」中选择该来源，点击「重新关联」。")
            return
        base = disk["resolved_root"] or ""
        rel = hit["rel"]
        full = os.path.join(base, rel) if rel else base
        if hit["is_dir"]:
            if os.path.isdir(full):
                os.startfile(full)  # noqa: S606
            else:
                messagebox.showinfo(APP_NAME, f"目录已移动或删除，请更新索引：\n{full}")
            return
        if os.path.isfile(full):
            # 在资源管理器里打开并直接选中这个文件
            try:
                import subprocess
                subprocess.run(["explorer", "/select,", full], check=False)
            except Exception:
                os.startfile(os.path.dirname(full))  # noqa: S606
            return
        parent = os.path.dirname(full)
        if os.path.isdir(parent):
            messagebox.showinfo(APP_NAME,
                                f"文件已移动或删除，将打开原目录：\n{parent}")
            os.startfile(parent)  # noqa: S606
        else:
            messagebox.showinfo(APP_NAME, f"找不到路径，请更新索引：\n{full}")

    # -- 附加检索库（只读，不替换当前库） --------------------------------
    REGISTRY_NAME = "附加库.json"

    def _registry_file(self) -> str:
        return os.path.join(os.path.dirname(self.db.path), self.REGISTRY_NAME)

    def load_extra_libs(self):
        path = self._registry_file()
        if not os.path.isfile(path):
            return
        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
        except Exception:
            self._log_err()
            return
        for item in data.get("libs", []):
            p = item.get("path") or ""
            if not p or not os.path.isfile(p):
                continue
            try:
                self._attach_library(p, item.get("name") or os.path.basename(p))
            except Exception:
                self._log_err()

    def save_extra_libs(self):
        try:
            with open(self._registry_file(), "w", encoding="utf-8") as f:
                json.dump({"libs": [{"name": s["name"], "path": s["path"]}
                                    for s in self.extra]},
                          f, ensure_ascii=False, indent=2)
        except Exception:
            self._log_err()

    def _attach_library(self, path: str, name: str) -> dict:
        path = os.path.abspath(path)
        if os.path.abspath(path) == os.path.abspath(self.db.path):
            raise ValueError("所选文件已是主库，无需重复添加。")
        for s in self.extra:
            if os.path.abspath(s["path"]) == path:
                raise ValueError("该索引库已添加。")
        stamp = library_stamp(path)
        cache = self.ui_settings.get("extra_counts", {}).get(path)
        if stamp and cache and cache["stamp"] == stamp:
            nodes = cache["nodes"]
        else:
            info = peek_library(path)
            if info["version"] > DB_VERSION:
                raise RuntimeError(
                    f"这个库是更新版本的程序建的（库版本 {info['version']}），请换新版软件。")
            nodes = info["nodes"]
        db2 = IndexDB(path, readonly=True)
        disks = {d["id"]: d for d in db2.disks()}
        src = {"name": name, "path": path, "db": db2, "stamp": stamp,
               "disks": disks, "disk_count": len(disks), "nodes": nodes}
        self.extra.append(src)
        return src

    def add_library(self):
        from tkinter import filedialog, messagebox, simpledialog
        path = filedialog.askopenfilename(
            title="添加附加库（只读）",
            filetypes=[("索引库文件", "*.db")])
        if not path:
            return
        default = os.path.splitext(os.path.basename(path))[0]
        name = simpledialog.askstring(
            "添加附加库", "附加库名称（显示在搜索结果中）：",
            initialvalue=default, parent=self.root)
        if not name:
            return
        try:
            src = self._attach_library(path, name.strip() or default)
        except Exception as exc:
            messagebox.showerror("无法添加附加库", str(exc))
            return
        self.save_extra_libs()
        self.refresh_disks()
        self.scope_box.current(0)
        self._invalidate_results()
        self.status_var.set(f"已添加只读附加库「{src['name']}」，共 {src['nodes']:,} 条记录。")

    def remove_library(self):
        from tkinter import messagebox
        sel = self.extra_tree.selection()
        if not sel:
            messagebox.showinfo(APP_NAME, "请先选择要移除的附加库。")
            return
        idx = int(sel[0])
        if idx >= len(self.extra):
            return
        src = self.extra[idx]
        if not messagebox.askyesno(
                "移除附加库", f"将「{src['name']}」从搜索和查重范围中移除？\n\n"
                "原 .db 文件仍会保留，可随时重新添加。", default="no"):
            return
        try:
            src["db"].con.close()
        except Exception:
            pass
        self.extra.pop(idx)
        self._invalidate_results()
        self.save_extra_libs()
        self.refresh_disks()

    def _export_conflict(self, path):
        from tkinter import messagebox
        if os.path.exists(path) and any(os.path.samefile(path, src["db"].path) for src in self._sources()
                                        if os.path.exists(src["db"].path)):
            messagebox.showwarning("请选择其他位置", "不能覆盖正在使用的主库或附加库。请更换文件名或保存位置。")
            return True
        return False

    def export_disk_library(self):
        """只把选中的这一块盘导成单独的小库。"""
        from tkinter import filedialog, messagebox
        d = self._selected_disk()
        if not d:
            messagebox.showinfo(APP_NAME, "请选择要导出的索引源。")
            return
        if not d.get("total_nodes"):
            messagebox.showinfo(APP_NAME, "该来源暂无索引，请先完成扫描。")
            return
        safe = "".join(ch for ch in d["name"] if ch not in '\\/:*?"<>|').strip() or "盘索引"
        path = filedialog.asksaveasfilename(
            title="导出所选索引",
            defaultextension=".db", initialfile=safe + "-索引.db",
            initialdir=os.path.dirname(self.db.path),
            filetypes=[("索引库文件", "*.db")])
        if not path:
            return
        if self._export_conflict(path):
            return
        self.root.configure(cursor="watch")
        self.root.update_idletasks()
        try:
            self.db.export_subset(path, [d["id"]])
            info = peek_library(path)
        except Exception as exc:
            self._log_err()
            self.root.configure(cursor="")
            messagebox.showerror("无法导出所选索引", _error_note(exc))
            return
        self.root.configure(cursor="")
        messagebox.showinfo("已导出所选索引",
            f"{d['name']}  ·  {info['nodes']:,} 条记录  ·  {human_size(info['size'])}\n{path}\n\n"
            "在其他电脑上选择「添加附加库」，即可只读搜索。")

    def open_db_folder(self):
        folder = os.path.dirname(self.db.path)
        if os.path.isdir(folder):
            os.startfile(folder)  # noqa: S606

    # -- 便携库 / 换机 ---------------------------------------------------
    def export_portable(self):
        if self._index_busy():
            return
        from tkinter import filedialog, messagebox
        desktop = os.path.join(os.path.expanduser("~"), "Desktop")
        init_dir = desktop if os.path.isdir(desktop) else os.path.dirname(self.db.path)
        path = filedialog.asksaveasfilename(
            title="导出便携库（主库快照）",
            defaultextension=".db",
            initialdir=init_dir,
            initialfile=f"硬盘索引库-便携-{time.strftime('%Y%m%d')}.db",
            filetypes=[("索引库文件", "*.db")])
        if not path:
            return
        if self._export_conflict(path):
            return
        try:
            size = self.db.export_snapshot(path)
        except Exception as exc:
            self._log_err()
            messagebox.showerror("无法导出便携库", _error_note(exc))
            return
        messagebox.showinfo("已导出便携库",
            f"主库快照（{human_size(size)}）已保存至：\n{path}\n\n"
            "在其他电脑上可添加为附加库，或通过「索引库 → 切换主库」导入。")

    def switch_library(self):
        if self._index_busy():
            return
        from tkinter import filedialog, messagebox
        path = filedialog.askopenfilename(
            title="选择要导入的主库文件（.db）", filetypes=[("索引库文件", "*.db")])
        if not path:
            return
        if os.path.abspath(path) == os.path.abspath(self.db.path):
            messagebox.showinfo(APP_NAME, "所选文件已是当前主库。")
            return
        try:
            info = peek_library(path)
        except Exception as exc:
            messagebox.showerror("无法读取索引库", str(exc))
            return
        if info["version"] > DB_VERSION:
            messagebox.showerror(
                "版本不匹配",
                f"这个库是更新版本的程序建的（库版本 {info['version']}，"
                f"当前支持的最高版本为 {DB_VERSION}），请换新版软件打开。")
            return
        if not messagebox.askyesno(
                "切换主库", f"用「{os.path.basename(path)}」替换主库？\n"
                f"新库包含 {info['disks']} 个索引源、{info['nodes']:,} 条记录。\n\n"
                "当前主库将备份为同目录的 .bak-时间 文件。仅需联合搜索，请改用「添加附加库」。",
                default="no"):
            return
        try:
            self._replace_library(path)
        except Exception as exc:
            self._log_err()
            messagebox.showerror(APP_NAME, f"主库切换失败：{exc}")
            return
        self.status_var.set("主库已切换，原库备份已保存。")

    def _replace_library(self, src: str):
        stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S-%f")
        backup = f"{self.db.path}.bak-{stamp}"
        with closing(sqlite3.connect(backup)) as dest:
            self.db.con.backup(dest)
        try:
            self.db.import_snapshot(src)
        except Exception:
            self.db.con.rollback()
            self.db.import_snapshot(backup)
            raise
        self.db_auto = False
        self.refresh_disks()
        self.clear_search()

    def claim_disk(self):
        if self._index_busy():
            return
        from tkinter import filedialog, messagebox
        disk = self._selected_disk()
        if disk is None:
            messagebox.showinfo("请选择索引源", "请选择一个未连接的本地索引源。")
            return
        if disk.get("source_type") in _CLOUD_TYPES:
            messagebox.showinfo(
                APP_NAME, "「网盘/自定义」清单不关联本地设备。\n"
                "修改目录请点击「编辑清单」。")
            return
        if disk["online"]:
            messagebox.showinfo(
                APP_NAME, f"「{disk['name']}」已连接至 {disk['resolved_root']}。")
            return
        if disk["kind"] == "volume":
            target = self._pick_volume(disk)
        else:
            target = filedialog.askdirectory(
                title=f"选择「{disk['name']}」的新位置")
        if not target:
            return
        try:
            res = self.db.rebind_disk(disk["id"], target)
        except Exception as exc:
            messagebox.showerror("无法重新关联", str(exc))
            return
        self.refresh_disks()
        self._invalidate_results()
        self.status_var.set(f"已将「{res['name']}」重新关联到 {res['root']}。")

    def _pick_volume(self, disk):
        """让用户从当前插着的盘里挑一块，默认猜最像的那个（同卷标 + 同容量）。"""
        from tkinter import messagebox
        tk, ttk = self.tk, self.ttk
        cands = []
        for root in logical_drives():
            try:
                if ctypes.windll.kernel32.GetDriveTypeW(ctypes.c_wchar_p(root)) == 4:
                    continue
                info = volume_info(root)
            except Exception:
                continue
            cands.append({"root": root, "label": info["label"],
                          "serial": info["serial"], "total": volume_total_bytes(root)})
        if not cands:
            messagebox.showinfo(APP_NAME, "未找到本地设备。请连接硬盘后重试。")
            return None

        want_label = (disk.get("volume_label") or "").strip()
        # 优先用分区容量快照（比「已收录文件大小之和」更接近真实容量）
        want_size = int(disk.get("total_bytes") or disk.get("total_size") or 0)

        def score(c):
            s = 0
            if want_label and (c["label"] or "").strip() == want_label:
                s += 3
            if want_size and c["total"]:
                gap = abs(want_size - c["total"]) / float(max(1, want_size))
                if gap < 0.03:
                    s += 3
                elif gap < 0.15:
                    s += 1
            return -s

        cands.sort(key=score)
        labels = [f"{c['root']}   {c['label'] or '（无卷标）'}   容量 {human_size(c['total'])}"
                  for c in cands]

        top = tk.Toplevel(self.root)
        top.title("重新关联硬盘")
        top.transient(self.root)
        top.grab_set()
        top.resizable(False, False)
        frame = ttk.Frame(top, padding=(14, 12))
        frame.pack(fill="both", expand=True)
        ttk.Label(frame, text=f"「{disk['name']}」上次位置： {disk.get('root') or '（未知）'}",
                  font=("微软雅黑", 10, "bold")).pack(anchor="w")
        ttk.Label(frame, foreground="#5B6674",
                  text=f"卷标：{disk.get('volume_label') or '（无）'}　"
                       f"收录文件：{disk.get('total_files', 0):,} 个").pack(anchor="w", pady=(2, 10))
        ttk.Label(frame, text="请选择对应的硬盘，确认卷标和容量后再关联。").pack(anchor="w")
        box = ttk.Combobox(frame, state="readonly", values=labels, width=48)
        box.current(0)
        box.pack(anchor="w", pady=(4, 12), fill="x")
        picked = {"path": None}

        def ok(_e=None):
            if box.current() >= 0:
                picked["path"] = cands[box.current()]["root"]
            top.destroy()

        def cancel(_e=None):
            top.destroy()

        row = ttk.Frame(frame)
        row.pack(fill="x")
        ttk.Button(row, text="确认关联", style="Primary.TButton", command=ok).pack(side="right")
        ttk.Button(row, text="取消", command=cancel).pack(side="right", padx=(0, 6))
        top.bind("<Return>", ok)
        top.bind("<Escape>", cancel)
        self.root.wait_window(top)
        return picked["path"]

    @staticmethod
    def _short(path: str, limit: int = 70) -> str:
        return path if len(path) <= limit else "…" + path[-(limit - 1):]

    def _log_err(self):
        traceback.print_exc()

    def _auto_import_library(self, base_dirs=None) -> str:
        """原位沿用非空主库；仅在初次使用空库时查找随软件带来的索引。"""
        if self.db.con.execute("SELECT 1 FROM disks LIMIT 1").fetchone():
            return ""
        dest = Path(self.db.path).resolve()
        if base_dirs is None:
            settings = self._load_json(dest.parent / SETTINGS_NAME, {})
            if settings.get("library_initialized"):
                return ""
            base_dirs = [portable_db_dir(), app_dir(), os.path.dirname(app_dir())]
        candidates = []
        for priority, directory in enumerate(base_dirs):
            for path in Path(directory).glob("*.db"):
                if path.resolve() == dest or not path.is_file():
                    continue
                try:
                    info = peek_library(str(path))
                except (OSError, ValueError, sqlite3.Error):
                    continue
                if info["disks"] and info["nodes"] and info["version"] <= DB_VERSION:
                    candidates.append((priority, path.name.lower() != "index.db",
                                       -info["nodes"], -path.stat().st_mtime, path, info))
        if not candidates:
            return ""
        *_, source, info = min(candidates)
        self.db.import_snapshot(source)
        for name in (self.REGISTRY_NAME, SETTINGS_NAME, DEDUPE_SETTINGS_NAME):
            src, dst = source.parent / name, dest.parent / name
            if src.is_file() and not dst.exists():
                shutil.copy2(src, dst)
        return (f"已自动导入原有的索引库「{source.name}」"
                f"（{info['disks']} 个来源，{info['nodes']:,} 条记录）")

    def open_browser(self, extra=False):
        preferred = None
        if extra and self.extra:
            sel = self.extra_tree.selection()
            src = self.extra[int(sel[0]) if sel else 0]
            preferred = (src["path"], next(iter(src["disks"]), None))
        elif self.disk_rows:
            disk = self._selected_disk() or next(iter(self.disk_rows.values()))
            preferred = (self.db.path, disk["id"])
        if not self.browser:
            self.browser = LibraryBrowser(self, preferred)
        else:
            if preferred != self.browser.selected:
                self.browser.reload(preferred)
            self.browser.top.deiconify()
            self.browser.top.lift()

    def open_title_search(self):
        """打开（或激活）「下载前查重」窗口。"""
        try:
            if self.title_win is not None and self.title_win.top.winfo_exists():
                self.title_win.top.lift()
                self.title_win.top.focus_set()
                return
        except Exception:
            pass
        self.title_win = TitleSearchDialog(self)

    def open_dedupe(self):
        """打开或激活目录查重窗口。"""
        try:
            if self.dedupe_win is not None and self.dedupe_win.top.winfo_exists():
                self.dedupe_win.top.lift()
                self.dedupe_win.top.focus_set()
                return
        except Exception:
            pass
        self.dedupe_win = DedupeWindow(self)

    def _on_close(self):
        self.cancel_event.set()
        if self.dedupe_win and self.dedupe_win.recalculating:
            self.root.after(80, self._on_close)
            return
        self.root.after_cancel(self.queue_timer)
        if self._resize_timer is not None:
            self.root.after_cancel(self._resize_timer)
        if self.dedupe_win:
            self.dedupe_win._close()
        if self.title_win:
            self.title_win._close()
        self._stop_row_marquee()
        try:
            self.ui_settings["disk_columns"] = {
                c: int(self.disk_tree.column(c)["width"])
                for c in ("#0",) + DISK_COLUMNS}
            self.ui_settings["disk_columns_locked"] = sorted(self.disk_col_locked)
            self.ui_settings["extra_counts"] = {
                lib["path"]: {"stamp": lib["stamp"], "nodes": lib["nodes"]}
                for lib in self.extra if lib["stamp"]}
            for lib in self.extra:
                lib["db"].con.close()
            self.db.con.close()
            # SQLite 最后一个连接关闭时可能将 WAL 合并回主文件，必须在此之后取时间。
            self.ui_settings["library_stamp"] = library_stamp(self.db.path)
            self._save_json(self.settings_path, self.ui_settings)
        except (OSError, sqlite3.Error):
            self._log_err()
        self.root.after(40, self.root.destroy)


def main():
    import tkinter as tk
    try:
        from ctypes import windll
        windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        pass
    root = tk.Tk()
    try:
        IndexerApp(root)
    except Exception as exc:
        from tkinter import messagebox
        messagebox.showerror(APP_NAME, f"打开索引库失败：{exc}", parent=root)
        root.destroy()
        return
    root.mainloop()


if __name__ == "__main__":
    main()
