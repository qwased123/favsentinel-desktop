"""桌面端背后的业务流程：开库、登录态、扫描/备份/盘点/认领/设置/定时。

故意不 import 任何 Qt 东西：这些流程能直接跑（测试不用 offscreen 起窗），
desktop.py 只负责界面、进度条和对话框。
"""

from __future__ import annotations

import json
import logging
import sqlite3

from . import api, backup, config, downloader, jobs, notify, scan, scheduler, store

log = logging.getLogger(__name__)


def exc_text(exc: BaseException) -> str:
    text = str(exc).strip()
    return text or exc.__class__.__name__


def open_db() -> sqlite3.Connection:
    """给 GUI/worker 自己开连接（WAL + 等锁 8 秒由 store.connect 统一设）。"""
    config.ensure_dirs()
    conn = store.connect(config.db_path())
    store.init_db(conn)
    return conn


# ---------------------------------------------------------------------------
# 登录态
# ---------------------------------------------------------------------------


def authed_client(cfg: dict, on_progress=None) -> tuple[api.Client, dict]:
    """拿一个已确认登录的客户端，并返回 nav 结果（里面有 mid/uname）。

    以前这段在「刷新收藏夹 / 扫描 / 跑定时」里各抄了一遍，改一处漏两处。
    """
    cookies = config.load_credentials().get("cookies") or {}
    if not cookies:
        raise RuntimeError("还没登录。请先扫码登录。")
    client = api.Client(
        cookies,
        limiter=api.RateLimiter(config.request_interval(cfg)),
        # 封面在静态图 CDN 上：独立轻节流，别被接口风控惩罚串行拖住
        image_limiter=api.RateLimiter(0.15, 0.1),
    )
    if on_progress:
        on_progress("正在确认登录状态…")
    info = client.nav()
    if not info.get("is_login"):
        raise RuntimeError("登录已失效，请重新扫码登录。")
    return client, info


def refresh_folders(on_progress=None) -> dict:
    """拉一遍收藏夹列表写进库，顺带把 mid/uname 存回凭据。"""
    cfg = config.load_config()
    client, info = authed_client(cfg, on_progress)
    creds = config.load_credentials()
    mid = str(info.get("mid") or creds.get("mid") or "")
    if not mid:
        raise RuntimeError("没拿到账号 ID，请重新登录。")
    if on_progress:
        on_progress("正在获取收藏夹列表…")
    folders = client.fav_folders(mid)
    conn = open_db()
    try:
        for folder in folders:
            store.upsert_favlist(
                conn,
                folder.get("media_id"),
                folder.get("title") or "",
                owner_mid=mid,
                attr=folder.get("attr"),
                media_count=folder.get("media_count"),
                cover_url=folder.get("cover"),
            )
    finally:
        conn.close()
    creds["mid"] = mid
    creds["uname"] = info.get("uname") or creds.get("uname") or ""
    config.save_credentials(creds)
    return {"count": len(folders), "uname": creds.get("uname") or ""}


# ---------------------------------------------------------------------------
# 扫描 / 快照 / 备份
# ---------------------------------------------------------------------------


def scan_favlists(cfg: dict, media_ids=None, on_progress=None) -> dict:
    """扫一轮并导出只读快照。导出失败只记 warning，不让整轮扫描看起来失败。"""
    client, _info = authed_client(cfg, on_progress)
    exported = 0
    export_error = ""
    conn = open_db()
    try:
        result = scan.scan_all(
            conn,
            client,
            media_ids=media_ids,
            verify_budget=config.verify_budget(cfg),
            on_progress=on_progress,
            covers=bool(cfg.get("covers", True)),
        )
        root = config.backup_root(cfg)
        if root:
            if on_progress:
                on_progress("正在导出只读快照…")
            try:
                if media_ids is None:
                    exported = len(scan.export_all(conn, str(root)))
                else:
                    exported = sum(
                        bool(scan.export_snapshot(conn, mid, str(root)))
                        for mid, stats in result.items() if not stats.get("error")
                    )
            except Exception as exc:  # noqa: BLE001 - 导出失败不该让整轮扫描看起来失败
                export_error = exc_text(exc)
                log.warning("导出只读快照失败：%s", exc)
    finally:
        conn.close()
    errors = []
    failed = []
    totals = dict.fromkeys(("invalidated", "departed", "archived"), 0)
    added = removed = 0
    for media_id, stats in result.items():
        if not isinstance(stats, dict):
            continue
        for key in totals:
            totals[key] += stats.get(key, 0)
        if stats.get("error"):
            failed.append(media_id)
            errors.append(f"{media_id}：{stats['error']}")
        added += int(stats.get("added") or 0)
        removed += int(stats.get("removed") or 0)
    return {
        **totals,
        "failed_ids": failed,
        "skipped": [str(mid) for mid in media_ids or [] if str(mid) not in result],
        "favlists": len(result),
        "added": added,
        "removed": removed,
        "exported": exported,
        "export_error": export_error,
        "errors": errors,
    }


