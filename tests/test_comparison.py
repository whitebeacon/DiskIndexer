"""目录查重与批量标题回归测试。只在临时目录里建库。"""
from pathlib import Path
import os
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import comparison
import library


def sources(db):
    return [dict(name="当前库", idx=0, db=db, primary=True,
                 disks={d["id"]: d for d in db.disks()})]


class ComparisonTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.db = library.IndexDB(str(self.base / "current.db"))
        self.addCleanup(self.db.con.close)

    def add_disk(self, name, files):
        root = self.base / name
        for path, count in files.items():
            f = root / path
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_bytes(b"x" * count)
        did, _ = self.db.add_disk(name, str(root))
        self.db.scan(did, str(root))
        return did

    def compare(self, exclusions=()):
        trees = comparison.collect_all_dir_trees(sources(self.db), exclude=exclusions)
        return comparison.find_same_folders(trees, min_len=2, cross_disk=False)

    def test_custom_outline_round_trip_and_report(self):
        original = "A\n\tA1\n\t\tA11\n\t\tA12\n\tA2\nB\n\tB1\n\t\t教程★"
        did, _ = self.db.add_custom_disk("手写清单", "5 TB", "1 TB", original)
        self.assertEqual(self.db.custom_outline(did), original)
        report = library.export_manifest(self.db, did, str(self.base / "报表"))
        nodes = library.parse_custom_text(library.read_text_auto(report["txt"]))
        self.assertEqual(library.format_custom_outline(nodes), original)
        edited = original.replace("\tA2", "\t\tA13\n\tA2")
        self.db.update_custom_disk(did, "手写清单", "5 TB", "1 TB", edited)
        self.assertEqual(self.db.search("A13")[0]["rel"], "A\\A1\\A13")
        self.assertEqual(self.db.custom_outline(did), edited)
        self.assertEqual(comparison.search_titles(sources(self.db), "A13")[0]["total"], 1)

    def test_outline_preserves_sibling_order_and_merges_paths(self):
        did, _ = self.db.add_custom_disk("资料", "", "", "乙/共享\n甲/共享\n乙/补充\n乙/共享")
        self.assertEqual(self.db.custom_outline(did), "乙\n\t共享\n\t补充\n甲\n\t共享")
        local = self.add_disk("本地", {"目录/文件": 1})
        with self.assertRaises(ValueError):
            self.db.custom_outline(local)

    def test_refresh_cancel_rolls_back_all_disks_and_skips_unchanged(self):
        self.add_disk("甲盘", {"课程/课件": 120})
        self.add_disk("乙盘", {"照片/合影": 300})
        con = self.db.con
        con.execute("UPDATE nodes SET dir_total_size=0 WHERE is_dir=1")
        con.commit()
        cancel = threading.Event()

        def progress(note):
            if "乙盘" in note:
                cancel.set()

        with self.assertRaises(library.ScanCancelled):
            self.db.refresh_dir_stats(progress=progress, cancel=cancel)
        self.assertFalse(con.in_transaction)
        self.assertEqual(con.execute("SELECT sum(dir_total_size) FROM nodes").fetchone()[0], 0)
        self.assertEqual(self.db.refresh_dir_stats(), 4)
        self.assertEqual(con.execute(
            "SELECT sum(dir_total_size) FROM nodes WHERE parent=0").fetchone()[0], 420)
        before = con.total_changes
        self.db.refresh_dir_stats()
        self.assertEqual(con.total_changes, before)

    def test_tree_pages_do_not_mix_disks_or_descendants(self):
        lines = [f"课程/{i:03}/讲义" for i in range(2 * library.TREE_PAGE + 3)]
        did, _ = self.db.add_custom_disk("网盘", "", "", "\n".join(lines))
        self.add_disk("本地", {"课程/本地文件": 15})
        root, = self.db.child_page(did, 0)
        course, = self.db.child_page(did, root["id"])
        seen = []
        after = 0
        while True:
            rows = self.db.child_page(did, course["id"], after)
            self.assertLessEqual(len(rows), library.TREE_PAGE + 1)
            self.assertTrue(all(row["has_children"] for row in rows))
            seen.extend(row["name"] for row in rows[:library.TREE_PAGE])
            if len(rows) <= library.TREE_PAGE:
                break
            after = rows[library.TREE_PAGE-1]["id"]
        self.assertEqual(seen, [f"{i:03}" for i in range(len(lines))])

    def test_startup_stamp_changes_with_file_or_live_wal(self):
        snapshot = self.base / "snapshot.db"
        self.db.export_snapshot(str(snapshot))
        before = library.library_stamp(snapshot)
        self.assertIsNotNone(before)
        os.utime(snapshot, ns=(snapshot.stat().st_atime_ns, snapshot.stat().st_mtime_ns + 10**9))
        self.assertNotEqual(before, library.library_stamp(snapshot))
        self.db.add_custom_disk("网盘", "", "", "课程")
        if self.db.con.execute("PRAGMA journal_mode").fetchone()[0] == "wal":
            self.assertIsNone(library.library_stamp(self.db.path))

    def test_parent_even_when_children_sort_first(self):
        files = {}
        for prefix in ("甲/Z课程", "乙/深层/Z课程 - 副本"):
            for i in range(15):
                files[f"{prefix}/A章节{i}/B练习/课件.txt"] = i + 1
        self.add_disk("课程盘", files)
        groups = self.compare()
        self.assertEqual(len(groups), 1)
        self.assertEqual(groups[0]["verdict"], "基本相同")
        for r in groups[0]["members"]:
            self.assertEqual((r["size"], r["file_count"]), (120, 15))
            self.assertTrue(Path(r["path"]).is_dir())
            self.assertIn("Z课程", r["name"])

    def test_small_difference_and_one_sided_tree(self):
        self.add_disk("甲", {"短课程/片段": 1, "地理课/第一课/视频": 100})
        self.add_disk("乙", {"短课程/片段": 50000, "地理课/视频": 100})
        self.assertEqual([g["verdict"] for g in self.compare()], ["部分相同"] * 2)

    def test_renamed_with_same_tree(self):
        self.add_disk("甲", {"原课程/第一讲/x": 100, "原课程/第二讲/y": 150})
        self.add_disk("乙", {"改名版/第一讲/x": 100, "改名版/第二讲/y": 150})
        groups = self.compare()
        self.assertEqual(len(groups), 1)
        self.assertEqual({m["name"] for m in groups[0]["members"]}, {"原课程", "改名版"})

    def test_exclusion_and_batch(self):
        did = self.add_disk("本地", {"教育/数学/高斯数学/01.mp4": 300,
                    "教育/数学/高斯数学/备份/超级课堂.mp4": 700,
                    "教育/数学/高斯数学/备份2/02.mp4": 200,
                    "教育/数学/24堂 高效提升/1.mp4": 90,
                    "教育/杂项/1-6.mp4": 800})
        self.db.add_custom_disk("夸克", "", "", "兴趣班/DK图解+高斯数学+超级课堂（奥数）")
        exclusion = [{"kind": "dir", "path": str(self.base / "本地/教育/数学/高斯数学/备份")}]
        inputs = ("脱题海奥数班，24堂颠覆传统的数学课高效提升成绩（完结）\n"
                  "https\\://example.com/s/demo\n"
                  "小学奥数数学思维训练1-6年级网校教学动画视频教程【高斯数学】\n"
                  "DK图解+高斯数学+超级课堂（奥数）\n职场核心竞争力修炼班（完结）")
        plans = comparison.search_titles(sources(self.db), inputs, exclusion)
        self.assertEqual(len(plans), 4)
        self.assertEqual(set(plans[0]["results"][0]["matched"]), {"24堂", "高效提升"})
        local = [r for r in plans[1]["results"] if r["kind"] == "local"]
        self.assertEqual([(r["name"], r["size"], r["file_count"]) for r in local],
                         [("高斯数学", 500, 2)])
        self.assertEqual(plans[2]["results"][0]["match"], "标题一致")
        self.assertIsNone(plans[2]["results"][0]["size"])
        self.assertFalse(any(r["evidence"] for r in plans[2]["results"]))
        self.assertEqual(plans[3]["total"], 0)
        src = sources(self.db)[0]
        rule = comparison._disk_rule(src, src["disks"][did])
        self.db.rename_disk(did, "改名后")
        for r in comparison.collect_all_dir_items(sources(self.db), exclude=[rule]):
            self.assertEqual(r["kind"], "cloud")
        self.assertEqual(comparison.title_search(sources(self.db), "24堂", [rule])[1], [])

    def test_live_import_includes_committed_wal(self):
        other = library.IndexDB(str(self.base / "old.db"))
        self.addCleanup(other.con.close)
        other.add_custom_disk("旧盘", "", "", "教育/地球百科全书")
        self.db.import_snapshot(other.path)
        self.assertEqual(len(self.db.search("地球百科全书")), 1)
        self.assertEqual(len(other.search("地球百科全书")), 1)

    def test_title_cache_reopen_and_update_with_same_count(self):
        did, _ = self.db.add_custom_disk("网盘", "", "", "数学/旧版课件")
        self.db.con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        self.assertEqual(comparison.search_titles(sources(self.db), "旧版课件")[0]["total"], 1)
        reopened = library.IndexDB(self.db.path)
        self.addCleanup(reopened.con.close)
        src = sources(reopened)
        with patch.object(comparison, "_title_blocks", side_effect=AssertionError("不应重建")):
            self.assertEqual(comparison.search_titles(src, "数学")[0]["total"], 1)
        self.db.update_custom_disk(did, "网盘", "", "", "数学/新版课件")
        results = comparison.search_titles(src, "旧版课件\n新版课件")
        self.assertEqual([p["total"] for p in results], [0, 1])

    def test_title_cancel_and_retry_across_blocks(self):
        self.db.add_custom_disk("教材", "", "", "数学/课堂\n英语/听力\n语文/阅读")
        src = sources(self.db)
        cancel = threading.Event()
        with patch.object(comparison, "_TITLE_BLOCK", 2):
            with self.assertRaises(library.ScanCancelled):
                comparison.search_titles(src, "阅读", cancel=cancel, progress=lambda _: cancel.set())
            plans = comparison.search_titles(src, "数学\n听力\n阅读")
            self.assertEqual([p["total"] for p in plans], [1, 1, 1])
            self.assertEqual(plans[2]["results"][0]["name"], "阅读")

    def test_title_cache_old_readonly_library_and_new_exclusion(self):
        from test_v2_3 import make_old_db
        old = self.base / "旧库.db"
        make_old_db(str(old), str(self.base))
        before = old.stat().st_mtime_ns
        attached = library.IndexDB(str(old), readonly=True)
        self.addCleanup(attached.con.close)
        src = sources(self.db) + [dict(sources(attached)[0], idx=1, primary=False)]
        hit, = comparison.search_titles(src, "研报数据集")[0]["results"]
        self.assertEqual((hit["size"], hit["file_count"]), (100, 1))
        exclude = [{"kind": "dir", "path": hit["path"]}]
        self.assertEqual(comparison.search_titles(src, "研报数据集", exclude)[0]["total"], 0)
        self.assertEqual(old.stat().st_mtime_ns, before)
        self.assertFalse(Path(str(old) + ".titles.sqlite").exists())

    def test_remaining_titles_and_weak_fragments(self):
        self.db.add_custom_disk("清单", "", "", "职场核心竞争力\n做人做事\n地球百科全书\n"
                                "PS2027\nDIdi's Day\nDay\n1-6\n124堂")
        titles = ("职场核心竞争力修炼班（完结）\n"
                  "🧠做人做事不要太实在：灵活处世与做人做事分寸解析\n"
                  "少年得到《地球百科全书 (视频版) 》\n"
                  "🖼️PS 2027最新版来了，把日常修图的活儿全接了！\n"
                  "DIdi’s Day 幼儿英语启蒙动画全30集\n"
                  "小学奥数数学思维训练1-6年级\n脱题海奥数班，24堂颠覆传统的数学课")
        plans = comparison.search_titles(sources(self.db), titles)
        self.assertEqual([p["total"] for p in plans], [1, 1, 1, 1, 1, 0, 0])
        self.assertEqual(plans[0]["results"][0]["matched"], ["职场核心竞争力"])


if __name__ == "__main__":
    unittest.main()
