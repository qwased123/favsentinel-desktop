"""扫描判定与状态库的离线测试（不需要网络、不需要登录）。

跑法： cd /path/to/favsentinel && PYTHONPATH=src python3 -m unittest discover -s tests -v
"""

from __future__ import annotations

import json
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from favsentinel import api, config, scan, store
from support import can_create_symlinks, temp_dir


def make_db() -> sqlite3.Connection:
    tmp = temp_dir("favsentinel-test-") / "state.db"
    conn = store.connect(tmp)
    store.init_db(conn)
    return conn


class FakeClient:
    """假客户端：成员名单 + 明细 + view 返回码都由测试给定。"""

    def __init__(self, media_id="1234", medias=None, extra_ids=None, views=None):
        self.media_id = str(media_id)
        self._medias = list(medias or [])
        self._extra_ids = list(extra_ids or [])
        self._views = dict(views or {})
        self.view_calls = []

    def fav_medias(self, media_id):
        return {"id": self.media_id, "title": "测试夹"}, [dict(m) for m in self._medias]

    def fav_ids(self, media_id):
        ids = [{"bvid": m["bvid"], "aid": str(m.get("id", ""))} for m in self._medias]
        ids.extend({"bvid": b, "aid": ""} for b in self._extra_ids)
        return ids

    def view(self, bvid=None, aid=None):
        self.view_calls.append(bvid)
        code = self._views.get(bvid, 62002)
        if code == 0:
            return 0, {"aid": 1, "title": "还活着的视频", "owner": {"mid": 9, "name": "UP"}, "stat": {"view": 1}}, "OK"
        return code, None, "稿件不可见"


VALID_JPEG = b"\xff\xd8\xff" + b"x" * 600  # 过得了「文件头 + 大于 512 字节」的封面校验


class CoverClient(FakeClient):
    """假客户端 + 假取图：记录取过哪些封面。"""

    def __init__(self, *args, payload=VALID_JPEG, **kwargs):
        super().__init__(*args, **kwargs)
        self.payload = payload
        self.fetched: list[str] = []

    def fetch_image(self, url):
        self.fetched.append(url)
        return self.payload


def media(bvid, title="正常视频", attr=0, fav_time=1700000000):
    return {
        "bvid": bvid, "id": 1, "title": title, "attr": attr, "fav_time": fav_time,
        "duration": 100, "cover": "http://x/y.jpg",
        "upper": {"mid": 9, "name": "UP 主"},
        "cnt_info": {"play": 5},
    }


class TestClassify(unittest.TestCase):
    def test_listed(self):
        self.assertEqual(scan.classify_listed(0, "正常视频"), "present")
        self.assertEqual(scan.classify_listed(None, "正常视频"), "present")
        self.assertEqual(scan.classify_listed(1, "正常视频"), "unavailable")
        self.assertEqual(scan.classify_listed(0, "已失效视频"), "unavailable")
        self.assertEqual(scan.classify_listed(0, " 已失效视频"), "unavailable")

    def test_verify(self):
        self.assertEqual(scan.classify_verify(0), "removed")
        self.assertEqual(scan.classify_verify(62002), "unavailable")
        self.assertEqual(scan.classify_verify(-404), "unavailable")
        self.assertEqual(scan.classify_verify(-403), "unavailable")
        self.assertEqual(scan.classify_verify(None), "missing")
        self.assertEqual(scan.classify_verify(-352), "missing")
        self.assertEqual(scan.classify_verify(-400), "missing")