def export_snapshot(root: str, on_progress=None, media_id=None) -> dict:
    conn = open_db()
    try:
        if on_progress:
            on_progress("正在导出快照…")
        if media_id:
            path = scan.export_snapshot(conn, media_id, root)
            paths = [path] if path else []
        else:
            paths = scan.export_all(conn, root)
    finally:
        conn.close()
    return {"count": len(paths), "first": str(paths[0]) if paths else ""}


def run_backup(media_ids, on_event=None, should_stop=None, *, selected=None, force=False, expected_root=None) -> dict:
    cfg = config.load_config()
    if expected_root is not None and str(config.backup_root(cfg) or "") != expected_root:
        raise RuntimeError("备份目录已更改，请重新检查下载计划。")
    conn = open_db()
    try:
        return downloader.run_backup(
            conn,
            cfg,
            media_ids,
            on_event=on_event,
            should_stop=should_stop,
            selected=selected,
            force=force,
        )
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 计划与来源
# ---------------------------------------------------------------------------


def plan(media_id: str | None = None, cfg: dict | None = None) -> dict:
    """盘点要下载的条目。回包带上 media_id，切夹之后的旧回包才能被认出来丢掉。"""
    cfg = config.load_config() if cfg is None else cfg
    root = config.backup_root(cfg)
    root_text = str(root) if root else ""
    conn = open_db()
    try:
        if media_id:
            rows = [r for r in store.list_favlists(conn) if str(r["media_id"]) == str(media_id)]
            if not rows:
                raise RuntimeError("找不到这个收藏夹，先刷新收藏夹列表。")
            single = backup.plan_for(conn, rows[0], root_text)
            for source in single["sources"]:
                if source["source"] == "own":
                    source["exists"] = backup.source_readable(source["path"])
            data = {
                "backup_root": root_text,
                "favlists": [single],
                "totals": {
                    "to_download": single["counts"]["to_download"],
                    "lost_unbacked": single["counts"]["lost_unbacked"],
                    "backed_up": single["counts"]["backed_up"],
                    "bytes": single["counts"]["bytes"],
                },
            }
        else:
            data = backup.plan_all(conn, root_text, only_backup_enabled=True)
    finally:
        conn.close()
    data["has_root"] = bool(root_text)
    data["media_id"] = str(media_id) if media_id else ""
    return data


def sources_for(conn, media_id: str) -> list[dict]:
    rows = [r for r in store.list_favlists(conn) if str(r["media_id"]) == str(media_id)]
    if not rows:
        return []
    cfg = config.load_config()
    return backup.DirectoryMap(conn, config.backup_root(cfg)).sources(str(media_id), cached=True)


def download_history(conn, media_id, query="", failed_only=False) -> list[dict]:
    """先按夹和关键字过滤，再取最近的记录，避免被其他夹挤出结果。"""
    where, params = [], []
    if media_id:
        where.append("d.media_id=?")
        params.append(str(media_id))
    else:
        where.append("f.backup_enabled=1 AND f.monitor_paused=0")
    if failed_only:
        where.append("d.ok=0")
    if query.strip():
        where.append("instr(lower(coalesce(v.title,'') || ' ' || d.bvid),lower(?))>0")
        params.append(query.strip())
    return [dict(row) for row in conn.execute(
        f"""SELECT d.*, v.title, v.cover_url, v.up_name, f.title AS folder, fv.state, fv.archived_at
            FROM download_log d JOIN favlist f ON f.media_id=d.media_id
            LEFT JOIN video v ON v.bvid=d.bvid
            LEFT JOIN favlist_video fv ON fv.media_id=d.media_id AND fv.bvid=d.bvid
            WHERE {' AND '.join(where)} ORDER BY d.id DESC LIMIT 100""", params)]


def preview_source(media_id: str, target: str) -> dict:
    """只读预览，匹配数按夹内 BV 去重，未匹配按可识别媒体文件计数。"""
    conn = open_db()
    try:
        folder = conn.execute("SELECT title FROM favlist WHERE media_id=?", (media_id,)).fetchone()
        if not folder:
            raise RuntimeError("找不到这个收藏夹，请刷新收藏夹列表。")
        target = store.normalize_source_path(target)
        if any(s["path"] == target for s in sources_for(conn, media_id)):
            raise ValueError("这个目录已是该收藏夹的备份来源。")
        videos = {v["bvid"]: v["title"] or v["bvid"] for v in store.videos_of(conn, media_id)}
    finally:
        conn.close()
    return backup.preview_source(target, videos) | {"media_id": media_id, "folder": folder["title"]}


