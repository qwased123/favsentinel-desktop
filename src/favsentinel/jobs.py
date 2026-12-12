"""常驻定时任务的本体：扫一遍 → 补齐备份 → 有变化就弹通知。

由 `favsentinel run-scheduled` 调起（systemd 用户 timer 触发，见 scheduler.py），
也可以手动跑来做排查。规矩（用户拍板）：
- 报告里永远显示全量，但**只在状态发生变化 / 真下到了新视频时才弹通知**；
- 「待核实（missing）」不弹——一次网络抖动不该刷出几百条提醒。
"""

from __future__ import annotations

import fcntl
import json
import logging
import os
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

from . import api, backup, config, downloader, notify, scan, store
from .fileutil import atomic_write_text

log = logging.getLogger(__name__)

STATE_FILES = {"unavailable": "已失效", "removed": "已取消收藏"}


class AlreadyRunning(RuntimeError):
    """上一轮还没跑完。"""


def last_run_path() -> Path:
    return config.config_dir() / "last_run.json"


@contextmanager
def exclusive_run(lock_path: str | os.PathLike | None = None):
    """同一时间只允许一个扫描/备份在跑（手动点和定时撞上时，后来者直接退出）。"""
    path = Path(lock_path) if lock_path else config.config_dir() / "run.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    # 先拿锁再截断写 PID：抢锁失败的一方不能把正在跑的那轮的 PID 清掉
    fh = open(path, "a+", encoding="utf-8")
    try:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise AlreadyRunning("上一次扫描/备份还没跑完，这轮先跳过") from exc
        fh.seek(0)
        fh.truncate()
        fh.write(str(os.getpid()))
        fh.flush()
        yield fh
    finally:
        try:
            fcntl.flock(fh, fcntl.LOCK_UN)
        finally:
            fh.close()


