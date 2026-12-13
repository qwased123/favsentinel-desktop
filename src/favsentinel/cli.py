"""命令行入口。

无参数时启动独立桌面窗口。
    favsentinel
其余子命令是给 cron / systemd 用户和排查用的。
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import traceback
from pathlib import Path

from . import __version__, api, applog, backup, config, downloader, jobs, notify, scan, scheduler, store


def _client() -> api.Client:
    cfg = config.load_config()
    creds = config.load_credentials()
    limiter = api.RateLimiter(config.request_interval(cfg))
    # 封面在静态图 CDN 上：独立轻节流，不跟接口共享风控惩罚
    return api.Client(
        creds.get("cookies") or {},
        limiter=limiter,
        image_limiter=api.RateLimiter(0.15, 0.1),
    )


_OPEN_CONNS: list = []


def _open_db():
    config.ensure_dirs()
    conn = store.connect(config.db_path())
    try:
        store.init_db(conn)
    except Exception:
        conn.close()  # 初始化失败时连接还没进收尾清单
        raise
    # 子命令可能提前 return/抛异常；由 main 统一收尾（测试注入的连接不进这里）
    _OPEN_CONNS.append(conn)
    return conn


def _close_db_conns() -> None:
    while _OPEN_CONNS:
        conn = _OPEN_CONNS.pop()
        try:
            conn.close()
        except Exception:  # noqa: BLE001 - 收尾失败不该盖住真正的错误
            pass


def cmd_desktop(args) -> int:
    # Linux 没有图形会话时 Qt 会直接 SIGABRT（rc=134 还留 core dump），启动前先看环境；
    # Windows / macOS 不使用 DISPLAY / WAYLAND_DISPLAY。
    if sys.platform.startswith("linux") and not (
        os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")
    ):
        print(
            "这台机器没有图形会话，桌面窗口起不来；用 backup、scan 这些子命令，或接上显示器再试。",
            file=sys.stderr,
        )
        return 2
    try:
        from .desktop import run
    except ModuleNotFoundError as exc:
        if exc.name and exc.name.split('.')[0] in {'PySide6', 'qrcode', 'png'}:
            print('缺少桌面组件。源码环境请安装 pip install -e ".[desktop]"，或使用完整桌面分发包。', file=sys.stderr)
            return 2
        raise
    return run()


def cmd_scan(args) -> int:
    conn = _open_db()
    cfg = config.load_config()
    client = _client()
    # --json 时 stdout 只留 JSON，其余人类可读的行都去 stderr（脚本拿 stdout 直接 json.loads）
    human = sys.stderr if args.json else sys.stdout
    try:
        info = client.nav()
    except api.ApiError as exc:
        if exc.code in api.RISK_CODES:
            msg = "登录状态检查遇到风控，本轮扫描已中止"
            print(f"✗ {msg}", file=sys.stderr)
            if args.json:
                print(json.dumps({"error": msg, "aborted": "risk"}, ensure_ascii=False))
            return 1
        # 网络错误不等于登录过期：照常扫，让每个夹自己报可读性
        print(f"  ⚠ 登录状态没检查成功（{exc}），继续扫描", file=human)
    else:
        if info.get("is_login") is False:
            msg = "登录已过期，先在桌面窗口里重新扫码登录。"
            print(f"✗ {msg}", file=sys.stderr)
            if args.json:
                print(json.dumps({"error": msg, "login_required": True}, ensure_ascii=False, indent=2))
            return 1

    if not args.all:
        rows = store.list_favlists(conn, selected_only=True)
        if not rows:
            print("还没有勾选任何收藏夹。先在桌面窗口里勾选。", file=sys.stderr)
            return 2

    def progress(msg: str) -> None:
        print(f"  · {msg}", file=human, flush=True)

    # scan_all(None) 的语义是「只扫勾了守望的夹」（桌面端 _start_scan(None) 依赖它，别改），
    # 所以 --all 在这里显式给出全部 media_id，而不是传 None（传 None 只扫勾选的）。
    media_ids = [
        r["media_id"]
        for r in store.list_favlists(conn, selected_only=not args.all)
    ]
    result = scan.scan_all(
        conn,
        client,
        media_ids=media_ids,
        verify_budget=config.verify_budget(cfg),
        on_progress=progress,
        covers=bool(cfg.get("covers", True)),
    )
    for mid, stats in result.items():
        row = conn.execute("SELECT title FROM favlist WHERE media_id=?", (str(mid),)).fetchone()
        title = row["title"] if row else mid
        if stats.get("aborted") == "risk":
            print(f"✗ {title}: 遇到风控，本轮扫描已中止", file=human)
        elif "error" in stats:
            print(f"✗ {title}: {stats['error']}", file=human)
        else:
            c = stats.get("counts") or {}
            print(
                f"✓ {title}: 共 {c.get('total', 0)}，正常 {c.get('present', 0)}，"
                f"失效 {c.get('unavailable', 0)}，取消收藏 {c.get('removed', 0)}，待核实 {c.get('missing', 0)}",
                file=human,
            )
    try:
        # 只读快照写不进去（盘没挂/只读）不该让整轮扫描作废，和 jobs 的口径一致
        scan.export_all(conn, str(config.backup_root(cfg) or ""))
    except Exception as exc:  # noqa: BLE001
        print(f"  ⚠ 导出只读快照失败（不影响扫描结果）：{exc}", file=human)
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    if any(stats.get("aborted") == "risk" for stats in result.values()):
        return 1
    failed = sum(1 for stats in result.values() if "error" in stats)
    # 一个夹都没扫成功才退非零：脚本据此判断这一轮是不是废了（部分失败仍算跑过）
    return 1 if result and failed == len(result) else 0


def cmd_overview(args) -> int:
    conn = _open_db()
    for row in store.list_favlists(conn):
        c = store.counts(conn, row["media_id"])
        mark = "✓" if row["selected"] else " "
        print(
            f"[{mark}] {row['title']}  ({row['media_id']})  "
            f"共 {c['total']} / 失效 {c['unavailable']} / 取消 {c['removed']} / 待核实 {c['missing']}"
            f"  上次扫描：{row['last_scan_at'] or '从未'}"
        )
    return 0


def cmd_changes(args) -> int:
    conn = _open_db()
    for e in store.recent_events(conn, limit=args.limit):
        print(f"{e['at']}  {e['from_state']} → {e['to_state']}  {e['bvid']}  {e['title'] or ''}")
    return 0


def cmd_plan(args) -> int:
    conn = _open_db()
    cfg = config.load_config()
    only = not args.all
    # --json 时 stdout 只留 JSON，人类可读的行去 stderr
    human = sys.stderr if args.json else sys.stdout
    result = backup.plan_all(conn, str(config.backup_root(cfg) or ""), only_backup_enabled=only)
    for f in result["favlists"]:
        c = f["counts"]
        flag = "备份" if f["backup_enabled"] else "守望"
        print(
            f"[{flag}] {f['title']}  共 {c['in_favlist']}，已备份 {c['backed_up']}（有文件 {c['with_file']}，"
            f"{backup.human_size(c['bytes'])}），待下载 {c['to_download']}，"
            f"失效且未备份 {c['lost_unbacked']}",
            file=human,
        )
        for src in f["sources"]:
            kind = "自有" if src["writable"] else "认领（只读）"
            print(f"      来源[{kind}] {src['path']}", file=human)
        for w in f["warnings"]:
            # source_unreadable 没有条数（它讲的是目录，不是视频），别硬取 count 把 plan 带崩
            tail = f"（{w['count']} 条）" if w.get("count") is not None else ""
            print(f"      ⚠ {w['message']}{tail}", file=human)
        if args.list_items:
            for it in f["to_download"]:
                print(f"        · 待下载 {it['bvid']}  {it['title'] or ''}", file=human)
            for it in f["lost"]:
                print(f"        · 已失效且无备份 {it['bvid']}  {it['title'] or ''}", file=human)
    t = result["totals"]
    print(
        f"\n合计：待下载 {t['to_download']} 条，已备份 {t['backed_up']} 条"
        f"（{backup.human_size(t['bytes'])}），失效且无备份 {t['lost_unbacked']} 条",
        file=human,
    )
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


def cmd_backup(args) -> int:
    conn = _open_db()
    cfg = config.load_config()
    human = sys.stderr if args.json else sys.stdout

    def on_event(kw):
        msg = kw.get("message")
        if msg:
            print(f"  · {msg}", file=human, flush=True)

    print(f"yt-dlp：{downloader.ytdlp_version(cfg)}", file=human)
    summary = downloader.run_backup(
        conn, cfg, [args.media_id] if args.media_id else None, on_event=on_event
    )
    print(summary["message"], file=human)
    for f in summary.get("failures", []):
        print(f"  ✗ {f['bvid']} {f['title'] or ''} —— {f['error']}", file=human)
    if args.json:
        print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0 if summary["ok"] else 1


def _require_favlist(conn, media_id):
    row = conn.execute("SELECT * FROM favlist WHERE media_id=?", (str(media_id),)).fetchone()
    if row is None:
        print(f"收藏夹 {media_id} 不在库里，先跑一次 scan / 刷新一次列表", file=sys.stderr)
    return row


def cmd_backup_on(args) -> int:
    conn = _open_db()
    if _require_favlist(conn, args.media_id) is None:
        return 2
    store.set_backup_enabled(conn, args.media_id, True)
    print(f"已把 {args.media_id} 标为「要下载备份」")
    return 0


def cmd_backup_off(args) -> int:
    conn = _open_db()
    if _require_favlist(conn, args.media_id) is None:
        return 2
    store.set_backup_enabled(conn, args.media_id, False)
    print(f"已把 {args.media_id} 标为「只守望、不下载」")
    return 0


def cmd_source(args) -> int:
    conn = _open_db()
    root = str(config.backup_root(config.load_config()) or "")
    if args.action == "add":
        # 先确认夹在库里再写：以前先写后查，夹不存在会留下一条悬空认领
        row = _require_favlist(conn, args.media_id)
        if row is None:
            return 2
        # 只认领真实存在的目录：认领一个 .mp4 或已删掉的路径只会让盘点永远空着，还报「已认领」
        if not Path(args.path).expanduser().is_dir():
            print(f"✗ 要认领的路径不存在或不是目录：{args.path}", file=sys.stderr)
            return 2
        stats = backup.claim_source(conn, row, root, args.path, note=args.note or "")
        print(f"已认领（只读）：{args.path}")
        print(f"盘点结果：{stats.get('records', 0)} 个文件，来源 {stats.get('dirs', 0)} 个")
        for src in stats.get("unreadable") or []:
            print(f"  ⚠ 来源读不到，已保留上次盘点：{src['path']}")
    else:
        store.remove_external_source(conn, args.media_id, args.path)
        row = conn.execute("SELECT * FROM favlist WHERE media_id=?", (str(args.media_id),)).fetchone()
        if row is not None:
            backup.refresh_inventory(conn, row, root)
        print(f"已解除认领：{args.path}")
    return 0


def cmd_run_scheduled(args) -> int:
    """systemd timer 调起的入口：扫描 + 补备份 + 可能弹通知。"""
    human = sys.stderr if args.json else sys.stdout
    try:
        summary = jobs.run_scheduled(
            on_progress=lambda msg: print(f"  · {msg}", file=human, flush=True),
            lock=not args.no_lock,
        )
    except jobs.AlreadyRunning as exc:
        # 手动任务优先：定时扫描撞上正在跑的手动扫描/备份，这轮直接跳过
        print(f"  · 跳过：{exc}", file=human, flush=True)
        if args.json:
            # --json 时 stdout 必须能整体解析，跳过也得给一份
            print(json.dumps({"skipped": str(exc)}, ensure_ascii=False))
        return 0
    if args.json:
        print(json.dumps(summary, ensure_ascii=False, indent=2))
    if any(summary.get(key) for key in ("login_required", "aborted", "stopped", "backup_error")):
        # 中止或整段备份没能执行时，systemd 也需要知道。
        return 1
    # 一个夹都没扫描成功才退非零：部分夹读不到不算整轮失败（否则 systemd 每晚记一次 failed）
    scanned = summary.get("scanned") or 0
    failed = summary.get("scan_failed") or 0
    return 1 if scanned and failed >= scanned else 0


def cmd_schedule(args) -> int:
    cfg = config.load_config()
    action = args.action
    try:
        if action == "on":
            # 先解析再存：坏时间既不能存进配置，也不能拿默认 00:00 顶替
            hour, minute = scheduler.parse_time(
                args.time or cfg.get("schedule_time") or scheduler.DEFAULT_TIME
            )
            cfg, info, failed = scheduler.apply_config(
                cfg,
                {
                    "schedule_enabled": True,
                    "schedule_time": scheduler.format_time(hour, minute),
                },
            )
            # sync 只写单元文本；装/启用失败时以前照样退 0 并显示「已开启」，用户以为开好了
            if failed:
                print(f"✗ 定时扫描没开成：{info.get('message') or '单元没装上或没启用'}", file=sys.stderr)
                return 1
        elif action == "off":
            cfg, info, failed = scheduler.apply_config(cfg, {"schedule_enabled": False})
            if failed:
                print("✗ 定时扫描没关掉：单元文件还在", file=sys.stderr)
                return 1
        else:  # show
            info = scheduler.status(cfg)
    except scheduler.ScheduleError as exc:
        print(f"✗ {exc}", file=sys.stderr)
        return 2

    # 别再用 status() 覆盖 sync() 的结果：装失败时 status 会说「没装」，但用户更要看的是原因
    if args.json:
        print(json.dumps(info, ensure_ascii=False, indent=2))
        return 0

    def _flag(value) -> str:
        # 未安装时 enabled / active 是 None，以前直接印出「None」
        return "是" if value else ("否" if value is not None else "未安装")

    # 按 systemd 的实际状态说，不按配置：配置开了但单元没启用时不能骗人说已开启
    if info.get("enabled"):
        state = "已开启" if info.get("active") else "已启用但未在计时"
    else:
        state = "已关闭"
    # info["time"] 是校验过的；配置里的时间非法时 status 留空，别把原文当成生效时间
    day_time = info.get("time") or "配置里的时间无效，未采用"
    print(f"常驻定时扫描：{state}（每天 {day_time}）")
    if info.get("message"):
        print(f"状态：{info['message']}")
    backend_label = "Windows 任务计划程序可用" if sys.platform == "win32" else "systemd 用户服务可用"
    print(f"{backend_label}：{'是' if info.get('available') else '否'}")
    print(
        f"单元已安装：{'是' if info.get('installed') else '否'}；"
        f"已启用：{_flag(info.get('enabled'))}；正在计时：{_flag(info.get('active'))}"
    )
    if info.get("next"):
        print(f"下次运行：{info['next']}")
    if info.get("last"):
        print(f"上次运行：{info['last']}")
    print(f"单元目录：{info.get('unit_dir')}")
    last = jobs.read_last_run()
    if last:
        print(f"上一轮结果：{last.get('finished', '?')} —— {last.get('message', '')}")
    return 0


def cmd_notify_test(args) -> int:
    if not notify.available():
        msg = (
            "✗ 没有可用的 Windows 通知组件"
            if sys.platform == "win32"
            else "✗ 没找到 notify-send（这台机器没有桌面通知）"
        )
        print(msg, file=sys.stderr)
        return 2
    ok = notify.send("收藏夹守望：通知测试", "如果你看到这条，说明桌面通知能用。")
    print("✓ 已发出桌面通知" if ok else "✗ 没发出去（可能当前没有图形会话）")
    return 0 if ok else 1


def cmd_paths(args) -> int:
    cfg = config.load_config()
    print(f"配置目录 ：{config.config_dir()}")
    print(f"配置文件 ：{config.config_path()}")
    print(f"凭据文件 ：{config.credentials_path()}")
    print(f"状态库   ：{config.db_path()}")
    print(f"应用日志 ：{applog.app_log_path()}")
    print(f"备份根目录：{cfg.get('backup_root') or '（未设置）'}")
    return 0


def _configure_stdio() -> None:
    """Windows 下统一 UTF-8 输出，并兼容 PyInstaller --windowed 无控制台（stdout/stderr 为 None）。"""
    for name in ("stdout", "stderr"):
        stream = getattr(sys, name, None)
        if stream is None:
            try:
                setattr(sys, name, open(os.devnull, "w", encoding="utf-8"))
            except OSError:
                pass
        elif hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                pass


def main(argv: list[str] | None = None) -> int:
    _configure_stdio()
    applog.setup_app_logging()
    argv = list(sys.argv[1:] if argv is None else argv)
    # --debug 写在子命令后面也认（argparse 的全局开关本只能放在子命令前面）
    debug = "--debug" in argv
    argv = [arg for arg in argv if arg != "--debug"]
    parser = argparse.ArgumentParser(prog="favsentinel", description="收藏夹守望 —— B 站收藏夹备份 + 失效守望")
    parser.add_argument("--version", action="version", version=f"favsentinel {__version__}")
    parser.add_argument("--debug", action="store_true", help="出错时打印完整错误栈")
    sub = parser.add_subparsers(dest="cmd")

    sub.add_parser("desktop", help="启动独立桌面窗口（默认）").set_defaults(func=cmd_desktop)

    p = sub.add_parser("scan", help="立刻扫描一次")
    p.add_argument("--all", action="store_true", help="扫全部收藏夹（默认只扫勾选的）")
    p.add_argument("--json", action="store_true", help="额外输出 JSON")
    p.set_defaults(func=cmd_scan)

    sub.add_parser("overview", help="在终端列出收藏夹状态").set_defaults(func=cmd_overview)

    p = sub.add_parser("run-scheduled", help="跑一轮定时任务（扫描 + 补备份 + 通知）")
    p.add_argument("--json", action="store_true")
    p.add_argument("--no-lock", action="store_true", help="不检查是否已有任务在跑（排查用）")
    p.set_defaults(func=cmd_run_scheduled)

    p = sub.add_parser("schedule", help="常驻定时扫描：开 / 关 / 看")
    p.add_argument("action", nargs="?", choices=["show", "on", "off"], default="show")
    p.add_argument("time", nargs="?", help="时刻，如 00:00 或 23:30（默认 00:00）")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_schedule)

    sub.add_parser("notify-test", help="试一下桌面通知能不能弹").set_defaults(func=cmd_notify_test)

    p = sub.add_parser("changes", help="列出最近的状态变化")
    p.add_argument("--limit", type=int, default=50)
    p.set_defaults(func=cmd_changes)

    p = sub.add_parser("plan", help="看看哪些已备份、哪些还要下（默认只看勾了备份的夹）")
    p.add_argument("--all", action="store_true", help="所有收藏夹都算（不只勾了备份的）")
    p.add_argument("--list-items", action="store_true", help="逐条列出 BV 号")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_plan)

    p = sub.add_parser("backup", help="立刻把未备份的视频下下来")
    p.add_argument("--media-id", help="只备份这一个收藏夹")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_backup)

    p = sub.add_parser("backup-on", help="把某个收藏夹标为「要下载备份」")
    p.add_argument("media_id")
    p.set_defaults(func=cmd_backup_on)

    p = sub.add_parser("backup-off", help="把某个收藏夹标为「只守望、不下载」")
    p.add_argument("media_id")
    p.set_defaults(func=cmd_backup_off)

    p = sub.add_parser("source", help="认领 / 解除一个只读的外部备份目录")
    p.add_argument("action", choices=["add", "remove"])
    p.add_argument("media_id")
    p.add_argument("path")
    p.add_argument("--note", default="")
    p.set_defaults(func=cmd_source)

    sub.add_parser("paths", help="显示各文件的存放位置").set_defaults(func=cmd_paths)

    args = parser.parse_args(argv)
    if not getattr(args, "func", None):
        args = parser.parse_args(["desktop"])
    args.debug = debug
    try:
        if args.func in (cmd_scan, cmd_plan, cmd_backup, cmd_source):
            with jobs.exclusive_run():
                return args.func(args)
        return args.func(args)
    except jobs.AlreadyRunning as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except Exception as exc:  # 统一兜底：记录到 app.log 并给用户可读报错
        logging.getLogger("favsentinel.cli").exception("命令执行失败")
        if args.debug:
            traceback.print_exc()
        print(f"✗ {exc}", file=sys.stderr)
        if not args.debug:
            print("（加 --debug 可以看到完整的错误栈）", file=sys.stderr)
        return 1
    finally:
        _close_db_conns()


if __name__ == "__main__":  # 支持 python -m favsentinel.cli desktop
    sys.exit(main())
