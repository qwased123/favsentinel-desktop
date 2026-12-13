"""应用内全局日志与未捕获异常落盘。

每次启动将 `favsentinel` 命名空间的 INFO 及以上日志写入
`<config_dir>/logs/app.log`（2 MiB 轮转，保留 3 份，UTF-8），
并挂载 `sys.excepthook` / `threading.excepthook`，避免 Windows `--windowed`
无控制台模式下启动失败、后台线程异常或崩溃静默消失。

注意：不关闭 logger.propagate，保证单元测试的 `assertLogs()` 行为不变。
"""

from __future__ import annotations

import faulthandler
import logging
import sys
import threading
from logging.handlers import RotatingFileHandler
from pathlib import Path

from . import config

APP_LOG_MAX_BYTES = 2 * 1024 * 1024
APP_LOG_BACKUPS = 3

_HOOKS_INSTALLED = False
_FAULT_FILE = None


def app_log_path() -> Path:
    return config.config_dir() / "logs" / "app.log"


def setup_app_logging(*, level: int = logging.INFO) -> Path | None:
    """初始化应用全局文件日志（幂等，重复调用或切换配置目录后自动对齐）。"""
    global _HOOKS_INSTALLED, _FAULT_FILE
    try:
        log_dir = config.ensure_dirs() / "logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        path = log_dir / "app.log"
    except OSError:
        return None

    logger = logging.getLogger("favsentinel")
    if logger.level == logging.NOTSET or logger.level > level:
        logger.setLevel(level)

    target_resolved = str(path.resolve())
    for existing in list(logger.handlers):
        if getattr(existing, "_favsentinel_app_log", False):
            if getattr(existing, "baseFilename", "") == target_resolved:
                _install_hooks()
                return path
            logger.removeHandler(existing)
            try:
                existing.close()
            except OSError:
                pass

    try:
        handler = RotatingFileHandler(
            path,
            maxBytes=APP_LOG_MAX_BYTES,
            backupCount=APP_LOG_BACKUPS,
            encoding="utf-8",
        )
    except OSError:
        return None
    handler.setLevel(level)
    handler.setFormatter(
        logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    )
    # 逐条下载的 yt-dlp 详细输出已经写入独立的 backup-*.log，避免把 app.log 刷爆
    handler.addFilter(lambda record: record.name != "favsentinel.download")
    handler._favsentinel_app_log = True  # type: ignore[attr-defined]
    logger.addHandler(handler)

    _install_hooks()
    # 仅在没有 stderr（如 Windows --windowed）或需要落盘原生崩溃栈时开启 faulthandler
    try:
        crash_path = log_dir / "crash.log"
        if _FAULT_FILE is None or _FAULT_FILE.closed or getattr(_FAULT_FILE, "name", "") != str(crash_path):
            if _FAULT_FILE is not None and not _FAULT_FILE.closed:
                try:
                    faulthandler.disable()
                    _FAULT_FILE.close()
                except OSError:
                    pass
            _FAULT_FILE = open(crash_path, "a", encoding="utf-8")
            faulthandler.enable(file=_FAULT_FILE, all_threads=False)
    except (OSError, RuntimeError, ValueError):
        pass

    return path


def close_app_logging() -> None:
    """关闭全局日志文件与 crash.log 句柄（便于 Windows 清理临时配置目录或优雅退出）。"""
    global _FAULT_FILE
    logger = logging.getLogger("favsentinel")
    for existing in list(logger.handlers):
        if getattr(existing, "_favsentinel_app_log", False):
            logger.removeHandler(existing)
            try:
                existing.close()
            except OSError:
                pass
    if _FAULT_FILE is not None and not _FAULT_FILE.closed:
        try:
            faulthandler.disable()
            _FAULT_FILE.close()
        except (OSError, RuntimeError):
            pass
        _FAULT_FILE = None


def _install_hooks() -> None:
    global _HOOKS_INSTALLED
    if _HOOKS_INSTALLED:
        return
    _HOOKS_INSTALLED = True

    prev_sys_hook = sys.excepthook

    def _sys_hook(exc_type, exc_value, exc_tb):
        if not issubclass(exc_type, KeyboardInterrupt):
            logging.getLogger("favsentinel.crash").critical(
                "未捕获异常", exc_info=(exc_type, exc_value, exc_tb)
            )
        if prev_sys_hook is not None:
            prev_sys_hook(exc_type, exc_value, exc_tb)

    sys.excepthook = _sys_hook

    prev_thread_hook = getattr(threading, "excepthook", None)

    def _thread_hook(args):
        if not issubclass(args.exc_type, SystemExit):
            logging.getLogger("favsentinel.crash").critical(
                "后台线程未捕获异常 (%s)",
                getattr(args.thread, "name", "unknown"),
                exc_info=(args.exc_type, args.exc_value, args.exc_traceback),
            )
        if prev_thread_hook is not None:
            prev_thread_hook(args)

    threading.excepthook = _thread_hook
