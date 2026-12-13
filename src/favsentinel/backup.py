"""本地备份盘点与「已备份 / 未备份」比对（docs/SPEC.md §5、§6）。

两条硬规则：

1. **磁盘是真相，状态库只是缓存。** 每次盘点都实扫目录，重写 `backup_file`；删掉状态库也能重建。
2. **认领的外部来源只读。** 只读它的账本与文件名；程序对它的写操作 = 零。

先按来源检查已知分 P 和音画轨，再按夹内 BV 合并。自有账本缺文件要补下，
只在认领账本中出现的 BV 保留去重并提示用户核对。
"""

from __future__ import annotations

import json
import os
import re
import stat
from collections import defaultdict
from pathlib import Path

from . import store
from .fileutil import atomic_write_bytes

ARCHIVE_NAME_HINT = "yt-dlp-archive"
ARCHIVE_LINE = re.compile(r"^(?P<source>[A-Za-z0-9_.-]+)\s+(?P<id>BV[0-9A-Za-z]{10}(?:_p\d+)?)\s*$")
BV_ANYWHERE = re.compile(r"(BV[0-9A-Za-z]{10})(?:_p(\d+))?")
BRACKET_BV = re.compile(r"\[(BV[0-9A-Za-z]{10})(?:_p(\d+))?\]")
TRACK = re.compile(r"\.f(?P<fmt>\d+)\.(?P<ext>mp4|m4a|webm|flac|mp3|aac|opus|mov)$", re.IGNORECASE)
VIDEO_EXT = {".mp4", ".mkv", ".webm", ".flv", ".mov", ".ts", ".m2ts"}
AUDIO_EXT = {".m4a", ".mp3", ".flac", ".aac", ".opus", ".wav"}
JUNK_EXT = {".part", ".ytdl", ".tmp", ".json", ".png", ".jpg", ".webp", ".txt", ".db", ".db-wal", ".db-shm"}


def _video_part(token: str, *, require_number: bool = False) -> tuple[str, int] | None:
    matches = BRACKET_BV.findall(token) or BV_ANYWHERE.findall(token)
    if not matches:
        return None
    bvid, part = matches[-1]
    if len(part) > 9 or (require_number and not part):
        return None
    return bvid, max(1, int(part or 1))


def base_bv(token: str) -> str | None:
    """把 `BV1A7GrzKELW_p2` / `[BV1A7GrzKELW]` 都归一成 `BV1A7GrzKELW`。

    文件名模板把下载的 id 放在末尾的 `[id]` 里，标题里出现别的 BV 时不能拿第一个。
    """
    part = _video_part(token or "")
    return part[0] if part else None


def name_has_bv(name: str, bvid: str) -> bool:
    """文件名是否属于这个 BV：优先看 `[id]` / `[id_pN]` 字段，旧的无括号名再按边界匹配。"""
    text = name or ""
    bracketed = BRACKET_BV.findall(text)
    if bracketed:
        return str(bvid) == bracketed[-1][0]
    return re.search(rf"(?<![0-9A-Za-z]){re.escape(str(bvid))}(?![0-9A-Za-z])", text) is not None


def archive_part(line: str) -> tuple[str, int] | None:
    line = line.strip()
    if not line or line.startswith("#"):
        return None
    match = ARCHIVE_LINE.match(line)
    if match:
        if match.group("source").lower() != "bilibili":
            return None
        return _video_part(match.group("id"))
    return _video_part(line.split()[0])


def parse_archive_text(text: str) -> set[str]:
    """解析 yt-dlp 账本正文 → 基础 BV 集合（分P后缀在这里被归一）。"""
    return {part[0] for line in text.splitlines() if (part := archive_part(line))}


def read_archive(path: Path) -> set[str]:
    try:
        return parse_archive_text(path.read_text(encoding="utf-8", errors="replace"))
    except OSError:
        return set()


def find_archives(directory: Path) -> list[Path]:
    """目录里的 yt-dlp 账本（含隐藏文件，如 `.yt-dlp-archive.txt`）。"""
    if not directory.is_dir():
        return []
    found = []
    for p in sorted(directory.iterdir()):
        if not p.is_file():
            continue
        name = p.name.lower()
        if ARCHIVE_NAME_HINT in name and name.endswith(".txt"):
            found.append(p)
    return found