def claim_source(media_id: str, target: str) -> dict:
    """认领一个只读备份目录并立刻盘点；盘点失败就把刚写的来源撤掉，不留半成品。"""
    cfg = config.load_config()
    root = str(config.backup_root(cfg) or "")
    conn = open_db()
    try:
        rows = [r for r in store.list_favlists(conn) if str(r["media_id"]) == str(media_id)]
        if not rows:
            raise RuntimeError("找不到这个收藏夹，先刷新收藏夹列表。")
        if not backup.source_readable(target):
            raise ValueError("无法读取这个目录，请检查磁盘连接和访问权限。")
        stats = backup.claim_source(conn, rows[0], root, target)
    finally:
        conn.close()
    return {"path": target, "stats": stats}


def unclaim_source(media_id: str, path: str) -> dict:
    cfg = config.load_config()
    root = str(config.backup_root(cfg) or "")
    conn = open_db()
    try:
        store.remove_external_source(conn, media_id, path)
        rows = [r for r in store.list_favlists(conn) if str(r["media_id"]) == str(media_id)]
        if rows:
            backup.refresh_inventory(conn, rows[0], root)
    finally:
        conn.close()
    return {"path": path}


# ---------------------------------------------------------------------------
# 设置 / 定时 / 工具 / 通知
# ---------------------------------------------------------------------------


def save_settings(values: dict, on_progress=None, *, keep=()) -> dict:
    cfg = config.load_config()
    # 单独保存时间且定时关闭时，不安装服务。启用后换目录要同步挂载依赖。
    root_changed = "backup_root" in values and values["backup_root"] != cfg.get("backup_root")
    if "schedule_enabled" in values or (cfg.get("schedule_enabled") and ("schedule_time" in values or root_changed)):
        cfg, status, failed = scheduler.apply_config(cfg, values, on_progress=on_progress)
        if failed:
            return {"cfg": cfg, "status": status, "schedule_failed": True}
    else:
        cfg.update(values)
        config.save_config(cfg)
        status = {}
    result = {"cfg": cfg, "status": status}
    if keep:
        # 登记随配置保存一起在任务锁内完成，以免新一轮备份先按空目录生成计划。
        try:
            conn = open_db()
            try:
                for mid, path in keep:
                    store.add_external_source(conn, mid, path, "原备份目录")
            finally:
                conn.close()
        except Exception as exc:  # noqa: BLE001
            result["source_error"] = exc_text(exc)
    return result


def schedule_status() -> dict:
    return scheduler.status(config.load_config())


def scheduled_round(on_progress=None, *, should_stop=None, on_event=None) -> dict:
    """手动触发一轮「定时任务」：和 systemd 调的 cli run-scheduled 走同一条流水线。"""
    cfg = config.load_config()
    client, _info = authed_client(cfg, on_progress)
    conn = open_db()
    try:
        if on_progress:
            on_progress("开始跑一轮定时任务…")
        return jobs.run_scheduled(
            cfg,
            conn=conn,
            client=client,
            on_progress=on_progress,
            should_stop=should_stop,
            on_event=on_event,
            lock=True,
        )
    except jobs.AlreadyRunning as exc:
        raise RuntimeError(f"另一轮扫描/备份正在进行：{exc}") from exc
    finally:
        conn.close()


def send_test_notify() -> dict:
    if not notify.available():
        return {"ok": False, "message": "这台机器没有可用的通知服务"}
    ok = notify.send("收藏夹守望", "这是一条测试通知：通知是通的。")
    return {"ok": ok, "message": "已发送" if ok else "发送失败"}


def check_tools() -> dict:
    cfg = config.load_config()
    root = str(config.backup_root(cfg) or "")
    result = {"root": root, "ffmpeg": downloader.find_ffmpeg() or ""}
    try:
        command = downloader.find_ytdlp(cfg)
        version = downloader.ytdlp_version(cfg)
    except Exception as exc:  # noqa: BLE001
        return dict(result, ok=False, message=exc_text(exc))
    if version.startswith("不可用"):
        return dict(result, ok=False, message=version)
    return dict(result, ok=True, command=command, version=version)


# ---------------------------------------------------------------------------
# 读库整形与纯格式化（不碰界面，测试直接断言）
# ---------------------------------------------------------------------------


def _cached_sources(conn, rows, media_id=None):
    root = config.backup_root(config.load_config())
    directories = backup.DirectoryMap(conn, root, rows)
    return {
        row["media_id"]: directories.sources(row["media_id"], cached=True)
        for row in rows if media_id is None or row["media_id"] == str(media_id)
    }


