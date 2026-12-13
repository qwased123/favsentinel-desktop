"""扫描与失效判定（docs/SPEC.md §6、§7）。

判定规则（改这里之前先读 SPEC §6 的说明）：

- `present`     ：在列表里，`attr == 0` 且标题不是「已失效视频」
- `unavailable` ：① 在列表里但 `attr != 0` / 标题是「已失效视频」
                  ② 不在列表，且 `view` 返回码 ∈ {-404, -403, 62002}
- `removed`     ：不在列表，但 `view` 说视频还在（`code == 0`）→ 只是不在这个夹里了
- `missing`     ：不在列表，且这次没能核实（网络错误 / 风控 / 预算用尽）→ 不报警，下次再试
"""

from __future__ import annotations

import json
import re
from pathlib import Path

from . import api, backup, config, store
from .fileutil import atomic_write_bytes, atomic_write_text, looks_like_image

DEAD_TITLE = re.compile(r"^\s*已失效视频")

STATE_PRESENT, STATE_UNAVAILABLE, STATE_REMOVED, STATE_MISSING = store.STATES


def classify_listed(attr, title: str | None) -> str:
    """出现在列表里的条目：正常还是已失效。"""
    if attr not in (None, 0):
        return STATE_UNAVAILABLE
    if title and DEAD_TITLE.match(title):
        return STATE_UNAVAILABLE
    return STATE_PRESENT


def classify_verify(code: int | None) -> str:
    """核实「不在列表里」的条目。只有「请求失败」才归 missing。"""
    if code is None:
        return STATE_MISSING
    if code == api.OK_CODE:
        return STATE_REMOVED
    if code in api.UNAVAILABLE_CODES:
        return STATE_UNAVAILABLE
    # -400/-412/风控/其他：都没能核实，留到下一轮
    return STATE_MISSING


COVER_MIN_BYTES = 512  # 比这还小的一律当半截图，重取
COVER_HEAD_BYTES = 12  # WebP 要看到 RIFF....WEBP


def _looks_like_image(data: bytes) -> bool:
    """保留旧名字；识别逻辑统一在 fileutil.looks_like_image（含 GIF/WebP）。"""
    return looks_like_image(data)


def _cover_ok(path: Path) -> bool:
    """已存的封面是不是一张像样的图：只许成功一次的话，写坏一次就永远坏着。"""
    try:
        if path.stat().st_size <= COVER_MIN_BYTES:
            return False
        with path.open("rb") as f:
            head = f.read(COVER_HEAD_BYTES)
    except OSError:
        return False
    return _looks_like_image(head)


def _remember_cover(client, bvid: str, url: str | None) -> bool:
    """趁视频还活着把封面存下来：删稿后 B 站就只给占位图了，那时再存没意义。

    留证是尽力而为：封面目录写不进去、返回的不是图、网络抖一下，都只影响这一张图，
    不能把整夹扫描中断（否则一张图失败就少扫一遍）。落盘前先验是不是图，别把错误页存成封面。
    """
    fetch = getattr(client, "fetch_image", None)
    if not url or not fetch:
        return False
    dest = config.covers_dir() / f"{bvid}.jpg"
    if _cover_ok(dest):
        return False
    try:
        data = fetch(url)
    except Exception:  # noqa: BLE001 - 取图失败不该冒到扫描主循环
        return False
    if not data or not looks_like_image(data) or len(data) <= COVER_MIN_BYTES:
        return False
    try:
        atomic_write_bytes(dest, data)  # 同目录 tmp + replace，别留半张图
    except OSError:
        return False
    return True


def _meta_from_media(item: dict, *, dead: bool) -> dict:
    upper = item.get("upper") or {}
    # 已失效条目返回的是字符串「已失效视频」和占位封面（都不是 NULL），
    # 原样入库会经 COALESCE 永久覆盖掉真实标题/封面，所以这里直接不写。
    return {
        "aid": str(item.get("id") or item.get("aid") or "") or None,
        "title": None if dead else item.get("title"),
        # 失效占位条目给的 mid=0 / name="" 都不是 NULL，会经 COALESCE 盖掉真实 UP 信息
        "up_mid": None if dead else upper.get("mid"),
        "up_name": None if dead else upper.get("name"),
        # 失效占位条目给 duration=0，原样写会经 upsert 的 COALESCE 盖掉真实时长
        "duration": item.get("duration") or None,
        "cover_url": None if dead else item.get("cover"),
        "_fav_time": item.get("fav_time") or None,
    }