def classify_file(path: Path) -> str | None:
    """文件在备份里的角色；返回 None 表示这不是一个视频文件。"""
    name = path.name
    if name.startswith(".") or path.is_dir():
        return None
    m = TRACK.search(name)
    if m:
        ext = m.group("ext").lower()
        if f".{ext}" in VIDEO_EXT:
            return "video_track"
        if f".{ext}" in AUDIO_EXT:
            return "audio_track"
        return "other"
    ext = path.suffix.lower()
    if ext in JUNK_EXT:
        return None
    if ext in VIDEO_EXT:
        return "merged"
    if ext in AUDIO_EXT:
        return "merged_audio"
    return None


def complete_parts(files: list[tuple[int, str]]) -> set[int]:
    """合并成品或同一分 P 的音画双轨才算齐全。"""
    tracks = defaultdict(set)
    for number, kind in files:
        tracks[number].add(kind)
    return {
        number for number, kinds in tracks.items()
        if kinds & {"merged", "merged_audio"} or {"video_track", "audio_track"} <= kinds
    }


def _inventory_paths(directory: Path):
    """只进一层标题目录，排除临时目录、符号链接目录和嵌套收藏夹。"""
    with os.scandir(directory) as entries:
        for entry in entries:
            path = Path(entry.path)
            if not entry.is_dir(follow_symlinks=False):
                yield path
                continue
            marker = path / ".favsentinel"
            if entry.name.startswith(".") or marker.is_symlink() or marker.exists():
                continue
            with os.scandir(path) as children:
                for child in children:
                    if "_p" in child.name and child.is_file(follow_symlinks=False):
                        yield Path(child.path)


def scan_dir(directory, *, media_id=None, source: str = "own", unmatched=None) -> list[dict]:
    """按收藏夹根目录记账，兼容平铺成品和一级标题目录内的分 P 文件。"""
    directory = Path(directory)
    scope = str(directory)
    records: list[dict] = []
    if not directory.is_dir():
        return records

    files = defaultdict(list)
    expected = defaultdict(int)
    for p in _inventory_paths(directory):
        nested = p.parent != directory
        if not nested and ARCHIVE_NAME_HINT in p.name.lower() and p.suffix.lower() == ".txt" and p.is_file():
            entries = set()
            for line in p.read_text(encoding="utf-8", errors="replace").splitlines():
                if part := archive_part(line):
                    bv, number = part
                    expected[bv] = max(expected[bv], number)
                    entries.add(bv)
            for bv in sorted(entries):
                records.append({
                    "scope": scope, "bvid": bv, "path": str(p), "media_id": media_id,
                    "source": source, "kind": "archive", "size_bytes": None,
                })
            continue
        part = _video_part(p.name, require_number=nested)
        if not part or not (kind := classify_file(p)):
            if unmatched is not None and classify_file(p):
                unmatched.append(str(p))
            continue
        bv, number = part
        expected[bv] = max(expected[bv], number)
        try:
            info = p.stat()
        except FileNotFoundError:
            continue  # 悬空链接或刚刚移走的文件
        if not stat.S_ISREG(info.st_mode) or not info.st_size:
            continue
        files[bv, p.parent].append((number, kind))
        records.append(
            {
                "scope": scope, "bvid": bv, "path": str(p), "media_id": media_id,
                "source": source, "kind": kind, "size_bytes": info.st_size, "part": number,
            }
        )

    # 在同一个实际目录内配对音画轨，再合并各目录完整的分 P。
    by_folder = {key: complete_parts(items) for key, items in files.items()}
    complete = defaultdict(set)
    for (bv, _folder), parts in by_folder.items():
        complete[bv].update(parts)
    for record in records:
        bv = record["bvid"]
        record["expected_parts"] = expected[bv]
        if record["kind"] != "archive":
            number = record["part"]
            paired = number in by_folder[bv, Path(record["path"]).parent]
            record["complete_part"] = number if paired else None
            if not paired or len(complete[bv]) != expected[bv]:
                record["kind"] = "incomplete"
    return records


