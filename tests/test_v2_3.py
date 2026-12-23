# -*- coding: utf-8 -*-
"""v2.3 自检：无损迁移 / 空间快照 / 备份日期 / 虚拟索引源 / 文本解析 / 目录级查重。

只测数据库与纯计算逻辑，不需要开界面（可在无 tkinter 的解释器上跑）。
"""

import os
import shutil
import sqlite3
import sys
from pathlib import Path
import tempfile
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import comparison
import library as v2
from dir_index_v2 import IndexerApp

FAILS = []


def check(name, cond, extra=""):
    print(("  PASS  " if cond else "  FAIL  ") + name + ("" if cond else f"   <- {extra}"))
    if not cond:
        FAILS.append(name)


# v2.2.1 的原样表结构，用来造一个「旧库」
OLD_SCHEMA = """
CREATE TABLE disks(
    id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, kind TEXT NOT NULL,
    root TEXT, volume_serial INTEGER, volume_label TEXT, fs TEXT, root_rel TEXT,
    added_ts REAL, updated_ts REAL, scan_seconds REAL,
    total_nodes INTEGER DEFAULT 0, total_files INTEGER DEFAULT 0,
    total_size INTEGER DEFAULT 0);
CREATE TABLE nodes(
    id INTEGER PRIMARY KEY, disk INTEGER NOT NULL, parent INTEGER NOT NULL,
    name TEXT NOT NULL, is_dir INTEGER NOT NULL, size INTEGER, mtime REAL,
    dir_mtime REAL, child_count INTEGER DEFAULT 0);
CREATE INDEX idx_nodes_disk_parent ON nodes(disk, parent);
"""


def make_old_db(path, root):
    con = sqlite3.connect(path)
    con.executescript(OLD_SCHEMA)
    con.execute("PRAGMA user_version=2")
    con.execute("INSERT INTO disks(id,name,kind,root,volume_serial,root_rel,added_ts,"
                "total_nodes,total_files,total_size) VALUES(1,?,?,?,?,?,?,?,?,?)",
                ("老实验室盘", "folder", root, 0, "", time.time(), 3, 1, 100))
    con.executemany(
        "INSERT INTO nodes(id,disk,parent,name,is_dir,size,mtime,dir_mtime,child_count) "
        "VALUES(?,?,?,?,?,?,?,?,?)",
        [(1, 1, 0, "扫描根", 1, None, 0, 0, 1),
         (2, 1, 1, "研报数据集", 1, None, 0, 0, 1),
         (3, 1, 2, "1.txt", 0, 100, 0, None, 0)])
    con.commit()
    con.close()


def build_local(root):
    os.makedirs(os.path.join(root, "研报数据集", "2023"), exist_ok=True)
    os.makedirs(os.path.join(root, "漫威动画合集"), exist_ok=True)
    os.makedirs(os.path.join(root, "新建文件夹"), exist_ok=True)
    with open(os.path.join(root, "研报数据集", "2023", "1.txt"), "w", encoding="utf-8") as f:
        f.write("a" * 100)
    with open(os.path.join(root, "漫威动画合集", "poster.jpg"), "wb") as f:
        f.write(b"x" * 250)


