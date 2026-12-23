# -*- coding: utf-8 -*-
"""v2 索引库自检：全量入库、增量更新、删除、搜索路径是否正确。"""

import os
import shutil
import sqlite3
import sys
from pathlib import Path
import tempfile
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import library as v2  # noqa: E402

HERE = str(Path(__file__).resolve().parents[1])
FAILS = []


def check(name, cond, extra=""):
    print(("  PASS  " if cond else "  FAIL  ") + name + ("" if cond else f"   <- {extra}"))
    if not cond:
        FAILS.append(name)


def build(src):
    os.makedirs(os.path.join(src, "研报数据集", "2023"))
    os.makedirs(os.path.join(src, "实验数据", "深层", "更深"))
    os.makedirs(os.path.join(src, "empty_dir"))
    with open(os.path.join(src, "研报数据集", "2023", "1.txt"), "w", encoding="utf-8") as f:
        f.write("a" * 100)
    with open(os.path.join(src, "研报数据集", "2023", "2.txt"), "w", encoding="utf-8") as f:
        f.write("b" * 200)
    with open(os.path.join(src, "研报数据集", "说明.md"), "w", encoding="utf-8") as f:
        f.write("c" * 50)
    with open(os.path.join(src, "实验数据", "深层", "更深", "data.bin"), "wb") as f:
        f.write(b"\0" * 1024)
    with open(os.path.join(src, "root.log"), "w", encoding="utf-8") as f:
        f.write("d" * 10)


