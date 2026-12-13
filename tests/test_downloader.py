"""下载层的离线测试 —— 用假 yt-dlp 脚本跑完整流程，不联网、不真下载。

跑法： cd /path/to/favsentinel && PYTHONPATH=src python3 -m unittest discover -s tests -v
"""

from __future__ import annotations

import os
import stat
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from favsentinel import backup, config, downloader, platform_ops, scan, store
from support import can_create_symlinks, make_py_stub, temp_dir

FAKE = r'''#!/usr/bin/env python3
"""假 yt-dlp：认 --download-archive / -o / --cookies，打印进度，造一个文件出来。"""
import os, sys

args = sys.argv[1:]
archive = None
outtmpl = None
cookies = None
url = None
i = 0
while i < len(args):
    a = args[i]
    if a == "--download-archive":
        i += 1; archive = args[i]
    elif a == "-o":
        i += 1; outtmpl = args[i]
    elif a == "--cookies":
        i += 1; cookies = args[i]
    elif a.startswith("http"):
        url = a
    i += 1

if cookies is None or not os.path.exists(cookies):
    print("ERROR: cookie 文件不见了")
    sys.exit(1)
mode = os.stat(cookies).st_mode & 0o777
print(f"[debug] cookie 权限 {oct(mode)}")   # 给测试断言用

bvid = url.rstrip("/").rsplit("/", 1)[-1]
if bvid.startswith("FAIL"):
    print(f"[download] Destination: {bvid}.f30077.mp4")
    print(f"[download]  10.0% of 1.00MiB")
    print("ERROR: 该视频不可用（假造的失败）")
    sys.exit(1)

print(f"[download] Destination: {bvid}.f30077.mp4")
for pct in (25.0, 75.0, 100.0):
    print(f"[download] {pct:5.1f}% of 1.00MiB at 1.00MiB/s ETA 00:01")
print("[Merger] Merging formats into a file")
path = (
    outtmpl.replace("%(title).200B", "假视频")
    .replace("%(title).100B", "假视频")
    .replace("%(id)s", bvid)
    .replace("%(ext)s", "mp4")
)
os.makedirs(os.path.dirname(path), exist_ok=True)
with open(path, "wb") as fh:
    fh.write(b"x" * 4096)
if archive:
    with open(archive, "a", encoding="utf-8") as fh:
        fh.write(f"bilibili {bvid}\n")
sys.exit(0)
'''


def tmpdir() -> Path:
    return temp_dir("favsentinel-dl-test-")


class Base(unittest.TestCase):
    def setUp(self):
        self.home = tmpdir()
        os.environ["XDG_CONFIG_HOME"] = str(self.home / "config")
        self.root = tmpdir() / "备份"
        self.root.mkdir(parents=True)
        self.cfg = dict(config.DEFAULT_CONFIG)
        self.cfg["backup_root"] = str(self.root)
        self.fake = make_py_stub(self.home, "fake-ytdlp", FAKE)
        self.cfg["ytdlp_path"] = str(self.fake)

        self.conn = store.connect(tmpdir() / "state.db")
        store.init_db(self.conn)
        store.upsert_favlist(self.conn, "1000000001", "音乐收藏夹", media_count=2)
        self.row = self.conn.execute("SELECT * FROM favlist WHERE media_id='1000000001'").fetchone()
        store.set_backup_enabled(self.conn, self.row["media_id"], True)
        config.save_credentials({"cookies": {"SESSDATA": "假值", "bili_jct": "假值"}, "mid": "1234567890"})

    def tearDown(self):
        self.conn.close()

    def add_video(self, bvid, title="某视频", state="present"):
        store.upsert_video(self.conn, bvid, {"title": title, "up_name": "某UP"})
        store.set_state(self.conn, self.row["media_id"], bvid, state, seq=1, attr=0, suppress_event=True)


class TestCookies(unittest.TestCase):
    def test_netscape_格式与权限(self):
        d = tmpdir() / "c.txt"
        n = downloader.cookies_to_netscape({"SESSDATA": "abc", "bili_jct": "def"}, d)
        self.assertEqual(n, 2)
        text = d.read_text(encoding="utf-8")
        self.assertTrue(text.startswith("# Netscape HTTP Cookie File"))
        self.assertTrue(any(ln.startswith(".bilibili.com\t") for ln in text.splitlines()))
        line = [ln for ln in text.splitlines() if ln.endswith("\tSESSDATA\tabc")][0]
        self.assertEqual(line.split("\t")[:4], [".bilibili.com", "TRUE", "/", "TRUE"])
        if sys.platform != "win32":
            self.assertEqual(stat.S_IMODE(d.stat().st_mode), 0o600)

    def test_临时文件用完就删(self):
        with downloader.cookie_tempfile({"SESSDATA": "abc"}) as p:
            self.assertTrue(p.exists())
            held = p
        self.assertFalse(held.exists())

    def test_异常路径也会删(self):
        held = None
        try:
            with downloader.cookie_tempfile({"SESSDATA": "abc"}) as p:
                held = p
                raise RuntimeError("故意炸")
        except RuntimeError:
            pass
        self.assertIsNotNone(held)
        self.assertFalse(held.exists())


