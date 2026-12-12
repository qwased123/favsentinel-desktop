"""设置页。目录和下载参数统一提交，其余控制逐项保存。"""

from __future__ import annotations

from collections import Counter
import os
from pathlib import Path
import shlex
import shutil
import sqlite3

from PySide6.QtCore import QSignalBlocker, Qt, QTime
from PySide6.QtGui import QIntValidator
from PySide6.QtWidgets import (
    QComboBox, QFileDialog, QFrame, QHBoxLayout, QLabel, QLineEdit,
    QListWidget, QMessageBox, QProgressBar, QPushButton, QTabWidget, QTimeEdit,
    QVBoxLayout, QWidget,
)

from . import backup, config, desktop_flows as flows, scheduler, store, theme
from .desktop_common import APP_TITLE, Page
from .desktop_flows import exc_text as _exc_text
from .desktop_shell import SheetDialog, _int_value
from .desktop_widgets import Switch, fmt_bytes


def _button(text, slot, variant="", icon=""):
    button = QPushButton(text)
    button.setCursor(Qt.CursorShape.PointingHandCursor)
    if variant:
        button.setProperty("variant", variant)
    if icon:
        button.setIcon(theme.nav_icon(icon, 18))
    button.clicked.connect(slot)
    return button


def _label(text="", *, size=16, color=theme.TEXT, bold=False):
    label = QLabel(text)
    label.setTextFormat(Qt.TextFormat.PlainText)
    label.setStyleSheet(f"color:{color};font-size:{size}px;font-weight:{600 if bold else 400}")
    return label


def _hint(text):
    label = _label(text, size=14, color=theme.TEXT_3)
    label.setWordWrap(True)
    return label


def _divider(layout):
    line = QFrame()
    line.setFixedHeight(1)
    line.setStyleSheet(f"background:{theme.LINE}")
    layout.addWidget(line)


def _row(layout, title, *widgets, hint=None, heading=False, icon=""):
    row = QHBoxLayout()
    row.setSpacing(10)
    if icon:
        label = QLabel()
        label.setPixmap(theme.nav_icon(icon, 20).pixmap(20, 20))
        row.addWidget(label)
    if title:
        text = QVBoxLayout()
        text.setSpacing(4)
        text.addWidget(_label(title, size=20 if heading else 16, bold=heading))
        if hint is not None:
            text.addWidget(_hint(hint) if isinstance(hint, str) else hint)
        row.addLayout(text, 1)
    for widget in widgets:
        row.addWidget(widget)
    layout.addLayout(row)
    return row


def _stepper(name, low, high, default, save=None):
    control = QWidget()
    row = QHBoxLayout(control)
    row.setContentsMargins(0, 0, 0, 0)
    row.setSpacing(0)
    edit = QLineEdit()
    edit.setAccessibleName(name)
    edit.setFixedWidth(68)
    edit.setAlignment(Qt.AlignmentFlag.AlignCenter)
    edit.setValidator(QIntValidator(low, high, edit))
    edit.setStyleSheet("border-radius:0;border-left:0;border-right:0;")

    def step(delta):
        value = _int_value(edit.text(), default, low, high)
        edit.setText(str(max(low, min(high, value + delta))))
        if save:
            save()

    for delta, symbol, action, side in ((-1, "−", "减少", "right"), (1, "+", "增加", "left")):
        btn = _button(symbol, lambda checked=False, d=delta: step(d))
        btn.setAccessibleName(action + name)
        btn.setFixedWidth(38)
        btn.setStyleSheet(
            f"padding:6px 0;border-top-{side}-radius:0;border-bottom-{side}-radius:0;"
        )
        row.addWidget(btn)
    row.insertWidget(1, edit)
    if save:
        edit.editingFinished.connect(save)
    return control, edit