def main():
    work = tempfile.mkdtemp(prefix="v2test_")
    try:
        src = os.path.join(work, "实验室数据")
        os.makedirs(src)
        build(src)

        db = v2.IndexDB(os.path.join(work, "index.db"))
        disk_id, created = db.add_disk("实验室盘", src)
        check("新增盘成功", created is True)
        check("识别成目录盘", db.identify(src)["kind"] == "folder",
              db.identify(src)["kind"])
        check("拿到卷序列号", db.identify(src)["volume_serial"] != 0,
              db.identify(src)["volume_serial"])

        res = db.scan(disk_id, src, "full")
        d = [x for x in db.disks() if x["id"] == disk_id][0]
        check("条目总数 = 12", d["total_nodes"] == 12, d["total_nodes"])
        check("文件数 = 5", d["total_files"] == 5, d["total_files"])
        check("总大小 = 1384", d["total_size"] == 1384, d["total_size"])

        hits = db.search("1.txt")
        check("搜到 1.txt", len(hits) == 1, len(hits))
        check("路径拼对（以扫描根为基准）", hits[0]["rel"] == "研报数据集\\2023\\1.txt",
              hits[0]["rel"] if hits else "-")
        root_hit = db.one_entry([r for r in db.con.execute(
            "SELECT id FROM nodes WHERE disk=? AND parent=0", (disk_id,))][0][0])
        check("根节点的相对路径为空", root_hit["rel"] == "", root_hit["rel"])

        dir_hits = db.search("2023")
        check("能搜到文件夹", len(dir_hits) == 1 and dir_hits[0]["is_dir"] == 1,
              [(h["rel"], h["is_dir"]) for h in dir_hits])

        check("全库盘数 = 1", len(db.disks()) == 1)

        print("\n[增量更新] 造三类变化：新增文件 / 删除文件 / 改名 + 删目录")
        time.sleep(1.2)
        with open(os.path.join(src, "研报数据集", "2023", "3.txt"), "w", encoding="utf-8") as f:
            f.write("e" * 150)
        os.remove(os.path.join(src, "实验数据", "深层", "更深", "data.bin"))
        os.rename(os.path.join(src, "研报数据集", "说明.md"),
                  os.path.join(src, "研报数据集", "说明2.md"))
        os.rmdir(os.path.join(src, "empty_dir"))

        db.scan(disk_id, src, "incr")
        d = [x for x in db.disks() if x["id"] == disk_id][0]
        check("增量后总数 = 11", d["total_nodes"] == 11, d["total_nodes"])
        check("增量后文件数 = 5（+1 -1）", d["total_files"] == 5, d["total_files"])
        check("增量后大小 = 510（删掉 1024 的 data.bin）", d["total_size"] == 510, d["total_size"])

        check("新增文件搜得到", len(db.search("3.txt")) == 1)
        check("删掉的文件搜不到", len(db.search("data.bin")) == 0,
              [h["rel"] for h in db.search("data.bin")])
        check("改名后的搜得到", len(db.search("说明2.md")) == 1)
        check("旧名字搜不到", len(db.search("说明.md")) == 0,
              [h["rel"] for h in db.search("说明.md")])
        check("删掉的目录搜不到", len(db.search("empty_dir")) == 0,
              [h["rel"] for h in db.search("empty_dir")])

        print("\n[原地再增量一次] 应该没有变化")
        db.scan(disk_id, src, "incr")
        d = [x for x in db.disks() if x["id"] == disk_id][0]
        check("数值没被改坏", d["total_nodes"] == 11 and d["total_files"] == 5,
              (d["total_nodes"], d["total_files"]))

        print("\n[全量重建]")
        db.scan(disk_id, src, "full")
        d = [x for x in db.disks() if x["id"] == disk_id][0]
        check("全量后数值一致", (d["total_nodes"], d["total_files"], d["total_size"]) == (11, 5, 510),
              (d["total_nodes"], d["total_files"], d["total_size"]))

        print("\n[增量：整块新目录]")
        time.sleep(1.2)
        os.makedirs(os.path.join(src, "新目录", "子目录"))
        with open(os.path.join(src, "新目录", "子目录", "new.txt"), "w", encoding="utf-8") as f:
            f.write("n" * 60)
        db.scan(disk_id, src, "incr")
        d = [x for x in db.disks() if x["id"] == disk_id][0]
        check("新增两层目录后条目 = 14", d["total_nodes"] == 14, d["total_nodes"])
        check("新增目录里的文件 = 6", d["total_files"] == 6, d["total_files"])
        check("新增目录推进大小", d["total_size"] == 570, d["total_size"])
        check("新目录搜得到", len(db.search("新目录")) == 1)
        check("子目录搜得到", len(db.search("子目录")) == 1)
        check("新目录里的文件搜得到", len(db.search("new.txt")) == 1)

        print("\n[离线盘也能搜]")
        db.con.execute("UPDATE disks SET volume_serial=0, root=? WHERE id=?",
                       (os.path.join(work, "不存在的盘", "实验室数据"), disk_id))
        db.con.commit()
        d = [x for x in db.disks() if x["id"] == disk_id][0]
        check("标记为未连接", d["online"] is False, d["online"])
        check("离线仍能搜到", len(db.search("1.txt")) >= 1)
        check("离线结果带盘名", d["name"] == "实验室盘")

        print("\n[异常路径] 扫描不存在的目录不应毁库")
        before = [x for x in db.disks() if x["id"] == disk_id][0]["total_nodes"]
        try:
            db.scan(disk_id, os.path.join(work, "不存在"), "full")
        except OSError as exc:
            print("  捕获到 OSError（预期内）:", exc)
        after = [x for x in db.disks() if x["id"] == disk_id][0]["total_nodes"]
        check("失败后旧索引还在", after == before, (before, after))

        print("\n[移除盘]")
        db.delete_disk(disk_id)
        check("盘已删除", len(db.disks()) == 0)
        check("搜不到任何东西", len(db.search("1.txt")) == 0)

        print("\n[库位置策略]")
        check("默认库在软件旁的「库」里",
              v2.default_db_path() == os.path.join(HERE, "库", "index.db"),
              v2.default_db_path())
        check("库目录可写", v2.can_write_dir(v2.portable_db_dir()))
        blocked = os.path.join(src, "root.log", "库")
        check("目标不是目录时无法写入", not v2.can_write_dir(blocked))
        check("本地盘识别为固定盘", v2.is_local_fixed_drive(HERE) is True)
        check("库用 WAL", db.con.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal",
              db.con.execute("PRAGMA journal_mode").fetchone()[0])
        old_portable = v2.portable_db_dir
        v2.portable_db_dir = lambda: blocked
        check("写不进去时退回本地", v2.default_db_path() ==
              os.path.join(v2.LOCAL_DB_DIR, "index.db"), v2.default_db_path())
        v2.portable_db_dir = old_portable
        check("网盘目录能识别", v2.is_synced_dir(os.path.join("D:\\", "OneDrive", "x")) is True)
        check("普通目录不误判", v2.is_synced_dir(HERE) is False)

        print("\n[便携库：把库拷到另一台电脑]")
        src_db = v2.IndexDB(os.path.join(work, "source.db"))
        sid, _ = src_db.add_disk("实验室盘", src)
        src_db.scan(sid, src, "full")
        snap = os.path.join(work, "便携.db")
        snap_size = src_db.export_snapshot(snap)
        check("导出的便携库有内容", snap_size > 0, snap_size)
        check("导出是单文件（没有 -wal 残留）", not os.path.exists(snap + "-wal"))
        info = v2.peek_library(snap)
        check("peek 认出 1 块盘", info["disks"] == 1, info)
        check("peek 条目数与源库一致",
              info["nodes"] == src_db.con.execute("SELECT COUNT(*) FROM nodes").fetchone()[0],
              info["nodes"])
        src_db.con.close()

        moved = v2.IndexDB(snap)          # 相当于在另一台电脑上打开这份库
        hits = moved.search("1.txt")
        check("换到别的电脑也能搜", len(hits) == 1, len(hits))
        check("换机后相对路径照样拼对",
              hits and hits[0]["rel"] == "研报数据集\\2023\\1.txt",
              hits[0]["rel"] if hits else "-")

        print("\n[认领盘：换了盘/换了电脑后重新绑定]")
        moved.con.execute("UPDATE disks SET volume_serial=?, root=? WHERE id=?",
                          (424242, os.path.join(work, "不在这儿"), sid))
        moved.con.commit()
        d = [x for x in moved.disks() if x["id"] == sid][0]
        check("假序列号后判为未连接", d["online"] is False, d["online"])
        n_before = moved.con.execute(
            "SELECT COUNT(*) FROM nodes WHERE disk=?", (sid,)).fetchone()[0]
        moved.rebind_disk(sid, src)
        d = [x for x in moved.disks() if x["id"] == sid][0]
        check("认领后恢复在线",
              d["online"] is True and
              os.path.normcase(d["resolved_root"]) == os.path.normcase(src),
              (d["online"], d["resolved_root"]))
        check("认领后条目数没变",
              moved.con.execute("SELECT COUNT(*) FROM nodes WHERE disk=?", (sid,)
                                ).fetchone()[0] == n_before, n_before)
        check("认领后搜索正常", len(moved.search("1.txt")) == 1)

        rel_src = os.path.relpath(src, v2.volume_root_of(src))
        cur = moved.con.execute(
            "INSERT INTO disks(name,kind,root,volume_serial,volume_label,fs,root_rel,added_ts) "
            "VALUES(?,?,?,?,?,?,?,?)",
            ("另一个假盘", "folder", src, 777, "", "NTFS", rel_src, time.time()))
        dup_id = cur.lastrowid
        moved.con.commit()
        try:
            moved.rebind_disk(dup_id, src)
            check("同一位置不许收两份", False, "居然许了")
        except ValueError as exc:
            check("冲突时指出已关联的来源", "已关联到「实验室盘」" in str(exc), exc)
        unchanged = moved.con.execute(
            "SELECT volume_serial FROM disks WHERE id=?", (dup_id,)).fetchone()[0]
        check("位置冲突时保留原关联", unchanged == 777, unchanged)

        print("\n[库版本标记]")
        check("库版本写成 2", moved.con.execute("PRAGMA user_version").fetchone()[0] == 2,
              moved.con.execute("PRAGMA user_version").fetchone()[0])
        newver = os.path.join(work, "newver.db")
        shutil.copy2(snap, newver)
        con = sqlite3.connect(newver)
        con.execute("PRAGMA user_version=99")
        con.commit()
        con.close()
        try:
            v2.IndexDB(newver)
            check("高版本库要报错", False, "没报错")
        except RuntimeError as exc:
            check("高版本库要报错", "更新版本" in str(exc), exc)
        junk = os.path.join(work, "junk.db")
        con = sqlite3.connect(junk)
        con.execute("CREATE TABLE t(x)")
        con.commit()
        con.close()
        try:
            v2.peek_library(junk)
            check("非库文件要拦下", False, "没拦")
        except ValueError as exc:
            check("非库文件要拦下", "不是硬盘索引库" in str(exc), exc)
        moved.con.close()

        print("\n[按盘导出子库] 只把一块盘导成小库")
        exp_dir = os.path.join(work, "导出用的盘")
        os.makedirs(os.path.join(exp_dir, "资料夹", "2024"))
        with open(os.path.join(exp_dir, "资料夹", "2024", "报告.pdf"), "w", encoding="utf-8") as f:
            f.write("p" * 200)
        eid, _ = db.add_disk("导出测试盘", exp_dir)
        db.scan(eid, exp_dir, "full")
        sub = os.path.join(work, "单盘子库.db")
        size_sub = db.export_subset(sub, [eid])
        check("导出子库成功", size_sub > 0, size_sub)
        info = v2.peek_library(sub)
        check("子库只有 1 块盘", info["disks"] == 1, info)
        check("子库条目数与原库这块盘一致",
              info["nodes"] == db.con.execute(
                  "SELECT COUNT(*) FROM nodes WHERE disk=?", (eid,)).fetchone()[0], info)
        sub_db = v2.IndexDB(sub)
        check("子库里能搜到这块盘的文件", len(sub_db.search("报告.pdf")) == 1)
        check("子库里只有这块盘的条目",
              sub_db.con.execute("SELECT COUNT(DISTINCT disk) FROM nodes").fetchone()[0] == 1)
        sub_db.con.close()
        # 子库自己已经压过一遍：再 VACUUM 一次不应该变小（否则就是虚胖）
        compact = os.path.join(work, "子库再压.db")
        con = sqlite3.connect(sub)
        con.execute("VACUUM INTO ?", (compact,))
        con.close()
        check("子库没有虚胖（再压不会更小）",
              os.path.getsize(compact) <= os.path.getsize(sub),
              (os.path.getsize(compact), os.path.getsize(sub)))

        print("\n[附加库只读] 挂进来的库一个字都不许写")
        ro = v2.IndexDB(sub, readonly=True)
        check("只读库能搜", len(ro.search("报告.pdf")) == 1)
        try:
            ro.con.execute("INSERT INTO disks(name,kind,root) VALUES('x','folder','y')")
            check("只读库拒绝写入", False, "竟然写进去了")
        except sqlite3.OperationalError as exc:
            check("只读库拒绝写入", "readonly" in str(exc).lower(), exc)
        check("只读打开不改版本号",
              ro.con.execute("PRAGMA user_version").fetchone()[0] == v2.DB_VERSION)
        ro.con.close()

        print("\n[体积]")
        size = db.db_size()
        print(f"  库体积：{v2.human_size(size)}")
        check("库体积合理（<20MB）", size < 20 * 1024 * 1024, size)

        db.con.close()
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
