"""Tk 主题、图标、表格和悬停提示。"""

from __future__ import annotations

import sqlite3
import sys
from pathlib import Path


_NAVY = "#162C49"
_BLUE = "#205FCC"
_INK = "#182F4C"
_MUTED = "#546B85"
_LINE = "#DCE4EE"
_BG = "#F1F5FA"
_FONT = "Microsoft YaHei UI"


def _desktop_style(root):
    from tkinter import ttk
    import tkinter as tk
    style = ttk.Style(root)
    if style.theme_use() != "clam":
        style.theme_use("clam")
    root.configure(background=_BG)
    font = (_FONT, -16)
    title = (_FONT, -18, "bold")
    root.option_add("*Menu.font", font)
    root.option_add("*Listbox.font", font)
    root.option_add("*TCombobox*Listbox.font", font)
    root.option_add("*TCombobox*Listbox.selectBackground", _BLUE)
    style.configure(".", font=font, foreground=_INK, background="white",
                    bordercolor=_LINE, lightcolor="white", darkcolor="white",
                    selectbackground="#DCEBFF", selectforeground="#153F7A")
    style.configure("TFrame", background="white")
    style.configure("Page.TFrame", background=_BG)
    style.configure("Nav.TFrame", background=_NAVY)
    style.configure("Nav.TLabel", background=_NAVY, foreground="white", font=(_FONT, -21, "bold"))
    style.configure("Title.TLabel", font=title)
    style.configure("Note.TLabel", foreground=_MUTED, font=(_FONT, -15))
    style.configure("Foot.TLabel", background=_BG, foreground=_MUTED, font=(_FONT, -14))
    style.configure("TLabelframe", borderwidth=1, relief="solid", bordercolor=_LINE)
    style.configure("TLabelframe.Label", font=(_FONT, -16, "bold"))
    for kind in ("TEntry", "TCombobox", "TSpinbox"):
        style.configure(kind, padding=(7, 6), arrowsize=15, arrowcolor=_MUTED,
                        fieldbackground="white", bordercolor="#CBD7E5")
        style.map(kind, bordercolor=[("focus", _BLUE), ("active", "#97ACC6")],
                  fieldbackground=[("disabled", _BG), ("readonly", "white")],
                  foreground=[("disabled", "#8492A5"), ("readonly", _INK)],
                  selectbackground=[("readonly", "white"), ("focus", _BLUE)],
                  selectforeground=[("readonly", _INK), ("focus", "white")])
    style.configure("TCheckbutton", padding=(2, 4))
    style.map("TCheckbutton", background=[("active", "white")])
    for kind in ("TButton", "TMenubutton"):
        for prefix, bg, fg, edge, hover, down in (
                ("", "white", _INK, "#CBD7E5", "#F2F7FF", "#DEEBFD"),
                ("Primary.", _BLUE, "white", _BLUE, "#1C54B7", "#134692"),
                ("Nav.", _NAVY, "white", _NAVY, "#294461", "#355478"),
                ("Active.", "#29486F", "white", "#29486F", "#345477", "#355478"),
                ("Link.", "white", _BLUE, "white", "#EBF3FF", "#DFEBFF")):
            name = prefix + kind
            style.configure(name, font=font, width=-1, padding=(12, 6), relief="flat",
                            background=bg, foreground=fg, lightcolor=bg, darkcolor=bg,
                            bordercolor=edge, borderwidth=1, arrowcolor=fg,
                            focusthickness=1, focuscolor="#91B9FF")
            fills = [("disabled", "#F5F7FA"), ("pressed", down), ("active", hover)]
            style.map(name, background=fills, lightcolor=fills, darkcolor=fills,
                      relief=[("pressed", "flat")], foreground=[("disabled", "#8795A8")],
                      bordercolor=[("disabled", "#E5EAF1"), ("focus", "#7FA7E6")])
    style.configure("Treeview", background="white", fieldbackground="white", rowheight=37,
                    font=font, borderwidth=0, relief="flat", bordercolor="white", indent=22)
    style.configure("Outline.Treeview", rowheight=28)
    style.map("Treeview", background=[("selected", "#DEECFF")],
              foreground=[("selected", "#103E7B")])
    style.configure("Treeview.Heading", background="#EFF4FA", foreground="#405672",
                    font=(_FONT, -15, "bold"), padding=(6, 7), relief="flat",
                    bordercolor="#EFF4FA", lightcolor="#EFF4FA", darkcolor="#EFF4FA")
    style.map("Treeview.Heading", background=[("active", "#E6EEF9")])
    for kind in ("Vertical.TScrollbar", "Horizontal.TScrollbar"):
        style.configure(kind, troughcolor="#F4F7FB", background="#C6D3E2", borderwidth=0,
                        arrowsize=13, arrowcolor=_MUTED, gripcount=0)
    style.configure("Horizontal.TProgressbar", troughcolor="#DCE6F5", background=_BLUE,
                    borderwidth=0, thickness=5)
    # 单文件版资源随程序解包；源码版从项目的 assets 目录读取。
    here = Path(__file__).resolve().parent
    assets = (here if getattr(sys, "frozen", False) else here.parent) / "assets"
    sheet = tk.PhotoImage(master=root, file=str(assets / "ui_icons.png"))
    icons = {}
    for i, name in enumerate(("disk", "folder", "cloud", "file", "compare", "down", "library",
                              "lens", "open", "refresh", "copy", "edit", "plus", "tree", "add", "db")):
        image = tk.PhotoImage(master=root, width=24, height=20)
        x = 36 + i * 24
        root.tk.call(image, "copy", sheet, "-from", x, 8, x + 24, 28)
        icons[name] = image
    icons["logo"] = tk.PhotoImage(master=root, width=36, height=36)
    root.tk.call(icons["logo"], "copy", sheet, "-from", 0, 0, 36, 36)
    root.iconphoto(True, icons["logo"])
    return icons