def update_archive(archive, bvid: str | None, entries: bytes = b"") -> int:
    """原子追加或替换指定 BV 的登记，逐字节保留其他行、注释及其换行符。"""
    path = Path(archive)
    if path.is_symlink():
        raise OSError(f"账本是符号链接，已跳过写入：{path}")
    previous = path.read_bytes() if path.exists() else b""
    removed = 0
    if bvid:
        lines = previous.splitlines(keepends=True)
        kept = [
            line for line in lines
            if not (part := archive_part(line.decode("utf-8", errors="replace"))) or part[0] != bvid
        ]
        removed = len(lines) - len(kept)
        previous = b"".join(kept)
    if removed or entries:
        if previous and entries and not previous.endswith(b"\n"):
            previous += b"\n"
        atomic_write_bytes(path, previous + entries, durable=True)
    return removed


def unregister_archive(archive, bvid: str) -> int:
    """补下成功后，在其他自有账本里移除旧记录。"""
    path = Path(archive)
    if not bvid or path.is_symlink() or not path.is_file():
        return 0
    return update_archive(path, bvid)


DIRNAME_MAX_BYTES = 120  # 目录名上限（字节）：超长标题会让 mkdir 直接 Errno 36
_WIN_RESERVED_NAMES = frozenset(
    {"CON", "PRN", "AUX", "NUL"}
    | {f"COM{i}" for i in range(1, 10)}
    | {f"LPT{i}" for i in range(1, 10)}
)


def safe_dirname(title: str, media_id: str = "") -> str:
    """收藏夹标题 → 目录名。去掉路径分隔符、控制字符与 Windows 保留设备名，空标题退回 media_id。

    按 UTF-8 字节截到 120：B 站标题可以很长，整串拿去 mkdir 会 ENAMETOOLONG，
    而 own_dir 那时已经落库，下一次只会反复失败。截断不能切出半个汉字。
    """
    cleaned = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", (title or "").strip())
    cleaned = cleaned.strip(". ")
    if len(cleaned.encode("utf-8")) > DIRNAME_MAX_BYTES:
        cleaned = cleaned.encode("utf-8")[:DIRNAME_MAX_BYTES].decode("utf-8", "ignore").strip(". ")
    if cleaned and cleaned.split(".", 1)[0].upper() in _WIN_RESERVED_NAMES:
        cleaned = f"_{cleaned}"
    return cleaned or (safe_dirname(str(media_id)) if media_id else "")


def own_dir_name(title: str, media_id: str, all_titles: dict[str, str]) -> str:
    """同一个备份根目录下避免两个夹撞名：撞了就补上 media_id。"""
    base = safe_dirname(title, media_id) or "id"
    same = [mid for mid, t in all_titles.items() if safe_dirname(t, mid) == base]
    if len(same) > 1 and str(media_id) in same:
        return f"{base} [{safe_dirname(str(media_id))[:24] or 'id'}]"
    return base


def multipart_dir(parent: Path, title: str, bvid: str, previous: str = "") -> tuple[Path, bool]:
    """多 P 共用标题目录。只复用空目录或本 BV 的目录，撞名时附加 BV 号。"""
    base = safe_dirname(title, bvid)
    if not re.fullmatch(r"BV[0-9A-Za-z]{10}", bvid):
        raise ValueError("无效的多 P 视频编号")
    if parent.is_symlink():
        raise OSError("收藏夹目录已变为符号链接")
    # 以前盘点到的目录优先，改标题后补下不分散到两个目录。
    def candidates():
        if previous and Path(previous).name == previous and not previous.startswith("."):
            yield previous
        yield base
        yield f"{base} [{bvid}]"
        for n in range(2, 1001):
            yield f"{base} [{bvid}] ({n})"

    for name in candidates():
        folder = parent / name
        try:
            folder.mkdir()
            return folder, True
        except FileExistsError:
            pass
        if folder.is_symlink() or not folder.is_dir():
            continue
        marker = folder / ".favsentinel"
        if marker.is_symlink() or marker.exists():
            continue
        contents = list(folder.iterdir())
        owners = {
            base_bv(p.name) for p in contents if not p.is_symlink() and classify_file(p)
        }
        if not contents or owners == {bvid}:
            return folder, False
    raise OSError("没有可用的多 P 视频目录")


