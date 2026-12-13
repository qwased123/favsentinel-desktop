"""状态库的离线测试 —— 事件已读口径、`missing` 不落事件、schema 版本。

跑法： cd /path/to/favsentinel && PYTHONPATH=src python3 -m unittest discover -s tests -v
"""

from __future__ import annotations

import stat
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from favsentinel import store
from support import temp_dir


def make_db():
    conn = store.connect(temp_dir("favsentinel-store-test-") / "state.db")
    store.init_db(conn)
    store.upsert_favlist(conn, "1", "夹")
    return conn


class AckEventsTests(unittest.TestCase):
    def setUp(self):
        self.conn = make_db()
        self.addCleanup(self.conn.close)
        for bv in ("BV1", "BV2"):
            store.upsert_video(self.conn, bv, {"title": bv})
            store.set_state(self.conn, "1", bv, "present")
            store.set_state(self.conn, "1", bv, "unavailable")

    def test_只ack指定的那批_剩下的下一轮还要提醒(self):
        events = store.recent_events(self.conn, unseen_only=True)
        self.assertEqual(len(events), 2)
        self.assertEqual(store.ack_events(self.conn, [events[0]["id"]]), 1)
        self.assertEqual(store.count_unseen(self.conn), 1)
        self.assertEqual([e["bvid"] for e in store.recent_events(self.conn, unseen_only=True)],
                         [events[1]["bvid"]])

    def test_不给ids时全量ack(self):
        self.assertEqual(store.ack_events(self.conn), 2)
        self.assertEqual(store.count_unseen(self.conn), 0)

    def test_按目标状态筛选_不让_present_挤掉失效通知(self):
        store.upsert_video(self.conn, "BV3", {"title": "恢复"})
        store.set_state(self.conn, "1", "BV3", "present")
        store.set_state(self.conn, "1", "BV3", "unavailable")
        store.set_state(self.conn, "1", "BV3", "present")
        events = store.recent_events(
            self.conn, unseen_only=True, states=("unavailable", "removed")
        )
        self.assertEqual({e["to_state"] for e in events}, {"unavailable"})
        self.assertEqual(len(events), 3, "BV1/BV2 失效 + BV3 恢复前那次失效")

    def test_空ids什么都不做(self):
        self.assertEqual(store.ack_events(self.conn, []), 0)
        self.assertEqual(store.count_unseen(self.conn), 2)

    def test_count_unseen可按目标状态过滤_恢复事件不算未读变化(self):
        store.ack_events(self.conn)
        store.upsert_video(self.conn, "BV3", {"title": "恢复"})
        store.set_state(self.conn, "1", "BV3", "present")
        store.set_state(self.conn, "1", "BV3", "unavailable")
        store.ack_events(self.conn)
        store.set_state(self.conn, "1", "BV3", "present")
        self.assertEqual(store.count_unseen(self.conn), 1, "恢复事件本身仍是未读变化")
        self.assertEqual(
            store.count_unseen(self.conn, states=("unavailable", "removed")), 0,
            "定时通知只该数会通知的失效变化，present 恢复事件不能永久顶账",
        )


class SchemaTests(unittest.TestCase):
    def test_建表就带backup_enabled_与迁移定义一致(self):
        conn = make_db()
        self.addCleanup(conn.close)
        columns = {row["name"] for row in conn.execute("PRAGMA table_info(favlist)")}
        self.assertIn("backup_enabled", columns)
        self.assertFalse(conn.execute("SELECT backup_enabled FROM favlist WHERE media_id='1'").fetchone()[0])


class BusyTimeoutTests(unittest.TestCase):
    def test_连接统一等锁8秒(self):
        """CLI/定时任务以前不等锁：扫描持写锁时立刻 database is locked。"""
        conn = store.connect(temp_dir("favsentinel-store-test-") / "state.db")
        self.addCleanup(conn.close)
        self.assertEqual(conn.execute("PRAGMA busy_timeout").fetchone()[0], 8000)


class MissingRuleTests(unittest.TestCase):
    def test_转入missing不落事件_从missing回到present也不落(self):
        conn = make_db()
        self.addCleanup(conn.close)
        store.upsert_video(conn, "BV1", {"title": "x"})
        store.set_state(conn, "1", "BV1", "present")
        store.set_state(conn, "1", "BV1", "missing")
        self.assertEqual(store.count_unseen(conn), 0)
        store.set_state(conn, "1", "BV1", "present")
        self.assertEqual(store.count_unseen(conn), 0)
        # 从 missing 核实出确定结果照常落事件（那一轮确实知道了什么）
        store.set_state(conn, "1", "BV1", "missing")
        store.set_state(conn, "1", "BV1", "unavailable")
        self.assertEqual(store.count_unseen(conn), 1)


