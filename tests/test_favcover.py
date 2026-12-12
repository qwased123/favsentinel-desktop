"""收藏夹封面：接口分页、迁移/回填、扫描写回与卡片懒加载。"""

from __future__ import annotations

import importlib.util
import os
import tempfile
import unittest
from pathlib import Path

from favsentinel import api, scan, store


class FoldersApiTests(unittest.TestCase):
    def test_created_list_paginates_and_reads_cover(self):
        client = api.Client()
        calls = []

        def fake_call(url, params=None, **kwargs):
            calls.append((url, dict(params or {})))
            page = params["pn"]
            if page == 1:
                return {"data": {"list": [
                    {"id": 11, "title": "甲", "media_count": 2, "attr": 0, "cover": "https://i/1.jpg"},
                ], "has_more": True}}
            return {"data": {"list": [
                {"id": 22, "title": "乙", "media_count": 3, "attr": 3, "cover": "https://i/2.jpg"},
            ], "has_more": False}}

        client._call = fake_call
        folders = client.fav_folders("42")

        self.assertEqual([f["media_id"] for f in folders], ["11", "22"])
        self.assertEqual([f["cover"] for f in folders], ["https://i/1.jpg", "https://i/2.jpg"])
        self.assertEqual([c[1]["pn"] for c in calls], [1, 2])
        self.assertTrue(all(c[0].endswith("/x/v3/fav/folder/created/list") for c in calls))

    def test_fallback_to_list_all_without_cover(self):
        client = api.Client()
        calls = []

        def fake_call(url, params=None, **kwargs):
            calls.append(url)
            if url.endswith("/created/list"):
                return {"data": None}
            return {"data": {"list": [{"id": 33, "title": "丙", "media_count": 1, "attr": 0}]}}

        client._call = fake_call
        folders = client.fav_folders("42")
        self.assertEqual(len(calls), 2)
        self.assertEqual(folders[0]["media_id"], "33")
        self.assertEqual(folders[0]["cover"], "")


class StoreCoverTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory(prefix="favsentinel-cover-")
        self.addCleanup(self.dir.cleanup)
        self.conn = store.connect(Path(self.dir.name) / "state.db")
        self.addCleanup(self.conn.close)
        store.init_db(self.conn)

    def test_upsert_does_not_erase_existing_cover_with_empty_value(self):
        store.upsert_favlist(self.conn, "1", "甲", media_count=1, cover_url="https://i/old.jpg")
        store.upsert_favlist(self.conn, "1", "甲改名", media_count=2, cover_url="")
        row = self.conn.execute("SELECT * FROM favlist WHERE media_id='1'").fetchone()
        self.assertEqual(row["cover_url"], "https://i/old.jpg")
        self.assertEqual(row["media_count"], 2)

    def test_migrate_backfills_cover_from_first_video(self):
        store.upsert_favlist(self.conn, "1", "甲", media_count=1)
        store.upsert_video(self.conn, "BV1", {"title": "视频", "cover_url": "https://i/v.jpg"})
        store.set_state(self.conn, "1", "BV1", "present", seq=0)
        store.migrate(self.conn)
        row = self.conn.execute("SELECT cover_url FROM favlist WHERE media_id='1'").fetchone()
        self.assertEqual(row["cover_url"], "https://i/v.jpg")

    def test_scan_writes_folder_cover(self):
        store.upsert_favlist(self.conn, "1", "甲", media_count=0)

        class Client:
            def fav_medias(self, _media_id):
                return {"id": "1", "title": "甲", "cover": "https://i/folder.jpg"}, []

            def fav_ids(self, _media_id):
                return []

        scan.scan_favlist(self.conn, Client(), "1", verify_budget=0)
        row = self.conn.execute("SELECT cover_url FROM favlist WHERE media_id='1'").fetchone()
        self.assertEqual(row["cover_url"], "https://i/folder.jpg")


@unittest.skipUnless(importlib.util.find_spec("PySide6"), "desktop extras not installed")
class CardTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6.QtWidgets import QApplication
        cls.qt = QApplication.instance() or QApplication([])

    def test_管理页可见时才请求收藏夹封面(self):
        from unittest.mock import patch
        from PySide6.QtTest import QTest
        from test_desktop import _open_window

        def seed(conn):
            store.upsert_favlist(conn, "1", "甲", cover_url="https://i/folder.jpg")

        with _open_window(seed) as (window, _), patch.object(window._cover_store, "request", return_value=None) as get:
            window.show()
            QTest.qWait(30)
            get.assert_not_called()
            window._manage_folders()
            QTest.qWait(30)
            get.assert_any_call("fav-1", "https://i/folder.jpg")


if __name__ == "__main__":
    unittest.main()