def _table(parent, tree):
    """按内容显示滚动条，避免空滚动条占据表格空间。"""
    from tkinter import ttk
    parent.columnconfigure(0, weight=1)
    parent.rowconfigure(0, weight=1)
    tree.grid(row=0, column=0, sticky="nsew")

    def attach(axis, row, col):
        bar = ttk.Scrollbar(parent, orient="vertical" if axis == "y" else "horizontal",
                            command=tree.yview if axis == "y" else tree.xview)
        bar.grid(row=row, column=col, sticky="nsew")

        def show(lo, hi):
            if float(lo) <= 0 and float(hi) >= 1:
                bar.grid_remove()
            else:
                bar.grid()
                bar.set(lo, hi)
        tree.configure(**{axis + "scrollcommand": show})
    attach("y", 0, 1)
    attach("x", 1, 0)


def _error_note(exc):
    """在错误发生的操作旁给出恢复方法。"""
    if isinstance(exc, PermissionError):
        return "没有访问权限。请检查文件权限，或选择其他位置。"
    if isinstance(exc, FileNotFoundError):
        return "找不到文件或目录。请确认设备已连接，路径未变更。"
    if isinstance(exc, sqlite3.Error):
        code = getattr(exc, "sqlite_errorname", "")
        if code in ("SQLITE_LOCKED", "SQLITE_BUSY"):
            return "索引库正被占用。请等其他操作完成后重试。"
        if code == "SQLITE_FULL":
            return "存储空间不足。请释放索引库所在磁盘的空间后重试。"
        return f"请检查索引库是否可读、文件是否完整。{code}"
    return str(exc) or "请检查文件位置及访问权限后重试。"


class _Tooltip:
    """在鼠标悬停时显示说明或完整路径。"""
    def __init__(self, widget, text: str, delay: int = 450):
        import tkinter as tk
        self.tk = tk
        self.widget, self.text, self.delay = widget, text, delay
        self.tip = None
        self.after_id = None
        widget.bind("<Enter>", self._schedule, add="+")
        widget.bind("<Leave>", self._hide, add="+")
        widget.bind("<ButtonPress>", self._hide, add="+")

    def _schedule(self, _e=None):
        self._cancel()
        self.after_id = self.widget.after(self.delay, self._show)

    def _cancel(self):
        if self.after_id:
            try:
                self.widget.after_cancel(self.after_id)
            except Exception:
                pass
            self.after_id = None

    def _hide(self, _e=None):
        self._cancel()
        if self.tip is not None:
            try:
                self.tip.destroy()
            except Exception:
                pass
            self.tip = None

    def _show(self):
        self.after_id = None
        if self.tip is not None:
            return
        try:
            text = self.text() if callable(self.text) else self.text
            tip = self.tk.Toplevel(self.widget)
            tip.wm_overrideredirect(True)
            tip.attributes("-topmost", True)
            label = self.tk.Label(tip, text=text, background=_NAVY, foreground="white",
                                  font=(_FONT, -15), justify="left", padx=10, pady=7, wraplength=520)
            label.pack()
            x = min(self.widget.winfo_rootx() + 8, tip.winfo_screenwidth() - label.winfo_reqwidth() - 8)
            y = self.widget.winfo_rooty() + self.widget.winfo_height() + 6
            if y + label.winfo_reqheight() > tip.winfo_screenheight() - 48:
                y = self.widget.winfo_rooty() - label.winfo_reqheight() - 6
            tip.wm_geometry(f"+{max(0, x)}+{max(0, y)}")
            self.tip = tip
        except Exception:
            self.tip = None