def active_round() -> dict:
    """读取由独立定时进程发布的本轮进度。异常退出后锁释放，旧进度即失效。"""
    try:
        with (config.config_dir() / "run.lock").open(encoding="utf-8") as fh:
            marker = fh.read(128).split()
            if len(marker) != 2 or marker[0] != "scheduled":
                return {}
            try:
                fcntl.flock(fh, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                data = json.loads((config.config_dir() / "running.json").read_text(encoding="utf-8"))
                if isinstance(data, dict) and data.get("id") == marker[1]:
                    return data
    except (OSError, ValueError):
        pass
    return {}


def request_round_stop(run_id: str) -> bool:
    if not run_id or active_round().get("id") != run_id:
        return False
    atomic_write_text(config.config_dir() / "stop-request", run_id)
    return True


class _ScheduledProgress:
    """每轮使用新 ID，上一轮迟到的停止请求不能误停下一轮。"""

    def __init__(self, fh):
        self.uid = uuid.uuid4().hex
        self.last = 0.0
        self.root = config.config_dir()
        self.report({})
        fh.seek(0)
        fh.truncate()
        fh.write("scheduled " + self.uid)
        fh.flush()

    def stopped(self):
        try:
            return (self.root / "stop-request").read_text(encoding="utf-8") == self.uid
        except (OSError, UnicodeError):
            return False

    def report(self, event):
        now = time.monotonic()
        if event.get("percent") is not None and now - self.last < 0.5:
            return
        self.last = now
        data = {k: event[k] for k in ("total", "done", "percent") if k in event}
        try:
            atomic_write_text(self.root / "running.json", json.dumps(dict(data, id=self.uid)))
        except OSError:
            pass  # 进度显示异常不应导致这一轮扫描失败


def read_last_run() -> dict:
    p = last_run_path()
    if not p.exists():
        return {}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (ValueError, OSError):
        return {}
    return data if isinstance(data, dict) else {}


def write_last_run(summary: dict) -> None:
    config.ensure_dirs()
    atomic_write_text(
        last_run_path(), json.dumps(summary, ensure_ascii=False, indent=2), durable=True
    )


def build_notification(summary: dict) -> tuple[str, str] | None:
    """按汇总拼通知文案；没什么可说的就返回 None。"""
    changed = summary.get("changed") or []
    backed = summary.get("backed_up") or 0
    failed = summary.get("failed") or 0
    disabled = summary.get("disabled") or []
    if not changed and not backed and not failed and not disabled:
        return None

    lines: list[str] = []
    for favlist in disabled:
        lines.append(f"连续 3 轮读不到，已暂停监控：{favlist}")
    if changed:
        by_state: dict[str, int] = {}
        for e in changed:
            by_state[e["to_state"]] = by_state.get(e["to_state"], 0) + 1
        headline = "、".join(f"{STATE_FILES.get(k, k)} {v} 个" for k, v in by_state.items())
        lines.append(headline)
        by_fav: dict[str, int] = {}
        for e in changed:
            key = e.get("favlist_title") or "未命名收藏夹"
            by_fav[key] = by_fav.get(key, 0) + 1
        if len(by_fav) > 1:  # 只有一条变化时分组纯属啰嗦
            lines.append("　按夹：" + " · ".join(f"{k} {v} 个" for k, v in by_fav.items()))
        for e in changed[:5]:
            where = e.get("favlist_title") or ""
            title = e.get("title") or e.get("bvid") or ""
            lines.append(f"　· {title}（{where}）" if where else f"　· {title}")
        if len(changed) > 5:
            lines.append(f"　… 还有 {len(changed) - 5} 条，详见桌面窗口的「变化」页")
        total = summary.get("events") or len(changed)
        if total > len(changed):
            lines.append(f"　共 {total} 条变化，剩下 {total - len(changed)} 条下一轮再提醒")
    if backed:
        lines.append(f"新备份 {backed} 个视频")
    if failed:
        lines.append(f"备份失败 {failed} 个")

    first = lines[0]
    title = first if first.startswith(("已失效", "已取消")) else "收藏夹守望：" + first
    if len(title) > 60:
        title = title[:57] + "…"
    body = "\n".join(lines[1:]) or title
    return title, body


def _auto_backup(conn, cfg: dict, media_ids: list[str], summary: dict, emit, on_event=None, should_stop=None) -> None:
    """只补已核实的守望夹和仅勾了备份的夹，盘点失败也保留扫描结果。"""
    if not media_ids:
        return
    root = config.backup_root(cfg)
    if not root:
        summary["message"] = _append(summary["message"], "还没设置备份目录，跳过下载")
        return
    try:
        plan = backup.plan_all(conn, str(root), only_backup_enabled=True, media_ids=media_ids)
    except Exception as exc:
        log.exception("定时盘点失败")
        summary["backup_error"] = f"备份盘点失败：{exc}"
        return

    unreadable = sum(
        w.get("kind") == "source_unreadable"
        for fav in plan.get("favlists") or []
        for w in fav.get("warnings") or []
    )
    if unreadable:
        summary["source_unreadable"] = unreadable
    todo = plan["totals"]["to_download"]
    if not todo:
        return
    emit(f"待下载 {todo} 个视频")

    def relay(kw):
        if on_event:
            on_event(kw)
        if kw.get("message"):
            emit(kw["message"])

    # 下载器会自行盘点未传计划的夹，因此还要显式限定下载目标。
    prepared = {str(f["media_id"]): f for f in plan["favlists"]}
    try:
        res = downloader.run_backup(
            conn, cfg, media_ids=list(prepared), on_event=relay, plan=prepared,
            **({"should_stop": should_stop} if should_stop else {}),
        )
    except downloader.DownloadError as exc:
        summary["backup_error"] = f"下载没跑成：{exc}"
        log.warning("定时下载失败：%s", exc)
        return
    except Exception as exc:
        summary["backup_error"] = f"下载异常：{exc}"
        log.exception("定时下载异常")
        return
    summary["backed_up"] = res.get("done", 0)
    summary["failed"] = res.get("failed", 0)
    if res.get("stopped"):
        summary["stopped"] = True
        summary["stop_reason"] = res.get("stop_reason") or "备份中途停止"
        summary["message"] = _append(
            summary["message"],
            f"{summary['stop_reason']}（计划 {todo} 个，成功 {summary['backed_up']} 个，"
            f"失败 {summary['failed']} 个）",
        )


def run_scheduled(
    cfg: dict | None = None,
    *,
    conn=None,
    client=None,
    on_progress=None,
    notify_fn=None,
    on_event=None,
    should_stop=None,
    auto_backup: bool | None = None,
    lock: bool = True,
) -> dict:
    """跑一轮：扫描勾选的夹 → 给勾了备份的夹补下 → 有变化弹通知。

    参数里的 conn / client / notify_fn 是为了测试能注入替身。
    """
    cfg = cfg if cfg is not None else config.load_config()
    emit = on_progress or (lambda msg: None)
    push = notify_fn if notify_fn is not None else notify.send
    if auto_backup is None:
        auto_backup = bool(cfg.get("auto_backup", True))

    started = time.time()
    summary: dict = {
        "started": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(started)),
        "scanned": 0,
        "scan_failed": 0,
        "changed": [],
        "backed_up": 0,
        "failed": 0,
        "events": 0,
        "notified": False,
        "message": "",
    }

    @contextmanager
    def _no_lock():
        yield

    with (exclusive_run() if lock else _no_lock()) as fh:
        if fh is not None and should_stop is None and on_event is None:
            progress = _ScheduledProgress(fh)
            should_stop = progress.stopped
            on_event = progress.report
        own_conn = conn is None
        if own_conn:
            config.ensure_dirs()
            conn = store.connect(config.db_path())
            try:
                store.init_db(conn)
            except Exception:
                conn.close()  # 初始化失败时还没进下面的 finally
                raise

        try:
            # 按开跑时的开关判断「只备份」，本轮扫描失败而自动停用的夹不能按旧名单下载。
            folders = store.list_favlists(conn)
            rows = [r for r in folders if r["selected"]]
            backup_rows = [r for r in folders if r["backup_enabled"] and not r["monitor_paused"]]
            if not rows and not backup_rows:
                summary["message"] = "没有需要定时处理的收藏夹，请在「管理收藏夹」中选择管理方式"
                emit(summary["message"])
                _finish(summary, started)
                return summary

            result: dict = {}
            if not rows:
                emit("本轮仅处理旧设置中的自动备份")
            else:
                if client is None:
                    creds = config.load_credentials()
                    cookies = (creds or {}).get("cookies") or {}
                    if not cookies:
                        summary["message"] = "还没登录，先在桌面窗口里扫码登录"
                        summary["login_required"] = True
                        emit(summary["message"])
                        _finish(summary, started)
                        return summary
                    limiter = api.RateLimiter(config.request_interval(cfg))
                    # 封面在静态图 CDN 上：单独一个轻节流器，不跟接口共享风控惩罚
                    client = api.Client(
                        cookies, limiter=limiter, image_limiter=api.RateLimiter(0.15, 0.1)
                    )
                    try:
                        nav = client.nav()
                    except api.ApiError as exc:
                        # 风控要立即停。普通网络错误不代表凭据过期，仍让每个夹自己报可读性。
                        summary["login_check_error"] = str(exc)
                        if exc.code in api.RISK_CODES:
                            summary["aborted"] = "risk"
                        else:
                            emit(f"登录状态没检查成功（{exc}），先继续扫描")
                            log.warning("登录状态检查失败：%s", exc)
                    else:
                        if nav.get("is_login") is False:
                            summary["message"] = "登录已过期，先在桌面窗口里重新扫码登录"
                            summary["login_required"] = True
                            emit(summary["message"])
                            if bool(cfg.get("notify", True)):
                                summary["notified"] = bool(
                                    push("收藏夹守望：登录已过期", summary["message"])
                                )
                            _finish(summary, started)
                            return summary

                if not summary.get("aborted"):
                    emit(f"开始扫描 {len(rows)} 个收藏夹")
                    result = scan.scan_all(
                        conn,
                        client,
                        media_ids=[r["media_id"] for r in rows],
                        verify_budget=config.verify_budget(cfg),
                        on_progress=emit,
                        **({"should_stop": should_stop} if should_stop else {}),
                        covers=bool(cfg.get("covers", True)),
                    )
                summary["scanned"] = len(result)
                errors = [
                    str(stats.get("error") or "遇到风控")
                    for stats in result.values() if "error" in stats or stats.get("aborted")
                ]
                summary["scan_failed"] = len(errors)
                if summary.get("aborted") or any(s.get("aborted") == "risk" for s in result.values()):
                    summary["aborted"] = "risk"
                    summary["scan_skipped"] = len(rows) - len(result)
                    summary["message"] = "遇到风控，本轮已中止"
                    if summary["scan_skipped"]:
                        summary["message"] += f"，{summary['scan_skipped']} 个夹未扫描"
                    if auto_backup and backup_rows:
                        summary["message"] += "，已跳过备份"
                elif result and len(errors) == len(result):
                    # 整轮一个夹都没读到，必须明确报告并让命令行退非零。
                    summary["message"] = f"扫描全失败（{len(result)} 个夹）：{errors[0]}"
                    emit(summary["message"])
                disabled = store.just_disabled(conn, result)
                if disabled:
                    summary["disabled"] = [r["title"] for r in disabled]
                    emit("连续读不到，已暂停监控：" + "、".join(summary["disabled"]))
                root = config.backup_root(cfg)
                if root and result:
                    try:
                        scan.export_all(conn, str(root))
                    except Exception as exc:  # noqa: BLE001 - 只读快照写不进去不该让整轮扫描作废
                        log.warning("导出只读快照失败：%s", exc)
                        emit(f"导出快照失败（不影响扫描结果）：{exc}")

            # 通知只关心失效/取消这两类；恢复成 present 的事件不需要弹，也不能算进「还有几条」
            notify_states = ("unavailable", "removed")
            events = store.recent_events(conn, limit=200, unnotified_only=True, states=notify_states)
            # 报告里显示全量；通知只带最新 200 条，剩下的留给下一轮（也只 ack 实际通知过的那批）
            summary["events"] = store.count_unnotified(conn, states=notify_states)
            summary["changed"] = [
                {
                    "bvid": e["bvid"],
                    "to_state": e["to_state"],
                    "title": e["title"] or "",
                    "favlist_title": e["favlist_title"] or "",
                }
                for e in events
                if e["to_state"] in ("unavailable", "removed")
            ]

            if should_stop and should_stop():
                summary["stopped"] = True
                summary["message"] = _append(summary["message"], "已停止，跳过后续下载")
            elif auto_backup and not summary.get("aborted"):
                succeeded = {mid for mid, stats in result.items() if "error" not in stats}
                targets = [
                    r["media_id"] for r in backup_rows
                    if not r["selected"] or r["media_id"] in succeeded
                ]
                _auto_backup(conn, cfg, targets, summary, emit, on_event, should_stop)

            if summary.get("backup_error"):
                summary["message"] = _append(summary["message"], summary["backup_error"])
            if summary.get("source_unreadable"):
                summary["message"] = _append(
                    summary["message"],
                    f"{summary['source_unreadable']} 个备份来源读不到（盘没挂？已保留上次盘点结果）",
                )
            pending = build_notification(summary)
            if summary["message"]:
                # 扫描变化与备份异常可能同时发生，通知里两者都要保留。
                if pending:
                    title, body = pending
                    pending = (title, f"{summary['message']}\n{body}")
                else:
                    pending = ("收藏夹守望：这一轮有点问题", summary["message"])
            if pending and bool(cfg.get("notify", True)):
                title, body = pending
                summary["notified"] = bool(push(title, body))
                if summary["notified"]:
                    # 标记实际通知过的这批：超过 200 条时剩下的下一轮再提醒，不会被静默吞掉
                    store.mark_notified(conn, [e["id"] for e in events])

            if not summary["message"]:
                extra = ""
                if summary.get("disabled"):
                    extra += f"，已暂停监控 {len(summary['disabled'])} 个夹"
                if summary.get("scan_failed"):
                    extra += f"，{summary['scan_failed']} 个夹读不动"
                summary["message"] = (
                    f"完成：扫描 {summary['scanned']} 个夹，变化 {summary['events']} 条，"
                    f"新备份 {summary['backed_up']} 个，失败 {summary['failed']} 个{extra}"
                )
            emit(summary["message"])
            _finish(summary, started)
            return summary
        finally:
            if own_conn:
                conn.close()


def _append(message: str, extra: str) -> str:
    return f"{message}；{extra}" if message else extra


def _finish(summary: dict, started: float) -> None:
    summary["seconds"] = round(time.time() - started, 1)
    summary["finished"] = time.strftime("%Y-%m-%d %H:%M:%S")
    try:
        write_last_run(summary)
    except OSError as exc:
        log.warning("写 last_run.json 失败：%s", exc)
