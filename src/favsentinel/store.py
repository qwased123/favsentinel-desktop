"""SQLite 状态库 —— 唯一真相源（见 docs/SPEC.md §5）。

- `favlist_video`：按「夹 + 视频」记状态，同一个视频在两个夹里状态互不影响；
- `event`：所有状态迁移的流水，提醒与「变化区」只读这张表；
- `manifest.json` / `failures.json` 是由这里导出的只读产物，删掉可重建。
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

STATES = ("present", "unavailable", "removed", "missing")

SCHEMA = """
CREATE TABLE IF NOT EXISTS favlist (
    media_id      TEXT PRIMARY KEY,
    title         TEXT NOT NULL DEFAULT '',
    owner_mid     TEXT,
    attr          INTEGER,
    media_count   INTEGER,
    cover_url     TEXT,
    selected      INTEGER NOT NULL DEFAULT 0,
    backup_enabled INTEGER NOT NULL DEFAULT 0,
    last_scan_at  TEXT,
    last_ok_at    TEXT,
    fail_count    INTEGER NOT NULL DEFAULT 0,
    own_dir       TEXT,
    inventory_at  TEXT,
    offline_sources TEXT,
    monitor_paused INTEGER NOT NULL DEFAULT 0,
    scan_failed   INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS video (
    bvid           TEXT PRIMARY KEY,
    aid            TEXT,
    title          TEXT,
    up_mid         TEXT,
    up_name        TEXT,
    duration       INTEGER,
    cover_url      TEXT,
    first_seen_at  TEXT,
    last_seen_at   TEXT,
    last_present_at TEXT,
    size_bytes     INTEGER,
    path           TEXT
);

CREATE TABLE IF NOT EXISTS favlist_video (
    media_id         TEXT NOT NULL,
    bvid             TEXT NOT NULL,
    seq              INTEGER,
    fav_time         INTEGER,
    attr             INTEGER,
    state            TEXT NOT NULL,
    state_changed_at TEXT,
    avail_code       INTEGER,
    avail_checked_at TEXT,
    in_favlist       INTEGER NOT NULL DEFAULT 1,
    removed_at       TEXT,
    unavailable_at   TEXT,
    archived_at      TEXT,
    archive_reason   TEXT,
    PRIMARY KEY (media_id, bvid)
);

CREATE TABLE IF NOT EXISTS event (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    at          TEXT NOT NULL,
    type        TEXT NOT NULL,
    media_id    TEXT,
    bvid        TEXT,
    from_state  TEXT,
    to_state    TEXT,
    detail_json TEXT,
    seen        INTEGER NOT NULL DEFAULT 0,
    notified    INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS scan (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at  TEXT,
    finished_at TEXT,
    media_id    TEXT,
    ok          INTEGER,
    error       TEXT,
    added       INTEGER DEFAULT 0,
    removed     INTEGER DEFAULT 0,
    verified    INTEGER DEFAULT 0
);

-- 外部「已备份来源」：用户点名认领的老备份目录，只读扫描，程序永不写入（SPEC §13 例外）
CREATE TABLE IF NOT EXISTS external_source (
    media_id  TEXT NOT NULL,
    path      TEXT NOT NULL,
    note      TEXT,
    added_at  TEXT,
    PRIMARY KEY (media_id, path)
);

-- 只有实际建立的自有目录才登记。仅凭旧库的目录名无法判断换盘后的同名目录归谁。
CREATE TABLE IF NOT EXISTS managed_dir (
    path TEXT PRIMARY KEY,
    media_id TEXT NOT NULL,
    file_id TEXT NOT NULL
);

-- 本地备份盘点结果：一次扫描一份，scope = 被扫的目录；kind='archive' 表示只在账本里登记过
CREATE TABLE IF NOT EXISTS backup_file (
    scope         TEXT NOT NULL,
    bvid          TEXT NOT NULL,
    path          TEXT NOT NULL,
    media_id      TEXT,
    source        TEXT NOT NULL,      -- own（我们自己下的）| external（认领的老目录）
    kind          TEXT NOT NULL,      -- merged | merged_audio | video_track | audio_track | incomplete | archive
    size_bytes    INTEGER,
    complete_part INTEGER DEFAULT 1,
    expected_parts INTEGER NOT NULL DEFAULT 1,
    first_seen_at TEXT,
    last_seen_at  TEXT,
    PRIMARY KEY (scope, bvid, path)
);

-- 下载流水：一次下载一条，用于回答「哪条失败过、失败原因是什么」
CREATE TABLE IF NOT EXISTS download_log (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    at         TEXT,
    media_id   TEXT,
    bvid       TEXT,
    ok         INTEGER,
    message    TEXT,
    path       TEXT,
    size_bytes INTEGER,
    seconds    REAL
);

CREATE INDEX IF NOT EXISTS idx_fv_media ON favlist_video(media_id);
CREATE INDEX IF NOT EXISTS idx_bf_bvid ON backup_file(bvid);
CREATE INDEX IF NOT EXISTS idx_bf_media ON backup_file(media_id);
CREATE INDEX IF NOT EXISTS idx_dl_media ON download_log(media_id, id);
CREATE INDEX IF NOT EXISTS idx_dl_video ON download_log(media_id, bvid, id);
CREATE INDEX IF NOT EXISTS idx_fv_state ON favlist_video(media_id, state);
CREATE INDEX IF NOT EXISTS idx_event_at ON event(at);
"""


def now() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def connect(path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(path), check_same_thread=False)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        # 扫描持写锁时 GUI/CLI 也在读：不等锁就立刻抛 database is locked（以前只有 GUI 的连接设了）
        conn.execute("PRAGMA busy_timeout=8000")
        # 库里有收藏夹标题和备份路径：默认 umask 会建成 0644，同机其他用户不该读到。
        # WAL/SHM 也是明文（标题都在里面），旧版本崩过留下的残留文件要一并收紧。
        for suffix in ("", "-wal", "-shm"):
            try:
                Path(f"{path}{suffix}").chmod(0o600)
            except OSError:
                pass  # :memory:、文件不存在或只读文件系统：权限改不了也别让库开不了
    except Exception:
        conn.close()  # 坏库在 PRAGMA 阶段就炸时，connect 还没返回，别漏连接
        raise
    return conn


SCHEMA_VERSION = 4


def init_db(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)
    # 每次开连接都跑一遍迁移是白跑（含一次跨表 UPDATE）；用 user_version 记住已经升过
    if conn.execute("PRAGMA user_version").fetchone()[0] < SCHEMA_VERSION:
        # 桌面和定时任务可能同时首次开库。加锁后重读版本，迁移及回填一并提交。
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            if version < SCHEMA_VERSION:
                migrate(conn, version)
                conn.execute(f"PRAGMA user_version={SCHEMA_VERSION}")


def migrate(conn: sqlite3.Connection, version: int = 0) -> None:
    """就地升级老状态库（M1 建的库里没有 backup_enabled，M4 没有 cover_url）。"""
    member_cols = {r["name"] for r in conn.execute("PRAGMA table_info(favlist_video)")}
    if "in_favlist" not in member_cols:
        conn.execute("ALTER TABLE favlist_video ADD COLUMN in_favlist INTEGER NOT NULL DEFAULT 1")
        conn.execute("ALTER TABLE favlist_video ADD COLUMN removed_at TEXT")
        conn.execute("ALTER TABLE favlist_video ADD COLUMN unavailable_at TEXT")
        conn.execute("ALTER TABLE favlist_video ADD COLUMN archived_at TEXT")
        # 旧库只对离夹视频做单条核实。带列表 attr 的失效占位可能仍有旧核实码。
        # 已经因离夹而核实失效的，保持可见，避免下次复扫误判为失效后又移出。
        conn.execute(
            """UPDATE favlist_video SET in_favlist=0, removed_at=state_changed_at
               WHERE state IN ('removed', 'missing')
                  OR (state='unavailable' AND attr IS NULL
                      AND (avail_checked_at IS NOT NULL OR avail_code IS NOT NULL))"""
        )
        conn.execute("UPDATE favlist_video SET unavailable_at=state_changed_at WHERE state='unavailable'")
        conn.execute("UPDATE favlist_video SET archived_at=? WHERE state='removed'", (now(),))
    if "archive_reason" not in member_cols:
        conn.execute("ALTER TABLE favlist_video ADD COLUMN archive_reason TEXT")
    backup_cols = {r["name"] for r in conn.execute("PRAGMA table_info(backup_file)")}
    if "complete_part" not in backup_cols:
        conn.execute("ALTER TABLE backup_file ADD COLUMN complete_part INTEGER DEFAULT 1")
    if "expected_parts" not in backup_cols:
        conn.execute("ALTER TABLE backup_file ADD COLUMN expected_parts INTEGER NOT NULL DEFAULT 1")
    fields = {r["name"] for r in conn.execute("PRAGMA table_info(favlist)")}
    for name, spec in (("inventory_at", "TEXT"), ("offline_sources", "TEXT"),
                       ("monitor_paused", "INTEGER NOT NULL DEFAULT 0"),
                       ("scan_failed", "INTEGER NOT NULL DEFAULT 0")):
        if name not in fields:
            conn.execute(f"ALTER TABLE favlist ADD COLUMN {name} {spec}")
    if "monitor_paused" not in fields and "fail_count" in fields:
        conn.execute("UPDATE favlist SET monitor_paused=1 WHERE selected=0 AND fail_count>=?", (FAIL_LIMIT,))
    if "scan_failed" not in fields and {"last_ok_at", "last_scan_at"} <= fields:
        conn.execute("UPDATE favlist SET scan_failed=1 WHERE last_scan_at>COALESCE(last_ok_at,'')")
    if not any(r["name"] == "notified" for r in conn.execute("PRAGMA table_info(event)")):
        conn.execute("ALTER TABLE event ADD COLUMN notified INTEGER NOT NULL DEFAULT 0")
        conn.execute("UPDATE event SET notified=seen")
    if version >= 1:
        return
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(favlist)")}
    if "backup_enabled" not in cols:
        conn.execute("ALTER TABLE favlist ADD COLUMN backup_enabled INTEGER NOT NULL DEFAULT 0")
    if "cover_url" not in cols:
        conn.execute("ALTER TABLE favlist ADD COLUMN cover_url TEXT")
    if "fail_count" not in cols:
        conn.execute("ALTER TABLE favlist ADD COLUMN fail_count INTEGER NOT NULL DEFAULT 0")
    if "own_dir" not in cols:
        # 自有备份目录名只在首次确定时写一次：收藏夹改名不该让整夹重下（见 backup.resolve_own_dir）
        conn.execute("ALTER TABLE favlist ADD COLUMN own_dir TEXT")
    # 老库没有收藏夹封面字段；从夹内第一条有封面的视频回填，省去用户重扫一次。
    conn.execute(
        """UPDATE favlist SET cover_url=(
               SELECT v.cover_url FROM favlist_video fv
               JOIN video v ON v.bvid=fv.bvid
               WHERE fv.media_id=favlist.media_id
                 AND v.cover_url IS NOT NULL AND v.cover_url!=''
               ORDER BY fv.seq LIMIT 1
           )
           WHERE cover_url IS NULL OR cover_url=''"""
    )


# ---- 收藏夹 ---------------------------------------------------------------


def upsert_favlist(
    conn, media_id, title: str, owner_mid=None, attr=None, media_count=None, cover_url=None
) -> None:
    conn.execute(
        """INSERT INTO favlist(media_id, title, owner_mid, attr, media_count, cover_url)
           VALUES(?,?,?,?,?,NULLIF(?,''))
           ON CONFLICT(media_id) DO UPDATE SET
             title=excluded.title,
             owner_mid=COALESCE(excluded.owner_mid, favlist.owner_mid),
             attr=excluded.attr,
             media_count=COALESCE(excluded.media_count, favlist.media_count),
             cover_url=COALESCE(NULLIF(excluded.cover_url,''), favlist.cover_url)""",
        (str(media_id), title, None if owner_mid is None else str(owner_mid), attr, media_count, cover_url),
    )
    conn.commit()


def set_favlist_cover(conn, media_id, cover_url: str | None) -> None:
    """扫描拿到的夹信息里带封面时顺手更新；不单独提交，跟随扫描事务。"""
    if not cover_url:
        return
    conn.execute("UPDATE favlist SET cover_url=? WHERE media_id=?", (str(cover_url), str(media_id)))


def set_modes(conn, media_ids, mode: str) -> None:
    selected, enabled = {"manual": (0, 0), "watch": (1, 0), "backup": (1, 1)}[mode]
    with conn:
        for mid in media_ids:
            cur = conn.execute(
                """UPDATE favlist SET selected=?, backup_enabled=?, monitor_paused=0, fail_count=0
                   WHERE media_id=?""", (selected, enabled, str(mid))
            )
            if not cur.rowcount:
                raise ValueError("收藏夹已变更，请刷新后重试")


def record_inventory(conn, media_id, unreadable) -> None:
    paths = [str(src["path"]) for src in unreadable]
    conn.execute(
        "UPDATE favlist SET offline_sources=?, inventory_at=COALESCE(?, inventory_at) WHERE media_id=?",
        (json.dumps(paths), None if paths else now(), str(media_id)),
    )
    conn.commit()


def set_selected(conn, media_id, selected: bool) -> None:
    if selected:
        # 勾回守望＝用户认为它又能读了：失败计数一并清零，否则一次网络抖动就会再次自动停用
        conn.execute("UPDATE favlist SET selected=1, monitor_paused=0, fail_count=0 WHERE media_id=?", (str(media_id),))
    else:
        conn.execute("UPDATE favlist SET selected=0, monitor_paused=0 WHERE media_id=?", (str(media_id),))
    conn.commit()


def set_backup_enabled(conn, media_id, enabled: bool) -> None:
    """勾选「这个夹要下载备份」（与 selected 的「守望」是两个独立开关）。"""
    conn.execute("UPDATE favlist SET backup_enabled=? WHERE media_id=?", (1 if enabled else 0, str(media_id)))
    conn.commit()


def list_favlists(conn, selected_only: bool = False) -> list[sqlite3.Row]:
    sql = "SELECT * FROM favlist"
    if selected_only:
        sql += " WHERE selected=1"
    sql += " ORDER BY title"
    return list(conn.execute(sql))


FAIL_LIMIT = 3  # 连续这么多轮「夹本身读不到」就不再守望，别每轮报同一个错


def mark_scan_result(conn, media_id, ok: bool, error: str | None = None, permanent: bool = False) -> int:
    """记一轮扫描结果，返回连续失败轮数（成功即归零）。

    `permanent` 表示「夹本身读不到」（被删、转私密、失去权限：接口明确答不可读）。
    只有这种失败才计数——断网、超时、风控、登录过期都是临时的，计进去会让
    一次断网 / 一次 token 过期把整个守望列表清空（要手动一个个勾回来）。
    """
    ts = now()
    if ok:
        conn.execute(
            "UPDATE favlist SET scan_failed=0, last_scan_at=?, last_ok_at=?, fail_count=0 WHERE media_id=?",
            (ts, ts, str(media_id)),
        )
    elif permanent:
        conn.execute(
            "UPDATE favlist SET scan_failed=1, last_scan_at=?, fail_count=fail_count+1 WHERE media_id=?",
            (ts, str(media_id)),
        )
        # 到阈值就自动关掉守望：夹已经读不到了，留着只会让每轮报告都难看
        conn.execute(
            "UPDATE favlist SET selected=0, monitor_paused=1 WHERE media_id=? AND selected=1 AND fail_count>=?",
            (str(media_id), FAIL_LIMIT),
        )
    else:
        # 临时性失败：只记时间，不计数也不停守望
        conn.execute("UPDATE favlist SET scan_failed=1, last_scan_at=? WHERE media_id=?", (ts, str(media_id)))
    row = conn.execute("SELECT fail_count FROM favlist WHERE media_id=?", (str(media_id),)).fetchone()
    conn.commit()
    return row["fail_count"] if row else 0


def just_disabled(conn, scanned: dict) -> list[sqlite3.Row]:
    """本轮刚被自动停用的夹：这次扫描失败 + 已取消守望 + 连续失败到阈值。

    停用之后不会再被扫描，所以「本轮失败过」这个条件天然只成立一轮，不会每轮重复报。
    """
    rows = conn.execute("SELECT * FROM favlist WHERE fail_count>=? AND selected=0", (FAIL_LIMIT,))
    return [r for r in rows if (scanned.get(str(r["media_id"])) or {}).get("error")]


# ---- 视频与状态 -----------------------------------------------------------


def upsert_video(
    conn, bvid: str, meta: dict | None = None, *, present: bool = False, commit: bool = True
) -> None:
    ts = now()
    meta = meta or {}
    conn.execute(
        """INSERT INTO video(bvid, aid, title, up_mid, up_name, duration, cover_url, first_seen_at,
                             last_seen_at, last_present_at)
           VALUES(?,?,?,?,?,?,?,?,?,?)
           ON CONFLICT(bvid) DO UPDATE SET
             aid=COALESCE(excluded.aid, video.aid),
             title=COALESCE(excluded.title, video.title),
             up_mid=COALESCE(excluded.up_mid, video.up_mid),
             up_name=COALESCE(excluded.up_name, video.up_name),
             duration=COALESCE(excluded.duration, video.duration),
             cover_url=COALESCE(excluded.cover_url, video.cover_url),
             last_seen_at=excluded.last_seen_at,
             last_present_at=COALESCE(excluded.last_present_at, video.last_present_at)""",
        (
            bvid,
            meta.get("aid"),
            meta.get("title"),
            None if meta.get("up_mid") is None else str(meta.get("up_mid")),
            meta.get("up_name"),
            meta.get("duration"),
            meta.get("cover_url"),
            ts,
            ts,
            ts if present else None,
        ),
    )
    if commit:
        conn.commit()


def get_state(conn, media_id, bvid: str) -> str | None:
    row = conn.execute(
        "SELECT state FROM favlist_video WHERE media_id=? AND bvid=?", (str(media_id), bvid)
    ).fetchone()
    return row["state"] if row else None


def states_of(conn, media_id) -> dict[str, str]:
    return scan_states(conn, media_id)[0]


def scan_states(conn, media_id, *, archived=None) -> tuple[dict[str, str], set[str]]:
    """按上次核实时间排序，预算优先留给还没核实过或等待最久的条目。"""
    states, members = {}, set()
    for bvid, state, listed, stamp in conn.execute(
        "SELECT bvid, state, in_favlist, archived_at FROM favlist_video WHERE media_id=? ORDER BY avail_checked_at, bvid",
        (str(media_id),),
    ):
        states[bvid] = state
        if archived is not None and stamp:
            archived.add(bvid)
        if listed:
            members.add(bvid)
    return states, members


def order_for_scan(conn, rows: list[sqlite3.Row]) -> list[sqlite3.Row]:
    """有积压时，由上次拿到核实预算最早的夹先扫。同秒内也能按扫描序号轮转。"""
    if len(rows) < 2:
        return rows
    pending = {row[0] for row in conn.execute("SELECT DISTINCT media_id FROM favlist_video WHERE state='missing'")}
    if not any(row["media_id"] in pending for row in rows):
        return rows
    last = dict(conn.execute("SELECT media_id, MAX(id) FROM scan WHERE verified>0 GROUP BY media_id"))
    return sorted(rows, key=lambda row: last.get(row["media_id"], 0))


def set_state(
    conn,
    media_id,
    bvid: str,
    state: str,
    *,
    seq: int | None = None,
    fav_time: int | None = None,
    attr: int | None = None,
    avail_code: int | None = None,
    checked: bool = False,
    in_favlist: bool | None = None,
    suppress_event: bool = False,
    commit: bool = True,
    previous_states: dict[str, str] | None = None,
    meta: dict | None = None,
) -> tuple[str | None, bool]:
    """写入状态并记录变化。整夹扫描可复用扫描前的状态，同时更新视频信息。"""
    assert state in STATES, state
    if in_favlist is None:
        in_favlist = state == "present" or (state == "unavailable" and not checked and avail_code is None)
    prev = get_state(conn, media_id, bvid) if previous_states is None else previous_states.get(bvid)
    ts = now()
    # 核实顺序用于下轮分配预算，保留微秒以区分同一秒内完成的多次核实。
    checked_at = datetime.now(timezone.utc).astimezone().isoformat(timespec="microseconds") if checked else None
    if meta is not None:
        upsert_video(conn, bvid, meta, present=state == "present", commit=False)
    elif state == "present":
        conn.execute("UPDATE video SET last_present_at=? WHERE bvid=?", (ts, bvid))

    conn.execute(
        """INSERT INTO favlist_video(media_id, bvid, seq, fav_time, attr, state, state_changed_at,
                                     avail_code, avail_checked_at, in_favlist, removed_at, unavailable_at, archived_at, archive_reason)
           VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)
           ON CONFLICT(media_id, bvid) DO UPDATE SET
             seq=COALESCE(excluded.seq, favlist_video.seq),
             fav_time=COALESCE(excluded.fav_time, favlist_video.fav_time),
             in_favlist=excluded.in_favlist,
             removed_at=CASE WHEN favlist_video.in_favlist=1 AND excluded.in_favlist=0
                             THEN excluded.removed_at ELSE favlist_video.removed_at END,
             unavailable_at=CASE WHEN favlist_video.state<>'unavailable' AND excluded.state='unavailable'
                                 THEN excluded.unavailable_at ELSE favlist_video.unavailable_at END,
             -- 仅在转换时自动归档或恢复。突然消失的失效视频从首次核实起就已离夹；
             -- 复扫时不能静默归档，也不能撤销用户的手动归档或恢复。
             archive_reason=CASE
                 WHEN favlist_video.in_favlist=0 AND excluded.in_favlist=1 THEN NULL
                 WHEN favlist_video.archived_at IS NULL AND (
                   (favlist_video.in_favlist=1 AND favlist_video.state='unavailable' AND excluded.in_favlist=0)
                   OR (favlist_video.state<>'removed' AND excluded.state='removed'))
                 THEN 'auto' ELSE favlist_video.archive_reason END,
             archived_at=CASE
                 WHEN favlist_video.in_favlist=0 AND excluded.in_favlist=1 THEN NULL
                 WHEN (favlist_video.in_favlist=1 AND favlist_video.state='unavailable' AND excluded.in_favlist=0)
                   OR (favlist_video.state<>'removed' AND excluded.state='removed')
                 THEN COALESCE(favlist_video.archived_at, excluded.state_changed_at)
                 ELSE favlist_video.archived_at END,
             -- attr 是本次列表判定的依据。离开列表后清掉旧值，保留历史收藏时间。
             attr=CASE WHEN excluded.state<>favlist_video.state OR excluded.in_favlist=0 THEN excluded.attr
                       ELSE COALESCE(excluded.attr, favlist_video.attr) END,
             state=excluded.state,
             state_changed_at=CASE WHEN excluded.state<>favlist_video.state THEN excluded.state_changed_at
                                   ELSE favlist_video.state_changed_at END,
             -- 核实时间与核实码同进同退：核实过就整组替换（code 可以为空，表示这次没问出来），
             -- 没核实（预算用尽/状态迁移）就整组保留，别出现「有核实时间、没核实码」。
             avail_code=CASE WHEN excluded.avail_checked_at IS NULL
                             THEN COALESCE(excluded.avail_code, favlist_video.avail_code)
                             ELSE excluded.avail_code END,
             avail_checked_at=COALESCE(excluded.avail_checked_at, favlist_video.avail_checked_at)
           WHERE excluded.state<>favlist_video.state
              OR excluded.in_favlist<>favlist_video.in_favlist
              OR (excluded.seq IS NOT NULL AND excluded.seq IS NOT favlist_video.seq)
              OR (excluded.fav_time IS NOT NULL AND excluded.fav_time IS NOT favlist_video.fav_time)
              OR (excluded.attr IS NOT NULL AND excluded.attr IS NOT favlist_video.attr)
              OR excluded.avail_checked_at IS NOT NULL OR excluded.avail_code IS NOT NULL""",
        (
            str(media_id), bvid, seq, fav_time, attr, state, ts,
            avail_code, checked_at, int(in_favlist), None if in_favlist else ts,
            ts if state == "unavailable" else None, ts if state == "removed" else None,
            "auto" if state == "removed" else None,
        ),
    )

    changed = prev is not None and prev != state
    # 「待核实」只是暂时不确定，不落事件（否则一次网络抖动会刷几百条）；
    # 但 missing → unavailable/removed 是核实出了结果，属于真变化，必须落。
    noisy = state == "missing" or (prev == "missing" and state == "present")
    if changed and not suppress_event and not noisy:
        conn.execute(
            """INSERT INTO event(at, type, media_id, bvid, from_state, to_state, detail_json)
               VALUES(?,?,?,?,?,?,?)""",
            (ts, "state_change", str(media_id), bvid, prev, state, json.dumps({}, ensure_ascii=False)),
        )
    if commit:
        conn.commit()
    return prev, changed


def set_archived(conn, media_id, bvid: str, archived: bool) -> bool:
    """只改变本夹内的显示范围。重复操作不改时间，不产生线上状态事件。"""
    cursor = conn.execute(
        """UPDATE favlist_video SET archived_at=?, archive_reason=?
           WHERE media_id=? AND bvid=? AND (archived_at IS NULL)=?""",
        (now() if archived else None, "manual" if archived else None, str(media_id), bvid, int(archived)),
    )
    conn.commit()
    return bool(cursor.rowcount)


def counts(conn, media_id, *, include_archived: bool = False) -> dict:
    return counts_by_favlist(conn, [str(media_id)], include_archived=include_archived)[str(media_id)]


def counts_by_favlist(conn, media_ids, *, include_archived: bool = False) -> dict[str, dict]:
    out = {mid: dict.fromkeys(("total", *STATES), 0) for mid in media_ids}
    sql = "SELECT media_id, state, COUNT(*) FROM favlist_video"
    where = [] if include_archived else ["archived_at IS NULL"]
    params = ()
    if len(out) == 1:
        where.append("media_id=?")
        params = tuple(out)
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " GROUP BY media_id, state"
    for mid, state, n in conn.execute(sql, params):
        if mid in out:
            out[mid][state] = n
            out[mid]["total"] += n
    return out


# ---- 流水与扫描记录 -------------------------------------------------------


def recent_events(
    conn, limit: int = 200, unseen_only: bool = False, states: tuple[str, ...] | None = None,
    *, unnotified_only: bool = False, media_id=None,
) -> list[sqlite3.Row]:
    sql = """SELECT e.*, fv.archived_at, v.cover_url, v.title AS title, v.up_name AS up_name, f.title AS favlist_title
             FROM event e
             LEFT JOIN favlist_video fv ON fv.media_id=e.media_id AND fv.bvid=e.bvid
             LEFT JOIN video v ON v.bvid = e.bvid
             LEFT JOIN favlist f ON f.media_id = e.media_id"""
    where = []
    args: list = []
    if media_id:
        where.append("e.media_id=?")
        args.append(str(media_id))
    if unnotified_only:
        where.append("e.notified=0 AND e.seen=0")
    if unseen_only:
        where.append("e.seen=0")
    if states:
        where.append(f"e.to_state IN ({','.join('?' * len(states))})")
        args.extend(states)
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY e.id DESC LIMIT ?"
    args.append(limit)
    return list(conn.execute(sql, args))


def count_unseen(conn, states: tuple[str, ...] | None = None) -> int:
    """用户未读的变化数。已发通知的记录仍保留未读。"""
    if not states:
        return conn.execute("SELECT COUNT(*) AS n FROM event WHERE seen=0").fetchone()["n"]
    marks = ",".join("?" * len(states))
    return conn.execute(
        f"SELECT COUNT(*) AS n FROM event WHERE seen=0 AND to_state IN ({marks})", list(states)
    ).fetchone()["n"]


def count_unnotified(conn, states: tuple[str, ...]) -> int:
    marks = ",".join("?" * len(states))
    return conn.execute(
        f"SELECT COUNT(*) FROM event WHERE seen=0 AND notified=0 AND to_state IN ({marks})", states
    ).fetchone()[0]


def mark_notified(conn, ids) -> None:
    with conn:
        conn.executemany("UPDATE event SET notified=1 WHERE id=?", [(i,) for i in ids])


def ack_events(conn, ids: list[int] | None = None) -> int:
    """标记用户已读。给了 ids 仅处理指定的变化。"""
    if ids is None:
        cur = conn.execute("UPDATE event SET seen=1 WHERE seen=0")
    elif not ids:
        return 0
    else:
        marks = ",".join("?" * len(ids))
        cur = conn.execute(f"UPDATE event SET seen=1 WHERE id IN ({marks})", [int(i) for i in ids])
    conn.commit()
    return cur.rowcount


def start_scan(conn, media_id) -> int:
    cur = conn.execute("INSERT INTO scan(started_at, media_id) VALUES(?,?)", (now(), str(media_id)))
    conn.commit()
    return int(cur.lastrowid)


def finish_scan(conn, scan_id: int, ok: bool, *, error: str | None = None, added=0, removed=0, verified=0) -> None:
    conn.execute(
        """UPDATE scan SET finished_at=?, ok=?, error=?, added=?, removed=?, verified=?
           WHERE id=?""",
        (now(), 1 if ok else 0, error, added, removed, verified, scan_id),
    )
    conn.commit()


# ---- 视频列表 -------------------------------------------------------------


def videos_of(conn, media_id, *, with_downloads=False, archived: bool | None = None) -> list[dict]:
    """按夹、状态、原始顺序读视频。archived=None 保留历史，供快照使用。"""
    extra = joins = ""
    if with_downloads:
        extra = """, fv.media_id, f.title AS favlist_title,
                    CASE WHEN d.ok=0 THEN COALESCE(NULLIF(d.message, ''), '失败') END AS download_error"""
        joins = """JOIN favlist f ON f.media_id=fv.media_id
                   LEFT JOIN download_log d ON d.id=(
                       SELECT MAX(id) FROM download_log WHERE media_id=fv.media_id AND bvid=fv.bvid
                   )"""
    conditions = ["fv.media_id=?"] if media_id is not None else []
    if archived is not None:
        conditions.append("fv.archived_at IS NOT NULL" if archived else "fv.archived_at IS NULL")
    where = "WHERE " + " AND ".join(conditions) if conditions else ""
    order = "f.title, fv.media_id," if with_downloads and media_id is None else ""
    rows = conn.execute(
        f"""SELECT fv.bvid, fv.state, fv.attr, fv.fav_time, fv.avail_code,
                  fv.in_favlist, fv.removed_at, fv.unavailable_at, fv.archived_at, fv.archive_reason,
                  v.title, v.up_name, v.duration, v.cover_url, v.path, v.size_bytes {extra}
           FROM favlist_video fv LEFT JOIN video v ON v.bvid = fv.bvid
           {joins} {where}
           ORDER BY {order} CASE fv.state WHEN 'unavailable' THEN 0 WHEN 'removed' THEN 1
                                  WHEN 'missing' THEN 2 ELSE 3 END, fv.seq""",
        (str(media_id),) if media_id is not None else (),
    )
    return [dict(r, in_favlist=bool(r["in_favlist"])) for r in rows]


# ---- 外部只读来源（认领的老备份目录） -------------------------------------


def normalize_source_path(path) -> str:
    """认领路径的唯一口径：展开 `~`、补成绝对路径。

    不归一化的话，`~/老存档` 或相对路径写进库，定时任务（cwd 不同）一扫码就静默扫空，
    整夹当成「没备份」重下一遍。
    """
    return str(Path(str(path)).expanduser().resolve())


def add_external_source(conn, media_id, path: str, note: str = "") -> None:
    conn.execute(
        """INSERT INTO external_source(media_id, path, note, added_at) VALUES(?,?,?,?)
           ON CONFLICT(media_id, path) DO UPDATE SET note=excluded.note""",
        (str(media_id), normalize_source_path(path), note, now()),
    )
    conn.commit()


def remove_external_source(conn, media_id, path: str) -> None:
    conn.execute(
        "DELETE FROM external_source WHERE media_id=? AND path=?",
        (str(media_id), normalize_source_path(path)),
    )
    conn.commit()


def list_external_sources(conn, media_id=None) -> list[sqlite3.Row]:
    if media_id is None:
        return list(conn.execute("SELECT * FROM external_source ORDER BY media_id, path"))
    return list(
        conn.execute("SELECT * FROM external_source WHERE media_id=? ORDER BY path", (str(media_id),))
    )


# ---- 本地备份盘点 ---------------------------------------------------------


def replace_backup_files(conn, scope: str, records: list[dict], media_id=None, *, commit: bool = True) -> int:
    """用一次目录扫描的结果整体替换该 scope 的记录（磁盘是真相，库是缓存）。

    first_seen_at 沿用上一轮的值：每轮清点都重置它，等于把「第一次见到」次次记成「刚刚」。

    给了 media_id 就只替换这个夹的账：同一个目录允许被多个夹认领，后盘点的夹
    不能把前一个夹的记录整片删掉（删成「没备份」，下一轮就整夹重下、页面来回翻）。
    """
    ts = now()
    existing = list(
        conn.execute(
            "SELECT bvid, path, first_seen_at FROM backup_file WHERE scope=?", (str(scope),)
        )
    )
    seen_before = {(r["bvid"], r["path"]): r["first_seen_at"] for r in existing}
    if media_id is None:
        conn.execute("DELETE FROM backup_file WHERE scope=?", (str(scope),))
    else:
        # 目录是真相：本夹重扫后，这一轮没再出现的 (bvid, path) 不论归属谁都要删掉，
        # 否则共享同一老目录的另一个夹不再盘点时，它名下的陈旧行会永远被当成「已备份」。
        wanted = {(str(r["bvid"]), str(r["path"])) for r in records}
        stale = [
            (str(scope), row["bvid"], row["path"])
            for row in existing
            if (str(row["bvid"]), str(row["path"])) not in wanted
        ]
        conn.executemany(
            "DELETE FROM backup_file WHERE scope=? AND bvid=? AND path=?", stale
        )
        conn.execute(
            "DELETE FROM backup_file WHERE scope=? AND (media_id IS NULL OR media_id=?)",
            (str(scope), str(media_id)),
        )
    conn.executemany(
        """INSERT INTO backup_file(scope, bvid, path, media_id, source, kind, size_bytes,
                                   first_seen_at, last_seen_at, complete_part, expected_parts)
           VALUES(?,?,?,?,?,?,?,?,?,?,?)
           -- 同一个文件被两个夹认领时只有一行：认领人保持先到者，别每轮换主
           ON CONFLICT(scope, bvid, path) DO UPDATE SET
             kind=excluded.kind, size_bytes=excluded.size_bytes, last_seen_at=excluded.last_seen_at,
             complete_part=excluded.complete_part, expected_parts=excluded.expected_parts""",
        [
            (
                str(scope), r["bvid"], str(r["path"]), None if r.get("media_id") is None else str(r["media_id"]),
                r.get("source") or "own", r.get("kind") or "other", r.get("size_bytes"),
                seen_before.get((r["bvid"], str(r["path"]))) or ts, ts,
                r.get("complete_part", 1), r.get("expected_parts", 1),
            )
            for r in records
        ],
    )
    if commit:
        conn.commit()
    return len(records)


def clear_backup_files(conn, media_id, keep_paths=None, own_paths=None, *, commit: bool = True) -> None:
    """重扫前清空这个夹的旧盘点结果（认领来源被移除时不能留下陈旧记录）。

    keep_paths 是这次读不到的来源：保留它们的旧账。外置盘没挂时把账本清空，
    等于告诉用户「已备份 0」，下一轮就整夹重下（磁盘没挂，写不进去，白跑）。
    """
    if keep_paths:
        marks = ",".join("?" * len(keep_paths))
        conn.execute(
            f"DELETE FROM backup_file WHERE media_id=? AND scope NOT IN ({marks})",
            [str(media_id), *[str(p) for p in keep_paths]],
        )
    else:
        conn.execute("DELETE FROM backup_file WHERE media_id=?", (str(media_id),))
    # 共享目录可能先后被几个夹认领：最后一个解除认领后，归属更早认领者的行没人能再清，
    # 在这里按 scope 收尾（仍被认领、或是某个夹的 own_dir 的不动）。
    kept = {str(p) for p in (keep_paths or [])}
    own = {str(p) for p in (own_paths or [])}
    for (scope,) in conn.execute("SELECT DISTINCT scope FROM backup_file WHERE source='external'").fetchall():
        if str(scope) in kept or str(scope) in own:
            continue
        if conn.execute("SELECT 1 FROM external_source WHERE path=? LIMIT 1", (scope,)).fetchone():
            continue
        if conn.execute("SELECT 1 FROM backup_file WHERE scope=? AND source='own' LIMIT 1", (scope,)).fetchone():
            continue
        conn.execute("DELETE FROM backup_file WHERE scope=?", (scope,))
    if commit:
        conn.commit()


def _ledger_filter(media_id, scopes: list[str] | None) -> tuple[str, list[str]]:
    """账本行的归属过滤。

    备份文件属于「目录」，不专属某个收藏夹：给了 scopes 就按 scope 过滤，
    否则退回旧的按 media_id 过滤（行归属先到者，后认领者读不到）。
    """
    if scopes is None:
        return "media_id=?", [str(media_id)]
    paths = [str(p) for p in scopes]
    if not paths:
        return "0", []
    return f"scope IN ({','.join('?' * len(paths))})", paths


# 同一分 P 的多条轨、同一视频在多个来源中的副本都只能计一次。
_PART_COUNTS = """
    COUNT(DISTINCT CASE WHEN kind!='archive' THEN complete_part END) = MAX(expected_parts) AS complete,
    MAX(expected_parts) AS expected_parts, MAX(kind!='archive') AS has_file,
    COALESCE(SUM(size_bytes), 0) AS bytes
"""


def _inventory(media_id, scopes):
    where, params = _ledger_filter(media_id, scopes)
    return f"SELECT bvid, {_PART_COUNTS} FROM backup_file WHERE {where} GROUP BY bvid", params


def backed_up_bvids(conn, media_id, scopes: list[str] | None = None) -> set[str]:
    """目录中有完整备份或仅有账本登记的 BV，不用于判定是否需要补下。"""
    sql, params = _inventory(media_id, scopes)
    return {r["bvid"] for r in conn.execute(sql, params) if r["complete"] or not r["has_file"]}


def file_bvids_of(conn, media_id, scopes: list[str] | None = None) -> set[str]:
    """各来源合起来有完整文件的 BV 集合。"""
    sql, params = _inventory(media_id, scopes)
    return {r["bvid"] for r in conn.execute(sql, params) if r["complete"]}


def backup_files_of(
    conn, media_id, bvid: str | None = None, scopes: list[str] | None = None
) -> list[sqlite3.Row]:
    where, params = _ledger_filter(media_id, scopes)
    if bvid is None:
        return list(
            conn.execute(
                f"SELECT * FROM backup_file WHERE {where} ORDER BY bvid", params
            )
        )
    return list(
        conn.execute(
            f"SELECT * FROM backup_file WHERE {where} AND bvid=? ORDER BY kind", [*params, bvid]
        )
    )


def backup_stats(conn, media_id, scopes: list[str] | None = None) -> dict:
    """目录盘点小结（包括夹外文件）。夹内覆盖率由 coverage_by_favlist 计算。"""
    sql, params = _inventory(media_id, scopes)
    row = conn.execute(
        f"""SELECT SUM(complete OR NOT has_file) AS backed,
                   SUM(complete) AS with_file, SUM(bytes) AS bytes FROM ({sql})""",
        params,
    ).fetchone()
    backed = int(row["backed"] or 0)
    with_file = int(row["with_file"] or 0)
    return {
        "backed_up": with_file,
        "with_file": with_file,
        "archive_only": backed - with_file,
        "bytes": int(row["bytes"] or 0),
    }


def coverage_by_favlist(conn, sources: dict[str, list[dict]], *, include_archived: bool = True) -> dict[str, dict]:
    """按 (收藏夹、BV) 合并各来源。一个目录是否可写取决于当前夹，不取决于谁先盘点。"""
    result = {mid: {} for mid in sources}
    bindings = [
        (mid, src["path"], src["source"] == "own")
        for mid, paths in sources.items() for src in paths
    ]
    if not bindings:
        return result
    values = ",".join("(?,?,?)" for _ in bindings)
    rows = conn.execute(
        f"""WITH sources(mid, path, own) AS (VALUES {values})
            SELECT s.mid, b.bvid,
                   {_PART_COUNTS},
                   MAX(b.kind='archive' AND s.own) AS own_archive,
                   MAX(b.kind='archive' AND NOT s.own) AS external_archive
            FROM sources s JOIN backup_file b ON b.scope=s.path
            JOIN favlist_video fv ON fv.media_id=s.mid AND fv.bvid=b.bvid
            {"" if include_archived else "WHERE fv.archived_at IS NULL"}
            GROUP BY s.mid, b.bvid""",
        [value for binding in bindings for value in binding],
    )
    for row in rows:
        item = dict(row)
        item["partial"] = bool(row["has_file"] and not row["complete"])
        # 认领账本单独保留原有去重规则。残缺文件和自有目录的账本缺口不能算成功。
        item["backed_up"] = bool(row["complete"] or (
            row["external_archive"] and not row["own_archive"] and not item["partial"]
        ))
        result[row["mid"]][row["bvid"]] = item
    return result


def coverage_stats(coverage: dict) -> dict:
    return {
        "backed_up": sum(item["complete"] for item in coverage.values()),
        "verify": sum(not item["complete"] and not item["partial"] for item in coverage.values()),
        "with_file": sum(item["complete"] for item in coverage.values()),
        "bytes": sum(item["bytes"] for item in coverage.values()),
    }


# ---- 下载流水 -------------------------------------------------------------


def add_download_log(
    conn, media_id, bvid: str, ok: bool, message: str = "", *, path=None, size_bytes=None, seconds=None
) -> None:
    conn.execute(
        """INSERT INTO download_log(at, media_id, bvid, ok, message, path, size_bytes, seconds)
           VALUES(?,?,?,?,?,?,?,?)""",
        (now(), str(media_id), bvid, 1 if ok else 0, message, path, size_bytes, seconds),
    )
    conn.commit()


def recent_download_log(conn, media_id=None, limit: int = 100) -> list[sqlite3.Row]:
    if media_id is None:
        return list(conn.execute("SELECT * FROM download_log ORDER BY id DESC LIMIT ?", (limit,)))
    return list(
        conn.execute(
            "SELECT * FROM download_log WHERE media_id=? ORDER BY id DESC LIMIT ?", (str(media_id), limit)
        )
    )


def last_failed_downloads(conn, media_id) -> dict[str, str]:
    """每个 BV 最近一次下载的结果（只留失败的），用于「上次没下成的」。"""
    out: dict[str, str] = {}
    for r in conn.execute(
        "SELECT bvid, ok, message FROM download_log WHERE media_id=? ORDER BY id", (str(media_id),)
    ):
        if r["ok"]:
            out.pop(r["bvid"], None)
        else:
            out[r["bvid"]] = r["message"] or "失败"
    return out


def set_video_backup(conn, bvid: str, path: str, size_bytes: int | None = None) -> None:
    conn.execute("UPDATE video SET path=?, size_bytes=? WHERE bvid=?", (str(path), size_bytes, bvid))
    conn.commit()