def scan_favlist(
    conn,
    client,
    media_id: str,
    *,
    verify_budget: int | None = None,
    budget: api.Budget | None = None,
    covers: bool = True,
    on_progress=None,
) -> dict:
    """扫一个收藏夹。返回统计 dict。异常由调用方处理（本函数会先把 scan 记录收尾）。

    `budget` 由 scan_all 传同一份，整轮扫描共享「每次扫描」的核实预算；单独调用时
    才按 verify_budget 新建（兼容旧调用方与测试）。
    """
    media_id = str(media_id)
    media_id_int = int(media_id) if media_id.isdigit() else media_id
    if budget is None:
        budget = api.Budget(config.verify_budget() if verify_budget is None else verify_budget)
    scan_id = store.start_scan(conn, media_id)
    archived = set()
    prev, previous_members = store.scan_states(conn, media_id, archived=archived)
    first_run = not prev

    stats = {"added": 0, "removed": 0, "verified": 0, "total": 0, "changed": []}

    def progress(msg: str) -> None:
        if on_progress:
            on_progress(msg)

    try:
        progress("拉取收藏夹明细…")
        info, medias = client.fav_medias(media_id_int)
        details = {}
        for item in medias:
            bvid = item.get("bvid") or item.get("bv_id")
            if bvid:
                details[bvid] = item

        # 权威成员名单：一次取全、不分页；失效条目可能只在明细里出现，故两边取并集。
        # 名单拿不到就整轮作废（交给下面的 except 记账），不能拿明细顶替：明细不是完整名单，
        # 「没扫到」会被当成「还在」，而且只在明细里的条目永远进不了比对。
        ids = client.fav_ids(media_id_int)
        order = list(dict.fromkeys(x["bvid"] for x in ids))
        known = set(order)
        order += [b for b in details if b not in known]  # 只在明细里出现的条目也要判定
        member_set = set(order)

        progress(f"比对 {len(member_set)} 个视频…")

        # 列表判定纯内存完成：这一步不联网，也不碰数据库
        rows: list[tuple[str, dict, object, str]] = []
        pending_covers: list[tuple[str, str]] = []
        for bvid in order:
            item = details.get(bvid) or {}
            attr = item.get("attr")
            state = classify_listed(attr, item.get("title"))  # 判定用接口原值，meta 里的标题已按失效清洗
            if prev.get(bvid) == STATE_UNAVAILABLE and attr is None and not item.get("title"):
                # 名单只证明仍在夹中，不能证明失效占位已经恢复正常。
                state = STATE_UNAVAILABLE
            meta = _meta_from_media(item, dead=state == STATE_UNAVAILABLE)
            rows.append((bvid, meta, attr, state))
            if state == STATE_PRESENT and covers and meta.get("cover_url"):
                pending_covers.append((bvid, meta["cover_url"]))

        # 一次性短事务提交列表状态：持写锁期间不联网
        try:
            if isinstance(info, dict):
                store.set_favlist_cover(conn, media_id, info.get("cover"))
            for seq, (bvid, meta, attr, state) in enumerate(rows):
                prev_state, changed = store.set_state(
                    conn,
                    media_id,
                    bvid,
                    state,
                    in_favlist=True,
                    seq=seq,
                    fav_time=meta.get("_fav_time"),
                    attr=attr,
                    suppress_event=first_run,
                    commit=False,
                    previous_states=prev,
                    meta=meta,
                )
                if prev_state is None:
                    stats["added"] += 1
                if changed:
                    stats["changed"].append(
                        {"bvid": bvid, "from": prev_state, "to": state, "title": meta.get("title")}
                    )
                    if state in (STATE_UNAVAILABLE, STATE_REMOVED):
                        stats["removed"] += 1
            conn.commit()  # 列表循环内的写入统一提交，别逐条 fsync
        except BaseException:
            conn.rollback()
            raise

        # 以前在、这次不在：先把 client.view 全跑完，结果收在内存里，再短事务写库
        gone = [b for b in prev if b not in member_set]
        checks: list[tuple[str, str, int | None, dict | None, bool]] = []
        for bvid in gone:
            old = prev[bvid]
            if old == STATE_UNAVAILABLE:
                # 仅记录夹内失效占位消失的那一轮。突然消失后才核实为失效的，保留提醒。
                if bvid in previous_members:
                    checks.append((bvid, STATE_UNAVAILABLE, None, None, False))
                continue
            if old == STATE_REMOVED:
                continue
            if stats.get("aborted") or not budget.spend():
                checks.append((bvid, STATE_MISSING, None, None, False))
                continue
            progress(f"核实 {bvid}…")
            stats["verified"] += 1
            try:
                code, data, _msg = client.view(bvid=bvid)
            except api.ApiError as exc:
                code = exc.code if exc.code in api.RISK_CODES else None
                data = None
            if code in api.RISK_CODES:
                # 余下的条目已确定不在名单中，不能留作 present 进入下载队列。
                stats["aborted"] = "risk"
                stats["error"] = f"核实视频时被风控（{code}），本轮已中止"
                data = None
            state = classify_verify(code)
            checks.append((bvid, state, code, data, True))
            if state == STATE_REMOVED and data and covers and data.get("pic"):
                pending_covers.append((bvid, data["pic"]))  # removed=视频还活着，封面仍可取

        # 核实结果一次性落库：网络已经跑完，这里只做短写
        try:
            for bvid, state, code, data, checked in checks:
                meta = None
                if data and state == STATE_REMOVED:
                    meta = {
                        "aid": str(data.get("aid") or "") or None,
                        "title": data.get("title"),
                        "up_mid": (data.get("owner") or {}).get("mid"),
                        "up_name": (data.get("owner") or {}).get("name"),
                        "duration": data.get("duration") or None,
                        "cover_url": data.get("pic"),
                    }
                prev_state, changed = store.set_state(
                    conn, media_id, bvid, state,
                    in_favlist=False,
                    avail_code=code, checked=checked, suppress_event=first_run, commit=False,
                    previous_states=prev, meta=meta,
                )
                if changed and state in (STATE_UNAVAILABLE, STATE_REMOVED):
                    stats["removed"] += 1
                    stats["changed"].append({"bvid": bvid, "from": prev_state, "to": state})
            conn.commit()
        except BaseException:
            conn.rollback()
            raise

        # 封面留证放在全部事务之外：慢的是网络，SQLite 写锁不该跟着等
        error = stats.get("error")
        if not error:
            for bvid, url in pending_covers:
                _remember_cover(client, bvid, url)

        counts = store.counts(conn, media_id)
        stats["invalidated"] = sum(change["to"] == STATE_UNAVAILABLE for change in stats["changed"])
        stats["departed"] = len(previous_members - member_set)
        stats["archived"] = sum(
            bv not in archived and (state == STATE_REMOVED or
                                    (bv in previous_members and prev[bv] == STATE_UNAVAILABLE))
            for bv, state, *_ in checks
        )
        stats["total"] = counts["total"]
        stats["counts"] = counts
        store.mark_scan_result(conn, media_id, not error, error)
        store.finish_scan(
            conn, scan_id, not error, error=error,
            added=stats["added"], removed=stats["removed"], verified=stats["verified"]
        )
        progress(error or "完成")
        return stats
    except Exception as exc:
        # 中途异常时先回滚未提交的半截写入，别让下面的 mark_scan_result/finish_scan 顺带提交它
        conn.rollback()
        # 只有接口明确答「这个夹读不到」（retryable=False）才计入连续失败。
        # 风控现在也是 retryable=False（等下一轮再来），但它不代表夹没了：
        # 计进去连续三轮风控就会把整张守望列表停掉，必须排除。
        permanent = (
            isinstance(exc, api.ApiError) and not exc.retryable and exc.code not in api.RISK_CODES
        )
        store.mark_scan_result(conn, media_id, False, str(exc), permanent=permanent)
        store.finish_scan(conn, scan_id, False, error=str(exc))
        raise


