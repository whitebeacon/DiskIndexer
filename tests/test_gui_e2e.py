# -*- coding: utf-8 -*-
"""端到端：真的开界面、填三个框、点开始扫描，验证成品文件是否落地。"""

import os
import shutil
import sys
from pathlib import Path
import tempfile
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import tkinter as tk  # noqa: E402
import dir_indexer as di  # noqa: E402

FAILS = []


def check(name, cond, extra=""):
    print(("  PASS  " if cond else "  FAIL  ") + name + ("" if cond else f"   <- {extra}"))
    if not cond:
        FAILS.append(name)


def main():
    work = tempfile.mkdtemp(prefix="idx_gui_")
    src = os.path.join(work, "实验室数据")
    os.makedirs(os.path.join(src, "研报数据集", "2023"))
    os.makedirs(os.path.join(src, "实验数据"))
    for i in range(3):
        with open(os.path.join(src, "研报数据集", "2023", f"{i + 1}.txt"), "w",
                  encoding="utf-8") as f:
            f.write("x" * (100 * (i + 1)))
    with open(os.path.join(src, "实验数据", "raw.csv"), "w", encoding="utf-8") as f:
        f.write("a,b\r\n1,2\r\n")

    try:
        root = tk.Tk()
        app = di.IndexerApp(root)
        root.update()
        check("窗口标题正确", di.APP_NAME in root.title(), root.title())
        check("有开始按钮", str(app.start_btn.cget("text")) == "开始扫描")
        check("默认不展开到文件", app.files_var.get() is False)
        check("默认输出属性", app.attrs_var.get() is True)
        win_bottom = root.winfo_rooty() + root.winfo_height()
        log_bottom = app.log_text.winfo_rooty() + app.log_text.winfo_height()
        check("日志框完整显示在窗口内", log_bottom <= win_bottom,
              f"win_bottom={win_bottom} log_bottom={log_bottom}")
        check("日志框高度 >= 60px", app.log_text.winfo_height() >= 60,
              app.log_text.winfo_height())

        app.scan_var.set(src)
        app.out_var.set(work)
        app.name_var.set("实验室索引")
        app.files_var.set(True)
        app._start()

        deadline = time.time() + 40
        while time.time() < deadline:
            root.update()
            if app.worker is not None and not app.worker.is_alive():
                # 再多泵几轮，让队列消息全部落到界面上
                for _ in range(30):
                    root.update()
                    time.sleep(0.02)
                break
            time.sleep(0.02)

        txt_path = os.path.join(work, "实验室索引.txt")
        docx_path = os.path.join(work, "实验室索引.docx")
        check("TXT 已生成", os.path.isfile(txt_path), work)
        check("DOCX 已生成", os.path.isfile(docx_path))
        check("没有残留 .part", not os.path.exists(txt_path + ".part"))
        check("TXT 体积不为空", os.path.getsize(txt_path) > 500,
              os.path.getsize(txt_path) if os.path.exists(txt_path) else -1)
        with open(txt_path, encoding="utf-8-sig") as f:
            body = f.read()
        check("TXT 含展开的文件名", "1.txt" in body)
        check("TXT 含真实大小", "100 B" in body)
        check("状态栏显示完成", "完成" in app.status_var.get(), app.status_var.get())
        check("按钮已恢复可点", str(app.start_btn.cget("state")) == "normal")
        check("打开输出目录按钮可用", str(app.open_btn.cget("state")) == "normal")

        root.destroy()
    finally:
        shutil.rmtree(work, ignore_errors=True)

    print("")
    if FAILS:
        print(f"共 {len(FAILS)} 项失败：{FAILS}")
        return 1
    print("全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