class FileModeTests(unittest.TestCase):
    @unittest.skipIf(sys.platform == "win32", "POSIX 文件权限位仅适用于非 Windows")
    def test_新库文件权限0600(self):
        path = temp_dir("favsentinel-store-test-") / "state.db"
        conn = store.connect(path)
        self.addCleanup(conn.close)
        store.init_db(conn)
        self.assertEqual(
            stat.S_IMODE(path.stat().st_mode), 0o600, "库里有收藏夹标题与备份路径，同机别人不该读"
        )


class AvailCheckedAtTests(unittest.TestCase):
    def test_核实失效时保留收藏时间清除过期的列表标记(self):
        conn = make_db()
        self.addCleanup(conn.close)
        store.set_state(conn, "1", "BV1", "present", seq=2, fav_time=123, attr=0)
        store.set_state(conn, "1", "BV1", "unavailable", avail_code=62002, checked=True)
        row = conn.execute("SELECT fav_time, attr, avail_code FROM favlist_video").fetchone()
        self.assertEqual(tuple(row), (123, None, 62002))
        store.set_state(conn, "1", "BV1", "present", seq=1, fav_time=456, attr=0)
        row = conn.execute("SELECT fav_time, attr, avail_code FROM favlist_video").fetchone()
        self.assertEqual(tuple(row), (456, 0, 62002))

    def test_状态迁移不抹掉核实时间(self):
        conn = make_db()
        self.addCleanup(conn.close)
        store.upsert_video(conn, "BV1", {"title": "x"})
        store.set_state(conn, "1", "BV1", "unavailable", avail_code=62002, checked=True)
        before = conn.execute(
            "SELECT avail_checked_at FROM favlist_video WHERE bvid='BV1'"
        ).fetchone()[0]
        self.assertIsNotNone(before)
        store.set_state(conn, "1", "BV1", "present")  # 回迁没带核实结果
        after = conn.execute(
            "SELECT avail_checked_at FROM favlist_video WHERE bvid='BV1'"
        ).fetchone()[0]
        self.assertEqual(after, before, "状态迁移没核实时应保持上次的核实时间")


class SchemaVersionTests(unittest.TestCase):
    def test_版本二迁移区分夹内失效和突然消失_归档可恢复(self):
        conn = store.connect(":memory:")
        self.addCleanup(conn.close)
        conn.executescript("""
            CREATE TABLE favlist_video (
                media_id TEXT, bvid TEXT, seq INTEGER, fav_time INTEGER, attr INTEGER,
                state TEXT, state_changed_at TEXT, avail_code INTEGER, avail_checked_at TEXT,
                PRIMARY KEY (media_id,bvid)
            );
            INSERT INTO favlist_video VALUES
                ('1', 'listed', 0, 10, 9, 'unavailable', 'gone', -404, 'old check'),
                ('1', 'title', 1, 11, NULL, 'unavailable', 'gone', NULL, NULL),
                ('1', 'sudden', 2, 12, NULL, 'unavailable', 'gone', 62002, 'checked'),
                ('1', 'removed', 3, 13, NULL, 'removed', 'out', 0, 'checked'),
                ('1', 'unknown', 4, 14, NULL, 'missing', 'out', NULL, NULL),
                ('1', 'normal', 5, 15, 0, 'present', 'in', 62002, 'old check');
            PRAGMA user_version=2;
        """)
        store.init_db(conn)
        rows = {r["bvid"]: r for r in store.videos_of(conn, "1")}
        self.assertEqual({key for key, r in rows.items() if r["in_favlist"]}, {"normal", "listed", "title"})
        self.assertEqual({key for key, r in rows.items() if r["archived_at"]}, {"removed"})
        self.assertEqual(rows["removed"]["removed_at"], "out")
        self.assertEqual(rows["sudden"]["unavailable_at"], "gone")
        self.assertEqual(rows["sudden"]["fav_time"], 12)
        states, listed = store.scan_states(conn, "1")
        self.assertEqual(states, {bv: r["state"] for bv, r in rows.items()})
        self.assertEqual(listed, {"normal", "listed", "title"})
        store.set_archived(conn, "1", "removed", False)
        store.init_db(conn)
        for bv in ("sudden", "listed", "title"):
            store.set_state(conn, "1", bv, "unavailable", in_favlist=False)
        self.assertEqual({r["bvid"] for r in store.videos_of(conn, "1", archived=True)}, {"listed", "title"})
        self.assertEqual(store.recent_events(conn), [])

    def test_从版本一升级保留旧盘点记录和首次见到时间(self):
        conn = store.connect(":memory:")
        self.addCleanup(conn.close)
        conn.executescript("""
            CREATE TABLE backup_file (
                scope TEXT, bvid TEXT, path TEXT, media_id TEXT, source TEXT,
                kind TEXT, size_bytes INTEGER, first_seen_at TEXT, last_seen_at TEXT,
                PRIMARY KEY (scope, bvid, path)
            );
            INSERT INTO backup_file VALUES ('/old', 'BV1', '/old/a', '1', 'own', 'merged', 10, 'first', 'last');
            INSERT INTO backup_file VALUES ('/old', 'BV2', '/old/b', '1', 'own', 'archive', NULL, 'first', 'last');
            PRAGMA user_version=1;
        """)
        store.init_db(conn)
        store.init_db(conn)
        self.assertEqual(store.file_bvids_of(conn, "1"), {"BV1"})
        self.assertEqual(store.backed_up_bvids(conn, "1"), {"BV1", "BV2"})
        self.assertEqual([r["first_seen_at"] for r in store.backup_files_of(conn, "1")], ["first", "first"])
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM managed_dir").fetchone()[0], 0)

    def test_init_db_记下版本号_再开连接不重复迁移(self):
        conn = make_db()
        self.addCleanup(conn.close)
        self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], store.SCHEMA_VERSION)
        conn.execute("UPDATE favlist SET cover_url='留着自己写的'")
        conn.commit()
        store.init_db(conn)  # 版本已是最新：不该再跑封面回填
        self.assertEqual(
            conn.execute("SELECT cover_url FROM favlist WHERE media_id='1'").fetchone()[0],
            "留着自己写的",
        )