def numbered_filename(name: str, bvid: str) -> str:
    """个别下载结果的第一 P 只有裸 BV，归入标题目录时补齐 _p1。"""
    if _video_part(name, require_number=True):
        return name
    matches = list(BRACKET_BV.finditer(name)) or list(BV_ANYWHERE.finditer(name))
    if not matches or matches[-1][1] != bvid:
        raise ValueError("下载文件名与视频编号不符")
    pos = matches[-1].end(1)
    return name[:pos] + "_p1" + name[pos:]


def _manifest_media_id(directory: Path) -> str | None:
    """没有快照返回 None，归属无法确认返回空串，避免覆盖损坏的旧快照。"""
    path = directory / ".favsentinel" / "manifest.json"
    if path.is_symlink():
        return ""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        return ""
    return str(data.get("media_id") or "") if isinstance(data, dict) else ""


def _file_id(folder: Path) -> str:
    info = folder.stat()
    return f"{info.st_dev}:{info.st_ino}"


def validate_backup_root(conn, root) -> None:
    path = Path(root).expanduser().resolve()
    if any(path.is_relative_to(Path(src["path"]).resolve()) for src in store.list_external_sources(conn)):
        raise ValueError("备份根目录位于只读认领目录中，请另选备份根目录")


class DirectoryMap:
    """一次加载目录归属，供多夹页面共用。实际写入前用最新登记重新解析。"""

    def __init__(self, conn, backup_root, rows=None):
        self.conn = conn
        self.root = Path(backup_root).expanduser().resolve() if backup_root else None
        rows = store.list_favlists(conn) if rows is None else rows
        self.titles = {r["media_id"]: r["title"] for r in rows}
        self.names = {r["media_id"]: r["own_dir"] for r in rows}
        self.owners = {r["path"]: r for r in conn.execute("SELECT * FROM managed_dir")}
        self.external = defaultdict(list)
        self.protected = set()
        for src in store.list_external_sources(conn):
            self.external[src["media_id"]].append(src)
            self.protected.add(Path(src["path"]).resolve())
        self.root_protected = bool(self.root and any(self.root.is_relative_to(p) for p in self.protected))
        self.manifests = None

    def _available(self, folder: Path, mid: str) -> bool:
        if folder.parent != self.root or folder.name in ("", ".", "..") or folder.is_symlink():
            return False
        owner = self.owners.get(str(folder))
        if owner and owner["media_id"] != mid:
            return False
        if any(name == folder.name and key != mid for key, name in self.names.items()):
            return False
        for path in self.protected:
            # 另一夹只读引用已建立的自有目录，不改变原夹对它的管理权。
            if path == folder and owner and folder.is_dir() and owner["file_id"] == _file_id(folder):
                continue
            if folder.is_relative_to(path) or path.is_relative_to(folder):
                return False
        if not folder.exists():
            return True
        if not folder.is_dir() or (folder / ".favsentinel").is_symlink():
            return False
        return _manifest_media_id(folder) in (None, mid)

    def own(self, mid: str, *, create=False) -> Path:
        root = self.root
        if root is None or self.root_protected:
            raise ValueError("备份根目录位于只读认领目录中，请另选备份根目录")
        pinned = self.names[mid]
        if pinned and self._available(root / pinned, mid):
            folder = root / pinned
        else:
            name = own_dir_name(self.titles[mid], mid, self.titles)
            folder = root / name
            if not folder.is_dir() or not self._available(folder, mid):
                if self.manifests is None:
                    self.manifests = {}
                    if root.is_dir():
                        for child in sorted(root.iterdir()):
                            if child.is_symlink() or not child.is_dir() or (child / ".favsentinel").is_symlink():
                                continue
                            if owner := _manifest_media_id(child):
                                self.manifests.setdefault(owner, child)
                folder = self.manifests.get(mid, folder)
            suffix = 0
            while not self._available(folder, mid):
                suffix += 1
                tag = safe_dirname(mid)[:24] or "id"
                folder = root / (f"{name} [{tag}]" if suffix == 1 else f"{name} [{tag}-{suffix}]")
            self.conn.execute("UPDATE favlist SET own_dir=? WHERE media_id=?", (folder.name, mid))
            self.conn.commit()
            self.names[mid] = folder.name
        if create:
            folder.mkdir(exist_ok=True)
            if not self._available(folder, mid):
                raise ValueError(f"备份目录归属已变化，停止写入：{folder}")
            file_id = _file_id(folder)
            owner = self.owners.get(str(folder))
            if not owner or owner["file_id"] != file_id:
                updated = self.conn.execute(
                    """INSERT INTO managed_dir(path, media_id, file_id) VALUES (?, ?, ?)
                       ON CONFLICT(path) DO UPDATE SET file_id=excluded.file_id
                       WHERE managed_dir.media_id=excluded.media_id""",
                    (str(folder), mid, file_id),
                )
                self.conn.commit()
                if not updated.rowcount:
                    raise ValueError(f"备份目录已被其他收藏夹使用，停止写入：{folder}")
                self.owners[str(folder)] = {"media_id": mid, "file_id": file_id}
        return folder

    def sources(self, mid: str, *, cached=False) -> list[dict]:
        out = []
        own = None
        if self.root and not self.root_protected:
            if not cached:
                own = self.own(mid)
            elif name := self.names[mid]:
                # 桌面读缓存不探测磁盘、不替尚未盘点的夹分配目录。
                own = self.root / name
            if own is not None:
                out.append({"path": str(own), "source": "own", "writable": not cached})
        for src in self.external[mid]:
            if Path(src["path"]) != own:
                out.append({"path": src["path"], "source": "external", "writable": False, "note": src["note"]})
        return out