def main():
    work = tempfile.mkdtemp(prefix="v23test_")
    try:
        # ---------------------------------------------------------------
        print("\n旧库无损自动迁移")
        old_path = os.path.join(work, "old.db")
        make_old_db(old_path, work)
        db = v2.IndexDB(old_path)
        cols = {r[1] for r in db.con.execute("PRAGMA table_info(disks)")}
        ncols = {r[1] for r in db.con.execute("PRAGMA table_info(nodes)")}
        check("disks 补齐 7 个新字段",
              {"source_type", "total_bytes", "used_bytes", "free_bytes",
               "custom_total_space", "custom_free_space", "backup_date"} <= cols, cols)
        check("nodes 补齐 3 个新字段",
              {"normalized_name", "dir_total_size", "dir_file_count"} <= ncols, ncols)
        check("(is_dir, normalized_name) 索引已建",
              any(r[0] == "idx_nodes_dir_norm" for r in db.con.execute(
                  "SELECT name FROM sqlite_master WHERE type='index'")))
        check("旧数据一条没丢", db.con.execute("SELECT COUNT(*) FROM nodes").fetchone()[0] == 3)
        check("旧库 source_type 回填为 folder",
              db.disks()[0]["source_type"] == "folder", db.disks()[0]["source_type"])
        check("历史条目 normalized_name 已回填",
              db.con.execute("SELECT normalized_name FROM nodes WHERE id=2").fetchone()[0]
              == "研报数据集")
        check("历史目录体量已回填",
              tuple(db.con.execute(
                  "SELECT dir_total_size, dir_file_count FROM nodes WHERE id=2"
              ).fetchone()) == (100, 1))
        check("老库搜索照常可用", len(db.search("1.txt")) == 1)
        check("库版本号仍为 2（旧版软件也能读）",
              db.con.execute("PRAGMA user_version").fetchone()[0] == v2.DB_VERSION)
        db.con.close()

        # 只读挂一个「没升级过」的老库，缺列也不能报错
        old2 = os.path.join(work, "old_attached.db")
        make_old_db(old2, work)
        ro = v2.IndexDB(old2, readonly=True)
        check("只读旧库 disks() 补齐默认值",
              ro.disks()[0]["source_type"] == "disk", ro.disks()[0])
        check("只读旧库 collect_dir_items 不炸",
              len(comparison.collect_dir_items(ro.con, ro.disks()[0], 0, "附加")) == 1)
        ro.con.close()

        # ---------------------------------------------------------------
        print("\n分区空间快照 / 备份日期 / 界面设置")
        space = v2.volume_space(v2.volume_root_of(work))
        check("能读到卷空间", space and space["total"] > 0, space)
        check("总 = 已用 + 剩余", space and space["total"] == space["used"] + space["free"])

        main_db_path = os.path.join(work, "index.db")
        db = v2.IndexDB(main_db_path)
        local = os.path.join(work, "本地资料")
        build_local(local)
        did, _ = db.add_disk("本地资料盘", local)
        # 伪装成「分区」：kind 和 source_type 要一起改，模拟 add_disk(盘根) 的结果
        db.con.execute("UPDATE disks SET kind='volume', source_type='disk' WHERE id=?",
                       (did,))
        db.con.commit()
        db.scan(did, local, "full")
        d = [x for x in db.disks() if x["id"] == did][0]
        check("分区扫描写入总空间快照", (d["total_bytes"] or 0) > 0, d["total_bytes"])
        check("分区扫描写入已用/剩余快照",
              (d["used_bytes"] or 0) > 0 and (d["free_bytes"] or 0) > 0,
              (d["used_bytes"], d["free_bytes"]))
        db.con.execute("UPDATE disks SET kind='folder', source_type='folder' WHERE id=?",
                       (did,))
        db.con.commit()

        rows = [dict(r) for r in db.con.execute(
            "SELECT name,dir_total_size,dir_file_count,normalized_name FROM nodes "
            "WHERE disk=? AND is_dir=1", (did,))]
        by_name = {r["name"]: r for r in rows}
        check("扫描阶段汇总目录子树大小",
              by_name["研报数据集"]["dir_total_size"] == 100, by_name.get("研报数据集"))
        check("扫描阶段汇总文件总数",
              by_name["研报数据集"]["dir_file_count"] == 1, by_name.get("研报数据集"))
        check("漫威动画合集体量 = 250",
              by_name["漫威动画合集"]["dir_total_size"] == 250)
        check("normalized_name 去掉分隔符",
              v2.normalize_name("漫威-动画") == v2.normalize_name("漫威 动画") == "漫威动画",
              v2.normalize_name("漫威-动画"))

        db.set_backup_date(did, "2026-12-04")
        check("备份日期写入",
              [x for x in db.disks() if x["id"] == did][0]["backup_date"] == "2026-12-04")
        db.set_backup_date(did, None)
        check("备份日期可清空",
              [x for x in db.disks() if x["id"] == did][0]["backup_date"] is None)
        check("过期备份会被标橙",
              IndexerApp._backup_overdue("2020-01-01") is True)
        check("未记录不标橙", IndexerApp._backup_overdue(None) is False)
        cfg = os.path.join(work, "界面设置.json")
        IndexerApp._save_json(cfg, {"disk_columns": {"#0": 166}})
        check("列宽设置可落盘并读回",
              IndexerApp._load_json(cfg, {}).get("disk_columns") == {"#0": 166})

        # ---------------------------------------------------------------
        print("\n文本解析（平铺 / 路径 / 树形缩进）")
        mixed = ("漫威动画合集\n\n/学术资料/2016会议/论文\n根目录\n"
                 "├── 课程资料\n│   ├── 课件\n│   └── 讲义\n└── 电影\n")
        nodes = v2.parse_custom_text(mixed)
        names = [n["name"] for n in nodes]
        by_name = {n["name"]: n for n in nodes}
        check("平铺行解析成一条", "漫威动画合集" in names, names)
        check("路径行拆成三级",
              all(x in names for x in ("学术资料", "2016会议", "论文")), names)
        check("树形行解析", all(x in names for x in ("课程资料", "课件", "讲义", "电影")), names)
        check("树形制表符被清洗干净",
              not any(ch in name for name in names for ch in "├└│─"), names)
        check("空行被忽略（9 条有效行）", len(nodes) == 9, (len(nodes), names))
        check("课件挂在课程资料下",
              by_name["课件"]["parent"] == by_name["课程资料"]["id"], by_name["课件"])
        check("电影回到根层", by_name["电影"]["parent"] == 0, by_name["电影"])
        check("路径层级还原",
              by_name["论文"]["parent"] == by_name["2016会议"]["id"])
        paths = v2.parse_custom_text("/a/b/c\n/a/b/d\n/a/b/c\n")
        check("路径重复行去重", len(paths) == 4, [p["rel"] for p in paths])
        tabs = v2.parse_custom_text("顶层\n    第二层\n        第三层\n顶层2\n")
        tb = {n["name"]: n for n in tabs}
        check("纯空格缩进还原层级",
              tb["第三层"]["parent"] == tb["第二层"]["id"] and
              tb["顶层2"]["parent"] == 0, [(n["name"], n["parent"]) for n in tabs])

        print("\n编码自动识别")
        for enc, label in (("utf-8-sig", "UTF-8 BOM"), ("gb18030", "GBK/GB18030")):
            p = os.path.join(work, f"{label.replace('/', '_')}.txt")
            with open(p, "wb") as f:
                f.write("学术资料\n漫威动画\n".encode(enc))
            check(f"{label} 能正确读出", "漫威动画" in v2.read_text_auto(p),
                  repr(v2.read_text_auto(p)))

        # ---------------------------------------------------------------
        print("\n虚拟索引源入库 / 更新 / 统一搜索")
        cloud_text = ("研报数据集\n漫威动画\n/学术资料/课件\n新建文件夹\n2023\n")
        cid, n = db.add_custom_disk("百度网盘-主号", "5 TB", "320 GB", cloud_text)
        check("返回解析出的条目数", n == 6, n)
        dmap = {r["id"]: r for r in db.disks()}
        cd = dmap[cid]
        check("状态固定为自定义", cd["state"] == "自定义", cd["state"])
        check("不参与硬件盘符检测", cd["resolved_root"] is None and cd["online"] is False)
        check("手工总空间落库", cd["custom_total_space"] == "5 TB")
        check("手工剩余空间落库", cd["custom_free_space"] == "320 GB")
        check("条目数含虚拟根", cd["total_nodes"] == n + 1, cd["total_nodes"])
        check("虚拟条目有标准化名称",
              db.con.execute("SELECT COUNT(*) FROM nodes WHERE disk=? AND "
                             "normalized_name IS NOT NULL", (cid,)).fetchone()[0] == n + 1)
        hits = db.search("研报数据集")
        check("本地 + 网盘统一命中", len(hits) == 2, [(h["disk"], h["name"]) for h in hits])
        check("命中分属两个索引源", len({h["disk"] for h in hits}) == 2)
        check("网盘条目能按路径段搜到", len(db.search("课件")) == 1)

        db.set_backup_date(cid, "2026-10-15")
        before = dmap[cid]["updated_ts"]
        time.sleep(0.02)
        n2 = db.update_custom_disk(cid, "百度网盘-主号", "6 TB", "400 GB",
                                   "全新清单\n另一条\n")
        cd2 = {r["id"]: r for r in db.disks()}[cid]
        check("重新导入全量覆盖", n2 == 2 and cd2["total_nodes"] == 3, (n2, cd2["total_nodes"]))
        check("旧条目被清掉（限定在这块虚拟盘里）",
              len(db.search("漫威动画", disk_id=cid)) == 0)
        check("新条目可搜到", len(db.search("全新清单")) == 1)
        check("上次更新时间刷新", cd2["updated_ts"] > before)
        check("空间文本同步更新",
              (cd2["custom_total_space"], cd2["custom_free_space"]) == ("6 TB", "400 GB"))
        check("备份日期不受影响", cd2["backup_date"] == "2026-10-15")
        # 恢复成用于查重的那份清单
        db.update_custom_disk(cid, "百度网盘-主号", "5 TB", "320 GB", cloud_text)

        # ---------------------------------------------------------------
        print("\n目录候选收集")
        disks_now = {r["id"]: r for r in db.disks()}
        sources = [{"idx": 0, "name": "当前库", "db": db, "disks": disks_now,
                    "primary": True}]
        items = comparison.collect_all_dir_items(sources)
        check("收集到本地目录", any(i["kind"] == "local" for i in items), len(items))
        check("收集到网盘条目", any(i["kind"] == "cloud" for i in items), len(items))
        check("不收零散单文件", all("1.txt" != i["name"] for i in items))
        check("本地目录带体量",
              any(i["kind"] == "local" and i["size"] for i in items),
              [(i["name"], i["size"]) for i in items[:6]])
        check("网盘条目体量为空",
              all(i["size"] is None for i in items if i["kind"] == "cloud"))
        check("跨盘筛选生效",
              len(comparison.collect_all_dir_items(sources, disk_filter={(0, cid)})) ==
              sum(1 for i in items if i["disk_key"] == (0, cid)))

        print("\n精确查重 / 降噪")
        exact = comparison.find_duplicate_groups(items, mode="exact", scope="cloud_local")
        check("精确查重找到跨源重复组", len(exact) >= 1,
              [(g["rep"], len(g["members"])) for g in exact])
        check("组里同时有网盘和本地",
              all("cloud" in {m["kind"] for m in g["members"]} and
                  "local" in {m["kind"] for m in g["members"]} for g in exact))
        check("命中「研报数据集」", any(g["rep"] == "研报数据集" for g in exact),
              [g["rep"] for g in exact])
        check("停用词「新建文件夹」被过滤",
              not any(g["rep"] == "新建文件夹" for g in exact))
        check("纯 4 位年份被过滤", not any(g["rep"] == "2023" for g in exact))
        check("过短名称被过滤",
              not any(len(g["norm"]) < 3 for g in exact))
        check("精确组标为精确",
              all(m["match"] == "精确" for g in exact for m in g["members"]))
        local_only = comparison.collect_all_dir_items(sources, disk_filter={(0, did)})
        check("只看本地盘时不报跨源组",
              len(comparison.find_duplicate_groups(local_only, mode="exact",
                                           scope="cloud_local")) == 0)
        check("范围切 all 时返回的是组列表",
              isinstance(comparison.find_duplicate_groups(local_only, mode="exact",
                                                  scope="all", cross_disk=False), list))

        print("\n模糊查重（子串 / 相似度 / 三档阈值）")
        fuzzy = comparison.find_duplicate_groups(items, mode="fuzzy", level="宽松",
                                         scope="cloud_local")
        check("模糊模式给出线索", len(fuzzy) >= len(exact), (len(fuzzy), len(exact)))
        check("子串命中「漫威动画 ↔ 漫威动画合集」",
              any(("漫威动画" in g["rep"] or "漫威动画合集" in g["rep"]) and
                  any("漫威" in m["name"] for m in g["members"])
                  for g in fuzzy), [g["rep"] for g in fuzzy])
        check("模糊组标注相似度百分比",
              any("%" in m["match"] for g in fuzzy for m in g["members"]),
              [m["match"] for g in fuzzy for m in g["members"]][:8])
        a = [{"name": "漫威动画合集", "norm": v2.normalize_name("漫威动画合集"),
              "disk_key": (0, 1), "disk_name": "A", "lib_idx": 0, "lib_name": "L",
              "kind": "local", "rel": "漫威动画合集", "path": "X\\漫威动画合集",
              "size": 250, "file_count": 1, "online": True, "node_id": 1},
             {"name": "漫威动画合辑", "norm": v2.normalize_name("漫威动画合辑"),
              "disk_key": (0, 2), "disk_name": "B", "lib_idx": 0, "lib_name": "L",
              "kind": "cloud", "rel": "漫威动画合辑", "path": "B\\漫威动画合辑",
              "size": None, "file_count": None, "online": False, "node_id": 2}]
        strict = comparison.find_duplicate_groups(a, mode="fuzzy", level="严格", scope="all")
        loose = comparison.find_duplicate_groups(a, mode="fuzzy", level="宽松", scope="all")
        check("严格档不收低相似对", len(strict) == 0, [g["rep"] for g in strict])
        check("宽松档收下相似对", len(loose) == 1, [g["rep"] for g in loose])
        check("标准化后精确同名能直接成组",
              len(comparison.find_duplicate_groups(
                  [dict(a[0]), dict(a[1], norm=a[0]["norm"], name="漫威-动画 合集")],
                  mode="exact", scope="all")) == 1)

        # ---------------------------------------------------------------
        print("\n[改名 / 修改空间]")
        old = db.rename_disk(cid, "百度网盘-备用")
        now = {r["id"]: r for r in db.disks()}[cid]
        check("改名返回旧名字", old == "百度网盘-主号", old)
        check("改名已写入", now["name"] == "百度网盘-备用", now["name"])
        check("虚拟根节点名字同步",
              db.con.execute("SELECT name FROM nodes WHERE disk=? AND parent=0",
                             (cid,)).fetchone()[0] == "百度网盘-备用")
        check("改名后条目数不变", now["total_nodes"] == len(
            v2.parse_custom_text(cloud_text)) + 1, now["total_nodes"])
        check("改名后仍能搜到清单条目", len(db.search("课件")) == 1)
        check("改名不影响备份日期", now["backup_date"] == "2026-10-15", now["backup_date"])
        try:
            db.rename_disk(cid, "本地资料盘")
            check("重名要拒绝", False, "居然改成了")
        except ValueError as exc:
            check("重名要拒绝", "已经有" in str(exc), exc)
        try:
            db.rename_disk(cid, "   ")
            check("空名字要拒绝", False, "居然改成了")
        except ValueError as exc:
            check("空名字要拒绝", "不能为空" in str(exc), exc)

        db.set_custom_space(cid, "9 TB", "1 TB")
        now = {r["id"]: r for r in db.disks()}[cid]
        check("空间已修改",
              (now["custom_total_space"], now["custom_free_space"]) == ("9 TB", "1 TB"),
              (now["custom_total_space"], now["custom_free_space"]))
        db.set_custom_space(cid, "", None)
        now = {r["id"]: r for r in db.disks()}[cid]
        check("空间留空表示不显示",
              now["custom_total_space"] is None and now["custom_free_space"] is None)
        try:
            db.set_custom_space(did, "1 TB", "")
            check("本地盘不能手工改空间", False, "居然改了")
        except ValueError as exc:
            check("本地盘不能手工改空间", "只有网盘" in str(exc), exc)

        print("\n[排除名单：整块盘 / 目录不参与比较]")
        excl = [{"kind": "disk", "lib": "当前库", "disk": "本地资料盘"},
                {"kind": "dir",
                 "path": os.path.join(work, "本地资料", "漫威动画合集")}]
        check("整块盘可以排除", comparison.disk_excluded(excl, "当前库", "本地资料盘") is True)
        check("别的盘不受影响",
              comparison.disk_excluded(excl, "当前库", "百度网盘-备用") is False)
        check("排除目录连同下级一起跳过",
              comparison.is_excluded(excl, os.path.join(work, "本地资料", "漫威动画合集", "a.txt"))
              and not comparison.is_excluded(excl, os.path.join(work, "本地资料", "研报数据集")))
        check("路径写法不同也能对上（斜杠、大小写）",
              comparison.is_excluded([{"kind": "dir", "path": "D:/Data/Backup"}],
                             r"d:\data\backup\x\y"))

        print("\n[整体文件夹查重：越上层越好]")
        sources = [{"idx": 0, "name": "当前库", "db": db,
                    "disks": {r["id"]: r for r in db.disks()}, "primary": True}]

        def build_course(base, with_extra=True):
            os.makedirs(os.path.join(base, "奥数课程", "讲义"), exist_ok=True)
            with open(os.path.join(base, "奥数课程", "讲义", "x.txt"), "wb") as f:
                f.write(b"a" * 100)
            if with_extra:
                os.makedirs(os.path.join(base, "奥数课程", "练习"), exist_ok=True)
                with open(os.path.join(base, "奥数课程", "练习", "y.txt"), "wb") as f:
                    f.write(b"b" * 50)

        dirs = {name: os.path.join(work, name) for name in ("盘甲", "盘乙", "盘丙")}
        for name, path in dirs.items():
            os.makedirs(path, exist_ok=True)
            build_course(path, with_extra=(name != "盘丙"))
        ids = {name: db.add_disk(name, path)[0] for name, path in dirs.items()}
        for name, path in dirs.items():
            db.scan(ids[name], path, "full")
        sources[0]["disks"] = {r["id"]: r for r in db.disks()}

        trees = comparison.collect_all_dir_trees(sources)
        groups = comparison.find_same_folders(trees)
        same = [g for g in groups if g["verdict"] == "基本相同"]
        partial = [g for g in groups if g["verdict"] == "部分相同"]
        check("相同的两个文件夹被判为基本相同",
              len(same) == 1 and same[0]["rep"] == "奥数课程",
              [(g["verdict"], g["rep"], g["detail"]) for g in groups])
        check("一条结论列出两个位置", len(same[0]["members"]) == 2)
        check("结论里给出大小和文件数",
              "150 B" in same[0]["detail"] and "2 个文件" in same[0]["detail"],
              same[0]["detail"])
        check("内容不同的那份单独报为部分相同",
              len(partial) == 1 and partial[0]["detail"],
              [(g["rep"], g["detail"]) for g in partial])
        check("下级同名子目录不再单独列出",
              not any(g["rep"] in ("讲义", "练习") for g in groups),
              [g["rep"] for g in groups])
        check("默认不在同一块盘内部比较（备份目录先不报）",
              not any(len({m["disk_key"] for m in g["members"]}) == 1 for g in same))
        # 盘甲上还有一个备份目录，是「奥数课程」的完整副本
        os.makedirs(os.path.join(dirs["盘甲"], "备份", "奥数课程", "讲义"), exist_ok=True)
        os.makedirs(os.path.join(dirs["盘甲"], "备份", "奥数课程", "练习"), exist_ok=True)
        with open(os.path.join(dirs["盘甲"], "备份", "奥数课程", "讲义", "x.txt"), "wb") as f:
            f.write(b"a" * 100)
        with open(os.path.join(dirs["盘甲"], "备份", "奥数课程", "练习", "y.txt"), "wb") as f:
            f.write(b"b" * 50)
        db.scan(ids["盘甲"], dirs["盘甲"], "incr")
        sources[0]["disks"] = {r["id"]: r for r in db.disks()}
        trees = comparison.collect_all_dir_trees(sources)
        inner = comparison.find_same_folders(trees, cross_disk=False)
        check("取消「只看跨盘」后，同一块盘上的备份也列在结论里",
              any(g["verdict"] == "基本相同"
                  and sum(1 for m in g["members"] if m["disk_name"] == "盘甲") == 2
                  for g in inner),
              [(g["rep"], [(m["disk_name"], m["path"]) for m in g["members"]])
               for g in inner if g["verdict"] == "基本相同"])

        cloud2, _ = db.add_custom_disk("网盘清单", "", "",
                                       "奥数课程/讲义\n奥数课程/练习\n")
        sources[0]["disks"] = {r["id"]: r for r in db.disks()}
        trees = comparison.collect_all_dir_trees(sources)
        cl = comparison.find_same_folders(trees, scope="cloud_local")
        check("网盘清单和本地按目录结构判为基本相同",
              any(g["verdict"] == "基本相同" and g["cloud_count"] >= 1
                  and g["local_count"] >= 1 for g in cl),
              [(g["rep"], g["verdict"]) for g in cl])
        check("网盘对比的结论写明只比了目录名字",
              any("只比了目录名字" in g["detail"] for g in cl),
              [g["detail"] for g in cl])
        trees = comparison.collect_all_dir_trees(
            sources, exclude=[{"kind": "disk", "lib": "当前库", "disk": "盘甲"}])
        check("排除名单对整体查重生效",
              all(n["disk_key"][1] != ids["盘甲"] for nodes in trees.values()
                  for n in nodes.values()))

        print("\n[下载前查重：按标题文字搜]")
        title = ("🎯小学奥数数学思维训练1-6年级网校教学动画视频教程【高斯数学】\n"
                 "https://example.com/s/demo")
        keys = comparison.extract_keywords(title)
        check("链接不进入关键词", not any("http" in k or "pan" in k for k in keys), keys)
        check("提取出有辨识度的词", "高斯数学" in keys
              and "小学奥数数学思维训练" in keys, keys)
        check("「1-6年级」整体保留", "1-6年级" in keys, keys)
        keys1 = comparison.extract_keywords("脱题海奥数班，24堂颠覆传统的数学课高效提升成绩（完结）")
        check("「24堂」被提取出来", "24堂" in keys1, keys1)
        check("「完结」这类状态词不搜", "完结" not in keys1, keys1)
        check("长标题会切出 4 个字的小段去搜",
              "高效提升" in comparison.keyword_queries(keys1), comparison.keyword_queries(keys1))

        res_dir = os.path.join(dirs["盘乙"], "高斯数学小学奥数思维训练")
        os.makedirs(res_dir, exist_ok=True)
        with open(os.path.join(res_dir, "第1讲.mp4"), "wb") as f:
            f.write(b"v" * 300)
        with open(os.path.join(res_dir, "第2讲.mp4"), "wb") as f:
            f.write(b"v" * 200)
        db.scan(ids["盘乙"], dirs["盘乙"], "incr")
        sources[0]["disks"] = {r["id"]: r for r in db.disks()}
        used, found = comparison.title_search(sources, title)
        check("搜到可能已有的资源", any(r["name"] == "高斯数学小学奥数思维训练"
                                     for r in found), [r["name"] for r in found])
        top = next((r for r in found if r["name"] == "高斯数学小学奥数思维训练"), None)
        check("资源的大小和文件数",
              top and top["size"] == 500 and top["file_count"] == 2, top)
        check("列出命中的关键词", top and "高斯数学" in top["matched"],
              top and top["matched"])
        _, none = comparison.title_search(sources, "完全不存在的资源zzzqqq")
        check("没有类似资源时返回空", none == [], none)

        print("\n导出子库不丢新字段")
        sub = os.path.join(work, "单盘_v23.db")
        db.export_subset(sub, [did])
        con = sqlite3.connect(sub)
        nn = con.execute("SELECT COUNT(*) FROM nodes WHERE normalized_name IS NOT NULL"
                         ).fetchone()[0]
        ds = con.execute("SELECT COUNT(*) FROM nodes WHERE dir_total_size IS NOT NULL"
                         ).fetchone()[0]
        con.close()
        check("子库保留 normalized_name", nn > 0, nn)
        check("子库保留 dir_total_size", ds > 0, ds)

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
