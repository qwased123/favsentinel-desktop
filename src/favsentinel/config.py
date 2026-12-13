"""配置与凭据的读写。

- 配置：`~/.config/favsentinel/config.json`
- 凭据：`~/.config/favsentinel/credentials.json`（0600，只存本地）
- 状态库：`~/.config/favsentinel/state.db`

见 docs/SPEC.md §4、§8。
"""

from __future__ import annotations

import json
import logging
import os
import sys
from datetime import datetime
from pathlib import Path

from .fileutil import atomic_write_text

APP_NAME = "favsentinel"
WIN_APP_NAME = "FavSentinel"

log = logging.getLogger(__name__)

DEFAULT_CONFIG: dict = {
    "backup_root": "",          # 向导里选；为空表示还没走完向导
    "verify_budget": 60,        # 每次扫描最多调用多少次「核实」接口
    "request_min_interval": 0.6,  # 请求最小间隔（秒），另加随机抖动
    "download_concurrency": 2,
    "rate_limit": "",           # 例如 "5M"，空表示不限速
    "ytdlp_path": "",           # 空 = 自动寻找（PATH → 当前 Python 的 yt_dlp 模块）
    "extra_ytdlp_args": "",     # 追加给 yt-dlp 的参数（原样透传）
    "notify": True,             # 状态变化时弹桌面通知
    "covers": True,             # 「视频」页显示封面（会联网取图，取到后缓存在本机）
    "schedule_enabled": False,  # 常驻定时扫描（systemd 用户 timer）
    "schedule_time": "00:00",   # 定时扫描的时刻，HH:MM
    "auto_backup": True,         # 定时扫描之后顺带把没备份的下下来
}


def verify_budget(cfg: dict | None = None) -> int:
    """「每次扫描核实上限」的唯一口径：缺失/None → 默认值，0 就是 0，夹到 [0, 1000]。

    界面和定时管线都调这里，别再各自写 or 60 / or 0——那样 0 会被吃成 60。
    """
    raw = (cfg or {}).get("verify_budget")
    if raw is None:
        return int(DEFAULT_CONFIG["verify_budget"])
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError):
        return int(DEFAULT_CONFIG["verify_budget"])
    return max(0, min(1000, value))


def backup_root(cfg: dict | None = None) -> Path | None:
    """备份根目录的唯一口径：空值 → None；`~/x` 展开成绝对路径。

    以前 downloader 自己 strip 后按相对路径 mkdir / 查磁盘余量，配成 `~/收藏夹备份` 会在
    当前目录造一个 `./~` 目录、还在错误的位置判断空间，而真正下载却落到 $HOME 下。
    """
    raw = str((cfg or {}).get("backup_root") or "").strip()
    return Path(raw).expanduser() if raw else None


def config_dir() -> Path:
    xdg = os.environ.get("XDG_CONFIG_HOME")
    if xdg:
        return Path(xdg) / APP_NAME
    if sys.platform == "win32":
        base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        return Path(base) / WIN_APP_NAME
    return Path.home() / ".config" / APP_NAME


def cache_dir() -> Path:
    """可丢可重建的缓存（视频封面），Linux 放 XDG_CACHE_HOME，Windows 放 LocalAppData\\FavSentinel\\cache。"""
    xdg = os.environ.get("XDG_CACHE_HOME")
    if xdg:
        return Path(xdg) / APP_NAME
    if sys.platform == "win32":
        return config_dir() / "cache"
    return Path.home() / ".cache" / APP_NAME


def covers_dir() -> Path:
    """失效视频的封面留证（跟 state.db 同级，属于数据不是缓存，别随手清）。"""
    return config_dir() / "covers"


def ensure_dirs() -> Path:
    d = config_dir()
    (d / "logs").mkdir(parents=True, exist_ok=True)
    # 库/WAL、凭据、日志与封面留证都在这个目录下：同机其他用户不该读
    try:
        os.chmod(d, 0o700)
    except OSError:
        pass  # 只读文件系统/权限不属于自己：目录能建就用，别让程序起不来
    return d