def resolve_own_dir(conn, row, backup_root: str, *, create: bool = True) -> Path:
    """保留原有目录名，只有归属冲突或路径不再安全时才另选目录。"""
    return DirectoryMap(conn, backup_root).own(str(row["media_id"]), create=create)


def sources_of(conn, row, backup_root: str | None) -> list[dict]:
    return DirectoryMap(conn, backup_root).sources(str(row["media_id"]))


def claim_source(conn, row, root, path, note="") -> dict:
    """重复认领时保留原登记，盘点通过后才更新备注。"""
    mid = str(row["media_id"])
    path = store.normalize_source_path(path)
    if root and Path(root).expanduser().resolve().is_relative_to(path):
        raise ValueError("认领目录不能包含当前备份根目录，请先另选备份根目录")
    previous = conn.execute(
        "SELECT note FROM external_source WHERE media_id=? AND path=?", (mid, path)
    ).fetchone()
    owner = None
    if previous is None:
        owner = conn.execute(
            "SELECT file_id FROM managed_dir WHERE path=? AND media_id=?", (path, mid)
        ).fetchone()
        if owner and root and Path(path).parent == Path(root).expanduser().resolve() and (
            Path(path).is_dir() and owner["file_id"] == _file_id(Path(path))
        ):
            raise ValueError("这是该收藏夹正在使用的自有目录，无需重复认领")
        store.add_external_source(conn, mid, path, note)
    try:
        result = refresh_inventory(conn, row, root)
    except Exception:
        if previous is None:
            store.remove_external_source(conn, mid, path)
        raise
    if previous is not None and note and note != previous["note"]:
        store.add_external_source(conn, mid, path, note)
    if owner:
        # 换根后主动把原目录认领为只读，切回旧根也不能恢复写权限。
        conn.execute("DELETE FROM managed_dir WHERE path=? AND media_id=?", (path, mid))
        conn.commit()
    return result


def source_readable(path) -> bool:
    """来源目录能不能扫：目录不存在（外置盘没挂）或没读权限都不行。"""
    p = Path(path)
    return p.is_dir() and os.access(p, os.R_OK | os.X_OK)


def preview_source(target, videos: dict[str, str]) -> dict:
    """只按真实文件匹配。账本不等于找到了视频，分 P 和音画轨按 BV 合并。"""
    if not source_readable(target):
        raise ValueError("无法读取这个目录，请检查磁盘连接和访问权限。")
    unmatched, matched = [], {}
    for row in scan_dir(target, source="external", unmatched=unmatched):
        if row["kind"] == "archive":
            continue
        bv = row["bvid"]
        if bv in videos:
            matched[bv] = videos[bv]
        else:
            unmatched.append(row["path"])
    return {"path": str(target), "matched": matched, "unmatched": sorted(unmatched)}


