"""备份盘点与「已备份 / 未备份」比对的离线测试。

跑法： cd /path/to/favsentinel && PYTHONPATH=src python3 -m unittest discover -s tests -v

重点覆盖 2026-10-18 实测踩到的两个坑：
1. 老账本里的分P后缀行（`bilibili BV1A7GrzKELW_p1`）必须被归一成基础 BV；
2. 同一个视频可能只有分离流文件（`.f30077.mp4` + `.f30280.m4a`），没有合并后的 `.mp4`。
"""

from __future__ import annotations

import json
import shutil
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from favsentinel import backup, scan, store
from support import can_create_symlinks, temp_dir


def tmpdir() -> Path:
    return temp_dir("favsentinel-backup-test-")


def make_db():
    conn = store.connect(tmpdir() / "state.db")
    store.init_db(conn)
    return conn


def make_favlist(conn, media_id="1000000001", title="音乐收藏夹", backup_enabled=True):
    store.upsert_favlist(conn, media_id, title, owner_mid="1234567890", media_count=3)
    store.set_selected(conn, media_id, True)
    if backup_enabled:
        store.set_backup_enabled(conn, media_id, True)
    return conn.execute("SELECT * FROM favlist WHERE media_id=?", (str(media_id),)).fetchone()


def add_video(conn, media_id, bvid, title="某视频", state="present"):
    store.upsert_video(conn, bvid, {"title": title, "up_name": "某UP"})
    store.set_state(conn, media_id, bvid, state, seq=1, attr=0, suppress_event=True)


class TestArchiveParse(unittest.TestCase):
    def test_分p后缀被归一成基础bv(self):
        text = "bilibili BV1A7GrzKELW_p1\nbilibili BV1A7GrzKELW_p2\nbilibili BV193xozaEzB\n"
        self.assertEqual(backup.parse_archive_text(text), {"BV1A7GrzKELW", "BV193xozaEzB"})

    def test_其他来源不被混入(self):
        self.assertEqual(backup.parse_archive_text("youtube dQw4w9WgXcQ\nbilibili BV1JhHv6sE1D\n"), {"BV1JhHv6sE1D"})

    def test_注释与空行被跳过(self):
        self.assertEqual(backup.parse_archive_text("# 注释\n\n  \nbilibili BV1JhHv6sE1D\n"), {"BV1JhHv6sE1D"})

    def test_重下前把账本里的行划掉(self):
        p = tmpdir() / ".yt-dlp-archive.txt"
        p.write_text("bilibili BV1JhHv6sE1D\nbilibili BV193xozaEzB\n# 注释\n", encoding="utf-8")
        self.assertEqual(backup.unregister_archive(p, "BV1JhHv6sE1D"), 1)
        self.assertEqual(p.read_text(encoding="utf-8"), "bilibili BV193xozaEzB\n# 注释\n")

    def test_空bvid或非utf8账本不炸(self):
        p = tmpdir() / ".yt-dlp-archive.txt"
        p.write_bytes(b"# \xe4\xbf\x9d\xe7\x95\x99 BV1JhHv6sE1D \xff\nbilibili BV1JhHv6sE1D\n")
        self.assertEqual(backup.unregister_archive(p, ""), 0)
        self.assertEqual(backup.unregister_archive(p, "BV1JhHv6sE1D"), 1)
        self.assertTrue(p.read_bytes().endswith(b"\xff\n"), "不能改写不相关的字节")
        text = p.read_text(encoding="utf-8", errors="replace")
        self.assertIn("BV1JhHv6sE1D", text, "注释里提到这个 BV 不能被顺手删掉")
        self.assertTrue(text.lstrip().startswith("#"))

    def test_隐藏账本文件也能被找到(self):
        d = tmpdir()
        (d / ".yt-dlp-archive.txt").write_text("bilibili BV1JhHv6sE1D\n", encoding="utf-8")
        (d / "说明.txt").write_text("随便写点\n", encoding="utf-8")
        found = backup.find_archives(d)
        self.assertEqual([p.name for p in found], [".yt-dlp-archive.txt"])
        self.assertEqual(backup.read_archive(found[0]), {"BV1JhHv6sE1D"})


class TestClassify(unittest.TestCase):
    def test_分离流与合并文件(self):
        self.assertEqual(backup.classify_file(Path("某视频 [BV1JhHv6sE1D].f30077.mp4")), "video_track")
        self.assertEqual(backup.classify_file(Path("某视频 [BV1JhHv6sE1D].f30280.m4a")), "audio_track")
        self.assertEqual(backup.classify_file(Path("某视频 [BV1JhHv6sE1D].mp4")), "merged")
        self.assertIsNone(backup.classify_file(Path(".yt-dlp-archive.txt")))
        self.assertIsNone(backup.classify_file(Path("封面.png")))
        self.assertIsNone(backup.classify_file(Path("某视频 [BV1JhHv6sE1D].f30077.mp4.part")))


