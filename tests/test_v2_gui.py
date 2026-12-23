# -*- coding: utf-8 -*-
"""v3.1 真实界面自检：开窗口、入库、搜索、导出、离线标记、布局不裁切。"""

import os
import shutil
import sys
from pathlib import Path
import tempfile
import time
import zipfile
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

WORK = tempfile.mkdtemp(prefix="v2gui_")
os.environ["DIRINDEX_DB"] = os.path.join(WORK, "index.db")

import tkinter as tk  # noqa: E402
import dir_index_v2 as v2  # noqa: E402

FAILS = []


def check(name, cond, extra=""):
    print(("  PASS  " if cond else "  FAIL  ") + name + ("" if cond else f"   <- {extra}"))
    if not cond:
        FAILS.append(name)


def build_tree(src):
    os.makedirs(os.path.join(src, "研报数据集", "2023"))
    os.makedirs(os.path.join(src, "竞赛材料", "初赛"))
    with open(os.path.join(src, "研报数据集", "2023", "春季课程PPT.pptx"), "w", encoding="utf-8") as f:
        f.write("x" * 300)
    with open(os.path.join(src, "研报数据集", "2023", "2.txt"), "w", encoding="utf-8") as f:
        f.write("y" * 120)
    with open(os.path.join(src, "竞赛材料", "初赛", "报名表.docx"), "w", encoding="utf-8") as f:
        f.write("z" * 40)
    with open(os.path.join(src, "根目录说明.txt"), "w", encoding="utf-8") as f:
        f.write("r" * 20)


