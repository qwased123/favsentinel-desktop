"""常驻定时扫描：交给 systemd 用户级 timer 托管。

为什么用 systemd 而不是程序内的定时器：窗口一关、进程一退，进程内定时器就没了；
systemd --user 的 timer 由系统托管，注销再登录也还在，`Persistent=true` 还能把
关机期间错过的那个时点补跑一次。

这里只负责「生成 / 安装 / 卸载 / 查看」单元文件；真正干活的是
`favsentinel run-scheduled`（见 jobs.run_scheduled）。
"""

from __future__ import annotations

import logging
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

from . import config, hostenv

log = logging.getLogger(__name__)

SERVICE_NAME = "favsentinel-scan.service"
TIMER_NAME = "favsentinel-scan.timer"
DEFAULT_TIME = "00:00"

_TIME_RE = re.compile(r"^(\d{1,2})[:：](\d{1,2})$")


class ScheduleError(Exception):
    """时间格式不对，或者没能跟 systemd 说上话。"""


def unit_dir() -> Path:
    """systemd 用户单元目录。测试可用 FAVSENTINEL_SYSTEMD_DIR 指到临时目录。"""
    override = os.environ.get("FAVSENTINEL_SYSTEMD_DIR")
    if override:
        return Path(override)
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / "systemd" / "user"


def parse_time(value) -> tuple[int, int]:
    """把 `"00:00"` / `"23:30"` / `(9, 5)` 解析成 (时, 分)。"""
    if isinstance(value, (tuple, list)) and len(value) == 2:
        hour, minute = int(value[0]), int(value[1])
    else:
        m = _TIME_RE.match(str(value or "").strip())
        if not m:
            raise ScheduleError(f"时间要写成 时:分（例如 00:00），现在是：{value!r}")
        hour, minute = int(m.group(1)), int(m.group(2))
    if not (0 <= hour < 24 and 0 <= minute < 60):
        raise ScheduleError(f"时间超出范围：{hour:02d}:{minute:02d}")
    return hour, minute


def format_time(hour: int, minute: int) -> str:
    return f"{hour:02d}:{minute:02d}"


def _exec_start() -> list[str]:
    """定时任务用什么命令跑起来。

    用解释器的绝对路径，而不是 PATH 里的 `favsentinel`：systemd 用户服务的
    PATH 很窄，找不到虚拟环境里的命令。
    """
    if getattr(sys, "frozen", False):
        return [os.environ.get("APPIMAGE") or sys.executable, "run-scheduled"]
    python = sys.executable or shutil.which("python3") or "python3"
    return [python, "-m", "favsentinel", "run-scheduled"]


def _systemd_quote(arg: str) -> str:
    # systemd performs specifier and environment expansion even inside quotes.
    value = str(arg).replace("%", "%%").replace("$", "$$")
    if not any(c.isspace() or c in '\\"' for c in value):
        return value
    return '"' + value.replace('\\', '\\\\').replace('"', '\\"') + '"'


def service_text(*, backup_root: str = "") -> str:
    lines = [
        "[Unit]",
        "Description=收藏夹守望（FavSentinel）定时扫描与备份",
        "After=default.target",
    ]
    root = (backup_root or "").strip()
    if root:
        # 备份盘没挂载时干脆别跑（否则会当成本地空目录，白下一遍）。
        # 路径要展开 ~、还要按 systemd 的规矩转义：带空格/百分号/美元的值原样写会被截断或忽略
        expanded = Path(root).expanduser()
        # systemd 只认绝对路径，相对路径这一行会被整条忽略；写了反而让人以为绑上了备份盘
        if expanded.is_absolute():
            lines.append(f"RequiresMountsFor={_systemd_quote(expanded)}")
    lines += [
        "",
        "[Service]",
        "Type=oneshot",
        f"ExecStart={' '.join(_systemd_quote(arg) for arg in _exec_start())}",
    ]
    package_parent = Path(__file__).resolve().parent.parent
    if not getattr(sys, "frozen", False) and (package_parent / "favsentinel").is_dir():
        # 源码跑（pip install -e .）时保证能 import 到包
        lines.append(f"Environment={_systemd_quote(f'PYTHONPATH={package_parent}')}")
    lines += [
        "TimeoutStartSec=12h",
        "TimeoutStopSec=30",
        "Nice=10",
        "IOSchedulingClass=idle",
        "",
        "[Install]",
        "WantedBy=default.target",
    ]
    return "\n".join(lines) + "\n"


def timer_text(hour: int, minute: int) -> str:
    return "\n".join(
        [
            "[Unit]",
            "Description=每天定时扫描 B 站收藏夹",
            "",
            "[Timer]",
            f"OnCalendar=*-*-* {hour:02d}:{minute:02d}:00",
            "Persistent=true",
            "AccuracySec=1min",
            f"Unit={SERVICE_NAME}",
            "",
            "[Install]",
            "WantedBy=timers.target",
        ]
    ) + "\n"