class RunDialog(SheetDialog):
    SCAN = 1
    BACKUP = 2

    def __init__(self, parent, monitored, targets, root):
        super().__init__(parent)
        self.setWindowTitle("确认本次任务")
        self.setMinimumWidth(490)
        self.resize(560, 340)
        layout = self.body
        layout.setContentsMargins(28, 25, 28, 24)
        layout.setSpacing(17)
        layout.addWidget(_label("确认本次任务", size=23, bold=True))
        layout.addWidget(_hint("本次使用已保存的设置"))
        names = QListWidget()
        names.addItems([f"扫描 · {name}" for name in monitored])
        names.addItems([f"备份 · {name}" for name in targets])
        names.setFixedHeight(min(150, 30 * names.count() + 10))
        names.hide()
        expand = QPushButton("查看范围 ⌄")
        expand.setProperty("variant", "ghost")
        expand.setCheckable(True)
        expand.toggled.connect(names.setVisible)
        expand.toggled.connect(lambda shown: expand.setText("收起范围 ⌃" if shown else "查看范围 ⌄"))
        _row(layout, "扫描范围", _label(f"{len(monitored)} 个收藏夹"), expand, icon="restore")
        layout.addWidget(names)
        for title, value, icon in (
            ("自动备份", "、".join(targets) or "未启用", "backup"),
            ("备份位置", str(root or "尚未选择目录"), "folder"),
        ):
            value_label = _label(value)
            if value_label.sizeHint().width() > 345:
                value_label.setText(f"{len(targets)} 个收藏夹，展开查看" if icon == "backup" else
                                    value_label.fontMetrics().elidedText(value, Qt.TextElideMode.ElideMiddle, 340))
            value_label.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            value_label.setMaximumWidth(345)
            value_label.setWordWrap(True)
            value_label.setToolTip(value)
            _row(layout, title, value_label, icon=icon)
        if not monitored:
            hint = "本次只补齐旧设置指定的备份，不扫描线上状态。"
        elif targets:
            hint = f"仅补齐上述 {len(targets)} 个收藏夹缺少的备份，扫描失败的收藏夹将跳过。"
        else:
            hint = "本次仅检查线上状态，不会下载视频。"
        layout.addWidget(_hint(hint))
        _divider(layout)
        cancel = _button("取消", self.reject, "ghost")
        scan = _button("仅扫描", lambda: self.done(self.SCAN), "" if targets else "primary")
        buttons = _row(layout, "", cancel, scan)
        buttons.insertStretch(1)
        if targets:
            action = "扫描并备份" if monitored else "仅备份"
            buttons.addWidget(_button(action if root else "选择目录并备份…",
                                      lambda: self.done(self.BACKUP), "primary"))
        scan.setEnabled(bool(monitored))
        scan.setDefault(bool(monitored))