def scan_all(
    conn, client, *, media_ids=None, verify_budget: int | None = None, on_progress=None, covers=True, should_stop=None
) -> dict:
    """扫选中的（或指定的一批）收藏夹。"""
    rows = store.list_favlists(conn, selected_only=media_ids is None)
    if media_ids is not None:
        wanted = {str(m) for m in media_ids}
        rows = [r for r in rows if str(r["media_id"]) in wanted]
    out = {}
    # 预算按「每次扫描」计，不是每个夹各发一份（7 个夹就是 7 倍核实的实测教训）
    budget = api.Budget(config.verify_budget() if verify_budget is None else verify_budget)
    if budget.left:
        rows = store.order_for_scan(conn, rows)
    for row in rows:
        if should_stop and should_stop():
            break
        mid = row["media_id"]
        try:
            out[mid] = scan_favlist(
                conn, client, mid, budget=budget, on_progress=on_progress, covers=covers
            )
            if out[mid].get("aborted") == "risk":
                break  # 核实阶段被风控：剩下的夹留给下一轮，否则每个夹都要先等满惩罚
        except Exception as exc:  # noqa: BLE001
            out[mid] = {"error": str(exc)}
            if isinstance(exc, api.ApiError) and exc.code in api.RISK_CODES:
                out[mid]["aborted"] = "risk"
                break  # 整轮已被风控：剩下的夹下一轮再来，别挨个白等惩罚
    return out