def favlist_rows(conn) -> list[dict]:
    rows = store.list_favlists(conn)
    sources = _cached_sources(conn, rows)
    coverage = store.coverage_by_favlist(conn, sources, include_archived=False)
    counts = store.counts_by_favlist(conn, sources)
    out = []
    for row in rows:
        mid = row["media_id"]
        out.append(
            {
                "media_id": mid,
                "title": row["title"],
                "attr": row["attr"],
                "cover_url": row["cover_url"],
                "selected": bool(row["selected"]),
                "backup_enabled": bool(row["backup_enabled"]),
                "last_scan_at": row["last_scan_at"],
                "last_ok_at": row["last_ok_at"],
                "scopes": [src["path"] for src in sources[mid]],
                "counts": counts[mid],
                "backup": store.coverage_stats(coverage[mid]),
            }
        )
    return out


MODE_LABELS = {"manual": "仅手动管理", "watch": "仅监控", "backup": "监控并备份",
               "legacy": "旧设置 · 仅备份", "paused": "已暂停"}


def folder_mode(row) -> str:
    if dict(row).get("monitor_paused"):
        return "paused"
    if row["selected"]:
        return "backup" if row["backup_enabled"] else "watch"
    return "legacy" if row["backup_enabled"] else "manual"


def check_local(media_id=None, on_progress=None):
    root = config.backup_root(config.load_config())
    conn = open_db()
    try:
        rows = store.list_favlists(conn)
        dirs = backup.DirectoryMap(conn, root, rows)
        checked = offline = 0
        for row in rows:
            mid = row["media_id"]
            if media_id and mid != str(media_id):
                continue
            if on_progress:
                on_progress(f"正在检查本地备份 · {row['title']}")
            sources = dirs.sources(mid)
            if sources:
                result = backup.refresh_inventory(conn, row, root, sources=sources)
                offline += len(result["unreadable"])
                checked += 1
        return {"checked": checked, "offline": offline}
    finally:
        conn.close()


def collect_videos(conn, media_id: str | None) -> list[dict]:
    """页面只读最近盘点。账本用于下载去重，不能证明本地文件完整。"""
    videos = store.videos_of(conn, media_id, with_downloads=True)
    return annotate_backups(conn, videos, media_id)


def annotate_backups(conn, videos, media_id=None):
    folders = store.list_favlists(conn)
    sources = _cached_sources(conn, folders, media_id)
    needed = {v["media_id"] for v in videos}
    sources = {mid: src for mid, src in sources.items() if mid in needed}
    offline = {
        r["media_id"] for r in folders if r["offline_sources"] and
        set(json.loads(r["offline_sources"])).intersection(src["path"] for src in sources.get(r["media_id"], []))
    }
    coverage = store.coverage_by_favlist(conn, sources)
    for video in videos:
        mid = video["media_id"]
        entry = coverage.get(mid, {}).get(video["bvid"], {})
        video["backup_partial"] = bool(entry.get("partial"))
        if mid in offline:
            status = "offline"
        elif entry.get("complete"):
            status = "backed_up"
        elif video["backup_partial"]:
            status = "incomplete"
        elif entry:
            status = "verify"
        else:
            status = "none"
        video["backup_status"] = status
        video["backed_up"] = status == "backed_up"
    return videos


def scan_summary(result: dict) -> str:
    parts = [f"已扫描 {result.get('favlists', 0)} 个收藏夹"]
    for key, label in (("added", "新增"), ("invalidated", "失效"), ("departed", "移出"), ("archived", "自动归档")):
        if result.get(key):
            parts.append(f"{label} {result[key]} 条")
    if result.get("errors"):
        parts.append(f"{len(result['errors'])} 个失败")
    if result.get("skipped"):
        parts.append(f"{len(result['skipped'])} 个未扫描")
    if result.get("exported"):
        parts.append(f"导出 {result['exported']} 份快照")
    if result.get("export_error"):
        parts.append(f"导出快照失败：{result['export_error']}")
    return "，".join(parts)


def scheduled_message(summary: dict) -> str:
    changed = summary.get("events", len(summary.get("changed") or []))
    text = summary.get("message") or "跑完一轮"
    return (
        f"{text}\n扫描 {summary.get('scanned', 0)} 个夹，变化 {changed} 条，"
        f"备份 {summary.get('backed_up', 0)} 条，失败 {summary.get('failed', 0)} 条。"
    )


def tools_report(result: dict) -> str:
    if not result.get("ok"):
        return f"没找到 yt-dlp：{result.get('message')}"
    text = f"yt-dlp：{result.get('version')}\n命令：{' '.join(result.get('command') or [])}"
    text += "\nffmpeg：" + (result.get("ffmpeg") or "没找到（音视频两条轨要合并，缺它会下载失败）")
    root = result.get("root") or ""
    if root:
        from pathlib import Path

        text += f"\n备份目录：{root}（{'存在' if Path(root).is_dir() else '还没创建'}）"
    else:
        text += "\n备份目录：还没设置"
    return text
