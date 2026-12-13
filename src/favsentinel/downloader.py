"""下载层 —— 只做一件事：把「未备份清单」交给 yt-dlp 下载（docs/SPEC.md §10）。

自研边界（SPEC §1）：**下载器不自研**。yt-dlp 成熟、活跃、公有领域（Unlicense），
且与用户既有 12GB 存档的账本格式（`--download-archive`）同源，所以直接复用。

逐条下载而不是把整个收藏夹 URL 丢给 yt-dlp，是为了能回答「哪一条成功了、哪一条失败、
失败原因是什么」——排错与提醒都需要这个粒度。
"""

from __future__ import annotations

import logging
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import contextmanager
from pathlib import Path

from . import backup, config, hostenv, platform_ops, store

PROGRESS = re.compile(r"\[download\]\s+(?P<pct>\d+(?:\.\d+)?)%")
ERROR_LINE = re.compile(r"^\s*ERROR:\s*(?P<msg>.+)$")
UA = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)


class DownloadError(Exception):
    pass


LOG_KEEP = 30  # 备份日志只留最近这么多份，否则一年下来堆成几百个
DISK_MIN_START = 1024**3  # 开跑前至少留这么多空：余量不足不如先别下
DISK_MIN_RUNNING = 200 * 1024**2  # 下到一半低于这个数就停手，别把盘塞满


def free_bytes(path) -> int | None:
    """磁盘剩余空间；取不到返回 None（别因为查空间把备份搞崩）。"""
    try:
        return shutil.disk_usage(str(path)).free
    except OSError:
        return None


def _run_logger() -> logging.Logger:
    """这一次备份的日志文件：每次开跑都换新文件。

    以前只在「还没有 handler」时建一次，常驻桌面进程里第二轮起就不建新日志，
    30 份留存的轮转也一起停摆（单个文件无限长）。
    """
    logger = logging.getLogger("favsentinel.download")
    path = log_path()  # 顺带执行「只留最近 30 份」的清理
    for old in list(logger.handlers):
        logger.removeHandler(old)
        old.close()
    logger.setLevel(logging.INFO)
    handler = logging.FileHandler(path, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(message)s"))
    logger.addHandler(handler)
    return logger


def log_path() -> Path:
    d = config.ensure_dirs() / "logs"
    d.mkdir(parents=True, exist_ok=True)
    olds = sorted(d.glob("backup-*.log"))  # 文件名带时间戳，字典序即时间序
    for p in olds[: -(LOG_KEEP - 1)]:
        try:
            p.unlink()
        except OSError:
            pass
    name = time.strftime("%Y%m%d-%H%M%S")
    path = d / f"backup-{name}.log"
    n = 1
    while path.exists():  # 同一秒里连跑两轮（手动点两次）也别写进同一个文件
        n += 1
        path = d / f"backup-{name}-{n}.log"
    return path


def find_ytdlp(cfg: dict | None = None) -> list[str]:
    """定位 yt-dlp。优先级：配置指定 → PATH 里的 yt-dlp → 当前 Python 的 yt_dlp 模块。"""
    cfg = cfg or {}
    explicit = (cfg.get("ytdlp_path") or "").strip()
    if explicit:
        # 配置里可以是 `~/bin/yt-dlp`；目录也算「存在」，得要求是文件，否则走到 Popen 才炸
        p = Path(explicit).expanduser()
        if p.is_file():
            return [str(p)]
        raise DownloadError(f"配置里的 yt-dlp 路径不存在或不是文件：{explicit}")
    which = shutil.which("yt-dlp")
    if which:
        return [which]
    if getattr(sys, "frozen", False):
        bundled = Path(sys.executable).parent / "tools" / platform_ops.bundled_tool_name("yt-dlp")
        if bundled.is_file():
            return [str(bundled)]
        raise DownloadError("分发包缺少下载组件 yt-dlp，请重新安装完整的软件包")
    try:
        import yt_dlp  # noqa: F401

        return [sys.executable, "-m", "yt_dlp"]
    except ImportError as exc:
        raise DownloadError(
            "找不到 yt-dlp。装一个就行： pip install yt-dlp（或者把可执行文件路径填进设置里的 yt-dlp 路径）"
        ) from exc


def find_ffmpeg() -> str | None:
    """定位 ffmpeg（音视频两条轨要合并，没有它下载会失败）。没找到返回 None。"""
    which = shutil.which("ffmpeg")
    if which:
        return which
    if getattr(sys, "frozen", False):
        bundled = Path(sys.executable).parent / "tools" / platform_ops.bundled_tool_name("ffmpeg")
        if bundled.is_file():
            return str(bundled)
    try:
        import imageio_ffmpeg

        return imageio_ffmpeg.get_ffmpeg_exe()
    except (ImportError, OSError, RuntimeError):
        return None


def ytdlp_version(cfg: dict | None = None) -> str:
    try:
        cmd = find_ytdlp(cfg) + ["--version"]
        out = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
            env=hostenv.host_env(),
            **platform_ops.subprocess_kwargs(),
        )
        return (out.stdout or out.stderr).strip().splitlines()[0] if out.stdout or out.stderr else "未知"
    except (DownloadError, OSError, subprocess.SubprocessError, IndexError) as exc:
        return f"不可用（{exc}）"