class TestCommand(Base):
    def test_基础命令包含关键参数(self):
        with downloader.cookie_tempfile({"SESSDATA": "x"}) as cf:
            cmd = downloader.build_base_cmd(self.cfg, cf)
        self.assertIn("--merge-output-format", cmd)
        self.assertIn("bv*+ba/b", cmd)
        self.assertIn("--no-overwrites", cmd)
        self.assertIn("--continue", cmd)

    def test_限速与额外参数(self):
        cfg = dict(self.cfg, rate_limit="5M", extra_ytdlp_args="--sleep-requests 1 --no-mtime")
        with downloader.cookie_tempfile({"SESSDATA": "x"}) as cf:
            cmd = downloader.build_base_cmd(cfg, cf)
        self.assertEqual(cmd[cmd.index("--limit-rate") + 1], "5M")
        self.assertIn("--sleep-requests", cmd)
        self.assertIn("--no-mtime", cmd)

    def test_额外参数引号没闭合给可读错误(self):
        with downloader.cookie_tempfile({"SESSDATA": "x"}) as cf:
            with self.assertRaises(downloader.DownloadError) as ctx:
                downloader.build_base_cmd(dict(self.cfg, extra_ytdlp_args="'没闭合"), cf)
        self.assertIn("参数解析失败", str(ctx.exception))

    def test_日志剔掉cookies路径但保留目录名里的cookie(self):
        logged = downloader._log_command([
            "yt-dlp", "--cookies", "/tmp/秘密/cookies.txt",
            "-o", "/mnt/cookie/%(title)s.%(ext)s",
        ])
        self.assertNotIn("秘密", logged)
        self.assertNotIn("cookies.txt", logged)
        self.assertIn("/mnt/cookie", logged, "目录名带 cookie 的输出模板不能被误删")

    def test_分片并发映射到_N(self):
        with downloader.cookie_tempfile({"SESSDATA": "x"}) as cf:
            cmd = downloader.build_base_cmd(dict(self.cfg, download_concurrency=4), cf)
        self.assertEqual(cmd[cmd.index("-N") + 1], "4")
        with downloader.cookie_tempfile({"SESSDATA": "x"}) as cf:
            cmd = downloader.build_base_cmd(dict(self.cfg, download_concurrency=1), cf)
        self.assertNotIn("-N", cmd)

    def test_ffmpeg_位置会带给_ytdlp(self):
        fake = str(self.home / "ffmpeg")
        with mock.patch.object(downloader.shutil, "which", return_value=fake):
            with downloader.cookie_tempfile({"SESSDATA": "x"}) as cf:
                cmd = downloader.build_base_cmd(self.cfg, cf)
        self.assertEqual(cmd[cmd.index("--ffmpeg-location") + 1], fake)

    def test_ytdlp路径支持波浪号(self):
        exe = self.home / "bin" / "yt-dlp"
        exe.parent.mkdir(parents=True, exist_ok=True)
        exe.write_text("#!/bin/sh\n", encoding="utf-8")
        exe.chmod(0o755)
        with mock.patch.dict(os.environ, {"HOME": str(self.home), "USERPROFILE": str(self.home)}):
            self.assertEqual(
                downloader.find_ytdlp(dict(self.cfg, ytdlp_path="~/bin/yt-dlp")), [str(exe)]
            )

    def test_ytdlp路径是目录也算不可用(self):
        with self.assertRaises(downloader.DownloadError):
            downloader.find_ytdlp(dict(self.cfg, ytdlp_path=str(self.home)))

    def test_找不到_ytdlp_时报错信息可读(self):
        cfg = dict(self.cfg, ytdlp_path="/没有/这个/文件")
        with self.assertRaises(downloader.DownloadError) as ctx:
            downloader.find_ytdlp(cfg)
        self.assertIn("不存在", str(ctx.exception))


class TestDownload(Base):
    def test_成功下载并写到账本(self):
        out = self.root / "音乐收藏夹"
        archive = out / ".yt-dlp-archive.txt"
        lines = []
        with downloader.cookie_tempfile({"SESSDATA": "x"}) as cf:
            ok, msg = downloader.download_video(
                self.cfg, "BV1JhHv6sE1D", out, archive, cf, on_line=lines.append
            )
        self.assertTrue(ok, msg)
        self.assertIn("下载完成", msg)
        self.assertEqual(archive.read_text(encoding="utf-8").strip(), "bilibili BV1JhHv6sE1D")
        self.assertEqual(list(out.glob("*[[]BV1JhHv6sE1D].mp4"))[0].stat().st_size, 4096)
        if sys.platform != "win32":
            self.assertTrue(any("cookie 权限 0o600" in ln for ln in lines), lines[:3])
        self.assertTrue(any("75.0%" in ln for ln in lines))

    def test_失败时拿到错误原因(self):
        out = self.root / "音乐收藏夹"
        with downloader.cookie_tempfile({"SESSDATA": "x"}) as cf:
            ok, msg = downloader.download_video(
                self.cfg, "FAILDELETED", out, out / ".yt-dlp-archive.txt", cf
            )
        self.assertFalse(ok)
        self.assertIn("不可用", msg)


    def test_多P部分失败不被账本跳过掩盖(self):
        fake = make_py_stub(
            self.home,
            "multip-ytdlp",
            "import sys\n"
            "print('ERROR: 第二P不可用')\n"
            "print('[download] BV1xx411c7mD_p2 has already been recorded in the archive')\n"
            "sys.exit(0)\n",
        )
        out = self.root / "音乐收藏夹"
        out.mkdir(parents=True)
        with downloader.cookie_tempfile({"SESSDATA": "x"}) as cf:
            ok, msg = downloader.download_video(
                dict(self.cfg, ytdlp_path=str(fake)),
                "BV1xx411c7mD", out, out / ".yt-dlp-archive.txt", cf,
            )
        self.assertFalse(ok, "前面分P失败了，后面的账本跳过不能把整条判成成功")
        self.assertIn("第二P", msg)

    def test_备份根里的百分号不会被当成模板字段(self):
        """目录里写了 %(a)s 时，不转义的话 yt-dlp 解析模板会 KeyError，整条下载失败。"""
        out_marker = self.home / "probe-ytdlp.out"
        probe = make_py_stub(
            self.home,
            "probe-ytdlp",
            f"import sys\n"
            f"args = sys.argv[1:]\n"
            f"print('[download] 100.0% of 1.00MiB')\n"
            f"open({str(out_marker)!r}, 'w', encoding='utf-8').write(args[args.index('-o') + 1])\n",
        )
        cfg = dict(self.cfg, ytdlp_path=str(probe))
        out = self.root / "100%(a)s"
        with downloader.cookie_tempfile({"SESSDATA": "x"}) as cf:
            ok, msg = downloader.download_video(cfg, "BV1JhHv6sE1D", out, out / ".yt-dlp-archive.txt", cf)
        template = out_marker.read_text(encoding="utf-8")
        cap = "100B" if platform_ops.IS_WINDOWS else "200B"
        self.assertEqual(template, str(out).replace("%", "%%") + f"/%(title).{cap} [%(id)s].%(ext)s")
        self.assertTrue(ok, msg)