class ArchiveTests(unittest.TestCase):
    def setUp(self):
        self.conn = store.connect(":memory:")
        self.addCleanup(self.conn.close)
        store.init_db(self.conn)
        for mid in ("1", "2"):
            store.upsert_favlist(self.conn, mid, mid)
            store.set_state(self.conn, mid, "BV1", "present", fav_time=10)

    def test_夹内失效后移出归档_复扫不重复写_重新收藏恢复(self):
        conn = self.conn
        with patch.object(store, "now", return_value="失效时"):
            store.set_state(conn, "1", "BV1", "unavailable", attr=9, in_favlist=True)
        with patch.object(store, "now", return_value="移出时"):
            store.set_state(conn, "1", "BV1", "unavailable", in_favlist=False)
        row, = store.videos_of(conn, None, archived=True, with_downloads=True)
        self.assertEqual(row["media_id"], "1")
        self.assertEqual(row["archived_at"], "移出时")
        self.assertEqual(row["unavailable_at"], "失效时")
        self.assertEqual(row["removed_at"], "移出时")
        self.assertEqual(row["fav_time"], 10)
        self.assertFalse(row["in_favlist"])
        self.assertEqual(store.counts(conn, "1")["unavailable"], 0)
        self.assertEqual(store.counts(conn, "1", include_archived=True)["unavailable"], 1)
        self.assertEqual(store.counts_by_favlist(conn, ["1", "2"])["2"]["total"], 1)
        before = conn.total_changes
        store.set_state(conn, "1", "BV1", "unavailable", in_favlist=False)
        self.assertEqual(conn.total_changes, before)
        store.set_state(conn, "1", "BV1", "unavailable", in_favlist=True)
        row, = store.videos_of(conn, "1", archived=False)
        self.assertTrue(row["in_favlist"])
        self.assertEqual(row["removed_at"], "移出时")
        self.assertEqual([r["to_state"] for r in store.recent_events(conn)], ["unavailable"])

    def test_突然消失仍显示_手动归档或恢复后复扫不覆盖(self):
        conn = self.conn
        store.set_state(conn, "1", "BV1", "unavailable", checked=True, avail_code=62002)
        store.set_state(conn, "1", "BV1", "unavailable", in_favlist=False)
        self.assertEqual(len(store.videos_of(conn, "1", archived=False)), 1)
        self.assertTrue(store.set_archived(conn, "1", "BV1", True))
        self.assertFalse(store.set_archived(conn, "1", "BV1", True))
        self.assertTrue(store.set_archived(conn, "1", "BV1", False))
        store.set_state(conn, "1", "BV1", "unavailable", in_favlist=False)
        self.assertEqual(len(store.videos_of(conn, "1", archived=False)), 1)
        store.set_state(conn, "2", "BV1", "removed", checked=True, avail_code=0)
        self.assertTrue(store.set_archived(conn, "2", "BV1", False))
        store.set_state(conn, "2", "BV1", "removed", checked=True, avail_code=0)
        self.assertEqual(len(store.videos_of(conn, None, archived=False)), 2)
        self.assertEqual(len(store.recent_events(conn)), 2)

    def test_手动归档不碰共享目录账本_复扫保持直到移出再加入(self):
        conn = self.conn
        sources = {mid: [{"path": "/shared", "source": "external"}] for mid in ("1", "2")}
        store.replace_backup_files(conn, "/shared", [{
            "media_id": "1", "bvid": "BV1", "kind": "merged", "source": "external", "path": "/shared/v",
        }])
        store.set_archived(conn, "1", "BV1", True)
        store.set_state(conn, "1", "BV1", "present", seq=8, in_favlist=True)
        current = store.coverage_by_favlist(conn, sources, include_archived=False)
        self.assertEqual(current["1"], {})
        self.assertTrue(current["2"]["BV1"]["complete"])
        self.assertTrue(store.coverage_by_favlist(conn, sources)["1"]["BV1"]["complete"])
        store.set_state(conn, "1", "BV1", "removed", in_favlist=False)
        store.set_state(conn, "1", "BV1", "present", in_favlist=True)
        self.assertEqual(len(store.videos_of(conn, "1", archived=False)), 1)