def refresh_inventory(conn, row, backup_root: str | None, *, sources=None) -> dict:
    """重新盘点一个夹的所有来源，写回状态库。返回统计。

    先清掉这个夹上一次的盘点结果：认领来源可能被移除，旧记录不能残留成
    「已备份」的假象（磁盘是真相，库是缓存）。但读不到的来源不能当「没有备份」
    清空——那样 GUI 显示已备份 0，定时轮会把整夹重下一次。

    例外是**自己的目录**：备份根还在、只是收藏夹子目录被删（或换了一块空盘），
    按空目录重扫，让视频重新进「待下载」；只有整个备份根都不可用（外置盘没挂）
    才保留旧账并给 warning。
    """
    media_id = row["media_id"]
    if sources is None:
        sources = sources_of(conn, row, backup_root)
    root = Path(backup_root).expanduser().resolve() if backup_root else None
    root_ok = bool(root and root.is_dir())

    unreadable: list[dict] = []
    keep_paths: list[str] = []
    for src in sources:
        path = src["path"]
        if source_readable(path):
            keep_paths.append(path)
            continue
        if src["source"] == "own" and root_ok and not Path(path).exists():
            continue  # 自有目录没了：按空目录重扫，下次备份重新建
        keep_paths.append(path)
        unreadable.append(src)
    # 别的夹还认领着的共享目录：本夹解除认领不能把它整片清掉
    keep_paths.extend(
        str(r["path"]) for r in store.list_external_sources(conn) if str(r["media_id"]) != str(media_id)
    )
    own_paths = set()
    if root:
        own_paths = {
            str(root / r["own_dir"])
            for r in store.list_favlists(conn)
            if r["own_dir"]
        }
    # 先扫盘、算好全部新记录，再在同一个事务里替换旧账：中途失败不能把账本清成空的
    scanned: list[tuple[str, list[dict]]] = []
    skip = {src["path"] for src in unreadable}
    for src in sources:
        if src["path"] in skip:
            continue
        scanned.append((src["path"], scan_dir(src["path"], media_id=media_id, source=src["source"])))
    try:
        store.clear_backup_files(conn, media_id, keep_paths=keep_paths, own_paths=own_paths, commit=False)
        total = 0
        for path, records in scanned:
            store.replace_backup_files(conn, path, records, media_id=media_id, commit=False)
            total += len(records)
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    # 账本属于目录不属于夹：按本夹的全部来源读，读不到的来源也算（否则掉回「已备份 0」）
    stats = store.backup_stats(conn, media_id, scopes=[src["path"] for src in sources])
    stats["part_folders"] = {
        record["bvid"]: Path(record["path"]).parent.name
        for scope, records in scanned for record in records
        if record.get("source") == "own" and Path(record["path"]).parent != Path(scope)
    }
    stats.update({"records": total, "dirs": len(sources), "unreadable": unreadable})
    if sources:
        store.record_inventory(conn, media_id, unreadable)
    else:
        with conn:
            conn.execute("UPDATE favlist SET inventory_at=NULL, offline_sources=NULL WHERE media_id=?", (media_id,))
    return stats