class TestTimeout(Base):
    def test_不写输出也会按时超时(self):
        """yt-dlp 一声不吭时读流会一直阻塞，超时必须照样生效。"""
        silent = make_py_stub(self.home, "silent-ytdlp", "import time\ntime.sleep(30)\n")
        cfg = dict(self.cfg, ytdlp_path=str(silent))
        out = self.root / "音乐收藏夹"
        started = time.time()
        with downloader.cookie_tempfile({"SESSDATA": "x"}) as cf:
            ok, msg = downloader.download_video(
                cfg, "BV1JhHv6sE1D", out, out / ".yt-dlp-archive.txt", cf, timeout=1
            )
        elapsed = time.time() - started
        self.assertFalse(ok, msg)
        self.assertIn("超时", msg)
        self.assertLess(elapsed, 3, f"超时没生效，跑了 {elapsed:.1f} 秒")


class TestStopDuringDownload(Base):
    """点「停止」时不该等当前视频下完（最长可能是 1 小时）。"""

    def _slow_ytdlp(self) -> str:
        return str(
            make_py_stub(
                self.home,
                "slow-ytdlp",
                "import time\nprint('[download]  10.0% of 1GiB', flush=True)\ntime.sleep(30)\n",
            )
        )

    def test_下载中收到停止就停手(self):
        out = self.root / "音乐收藏夹"
        cfg = dict(self.cfg, ytdlp_path=self._slow_ytdlp())
        started = time.time()
        with downloader.cookie_tempfile({"SESSDATA": "x"}) as cf:
            ok, msg = downloader.download_video(
                cfg, "BV1JhHv6sE1D", out, out / ".yt-dlp-archive.txt", cf, should_stop=lambda: True
            )
        self.assertFalse(ok)
        self.assertIn(downloader.STOPPED, msg)
        self.assertNotIn("超时", msg)
        self.assertLess(time.time() - started, 3, "停止要立刻生效，不能等这一条下完")

    def test_第一条之前就停止_不留空收藏夹目录(self):
        self.add_video("BV11Z421N7qE")
        summary = downloader.run_backup(self.conn, self.cfg, should_stop=lambda: True)
        self.assertTrue(summary["stopped"])
        self.assertEqual(list(self.root.iterdir()), [], "立刻停止不该留下空收藏夹目录")

    def test_用户停止的那半条不算下载失败(self):
        self.add_video("BV11Z421N7qE")
        cfg = dict(self.cfg, ytdlp_path=self._slow_ytdlp())
        events: list[dict] = []
        summary = downloader.run_backup(
            self.conn, cfg, on_event=events.append,
            # 第一条真开始下之后才点停止，模拟「下一半按了停止」
            should_stop=lambda: any(e.get("phase") == "download" for e in events),
        )
        self.assertTrue(summary["stopped"])
        self.assertEqual(summary["failed"], 0, "用户主动停的不是失败，不该刷失败通知")
        self.assertEqual(summary["failures"], [])