# ---- 凭据桥接：把扫码拿到的 cookie 转成 yt-dlp 的 Netscape 格式 -------------


def cookies_to_netscape(cookies: dict, path) -> int:
    """写一份 yt-dlp 能吃的 cookie 文件（0600）。返回写入条数。"""
    lines = ["# Netscape HTTP Cookie File", "# 由 收藏夹守望 从本机登录凭据生成，只在本机使用"]
    far_future = int(time.time()) + 86400 * 30
    n = 0
    for name, value in (cookies or {}).items():
        if not name or value is None:
            continue
        value = str(value).replace("\t", "").replace("\n", "")
        lines.append(f".bilibili.com\tTRUE\t/\tTRUE\t{far_future}\t{name}\t{value}")
        n += 1
    Path(path).write_text("\n".join(lines) + "\n", encoding="utf-8")
    try:
        Path(path).chmod(0o600)
    except OSError:
        pass
    return n


@contextmanager
def cookie_tempfile(cookies: dict):
    """临时 cookie 文件，用完必删（进程结束/异常都不会留下）。"""
    fd, name = tempfile.mkstemp(prefix="favsentinel-cookies-", suffix=".txt")
    os.close(fd)
    try:
        Path(name).chmod(0o600)
    except OSError:
        pass
    try:
        cookies_to_netscape(cookies or {}, name)
        yield Path(name)
    finally:
        try:
            Path(name).unlink()
        except OSError:
            pass


# ---- 命令构造与执行 -------------------------------------------------------


def build_base_cmd(cfg: dict, cookies_file: Path) -> list[str]:
    cmd = find_ytdlp(cfg) + [
        "--cookies",
        str(cookies_file),
        "--no-warnings",
        "--newline",
        "--retries",
        "3",
        "--fragment-retries",
        "3",
        "--no-overwrites",
        "--continue",
        "--merge-output-format",
        "mp4",
        "-f",
        "bv*+ba/b",
        "--referer",
        "https://www.bilibili.com/",
        "--user-agent",
        UA,
    ]
    ffmpeg = find_ffmpeg()
    if ffmpeg:
        cmd += ["--ffmpeg-location", ffmpeg]
    if (cfg.get("rate_limit") or "").strip():
        cmd += ["--limit-rate", str(cfg["rate_limit"]).strip()]
    try:
        fragments = int(cfg.get("download_concurrency") or 0)
    except (TypeError, ValueError):
        fragments = 0
    if fragments > 1:
        cmd += ["-N", str(fragments)]
    extra = (cfg.get("extra_ytdlp_args") or "").strip()
    if extra:
        try:
            cmd += platform_ops.split_args(extra)
        except ValueError as exc:
            raise DownloadError(f"额外 yt-dlp 参数解析失败：{exc}") from exc
    return cmd


STOPPED = "已请求停止"


def _kill_tree(proc: subprocess.Popen) -> None:
    """把 yt-dlp 和它拉起来的 ffmpeg 一起收掉：只杀父进程，合流/转码还在继续写盘。"""
    platform_ops.kill_process_tree(proc)