class TestScanDir(unittest.TestCase):
    def test_平铺与标题子目录下的分P共用根目录账本(self):
        root = tmpdir()
        bv = "BV1JhHv6sE1D"
        folder = root / f"同名视频 [{bv}]"
        folder.mkdir()
        archive = root / ".yt-dlp-archive.txt"
        archive.write_text(f"bilibili {bv}_p1\nbilibili {bv}_p2\n", encoding="utf-8")
        first = root / f"甲 [{bv}_p1].mp4"
        second = folder / f"乙 [{bv}_p2].mp4"
        for path in (first, second):
            path.write_bytes(b"video")
        records = backup.scan_dir(root, media_id="1", source="external")
        self.assertEqual({Path(r["path"]) for r in records}, {first, second, archive})
        self.assertEqual({r["scope"] for r in records}, {str(root)})
        self.assertEqual({r["source"] for r in records}, {"external"})
        self.assertCountEqual([r["kind"] for r in records], ["archive", "merged", "merged"])

    @unittest.skipUnless(can_create_symlinks(), "需要符号链接权限")
    def test_只扫描一层分P文件跳过隐藏目录软链接和其他收藏夹(self):
        root = tmpdir()
        folder = root / "标题"
        folder.mkdir()
        bv = "BV1JhHv6sE1D"
        first = folder / f"甲 [{bv}_p1].mp4"
        first.write_bytes(b"video")
        (folder / ".yt-dlp-archive.txt").write_text(f"bilibili {bv}_p2\n", encoding="utf-8")
        (folder / f"无关 [{bv}_p2] 单集 [BV193xozaEzB].mp4").write_bytes(b"other")
        other = root / "其他收藏夹"
        outside = tmpdir()
        for path in (folder / "下一层", root / ".favsentinel-download-x", root / ".favsentinel", other, outside):
            path.mkdir(exist_ok=True)
            (path / f"乙 [{bv}_p2].mp4").write_bytes(b"wrong")
        (other / ".favsentinel").mkdir()
        (root / "链接").symlink_to(outside, target_is_directory=True)
        (folder / f"乙 [{bv}_p2].mp4").symlink_to(outside / f"乙 [{bv}_p2].mp4")
        records = backup.scan_dir(root)
        self.assertEqual([(r["path"], r["expected_parts"]) for r in records], [(str(first), 1)])

    def test_不同子目录的分离轨不能拼成同一分P(self):
        root = tmpdir()
        bv = "BV1JhHv6sE1D"
        folder = root / "标题"
        folder.mkdir()
        (folder / f"甲 [{bv}_p1].f30080.mp4").write_bytes(b"video")
        (root / f"甲 [{bv}_p1].f30280.m4a").write_bytes(b"audio")
        records = backup.scan_dir(root)
        self.assertEqual([r["complete_part"] for r in records], [None, None])
        (folder / f"甲 [{bv}_p1].f30280.m4a").write_bytes(b"audio")
        records = backup.scan_dir(root)
        self.assertCountEqual([r["complete_part"] for r in records], [1, 1, None])

    def test_扫目录同时读账本(self):
        d = tmpdir()
        (d / "甲 [BV1JhHv6sE1D].mp4").write_bytes(b"x" * 10)
        (d / "乙 [BV1A7GrzKELW_p1].f30077.mp4").write_bytes(b"y" * 20)
        (d / "乙 [BV1A7GrzKELW_p1].f30280.m4a").write_bytes(b"z" * 5)
        (d / ".yt-dlp-archive.txt").write_text("bilibili BV1JhHv6sE1D\nbilibili BV1A7GrzKELW_p1\n", encoding="utf-8")
        records = backup.scan_dir(d, media_id="m1", source="external")
        kinds = sorted((r["bvid"], r["kind"]) for r in records)
        self.assertEqual(
            kinds,
            [
                ("BV1A7GrzKELW", "archive"),
                ("BV1A7GrzKELW", "audio_track"),
                ("BV1A7GrzKELW", "video_track"),
                ("BV1JhHv6sE1D", "archive"),
                ("BV1JhHv6sE1D", "merged"),
            ],
        )
        self.assertEqual(sum(r["size_bytes"] or 0 for r in records), 35)

    def test_目录不存在返回空(self):
        self.assertEqual(backup.scan_dir(tmpdir() / "没有这个目录"), [])


class TestBaseBv(unittest.TestCase):
    def test_标题里的别的BV不会抢走方括号里的id(self):
        name = "回应 BV1xx411c7mD [BV1yy411c7mE].mp4"
        self.assertEqual(backup.base_bv(name), "BV1yy411c7mE")
        self.assertTrue(backup.name_has_bv(name, "BV1yy411c7mE"))
        self.assertFalse(backup.name_has_bv(name, "BV1xx411c7mD"))

    def test_标题自带方括号BV时只认末尾真实id(self):
        name = "合集 [BV1xx411c7mD] 对比 [BV1yy411c7mE].mp4"
        self.assertEqual(backup.base_bv(name), "BV1yy411c7mE")
        self.assertTrue(backup.name_has_bv(name, "BV1yy411c7mE"))
        self.assertFalse(backup.name_has_bv(name, "BV1xx411c7mD"))

    def test_无括号旧文件名取最后一个BV(self):
        self.assertEqual(backup.base_bv("BV1xx411c7mD [a].mp4"), "BV1xx411c7mD")
        self.assertTrue(backup.name_has_bv("BV1xx411c7mD.f30080.mp4", "BV1xx411c7mD"))
        self.assertFalse(backup.name_has_bv("x BV1xx411c7mD2.mp4", "BV1xx411c7mD"))

    def test_非BV测试ID仍按边界匹配(self):
        self.assertTrue(backup.name_has_bv("FAILDELETED.f30077.mp4", "FAILDELETED"))
        self.assertFalse(backup.name_has_bv("XFAILDELETED.mp4", "FAILDELETED"))