class _CellTip:
    """Treeview 单元格悬停提示：内容被截断时显示完整值，太长就横向滚动（跑马灯）。

    lookup(iid, display_column) 返回该格完整文本；没被截断的格子不弹提示。
    """
    MAX_W = 460          # 提示框最大像素宽，超出部分靠滚动看
    STEP_MS = 140        # 滚动间隔

    def __init__(self, tree, lookup=None, delay: int = 350):
        import tkinter as tk
        import tkinter.font as tkfont
        self.tk, self.tkfont = tk, tkfont
        self.tree, self.lookup, self.delay = tree, lookup, delay
        self.tip = None
        self.after_id = None
        self.scroll_id = None
        self.key = None
        self.font = tkfont.Font(family=_FONT, size=-16)
        tree.bind("<Motion>", self._on_motion, add="+")
        tree.bind("<Leave>", self._hide, add="+")
        tree.bind("<ButtonPress>", self._hide, add="+")

    def _on_motion(self, event):
        try:
            region = self.tree.identify_region(event.x, event.y)
            col = self.tree.identify_column(event.x)
            iid = self.tree.identify_row(event.y)
        except Exception:
            return
        key = (iid, col) if (region in ("cell", "tree") and iid and col) else None
        if key == self.key:
            return
        self._hide()
        if not key:
            return
        try:
            shown = self._shown(iid, col)
            full = (self.lookup(*key) or shown) if self.lookup else shown
            width = int(self.tree.column(col)["width"]) - 14
            if col == "#0":
                width -= 22
                if self.tree.item(iid, "image"):
                    width -= 24
                parent = self.tree.parent(iid)
                while parent:
                    width -= 22
                    parent = self.tree.parent(parent)
        except Exception:
            return
        if not full:
            return
        full = str(full)
        if full == str(shown) and self.font.measure(full) <= width:
            return                      # 放得下、也没有额外信息，就不打扰
        self.key = key
        rx, ry = event.x_root, event.y_root
        self.after_id = self.tree.after(
            self.delay, lambda: self._show(full, rx, ry))

    def _shown(self, iid, col):
        """这一格当前实际显示的文本（可能被截断或正在滚动）。"""
        try:
            if col == "#0":
                return self.tree.item(iid, "text")
            idx = int(col[1:]) - 1
            vals = self.tree.item(iid, "values")
            return vals[idx] if 0 <= idx < len(vals) else ""
        except Exception:
            return ""

    def _hide(self, _e=None):
        for attr in ("after_id", "scroll_id"):
            aid = getattr(self, attr, None)
            if aid:
                try:
                    self.tree.after_cancel(aid)
                except Exception:
                    pass
                setattr(self, attr, None)
        if self.tip is not None:
            try:
                self.tip.destroy()
            except Exception:
                pass
            self.tip = None
        self.key = None

    def _show(self, text, rx, ry):
        self.after_id = None
        if self.tip is not None:
            return
        try:
            need = self.font.measure(text)
            tip = self.tk.Toplevel(self.tree)
            tip.wm_overrideredirect(True)
            tip.attributes("-topmost", True)     # 别被别的窗口盖住
            tip.configure(background=_NAVY)
            x = max(0, min(rx + 14, tip.winfo_screenwidth() - min(need, self.MAX_W) - 30))
            y = ry - 42 if ry + 100 > tip.winfo_screenheight() else ry + 20
            label = self.tk.Label(
                tip, text=text, background=_NAVY, foreground="white", font=self.font,
                anchor="w", justify="left", padx=8, pady=4)
            if need > self.MAX_W:
                # 固定窗口宽度，文本超出部分被裁掉，再靠定时切片横向滚动
                tip.wm_geometry(f"{self.MAX_W + 18}x32+{x}+{y}")
                label.pack(fill="x")
                self._label, self._text = label, text
                self.tip = tip
                self._scroll()
            else:
                label.pack()
                tip.wm_geometry(f"+{x}+{y}")
                self.tip = tip
        except Exception:
            import traceback
            traceback.print_exc()      # 提示弹不出来时留个线索
            self.tip = None

    def _scroll(self):
        if self.tip is None:
            return
        try:
            t = self._text
            self._offset = (getattr(self, "_offset", 0) + 1) % (len(t) + 3)
            loop = t + "   " + t
            self._label.configure(text=loop[self._offset:self._offset + len(t)])
            self.scroll_id = self.tree.after(self.STEP_MS, self._scroll)
        except Exception:
            self.scroll_id = None


def _ellipsize(font, value, width, tail=False):
    """长路径保留末尾，避免两份资料的共同前缀遮住真正不同的位置。"""
    if font.measure(value) <= width:
        return value
    lo, hi = 0, len(value)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        candidate = "…" + value[-mid:] if tail else value[:mid] + "…"
        if font.measure(candidate) <= width:
            lo = mid
        else:
            hi = mid - 1
    if not lo:
        return "…"
    return "…" + value[-lo:] if tail else value[:lo] + "…"


def _library_label(name):
    # 历史排除规则仍以「当前库」标识主库，只调整界面用词。
    return "主库" if name == "当前库" else name