class TestPartialFiles(Base):
    def _slow_ytdlp(self) -> str:
        return str(
            make_py_stub(
                self.home,
                "slow-ytdlp",
                "import time\nprint('[download]  10.0% of 1GiB', flush=True)\ntime.sleep(30)\n",
            )
        )

    def _partial_ytdlp(self) -> str:
        return str(
            make_py_stub(
                self.home,
                "partial-ytdlp",
                "import os, sys\n"
                "args = sys.argv[1:]\n"
                "out = args[args.index('-o') + 1]\n"
                "url = [a for a in args if a.startswith('http')][-1]\n"
                "bvid = url.rstrip('/').rsplit('/', 1)[-1]\n"
                "path = out.replace('%(title).200B', 'x').replace('%(title).100B', 'x')"
                ".replace('%(id)s', bvid).replace('%(ext)s', 'f30080.mp4')\n"
                "os.makedirs(os.path.dirname(path), exist_ok=True)\n"
                "open(path, 'wb').write(b'x' * 100)\n"
                "print('ERROR: 下到一半断了')\n"
                "sys.exit(1)\n",
            )
        )

    def test_失败留下的半条流会被清掉(self):
        """分离流的画面文件被下一轮盘点当成「有文件」，视频从此永远不再重下。"""
        self.add_video("FAILDELETED")
        summary = downloader.run_backup(self.conn, dict(self.cfg, ytdlp_path=self._partial_ytdlp()))
        self.assertEqual(summary["failed"], 1)
        self.assertEqual(list(self.root.rglob("*FAILDELETED*")), [], "半条流必须删掉")
        self.assertFalse((self.root / "音乐收藏夹").exists(), "没下成也不该留空目录")

    def test_失败只清本次新残余_保留已有分p和断点(self):
        own = self.root / "音乐收藏夹"
        own.mkdir(parents=True)
        old_part = own / "旧 [FAILDELETED]_p1.mp4"
        old_resume = own / "旧 [FAILDELETED].mp4.part"
        old_part.write_bytes(b"old-part")
        old_resume.write_bytes(b"old-resume")
        self.add_video("FAILDELETED")
        downloader.run_backup(self.conn, dict(self.cfg, ytdlp_path=self._partial_ytdlp()))
        self.assertTrue(old_part.exists(), "之前下好的分P不能被失败清理误删")
        self.assertTrue(old_resume.exists(), "--continue 的断点文件要留着")
        self.assertEqual(list(own.rglob("*FAILDELETED*.f30080.mp4")), [], "本次新产生的半条流要清掉")

    def test_停止时也不写一条失败流水(self):
        self.add_video("BV11Z421N7qE")
        cfg = dict(self.cfg, ytdlp_path=self._slow_ytdlp())
        events: list[dict] = []
        downloader.run_backup(
            self.conn, cfg, on_event=events.append,
            should_stop=lambda: any(e.get("phase") == "download" for e in events),
        )
        log = store.recent_download_log(self.conn, self.row["media_id"], limit=10)
        self.assertEqual([dict(r) for r in log], [], "用户主动停止不是失败，不该出现在失败流水里")