class TestPlan(unittest.TestCase):
    def test_预览按视频去重且不把账本当作已找到的文件(self):
        first, second = "BV1JhHv6sE1D", "BV11Z421N7qE"
        for name in (f"[{first}_p1].mp4", f"[{first}_p2].mp4", "[BV193xozaEzB].mp4", "片段.mp4"):
            (self.old / name).write_bytes(b"video")
        (self.old / ".yt-dlp-archive.txt").write_text(f"bilibili {second}\n", encoding="utf-8")
        info = backup.preview_source(self.old, {first: "甲", second: "乙"})
        self.assertEqual(info["matched"], {first: "甲"})
        self.assertEqual({Path(p).name for p in info["unmatched"]}, {"[BV193xozaEzB].mp4", "片段.mp4"})
        self.assertEqual(store.list_external_sources(self.conn), [])

    def setUp(self):
        self.conn = make_db()
        self.root = tmpdir()
        self.row = make_favlist(self.conn)
        self.old = tmpdir()  # 假装是「认领的老目录」

    def _claim(self):
        store.add_external_source(self.conn, self.row["media_id"], str(self.old), note="老存档")
        return store.list_external_sources(self.conn, self.row["media_id"])[0]

    def tearDown(self):
        self.conn.close()

    def test_归档排除备份计划和失效统计_恢复后仍认领原文件(self):
        mid = self.row["media_id"]
        self._claim()
        path = self.old / "已备份 [BV1JhHv6sE1D].mp4"
        path.write_bytes(b"original")
        videos = {"BV1JhHv6sE1D": "present", "BV193xozaEzB": "present", "BV11Z421N7qE": "unavailable"}
        for bv, state in videos.items():
            add_video(self.conn, mid, bv, state=state)
            store.set_archived(self.conn, mid, bv, True)
        plan = backup.plan_for(self.conn, self.row, self.root)
        self.assertFalse(any(plan["counts"].values()))
        self.assertEqual(path.read_bytes(), b"original")
        for bv in videos:
            store.set_archived(self.conn, mid, bv, False)
        plan = backup.plan_for(self.conn, self.row, self.root)
        self.assertEqual(plan["counts"]["backed_up"], 1)
        self.assertEqual([v["bvid"] for v in plan["to_download"]], ["BV193xozaEzB"])
        self.assertEqual([v["bvid"] for v in plan["lost"]], ["BV11Z421N7qE"])

    def test_标题目录缺失末尾分P进入补下且跨来源补齐可识别(self):
        bv = "BV1JhHv6sE1D"
        mid = self.row["media_id"]
        add_video(self.conn, mid, bv)
        own = backup.resolve_own_dir(self.conn, self.row, self.root)
        (own / ".yt-dlp-archive.txt").write_text(f"bilibili {bv}_p1\nbilibili {bv}_p2\n", encoding="utf-8")
        first = own / "标题" / f"甲 [{bv}_p1].mp4"
        first.parent.mkdir()
        first.write_bytes(b"first")
        plan = backup.plan_for(self.conn, self.row, self.root)
        self.assertEqual(plan["counts"]["with_file"], 0)
        self.assertTrue(plan["to_download"][0]["recover"])
        self.assertEqual(plan["to_download"][0]["expected_parts"], 2)
        self._claim()
        second = self.old / "旧标题" / f"乙 [{bv}_p2].mp4"
        second.parent.mkdir()
        second.write_bytes(b"second")
        plan = backup.plan_for(self.conn, self.row, self.root)
        self.assertEqual(plan["counts"]["with_file"], 1)
        self.assertEqual(plan["counts"]["bytes"], 11)
        self.assertFalse(plan["to_download"])
        cache = store.backup_files_of(self.conn, mid, bv)
        self.assertEqual({Path(r["path"]) for r in cache if r["kind"] != "archive"}, {first, second})

    def test_根目录改到认领目录上层也不写老目录(self):
        mid = self.row["media_id"]
        old = self.root / self.row["title"]
        old.mkdir()
        archive = old / ".yt-dlp-archive.txt"
        archive.write_text("bilibili BV1JhHv6sE1D\n", encoding="utf-8")
        add_video(self.conn, mid, "BV1JhHv6sE1D")
        backup.resolve_own_dir(self.conn, self.row, str(tmpdir()))
        backup.claim_source(self.conn, self.row, "", str(old))
        plan = backup.plan_for(self.conn, self.row, str(self.root))
        self.assertFalse(plan["to_download"])
        self.assertIsNone(scan.export_snapshot(self.conn, mid, str(self.root)))
        self.assertNotEqual(backup.resolve_own_dir(self.conn, self.row, self.root), old)
        self.assertEqual(list(old.iterdir()), [archive])
        self.assertEqual([s["path"] for s in plan["sources"] if not s["writable"]], [str(old)])

    @unittest.skipUnless(can_create_symlinks(), "需要符号链接权限")
    def test_子目录软链接和备份根嵌入只读目录(self):
        (self.root / self.row["title"]).symlink_to(self.old, target_is_directory=True)
        store.add_external_source(self.conn, self.row["media_id"], str(self.old))
        folder = backup.resolve_own_dir(self.conn, self.row, self.root)
        self.assertEqual(folder.resolve().parent, self.root)
        with self.assertRaisesRegex(ValueError, "只读"):
            backup.resolve_own_dir(self.conn, self.row, self.old)
        self.assertEqual(list(self.old.iterdir()), [])

    def test_旧快照的归属优先于另一个夹的新标题(self):
        old = self.root / "Album"
        meta = old / ".favsentinel"
        meta.mkdir(parents=True)
        (meta / "manifest.json").write_text('{"media_id":"1"}', encoding="utf-8")
        first = make_favlist(self.conn, "1", "Zoo")
        second = make_favlist(self.conn, "2", "Album")
        dest = backup.resolve_own_dir(self.conn, second, self.root)
        self.assertNotEqual(dest, old)
        self.assertEqual(backup.resolve_own_dir(self.conn, first, self.root), old)
        paths = scan.export_all(self.conn, str(self.root))
        self.assertEqual(len(set(paths)), 2)
        self.assertEqual(json.loads((meta / "manifest.json").read_text(encoding="utf-8"))["media_id"], "1")

    def test_重复认领失败时保留备注和登记时间(self):
        initial = dict(self._claim())
        with mock.patch.object(backup, "refresh_inventory", side_effect=OSError("io")):
            with self.assertRaises(OSError):
                backup.claim_source(self.conn, self.row, self.root, str(self.old), note="新备注")
        self.assertEqual([dict(r) for r in store.list_external_sources(self.conn)], [initial])

    def test_换盘后同路径的只读目录不能沿用旧归属(self):
        managed = backup.resolve_own_dir(self.conn, self.row, self.root)
        managed.rename(self.root / "已移走")
        managed.mkdir()
        backup.claim_source(self.conn, self.row, self.root, managed)
        self.assertNotEqual(backup.resolve_own_dir(self.conn, self.row, self.root), managed)
        self.assertEqual(list(managed.iterdir()), [])

    def test_主动认领旧根的自有目录后切回旧根也只读(self):
        managed = backup.resolve_own_dir(self.conn, self.row, self.root)
        with self.assertRaisesRegex(ValueError, "自有目录"):
            backup.claim_source(self.conn, self.row, self.root, managed)
        backup.claim_source(self.conn, self.row, tmpdir(), managed)
        self.assertNotEqual(backup.resolve_own_dir(self.conn, self.row, self.root), managed)
        self.assertEqual(list(managed.iterdir()), [])

    def test_不覆盖损坏的旧快照(self):
        path = self.root / self.row["title"] / ".favsentinel" / "manifest.json"
        path.parent.mkdir(parents=True)
        path.write_bytes(b"{")
        self.assertIsNone(scan.export_snapshot(self.conn, self.row["media_id"], self.root))
        self.assertEqual(path.read_bytes(), b"{")

    def test_共享目录先扫认领方也能在自有夹重下(self):
        own = backup.resolve_own_dir(self.conn, self.row, self.root)
        (own / ".yt-dlp-archive.txt").write_text("bilibili BV1JhHv6sE1D\n", encoding="utf-8")
        other = make_favlist(self.conn, "123", "A")
        for row in (other, self.row):
            add_video(self.conn, row["media_id"], "BV1JhHv6sE1D")
        store.add_external_source(self.conn, "123", str(own))
        self.assertEqual(backup.plan_for(self.conn, other, self.root)["to_download"], [])
        plan = backup.plan_for(self.conn, self.row, self.root)
        self.assertTrue(plan["to_download"][0]["recover"])
        self.assertEqual(plan["counts"]["backed_up"], 0)

    def test_部分分P和残留轨不能掩盖缺失的文件(self):
        own = backup.resolve_own_dir(self.conn, self.row, self.root)
        bv = "BV1JhHv6sE1D"
        add_video(self.conn, self.row["media_id"], bv)
        (own / ".yt-dlp-archive.txt").write_text(f"bilibili {bv}_p1\nbilibili {bv}_p2\n", encoding="utf-8")
        (own / f"甲 [{bv}_p1].mp4").write_bytes(b"video")
        (own / f"乙 [{bv}_p2].f30080.mp4").write_bytes(b"video")
        plan = backup.plan_for(self.conn, self.row, self.root)
        self.assertEqual(plan["counts"]["with_file"], 0)
        self.assertTrue(plan["to_download"][0]["recover"])
        (own / f"乙 [{bv}_p2].f30280.m4a").write_bytes(b"audio")
        plan = backup.plan_for(self.conn, self.row, self.root)
        self.assertEqual(plan["counts"]["with_file"], 1)
        self.assertEqual(plan["to_download"], [])

    @unittest.skipUnless(can_create_symlinks(), "需要符号链接权限")
    def test_坏链接空文件和单条分离流不算成品(self):
        own = backup.resolve_own_dir(self.conn, self.row, self.root)
        for bv in ("BV1JhHv6sE1D", "BV193xozaEzB", "BV11Z421N7qE"):
            add_video(self.conn, self.row["media_id"], bv)
        (own / "[BV1JhHv6sE1D].mp4").symlink_to(own / "missing.mp4")
        (own / "[BV193xozaEzB].mp4").touch()
        (own / "[BV11Z421N7qE].f30080.mp4").write_bytes(b"video")
        plan = backup.plan_for(self.conn, self.row, self.root)
        self.assertEqual(plan["counts"]["to_download"], 3)
        self.assertEqual(plan["counts"]["backed_up"], 0)

    def test_跨来源核对分P不能把只有第一集当全套(self):
        bv = "BV1JhHv6sE1D"
        self._claim()
        add_video(self.conn, self.row["media_id"], bv)
        own = backup.resolve_own_dir(self.conn, self.row, self.root)
        (own / ".yt-dlp-archive.txt").write_text(f"bilibili {bv}_p2\n", encoding="utf-8")
        (self.old / f"甲 [{bv}_p1].mp4").write_bytes(b"first")
        plan = backup.plan_for(self.conn, self.row, self.root)
        self.assertEqual(plan["counts"]["to_download"], 1)
        self.assertEqual(plan["to_download"][0]["expected_parts"], 2)
        (own / f"乙 [{bv}_p2].mp4").write_bytes(b"second")
        plan = backup.plan_for(self.conn, self.row, self.root)
        self.assertEqual(plan["counts"]["with_file"], 1)
        self.assertFalse(plan["to_download"])

    def test_最高分P是空文件也算缺口(self):
        bv = "BV1JhHv6sE1D"
        add_video(self.conn, self.row["media_id"], bv)
        own = backup.resolve_own_dir(self.conn, self.row, self.root)
        (own / f"甲 [{bv}_p1].mp4").write_bytes(b"first")
        (own / f"乙 [{bv}_p2].mp4").touch()
        plan = backup.plan_for(self.conn, self.row, self.root)
        self.assertEqual(plan["counts"]["to_download"], 1)

    def test_无关文件不计入夹内覆盖且已取消不再待核实(self):
        self._claim()
        (self.old / "[BV1JhHv6sE1D].mp4").write_bytes(b"video")
        add_video(self.conn, self.row["media_id"], "BV193xozaEzB", state="removed")
        plan = backup.plan_for(self.conn, self.row, self.root)
        self.assertEqual(plan["counts"]["backed_up"], 0)
        self.assertEqual(plan["counts"]["bytes"], 0)
        self.assertEqual(plan["unknown"], [])
        self.assertEqual(backup.plan_all(self.conn, self.root, media_ids=[])["favlists"], [])

    def test_认领后已备份的不再列入待下载(self):
        (self.old / ".yt-dlp-archive.txt").write_text(
            "bilibili BV1JhHv6sE1D\nbilibili BV193xozaEzB_p1\n", encoding="utf-8"
        )
        self._claim()
        for bv in ("BV1JhHv6sE1D", "BV193xozaEzB", "BV11Z421N7qE"):
            add_video(self.conn, self.row["media_id"], bv)
        plan = backup.plan_for(self.conn, self.row, str(self.root))
        self.assertEqual([i["bvid"] for i in plan["to_download"]], ["BV11Z421N7qE"])
        self.assertEqual(plan["counts"]["backed_up"], 0)
        self.assertEqual(plan["counts"]["verify"], 2)

    def test_认领路径写库时展开波浪号(self):
        """`~/老存档` 原样写库，定时任务在别的 cwd 下会静默扫空、整夹重下。"""
        store.add_external_source(self.conn, self.row["media_id"], "~/老存档")
        stored = store.list_external_sources(self.conn, self.row["media_id"])[0]["path"]
        self.assertEqual(stored, str(Path("~/老存档").expanduser()))
        self.assertTrue(Path(stored).is_absolute())
        store.remove_external_source(self.conn, self.row["media_id"], "~/老存档")
        self.assertEqual(store.list_external_sources(self.conn, self.row["media_id"]), [])

    def test_两个夹认领同一目录_后盘点者不抹前一个夹的账(self):
        """同一个目录被两个夹认领时，后盘点的那个以前会把前一个夹的行整片 DELETE 掉。"""
        (self.old / "某视频 [BV1JhHv6sE1D].mp4").write_bytes(b"x" * 10)
        store.add_external_source(self.conn, self.row["media_id"], str(self.old))
        other = make_favlist(self.conn, media_id="999", title="学习收藏夹")
        store.add_external_source(self.conn, "999", str(self.old))

        self.assertEqual(backup.refresh_inventory(self.conn, self.row, str(self.root))["with_file"], 1)
        backup.refresh_inventory(self.conn, other, str(self.root))
        self.assertEqual(
            store.backup_stats(self.conn, self.row["media_id"])["with_file"], 1,
            "前一个夹的账不能被后盘点者删掉（否则下一轮会当成没备份）",
        )
        rows = list(self.conn.execute("SELECT * FROM backup_file WHERE scope=?", (str(self.old),)))
        self.assertEqual(len(rows), 1, "同一个文件只登记一行，认领人保持先到者")
        self.assertEqual(rows[0]["media_id"], str(self.row["media_id"]))

    def test_两个夹认领同一目录_后认领者的计划也认账(self):
        """备份属于目录：行归属先到者，但后认领者按 scope 读也必须看到已备份。"""
        for name, bv in (("甲", "BV1JhHv6sE1D"), ("乙", "BV193xozaEzB")):
            (self.old / f"{name} [{bv}].mp4").write_bytes(b"x" * 10)
        store.add_external_source(self.conn, self.row["media_id"], str(self.old))
        other = make_favlist(self.conn, media_id="999", title="学习收藏夹")
        store.add_external_source(self.conn, "999", str(self.old))
        for bv in ("BV1JhHv6sE1D", "BV193xozaEzB"):
            add_video(self.conn, self.row["media_id"], bv)
            add_video(self.conn, "999", bv)

        plan_a = backup.plan_for(self.conn, self.row, str(self.root))
        plan_b = backup.plan_for(self.conn, other, str(self.root))
        self.assertEqual((plan_a["counts"]["backed_up"], plan_a["counts"]["to_download"]), (2, 0))
        self.assertEqual(
            (plan_b["counts"]["backed_up"], plan_b["counts"]["to_download"]),
            (2, 0),
            "后认领者不能把已存在的备份整夹重下一遍",
        )

    def test_先认领者移走目录_后认领者仍看得到备份(self):
        """A 解除认领后重扫会删自己的行；B 仍认领同一目录，B 的计划不能掉回「已备份 0」。"""
        for name, bv in (("甲", "BV1JhHv6sE1D"), ("乙", "BV193xozaEzB")):
            (self.old / f"{name} [{bv}].mp4").write_bytes(b"x" * 10)
        store.add_external_source(self.conn, self.row["media_id"], str(self.old))
        other = make_favlist(self.conn, media_id="999", title="学习收藏夹")
        store.add_external_source(self.conn, "999", str(self.old))
        for bv in ("BV1JhHv6sE1D", "BV193xozaEzB"):
            add_video(self.conn, "999", bv)
        backup.plan_for(self.conn, self.row, str(self.root))
        backup.plan_for(self.conn, other, str(self.root))

        store.remove_external_source(self.conn, self.row["media_id"], str(self.old))
        backup.refresh_inventory(self.conn, self.row, str(self.root))
        plan_b = backup.plan_for(self.conn, other, str(self.root))
        self.assertEqual(
            (plan_b["counts"]["backed_up"], plan_b["counts"]["to_download"]), (2, 0)
        )

    def test_最后一个解除认领后不留孤儿账本行(self):
        """A 先认领、B 后认领，两人都解除后 /old 的行不能永远挂在 A 名下。"""
        scope = str(self.old)
        (self.old / "某视频 [BV1JhHv6sE1D].mp4").write_bytes(b"x" * 10)
        store.add_external_source(self.conn, self.row["media_id"], scope)
        other = make_favlist(self.conn, media_id="999", title="学习收藏夹")
        store.add_external_source(self.conn, "999", scope)
        backup.refresh_inventory(self.conn, self.row, str(self.root))
        backup.refresh_inventory(self.conn, other, str(self.root))
        self.assertEqual(len(list(self.conn.execute("SELECT * FROM backup_file WHERE scope=?", (scope,)))), 1)

        store.remove_external_source(self.conn, self.row["media_id"], scope)
        backup.refresh_inventory(self.conn, self.row, str(self.root))
        self.assertEqual(
            len(list(self.conn.execute("SELECT * FROM backup_file WHERE scope=?", (scope,)))), 1,
            "B 还认领着，A 的清账不能把共享行删掉",
        )
        store.remove_external_source(self.conn, "999", scope)
        backup.refresh_inventory(self.conn, other, str(self.root))
        self.assertEqual(
            list(self.conn.execute("SELECT * FROM backup_file WHERE scope=?", (scope,))), [],
            "没人认领也不是任何夹的 own_dir，孤儿行要清掉",
        )

    def test_认领别的夹的自有目录不能替它补下载(self):
        """夹 B 认领了夹 A 的自有目录：A 的账本缺口不能算成 B 的 recover。"""
        other = make_favlist(self.conn, media_id="999", title="学习收藏夹")
        # 先由 A 建立自有目录。同名但无归属记录的老目录必须受只读保护。
        own_a = backup.resolve_own_dir(self.conn, self.row, self.root)
        (own_a / ".yt-dlp-archive.txt").write_text("bilibili BV1JhHv6sE1D\n", encoding="utf-8")
        add_video(self.conn, self.row["media_id"], "BV1JhHv6sE1D")
        add_video(self.conn, other["media_id"], "BV1JhHv6sE1D")
        store.add_external_source(self.conn, "999", str(own_a))

        plan_a = backup.plan_for(self.conn, self.row, str(self.root))
        self.assertEqual([(i["bvid"], i["recover"]) for i in plan_a["to_download"]], [("BV1JhHv6sE1D", True)])
        plan_b = backup.plan_for(self.conn, other, str(self.root))
        self.assertEqual(plan_b["to_download"], [], "B 只读认领 A 的目录，不能拿 A 的账本缺口去重下")

    def test_盘点中途失败回滚_不把旧账清空(self):
        own = self.root / "音乐收藏夹"
        own.mkdir(parents=True)
        (own / "旧 [BV1JhHv6sE1D].mp4").write_bytes(b"x" * 7)
        backup.refresh_inventory(self.conn, self.row, str(self.root))
        self.assertEqual(store.backup_stats(self.conn, self.row["media_id"])["with_file"], 1)
        with mock.patch.object(backup.store, "replace_backup_files", side_effect=RuntimeError("半截中断")):
            with self.assertRaises(RuntimeError):
                backup.refresh_inventory(self.conn, self.row, str(self.root))
        self.assertEqual(
            store.backup_stats(self.conn, self.row["media_id"])["with_file"], 1,
            "扫描失败/中断不能先 clear 提交，旧账必须还在",
        )

    def test_自有目录里的新下载也算已备份(self):
        own = self.root / "音乐收藏夹"
        own.mkdir(parents=True)
        (own / "新 [BV11Z421N7qE].mp4").write_bytes(b"x" * 7)
        add_video(self.conn, self.row["media_id"], "BV11Z421N7qE")
        plan = backup.plan_for(self.conn, self.row, str(self.root))
        self.assertEqual(plan["to_download"], [])
        self.assertEqual(plan["counts"]["with_file"], 1)
        self.assertEqual(plan["counts"]["bytes"], 7)

    def test_失效且无备份单独归类(self):
        add_video(self.conn, self.row["media_id"], "BV1j44y1R7Pa", title="已失效视频", state="unavailable")
        plan = backup.plan_for(self.conn, self.row, str(self.root))
        self.assertEqual(plan["counts"]["lost_unbacked"], 1)
        self.assertEqual([i["bvid"] for i in plan["lost"]], ["BV1j44y1R7Pa"])
        self.assertEqual(plan["to_download"], [])  # 失效的不该去下载

    def test_自有账本有但文件不在会重下(self):
        own = self.root / "音乐收藏夹"
        own.mkdir(parents=True)
        (own / ".yt-dlp-archive.txt").write_text("bilibili BV1JhHv6sE1D\n", encoding="utf-8")
        add_video(self.conn, self.row["media_id"], "BV1JhHv6sE1D")
        plan = backup.plan_for(self.conn, self.row, str(self.root))
        self.assertEqual([(i["bvid"], i["recover"]) for i in plan["to_download"]], [("BV1JhHv6sE1D", True)])
        self.assertEqual(plan["warnings"][0]["count"], 1)

    def test_认领的账本有但文件不在不自动重下(self):
        (self.old / ".yt-dlp-archive.txt").write_text("bilibili BV1JhHv6sE1D\n", encoding="utf-8")
        self._claim()
        add_video(self.conn, self.row["media_id"], "BV1JhHv6sE1D")
        plan = backup.plan_for(self.conn, self.row, str(self.root))
        self.assertEqual(plan["to_download"], [], "认领目录只读，划不掉账本就别假装能重下")

    def test_账本有但文件不在会给出警告(self):
        (self.old / ".yt-dlp-archive.txt").write_text("bilibili BV1JhHv6sE1D\n", encoding="utf-8")
        self._claim()
        add_video(self.conn, self.row["media_id"], "BV1JhHv6sE1D")
        plan = backup.plan_for(self.conn, self.row, str(self.root))
        self.assertEqual(plan["counts"]["backed_up"], 0)
        self.assertEqual(plan["counts"]["verify"], 1)
        self.assertEqual(plan["counts"]["with_file"], 0)
        self.assertEqual(plan["warnings"][0]["kind"], "archive_only")
        self.assertEqual(plan["warnings"][0]["count"], 1)

    @unittest.skipIf(sys.platform == "win32", "chmod 0o000 仅适用于 POSIX")
    def test_认领目录不可读时保留旧账并给warning(self):
        """外置盘没挂/目录没权限时把账本清零 = GUI 显示已备份 0，下一轮整夹重下。"""
        (self.old / "某视频 [BV1JhHv6sE1D].mp4").write_bytes(b"x" * 10)
        self._claim()
        add_video(self.conn, self.row["media_id"], "BV1JhHv6sE1D")
        self.assertEqual(
            backup.plan_for(self.conn, self.row, str(self.root))["counts"]["backed_up"], 1
        )
        before = self.conn.execute("SELECT COUNT(*) AS n FROM backup_file").fetchone()["n"]
        self.old.chmod(0o000)  # 模拟没权限 / 外置盘没挂
        try:
            plan = backup.plan_for(self.conn, self.row, str(self.root))
        finally:
            self.old.chmod(0o700)
        after = self.conn.execute("SELECT COUNT(*) AS n FROM backup_file").fetchone()["n"]
        self.assertEqual(after, before, "读不到的来源不能把既有账本清空")
        self.assertEqual(plan["counts"]["backed_up"], 1)
        self.assertEqual(plan["to_download"], [], "账本还在，不该整夹重下")
        self.assertEqual(plan["warnings"][0]["kind"], "source_unreadable")
        self.assertEqual(plan["warnings"][0]["path"], str(self.old))

    def test_认领目录被删也不清账本(self):
        (self.old / "某视频 [BV1JhHv6sE1D].mp4").write_bytes(b"x" * 10)
        self._claim()
        add_video(self.conn, self.row["media_id"], "BV1JhHv6sE1D")
        backup.plan_for(self.conn, self.row, str(self.root))
        shutil.rmtree(self.old)  # 外置盘拔掉了
        plan = backup.plan_for(self.conn, self.row, str(self.root))
        self.assertEqual(plan["counts"]["backed_up"], 1)
        self.assertEqual(plan["to_download"], [])
        self.assertIn("source_unreadable", [w["kind"] for w in plan["warnings"]])

    def test_解除认领后重新变回待下载(self):
        (self.old / ".yt-dlp-archive.txt").write_text("bilibili BV1JhHv6sE1D\n", encoding="utf-8")
        self._claim()
        add_video(self.conn, self.row["media_id"], "BV1JhHv6sE1D")
        self.assertEqual(backup.plan_for(self.conn, self.row, str(self.root))["to_download"], [])
        store.remove_external_source(self.conn, self.row["media_id"], str(self.old))
        plan = backup.plan_for(self.conn, self.row, str(self.root))
        self.assertEqual([i["bvid"] for i in plan["to_download"]], ["BV1JhHv6sE1D"])

    def test_改名后备份目录不变_不整夹重下(self):
        add_video(self.conn, self.row["media_id"], "BV1JhHv6sE1D")
        first = backup.resolve_own_dir(self.conn, self.row, str(self.root))
        self.assertEqual(first.name, "音乐收藏夹")
        (first / "某视频 [BV1JhHv6sE1D].mp4").write_bytes(b"x" * 10)
        store.upsert_favlist(self.conn, self.row["media_id"], "改过的标题")
        row = self.conn.execute(
            "SELECT * FROM favlist WHERE media_id=?", (str(self.row["media_id"]),)
        ).fetchone()
        self.assertEqual(backup.resolve_own_dir(self.conn, row, str(self.root)), first)
        plan = backup.plan_for(self.conn, row, str(self.root))
        self.assertEqual(plan["to_download"], [], "改名不该让已备份的条目重新待下载")

    def test_改过名的夹占着老名字时新建同名夹不共用目录(self):
        # A 改标题后 own_dir 仍钉在「音乐收藏夹」；再新建一个恰好叫「音乐收藏夹」的夹，
        # 不能让它解析到 A 的目录（两个夹写一个目录，盘点会串味）
        self.conn.execute(
            "UPDATE favlist SET title='改过的标题', own_dir='音乐收藏夹' WHERE media_id=?",
            (str(self.row["media_id"]),),
        )
        self.conn.commit()
        other = make_favlist(self.conn, media_id="999", title="音乐收藏夹")
        self.assertEqual(
            backup.resolve_own_dir(self.conn, other, str(self.root)).name, "音乐收藏夹 [999]"
        )

    def test_盘点不会顺手造空目录(self):
        add_video(self.conn, self.row["media_id"], "BV1JhHv6sE1D")
        backup.plan_for(self.conn, self.row, str(self.root))
        self.assertEqual(list(self.root.iterdir()), [], "没下过视频的夹不留空目录（SPEC §4）")

    def test_老库按manifest认领旧标题目录(self):
        old = self.root / "旧标题"
        (old / ".favsentinel").mkdir(parents=True)
        (old / ".favsentinel" / "manifest.json").write_text(
            json.dumps({"media_id": str(self.row["media_id"])}), encoding="utf-8"
        )
        (old / "某视频 [BV1JhHv6sE1D].mp4").write_bytes(b"x" * 10)
        add_video(self.conn, self.row["media_id"], "BV1JhHv6sE1D")
        store.upsert_favlist(self.conn, self.row["media_id"], "新标题")  # 老库：own_dir 还是 NULL
        row = self.conn.execute(
            "SELECT * FROM favlist WHERE media_id=?", (str(self.row["media_id"]),)
        ).fetchone()
        self.assertIsNone(row["own_dir"])
        self.assertEqual(backup.resolve_own_dir(self.conn, row, str(self.root)), old)
        fresh = self.conn.execute(
            "SELECT * FROM favlist WHERE media_id=?", (str(self.row["media_id"]),)
        ).fetchone()
        self.assertEqual(fresh["own_dir"], "旧标题", "认领到的目录名要落库")
        self.assertEqual(backup.plan_for(self.conn, fresh, str(self.root))["counts"]["with_file"], 1)

    def test_盘点不重置首次见到的时间(self):
        scope = str(self.old)
        rec = {"bvid": "BV1JhHv6sE1D", "path": str(self.old / "a [BV1JhHv6sE1D].mp4"), "kind": "merged",
               "size_bytes": 5}
        store.replace_backup_files(self.conn, scope, [rec])
        self.conn.execute("UPDATE backup_file SET first_seen_at='2020-01-01T00:00:00+08:00'")
        self.conn.commit()
        store.replace_backup_files(self.conn, scope, [rec])
        rows = list(self.conn.execute("SELECT * FROM backup_file WHERE scope=?", (scope,)))
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["first_seen_at"], "2020-01-01T00:00:00+08:00")
    def test_目录_name撞名时两边都补media_id(self):
        titles = {"1": "音乐收藏夹", "2": "音乐收藏夹"}
        self.assertEqual(backup.own_dir_name("音乐收藏夹", "1", titles), "音乐收藏夹 [1]")
        self.assertEqual(backup.own_dir_name("音乐收藏夹", "2", titles), "音乐收藏夹 [2]")

    def test_目录_name不撞名时原样(self):
        titles = {"1": "音乐收藏夹", "2": "学习收藏夹"}
        self.assertEqual(backup.own_dir_name("音乐收藏夹", "1", titles), "音乐收藏夹")

    def test_目录_name去掉路径分隔符(self):
        self.assertEqual(backup.safe_dirname("a/b:c*d?e\"f<g>h|i"), "a_b_c_d_e_f_g_h_i")
        self.assertEqual(backup.safe_dirname("   ", "42"), "42")

    def test_超长标题按字节截断到120以内(self):
        name = backup.safe_dirname("测" * 300, "42")
        self.assertLessEqual(len(name.encode("utf-8")), backup.DIRNAME_MAX_BYTES)
        self.assertTrue(name)

    def test_超长标题也能建出目录(self):
        """不截断时 mkdir 报 OSError Errno 36，而 own_dir 那时已经落库。"""
        store.upsert_favlist(self.conn, "999", "测" * 300)
        row = self.conn.execute("SELECT * FROM favlist WHERE media_id='999'").fetchone()
        d = backup.resolve_own_dir(self.conn, row, str(self.root))
        self.assertTrue(d.is_dir())
        self.assertLessEqual(len(d.name.encode("utf-8")), backup.DIRNAME_MAX_BYTES)

    def test_plan_all_只算勾了备份的夹(self):
        other = make_favlist(self.conn, media_id="999", title="学习收藏夹", backup_enabled=False)
        add_video(self.conn, other["media_id"], "BV11Z421N7qE")
        plan = backup.plan_all(self.conn, str(self.root), only_backup_enabled=True)
        self.assertEqual([f["title"] for f in plan["favlists"]], ["音乐收藏夹"])
        self.assertEqual(plan["totals"]["to_download"], 0)


    def test_自有目录被删但备份根还在_重新进待下载(self):
        """换了一块空盘/手删了收藏夹目录：不能再显示「已备份」，要重新下。"""
        own = self.root / "音乐收藏夹"
        own.mkdir(parents=True)
        (own / "旧 [BV1JhHv6sE1D].mp4").write_bytes(b"x" * 10)
        add_video(self.conn, self.row["media_id"], "BV1JhHv6sE1D")
        add_video(self.conn, self.row["media_id"], "BV193xozaEzB")
        plan = backup.plan_for(self.conn, self.row, str(self.root))
        self.assertEqual(plan["counts"]["backed_up"], 1)
        shutil.rmtree(own)
        plan = backup.plan_for(self.conn, self.row, str(self.root))
        self.assertEqual(
            {i["bvid"] for i in plan["to_download"]}, {"BV1JhHv6sE1D", "BV193xozaEzB"},
            "自有目录没了（备份根还在）就该全部重新进待下载",
        )
        self.assertEqual(plan["warnings"], [], "备份根还在，这不算「来源读不到」")

    def test_整个备份根不在_保留旧账并告警(self):
        """外置盘没挂时不能把账清空（否则挂回来之前会以为全没备份），但要让人看见。"""
        own = self.root / "音乐收藏夹"
        own.mkdir(parents=True)
        (own / "旧 [BV1JhHv6sE1D].mp4").write_bytes(b"x" * 10)
        add_video(self.conn, self.row["media_id"], "BV1JhHv6sE1D")
        backup.plan_for(self.conn, self.row, str(self.root))
        # 模拟外置盘没挂：备份根的路径没变，只是目录现在不在了
        shutil.move(str(self.root), str(tmpdir() / "拔掉的盘"))
        plan = backup.plan_for(self.conn, self.row, str(self.root))
        self.assertEqual(plan["counts"]["backed_up"], 1)
        kinds = [w["kind"] for w in plan["warnings"]]
        self.assertIn("source_unreadable", kinds)

    def test_共享目录文件被删_任何夹重扫都清掉陈旧行(self):
        """行归先认领者名下，但目录是真相：另一个夹重扫发现文件没了也得清，不能永远「已备份」。"""
        (self.old / "甲 [BV1JhHv6sE1D].mp4").write_bytes(b"x" * 10)
        add_video(self.conn, self.row["media_id"], "BV1JhHv6sE1D")
        store.add_external_source(self.conn, self.row["media_id"], str(self.old))
        backup.refresh_inventory(self.conn, self.row, str(self.root))

        other = make_favlist(self.conn, media_id="999", title="学习收藏夹")
        store.add_external_source(self.conn, "999", str(self.old))
        add_video(self.conn, "999", "BV1JhHv6sE1D")
        (self.old / "甲 [BV1JhHv6sE1D].mp4").unlink()

        plan_b = backup.plan_for(self.conn, other, str(self.root))
        self.assertEqual(
            [i["bvid"] for i in plan_b["to_download"]], ["BV1JhHv6sE1D"],
            "文件已被删，后认领者重扫后不能还把它当已备份",
        )

    def test_自己目录被重复认领时只算自有来源一次(self):
        own = backup.resolve_own_dir(self.conn, self.row, str(self.root))
        store.add_external_source(self.conn, self.row["media_id"], str(own))
        sources = backup.sources_of(self.conn, self.row, str(self.root))
        self.assertEqual([s["source"] for s in sources], ["own"])


class TestHumanSize(unittest.TestCase):
    def test_格式化(self):
        self.assertEqual(backup.human_size(0), "0 B")
        self.assertEqual(backup.human_size(1023), "1023 B")
        self.assertEqual(backup.human_size(1024), "1.0 KB")
        self.assertEqual(backup.human_size(11882171340), "11.1 GB")


if __name__ == "__main__":
    unittest.main()