def _log_command(cmd: list[str]) -> str:
    """日志里的命令行：保留 --cookies 标记，只剔除紧随其后的真实路径（别泄凭据）。"""
    shown: list[str] = []
    skip_next = False
    for part in cmd:
        if skip_next:
            skip_next = False
            continue
        shown.append(part)
        if part == "--cookies":
            skip_next = True
    return " ".join(shlex.quote(c) for c in shown)


def download_video(
    cfg: dict,
    bvid: str,
    out_dir: Path,
    archive: Path,
    cookies_file: Path,
    *,
    on_line=None,
    timeout: float = 3600,
    should_stop=None,
) -> tuple[bool, str]:
    """下一条视频。返回 (是否成功, 说明)。多P视频由 yt-dlp 自己展开。"""
    out_dir.mkdir(parents=True, exist_ok=True)
    # 目录名里的 `%`（用户在备份根里写了 %(x)s 之类）会被 yt-dlp 当成模板字段解析，
    # 目录部分统一转义成 `%%`，只有我们自己的模板保留占位符；Windows 上收紧标题长度以避开 260 字符 MAX_PATH
    title_cap = "100B" if platform_ops.IS_WINDOWS else "200B"
    out_template = str(out_dir).replace("%", "%%") + f"/%(title).{title_cap} [%(id)s].%(ext)s"
    cmd = build_base_cmd(cfg, cookies_file) + [
        "--download-archive",
        str(archive),
        "-o",
        out_template,
        f"https://www.bilibili.com/video/{bvid}",
    ]
    logger = logging.getLogger("favsentinel.download")
    logger.info("RUN %s", _log_command(cmd))
    last = {"line": "", "pct": 0.0, "error": ""}
    started = time.time()
    dl_env = hostenv.host_env()
    if platform_ops.IS_WINDOWS:
        dl_env = dict(os.environ) if dl_env is None else dict(dl_env)
        dl_env.setdefault("PYTHONUTF8", "1")
        dl_env.setdefault("PYTHONIOENCODING", "utf-8")
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        bufsize=1,
        errors="replace",
        env=dl_env,
        **platform_ops.subprocess_kwargs(new_group=True),
    )
    # 读流必须放后台线程：yt-dlp 不写输出时读流会永久阻塞，超时永远等不到
    done = threading.Event()

    def read_stdout() -> None:
        try:
            assert proc.stdout is not None
            with proc.stdout:
                for line in proc.stdout:
                    if done.is_set():
                        break
                    line = line.rstrip("\n")
                    logger.info("  %s", line)
                    if on_line:
                        on_line(line)
                    m = PROGRESS.search(line)
                    if m:
                        last["pct"] = float(m.group("pct"))
                        last["line"] = line
                    err = ERROR_LINE.match(line)
                    if err:
                        last["error"] = err.group("msg")[:400]
                    if "has already been recorded in the archive" in line:
                        # 只记「账本跳过」；不能清掉前面分P已经报过的 ERROR，
                        # 否则多P视频部分失败会被误判成整条已备份
                        last["skipped"] = True
        except Exception:  # noqa: BLE001 - 进程被杀时读流会炸，不能冒到线程外
            pass

    reader = threading.Thread(target=read_stdout, daemon=True)
    reader.start()
    # 轮询而不是一次 wait(timeout)：用户点「停止」时最多等半秒就要停手，别等这一条下完
    deadline = started + timeout
    while True:
        try:
            rc = proc.wait(timeout=0.5)
            break
        except subprocess.TimeoutExpired:
            if should_stop and should_stop():
                done.set()  # 先让读线程停手，之后不再回调 on_line
                _kill_tree(proc)
                proc.wait()
                reader.join(timeout=2)
                return False, f"{STOPPED}（当前视频没下完）"
            if time.time() >= deadline:
                done.set()
                _kill_tree(proc)
                proc.wait()
                reader.join(timeout=2)
                return False, f"超时（超过 {int(timeout)} 秒）"
    reader.join(timeout=5)  # 等解析线程收尾，保证 last 里的结果都算完了
    seconds = time.time() - started

    if rc == 0 and not last["error"] and last.get("skipped"):
        return True, "账本里已有，跳过"
    if rc == 0 and not last["error"]:
        return True, f"下载完成（{seconds:.0f} 秒）"
    return False, last["error"] or f"yt-dlp 退出码 {rc}"