def plan_for(conn, row, backup_root: str | None, *, directories=None, force_bvid=None) -> dict:
    """一个夹的下载计划：要下什么、已经有什么、哪些再也补不回来。

    注意：会先重扫来源目录并重写 backup_file（不是只读操作，`favsentinel plan` 也会写库）。
    """
    media_id = str(row["media_id"])
    directories = directories or DirectoryMap(conn, backup_root)
    sources = directories.sources(media_id)
    if backup_root and not any(src["writable"] for src in sources):
        raise ValueError("备份根目录位于只读认领目录中，请另选备份根目录")
    inv = refresh_inventory(conn, row, backup_root, sources=sources)
    coverage = store.coverage_by_favlist(conn, {media_id: sources}, include_archived=False)[media_id]
    videos = store.videos_of(conn, media_id, with_downloads=True, archived=False)

    to_download, lost, unknown = [], [], []
    for v in videos:
        item = {
            "bvid": v["bvid"],
            "title": v.get("title"),
            "up_name": v.get("up_name"),
            "cover_url": v.get("cover_url"),
            "duration": v.get("duration"),
            "state": v["state"],
            "last_error": v["download_error"],
        }
        entry = coverage.get(v["bvid"], {})
        # 仅显式指定的单条允许忽略只读来源的账本，完整文件始终去重。
        retry_archive = force_bvid == v["bvid"]
        if retry_archive and (entry.get("complete") or entry.get("partial")
                              or not (entry.get("external_archive") or entry.get("own_archive"))):
            continue  # 用户确认重新下载后，文件或来源可能已经发生变化
        if (entry.get("backed_up") and not retry_archive) or v["state"] == "removed":
            continue
        if v["state"] == "unavailable":
            lost.append(item)
        elif v["state"] == "present":
            if inv["unreadable"]:
                continue  # 来源离线时保留上次结果，不能据此判断哪些条目需要下载
            if entry.get("partial"):
                item["partial"] = True
            if entry.get("expected_parts", 1) > 1:
                item["expected_parts"] = entry["expected_parts"]
            if folder := inv["part_folders"].get(v["bvid"]):
                item["part_folder"] = folder
            if entry.get("own_archive"):
                item["recover"] = True
            to_download.append(item)
        elif v["state"] == "missing":
            unknown.append(item)

    stats = store.coverage_stats(coverage)
    warnings = [
        {
            "kind": "source_unreadable",
            "message": (
                f"{'备份根目录' if src['source'] == 'own' else '关联的备份目录'}不存在或不可读，"
                f"已保留上次检查结果：{src['path']}"
            ),
            "path": src["path"],
            "source": src["source"],
        }
        for src in inv.get("unreadable", [])
    ]
    partial = sorted(bv for bv, info in coverage.items() if info["partial"] and not info["complete"])
    if partial:
        warnings.append({
            "kind": "incomplete", "message": "本地备份缺少分 P 或音视频轨",
            "bvids": partial[:50], "count": len(partial),
        })
    archive_only = sorted(
        bv for bv, info in coverage.items() if not info["complete"] and not info["partial"]
    )
    if archive_only:
        warnings.append(
            {
                "kind": "archive_only",
                "message": "账本登记过、但目录里找不到对应文件（可能被手动删过）",
                "bvids": archive_only[:50],
                "count": len(archive_only),
            }
        )
    return {
        "media_id": media_id,
        "title": row["title"],
        "backup_enabled": bool(row["backup_enabled"]) if "backup_enabled" in row.keys() else False,
        "sources": sources,
        "counts": {
            "in_favlist": len(videos),
            "backed_up": stats["backed_up"],
            "verify": stats["verify"],
            "with_file": stats["with_file"],
            "bytes": stats["bytes"],
            "to_download": len(to_download),
            "lost_unbacked": len(lost),
            "unknown": len(unknown),
        },
        "to_download": to_download,
        "lost": lost,
        "unknown": unknown,
        "warnings": warnings,
    }


def plan_all(conn, backup_root: str | None, *, only_backup_enabled: bool = False, media_ids=None) -> dict:
    favlists = []
    wanted = None if media_ids is None else set(map(str, media_ids))
    rows = store.list_favlists(conn)
    directories = DirectoryMap(conn, backup_root, rows)
    for row in rows:
        if wanted is not None and row["media_id"] not in wanted:
            continue
        if only_backup_enabled and (not row["backup_enabled"] or row["monitor_paused"]):
            continue
        favlists.append(plan_for(conn, row, backup_root, directories=directories))
    return {
        "backup_root": backup_root or "",
        "favlists": favlists,
        # 合计按「夹视角」累加：同一个老目录被多个夹认领时，已备份/字节会在合计里重复计一遍。
        # 单夹数字是准的；这里只给概览看，不参与「要不要下载」的判断。
        "totals": {
            "to_download": sum(f["counts"]["to_download"] for f in favlists),
            "lost_unbacked": sum(f["counts"]["lost_unbacked"] for f in favlists),
            "backed_up": sum(f["counts"]["backed_up"] for f in favlists),
            "bytes": sum(f["counts"]["bytes"] for f in favlists),
        },
    }


def human_size(n) -> str:
    if not n:
        return "0 B"
    units = ("B", "KB", "MB", "GB", "TB")
    f = float(n)
    for u in units:
        if f < 1024 or u == units[-1]:
            return f"{f:.1f} {u}" if u != "B" else f"{int(f)} B"
        f /= 1024
    return f"{f:.1f} TB"
