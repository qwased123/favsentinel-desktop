"""平台差异隔离层：Linux 与 Windows 各自的锁、子进程与路径约定。

目标：
- Linux 保持原生 POSIX 语义（fcntl.flock、start_new_session + killpg、无额外开销）；
- Windows 使用原生机制（msvcrt 字节锁、CREATE_NO_WINDOW、taskkill /T /F 杀进程树、
  .exe 随包工具名、反斜杠友好的参数切分）。
"""

from __future__ import annotations

import os
import shlex
import subprocess
import sys
import time
from typing import Any

IS_WINDOWS = sys.platform == "win32"
IS_LINUX = sys.platform.startswith("linux")

try:
    import fcntl as _fcntl
except ImportError:
    _fcntl = None  # type: ignore[assignment]

try:
    import msvcrt as _msvcrt
except ImportError:
    _msvcrt = None  # type: ignore[assignment]

# Windows 上 msvcrt.locking 是强制锁（读取被锁字节会直接 PermissionError）。
# 锁在 64 KiB 高偏移处，既保证进程存活期内核自动保锁、崩溃自动释放，
# 又不阻塞另一进程读取文件开头（offset 0）的短状态标记（如 run.lock 里的 scheduled <uid>）。
_WIN_LOCK_OFFSET = 0x10000


def lock_file_nb(fd: int) -> None:
    """非阻塞获取排他文件锁；拿不到时抛 BlockingIOError / OSError。"""
    if _fcntl is not None:
        _fcntl.flock(fd, _fcntl.LOCK_EX | _fcntl.LOCK_NB)
        return
    if _msvcrt is not None:
        pos = os.lseek(fd, 0, os.SEEK_CUR)
        try:
            os.lseek(fd, _WIN_LOCK_OFFSET, os.SEEK_SET)
            _msvcrt.locking(fd, _msvcrt.LK_NBLCK, 1)
        except OSError as exc:
            raise BlockingIOError(str(exc)) from exc
        finally:
            os.lseek(fd, pos, os.SEEK_SET)
        return
    raise OSError("当前平台不支持文件锁")


def unlock_file(fd: int) -> None:
    """释放文件锁。"""
    if _fcntl is not None:
        _fcntl.flock(fd, _fcntl.LOCK_UN)
        return
    if _msvcrt is not None:
        pos = os.lseek(fd, 0, os.SEEK_CUR)
        try:
            os.lseek(fd, _WIN_LOCK_OFFSET, os.SEEK_SET)
            _msvcrt.locking(fd, _msvcrt.LK_UNLCK, 1)
        except OSError:
            pass
        finally:
            os.lseek(fd, pos, os.SEEK_SET)


def is_file_locked(fd: int) -> bool:
    """非阻塞探测文件是否正被其他进程持有排他锁。"""
    if _fcntl is not None:
        try:
            _fcntl.flock(fd, _fcntl.LOCK_SH | _fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        except OSError:
            return False
        else:
            try:
                _fcntl.flock(fd, _fcntl.LOCK_UN)
            except OSError:
                pass
            return False
    if _msvcrt is not None:
        pos = os.lseek(fd, 0, os.SEEK_CUR)
        try:
            os.lseek(fd, _WIN_LOCK_OFFSET, os.SEEK_SET)
            _msvcrt.locking(fd, _msvcrt.LK_NBLCK, 1)
        except OSError:
            return True
        else:
            try:
                _msvcrt.locking(fd, _msvcrt.LK_UNLCK, 1)
            except OSError:
                pass
            return False
        finally:
            os.lseek(fd, pos, os.SEEK_SET)
    return False


def subprocess_kwargs(*, new_group: bool = False) -> dict[str, Any]:
    """返回传给 subprocess.run / Popen 的平台专用参数。

    - Windows：始终带 CREATE_NO_WINDOW（GUI 调 yt-dlp/ffmpeg/schtasks 不弹黑框），
      new_group=True 时附带 CREATE_NEW_PROCESS_GROUP。
    - Linux/POSIX：new_group=True 时带 start_new_session=True 独立进程组。
    """
    if IS_WINDOWS:
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        if new_group:
            flags |= getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
        return {"creationflags": flags}
    if new_group:
        return {"start_new_session": True}
    return {}


def kill_process_tree(proc: subprocess.Popen) -> None:
    """终止子进程及其派生的全部子进程（防止 yt-dlp 留下的 ffmpeg 孤儿进程继续锁文件）。"""
    if IS_WINDOWS:
        try:
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=10,
                check=False,
                **subprocess_kwargs(),
            )
            try:
                proc.wait(timeout=3)
                return
            except subprocess.TimeoutExpired:
                pass
        except (OSError, subprocess.SubprocessError):
            pass
        try:
            proc.kill()
        except OSError:
            pass
        return

    if hasattr(os, "killpg") and hasattr(os, "getpgid"):
        import signal

        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
            try:
                proc.wait(timeout=3)
                return
            except subprocess.TimeoutExpired:
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
                return
        except (ProcessLookupError, PermissionError):
            pass
    try:
        proc.kill()
    except OSError:
        pass


def bundled_tool_name(name: str) -> str:
    """随包二进制文件名：Windows 补 .exe，Linux 保持原名。"""
    if IS_WINDOWS and not name.lower().endswith(".exe"):
        return f"{name}.exe"
    return name


def split_args(raw: str) -> list[str]:
    """解析用户输入的额外命令行参数：Windows 保留反斜杠路径，POSIX 沿用标准规则。"""
    if not IS_WINDOWS:
        return shlex.split(raw)
    parts = shlex.split(raw, posix=False)
    cleaned: list[str] = []
    for part in parts:
        if len(part) >= 2 and part[0] == part[-1] and part[0] in ('"', "'"):
            cleaned.append(part[1:-1])
        else:
            cleaned.append(part)
    return cleaned


def replace_with_retry(src: str | os.PathLike, dst: str | os.PathLike, *, attempts: int = 5) -> None:
    """原子替换文件：Windows 上对 Defender/资源管理器的短暂 PermissionError 做有限退避重试。"""
    if not IS_WINDOWS:
        os.replace(src, dst)
        return
    delay = 0.02
    for i in range(max(1, attempts)):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if i + 1 >= attempts:
                raise
            time.sleep(delay)
            delay = min(delay * 2, 0.2)
