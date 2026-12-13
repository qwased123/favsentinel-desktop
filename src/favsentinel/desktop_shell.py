"""桌面外壳：后台任务、单实例锁、扫码登录与通用小工具。

从 desktop.py 拆出来，避免主窗口文件越堆越大；对外仍由 favsentinel.desktop 重导出。
"""

from __future__ import annotations

import io
import logging
import os
import tempfile
import threading
import time
from pathlib import Path

from PySide6.QtCore import QEvent, QObject, Qt, QThread, QTimer, Signal
from PySide6.QtGui import QPixmap
from PySide6.QtNetwork import QLocalServer, QLocalSocket
from PySide6.QtWidgets import QDialog, QFrame, QLabel, QPushButton, QVBoxLayout

from . import api, config, platform_ops, theme
from .desktop_flows import exc_text as _exc_text

log = logging.getLogger(__name__)

# QThread 没有 parent，用模块级集合保活；窗口先被销毁也不会留下悬空对象。
_LIVE_WORKERS: set[QThread] = set()

# ---------------------------------------------------------------------------
# 小工具
# ---------------------------------------------------------------------------


def _int_value(text: str, default: int, low: int, high: int) -> int:
    """把输入框里的数字收进 [low, high]；空或非法就回落到默认值。"""
    try:
        value = int(str(text).strip())
    except (TypeError, ValueError):
        return default
    return max(low, min(high, value))


def _fmt_seconds(value: int) -> str:
    value = max(0, int(value))
    if value < 60:
        return f"{value} 秒"
    minutes, seconds = divmod(value, 60)
    if minutes < 60:
        return f"{minutes} 分 {seconds:02d} 秒"
    hours, minutes = divmod(minutes, 60)
    return f"{hours} 小时 {minutes:02d} 分"


# ---------------------------------------------------------------------------
# 后台任务
# ---------------------------------------------------------------------------


class Worker(QThread):
    """在后台线程里跑一个函数，结果通过信号回 GUI 线程。

    任务函数签名：`fn(worker, stop_event)`，可以用 `worker.progressed.emit(text)`
    报进度；返回任意可序列化（在进程内）的对象。
    """

    progressed = Signal(str)
    evented = Signal(object)
    succeeded = Signal(object)
    failed = Signal(str)

    def __init__(self, fn):
        super().__init__()
        self.fn = fn
        self.stop_event = threading.Event()

    def request_stop(self) -> None:
        self.stop_event.set()

    def run(self) -> None:
        try:
            result = self.fn(self, self.stop_event)
        except Exception as exc:  # noqa: BLE001 - 错误要原样给界面看
            self.failed.emit(_exc_text(exc))
        else:
            self.succeeded.emit(result)


# ---------------------------------------------------------------------------
# 单实例
# ---------------------------------------------------------------------------