class TestScan(unittest.TestCase):
    def setUp(self):
        self.conn = make_db()
        self.addCleanup(self.conn.close)

    def test_first_scan_silent(self):
        """首次扫描只记账、不产生变化事件（避免上线就炸出几百条历史）。"""
        client = FakeClient(medias=[media("BV1"), media("BV2", title="已失效视频")])
        stats = scan.scan_favlist(self.conn, client, "1234", verify_budget=10)
        self.assertEqual(store.get_state(self.conn, "1234", "BV1"), "present")
        self.assertEqual(store.get_state(self.conn, "1234", "BV2"), "unavailable")
        self.assertEqual(store.recent_events(self.conn), [])
        self.assertEqual(stats["counts"]["total"], 2)

    def test_second_scan_detects_unavailable(self):
        client = FakeClient(medias=[media("BV1"), media("BV2")])
        scan.scan_favlist(self.conn, client, "1234", verify_budget=10)
        # 第二次：BV2 从列表里消失，且 view 说稿件不可见
        client2 = FakeClient(medias=[media("BV1")], views={"BV2": 62002})
        scan.scan_favlist(self.conn, client2, "1234", verify_budget=10)
        self.assertEqual(store.get_state(self.conn, "1234", "BV2"), "unavailable")
        events = store.recent_events(self.conn)
        self.assertEqual(len(events), 1)
        self.assertEqual((events[0]["from_state"], events[0]["to_state"]), ("present", "unavailable"))

    def test_second_scan_removed_vs_unavailable(self):
        client = FakeClient(medias=[media("BV1"), media("BV2")])
        scan.scan_favlist(self.conn, client, "1234", verify_budget=10)
        client2 = FakeClient(medias=[media("BV1")], views={"BV2": 0})  # 视频还在 → 只是取消收藏
        scan.scan_favlist(self.conn, client2, "1234", verify_budget=10)
        self.assertEqual(store.get_state(self.conn, "1234", "BV2"), "removed")
        self.assertEqual([v["bvid"] for v in store.videos_of(self.conn, "1234", archived=True)], ["BV2"])
        scan.scan_favlist(self.conn, client, "1234", covers=False)
        self.assertEqual(store.counts(self.conn, "1234")["total"], 2)

    def test_夹内先失效再取消收藏_归档保留留证且重新收藏恢复显示(self):
        def run(client):
            return scan.scan_favlist(self.conn, client, "1234", verify_budget=0, covers=False)

        run(FakeClient(medias=[media("BV1", title="原始标题")]))
        dead = FakeClient(medias=[media("BV1", title="已失效视频", attr=1)])
        self.assertEqual(run(dead)["invalidated"], 1)
        with mock.patch.object(dead, "fav_ids", side_effect=api.ApiError("读取失败")):
            with self.assertRaises(api.ApiError):
                run(dead)
        row, = store.videos_of(self.conn, "1234", archived=False)
        self.assertTrue(row["in_favlist"])
        self.assertTrue(row["unavailable_at"])
        empty = FakeClient()
        result = run(empty)
        self.assertEqual((result["total"], result["departed"], result["archived"]), (0, 1, 1))
        archived, = store.videos_of(self.conn, "1234", archived=True)
        self.assertFalse(archived["in_favlist"])
        self.assertEqual(archived["archive_reason"], "auto")
        self.assertTrue(archived["removed_at"])
        self.assertEqual(archived["unavailable_at"], row["unavailable_at"])
        self.assertEqual((archived["state"], archived["title"], archived["fav_time"]),
                         ("unavailable", "原始标题", 1700000000))
        self.assertEqual(len(store.recent_events(self.conn)), 1)
        store.set_archived(self.conn, "1234", "BV1", False)
        self.assertEqual(run(empty)["total"], 1)
        store.set_archived(self.conn, "1234", "BV1", True)
        self.assertEqual(run(dead)["counts"]["unavailable"], 1)
        self.assertEqual(empty.view_calls, [])

    def test_突然消失后核实失效_即使经过待核实或重复扫描也保留提醒(self):
        listed = FakeClient(medias=[media("BV1"), media("BV2")])
        scan.scan_favlist(self.conn, listed, "1234", covers=False)
        empty = FakeClient()
        for _ in range(3):
            result = scan.scan_favlist(self.conn, empty, "1234", verify_budget=1, covers=False)
        self.assertEqual(result["counts"]["unavailable"], 2)
        self.assertEqual(empty.view_calls, ["BV1", "BV2"])
        self.assertEqual(store.videos_of(self.conn, "1234", archived=True), [])

    def test_budget_exhausted_is_missing_not_alarm(self):
        client = FakeClient(medias=[media("BV1"), media("BV2"), media("BV3")])
        scan.scan_favlist(self.conn, client, "1234", verify_budget=10)
        client2 = FakeClient(medias=[media("BV1")], views={"BV2": 62002, "BV3": 62002})
        scan.scan_favlist(self.conn, client2, "1234", verify_budget=0)  # 预算为 0
        self.assertEqual(store.get_state(self.conn, "1234", "BV2"), "missing")
        self.assertEqual(store.get_state(self.conn, "1234", "BV3"), "missing")
        self.assertEqual(client2.view_calls, [])  # 一次核实接口都没打
        self.assertEqual(store.recent_events(self.conn), [])

    def test_known_gone_not_reverified(self):
        """已经确认没了的视频，下次扫描不再浪费核实请求。"""
        client = FakeClient(medias=[media("BV1"), media("BV2")])
        scan.scan_favlist(self.conn, client, "1234", verify_budget=10)
        scan.scan_favlist(self.conn, FakeClient(medias=[media("BV1")], views={"BV2": 62002}), "1234", verify_budget=10)
        client3 = FakeClient(medias=[media("BV1")], views={"BV2": 62002})
        scan.scan_favlist(self.conn, client3, "1234", verify_budget=10)
        self.assertEqual(client3.view_calls, [])
        self.assertEqual(len(store.recent_events(self.conn)), 1)

    def test_失效占位条目不覆盖真实时长(self):
        """二次扫描时失效条目 duration=0 是占位值，不能盖掉第一次拿到的真实时长。"""
        scan.scan_favlist(self.conn, FakeClient(medias=[media("BV1")]), "1234", verify_budget=10)
        dead = media("BV1", title="已失效视频", attr=1)
        dead["duration"] = 0
        scan.scan_favlist(self.conn, FakeClient(medias=[dead]), "1234", verify_budget=10)
        row = self.conn.execute("SELECT duration FROM video WHERE bvid='BV1'").fetchone()
        self.assertEqual(row["duration"], 100, "duration=0 的占位值不能覆盖真实时长")

    def test_失效占位符不覆盖真实标题封面(self):
        """B 站对已删视频返回字符串「已失效视频」+占位封面，不能拿它抹掉留证。"""
        scan.scan_favlist(self.conn, FakeClient(medias=[media("BV1", title="真实标题")]), "1234", verify_budget=10)
        dead = media("BV1", title="已失效视频", attr=1)
        dead["cover"] = "http://x/dead_placeholder.jpg"
        scan.scan_favlist(self.conn, FakeClient(medias=[dead]), "1234", verify_budget=10)
        self.assertEqual(store.get_state(self.conn, "1234", "BV1"), "unavailable")
        row = self.conn.execute("SELECT title, cover_url FROM video WHERE bvid='BV1'").fetchone()
        self.assertEqual(row["title"], "真实标题")
        self.assertEqual(row["cover_url"], "http://x/y.jpg")

    def test_待核实时不落事件_核实出结果要落(self):
        scan.scan_favlist(self.conn, FakeClient(medias=[media("BV1"), media("BV2")]), "1234", verify_budget=10)
        # 核实接口失败 → 待核实，不报警
        scan.scan_favlist(self.conn, FakeClient(medias=[media("BV2")], views={"BV1": -400}), "1234", verify_budget=10)
        self.assertEqual(store.get_state(self.conn, "1234", "BV1"), "missing")
        self.assertEqual(store.recent_events(self.conn), [])
        # 下一轮核实成功、确认已删 → 这是真变化，必须落事件
        scan.scan_favlist(self.conn, FakeClient(medias=[media("BV2")], views={"BV1": 62002}), "1234", verify_budget=10)
        events = store.recent_events(self.conn)
        self.assertEqual([(e["from_state"], e["to_state"]) for e in events], [("missing", "unavailable")])

    def test_待核实又回来不落事件(self):
        scan.scan_favlist(self.conn, FakeClient(medias=[media("BV1"), media("BV2")]), "1234", verify_budget=10)
        scan.scan_favlist(self.conn, FakeClient(medias=[media("BV2")], views={"BV1": -400}), "1234", verify_budget=10)
        scan.scan_favlist(self.conn, FakeClient(medias=[media("BV1"), media("BV2")]), "1234", verify_budget=10)
        self.assertEqual(store.get_state(self.conn, "1234", "BV1"), "present")
        self.assertEqual(store.recent_events(self.conn), [], "待核实来回抖动不算用户眼里的变化")

    def test_bvid_only_in_media_list(self):
        """只出现在明细、不在 ids 名单里的条目也要被记上。"""
        client = FakeClient(medias=[media("BV1")], extra_ids=["BV9"])
        scan.scan_favlist(self.conn, client, "1234", verify_budget=10)
        self.assertEqual(store.get_state(self.conn, "1234", "BV9"), "present")

    def test_只有名单没有明细不应把失效视频判为恢复(self):
        good = FakeClient(medias=[media("BV1")])
        dead = FakeClient(medias=[media("BV1", attr=9, title="已失效视频")])
        for client in (good, dead, FakeClient(extra_ids=["BV1"]), dead):
            scan.scan_favlist(self.conn, client, "1234")
        self.assertEqual([e["to_state"] for e in store.recent_events(self.conn)], ["unavailable"])
        scan.scan_favlist(self.conn, good, "1234")
        self.assertEqual(store.get_state(self.conn, "1234", "BV1"), "present")

    def test_无变化复扫不逐条查询状态或重写成员行(self):
        client = FakeClient(medias=[media(f"BV{i}") for i in range(20)])
        scan.scan_favlist(self.conn, client, "1234")
        queries = []
        before = self.conn.total_changes
        self.conn.set_trace_callback(queries.append)
        try:
            scan.scan_favlist(self.conn, client, "1234")
        finally:
            self.conn.set_trace_callback(None)
        self.assertLess(sum(q.lstrip().startswith("SELECT") for q in queries), 8)
        self.assertLess(self.conn.total_changes - before, 30)

    def test_只在明细里的失效条目也要判定并落事件(self):
        """B 站有时只在明细里给失效条目、ids 名单里没有它：这类条目不能漏判。"""
        scan.scan_favlist(self.conn, FakeClient(medias=[media("BV1"), media("BV2")]), "1234", verify_budget=10)

        class DetailsOnlyIds(FakeClient):
            def fav_ids(self, media_id):
                return [{"bvid": "BV1", "aid": "1"}]  # 名单里没有 BV2

        client = DetailsOnlyIds(medias=[media("BV1"), media("BV2", title="已失效视频", attr=9)])
        stats = scan.scan_favlist(self.conn, client, "1234", verify_budget=10)
        self.assertEqual(store.get_state(self.conn, "1234", "BV2"), "unavailable")
        self.assertEqual(stats["counts"]["total"], 2)
        self.assertEqual(
            [(e["bvid"], e["to_state"]) for e in store.recent_events(self.conn)],
            [("BV2", "unavailable")],
        )
        self.assertEqual(client.view_calls, [], "在名单并集里的条目不该再花核实预算")

    def test_对账名单拿不到就整轮作废_不写状态也不停守望(self):
        """ids 失败时拿明细顶替，会让「没扫到」变成「还在」：宁可这轮什么都不改。"""
        store.upsert_favlist(self.conn, "1234", "夹")
        store.set_selected(self.conn, "1234", True)
        scan.scan_favlist(self.conn, FakeClient(medias=[media("BV1")]), "1234", verify_budget=10)
        store.set_state(self.conn, "1234", "BV2", "present")

        class NoIds(FakeClient):
            def fav_ids(self, media_id):
                raise api.ApiError("HTTP 412（可能被风控）", code=412)

        with self.assertRaises(api.ApiError):
            scan.scan_favlist(self.conn, NoIds(medias=[media("BV1"), media("BV3")]), "1234", verify_budget=10)

        self.assertIsNone(store.get_state(self.conn, "1234", "BV3"), "这轮没成功，不能把新条目写进去")
        self.assertEqual(store.get_state(self.conn, "1234", "BV2"), "present", "也不能把没扫到的当没了")
        row = self.conn.execute("SELECT selected, fail_count FROM favlist WHERE media_id='1234'").fetchone()
        self.assertEqual((row["selected"], row["fail_count"]), (1, 0), "临时失败不计数、不停守望")
        last_scan = self.conn.execute("SELECT ok, error FROM scan ORDER BY id DESC LIMIT 1").fetchone()
        self.assertEqual(last_scan["ok"], 0)
        self.assertIn("412", last_scan["error"])

    def test_same_video_two_favlists_independent(self):
        client = FakeClient(medias=[media("BV1")])
        scan.scan_favlist(self.conn, client, "1234", verify_budget=10)
        scan.scan_favlist(self.conn, client, "5678", verify_budget=10)
        self.assertEqual(store.get_state(self.conn, "1234", "BV1"), "present")
        self.assertEqual(store.get_state(self.conn, "5678", "BV1"), "present")
        store.set_state(self.conn, "5678", "BV1", "unavailable", avail_code=62002, checked=True)
        self.assertEqual(store.get_state(self.conn, "1234", "BV1"), "present")


    def test_趁还活着把封面存下来(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": tmp}):
            scan.scan_favlist(self.conn, CoverClient(medias=[media("BV1")]), "1234", verify_budget=10)
            saved = config.covers_dir() / "BV1.jpg"
            self.assertEqual(saved.read_bytes(), VALID_JPEG)
            client = CoverClient(medias=[media("BV1")])
            scan.scan_favlist(self.conn, client, "1234", verify_budget=10)
            self.assertEqual(client.fetched, [], "已经存过的封面不重复下载")

    def test_写坏的封面会重取(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": tmp}):
            covers = config.covers_dir()
            covers.mkdir(parents=True)
            (covers / "BV1.jpg").write_bytes(b"not-an-image")  # 没有图头、也不到 512 字节
            client = CoverClient(medias=[media("BV1")])
            scan.scan_favlist(self.conn, client, "1234", verify_budget=10)
            self.assertEqual(client.fetched, ["http://x/y.jpg"], "坏封面要重取，不能坏一次就永远坏着")
            self.assertEqual((covers / "BV1.jpg").read_bytes(), VALID_JPEG)

    def test_gif和webp封面也算有效(self):
        webp = b"RIFF\x00\x00\x00\x00WEBPVP8 " + b"x" * 600
        gif = b"GIF89a" + b"x" * 600
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": tmp}):
            covers = config.covers_dir()
            covers.mkdir(parents=True)
            (covers / "BV1.jpg").write_bytes(webp)
            (covers / "BV2.jpg").write_bytes(gif)
            client = CoverClient(medias=[media("BV1"), media("BV2")])
            scan.scan_favlist(self.conn, client, "1234", verify_budget=10)
            self.assertEqual(client.fetched, [], "WebP/GIF 已是有效留证，不该重复下载")
            self.assertEqual(scan._looks_like_image(webp), True)
            self.assertEqual(scan._looks_like_image(gif), True)

    def test_网络请求不持有写事务(self):
        """order 循环先提交内存里的判定，gone 核实和封面留证都不许在写事务里联网。"""
        scan.scan_favlist(self.conn, FakeClient(medias=[media("BV2")]), "1234", verify_budget=10)
        observed: list[bool] = []
        conn = self.conn

        class Spy(CoverClient):
            def _check(self):
                observed.append(conn.in_transaction)

            def fav_medias(self, media_id):
                self._check()
                info, items = super().fav_medias(media_id)
                return {**info, "cover": "https://i/folder.jpg"}, items

            def fav_ids(self, media_id):
                self._check()
                return super().fav_ids(media_id)

            def view(self, bvid=None, aid=None):
                self._check()
                return super().view(bvid, aid)

            def fetch_image(self, url):
                self._check()
                return super().fetch_image(url)

        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": tmp}):
            scan.scan_favlist(
                self.conn, Spy(medias=[media("BV1")], views={"BV2": 62002}), "1234", verify_budget=10
            )
        self.assertTrue(observed)
        self.assertNotIn(True, observed, "联网请求期间不能持有未提交的 SQLite 写事务")

    def test_png封面也算有效(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": tmp}):
            covers = config.covers_dir()
            covers.mkdir(parents=True)
            (covers / "BV1.jpg").write_bytes(b"\x89PNG\r\n\x1a\n" + b"x" * 600)
            client = CoverClient(medias=[media("BV1")])
            scan.scan_favlist(self.conn, client, "1234", verify_budget=10)
            self.assertEqual(client.fetched, [])

    def test_失效条目不去取封面(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": tmp}):
            client = CoverClient(medias=[media("BV1", title="已失效视频", attr=1)])
            scan.scan_favlist(self.conn, client, "1234", verify_budget=10)
            self.assertEqual(client.fetched, [])
            self.assertFalse((config.covers_dir() / "BV1.jpg").exists())

    def test_封面目录写不进去也不中断整夹扫描(self):
        """留证是尽力而为：一张图写失败不能让整轮扫描没有结果。"""
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": tmp}):
            covers = config.covers_dir()
            covers.mkdir(parents=True)
            covers.chmod(0o555)  # 只读目录：tmp 文件写不进去
            try:
                client = CoverClient(medias=[media("BV1"), media("BV2")])
                stats = scan.scan_favlist(self.conn, client, "1234", verify_budget=10)
            finally:
                covers.chmod(0o755)  # 临时目录退出前得还原，否则清理不了
            self.assertEqual(stats["counts"]["total"], 2, "两张封面都没写成功，但两条视频都要入库")
            self.assertEqual(store.get_state(self.conn, "1234", "BV1"), "present")
            self.assertEqual(store.get_state(self.conn, "1234", "BV2"), "present")
            self.assertEqual(list(covers.glob("*.tmp")), [], "不许留下半张图")

    def test_关掉封面开关就不去取图(self):
        """设置里关掉封面只影响界面的话，扫描期照样联网取图——用户关不掉这个行为。"""
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": tmp}):
            client = CoverClient(medias=[media("BV1"), media("BV2")])
            stats = scan.scan_favlist(self.conn, client, "1234", verify_budget=10, covers=False)
            self.assertEqual(client.fetched, [])
            self.assertEqual(list(config.covers_dir().glob("*.jpg")), [])
            self.assertEqual(stats["counts"]["present"], 2, "状态判定与封面无关")

    def test_垃圾字节不写进封面目录(self):
        """取回来的是错误页/半个响应时，别把它当成封面永久存下（那个目录按数据对待，不能随手清）。"""
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": tmp}):
            client = CoverClient(medias=[media("BV1")], payload="<html>访问受限</html>".encode() * 100)
            scan.scan_favlist(self.conn, client, "1234", verify_budget=10)
            self.assertEqual(client.fetched, ["http://x/y.jpg"])
            self.assertFalse((config.covers_dir() / "BV1.jpg").exists())

    def test_连续三轮读不到就自动停止守望(self):
        store.upsert_favlist(self.conn, "1234", "读不到的夹")
        store.set_selected(self.conn, "1234", True)

        class Bad(api.Client):
            """真实 _call 路径产出的 -404（唯一不可重试的业务码），不是手搓的 ApiError。"""

            def __init__(self):
                super().__init__(limiter=api.RateLimiter(0.0, 0.0))

            def _raw(self, url, params=None):
                return 200, rb'{"code": -404, "message": "\u54b1\u5565\u90fd\u6ca1\u6709"}', None

            def fav_medias(self, media_id):
                return self._call("https://api.bilibili.com/x/v3/fav/folder/created/list", {"up_mid": 1})

        for expect in (1, 2):
            with self.assertRaises(api.ApiError):
                scan.scan_favlist(self.conn, Bad(), "1234")
            row = self.conn.execute("SELECT selected, fail_count FROM favlist WHERE media_id='1234'").fetchone()
            self.assertEqual((row["selected"], row["fail_count"]), (1, expect))
        with self.assertRaises(api.ApiError):
            scan.scan_favlist(self.conn, Bad(), "1234")
        row = self.conn.execute("SELECT selected, fail_count FROM favlist WHERE media_id='1234'").fetchone()
        self.assertEqual((row["selected"], row["fail_count"]), (0, 3), "连续三轮读不到就该停掉守望")
        self.assertEqual(
            [r["title"] for r in store.just_disabled(self.conn, {"1234": {"error": "夹不存在"}})],
            ["读不到的夹"],
        )
        store.mark_scan_result(self.conn, "1234", True)  # 扫成功一次计数归零
        self.assertEqual(store.just_disabled(self.conn, {"1234": {"error": "夹不存在"}}), [])

    def test_断网这类临时失败不计入停守望(self):
        """一次断网 / 风控 / token 过期不该把整张守望列表清空。"""
        store.upsert_favlist(self.conn, "1234", "网络抖动")
        store.set_selected(self.conn, "1234", True)

        class Flaky:
            def fav_medias(self, media_id):
                raise api.ApiError("网络错误：连接超时", retryable=True)

        for _ in range(store.FAIL_LIMIT + 2):
            with self.assertRaises(api.ApiError):
                scan.scan_favlist(self.conn, Flaky(), "1234")
        row = self.conn.execute("SELECT selected, fail_count FROM favlist WHERE media_id='1234'").fetchone()
        self.assertEqual((row["selected"], row["fail_count"]), (1, 0), "临时失败只记时间、不停守望")
        self.assertEqual(store.just_disabled(self.conn, {"1234": {"error": "x"}}), [])

    def test_连续风控不算读不到_不停守望(self):
        """风控现在 retryable=False（等下一轮），但它不是「夹没了」，不能停守望。"""
        store.upsert_favlist(self.conn, "1234", "被风控的夹")
        store.set_selected(self.conn, "1234", True)

        class Risk:
            def fav_medias(self, media_id):
                raise api.ApiError("被风控，稍后再试", code=412, retryable=False)

        for _ in range(store.FAIL_LIMIT + 1):
            with self.assertRaises(api.ApiError):
                scan.scan_favlist(self.conn, Risk(), "1234")
        row = self.conn.execute(
            "SELECT selected, fail_count FROM favlist WHERE media_id='1234'"
        ).fetchone()
        self.assertEqual((row["selected"], row["fail_count"]), (1, 0), "风控是临时的，不停守望")

    def test_勾回守望时失败计数清零(self):
        store.upsert_favlist(self.conn, "1234", "读不到的夹")
        store.set_selected(self.conn, "1234", True)
        for _ in range(store.FAIL_LIMIT):
            store.mark_scan_result(self.conn, "1234", False, permanent=True)
        row = self.conn.execute("SELECT * FROM favlist WHERE media_id='1234'").fetchone()
        self.assertEqual((row["selected"], row["fail_count"]), (0, store.FAIL_LIMIT))
        store.set_selected(self.conn, "1234", True)
        row = self.conn.execute("SELECT * FROM favlist WHERE media_id='1234'").fetchone()
        self.assertEqual((row["selected"], row["fail_count"]), (1, 0), "勾回守望要清零")
        store.mark_scan_result(self.conn, "1234", False, permanent=True)
        row = self.conn.execute("SELECT * FROM favlist WHERE media_id='1234'").fetchone()
        self.assertEqual(row["selected"], 1, "勾回后一次失败不能又给停掉")

    def test_没核实的那一轮不抹掉已有核实码(self):
        store.set_state(self.conn, "1234", "BV1", "removed", avail_code=0, checked=True)
        store.set_state(self.conn, "1234", "BV1", "removed", avail_code=None, checked=False)
        row = self.conn.execute(
            "SELECT * FROM favlist_video WHERE media_id='1234' AND bvid='BV1'"
        ).fetchone()
        self.assertEqual(row["avail_code"], 0, "预算耗尽那轮传 None，不能把上次的核实码抹掉")


class TestScanBudgetAndRisk(unittest.TestCase):
    def setUp(self):
        self.conn = make_db()
        self.addCleanup(self.conn.close)

    def test_核实预算整轮共享_不是每个夹一份(self):
        """7 个夹各 60 条 = 420 次核实，风控风险与耗时都翻 7 倍。预算按整轮算。"""
        for mid in ("1234", "5678"):
            store.upsert_favlist(self.conn, mid, f"夹{mid}")
            scan.scan_favlist(
                self.conn, FakeClient(medias=[media("BV1"), media("BV2")]), mid, verify_budget=10
            )
        client = FakeClient(medias=[media("BV1")], views={"BV2": 62002})
        out = scan.scan_all(self.conn, client, media_ids=["1234", "5678"], verify_budget=1)
        self.assertEqual(len(out), 2)
        self.assertEqual(client.view_calls, ["BV2"], "整轮只允许一次核实；第二个夹拿不到预算")

    def test_同夹及跨夹的持续失败都不会饿死后面的条目(self):
        for mid in ("1", "2"):
            store.upsert_favlist(self.conn, mid, mid)
            store.set_selected(self.conn, mid, True)
            client = FakeClient(medias=[media(f"BV{mid}A"), media(f"BV{mid}B")])
            scan.scan_favlist(self.conn, client, mid)
        client = FakeClient(views={f"BV{mid}{suffix}": -500 for mid in "12" for suffix in "AB"})
        with mock.patch.object(store, "now", return_value="2026-01-01T00:00:00+08:00"):
            for i in range(8):
                scan.scan_all(self.conn, client, verify_budget=1)
                self.assertEqual(len(client.view_calls), i + 1)
        self.assertEqual(client.view_calls, ["BV1A", "BV2A", "BV1B", "BV2B"] * 2)

    def test_核实被风控时同夹剩余条目待核实且不再取封面(self):
        store.upsert_favlist(self.conn, "1", "甲")
        client = FakeClient(medias=[media("BV1"), media("BV2"), media("BV3")])
        scan.scan_favlist(self.conn, client, "1")
        self.conn.execute("UPDATE favlist SET last_ok_at='之前成功'")
        client = CoverClient(medias=[media("BV1")])
        client.view = mock.Mock(side_effect=api.ApiError("风控", code=412, retryable=False))
        result = scan.scan_all(self.conn, client, media_ids=["1"], verify_budget=10)["1"]
        self.assertEqual(result["aborted"], "risk")
        self.assertIn("风控", result["error"])
        self.assertEqual(result["counts"]["missing"], 2)
        self.assertEqual(client.view.call_count, 1)
        self.assertEqual(client.fetched, [])
        self.assertEqual(store.recent_events(self.conn), [])
        self.assertEqual(self.conn.execute("SELECT last_ok_at FROM favlist").fetchone()[0], "之前成功")
        self.assertEqual(self.conn.execute("SELECT ok FROM scan ORDER BY id DESC").fetchone()[0], 0)

    def test_名单风控也要标出整轮中止(self):
        store.upsert_favlist(self.conn, "1", "甲")
        client = FakeClient()
        client.fav_ids = mock.Mock(side_effect=api.ApiError("风控", code=429))
        result = scan.scan_all(self.conn, client, media_ids=["1"])["1"]
        self.assertEqual(result["aborted"], "risk")
        self.assertIn("风控", result["error"])

    def test_核实被风控时整轮立刻停(self):
        """5 条 view 持续 412 会白等 120s；风控一出现就该把这轮交给下轮调度。"""
        for mid in ("1234", "5678"):
            store.upsert_favlist(self.conn, mid, f"夹{mid}")
            scan.scan_favlist(self.conn, FakeClient(medias=[media("BV1"), media("BV2")]), mid, verify_budget=10)

        class RiskView(FakeClient):
            def view(self, bvid=None, aid=None):
                self.view_calls.append(bvid)
                raise api.ApiError("被风控", code=412, retryable=False)

        client = RiskView(medias=[media("BV1")])
        out = scan.scan_all(self.conn, client, media_ids=["1234", "5678"], verify_budget=10)
        self.assertEqual(client.view_calls, ["BV2"], "只打一次核实，不逐条白等")
        self.assertEqual(list(out), ["1234"], "整轮中止，第二个夹留给下一轮")
        self.assertEqual(out["1234"].get("aborted"), "risk")


class TestExport(unittest.TestCase):
    def test_视频消失及经过待核实后保留原收藏时间(self):
        conn = make_db()
        self.addCleanup(conn.close)
        store.upsert_favlist(conn, "1234", "夹")
        scan.scan_favlist(conn, FakeClient(medias=[media("BV1"), media("BV2")]), "1234")
        client = FakeClient(views={"BV1": 0})
        scan.scan_favlist(conn, client, "1234", verify_budget=1)
        scan.scan_favlist(conn, client, "1234", verify_budget=1)
        root = temp_dir("favsentinel-export-")
        (root / "夹").mkdir()
        target = scan.export_snapshot(conn, "1234", str(root))
        failures = json.loads((target / "failures.json").read_text(encoding="utf-8"))["failures"]
        self.assertEqual({v["state"] for v in failures}, {"removed", "unavailable"})
        self.assertEqual([v["first_known"] for v in failures], [1700000000] * 2)
        self.assertTrue(all(v["removed_at"] and not v["in_favlist"] for v in failures))
        self.assertEqual([v["bvid"] for v in failures if v["archived_at"]], ["BV1"])
        manifest = json.loads((target / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["counts"]["total"], len(manifest["videos"]))
        self.assertEqual(manifest["counts"]["total"], 2)
        self.assertEqual(store.counts(conn, "1234")["total"], 1)

    def test_快照原子替换失败保留旧文件(self):
        conn = make_db()
        self.addCleanup(conn.close)
        store.upsert_favlist(conn, "1234", "夹")
        root = temp_dir("favsentinel-export-")
        (root / "夹").mkdir()
        target = scan.export_snapshot(conn, "1234", str(root))
        previous = (target / "manifest.json").read_bytes()
        scan.scan_favlist(conn, FakeClient(medias=[media("BV1")]), "1234")
        with mock.patch("favsentinel.fileutil.os.replace", side_effect=OSError("写入中断")):
            with self.assertRaises(OSError):
                scan.export_snapshot(conn, "1234", str(root))
        self.assertEqual((target / "manifest.json").read_bytes(), previous)
        self.assertFalse(list(target.glob(".tmp-*")))

    @unittest.skipUnless(can_create_symlinks(), "需要符号链接权限")
    def test_快照与封面目录不沿软链接写出(self):
        conn = make_db()
        self.addCleanup(conn.close)
        for mid, name in (("1", ".favsentinel"), ("2", ".favsentinel/covers")):
            store.upsert_favlist(conn, mid, mid)
            scan.scan_favlist(conn, FakeClient(medias=[media("BV1", attr=1)]), mid)
            root = temp_dir("favsentinel-export-")
            outside = temp_dir("favsentinel-external-")
            link = root / mid / name
            link.parent.mkdir(parents=True)
            link.symlink_to(outside, target_is_directory=True)
            with mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": str(root)}):
                config.covers_dir().mkdir(parents=True)
                (config.covers_dir() / "BV1.jpg").write_bytes(VALID_JPEG)
                # 模拟目录归属检查完成后，快照目录被换成了链接。
                with mock.patch.object(scan.backup, "resolve_own_dir", return_value=root / mid), \
                        self.assertRaises(OSError):
                    scan.export_snapshot(conn, mid, str(root))
            self.assertEqual(list(outside.iterdir()), [])

    def test_export_snapshot(self):
        conn = make_db()
        self.addCleanup(conn.close)
        store.upsert_favlist(conn, "1234", "测试夹")
        scan.scan_favlist(conn, FakeClient(medias=[media("BV1"), media("BV2", title="已失效视频")]), "1234", verify_budget=10)
        root = temp_dir("favsentinel-export-")
        (root / "测试夹").mkdir()  # 目录由 yt-dlp 下载时建，快照只往里写
        target = scan.export_snapshot(conn, "1234", str(root))
        self.assertTrue((target / "manifest.json").exists())
        self.assertTrue((target / "failures.json").exists())
        data = json.loads((target / "failures.json").read_text(encoding="utf-8"))
        self.assertEqual([f["bvid"] for f in data["failures"]], ["BV2"])
        self.assertIn("cover_url", data["failures"][0], "失效清单要带封面地址留证")
        # 快照落在 yt-dlp 的下载目录里，不再另开 标题_media_id 目录
        self.assertEqual(target.name, ".favsentinel")
        self.assertEqual(target.parent.name, "测试夹")

    def test_失效封面抄进快照(self):
        conn = make_db()
        self.addCleanup(conn.close)
        store.upsert_favlist(conn, "1234", "测试夹")
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": tmp}):
            scan.scan_favlist(conn, FakeClient(medias=[media("BV1", title="已失效视频", attr=1)]), "1234", verify_budget=10)
            covers = config.covers_dir()
            covers.mkdir(parents=True, exist_ok=True)
            (covers / "BV1.jpg").write_bytes(b"jpg")
            root = temp_dir("favsentinel-export-")
            (root / "测试夹").mkdir()
            target = scan.export_snapshot(conn, "1234", str(root))
            self.assertEqual((target / "covers" / "BV1.jpg").read_bytes(), b"jpg")

    def test_export_shares_download_dir_when_titles_collide(self):
        conn = make_db()
        self.addCleanup(conn.close)
        store.upsert_favlist(conn, "1", "同名夹")
        store.upsert_favlist(conn, "2", "同名夹")
        store.upsert_favlist(conn, "3", "独苗夹")
        root = temp_dir("favsentinel-export-")
        for name in ("同名夹 [1]", "同名夹 [2]", "独苗夹"):
            (root / name).mkdir()
        names = {mid: scan.export_snapshot(conn, mid, str(root)).parent.name for mid in ("1", "2", "3")}
        self.assertEqual(names, {"1": "同名夹 [1]", "2": "同名夹 [2]", "3": "独苗夹"})

    def test_没下载过的夹不建目录(self):
        conn = make_db()
        self.addCleanup(conn.close)
        store.upsert_favlist(conn, "1234", "没下过")
        root = temp_dir("favsentinel-export-")
        self.assertIsNone(scan.export_snapshot(conn, "1234", str(root)))
        self.assertEqual(list(root.iterdir()), [], "没真下过视频就不该出现收藏夹目录")


class FakeImageResponse:
    def __init__(self, body, ctype="image/jpeg", status=200):
        self.body = body
        self.status = status
        self.headers = {"Content-Type": ctype}

    def read(self, n=-1):
        return self.body if n is None or n < 0 else self.body[:n]

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class TestFetchImage(unittest.TestCase):
    def _get(self, resp, **patch):
        limiter = mock.Mock()
        with mock.patch.object(api.urllib.request, "urlopen", return_value=resp), \
                mock.patch.object(api, "MAX_IMAGE_BYTES", patch.get("max_bytes", api.MAX_IMAGE_BYTES)):
            data = api.Client(limiter=limiter).fetch_image("http://x/y.jpg")
        return data, limiter

    def test_图片正常取回且走节流(self):
        data, limiter = self._get(FakeImageResponse(VALID_JPEG))
        self.assertEqual(data, VALID_JPEG)
        self.assertEqual(limiter.wait.call_count, 1, "取封面也要走节流器")

    def test_封面地址升级为https且不吃接口风控惩罚(self):
        limiter = mock.Mock()
        seen = []

        def fake_urlopen(req, timeout, **_kw):
            seen.append(req.full_url)
            return FakeImageResponse(VALID_JPEG)

        with mock.patch.object(api.urllib.request, "urlopen", side_effect=fake_urlopen):
            data = api.Client(limiter=limiter).fetch_image("http://x/y.jpg")
        self.assertEqual(data, VALID_JPEG)
        self.assertEqual(seen, ["https://x/y.jpg"], "封面 CDN 也尽量走 https")
        self.assertEqual(limiter.wait.call_args.kwargs, {"respect_penalty": False})

    def test_非图片内容不存(self):
        data, _ = self._get(FakeImageResponse(b"<html>", ctype="text/html; charset=utf-8"))
        self.assertIsNone(data)

    def test_超过大小上限不存(self):
        data, _ = self._get(FakeImageResponse(b"x" * 11), max_bytes=10)
        self.assertIsNone(data)

    def test_空地址直接返回None(self):
        self.assertIsNone(api.Client(limiter=mock.Mock()).fetch_image(""))


class TestApiHelpers(unittest.TestCase):
    def test_parse_cookies(self):
        class H:
            def get_all(self, _):
                return ["SESSDATA=abc; Path=/; HttpOnly", "bili_jct=def; Path=/", "garbage"]

        self.assertEqual(api.parse_cookies(H()), {"SESSDATA": "abc", "bili_jct": "def"})

    def test_budget(self):
        b = api.Budget(2)
        self.assertTrue(b.spend())
        self.assertTrue(b.spend())
        self.assertFalse(b.spend())
        self.assertEqual(b.left, 0)


if __name__ == "__main__":
    unittest.main()