class SettingsMixin:
    def _build_settings_page(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(30, 0, 30, 0)
        self.settings_tabs = QTabWidget()
        self.settings_tabs.setDocumentMode(True)
        self.settings_tabs.setStyleSheet(f"""
            QTabBar::tab {{ font-size:16px; padding:9px 1px 13px; margin-right:36px; }}
            QTabWidget::pane {{ border-top:1px solid {theme.LINE}; }}
        """)
        layout.addWidget(self.settings_tabs)
        for title, build in (("备份与存储", self._storage_page),
                             ("定时与通知", self._schedule_page), ("通用", self._general_page)):
            scroll, content = self._new_page()
            content.setContentsMargins(0, 21, 12, 20)
            content.setSpacing(16)
            build(content)
            self.settings_tabs.addTab(scroll, title)
        self.settings_tabs.currentChanged.connect(self._settings_tab_changed)
        return page

    def _storage_page(self, layout):
        _row(layout, "备份位置", heading=True)
        self.root_edit = QLineEdit()
        self.root_edit.setPlaceholderText("仅扫描无需设置目录")
        self.root_edit.addAction(theme.nav_icon("folder"), QLineEdit.ActionPosition.LeadingPosition)
        self.root_edit.editingFinished.connect(self._refresh_disk)
        self.root_open = _button("", lambda: self._open_path(self.root_edit.text().strip()), icon="external")
        self.root_open.setToolTip("打开目录")
        self.root_open.setAccessibleName("打开目录")
        _row(layout, "", self.root_edit, _button("选择目录", self._pick_root), self.root_open).setStretch(0, 1)
        layout.addWidget(_hint("每个收藏夹单独存放，更改位置不会移动已有文件。"))
        self.disk_bar = QProgressBar()
        self.disk_bar.setFixedHeight(7)
        self.disk_bar.setTextVisible(False)
        self.disk_bar.setStyleSheet("QProgressBar::chunk {background:#AD99FA;border-radius:3px}")
        self.disk_label = _hint("")
        layout.addWidget(self.disk_bar)
        layout.addWidget(self.disk_label)
        _divider(layout)
        _row(layout, "下载设置", heading=True)
        rate = QComboBox()
        rate.setEditable(True)
        rate.addItems(["不限速", "500K", "1M", "2M", "5M", "10M", "20M"])
        rate.setFixedWidth(144)
        rate.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        rate.setToolTip("也可以输入自定义速率，例如 5M 表示每秒 5 MB")
        self.rate_edit = rate.lineEdit()
        _row(layout, "下载限速", rate)
        stepper, self.conc_spin = _stepper("同时下载的分片数", 1, 8, 2)
        _row(layout, "同时下载的分片数", stepper)
        _divider(layout)
        self.advanced_btn = QPushButton("›   高级下载选项")
        self.advanced_btn.setCheckable(True)
        self.advanced_btn.setStyleSheet(
            f"QPushButton {{border:0;padding-left:0;font-size:16px}} QPushButton:hover {{color:{theme.ACCENT}}}"
        )
        _row(layout, "", self.advanced_btn, _hint("yt-dlp 路径与参数")).addStretch()
        advanced = QWidget()
        fields = QVBoxLayout(advanced)
        fields.setContentsMargins(0, 0, 0, 0)
        self.ytdlp_edit = QLineEdit()
        self.ytdlp_edit.setPlaceholderText("yt-dlp 路径，留空自动查找")
        self.extra_edit = QLineEdit()
        self.extra_edit.setPlaceholderText("额外的 yt-dlp 参数")
        _row(fields, "", self.ytdlp_edit, _button("选择程序", self._pick_ytdlp)).setStretch(0, 1)
        fields.addWidget(self.extra_edit)
        layout.addWidget(advanced)
        advanced.hide()
        self.advanced_btn.toggled.connect(advanced.setVisible)
        self.advanced_btn.toggled.connect(
            lambda opened: self.advanced_btn.setText(("⌄" if opened else "›") + "   高级下载选项")
        )
        layout.addStretch()
        _divider(layout)
        self.save_basic_btn = _button("保存更改", self._save_settings, "primary")
        _row(layout, "", _button("取消", self._load_settings), self.save_basic_btn).insertStretch(0)
        self._long_containers.append(layout.parentWidget())

    def _schedule_page(self, layout):
        _row(layout, "定时任务", heading=True)
        self.schedule_box = Switch()
        self.schedule_box.setAccessibleName("每天自动执行")
        self.schedule_box.toggled.connect(self._apply_schedule)
        _row(layout, "每天自动执行", self.schedule_box)
        self.schedule_time = QTimeEdit()
        self.schedule_time.setAccessibleName("执行时间")
        self.schedule_time.setDisplayFormat("HH:mm")
        self.schedule_time.setKeyboardTracking(False)
        self.schedule_time.setButtonSymbols(QTimeEdit.ButtonSymbols.NoButtons)
        self.schedule_time.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.schedule_time.setFixedSize(106, 36)
        self.schedule_time.timeChanged.connect(lambda: self._apply_schedule(time_only=True))
        clock = QLabel()
        clock.setPixmap(theme.nav_icon("changes", 18).pixmap(18, 18))
        _row(layout, "执行时间", clock, self.schedule_time)
        self.schedule_status_label = _hint("")
        check = _button("刷新状态", self._check_schedule, "ghost", "restore")
        self.repair_btn = _button("重新应用", self._apply_schedule, "ghost")
        self.repair_btn.hide()
        _row(layout, "", self.schedule_status_label, self.repair_btn, check).setStretch(0, 1)
        _divider(layout)
        manage = _button("管理收藏夹", lambda: self._manage_folders(), "ghost")
        _row(layout, "执行范围", manage, heading=True)
        self.monitor_count = _label()
        self.backup_count = _label()
        _row(layout, "仅监控", self.monitor_count, icon="restore")
        _row(layout, "监控并备份", self.backup_count, icon="backup")
        self.legacy_count = _hint("")
        layout.addWidget(self.legacy_count)
        self.restore_auto = _button("自动备份已暂停，查看并恢复…",
                                    lambda: self._enable_auto_backup(self._refresh_settings_summary), "ghost")
        layout.addWidget(self.restore_auto)
        _divider(layout)
        self.notify_box = Switch()
        self.notify_box.setAccessibleName("桌面通知")
        self.notify_box.toggled.connect(lambda value: self._save_one("notify", value))
        test = _button("测试通知", self._test_notify, "ghost")
        _row(layout, "桌面通知", test, self.notify_box, hint="视频失效或备份失败时通知我")
        layout.addStretch()
        self.run_now = _button("立即执行…", self._run_scheduled)
        _row(layout, "", self.run_now).insertStretch(0)
        self._long_containers.append(layout.parentWidget())

    def _general_page(self, layout):
        _row(layout, "封面与缓存", heading=True)
        self.covers_switch = Switch()
        self.covers_switch.setAccessibleName("联网获取封面")
        self.covers_switch.toggled.connect(self._on_covers_toggled)
        self._long_actions.append(self.covers_switch)
        _row(layout, "联网获取封面", self.covers_switch, hint="关闭后仅使用本地图片")
        self.covers_hint = _hint("")
        _row(layout, "封面缓存", _button("清理缓存", self._clear_cover_cache), hint=self.covers_hint)
        _divider(layout)
        _row(layout, "扫描", heading=True)
        stepper, self.verify_spin = _stepper("每次最多核实的视频数", 0, 1000,
                                             config.DEFAULT_CONFIG["verify_budget"], self._save_budget)
        _row(layout, "每次最多核实的视频数", stepper, hint="0 表示只使用收藏夹返回的信息，不单独核实视频。")
        _divider(layout)
        _row(layout, "下载工具", _button("重新检测", self._check_tools, "ghost", "restore"), heading=True)
        self.tool_label = _label("未检测", color=theme.TEXT_3)
        self.ffmpeg_label = _label("未检测", color=theme.TEXT_3)
        self.fix_tool = _button("设置路径", self._edit_tool, "ghost")
        self.fix_tool.hide()
        _row(layout, "yt-dlp", self.fix_tool, self.tool_label)
        _row(layout, "ffmpeg", self.ffmpeg_label)
        layout.addStretch()
        open_conf = _button("打开配置目录", lambda: self._open_path(str(config.config_dir())), "ghost", "external")
        _row(layout, "", open_conf).addStretch()
        self._long_containers.append(layout.parentWidget())

    def _edit_tool(self):
        self.settings_tabs.setCurrentIndex(0)
        self.advanced_btn.setChecked(True)
        self.ytdlp_edit.setFocus()

    def _show_settings(self, index=0):
        self._on_nav(Page.SETTINGS)
        self.settings_tabs.setCurrentIndex(index)
        self._refresh_settings_summary()

    def _settings_tab_changed(self, index):
        if index and not self._can_leave_settings():
            self.settings_tabs.setCurrentIndex(0)
            return
        if index == 1:
            self._refresh_settings_summary()
            if self.schedule_box.isChecked() and self._worker is None:
                self._check_schedule()
        elif index == 2:
            self._refresh_cover_cache_label()
            if self._worker is None:
                self._check_tools()
        else:
            self._refresh_disk()

    def _can_leave_settings(self):
        if self.stack.currentIndex() != Page.SETTINGS:
            return True
        if not hasattr(self, "_saved_storage") or (
            self._storage_values() == self._saved_storage and self.conc_spin.hasAcceptableInput()
        ):
            return True
        if self._task_kind == "save":
            return True
        dialog = QMessageBox(self)
        dialog.setWindowTitle(APP_TITLE)
        dialog.setText("备份位置或下载参数尚未保存。")
        discard = dialog.addButton("放弃更改", QMessageBox.ButtonRole.DestructiveRole)
        cancel = dialog.addButton("继续编辑", QMessageBox.ButtonRole.RejectRole)
        dialog.setDefaultButton(cancel)
        dialog.exec()
        if dialog.clickedButton() != discard:
            return False
        self._load_settings()
        return True

    def _storage_values(self):
        rate = self.rate_edit.text().strip()
        return {
            "backup_root": self.root_edit.text().strip(),
            "download_concurrency": _int_value(self.conc_spin.text(), 2, 1, 8),
            "rate_limit": "" if rate == "不限速" else rate,
            "ytdlp_path": self.ytdlp_edit.text().strip(),
            "extra_ytdlp_args": self.extra_edit.text().strip(),
        }

    def _collect_settings(self):
        return dict(
            self._storage_values(),
            verify_budget=_int_value(self.verify_spin.text(), config.DEFAULT_CONFIG["verify_budget"], 0, 1000),
            schedule_enabled=self.schedule_box.isChecked(),
            schedule_time=self.schedule_time.text(),
            auto_backup=self.cfg.get("auto_backup", True),
            notify=self.notify_box.isChecked(),
            covers=self.covers_switch.isChecked(),
        )

    def _load_settings(self):
        self.cfg = config.load_config()
        self.root_edit.setText(str(self.cfg.get("backup_root") or ""))
        self.conc_spin.setText(str(_int_value(self.cfg.get("download_concurrency"), 2, 1, 8)))
        self.rate_edit.setText(str(self.cfg.get("rate_limit") or "不限速"))
        self.ytdlp_edit.setText(str(self.cfg.get("ytdlp_path") or ""))
        self.extra_edit.setText(str(self.cfg.get("extra_ytdlp_args") or ""))
        self._saved_storage = self._storage_values()
        self._load_immediate()
        self._load_schedule()
        if self.stack.currentIndex() == Page.SETTINGS:
            self._refresh_settings_summary()

    def _load_immediate(self):
        self.verify_spin.setText(str(config.verify_budget(self.cfg)))
        self.notify_box.setChecked(bool(self.cfg.get("notify", True)))
        self.covers_switch.setChecked(bool(self.cfg.get("covers", True)))
        self._cover_store.enabled = self.covers_switch.isChecked()
        self._refresh_cover_cache_label()

    def _load_schedule(self, status=None):
        enabled = bool(self.cfg.get("schedule_enabled"))
        self.schedule_box.setChecked(enabled)
        try:
            hour, minute = scheduler.parse_time(self.cfg.get("schedule_time") or "00:00")
        except scheduler.ScheduleError:
            hour, minute = 0, 0
        with QSignalBlocker(self.schedule_time):
            self.schedule_time.setTime(QTime(hour, minute))
        status = status or {}
        active = status.get("installed") and status.get("enabled") and status.get("active")
        valid = not any(status.get(k) for k in ("time_invalid", "sync_error", "time_mismatch"))
        effective = enabled and active and valid
        if effective:
            text = "✓  已生效"
            if status.get("next"):
                text += f"  ·  下次执行  {status['next']}"
        elif not enabled and active:
            text = "系统仍在运行定时任务，重新应用以关闭。"
        elif status and (enabled or not valid):
            text = status.get("message") or "定时任务未生效"
        else:
            text = "等待系统确认" if enabled else "定时未开启，仍可手动执行"
        color = theme.GREEN if effective else theme.ORANGE if enabled or active else theme.TEXT_3
        self.schedule_status_label.setText(text)
        self.schedule_status_label.setStyleSheet(f"color:{color};font-size:14px")
        self.repair_btn.setVisible(bool(status and (enabled != bool(active) or not valid)))

    def _refresh_settings_summary(self):
        modes = [flows.folder_mode(f) for f in self._folders.values()]
        self.monitor_count.setText(f"{modes.count('watch')} 个收藏夹")
        self.backup_count.setText(f"{modes.count('backup')} 个收藏夹")
        self.legacy_count.setText(f"旧设置 · 仅备份 {modes.count('legacy')} 个收藏夹")
        self.legacy_count.setVisible("legacy" in modes)
        self.restore_auto.setVisible(not self.cfg.get("auto_backup", True))
        if self.settings_tabs.currentIndex() == 0:
            self._refresh_disk()

    def _refresh_disk(self):
        path = self.root_edit.text().strip()
        self.root_open.setEnabled(bool(path))
        self.disk_bar.hide()
        self.disk_label.setVisible(bool(path))
        if not path:
            return
        try:
            disk = shutil.disk_usage(Path(path).expanduser())
        except (OSError, RuntimeError):
            self.disk_label.setText("目录尚不存在或无法访问，请检查路径和磁盘连接。")
            return
        self.disk_bar.setValue(round(100 * disk.used / max(1, disk.total)))
        self.disk_bar.show()
        self.disk_label.setText(f"可用 {fmt_bytes(disk.free)}，共 {fmt_bytes(disk.total)}")

    def _refresh_cover_cache_label(self):
        files, size = self._cover_store.stats()
        self.covers_hint.setText(f"{fmt_bytes(size)} · {files} 张，保留失效视频的封面")

    def _save_one(self, key, value):
        try:
            cfg = config.load_config()
            cfg[key] = value
            config.save_config(cfg)
        except (OSError, ValueError) as exc:
            self._load_immediate()
            QMessageBox.warning(self, APP_TITLE, f"保存失败，已恢复原值。\n{_exc_text(exc)}")
            return False
        self.cfg = cfg
        self._status("设置已保存")
        return True

    def _save_budget(self):
        value = config.verify_budget({"verify_budget": self.verify_spin.text()})
        self.verify_spin.setText(str(value))
        if value != config.verify_budget(self.cfg):
            self._save_one("verify_budget", value)

    def _on_covers_toggled(self, checked):
        if not self._save_one("covers", checked):
            return
        self._cover_store.enabled = checked
        self._refresh_cover_cache_label()
        self.video_table.set_remote_enabled(False)
        self._grid_sig = None
        self._rebuild_video_grid()

    def _clear_cover_cache(self):
        self.video_table.set_remote_enabled(False)
        removed = self._cover_store.clear()
        self._refresh_cover_cache_label()
        self._grid_sig = None
        self._rebuild_video_grid()
        self._status(f"已清理 {removed} 张封面缓存")

    def _validate_directory(self, path):
        resolved = Path(path).expanduser().resolve()
        self._with_db(lambda conn: backup.validate_backup_root(conn, resolved))
        resolved.mkdir(parents=True, exist_ok=True)
        if not os.access(resolved, os.W_OK | os.X_OK):
            raise ValueError("此目录不可写，请检查权限或另选目录。")
        return str(resolved)

    def _ensure_backup_root(self, callback):
        self.cfg = config.load_config()
        if config.backup_root(self.cfg):
            callback()
            return
        path = QFileDialog.getExistingDirectory(self, "选择备份目录", str(Path.home()))
        if not path:
            return
        try:
            root = self._validate_directory(path)
        except (OSError, RuntimeError, ValueError, sqlite3.Error) as exc:
            QMessageBox.warning(self, APP_TITLE, f"无法使用此目录。\n{_exc_text(exc)}")
            return
        if self.cfg.get("schedule_enabled"):
            self._submit_settings({"backup_root": root}, callback)
        elif self._save_one("backup_root", root):
            self.root_edit.setText(root)
            self._saved_storage["backup_root"] = root
            self._plan_loaded = False
            callback()

    def _enable_auto_backup(self, callback):
        self.cfg = config.load_config()
        if self.cfg.get("auto_backup", True):
            callback()
            return
        result = self._execution_scope(include_paused_auto=True)
        if result is None:
            return
        _, targets = result
        scope = "、".join(targets) or "目前没有设置自动备份的收藏夹"
        choice = QMessageBox.question(
            self, "恢复自动备份？",
            "这会恢复所有已设置自动备份的收藏夹，执行时也可能补下旧视频。\n\n"
            f"当前范围：{scope}\n\n要恢复自动备份吗？",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
            QMessageBox.StandardButton.Cancel,
        )
        if choice == QMessageBox.StandardButton.Yes:
            def enable():
                if self._save_one("auto_backup", True):
                    self._refresh_settings_summary()
                    callback()
            self._ensure_backup_root(enable)

    def _save_settings(self):
        values = self._storage_values()
        try:
            shlex.split(values["extra_ytdlp_args"])
        except ValueError as exc:
            QMessageBox.warning(self, APP_TITLE, f"额外 yt-dlp 参数写法有误：{exc}")
            return
        if not self.conc_spin.hasAcceptableInput():
            QMessageBox.warning(self, APP_TITLE, "同时下载的分片数应在 1 到 8 之间。")
            return
        old_root = config.backup_root(config.load_config())
        keep = []
        try:
            path = config.backup_root(values)
            if path and path != old_root:
                values["backup_root"] = self._validate_directory(path)
            if old_root and path != old_root:
                # 只保留登记过、可明确归属的子目录，不把整块旧盘分给所有收藏夹。
                keep = self._with_db(lambda conn: _previous_sources(conn, old_root, path))
                if keep:
                    answer = QMessageBox.question(
                        self, "更改备份位置",
                        f"将原位置的 {len(keep)} 个收藏夹目录保留为只读来源吗？\n"
                        "保留后仍会核对原有文件，避免重复下载。已有文件不会移动或删除。",
                        QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No
                        | QMessageBox.StandardButton.Cancel, QMessageBox.StandardButton.Yes,
                    )
                    if answer == QMessageBox.StandardButton.Cancel:
                        return
                    if answer != QMessageBox.StandardButton.Yes:
                        keep = []
        except (OSError, RuntimeError, ValueError, sqlite3.Error) as exc:
            QMessageBox.warning(self, APP_TITLE, f"无法更改备份目录。\n{_exc_text(exc)}")
            return
        self._submit_settings(values, keep=keep)

    def _submit_settings(self, values, callback=None, *, keep=()):
        storage = "backup_root" in values

        def job(worker, stop):
            return flows.save_settings(values, worker.progressed.emit, keep=keep)

        def failed(message):
            self.cfg = config.load_config()
            self._load_schedule()
            QMessageBox.warning(self, APP_TITLE, f"设置未保存。\n{message}")

        def done(result):
            self.cfg = result["cfg"]
            if result.get("schedule_failed"):
                failed(result["status"].get("message") or "系统未能应用定时任务。")
                self._load_schedule(dict(result["status"], sync_error=True))
                return
            if storage:
                if result.get("source_error"):
                    QMessageBox.warning(self, APP_TITLE, f"位置已保存，部分旧目录未关联。\n{result['source_error']}")
                self._load_settings()
                self._plan_loaded = False
            if not storage or result.get("status"):
                self._load_schedule(result.get("status"))
            self._status("设置已保存")
            if callback:
                # 成功信号先于 QThread.finished，等主窗口释放当前任务后再发起下载。
                if self._worker:
                    self._after_task = callback
                else:
                    callback()

        if not self._start_task("save", job, "正在保存设置…", on_ok=done, on_error=failed,
                                with_lock=storage):
            self._load_schedule()

    def _apply_schedule(self, *, time_only=False):
        enabled = self.schedule_box.isChecked()
        values = {"schedule_time": self.schedule_time.time().toString("HH:mm")}
        if not time_only:
            values["schedule_enabled"] = enabled
        if enabled and not config.backup_root(self.cfg):
            scope = self._execution_scope()
            if scope is None:
                self._load_schedule()
                return
            if scope[1]:
                self._load_schedule()
                self._ensure_backup_root(lambda: self._submit_settings(values))
                return
        self.schedule_status_label.setStyleSheet(f"color:{theme.TEXT_3};font-size:14px")
        self.schedule_status_label.setText("正在应用设置…")
        self._submit_settings(values)

    def _check_schedule(self):
        def done(status):
            self._load_schedule(status)
            self._status("已刷新定时状态")

        self._start_task("schedule_status", lambda worker, stop: flows.schedule_status(),
                         "正在查询定时状态…", on_ok=done)

    def _execution_scope(self, *, include_paused_auto=False):
        monitored, targets = [], []
        try:
            folders = self._with_db(store.list_favlists)
        except (OSError, sqlite3.Error, RuntimeError) as exc:
            QMessageBox.warning(self, APP_TITLE, f"无法核对执行范围。\n{_exc_text(exc)}")
            return None
        titles = Counter(f["title"] for f in folders)
        for folder in folders:
            mode = flows.folder_mode(folder)
            name = folder["title"] or str(folder["media_id"])
            if titles[name] > 1:
                name += f"（{folder['media_id']}）"
            if mode in ("watch", "backup"):
                monitored.append(name)
            if mode in ("backup", "legacy") and (include_paused_auto or self.cfg.get("auto_backup", True)):
                targets.append(name + ("（仅备份）" if mode == "legacy" else ""))
        return monitored, targets

    def _run_scheduled(self):
        if not self._can_leave_settings():
            return
        self.cfg = config.load_config()
        scope = self._execution_scope()
        if scope is None:
            return
        monitored, targets = scope
        if not monitored and not targets:
            QMessageBox.information(self, APP_TITLE, "请先在「管理收藏夹」中选择要监控的收藏夹。")
            self._manage_folders()
            return
        answer = RunDialog(self, monitored, targets, config.backup_root(self.cfg)).exec()
        if answer == RunDialog.SCAN and monitored:
            self._start_scan()
        elif answer == RunDialog.BACKUP and targets:
            self._ensure_backup_root(self._start_scheduled)

    def _start_scheduled(self):
        def job(worker, stop):
            return flows.scheduled_round(worker.progressed.emit, should_stop=stop.is_set,
                                         on_event=worker.evented.emit)

        def done(summary):
            if self._backup_running:
                self._end_backup_progress(dict(summary, done=summary.get("backed_up", 0),
                                               total=self.queue_table.rowCount()))
            self._status(summary.get("message") or "任务已结束")
            self._reload_all()
            QMessageBox.information(self, "任务结果", flows.scheduled_message(summary))

        def failed(message):
            if self._backup_running:
                self._end_backup_progress({"failed": 1, "message": message})
            QMessageBox.warning(self, "任务失败", message)

        self._start_task("scheduled", job, "正在执行本次任务…", stoppable=True,
                         on_ok=done, on_error=failed, on_event=self._on_backup_event)

    def _test_notify(self):
        def done(result):
            if result.get("ok"):
                self._status("已发送测试通知")
            else:
                QMessageBox.warning(self, APP_TITLE, result.get("message") or "发送失败")

        self._start_task("notify", lambda worker, stop: flows.send_test_notify(),
                         "正在发送测试通知…", on_ok=done)

    def _check_tools(self):
        def done(result):
            self.fix_tool.setVisible(not result.get("ok"))
            for label, ok, tip, error in (
                (self.tool_label, result.get("ok"), result.get("version") or result.get("message"), "未找到或无法运行"),
                (self.ffmpeg_label, result.get("ffmpeg"), result.get("ffmpeg"), "未找到，请安装 ffmpeg 后重新检测"),
            ):
                label.setText("✓  可用" if ok else error)
                label.setToolTip(tip or "")
                label.setStyleSheet(f"font-size:15px;color:{theme.GREEN if ok else theme.ORANGE}")
            self._status("工具检测完成")

        self._start_task("tools", lambda worker, stop: flows.check_tools(),
                         "正在检测工具…", on_ok=done)

    def _pick_root(self):
        start = self.root_edit.text().strip() or str(Path.home())
        path = QFileDialog.getExistingDirectory(self, "选择备份目录", start)
        if path:
            self.root_edit.setText(path)
            self._refresh_disk()

    def _pick_ytdlp(self):
        path, _ = QFileDialog.getOpenFileName(self, "选择 yt-dlp 可执行文件", str(Path.home()))
        if path:
            self.ytdlp_edit.setText(path)


def _previous_sources(conn, old_root, new_root):
    previous = old_root.resolve()
    current = new_root.resolve() if new_root else None
    if previous == current:
        return []
    result = []
    known = {(r["media_id"], r["path"]) for r in store.list_external_sources(conn)}
    for row in store.list_favlists(conn):
        if not row["own_dir"]:
            continue
        path = previous / row["own_dir"]
        if path.is_symlink():
            continue
        path = path.resolve()
        key = (row["media_id"], str(path))
        if path.parent != previous or key in known or not path.is_dir():
            continue
        if current and current.is_relative_to(path):
            raise ValueError("新位置不能设在旧收藏夹目录中。")
        result.append(key)
    return result