class SingleInstance(QObject):
    """用 QLocalServer 做单实例：第二次启动时唤醒已开着的窗口。"""

    activated = Signal()

    def __init__(self, key: str = "favsentinel-desktop"):
        super().__init__()
        self.is_primary = False
        self.server: QLocalServer | None = None
        self.name = f"{key}-{os.getuid() if hasattr(os, 'getuid') else 0}"

        base = os.environ.get("XDG_RUNTIME_DIR")
        if base and os.path.isdir(base) and os.access(base, os.W_OK):
            directory = Path(base) / config.APP_NAME
        else:
            directory = Path(tempfile.gettempdir()) / (
                f"{config.APP_NAME}-{os.getuid() if hasattr(os, 'getuid') else 0}"
            )
        try:
            directory.mkdir(parents=True, exist_ok=True)
            if not platform_ops.IS_WINDOWS:
                os.chmod(directory, 0o700)
        except OSError:
            directory = Path(tempfile.gettempdir())
        self.directory = directory

        # Linux 用 0700 目录下的完整路径 socket；Windows QLocalServer 走命名管道（\\.\pipe\<name>），
        # 传带盘符的路径反而容易失败，直接用短管道名即可。
        self.socket_path: Path | str = self.name if platform_ops.IS_WINDOWS else (directory / self.name)
        self._lock_fd: int | None = None
        # 先抢排他文件锁：锁在进程活着期间一直持有，退出（含强杀）时内核释放。
        # 只有抢到锁的进程才 removeServer 残留 socket 并 listen，两个进程不会再各删各的。
        if not self._acquire_lock():
            # 主实例可能刚拿到锁、socket 还没 listen，给 1s 重试；连不上就安静退出。
            self._wake_primary()
            return

        QLocalServer.removeServer(str(self.socket_path))
        server = QLocalServer(self)
        server.setSocketOptions(QLocalServer.SocketOption.UserAccessOption)
        server.newConnection.connect(self._on_new_connection)
        self.is_primary = bool(server.listen(str(self.socket_path)))
        if not self.is_primary and not platform_ops.IS_WINDOWS:
            # 极少数文件系统不支持长 socket 路径时，退回 Qt 的默认临时目录。
            self.socket_path = Path(tempfile.gettempdir()) / self.name
            QLocalServer.removeServer(str(self.socket_path))
            self.is_primary = bool(server.listen(str(self.socket_path)))
        if self.is_primary:
            self.server = server
            if not platform_ops.IS_WINDOWS:
                try:
                    os.chmod(self.socket_path, 0o600)
                except OSError:
                    pass

    def _acquire_lock(self) -> bool:
        """拿到锁文件上的排他锁才是主实例；锁文件残留无所谓，锁随进程释放。"""
        try:
            fd = os.open(self.directory / f"{self.name}.lock", os.O_RDWR | os.O_CREAT, 0o600)
        except OSError as exc:
            # 锁文件建不出来就退回旧的无锁行为，只在这个坏目录里有竞态
            log.warning("单实例锁不可用，按无锁启动：%s", exc)
            return True
        try:
            platform_ops.lock_file_nb(fd)
        except OSError:
            os.close(fd)
            return False
        self._lock_fd = fd
        return True

    def _wake_primary(self, retry_seconds: float = 1.0) -> bool:
        """连上已开窗口发 activate；连不上返回 False（不抛异常）。"""
        deadline = time.monotonic() + retry_seconds
        while True:
            probe = QLocalSocket()
            probe.connectToServer(str(self.socket_path))
            if probe.waitForConnected(200):
                probe.write(b"activate\n")
                probe.flush()
                probe.waitForBytesWritten(300)
                probe.disconnectFromServer()
                return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.05)

    def _on_new_connection(self) -> None:
        if self.server is None:
            return
        while self.server.hasPendingConnections():
            socket = self.server.nextPendingConnection()
            if socket is not None:
                socket.readyRead.connect(lambda s=socket: s.readAll())
                socket.disconnected.connect(socket.deleteLater)
        self.activated.emit()

    def close(self) -> None:
        if self.server is not None:
            self.server.close()
            QLocalServer.removeServer(str(getattr(self, "socket_path", self.name)))
            self.server = None
        if self._lock_fd is not None:
            # 先收拾 socket 再放锁，避免下一个主实例在清理前就 listen。
            try:
                platform_ops.unlock_file(self._lock_fd)
            except OSError:
                pass
            os.close(self._lock_fd)
            self._lock_fd = None


# ---------------------------------------------------------------------------
# 扫码登录
# ---------------------------------------------------------------------------


def _make_qr_png(url: str, box_size: int = 8, border: int = 4) -> bytes:
    """Generate a standards-compliant PNG using qrcode's maintained PNG backend."""
    import qrcode
    from qrcode.image.pure import PyPNGImage

    qr = qrcode.QRCode(box_size=box_size, border=border)
    qr.add_data(url)
    qr.make(fit=True)
    image = qr.make_image(image_factory=PyPNGImage)
    output = io.BytesIO()
    image.save(output)
    return output.getvalue()


class SheetDialog(QDialog):
    """在原界面上显示模态对话框，关闭后保留原页的滚动与选择。"""

    def __init__(self, parent=None):
        super().__init__(parent, Qt.WindowType.Dialog | Qt.WindowType.FramelessWindowHint)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        frame = QFrame()
        frame.setObjectName("sheet")
        frame.setStyleSheet(f"QFrame#sheet {{background:white;border:1px solid {theme.LINE};border-radius:14px;}}")
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.addWidget(frame)
        self.body = QVBoxLayout(frame)
        self.dismiss = QPushButton("×", frame)
        self.dismiss.setAccessibleName("关闭")
        self.dismiss.setAutoDefault(False)
        self.dismiss.setFixedSize(32, 32)
        self.dismiss.setStyleSheet(
            f"QPushButton {{padding:0;font-size:24px;color:{theme.TEXT_2};border:none;}}"
            f"QPushButton:hover {{background:{theme.GREY_SOFT};}}"
        )
        self.dismiss.clicked.connect(self.reject)
        self.shade = None

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.dismiss.move(self.width() - 45, 12)
        self.dismiss.raise_()

    def eventFilter(self, obj, event):
        if self.shade and obj is self.parentWidget() and event.type() == QEvent.Type.Resize:
            self.shade.setGeometry(obj.rect())
        return super().eventFilter(obj, event)

    def exec(self):
        parent = self.parentWidget()
        if parent:
            self.shade = QFrame(parent)
            self.shade.setStyleSheet("background:rgba(22,23,37,42)")
            self.shade.setGeometry(parent.rect())
            self.shade.show()
            parent.installEventFilter(self)
        try:
            return super().exec()
        finally:
            if self.shade:
                parent.removeEventFilter(self)
                self.shade.hide()
                self.shade.deleteLater()
                self.shade = None