# ---- 备份目录里的只读产物 -------------------------------------------------


def _history_fields(video: dict) -> dict:
    return {
        "in_favlist": video["in_favlist"],
        "removed_at": video["removed_at"],
        "unavailable_at": video["unavailable_at"],
        "archived_at": video["archived_at"],
    }


def export_snapshot(conn, media_id, backup_root: str) -> Path | None:
    """把当前状态导出到备份目录的 `.favsentinel/`（只读产物，删掉可重建）。"""
    if not backup_root:
        return None
    row = conn.execute("SELECT * FROM favlist WHERE media_id=?", (str(media_id),)).fetchone()
    if row is None:
        return None
    title = row["title"]
    # 目录名必须与 yt-dlp 下载目录（backup.resolve_own_dir）一致，否则快照会跑到另一个空目录里
    folder = backup.resolve_own_dir(conn, row, backup_root, create=False)
    # 目录是 yt-dlp 真下载时才建的：没下过视频就不写快照，别造空壳目录
    if not folder.is_dir():
        return None
    target = folder / ".favsentinel"
    if target.is_symlink() or (target / "covers").is_symlink():
        raise OSError(f"快照目录或封面目录是符号链接，已跳过写入：{target}")
    target.mkdir(exist_ok=True)
    videos = store.videos_of(conn, media_id)
    manifest = {
        "media_id": str(media_id),
        "title": title,
        "exported_at": store.now(),
        "note": "本文件由 state.db 导出，含已归档记录，删除后可由程序重建",
        "counts": store.counts(conn, media_id, include_archived=True),
        "videos": [
            {
                "bvid": v["bvid"],
                "title": v.get("title"),
                "up_name": v.get("up_name"),
                "state": v["state"],
                "attr": v.get("attr"),
                "avail_code": v.get("avail_code"),
                "fav_time": v.get("fav_time"),
                **_history_fields(v),
                "path": v.get("path"),
            }
            for v in videos
        ],
    }
    failures = {
        "media_id": str(media_id),
        "title": title,
        "exported_at": store.now(),
        "note": "含已归档记录，unavailable=视频已不可访问，removed=移出该夹时视频仍可访问",
        "failures": [
            {
                "bvid": v["bvid"],
                "title": v.get("title"),
                "up_name": v.get("up_name"),
                "cover_url": v.get("cover_url"),
                "state": v["state"],
                "avail_code": v.get("avail_code"),
                "first_known": v.get("fav_time"),
                **_history_fields(v),
            }
            for v in videos
            if v["state"] in (STATE_UNAVAILABLE, STATE_REMOVED)
        ],
    }
    atomic_write_text(target / "manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2))
    atomic_write_text(target / "failures.json", json.dumps(failures, ensure_ascii=False, indent=2))
    # 失效视频的封面单独抄一份进快照：原地址过一阵就只剩占位图了
    for v in videos:
        if v["state"] not in (STATE_UNAVAILABLE, STATE_REMOVED):
            continue
        src = config.covers_dir() / f"{v['bvid']}.jpg"
        if src.is_file():
            atomic_write_bytes(target / "covers" / src.name, src.read_bytes())
    return target


def export_all(conn, backup_root: str) -> list[Path]:
    out = []
    for row in store.list_favlists(conn):
        p = export_snapshot(conn, row["media_id"], backup_root)
        if p:
            out.append(p)
    return out