def config_path() -> Path:
    return config_dir() / "config.json"


def credentials_path() -> Path:
    return config_dir() / "credentials.json"


def db_path() -> Path:
    return config_dir() / "state.db"


def _atomic_write(path: Path, text: str, mode: int | None = None) -> None:
    # 配置与凭据怕断电留下半截：这里要求 fsync 后再 replace
    atomic_write_text(path, text, mode=mode, durable=True)


def request_interval(cfg: dict | None = None) -> float:
    """请求最小间隔的唯一口径：缺失/坏值 → 默认 0.6，显式 0 就是 0（不节流）。"""
    raw = (cfg or {}).get("request_min_interval")
    if raw is None or raw == "":
        return float(DEFAULT_CONFIG["request_min_interval"])
    try:
        return max(0.0, float(str(raw).strip()))
    except (TypeError, ValueError):
        return float(DEFAULT_CONFIG["request_min_interval"])


def _coerce_config_value(default, value):
    """按默认值的类型收拢：手改成 `"false"` 的开关不能反向生效，坏值退回默认。"""
    if isinstance(default, bool):
        return value if isinstance(value, bool) else default
    if isinstance(default, int):
        try:
            return int(value)
        except (TypeError, ValueError):
            return default
    if isinstance(default, float):
        try:
            return float(value)
        except (TypeError, ValueError):
            return default
    if isinstance(default, str):
        return value if isinstance(value, str) else default
    return value


def load_config() -> dict:
    cfg = dict(DEFAULT_CONFIG)
    p = config_path()
    if not p.exists():
        return cfg
    try:
        text = p.read_text(encoding="utf-8")
    except OSError as exc:
        log.warning("配置文件读不出来（%s），这一轮先用默认配置", exc)
        return cfg
    except UnicodeDecodeError as exc:
        # 手改成 GBK 等非 UTF-8：以前这里直接抛，连 paths 都跑不了；跟坏 JSON 一样留证据再回默认
        bad = p.with_name(f"{p.name}.bad-{datetime.now().strftime('%Y%m%d-%H%M%S')}")
        try:
            p.replace(bad)
            log.warning("配置文件不是 UTF-8（%s），已改名到 %s，这一轮先用默认配置", exc, bad)
        except OSError as move_exc:
            log.warning("配置文件不是 UTF-8（%s），改名备份也失败（%s），这一轮先用默认配置", exc, move_exc)
        return cfg
    try:
        data = json.loads(text)
    except ValueError as exc:
        # 坏 JSON 以前静默回默认值，下次保存就把用户配置整个覆盖掉：留一份现场再回默认
        bad = p.with_name(f"{p.name}.bad-{datetime.now().strftime('%Y%m%d-%H%M%S')}")
        try:
            p.replace(bad)
            log.warning("配置文件不是合法 JSON（%s），已改名到 %s，这一轮先用默认配置", exc, bad)
        except OSError as move_exc:
            log.warning("配置文件不是合法 JSON（%s），改名备份也失败（%s），这一轮先用默认配置", exc, move_exc)
        return cfg
    if not isinstance(data, dict):
        return cfg  # 整个文件不是对象（比如手写成了数组）：按默认配置跑，别抛 TypeError
    for key, value in data.items():
        cfg[key] = _coerce_config_value(DEFAULT_CONFIG[key], value) if key in cfg else value
    return cfg


def save_config(cfg: dict) -> None:
    _atomic_write(config_path(), json.dumps(cfg, ensure_ascii=False, indent=2))


def load_credentials() -> dict:
    """返回 {cookies: {name: value}, mid: ..., uname: ...}；不存在则空 dict。"""
    p = credentials_path()
    if not p.exists():
        return {}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (ValueError, OSError):
        return {}
    if not isinstance(data, dict):
        return {}
    return data


def save_credentials(data: dict) -> None:
    _atomic_write(credentials_path(), json.dumps(data, ensure_ascii=False, indent=2), mode=0o600)