class LoginDialog(SheetDialog):
    """扫码登录：生成二维码 → 每 2 秒问一次 → 成功后保存凭据。"""

    logged_in = Signal(dict)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._workers: list[QThread] = []
        self._key = ""
        self._polling = False
        self._closed = False
        self._timer = QTimer(self)
        self._timer.setInterval(2000)
        self._timer.timeout.connect(self._poll)
        self._build()

    def exec(self):
        # 仅在用户点了登录并真正打开弹窗时开始请求。
        if not self._closed and not self._key:
            self._generate()
        return super().exec()

    def _build(self) -> None:
        self.setWindowTitle("扫码登录")
        self.setFixedWidth(420)
        layout = self.body
        layout.setContentsMargins(26, 32, 26, 22)
        layout.setSpacing(12)

        def centered(text, size=15, color=theme.TEXT_2, bold=False):
            label = QLabel(text)
            label.setTextFormat(Qt.TextFormat.PlainText)
            label.setStyleSheet(f"color:{color};font-size:{size}px;font-weight:{600 if bold else 400}")
            label.setAlignment(Qt.AlignmentFlag.AlignCenter)
            layout.addWidget(label)
            return label

        centered("扫码登录", 24, theme.TEXT, True)
        centered("请使用哔哩哔哩 App 扫码", 16)
        self.image_label = centered("正在获取二维码…")
        self.image_label.setFixedSize(260, 260)
        self.image_label.setStyleSheet("background:white;color:#747884")
        layout.setAlignment(self.image_label, Qt.AlignmentFlag.AlignCenter)
        self.status_label = centered("", 15, theme.ACCENT)
        self.status_label.setWordWrap(True)
        self.get_btn = QPushButton("刷新二维码")
        self.get_btn.setProperty("variant", "ghost")
        self.get_btn.setIcon(theme.nav_icon("restore", 16))
        self.get_btn.clicked.connect(self._generate)
        layout.addWidget(self.get_btn, 0, Qt.AlignmentFlag.AlignHCenter)
        line = QFrame()
        line.setFixedHeight(1)
        line.setStyleSheet(f"background:{theme.LINE}")
        layout.addWidget(line)
        centered("登录信息仅保存在本机", 14, theme.TEXT_3)
        self.dismiss.raise_()

    # ---- 任务投递 ---------------------------------------------------------

    def _run_task(self, fn, on_ok, on_error) -> None:
        # 关窗后迟到的轮询回包不许再起线程，否则退出时又留下一个在跑的 QThread
        if self._closed:
            return
        worker = Worker(fn)
        worker.succeeded.connect(on_ok)
        worker.failed.connect(on_error)
        worker.finished.connect(
            lambda w=worker: (
                self._workers.remove(w) if w in self._workers else None,
                _LIVE_WORKERS.discard(w),
            )
        )
        worker.finished.connect(worker.deleteLater)
        self._workers.append(worker)
        _LIVE_WORKERS.add(worker)
        worker.start()

    # ---- 生成 / 轮询 ------------------------------------------------------

    def _generate(self) -> None:
        # 换新码就把旧码的轮询停掉、清空 key：旧码的回包不能再影响界面
        self._timer.stop()
        self._key = ""
        self._polling = False
        self.get_btn.setEnabled(False)
        self.image_label.setText("正在获取二维码…")
        self.status_label.setText("正在联系 B 站…")

        def task(worker, stop):
            if stop.is_set():
                raise RuntimeError("已取消")
            try:
                png = None
                data = api.Client().qrcode_generate()
                if data.get("url"):
                    png = _make_qr_png(data["url"])
                return {"url": data.get("url") or "", "key": data.get("qrcode_key") or "", "png": png}
            except ImportError as exc:
                raise RuntimeError("缺少 qrcode 库，无法生成二维码（请安装 qrcode）") from exc

        self._run_task(task, self._on_generated, self._on_generate_failed)

    def _on_generated(self, result: dict) -> None:
        if self._closed:
            return
        self.get_btn.setEnabled(True)
        if not result.get("png"):
            self.image_label.setText("未获取到二维码")
            self.status_label.setText("请稍后重试")
            return
        pixmap = QPixmap()
        if not pixmap.loadFromData(result["png"]):
            self.image_label.setText("二维码图片无法显示")
            self.status_label.setText("请刷新二维码")
            return
        self.image_label.setPixmap(
            pixmap.scaled(252, 252, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation)
        )
        self._key = result.get("key") or ""
        if not self._key:
            self.image_label.setText("二维码无效")
            self.status_label.setText("请刷新二维码")
            return
        self.status_label.setText("等待扫码")
        self._polling = False
        self._timer.start()

    def _on_generate_failed(self, message: str) -> None:
        if self._closed:
            return
        self.get_btn.setEnabled(True)
        self.image_label.setText("暂时无法获取二维码")
        self.status_label.setText(f"获取失败：{message}")
        self._timer.stop()

    def _poll(self) -> None:
        if self._closed or self._polling or not self._key:
            return
        self._polling = True
        key = self._key

        def task(worker, stop):
            if stop.is_set():
                raise RuntimeError("已取消")
            return api.Client().qrcode_poll(key)

        # key 跟着回包走：换过码之后旧 key 的回包一律丢掉
        self._run_task(
            task,
            lambda result, k=key: self._on_polled(result, k),
            lambda message, k=key: self._on_poll_failed(message, k),
        )

    def _on_poll_failed(self, message: str, key: str) -> None:
        if self._closed or key != self._key:
            return
        self._polling = False
        self.status_label.setText(f"轮询失败：{message}（会继续重试）")

    def _on_polled(self, result: dict, key: str) -> None:
        if self._closed or key != self._key:
            return
        self._polling = False
        code = result.get("code")
        message = str(result.get("message") or "")
        if code == 0:
            self._timer.stop()
            cookies = result.get("cookies") or {}
            if not cookies:
                self.status_label.setText("登录成功但没有拿到凭据，请重新扫码")
                return
            self.status_label.setText("登录成功，正在确认账号…")
            self._save_login(cookies)
            return
        if code == 86101:
            self.status_label.setText("等待扫码")
        elif code == 86090:
            self.status_label.setText("已扫码，请在手机上确认登录")
        elif code == 86038:
            self._timer.stop()
            self._key = ""
            self.image_label.setText("二维码已过期")
            self.status_label.setText("请刷新二维码后重新扫码")
        else:
            self.status_label.setText(f"等待中…（{message or code}）")

    def _save_login(self, cookies: dict) -> None:
        key = self._key

        def task(worker, stop):
            if stop.is_set():
                raise RuntimeError("已取消")
            creds = config.load_credentials()
            merged = dict(creds.get("cookies") or {})
            merged.update(cookies)
            creds["cookies"] = merged
            uname = creds.get("uname") or ""
            mid = creds.get("mid") or ""
            try:
                info = api.Client(cookies=merged).nav()
                if info.get("is_login"):
                    uname = info.get("uname") or uname
                    mid = info.get("mid") or mid
            except Exception:  # noqa: BLE001 - 取昵称失败不影响保存凭据
                pass
            creds["uname"] = uname
            creds["mid"] = mid
            return creds

        self._run_task(
            task,
            lambda creds: self._on_saved(creds, key),
            lambda message: self._on_save_failed(message, key),
        )

    def _on_saved(self, creds: dict, key: str) -> None:
        # 确认账号可能耗时，回到界面线程检查是否已取消或换码，再提交本地凭据。
        if self._closed or key != self._key:
            return
        try:
            config.save_credentials(creds)
        except OSError as exc:
            self._on_save_failed(_exc_text(exc), key)
            return
        self.status_label.setText(f"已登录：{creds.get('uname') or 'B 站账号'}")
        self._stop_workers()
        self.accept()
        QTimer.singleShot(0, lambda: self.logged_in.emit(creds))

    def _on_save_failed(self, message: str, key: str) -> None:
        if self._closed or key != self._key:
            return
        self.status_label.setText(f"保存登录失败：{message}")

    def _stop_workers(self) -> None:
        """关窗先让本对话框起的线程收尾；等不到的留在保活集合里，别析构运行中的 QThread。"""
        if self._closed:
            return
        self._closed = True
        self._timer.stop()
        self._key = ""
        self._polling = False
        for worker in list(self._workers):
            worker.request_stop()
            if worker.wait(1000):
                if worker in self._workers:
                    self._workers.remove(worker)
                _LIVE_WORKERS.discard(worker)

    def reject(self) -> None:
        # Esc 直接调用 reject，不经过 closeEvent。
        self._stop_workers()
        super().reject()

    def closeEvent(self, event) -> None:
        self._stop_workers()
        super().closeEvent(event)


# ---------------------------------------------------------------------------
# 主窗口
# ---------------------------------------------------------------------------