class BackupLedgerTests(unittest.TestCase):
    def setUp(self):
        self.conn = make_db()
        self.addCleanup(self.conn.close)

    def _record(self, bvid, path, media_id, kind="merged"):
        return {
            "scope": "/备份/老目录", "bvid": bvid, "path": path, "media_id": media_id,
            "source": "external", "kind": kind, "size_bytes": 1,
        }

    def test_重扫会删掉别人名下但文件已不在的行(self):
        scope = "/备份/老目录"
        store.replace_backup_files(self.conn, scope, [self._record("BV1", "/备份/老目录/1 [BV1].mp4", "1")], media_id="1")
        # 另一个夹来重扫：文件已经没了。行登记在 1 名下，但也必须清掉
        store.replace_backup_files(self.conn, scope, [], media_id="2")
        rows = list(self.conn.execute("SELECT * FROM backup_file WHERE scope=?", (scope,)))
        self.assertEqual(rows, [], "目录是真相：谁重扫发现文件没了都要清")

    def test_任何夹的own_dir都不当孤儿清掉(self):
        scope = "/备份/我的夹"
        store.replace_backup_files(
            self.conn, scope,
            [self._record("BV1", "/备份/我的夹/1 [BV1].mp4", "1")],
            media_id="1",
        )
        store.clear_backup_files(self.conn, "2", own_paths=[scope])
        rows = list(self.conn.execute("SELECT * FROM backup_file WHERE scope=?", (scope,)))
        self.assertEqual(len(rows), 1, "别人正拿它当自有目录，不能按残留清掉")

    def test_核实码与核实时间同进同退(self):
        store.set_state(self.conn, "1", "BV1", "removed", avail_code=0, checked=True)
        store.set_state(self.conn, "1", "BV1", "removed", avail_code=None, checked=True)
        row = self.conn.execute("SELECT * FROM favlist_video WHERE bvid='BV1'").fetchone()
        self.assertIsNone(row["avail_code"], "核实过但没问出来，码就该是空")
        self.assertIsNotNone(row["avail_checked_at"])

    @unittest.skipIf(sys.platform == "win32", "POSIX 文件权限位仅适用于非 Windows")
    def test_连接时把残留的wal权限也收紧(self):
        path = temp_dir("favsentinel-wal-") / "state.db"
        conn = store.connect(path)
        store.init_db(conn)
        conn.execute("INSERT INTO favlist(media_id, title) VALUES('1','x')")
        conn.commit()
        wal = Path(f"{path}-wal")
        self.assertTrue(wal.exists(), "写事务后应存在 WAL")
        wal.chmod(0o644)
        # 旧版本崩过留下的 0644 WAL：下一次连接要一并收紧（WAL 里就是明文标题）
        store.connect(path).close()
        self.assertEqual(stat.S_IMODE(wal.stat().st_mode), 0o600)
        conn.close()


class BatchCommitTests(unittest.TestCase):
    def test_状态未变化且commit为False时不提前提交(self):
        path = temp_dir("favsentinel-batch-") / "state.db"
        conn = store.connect(path)
        self.addCleanup(conn.close)
        store.init_db(conn)
        store.upsert_favlist(conn, "1", "夹")
        store.upsert_video(conn, "BV1", {"title": "v"})
        store.set_state(conn, "1", "BV1", "present", seq=1)

        reader = store.connect(path)
        self.addCleanup(reader.close)
        store.set_state(conn, "1", "BV1", "present", seq=2, commit=False)
        self.assertTrue(conn.in_transaction)
        row_before = reader.execute(
            "SELECT seq FROM favlist_video WHERE media_id='1' AND bvid='BV1'"
        ).fetchone()
        self.assertEqual(row_before["seq"], 1, "commit=False 时常规复扫不能每条各自提交")
        conn.commit()
        row_after = reader.execute(
            "SELECT seq FROM favlist_video WHERE media_id='1' AND bvid='BV1'"
        ).fetchone()
        self.assertEqual(row_after["seq"], 2)


if __name__ == "__main__":
    unittest.main()