class TestPartialFileNames(unittest.TestCase):
    def test_只清理真正属于这个BV的文件(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            target = root / "回应 BV1xx411c7mD [BV1yy411c7mE].mp4"
            other = root / "别的 [BV1xx411c7mD].mp4"
            target.write_bytes(b"x" * 10)
            other.write_bytes(b"x" * 20)
            self.assertEqual(downloader.dir_size_for(root, "BV1xx411c7mD"), 20)
            downloader.discard_partial(root, "BV1xx411c7mD")
            self.assertTrue(target.exists(), "标题里提到别的 BV 不代表这个文件属于它")
            self.assertFalse(other.exists())


class TestRunBackup(Base):
    def test_显式选择取夹和视频的交集_不沿用旧计划(self):
        mid, other = self.row["media_id"], "2"
        first, second = "BV1JhHv6sE1D", "BV11Z421N7qE"
        store.upsert_favlist(self.conn, other, "另一夹")
        store.set_backup_enabled(self.conn, other, True)
        store.set_backup_enabled(self.conn, mid, False)
        for bv in first, second:
            self.add_video(bv)
            store.set_state(self.conn, other, bv, "present")
        stale = {mid: backup.plan_for(self.conn, self.row, self.root)}
        result = downloader.run_backup(self.conn, self.cfg, [mid], selected=set())
        self.assertEqual(result["total"], 0)
        events = []
        result = downloader.run_backup(self.conn, self.cfg, [mid, other],
                                       selected={(mid, first)}, on_event=events.append)
        self.assertEqual((result["total"], result["done"]), (1, 1))
        self.assertEqual([(r["media_id"], r["bvid"]) for r in store.recent_download_log(self.conn)], [(mid, first)])
        self.assertTrue(any(e.get("phase") == "item" and e["media_id"] == mid and e["ok"] for e in events))
        self.assertTrue(any(e.get("speed") == "1.00MiB/s" for e in events))
        store.set_archived(self.conn, mid, second, True)
        result = downloader.run_backup(self.conn, self.cfg, [mid], plan=stale, selected={(mid, first), (mid, second)})
        self.assertEqual(result["total"], 0)
        self.assertEqual(len(store.recent_download_log(self.conn)), 1)
        self.assertFalse(next(r for r in store.list_favlists(self.conn) if r["media_id"] == mid)["backup_enabled"])

    def test_仅账本只允许指定单条重下且保留只读目录(self):
        mid, old = self.row["media_id"], tmpdir()
        first, second = "BV1JhHv6sE1D", "BV11Z421N7qE"
        for bv in first, second:
            self.add_video(bv)
        ledger = old / ".yt-dlp-archive.txt"
        original = f"bilibili {first}\nbilibili {second}\n"
        ledger.write_text(original, encoding="utf-8")
        store.add_external_source(self.conn, mid, str(old))
        self.assertEqual(downloader.run_backup(self.conn, self.cfg, [mid], selected={(mid, first)})["total"], 0)
        for selection in (None, set(), {(mid, first), (mid, second)}):
            with self.assertRaises(downloader.DownloadError):
                downloader.run_backup(self.conn, self.cfg, [mid], selected=selection, force=True)
        for expected in (1, 0):
            result = downloader.run_backup(self.conn, self.cfg, [mid], selected={(mid, first)}, force=True)
            self.assertEqual(result["done"], expected)
        self.assertEqual(ledger.read_text(encoding="utf-8"), original)
        self.assertEqual(list(old.iterdir()), [ledger])

    def test_关联来源离线时不启动下载(self):
        bv, mid = "BV1JhHv6sE1D", self.row["media_id"]
        self.add_video(bv)
        store.add_external_source(self.conn, mid, str(self.home / "离线"))
        with mock.patch.object(downloader, "download_video") as download:
            with self.assertRaisesRegex(downloader.DownloadError, "不可读"):
                downloader.run_backup(self.conn, self.cfg, [mid], selected={(mid, bv)})
            download.assert_not_called()

    def test_自动范围排除暂停夹_单夹手动可用(self):
        mid, bv = self.row["media_id"], "BV1JhHv6sE1D"
        self.add_video(bv)
        self.conn.execute("UPDATE favlist SET monitor_paused=1 WHERE media_id=?", (mid,))
        self.conn.commit()
        self.assertEqual(backup.plan_all(self.conn, self.root, only_backup_enabled=True)["favlists"], [])
        self.assertEqual(downloader.run_backup(self.conn, self.cfg)["total"], 0)
        self.assertEqual(downloader.run_backup(self.conn, self.cfg, [mid], selected={(mid, bv)})["done"], 1)

    @staticmethod
    def _multi(cfg, bvid, directory, archive, *args, **kwargs):
        for part in (1, 2):
            (directory / f"第{part}段 [{bvid}_p{part}].mp4").write_bytes(f"{bvid}-{part}".encode())
        (directory / f"封面 [{bvid}_p1].jpg").write_bytes(b"cover")
        archive.write_text(f"bilibili {bvid}_p1\nbilibili {bvid}_p2\n", encoding="utf-8")
        return True, "两 P 完成"

    def test_单P平铺多P和封面按视频标题归档(self):
        single, multi = "BV1JhHv6sE1D", "BV11Z421N7qE"
        self.add_video(single, "只有一段")
        self.add_video(multi, "合集标题")
        own = self.root / "音乐收藏夹"
        download = downloader.download_video

        def mixed(cfg, bvid, *args, **kwargs):
            fn = self._multi if bvid == multi else download
            return fn(cfg, bvid, *args, **kwargs)

        with mock.patch.object(downloader, "download_video", side_effect=mixed):
            result = downloader.run_backup(self.conn, self.cfg)
        self.assertEqual((result["done"], result["failed"]), (2, 0))
        self.assertTrue((own / f"假视频 [{single}].mp4").is_file())
        folder = own / "合集标题"
        self.assertEqual({p.name for p in folder.iterdir()}, {
            f"第1段 [{multi}_p1].mp4", f"第2段 [{multi}_p2].mp4", f"封面 [{multi}_p1].jpg",
        })
        self.assertEqual(backup.read_archive(own / ".yt-dlp-archive.txt"), {single, multi})
        self.assertFalse(backup.plan_for(self.conn, self.row, self.root)["to_download"])
        paths = {r["bvid"]: r["path"] for r in store.recent_download_log(self.conn)}
        self.assertEqual(paths, {single: str(own), multi: str(folder)})
        videos = {r["bvid"]: r for r in store.videos_of(self.conn, self.row["media_id"])}
        self.assertEqual(videos[multi]["path"], str(folder))

    def test_同名多P视频分开存储且补下沿用原目录(self):
        videos = ("BV1JhHv6sE1D", "BV11Z421N7qE")
        for bv in videos:
            self.add_video(bv, "合集/一")
        own = self.root / "音乐收藏夹"
        with mock.patch.object(downloader, "download_video", side_effect=self._multi):
            self.assertEqual(downloader.run_backup(self.conn, self.cfg)["done"], 2)
            folders = [next(own.rglob(f"*{bv}_p1*.mp4")).parent for bv in videos]
            self.assertEqual(len(set(folders)), 2)
            self.assertTrue(all(p.parent == own for p in folders))
            self.assertIn(own / "合集_一", folders)
            part = folders[0] / f"第2段 [{videos[0]}_p2].mp4"
            part.unlink()
            self.add_video(videos[0], "改过名的合集")
            self.assertEqual(downloader.run_backup(self.conn, self.cfg)["done"], 1)
            self.assertTrue(part.is_file())
            self.assertFalse((own / "改过名的合集").exists())
            self.assertEqual(downloader.run_backup(self.conn, self.cfg)["total"], 0)

    @unittest.skipUnless(can_create_symlinks(), "需要符号链接权限")
    def test_多P目录不能沿链接写到其他位置(self):
        bv = "BV11Z421N7qE"
        self.add_video(bv, "同名")
        own = self.root / "音乐收藏夹"
        own.mkdir()
        old = tmpdir()
        (own / "同名").symlink_to(old, target_is_directory=True)
        with mock.patch.object(downloader, "download_video", side_effect=self._multi):
            self.assertEqual(downloader.run_backup(self.conn, self.cfg)["done"], 1)
        self.assertEqual(list(old.iterdir()), [])
        self.assertTrue((own / f"同名 [{bv}]" / f"第2段 [{bv}_p2].mp4").is_file())

    def test_多P首集是裸BV也能在标题目录重扫(self):
        bv = "BV11Z421N7qE"
        self.add_video(bv, "合集")

        def mixed(cfg, bvid, directory, archive, *args, **kwargs):
            result = self._multi(cfg, bvid, directory, archive)
            (directory / f"第1段 [{bv}_p1].mp4").rename(directory / f"第1段 [{bv}].mp4")
            return result

        with mock.patch.object(downloader, "download_video", side_effect=mixed):
            self.assertEqual(downloader.run_backup(self.conn, self.cfg)["done"], 1)
        self.assertTrue((self.root / "音乐收藏夹" / "合集" / f"第1段 [{bv}_p1].mp4").is_file())
        self.assertFalse(backup.plan_for(self.conn, self.row, self.root)["to_download"])

    def test_单P含分离音视频轨仍平铺(self):
        bv = "BV11Z421N7qE"
        self.add_video(bv)

        def tracks(cfg, bvid, directory, archive, *args, **kwargs):
            (directory / f"单集 [{bv}].f30080.mp4").write_bytes(b"video")
            (directory / f"单集 [{bv}].f30280.m4a").write_bytes(b"audio")
            archive.write_text(f"bilibili {bv}\n", encoding="utf-8")
            return True, "完成"

        with mock.patch.object(downloader, "download_video", side_effect=tracks):
            self.assertEqual(downloader.run_backup(self.conn, self.cfg)["done"], 1)
        own = self.root / "音乐收藏夹"
        self.assertEqual(len([p for p in own.iterdir() if bv in p.name and p.is_file()]), 2)
        self.assertFalse(backup.plan_for(self.conn, self.row, self.root)["to_download"])

    def test_多P移入失败不留空壳目录(self):
        self.add_video("BV11Z421N7qE", "合集")
        with mock.patch.object(downloader, "download_video", side_effect=self._multi), \
                mock.patch.object(downloader, "_publish_file", side_effect=OSError("磁盘不足")):
            result = downloader.run_backup(self.conn, self.cfg)
        self.assertEqual(result["failed"], 1)
        self.assertEqual(list(self.root.iterdir()), [])

    def test_别的夹已认领同名老目录时下载和快照都另选目录(self):
        bv = "BV11Z421N7qE"
        self.add_video(bv)
        old = self.root / "音乐收藏夹"
        old.mkdir()
        archive = old / ".yt-dlp-archive.txt"
        previous = f"bilibili {bv}\n"
        archive.write_text(previous, encoding="utf-8")
        store.upsert_favlist(self.conn, "999", "学习收藏夹")
        store.set_state(self.conn, "999", bv, "present")
        store.add_external_source(self.conn, "999", str(old))
        result = downloader.run_backup(self.conn, self.cfg)
        self.assertEqual(result["done"], 1)
        paths = scan.export_all(self.conn, str(self.root))
        self.assertEqual(len(paths), 1)
        self.assertNotEqual(paths[0].parent, old)
        self.assertEqual(list(old.iterdir()), [archive])
        self.assertEqual(archive.read_text(encoding="utf-8"), previous)
        self.assertEqual(backup.plan_all(self.conn, self.root)["totals"]["to_download"], 0)

    def test_补下多P保留旧版平铺文件和账本其他行(self):
        bv = "BV11Z421N7qE"
        self.add_video(bv)
        own = self.root / "音乐收藏夹"
        own.mkdir()
        ledger = own / ".yt-dlp-archive.txt"
        entries = f"bilibili {bv}_p1\nbilibili {bv}_p2\n".encode()
        ledger.write_bytes(entries + b"# other\xff")
        first = own / f"甲 [{bv}_p1].mp4"
        second = own / f"乙 [{bv}_p2].mp4"
        first.write_bytes(b"old")

        def success(cfg, bvid, directory, archive, *args, **kwargs):
            (directory / first.name).write_bytes(b"new")
            (directory / second.name).write_bytes(b"second")
            archive.write_bytes(entries)
            return True, "下载完成"

        with mock.patch.object(downloader, "download_video", side_effect=success):
            result = downloader.run_backup(self.conn, self.cfg)
        self.assertEqual((result["done"], result["failed"]), (1, 0))
        self.assertEqual(ledger.read_bytes(), b"# other\xff\n" + entries)
        self.assertEqual(first.read_bytes(), b"old")
        self.assertFalse(second.exists())
        self.assertEqual((own / "某视频" / second.name).read_bytes(), b"second")
        self.assertEqual((own / "某视频" / first.name).read_bytes(), b"new")
        self.assertFalse(backup.plan_for(self.conn, self.row, self.root)["to_download"])

    def test_同名空文件仍能补下且原文件不动(self):
        bv = "BV11Z421N7qE"
        self.add_video(bv)
        own = self.root / "音乐收藏夹"
        own.mkdir()
        old = own / f"假视频 [{bv}].mp4"
        old.touch()
        result = downloader.run_backup(self.conn, self.cfg)
        self.assertEqual(result["done"], 1)
        self.assertEqual(old.stat().st_size, 0)
        self.assertFalse(backup.plan_for(self.conn, self.row, self.root)["to_download"])

    def test_移入失败不更新原账本(self):
        bv = "BV11Z421N7qE"
        self.add_video(bv)
        own = self.root / "音乐收藏夹"
        own.mkdir()
        ledger = own / ".yt-dlp-archive.txt"
        previous = f"bilibili {bv}\n# 保留原行\n"
        ledger.write_text(previous, encoding="utf-8")
        with mock.patch.object(downloader, "_publish_file", side_effect=OSError("空间不足")):
            result = downloader.run_backup(self.conn, self.cfg)
        self.assertEqual(result["failed"], 1)
        self.assertEqual(ledger.read_text(encoding="utf-8"), previous)
        self.assertEqual(list(own.iterdir()), [ledger])

    def test_下载失败只清理隔离目录且旧账不变(self):
        bv = "BV11Z421N7qE"
        self.add_video(bv)
        own = self.root / "音乐收藏夹"
        own.mkdir()
        ledger = own / ".yt-dlp-archive.txt"
        ledger.write_text(f"bilibili {bv}\n", encoding="utf-8")
        old = own / f"同名 [{bv}].mp4.part"
        old.write_bytes(b"old")
        def failed(cfg, bvid, directory, archive, *args, **kwargs):
            self.assertEqual(directory.parent, own)
            (directory / old.name).write_bytes(b"new")
            archive.write_text("new", encoding="utf-8")
            return False, "模拟中断"
        with mock.patch.object(downloader, "download_video", side_effect=failed):
            result = downloader.run_backup(self.conn, self.cfg)
        self.assertEqual(result["failed"], 1)
        self.assertEqual(ledger.read_text(encoding="utf-8"), f"bilibili {bv}\n")
        self.assertEqual(old.read_bytes(), b"old")
        self.assertEqual(set(own.iterdir()), {ledger, old})

    def test_补下多P不能用一条成品替代全部分P(self):
        bv = "BV11Z421N7qE"
        self.add_video(bv)
        own = self.root / "音乐收藏夹"
        own.mkdir()
        archive = own / ".yt-dlp-archive.txt"
        old = f"bilibili {bv}_p1\nbilibili {bv}_p2\n"
        archive.write_text(old, encoding="utf-8")
        result = downloader.run_backup(self.conn, self.cfg)
        self.assertFalse(result["ok"])
        self.assertEqual(archive.read_text(encoding="utf-8"), old)
        self.assertEqual(result["done"], 0)

    def test_没有产物的成功退出不算新备份(self):
        self.add_video("BV11Z421N7qE")
        with mock.patch.object(downloader, "download_video", return_value=(True, "跳过")):
            result = downloader.run_backup(self.conn, self.cfg)
        self.assertEqual((result["done"], result["failed"]), (0, 1))

    @unittest.skipUnless(can_create_symlinks(), "需要符号链接权限")
    def test_补下载时不写入链接指向的旧账本(self):
        bv = "BV11Z421N7qE"
        self.add_video(bv)
        own = self.root / "音乐收藏夹"
        own.mkdir()
        old = self.home / "archive.txt"
        old.write_text(f"bilibili {bv}\n", encoding="utf-8")
        (own / ".yt-dlp-archive.txt").symlink_to(old)
        result = downloader.run_backup(self.conn, self.cfg)
        self.assertFalse(result["ok"])
        self.assertEqual(old.read_text(encoding="utf-8"), f"bilibili {bv}\n")

    def test_空间不足中停显示原因(self):
        self.add_video("BV11Z421N7qE")
        self.add_video("BV1JhHv6sE1D")
        with mock.patch.object(downloader, "free_bytes", side_effect=[10**12, 1024]):
            result = downloader.run_backup(self.conn, self.cfg)
        self.assertFalse(result["ok"])
        self.assertTrue(result["stopped"])
        self.assertEqual(result["done"], 1)
        self.assertIn("磁盘", result["stop_reason"])

    def test_端到端_只下未备份的(self):
        old = tmpdir()  # 认领的老目录：里面已有 BV1JhHv6sE1D
        (old / ".yt-dlp-archive.txt").write_text("bilibili BV1JhHv6sE1D\n", encoding="utf-8")
        store.add_external_source(self.conn, self.row["media_id"], str(old))
        self.add_video("BV1JhHv6sE1D")
        self.add_video("BV11Z421N7qE", title="新视频")
        events = []
        summary = downloader.run_backup(self.conn, self.cfg, on_event=events.append)
        self.assertEqual(summary["done"], 1)
        self.assertEqual(summary["failed"], 0)
        self.assertEqual(summary["total"], 1)
        plan = backup.plan_for(self.conn, self.row, str(self.root))
        self.assertEqual(plan["counts"]["to_download"], 0)
        self.assertEqual(plan["counts"]["backed_up"], 1)
        self.assertEqual(plan["counts"]["verify"], 1)
        log = store.recent_download_log(self.conn, self.row["media_id"], limit=10)
        self.assertEqual([dict(r) for r in log][0]["bvid"], "BV11Z421N7qE")
        self.assertTrue(any(e.get("percent") == 100.0 for e in events))

    def test_失败会被记账且不影响其他条(self):
        self.add_video("FAILDELETED")
        self.add_video("BV11Z421N7qE")
        summary = downloader.run_backup(self.conn, self.cfg)
        self.assertEqual(summary["done"], 1)
        self.assertEqual(summary["failed"], 1)
        self.assertEqual(summary["failures"][0]["bvid"], "FAILDELETED")
        failed = store.last_failed_downloads(self.conn, self.row["media_id"])
        self.assertIn("FAILDELETED", failed)
        self.assertNotIn("BV11Z421N7qE", failed)

    def test_全靠认领老目录覆盖时不建空目录(self):
        old = tmpdir()
        (old / ".yt-dlp-archive.txt").write_text("bilibili BV1JhHv6sE1D\n", encoding="utf-8")
        store.add_external_source(self.conn, self.row["media_id"], str(old))
        self.add_video("BV1JhHv6sE1D")
        summary = downloader.run_backup(self.conn, self.cfg)
        self.assertEqual(summary["done"], 0)
        self.assertEqual(list(self.root.iterdir()), [], "没真下过视频就不该出现收藏夹目录")

    def test_没勾备份的夹不动(self):
        store.set_backup_enabled(self.conn, self.row["media_id"], False)
        self.add_video("BV11Z421N7qE")
        summary = downloader.run_backup(self.conn, self.cfg)
        self.assertEqual(summary["done"], 0)
        self.assertIn("没有开启自动备份", summary["message"])

    def test_没设备份目录时报错可读(self):
        cfg = dict(self.cfg, backup_root="")
        with self.assertRaises(downloader.DownloadError) as ctx:
            downloader.run_backup(self.conn, cfg)
        self.assertIn("备份目录", str(ctx.exception))

    def test_备份根不存在就报错_不自动建目录(self):
        """外置盘没挂时 mkdir 会在系统盘造一个同名空目录，视频全下到错位置。"""
        missing = self.root / "没挂载的盘"
        cfg = dict(self.cfg, backup_root=str(missing))
        self.add_video("BV11Z421N7qE")
        with self.assertRaises(downloader.DownloadError) as ctx:
            downloader.run_backup(self.conn, cfg)
        self.assertIn("不存在", str(ctx.exception))
        self.assertFalse(missing.exists(), "备份根不存在时绝不能自动建")

    def test_没登录时报错可读(self):
        config.save_credentials({})
        self.add_video("BV11Z421N7qE")
        with self.assertRaises(downloader.DownloadError) as ctx:
            downloader.run_backup(self.conn, self.cfg)
        self.assertIn("登录", str(ctx.exception))

    def test_磁盘不够就别开跑(self):
        self.add_video("BV11Z421N7qE")
        usage = mock.Mock(free=10 * 1024**2, total=0, used=0)
        with mock.patch.object(downloader.shutil, "disk_usage", return_value=usage):
            with self.assertRaises(downloader.DownloadError) as ctx:
                downloader.run_backup(self.conn, self.cfg)
        self.assertIn("只剩", str(ctx.exception))

    def test_重下时所有账本文件都划掉(self):
        own = self.root / "音乐收藏夹"
        own.mkdir(parents=True)
        archives = [own / ".yt-dlp-archive.txt", own / "old-yt-dlp-archive.txt"]
        for archive in archives:
            archive.write_text("bilibili BV1JhHv6sE1D\n", encoding="utf-8")
        self.add_video("BV1JhHv6sE1D")
        summary = downloader.run_backup(self.conn, self.cfg)
        self.assertEqual(summary["done"], 1)
        self.assertNotIn("BV1JhHv6sE1D", archives[1].read_text(encoding="utf-8"))

    def test_账本有文件不在会重下一份(self):
        own = self.root / "音乐收藏夹"
        own.mkdir(parents=True)
        (own / ".yt-dlp-archive.txt").write_text("bilibili BV1JhHv6sE1D\n", encoding="utf-8")
        self.add_video("BV1JhHv6sE1D")
        summary = downloader.run_backup(self.conn, self.cfg)
        self.assertEqual(summary["done"], 1)
        self.assertTrue(list(own.glob("*[[]BV1JhHv6sE1D].mp4")), "账本说有、文件没了，应该补下一份")

    def test_日志只留最近30份(self):
        logs = config.ensure_dirs() / "logs"
        for i in range(35):
            (logs / f"backup-20260101-0000{i:02d}.log").write_text("x", encoding="utf-8")
        downloader.log_path()
        kept = sorted(p.name for p in logs.glob("backup-*.log"))
        self.assertEqual(len(kept), downloader.LOG_KEEP - 1, "旧日志要照样删，别越堆越多")
        self.assertNotIn("backup-20260101-000000.log", kept)
        self.assertIn("backup-20260101-000034.log", kept)

    def test_跑两轮就有两份日志(self):
        """常驻进程里以前只在第一次建 handler：第二轮起不建新日志、30 份轮转也停摆。"""
        self.add_video("BV11Z421N7qE")
        downloader.run_backup(self.conn, self.cfg)
        downloader.run_backup(self.conn, self.cfg)
        logs = sorted((config.ensure_dirs() / "logs").glob("backup-*.log"))
        self.assertEqual(len(logs), 2, f"两轮备份应该有两份日志，实际：{[p.name for p in logs]}")

    def test_盘满时失败一次就收手(self):
        """余量只在成功分支查的话，盘满会把剩下的队列全试一遍。"""
        for bv in ("BV11Z421N7qE", "BV1JhHv6sE1D"):
            self.add_video(bv)
        with mock.patch.object(downloader, "download_video", return_value=(False, "磁盘满")) as dv, \
             mock.patch.object(downloader, "free_bytes", side_effect=[10**12, 0]):
            summary = downloader.run_backup(self.conn, self.cfg)
        self.assertEqual(dv.call_count, 1, "第一轮就盘满，剩下的不该再试")
        self.assertTrue(summary["stopped"])
        self.assertEqual(summary["failed"], 1)

    def test_计划可以复用不必再盘一次(self):
        self.add_video("BV11Z421N7qE")
        prepared = {self.row["media_id"]: backup.plan_for(self.conn, self.row, str(self.root))}
        with mock.patch.object(backup, "plan_for", side_effect=AssertionError("不该重新算计划")):
            summary = downloader.run_backup(self.conn, self.cfg, plan=prepared)
        self.assertEqual(summary["done"], 1)

    def test_可以中途停(self):
        for i in range(3):
            self.add_video(f"BV11Z421N7q{i}")
        calls = {"n": 0}

        def should_stop():
            calls["n"] += 1
            return calls["n"] > 1

        summary = downloader.run_backup(self.conn, self.cfg, should_stop=should_stop)
        self.assertTrue(summary["stopped"])
        self.assertEqual(summary["done"], 1)


if __name__ == "__main__":
    unittest.main()