def _systemctl(*args: str) -> tuple[bool, str]:
    exe = shutil.which("systemctl")
    if not exe:
        return False, "没找到 systemctl（这台机器没有 systemd？）"
    try:
        proc = subprocess.run(
            [exe, "--user", *args],
            capture_output=True,
            text=True,
            timeout=30,
            env=hostenv.host_env(),
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return False, f"systemctl 执行失败：{exc}"
    out = (proc.stdout or "") + (proc.stderr or "")
    return proc.returncode == 0, out.strip()


def systemd_available() -> bool:
    ok, _ = _systemctl("is-system-running")
    if ok:
        return True
    # 有的环境下 is-system-running 在 degraded 时返回非 0，但依然可用
    ok2, out = _systemctl("show", "-p", "Version", "--value")
    return ok2 and bool(out)


def status(cfg: dict | None = None) -> dict:
    cfg = cfg or {}
    d = unit_dir()
    installed = (d / TIMER_NAME).exists() and (d / SERVICE_NAME).exists()
    # 配置里的时间可能被手改坏：别把原文当成「生效时间」报出去
    try:
        shown_time = format_time(*parse_time(cfg.get("schedule_time") or DEFAULT_TIME))
        bad_time = ""
    except ScheduleError as exc:
        shown_time = ""
        bad_time = str(exc)
    info: dict = {
        "available": systemd_available(),
        "installed": installed,
        "enabled": None,
        "active": None,
        "next": "",
        "last": "",
        "time": shown_time,
        "unit_dir": str(d),
        "service": SERVICE_NAME,
        "timer": TIMER_NAME,
    }
    if not info["available"]:
        info["message"] = "这台机器没有可用的 systemd 用户服务，定时扫描装不上"
    elif installed:
        ok, out = _systemctl("is-enabled", TIMER_NAME)
        info["enabled"] = ok and out.strip() == "enabled"
        ok2, out2 = _systemctl("is-active", TIMER_NAME)
        info["active"] = ok2 and out2.strip() == "active"
        # 一次 show 取两个时间属性：每次 systemctl 都是新进程，状态页刷新不该连开四次。
        # 不带 --value，按 Key=Value 解析：空属性不会把后一项挤到前一项的位置。
        ok3, times = _systemctl(
            "show", "-p", "NextElapseUSecRealtime", "-p", "LastTriggerUSec", TIMER_NAME
        )
        values: dict[str, str] = {}
        if ok3:
            for line in times.splitlines():
                key, sep, value = line.partition("=")
                if sep:
                    values[key.strip()] = value.strip()
        for key, prop in (("next", "NextElapseUSecRealtime"), ("last", "LastTriggerUSec")):
            value = values.get(prop, "")
            if value and value.lower() not in {"n/a", "infinity"}:
                info[key] = value
        if not info["enabled"]:
            info["message"] = "单元在，但没启用"
        elif not info["active"]:
            # 启用≠在计时：手动 stop 过、或上次 start 失败时会停在这儿
            info["message"] = "定时扫描已启用，但当前没在计时"
        else:
            info["message"] = "定时扫描已开启"
            if shown_time:
                try:
                    timer = (d / TIMER_NAME).read_text(encoding="utf-8", errors="ignore")
                except OSError:
                    timer = ""
                if f"OnCalendar=*-*-* {shown_time}:00" not in timer:
                    info["time_mismatch"] = True
                    info["next"] = ""
                    info["message"] = "系统定时与保存时间不一致，请重新应用。"
    else:
        info["message"] = "定时扫描没开"
        # 单元文件不在时，下次运行时间无法问 systemd；只能看配置里的时间
    if bad_time:
        info["time_invalid"] = True
        info["next"] = ""
        info["message"] += f"；配置里的时间无效（{bad_time}），没有应用"
    return info


def discard_units() -> int:
    """删掉残留的（未启用）单元文件；开启定时失败回滚时调用，返回删掉的文件数。"""
    d = unit_dir()
    removed = 0
    for name in (TIMER_NAME, SERVICE_NAME):
        path = d / name
        if path.exists():
            try:
                path.unlink()
                removed += 1
            except OSError:
                pass
    return removed


def apply_config(
    cfg: dict, updates: dict, *, on_progress=None
) -> tuple[dict, dict, bool]:
    """保存本次更新并同步 systemd；失败时恢复原设置。

    CLI 的 `schedule on/off` 与桌面设置页共用这一套；返回 (cfg, status, failed)。
    只有「原本没启用、这次开启失败」时才清残留单元：别把用户原有的单元误删。
    """
    old_enabled = bool(cfg.get("schedule_enabled"))
    timer_existed = (unit_dir() / TIMER_NAME).exists()
    original = cfg.copy()
    cfg.update(updates)
    if on_progress:
        on_progress("正在保存配置…")
    config.save_config(cfg)
    if on_progress:
        on_progress("正在应用定时设置…")
    try:
        info = sync(cfg)
    except (OSError, ScheduleError) as exc:
        info = {"sync_error": True, "message": str(exc)}
    want = bool(cfg.get("schedule_enabled"))
    # enabled 只表示已设置开机启用。start 失败时它仍为真，但计时器不会触发。
    running = info.get("installed") and info.get("enabled") and info.get("active")
    failed = bool(info.get("time_invalid") or info.get("time_mismatch") or info.get("sync_error")) or (
        not running if want else bool(info.get("installed"))
    )
    if failed:
        cfg.clear()
        cfg.update(original)
        config.save_config(cfg)
        try:
            if old_enabled:
                # 改时间时可能已覆盖单元才在 enable 阶段失败，须同步恢复旧时间。
                restored = sync(cfg)
                if not restored.get("active") or restored.get("sync_error"):
                    raise ScheduleError(restored.get("message") or "请重新应用定时设置。")
            elif want and info.get("installed"):
                if info.get("enabled") and not timer_existed:
                    remove()
                elif info.get("enabled") is False:
                    discard_units()
        except (OSError, ScheduleError) as exc:
            info["message"] = f"{info.get('message', '')}。已恢复配置，系统任务需重新确认：{exc}"
    return cfg, info, failed


def install(cfg: dict) -> dict:
    """按配置写入并启用单元。cfg 里读 schedule_time / backup_root。"""
    hour, minute = parse_time(cfg.get("schedule_time") or DEFAULT_TIME)
    if not systemd_available():
        raise ScheduleError("这台机器没有可用的 systemd 用户服务，没法做常驻定时")
    d = unit_dir()
    d.mkdir(parents=True, exist_ok=True)
    (d / SERVICE_NAME).write_text(service_text(backup_root=cfg.get("backup_root") or ""), encoding="utf-8")
    (d / TIMER_NAME).write_text(timer_text(hour, minute), encoding="utf-8")
    ok, out = _systemctl("daemon-reload")
    if not ok:
        raise ScheduleError(f"daemon-reload 失败：{out}")
    ok, out = _systemctl("enable", "--now", TIMER_NAME)
    if not ok:
        raise ScheduleError(f"启用定时器失败：{out}")
    log.info("已安装定时扫描：每天 %s", format_time(hour, minute))
    return status(cfg)


def remove() -> dict:
    d = unit_dir()
    if not systemd_available():
        raise ScheduleError("无法连接系统定时服务，未关闭定时任务。")
    ok, message = _systemctl("disable", "--now", TIMER_NAME)
    if not ok:
        raise ScheduleError(f"关闭定时任务失败：{message}")
    for name in (TIMER_NAME, SERVICE_NAME):
        p = d / name
        if p.exists():
            p.unlink()
    ok, message = _systemctl("daemon-reload")
    if not ok:
        raise ScheduleError(f"系统没有重新加载定时设置：{message}")
    log.info("已卸载定时扫描")
    return status()


def sync(cfg: dict) -> dict:
    """让系统状态跟上配置：该装的装、该撤的撤、时间或命令变了要重装。

    配置里 schedule_enabled 为真 ⇒ 单元存在、时间一致、ExecStart 也指向当前可执行文件；
    否则单元不该在。AppImage 挪了位置也能靠这里自动纠正（重存一次设置即可）。
    """
    want = bool(cfg.get("schedule_enabled"))
    d = unit_dir()
    installed = (d / TIMER_NAME).exists() and (d / SERVICE_NAME).exists()
    try:
        hour, minute = parse_time(cfg.get("schedule_time") or DEFAULT_TIME)
    except ScheduleError as exc:
        # 时间非法就保持原样：以前静默落回 00:00，界面却按配置原文说「每天 25:99」
        if want:
            log.warning("定时时间非法，保留现有单元不动：%s", exc)
            info = status(cfg)
            info["message"] = f"配置里的定时时间不对（{exc}），定时单元没动"
            return info
        hour, minute = None, None
    up_to_date = False
    if installed and hour is not None:
        timer_now = (d / TIMER_NAME).read_text(encoding="utf-8", errors="ignore")
        service_now = (d / SERVICE_NAME).read_text(encoding="utf-8", errors="ignore")
        up_to_date = (
            f"OnCalendar=*-*-* {hour:02d}:{minute:02d}:00" in timer_now
            and service_now == service_text(backup_root=cfg.get("backup_root") or "")
        )
    try:
        if want and not up_to_date:
            return install(cfg)
        if not want and installed:
            return remove()
        if want and installed:
            # 单元文本对但 timer 没启用（上次 enable 失败或被人 disable）：补一次 enable --now
            ok, out = _systemctl("is-enabled", TIMER_NAME)
            if not (ok and out.strip() == "enabled"):
                ok2, out2 = _systemctl("enable", "--now", TIMER_NAME)
                if not ok2:
                    raise ScheduleError(f"单元在，但启用失败：{out2}")
            else:
                # 已启用但没在计时（被 stop 过）：补一次 start，状态页才不会「已开启」却永不跑
                ok2, out2 = _systemctl("is-active", TIMER_NAME)
                if not (ok2 and out2.strip() == "active"):
                    ok3, out3 = _systemctl("start", TIMER_NAME)
                    if not ok3:
                        raise ScheduleError(f"单元已启用，但启动失败：{out3}")
    except ScheduleError as exc:
        log.warning("定时扫描同步失败：%s", exc)
        info = status(cfg)
        info["sync_error"] = True
        info["message"] = str(exc)
        return info
    return status(cfg)