def main():
    src = os.path.join(WORK, "实验室数据")
    os.makedirs(src)
    build_tree(src)

    root = tk.Tk()
    errors = []
    root.report_callback_exception = lambda *e: errors.append(e)
    app = v2.IndexerApp(root)
    root.update()

    def inside(widget, window=root):
        x = widget.winfo_rootx() - window.winfo_rootx()
        y = widget.winfo_rooty() - window.winfo_rooty()
        return (widget.winfo_ismapped() and x >= 0 and y >= 0
                and x + widget.winfo_width() <= window.winfo_width()
                and y + widget.winfo_height() <= window.winfo_height())

    def all_buttons(w):
        for child in w.winfo_children():
            yield child
            yield from all_buttons(child)

    check("空库显示添加入口", inside(app.source_empty) and app.update_btn.instate(["disabled"]))
    check("启动状态栏标出主库位置", "主库：" in app.status_var.get(), app.status_var.get())
    check("未附加库时折叠空列表", not app.extra_tree.winfo_ismapped())
    print("[入库]")
    disk_id, created = app.db.add_disk("实验室移动盘", src)
    check("加盘成功", created)
    app.db.scan(disk_id, src, "full")
    app.refresh_disks()
    root.update()
    app.disk_tree.selection_set(str(disk_id))
    root.update()
    check("选中来源即限定搜索范围", app.scope_box.get() == "实验室移动盘")
    check("在线来源可更新", app.update_btn.cget("text") == "更新索引"
          and not app.update_btn.instate(["disabled"]))
    items = app.disk_tree.get_children()
    check("盘列表出现 1 块盘", len(items) == 1, len(items))
    vals = app.disk_tree.item(items[0], "values") if items else ()
    check("状态显示在线", vals and vals[0] == "在线", vals)
    check("作用域下拉有这块盘", "实验室移动盘" in app.scope_box.cget("values"))

    print("[搜索]")
    app.search_var.set("春季")
    app.do_search()
    root.update()
    rows = app.res_tree.get_children()
    check("搜到 1 条", len(rows) == 1, len(rows))
    if rows:
        text = app.res_tree.item(rows[0], "text")
        vals = app.res_tree.item(rows[0], "values")
        check("命中文件名正确", "春季课程PPT.pptx" in text, text)
        check("给出所在盘", vals[0] == "实验室移动盘", vals)
        check("所在目录不含重复根名", vals[1] == "研报数据集\\2023", vals[1])
        check("大小显示", "B" in vals[2], vals[2])

    print("[定位路径可打开]")
    hit = app.db.one_entry(int(rows[0][1:]))
    base = app.disk_rows[disk_id]["resolved_root"]
    full = os.path.join(base, hit["rel"])
    check("拼出的真实路径存在", os.path.isfile(full), full)

    check("切换到结果页且不聚焦隐藏控件", app.view == "results" and not app.disk_tree.winfo_ismapped())
    check("在线结果显示路径、可复制及打开", app.path_var.get() == full
          and not app.copy_btn.instate(["disabled"]) and not app.open_btn.instate(["disabled"]))
    app.tabs["manage"].invoke()
    root.update()
    check("返回管理页保留选中项", app.disk_tree.selection() == (str(disk_id),)
          and not app.res_tree.winfo_ismapped())
    print("[搜索文件夹 + 作用域]")
    app.scope_box.set("实验室移动盘")
    app.search_var.set("初赛")
    app.do_search()
    root.update()
    rows2 = app.res_tree.get_children()
    check("作用域内搜到文件夹", len(rows2) >= 1, len(rows2))
    if rows2:
        check("文件夹带图标", str(app.icons["folder"]) in str(app.res_tree.item(rows2[0], "image")),
              app.res_tree.item(rows2[0], "text"))

    app.search_var.set("不存在的关键词zzz")
    app.do_search()
    root.update()
    check("搜不到时结果为空", len(app.res_tree.get_children()) == 0)
    check("计数文案为 0", "命中 0 条" in app.count_var.get(), app.count_var.get())

    check("无结果时显示建议并禁用复制", "未找到" in app.result_empty.cget("text")
          and app.copy_btn.instate(["disabled"]))
    with patch.object(app.db, "search", side_effect=v2.sqlite3.OperationalError("IO")), \
            patch.object(app, "_log_err"):
        app.do_search()
    check("读取失败与未命中分开显示", app.count_var.get() == "搜索失败"
          and "检查" in app.result_empty.cget("text") and "无法搜索" in app.status_var.get())
    app.clear_search()
    root.update()
    check("清空恢复全库搜索和管理页", app.view == "manage"
          and not app.search_var.get() and app.scope_box.get() == "全部索引源")
    print("[导出清单]")
    base_out = os.path.join(WORK, "导出测试")
    res = v2.export_manifest(app.db, disk_id, base_out, expand_files=True)
    check("txt 已生成", os.path.isfile(res["txt"]), res["txt"])
    check("docx 已生成", os.path.isfile(res["docx"]), res["docx"])
    raw = open(res["txt"], "rb").read()
    check("txt 带 BOM", raw[:3] == b"\xef\xbb\xbf", raw[:3])
    check("txt 用 CRLF", b"\r\n" in raw)
    text = raw.decode("utf-8-sig")
    check("txt 里有文件明细", "春季课程PPT.pptx" in text)
    check("txt 里有目录属性", "子文件夹" in text and "文件" in text)
    check("txt 有连接符", "└─" in text or "├─" in text)
    check("导出没留下 .part", not os.path.exists(res["txt"] + ".part"))
    with zipfile.ZipFile(res["docx"]) as zf:
        names = zf.namelist()
        doc = zf.read("word/document.xml").decode("utf-8")
        styles = zf.read("word/styles.xml").decode("utf-8")
    check("docx 包结构正常", "[Content_Types].xml" in names and "word/document.xml" in names)
    check("docx 有一级标题", 'w:val="Heading1"' in doc)
    check("docx 有大纲级别", "outlineLvl" in styles)

    print("[目录层导出（不含文件明细）]")
    res2 = v2.export_manifest(app.db, disk_id, os.path.join(WORK, "只目录"), expand_files=False)
    t2 = open(res2["txt"], encoding="utf-8-sig").read()
    check("不含文件明细时没有文件名", "春季课程PPT.pptx" not in t2)
    check("目录还在", "研报数据集\\" in t2)

    print("[离线盘标记]")
    app.db.con.execute("UPDATE disks SET volume_serial=0, root=? WHERE id=?",
                       (os.path.join(WORK, "拔掉的盘"), disk_id))
    app.db.con.commit()
    app.refresh_disks()
    root.update()
    vals = app.disk_tree.item(app.disk_tree.get_children()[0], "values")
    check("显示未连接", vals[0] == "未连接", vals)
    app.search_var.set("春季")
    app.do_search()
    root.update()
    rows3 = app.res_tree.get_children()
    check("离线也能搜到", len(rows3) == 1, len(rows3))
    if rows3:
        check("结果标注未连接", "（未连接）" in app.res_tree.item(rows3[0], "values")[0],
              app.res_tree.item(rows3[0], "values")[0])

    check("离线结果可复制而不可打开", app.open_btn.instate(["disabled"])
          and not app.copy_btn.instate(["disabled"]))
    check("离线操作为重新关联", app.update_btn.cget("text") == "重新关联")
    check("未连接时禁止扫描并可重新关联",
          app.disk_menu.entrycget("更新索引", "state") == "disabled"
          and app.disk_menu.entrycget("重新关联…", "state") == "normal")
    print("[布局]")
    root.update_idletasks()
    check("结果表完整显示", inside(app.res_tree))
    check("进度和取消只在扫描时显示", not app.progress.winfo_ismapped()
          and not app.cancel_btn.winfo_ismapped())
    app._scan_controls(True)
    root.update()
    check("扫描进度、取消按钮可见", inside(app.progress) and inside(app.cancel_btn))
    check("扫描中禁止写库", app.update_btn.instate(["disabled"])
          and app.library_menu.entrycget("切换主库…", "state") == "disabled")
    app._scan_controls(False)
    root.update()
    check("扫描后按钮恢复", not app.update_btn.instate(["disabled"])
          and app.library_menu.entrycget("切换主库…", "state") == "normal")
    check("结果表高度够用", app.res_tree.winfo_height() >= 300, app.res_tree.winfo_height())
    total_col = sum(app.res_tree.column(c)["width"]
                    for c in ("#0", "disk", "where", "size", "time", "lib"))
    check("六列能一屏放下", total_col <= app.res_tree.winfo_width() + 8,
          (total_col, app.res_tree.winfo_width()))
    check("窗口标题带版本", root.title() == f"{v2.APP_NAME} v{v2.APP_VERSION}", root.title())
    check("状态栏标出搜索范围与关键词", "搜索范围：" in app.status_var.get() and "春季" in app.status_var.get())

    print("[便携库导出]")
    snap = os.path.join(WORK, "便携.db")
    size = app.db.export_snapshot(snap)
    check("导出便携库成功", size > 0, size)
    info = v2.peek_library(snap)
    check("便携库里有这块盘", info["disks"] == 1, info)
    other = v2.IndexDB(snap)
    check("便携库换机可搜", len(other.search("春季")) == 1, len(other.search("春季")))
    other.con.close()

    print("[认领盘]")
    app.db.rebind_disk(disk_id, src)
    app.refresh_disks()
    root.update()
    vals = app.disk_tree.item(app.disk_tree.get_children()[0], "values")
    check("认领后显示在线", vals[0] == "在线", vals)
    app.search_var.set("春季")
    app.do_search()
    root.update()
    check("认领后照常搜到", len(app.res_tree.get_children()) == 1)

    print("[多库并存] 附加库只读挂进来，当前库不动")
    src2 = os.path.join(WORK, "老电脑数据")
    os.makedirs(os.path.join(src2, "资料", "项目A"))
    with open(os.path.join(src2, "资料", "项目A", "春季评审意见.docx"), "w", encoding="utf-8") as f:
        f.write("q" * 80)
    lib2_path = os.path.join(WORK, "老电脑库.db")
    db2 = v2.IndexDB(lib2_path)
    rid, _ = db2.add_disk("老电脑资料盘", src2)
    db2.scan(rid, src2, "full")
    db2.con.close()

    app._attach_library(lib2_path, "老电脑库")
    app.save_extra_libs()
    app.refresh_disks()
    root.update()
    app.tabs["manage"].invoke()
    root.update()
    check("索引源和附加库完整显示", inside(app.disk_tree) and inside(app.extra_tree))
    check("附加库出现在列表", len(app.extra_tree.get_children()) == 1,
          app.extra_tree.get_children())
    check("当前库没被替换",
          os.path.abspath(app.db.path) == os.path.abspath(os.environ["DIRINDEX_DB"]))
    scope_vals = app.scope_box.cget("values")
    check("作用域里有「库名 / 盘名」", "老电脑库 / 老电脑资料盘" in scope_vals, scope_vals)
    check("注册表落盘", os.path.isfile(app._registry_file()))

    app.scope_box.set("全部索引源")
    app.search_var.set("春季")
    app.do_search()
    root.update()
    rows4 = app.res_tree.get_children()
    check("两个库一起搜到 2 条", len(rows4) == 2, len(rows4))
    libs = [app.res_tree.item(r, "values")[4] for r in rows4]
    check("结果标出「来自哪个库」", sorted(libs) == ["主库", "老电脑库"], libs)
    check("计数标了库分布", "附加库" in app.count_var.get(), app.count_var.get())

    app.scope_box.set("老电脑库 / 老电脑资料盘")
    app.do_search()
    root.update()
    rows5 = app.res_tree.get_children()
    check("按附加库里的盘过滤只剩 1 条", len(rows5) == 1, len(rows5))
    check("剩下的来自附加库",
          app.res_tree.item(rows5[0], "values")[4] == "老电脑库" if rows5 else False)

    from tkinter import messagebox
    captured = {}
    orig_info = messagebox.showinfo
    messagebox.showinfo = lambda *a, **k: captured.setdefault("args", a)
    try:
        app.res_tree.selection_set(rows5[0])
        app.open_selected()
    finally:
        messagebox.showinfo = orig_info
    check("点附加库的结果说清「不在这台电脑」",
          captured and "不在本机" in captured["args"][0], captured)
    check("提示里给出原电脑上的线索",
          captured and "资料\\项目A" in captured["args"][1], captured)

    print("[按盘导出子库]")
    subset = os.path.join(WORK, "当前库-单盘.db")
    app.db.export_subset(subset, [disk_id])
    sinfo = v2.peek_library(subset)
    check("子库只有 1 块盘", sinfo["disks"] == 1, sinfo)
    disk_nodes = app.db.con.execute("SELECT COUNT(*) FROM nodes WHERE disk=?",
                                   (disk_id,)).fetchone()[0]
    check("子库只含这块盘的条目", sinfo["nodes"] == disk_nodes, (sinfo, disk_nodes))

    print("[附加库读不到时不拖垮搜索]")
    copy_path = os.path.join(WORK, "副本库.db")
    shutil.copy2(lib2_path, copy_path)
    app._attach_library(copy_path, "副本库")
    app.save_extra_libs()
    app.refresh_disks()

    def boom(*a, **k):
        raise v2.sqlite3.OperationalError("disk I/O error")

    app.extra[-1]["db"].search = boom
    app.scope_box.set("全部索引源")
    app.search_var.set("春季")
    app.do_search()
    root.update()
    check("坏库不拖垮搜索，仍搜到 2 条", len(app.res_tree.get_children()) == 2,
          len(app.res_tree.get_children()))
    check("状态里写明有库读不到", "无法读取" in app.count_var.get(), app.count_var.get())
    app.extra.pop()["db"].con.close()
    app.save_extra_libs()
    app.refresh_disks()

    print("[重开软件会自动挂回附加库]")
    root2 = tk.Toplevel(root)
    app2 = v2.IndexerApp(root2)
    root2.update()
    check("重开后附加库还在", len(app2.extra) == 1, len(app2.extra))
    check("重开后等待用户搜索", not app2.res_tree.get_children() and app2.view == "manage")
    app2.search_var.set("春季")
    app2.do_search()
    root2.update()
    check("重开后跨库命中 2 条", len(app2.res_tree.get_children()) == 2,
          len(app2.res_tree.get_children()))
    app2._on_close()
    root2.wait_window()

    print("[移除附加库]")
    orig_ask = messagebox.askyesno
    messagebox.askyesno = lambda *a, **k: True
    try:
        app.extra_tree.selection_set("0")
        app.remove_library()
    finally:
        messagebox.askyesno = orig_ask
    app.refresh_disks()
    root.update()
    check("移除后列表空了", len(app.extra) == 0, len(app.extra))
    check("移除只是不做检索，文件还在", os.path.isfile(lib2_path))
    app.search_var.set("春季")
    app.do_search()
    root.update()
    check("移除后只剩当前库 1 条", len(app.res_tree.get_children()) == 1,
          len(app.res_tree.get_children()))

    print("[换用库]")
    app._replace_library(snap)
    root.update()
    check("换库后还能搜到", len(app.db.search("春季")) == 1, len(app.db.search("春季")))
    backups = [p for p in os.listdir(os.path.dirname(app.db.path)) if ".bak-" in p]
    check("换库前留了备份", len(backups) >= 1, backups)

    print("[主要操作入口]")
    app.tabs["manage"].invoke()
    root.update()
    buttons = {w.cget("text").strip(): w for w in all_buttons(root)
               if w.winfo_class() in ("TButton", "TMenubutton") and w.winfo_ismapped()}
    for name in ("索引管理", "搜索结果", "搜索", "清空", "添加索引源", "更多操作", "浏览目录",
                 "索引库", "添加附加库", "下载前查重", "目录查重"):
        check(f"「{name}」可见且在窗口内", name in buttons and inside(buttons[name]), list(buttons))
    for menu, labels in ((app.library_menu, ("切换主库…", "导出便携库…", "打开库文件夹")),
                         (app.add_menu, ("添加硬盘…", "添加目录…", "新建网盘 / 自定义清单…")),
                         (app.disk_menu, ("重新关联…", "导出所选索引（.db）…", "导出清单（TXT 和 Word）…"))):
        for name in labels:
            check(f"菜单有「{name}」", menu.index(name) is not None)

    print("[库体积]")
    size = app.db.db_size()
    print(f"  库体积：{v2.human_size(size)}")
    check("库体积小", size < 2 * 1024 * 1024, size)

    print("[v2.3 主列表 / 备份日期 / 虚拟源 / 查重窗口]")
    check("主列表为 8 列（名称 + 7）",
          tuple(app.disk_tree.cget("columns")) == v2.DISK_COLUMNS,
          app.disk_tree.cget("columns"))
    vals8 = app.disk_tree.item(app.disk_tree.get_children()[0], "values")
    check("每行给出 7 个值", len(vals8) == 7, vals8)
    check("状态列仍是第 1 个值",
          vals8[0] in ("在线", "未连接", "自定义"), vals8)
    check("备份日期默认「未记录」", vals8[2] == "未记录", vals8)
    check("普通文件夹空间列显示 -", vals8[3] == "-", vals8)

    app.db.set_backup_date(disk_id, "2026-12-04")
    app.refresh_disks()
    root.update()
    check("备份日期写入并显示",
          app.disk_tree.item(app.disk_tree.get_children()[0], "values")[2] == "2026-12-04")
    app.disk_tree.selection_set(str(disk_id))
    root.update()
    app.edit_backup_date()
    root.update()
    date_dialog = root.grab_current()
    date_buttons = {w.cget("text"): w for w in all_buttons(date_dialog) if w.winfo_class() == "TButton"}
    date_buttons["清空"].invoke()
    date_buttons["取消"].invoke()
    root.update()
    check("取消日期编辑保留原值", app.disk_rows[disk_id]["backup_date"] == "2026-12-04")
    app.clear_search()
    cloud_id, n = app.db.add_custom_disk(
        "百度网盘-主号", "5 TB", "320 GB",
        "漫威动画合集\n/学术资料/2016会议/论文\n根目录\n├── 课程资料\n│   ├── 课件\n")
    app.refresh_disks()
    root.update()
    check("虚拟源出现在列表", len(app.disk_tree.get_children()) == 2)
    cloud_row = app.disk_tree.item(str(cloud_id), "values")
    check("虚拟源状态为自定义", cloud_row[0] == "自定义", cloud_row)
    check("虚拟源总空间取手工值", cloud_row[3] == "5 TB", cloud_row)
    check("虚拟源剩余空间取手工值", cloud_row[5] == "320 GB", cloud_row)
    app.search_var.set("课件")
    app.do_search()
    root.update()
    check("网盘条目并入全局搜索", len(app.res_tree.get_children()) == 1,
          len(app.res_tree.get_children()))
    if app.res_tree.get_children():
        check("搜索结果标出网盘来源",
              "网盘/自定义" in app.res_tree.item(
                  app.res_tree.get_children()[0], "values")[0])
    app.clear_search()

    app.open_dedupe()
    root.update()
    check("查重窗口能打开", app.dedupe_win is not None)
    check("查重窗口标只读", "只读" in app.dedupe_win.top.title())
    check("查重默认按「整体相同」比较", app.dedupe_win.mode.get() == "整体相同",
          app.dedupe_win.mode.get())
    check("默认范围是全部盘互查", app.dedupe_win.scope.current() == 1,
          app.dedupe_win.scope.current())
    dup = app.dedupe_win
    dup.mode.current(1)
    dup.mode.event_generate("<<ComboboxSelected>>")
    check("名称精确模式禁用相似度", dup.level.instate(["disabled"]))
    dup.min_len.set("0")
    dup.run()
    check("非法字符数给出修正范围", not dup.busy and "1 到 12" in dup.status.get())
    dup.pick_disks()
    root.update()
    picker = root.grab_current()
    chosen = next(w for w in all_buttons(picker) if w.winfo_class() == "Treeview")
    chosen.focus_force()
    root.update()
    chosen.event_generate("<Down>")
    chosen.event_generate("<space>")
    check("可用键盘选取来源", chosen.set("1", "choice") == "未选")
    next(w for w in all_buttons(picker) if w.winfo_class() == "TButton"
         and w.cget("text").startswith("确定")).invoke()
    check("确定后切换到指定来源", dup.scope.current() == 2 and len(dup.disk_filter) == 1)
    dup.top.geometry("920x550")
    dup.scope.current(1)
    dup.min_len.set("2")
    dup.run()
    check("比对期间锁定过滤条件", dup.scope.instate(["disabled"]))
    for _ in range(80):
        root.update()
        if not dup.busy:
            break
        time.sleep(0.05)
    check("精确比对完成后保留选项状态", not dup.busy and dup.scope.instate(["!disabled", "readonly"])
          and dup.level.instate(["disabled"]))
    check("最小窗口保留查重操作栏", all(inside(w, dup.top) for w in
          (dup.words_btn, dup.run_btn, dup.open_btn, dup.copy_btn)))
    app.dedupe_win.edit_exclude()
    root.update()
    excl_dlg = [w for w in app.dedupe_win.top.winfo_children()
                if w.winfo_class() == "Toplevel"]
    check("排除名单窗口能打开", bool(excl_dlg))
    for w in excl_dlg:
        w.destroy()
    app.dedupe_win._close()
    root.update()

    print("[下载前查重：贴标题就能搜]")
    app.open_title_search()
    root.update()
    check("下载前查重窗口能打开", app.title_win is not None)
    app.title_win.text.insert("1.0", "春季课程PPT（完结）\nhttps://example.com/s/demo")
    app.title_win.run()
    for _ in range(80):
        root.update()
        time.sleep(0.05)
        if not app.title_win.busy:
            break
    rows = app.title_win.tree.get_children()
    check("按标题搜到已有资源", len(rows) == 1, len(rows))
    if rows:
        vals = app.title_win.tree.item(rows[0], "values")
        check("结果按资源汇总并给出大小和文件数",
              app.title_win.tree.item(rows[0], "text") == "研报数据集"
              and vals[1] == "420 B" and vals[2] == "2", vals)
    app.title_win._close()
    root.update()

    print("[自动导入旧库：换新 exe 后不用重扫]")
    old_dir = os.path.join(WORK, "旧版软件目录", "库")
    os.makedirs(old_dir, exist_ok=True)
    odb = v2.IndexDB(os.path.join(old_dir, "index.db"))
    oid, _ = odb.add_disk("旧库里的盘", src)
    odb.scan(oid, src, "full")
    odb.con.close()
    fresh_root = tk.Toplevel(root)
    fresh = v2.IndexerApp(fresh_root, os.path.join(WORK, "新位置", "index.db"))
    fresh_root.update()
    check("新位置一开始是空库", len(fresh.disk_tree.get_children()) == 0)
    note = fresh._auto_import_library([old_dir, os.path.join(WORK, "旧版软件目录")])
    check("自动找到并导入旧库",
          "已自动导入" in note and len(fresh.db.disks()) == 1, note)
    check("已经有库时不会重复导入", fresh._auto_import_library([old_dir]) == "")
    fresh._on_close()
    fresh_root.wait_window()
    root.update()

    print("[长文本显示：自适应列宽 / 省略号 / 悬停与滚动]")
    long_name = "超长索引源名称_" * 6
    cid2, _ = app.db.add_custom_disk(long_name, "123.45 TB", "0.5 TB", "条目A\n")
    app.refresh_disks()
    root.update()
    iid2 = str(cid2)
    check("完整文本被记录", app.cell_full[(iid2, "#0")] == long_name)
    shown = app.disk_tree.item(iid2, "text")
    check("显示文本截断成省略号", shown.endswith("…") and len(shown) < len(long_name), shown)
    check("单元格完整值可取回", app._disk_cell_full(iid2, "#0") == long_name)
    check("管理页使用全宽", app.disk_tree.winfo_width() >= 0.9 * root.winfo_width(),
          app.disk_tree.winfo_width())
    iid0 = app.disk_tree.get_children()[0]
    upd_full = app.cell_full[(iid0, "updated")]
    check("上次更新列只显示日期且不被截断",
          len(upd_full) == 10 and app.disk_tree.item(iid0, "values")[1] == upd_full,
          (upd_full, app.disk_tree.item(iid0, "values")[1]))
    check("悬停提示给出精确到分钟的时间",
          len(app.cell_tip[(iid0, "updated")]) == 16
          and app.cell_tip[(iid0, "updated")].startswith(upd_full),
          app.cell_tip[(iid0, "updated")])
    total_w = sum(app.disk_tree.column(c)["width"]
                  for c in ("#0",) + v2.DISK_COLUMNS)
    check("8 列总宽不超出表格（不出现横向滚动条）",
          total_w <= app.disk_tree.winfo_width() + 2,
          (total_w, app.disk_tree.winfo_width()))

    app.disk_col_locked.add("#0")
    app.disk_tree.column("#0", width=60)
    app.refresh_disks()
    root.update()
    check("手动拖过的列保持手动宽度",
          app.disk_tree.column("#0")["width"] == 60, app.disk_tree.column("#0")["width"])
    app._autofit_disk_columns(only={"#0"}, force=True)
    check("强制自适应会解除锁定并加宽",
          app.disk_tree.column("#0")["width"] > 60
          and "#0" not in app.disk_col_locked, app.disk_tree.column("#0")["width"])

    app.disk_tree.selection_set(iid2)
    app._start_row_marquee()
    check("选中行滚动已启动",
          app._marquee is not None and "#0" in app._marquee["cols"], app._marquee)
    before = app.disk_tree.item(iid2, "text")
    app._marquee_tick()
    after = app.disk_tree.item(iid2, "text")
    check("滚动会移动文本", after != before, (before, after))
    app._stop_row_marquee()
    check("停止后还原静态截断文本", app.disk_tree.item(iid2, "text").endswith("…"))

    print("[双击就地编辑：名称 / 空间]")
    app._end_edit(commit=False)
    app.disk_tree.selection_set(iid2)
    root.update()
    nodes_before = app.cell_full[(iid2, "items")]
    app._begin_edit(iid2, "#0")
    check("双击名称出现输入框", app._edit_widget is not None)
    if app._edit_widget:
        app._edit_widget["var"].set("改过的新名字")
        app._end_edit(True)
    root.update()
    check("改名写进列表", app.disk_tree.item(iid2, "text") == "改过的新名字",
          app.disk_tree.item(iid2, "text"))
    check("改名后条目数不变", app.cell_full[(iid2, "items")] == nodes_before)
    check("改名同步到搜索范围下拉", "改过的新名字" in app.scope_box.cget("values"))
    app._begin_edit(iid2, "total")
    if app._edit_widget:
        app._edit_widget["var"].set("9.99 TB")
        app._end_edit(True)
    root.update()
    check("双击总空间可改", app.disk_tree.item(iid2, "values")[3] == "9.99 TB",
          app.disk_tree.item(iid2, "values")[3])
    app._begin_edit(iid2, "#0")
    if app._edit_widget:
        app._edit_widget["var"].set("")
        captured = {}
        orig_err = messagebox.showerror
        messagebox.showerror = lambda *a, **k: captured.setdefault("args", a)
        try:
            app._end_edit(True)
        finally:
            messagebox.showerror = orig_err
        check("空名字被拒绝并提示", captured and "不能为空" in captured["args"][1], captured)
    check("编辑结束后输入框消失", app._edit_widget is None)

    print("[添加网盘弹窗：按钮必须完整显示在窗口内]")
    app._custom_dialog(None)
    root.update()

    dlg = [w for w in root.winfo_children() if w.winfo_class() == "Toplevel"][-1]
    dlg.update_idletasks()
    save_btn = [b for b in all_buttons(dlg) if b.winfo_class() == "TButton"
                and b.cget("text") == "保存"]
    check("弹窗里有「保存」按钮", bool(save_btn))
    if save_btn:
        b = save_btn[0]
        bottom = b.winfo_rooty() + b.winfo_height() - dlg.winfo_rooty()
        right = b.winfo_rootx() + b.winfo_width() - dlg.winfo_rootx()
        check("「保存」完整显示在弹窗内",
              bottom <= dlg.winfo_height() and right <= dlg.winfo_width()
              and b.winfo_rooty() >= dlg.winfo_rooty(), (bottom, right, dlg.winfo_geometry()))
    check("弹窗没有超出屏幕",
          dlg.winfo_rooty() >= 0 and dlg.winfo_rooty() + dlg.winfo_height()
          <= dlg.winfo_screenheight(), dlg.winfo_geometry())
    dlg.destroy()
    root.update()

    print("[v3.0 右键编辑清单 / Tab 分级 / 保存后重开]")
    # 换入的快照是在离线状态下导出的，先关联回测试目录，再验证在线菜单。
    app.db.rebind_disk(disk_id, src)
    outline = "A\n\tA1\n\t\tA11\n\t\tA12\n\tA2\n" + "很长的目录名" * 16 + "\nB"
    manual_id, _ = app.db.add_custom_disk("手工目录", "", "", outline)
    app.refresh_disks()
    menu = app.disk_menu
    for did, custom in ((disk_id, False), (manual_id, True)):
        app.disk_tree.see(str(did))
        root.update()
        x, y, w, h = app.disk_tree.bbox(str(did), "#0")
        with patch.object(menu, "tk_popup"):
            app._on_disk_right_click(SimpleNamespace(y=y + h // 2, x_root=0, y_root=0))
        check("仅自定义清单可编辑", (menu.entrycget("编辑清单*", "state") == "normal") == custom)
        check("仅在线本地来源可更新索引", (menu.entrycget("更新索引", "state") == "normal") != custom)
        check("两种盘均能重命名", menu.entrycget("重命名…", "state") == "normal")
    menu.invoke("编辑清单*")
    root.update()
    dlg = root.grab_current()
    body = next(w for w in all_buttons(dlg) if w.winfo_class() == "Text")
    check("原层级自动载入", body.get("1.0", "end-1c") == outline)
    check("超长名称不会挤掉编辑区", body.winfo_width() > dlg.winfo_width() // 3, body.winfo_width())
    body.focus_force()
    root.update()
    body.mark_set("insert", "4.end")
    body.event_generate("<Return>")
    body.insert("insert", "A13")
    body.mark_set("insert", "end-1c")
    body.event_generate("<Return>")
    body.event_generate("<Tab>")
    body.insert("insert", "B1")
    body.event_generate("<Shift-Tab>")
    check("退一级", body.get("end-2c linestart", "end-1c") == "B1")
    body.event_generate("<Tab>")
    updated = outline.replace("\n\tA2", "\n\t\tA13\n\tA2") + "\n\tB1"
    check("回车同级，Tab 进入下一级", body.get("1.0", "end-1c") == updated)
    next(w for w in all_buttons(dlg) if w.winfo_class() == "TButton" and w.cget("text") == "保存").invoke()
    root.update()
    check("新增目录能按原层级查到", app.db.search("A13", manual_id)[0]["rel"] == "A\\A1\\A13")
    check("更新按钮切换为编辑清单", app.update_btn.cget("text") == "编辑清单")
    app.update_btn.invoke()
    root.update()
    dlg = root.grab_current()
    body = next(w for w in all_buttons(dlg) if w.winfo_class() == "Text")
    check("再次编辑保留新旧目录", body.get("1.0", "end-1c") == updated)
    import_path = os.path.join(WORK, "增补.txt")
    with open(import_path, "w", encoding="utf8") as f:
        f.write("手工增补\\新一项")
    actions = {w.cget("text"): w for w in all_buttons(dlg) if w.winfo_class() == "TButton"}
    with patch("tkinter.filedialog.askopenfilename", return_value=import_path):
        actions["追加 TXT…"].invoke()
        appended = body.get("1.0", "end-1c")
        check("追加不覆盖原清单", appended.startswith(updated + "\n") and "新一项" in appended)
        with patch.object(messagebox, "askyesno", return_value=False) as confirm:
            actions["替换内容…"].invoke()
            check("替换可拒绝且默认不覆盖", confirm.call_args.kwargs["default"] == "no"
                  and body.get("1.0", "end-1c") == appended)
        with patch.object(messagebox, "askyesno", return_value=True):
            actions["替换内容…"].invoke()
        check("替换仅修改草稿", "A11" not in body.get("1.0", "end-1c")
              and app.db.custom_outline(manual_id) == updated)
    body.delete("1.0", "end")
    next(w for w in all_buttons(dlg) if w.winfo_class() == "TButton" and w.cget("text") == "取消").invoke()
    check("取消编辑不改库", app.db.custom_outline(manual_id) == updated)
    root.update()
    collision, _ = app.db.add_custom_disk("全部索引源", "", "", "测试范围")
    app.refresh_disks()
    app.disk_tree.selection_set(str(collision))
    root.update()
    app.search_var.set("A13")
    app.do_search()
    check("同名索引源按所选来源搜索", not app.res_tree.get_children())
    app.scope_box.current(0)
    app.do_search()
    check("同名索引源不覆盖全库范围", len(app.res_tree.get_children()) == 1)
    check("无界面回调异常", not errors, errors)
    app._on_close()
    root.mainloop()
    return 1 if FAILS else 0


if __name__ == "__main__":
    try:
        code = main()
    finally:
        shutil.rmtree(WORK, ignore_errors=True)
    print("")
    if FAILS:
        print(f"共 {len(FAILS)} 项失败：{FAILS}")
    else:
        print("全部通过")
    sys.exit(code)