def dir_size_for(directory: Path, bvid: str) -> int:
    total = 0
    try:
        for p in directory.iterdir():
            if p.is_file() and backup.name_has_bv(p.name, bvid):
                total += p.stat().st_size
    except OSError:
        return 0
    return total


def discard_partial(directory: Path, bvid: str) -> None:
    """失败/停止时删掉这次尝试留下的文件（含分离流轨道），别让半条被当成已备份。"""
    try:
        for p in directory.iterdir():
            if p.is_file() and backup.name_has_bv(p.name, bvid) and "yt-dlp-archive" not in p.name:
                try:
                    p.unlink()
                except OSError:
                    pass
    except OSError:
        pass


def ensure_own_dir(row, backup_root: str, conn) -> Path:
    """自有备份目录：名字首次确定后固定在 favlist.own_dir，改名不会换目录。"""
    return backup.resolve_own_dir(conn, row, backup_root)


def _publish_file(src: Path, target: Path) -> Path:
    """已有成品原样保留，遇到同名空文件或坏链接时另选文件名。"""
    name = target.name
    index = 0
    while True:
        try:
            target.touch(exist_ok=False)
            break
        except FileExistsError:
            if not target.is_symlink() and target.is_file() and target.stat().st_size:
                return target
            index += 1
            target = target.with_name(f"{index}-{name}")
    try:
        src.replace(target)
    except OSError:
        target.unlink(missing_ok=True)
        raise
    return target


def _download_item(cfg, item, own_dir, cookie_file, relay, should_stop) -> tuple[bool, str, int | None, Path]:
    """隔离当前 BV 的输出。下载失败或中止只清理私有目录，不猜测哪些旧文件可以删。"""
    bvid = item["bvid"]
    ledger = own_dir / ".yt-dlp-archive.txt"
    if own_dir.is_symlink() or ledger.is_symlink():
        return False, "自有目录或下载账本为符号链接，已跳过写入", None, own_dir
    with tempfile.TemporaryDirectory(prefix=".favsentinel-download-", dir=own_dir) as tmp:
        stage = Path(tmp)
        archive = stage / ledger.name
        ok, message = download_video(
            cfg, bvid, stage, archive, cookie_file, on_line=relay, should_stop=should_stop
        )
        if not ok:
            return False, message, None, own_dir
        outputs = set(stage.iterdir())
        if own_dir.is_symlink() or ledger.is_symlink() or any(p.is_symlink() for p in outputs):
            raise OSError("备份路径或下载产物是符号链接，已跳过写入")
        records = [r for r in backup.scan_dir(stage) if r["bvid"] == bvid and r["kind"] != "archive"]
        if (
            not records
            or any(r["kind"] == "incomplete" or Path(r["path"]).parent != stage for r in records)
            or records[0]["expected_parts"] < item.get("expected_parts", 1)
        ):
            return False, "未找到完整的下载文件，请检查分 P、音视频轨和下载参数", None, own_dir

        # 以实际分 P 号判断，独立音轨、视频轨和封面等附件都不增加分 P 数。
        multi = records[0]["expected_parts"] > 1
        dest, created = own_dir, False
        if multi:
            dest, created = backup.multipart_dir(
                own_dir, item.get("title") or "", bvid, item.get("part_folder") or ""
            )
        size = 0
        try:
            # 从最后一 P 开始移入。即使中断，下一轮也能从文件名看出前面还有缺口。
            for record in sorted(records, key=lambda r: r["part"], reverse=True):
                src = Path(record["path"])
                name = backup.numbered_filename(src.name, bvid) if multi else src.name
                target = _publish_file(src, dest / name)
                outputs.discard(src)
                size += target.stat().st_size
            for src in outputs:
                if src != archive and src.is_file() and src.suffix not in {".part", ".tmp", ".ytdl"}:
                    _publish_file(src, dest / src.name)
        except OSError:
            if created:
                try:
                    dest.rmdir()  # 仅清掉本次创建且仍为空的子目录
                except OSError:
                    pass
            raise
        if archive.is_file():
            backup.update_archive(ledger, bvid if item.get("recover") else None, archive.read_bytes())
            if item.get("recover"):
                for path in backup.find_archives(own_dir):
                    if path != ledger:
                        backup.unregister_archive(path, bvid)
        return True, message, size, dest


def run_backup(conn, cfg: dict, media_ids=None, *, on_event=None, should_stop=None,
               plan=None, selected=None, force=False) -> dict:
    """默认处理开启自动备份的收藏夹。手动选择按 (收藏夹, BV) 取最新计划的交集。

    `plan` 可以传一份已经算好的 {media_id: plan_for 结果}（定时任务已经盘过一次），
    省掉重复扫描；没给的夹照旧现算。
    """
    _run_logger()
    root = config.backup_root(cfg)
    if root is None:
        raise DownloadError("还没设置备份目录，先在向导里选一个")
    if not root.is_dir():
        # 绝不自动建：外置盘没挂时 mkdir 会在系统盘上造一个同名空目录，
        # 视频全下到错误位置，还看起来「备份成功」。目录由设置页选目录时创建。
        raise DownloadError(
            f"备份目录不存在：{root}（备份盘没挂载？或路径写错了）。"
            "先在设置里重新选一个已挂载的目录"
        )
    free = free_bytes(root)
    if free is not None and free < DISK_MIN_START:
        raise DownloadError(
            f"备份目录所在的磁盘只剩 {backup.human_size(free)}，先清点空间再备份（下到一半没空间更麻烦）"
        )

    def emit(**kw):
        if on_event:
            on_event(kw)

    selected = None if selected is None else frozenset((str(m), b) for m, b in selected)
    if force and (selected is None or len(selected) != 1):
        raise DownloadError("重新下载仅适用于一条待核对的视频")
    wanted = None if media_ids is None else set(map(str, media_ids))
    selected_ids = None if selected is None else {m for m, b in selected}
    targets = []
    for row in store.list_favlists(conn):
        if selected_ids is not None and row["media_id"] not in selected_ids:
            continue
        if wanted is not None:
            if row["media_id"] not in wanted:
                continue
        elif not row["backup_enabled"] or row["monitor_paused"]:
            continue
        targets.append(row)
    if not targets:
        message = "没有符合条件的备份任务" if selected is not None else "没有开启自动备份的收藏夹"
        return {"ok": True, "message": message, "total": 0, "done": 0, "failed": 0, "failures": []}

    # 手动重试不能沿用旧计划。用户核对期间可能已补齐文件、归档或断开外接盘。
    prepared = (plan or {}) if selected is None else {}
    force_bvid = next(iter(selected))[1] if force else None
    plans, blocked, queue = {}, [], []
    for row in targets:
        mid = row["media_id"]
        info = prepared.get(mid) or backup.plan_for(conn, row, root, force_bvid=force_bvid)
        errors = [w["message"] for w in info["warnings"] if w["kind"] == "source_unreadable"]
        if errors:
            blocked.append(f"{row['title']}：{errors[0]}")
        items = [] if errors else [
            item for item in info["to_download"] if selected is None or (mid, item["bvid"]) in selected
        ]
        plans[mid] = items
        queue.extend(dict(item, media_id=mid, folder=row["title"]) for item in items)
    if blocked and (selected is not None or not queue):
        raise DownloadError("\n".join(blocked))
    if selected is not None and not queue:
        return {"ok": True, "message": "重新检查后，所选视频已备份或不再适合下载",
                "total": 0, "done": 0, "failed": 0, "failures": []}

    found = find_ytdlp(cfg)
    emit(message=f"已找到 yt-dlp（{found[0]}）", phase="prepare")
    creds = config.load_credentials()
    cookies = creds.get("cookies") or {}
    if not cookies:
        raise DownloadError("没有登录凭据，先扫码登录")

    total = len(queue)
    emit(message=f"待下载 {total} 条", phase="prepare", total=total, done=0,
         queue=queue, root=str(root))

    done = failed = 0
    failures: list[dict] = []
    per_favlist: dict[str, dict] = {}
    stopped = False
    stop_reason = ""
    with cookie_tempfile(cookies) as cookie_file:
        for row in targets:
            media_id = str(row["media_id"])
            items = plans[media_id]
            # 目录等真要下第一条时才建：全靠认领老目录覆盖的夹、或立刻按停止的轮次，
            # 磁盘上都不该凭空多一个空收藏夹目录（README「没下载过就不留目录」）
            own_dir = None
            created = False
            per_favlist[media_id] = {"title": row["title"], "done": 0, "failed": 0}
            for i, item in enumerate(items, start=1):
                if should_stop and should_stop():
                    stopped = True
                    emit(message="已请求停止，正在收尾…", phase="stop")
                    break
                if own_dir is None:
                    planned = backup.resolve_own_dir(conn, row, root, create=False)
                    created = not planned.exists()
                    own_dir = ensure_own_dir(row, root, conn)
                bvid = item["bvid"]
                label = f"{row['title']} {i}/{len(items)}：{item['title'] or bvid}"
                emit(message=f"正在下载 {label}", phase="download", bvid=bvid, media_id=media_id,
                     path=str(own_dir), total=total, done=done + failed)

                def relay(line, _bvid=bvid, _label=label):
                    m = PROGRESS.search(line)
                    if m:
                        speed = re.search(r" at\s+(\S+/s)", line)
                        emit(
                            message=f"正在下载 {_label} {m.group('pct')}%",
                            phase="download", bvid=_bvid, media_id=media_id, total=total, done=done + failed,
                            speed=speed[1] if speed else "",
                            percent=float(m.group("pct")),
                        )

                started = time.monotonic()
                try:
                    ok, message, size, dest = _download_item(cfg, item, own_dir, cookie_file, relay, should_stop)
                except OSError as exc:
                    ok, message, size, dest = False, f"下载文件处理失败：{exc}", None, own_dir
                seconds = time.monotonic() - started
                if not ok and should_stop and should_stop():
                    # 用户点的停止：这半条不算「下载失败」，也不能刷一条失败通知
                    emit(message="已请求停止，正在收尾…", phase="stop")
                    stopped = True
                    break
                store.add_download_log(
                    conn, media_id, bvid, ok, message, path=str(dest), size_bytes=size, seconds=seconds
                )
                if ok:
                    done += 1
                    per_favlist[media_id]["done"] += 1
                    if size:
                        store.set_video_backup(conn, bvid, str(dest), size)
                else:
                    failed += 1
                    per_favlist[media_id]["failed"] += 1
                    failures.append({"bvid": bvid, "title": item["title"], "favlist": row["title"], "error": message})
                emit(message=f"{'下载完成' if ok else '下载失败'}：{item['title'] or bvid}",
                     phase="item", bvid=bvid, media_id=media_id, path=str(dest), ok=ok,
                     error="" if ok else message, total=total, done=done + failed)
                # 余量每次都查：失败也可能是盘满了，只在成功分支查会把剩下的队列全部试一遍
                free = free_bytes(root)
                if free is not None and free < DISK_MIN_RUNNING:
                    stop_reason = "磁盘空间不足，已停止下载，清理空间后可继续"
                    emit(message=stop_reason, phase="stop")
                    stopped = True
                    break
            if per_favlist[media_id]["done"]:
                # 这轮真下过东西才重扫；plan 已经盘过一次，没下就再扫一遍是白 IO
                backup.refresh_inventory(conn, row, root)
            elif own_dir is not None and created:
                # 第一条就失败/停止：目录是刚刚才建的，别把空收藏夹目录留在盘上
                try:
                    if not any(own_dir.iterdir()):
                        own_dir.rmdir()
                except OSError:
                    pass
            if stopped:
                break

    summary = {
        "ok": failed == 0 and not stopped and not blocked,
        "blocked": blocked,
        "done": done,
        "failed": failed,
        "total": total,
        "failures": failures,
        "favlists": per_favlist,
        "stopped": stopped,
        "stop_reason": stop_reason or (STOPPED if stopped else ""),
        "message": f"{stop_reason or ('已停止' if stopped else '完成')}：成功 {done} 条，失败 {failed} 条",
    }
    if blocked:
        summary["message"] += "，跳过无法读取的收藏夹：" + "、".join(blocked)
    emit(message=summary["message"], phase="done", total=total, done=done + failed, failures=failures)
    return summary
