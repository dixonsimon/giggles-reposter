import datetime
import json
import os
import shutil
import threading
import time
from pathlib import Path
from typing import List, Dict, Optional, Tuple, Any
from config import DATABASE_FILE, DATA_DIR, MEDIA_DIR, DAILY_CAPS_FILE, load_config, normalize_source

# Re-entrant so read-modify-write helpers can hold the lock across load + save.
# Without this, the scheduler thread, manual-upload thread and API requests could
# interleave and silently drop each other's updates.
_lock = threading.RLock()

# How long to keep quota history for posts that were cleared from the queue.
_HISTORY_RETENTION_SECONDS = 7 * 86400


def _atomic_write_json(path: Path, data: Any) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
    os.replace(tmp, path)


def _ensure_db() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    if not DATABASE_FILE.exists():
        _atomic_write_json(DATABASE_FILE, [])


def load_posts() -> List[Dict]:
    with _lock:
        _ensure_db()
        try:
            with open(DATABASE_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            return data if isinstance(data, list) else []
        except Exception as e:
            # Keep a copy of the unreadable file; otherwise the next save would
            # overwrite the whole queue/history with an empty list.
            backup = DATABASE_FILE.with_suffix(f".corrupt-{int(time.time())}.json")
            try:
                shutil.copy2(DATABASE_FILE, backup)
                from logger import log
                log(f"posts database could not be read ({e}); backed up to {backup.name}", "ERROR")
            except Exception:
                pass
            return []


def save_posts(posts: List[Dict]) -> None:
    with _lock:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        _atomic_write_json(DATABASE_FILE, posts)


def get_post(post_id: str) -> Optional[Dict]:
    for p in load_posts():
        if p.get("id") == post_id:
            return p
    return None


def is_known(post_id: str) -> bool:
    return get_post(post_id) is not None


def upsert_post(post_data: Dict) -> Dict:
    with _lock:
        posts = load_posts()
        for p in posts:
            if p.get("id") == post_data.get("id"):
                p.update(post_data)
                save_posts(posts)
                return p
        posts.insert(0, post_data)
        save_posts(posts)
        return post_data


def update_post_status(post_id: str, status: str, error: str = "", extra: Optional[Dict] = None) -> Optional[Dict]:
    with _lock:
        posts = load_posts()
        for p in posts:
            if p.get("id") == post_id:
                p["status"] = status
                if error:
                    p["error"] = error
                if extra:
                    p.update(extra)
                save_posts(posts)
                return p
    return None


def delete_post_media_files(post_id: str, post_data: Optional[Dict] = None) -> Tuple[int, int]:
    """Deletes all media files matching the given post_id from MEDIA_DIR. Returns (files_deleted, bytes_freed)."""
    deleted_count = 0
    bytes_freed = 0
    if not MEDIA_DIR.exists():
        return 0, 0

    specific_files = set()
    if post_data:
        if post_data.get("video_file"):
            specific_files.add(str(post_data["video_file"]))
        if post_data.get("local_thumbnail"):
            specific_files.add(str(post_data["local_thumbnail"]))

    for f in list(MEDIA_DIR.iterdir()):
        if not f.is_file():
            continue
        pid = str(post_id)
        # Shortcodes are case-sensitive ("DfiRb2..." vs "DfiRB2..."), so match exactly.
        matches = bool(pid) and (
            f.name in specific_files
            or f.name.startswith(f"{pid}.")
            or f.name.startswith(f"{pid}_")
        )
        if matches:
            try:
                sz = f.stat().st_size
                f.unlink(missing_ok=True)
                deleted_count += 1
                bytes_freed += sz
            except Exception:
                pass
    return deleted_count, bytes_freed


def clear_all_media_files() -> Tuple[int, int]:
    """Deletes all media files inside MEDIA_DIR. Returns (files_deleted, bytes_freed)."""
    deleted_count = 0
    bytes_freed = 0
    if not MEDIA_DIR.exists():
        return 0, 0
    for f in list(MEDIA_DIR.iterdir()):
        if f.is_file() and f.name != ".gitkeep":
            try:
                sz = f.stat().st_size
                f.unlink(missing_ok=True)
                deleted_count += 1
                bytes_freed += sz
            except Exception:
                pass
    return deleted_count, bytes_freed


def delete_post(post_id: str, delete_files: bool = True) -> Dict[str, Any]:
    with _lock:
        posts = load_posts()
        post_to_delete = None
        new_posts = []
        for p in posts:
            if p.get("id") == post_id:
                post_to_delete = p
            else:
                new_posts.append(p)
        if post_to_delete is not None:
            # Keep reposted entries in the quota history so deleting a post
            # doesn't let the bot exceed Giggles' posting limits.
            _record_history([post_to_delete])
            save_posts(new_posts)

    if post_to_delete is not None:
        files_del = 0
        bytes_del = 0
        if delete_files:
            files_del, bytes_del = delete_post_media_files(post_id, post_to_delete)
        return {
            "deleted": True,
            "post_id": post_id,
            "files_deleted": files_del,
            "bytes_freed": bytes_del
        }
    return {"deleted": False, "post_id": post_id, "files_deleted": 0, "bytes_freed": 0}


def _iso_to_epoch(value) -> float:
    try:
        return datetime.datetime.fromisoformat(str(value)).timestamp()
    except Exception:
        return 0.0


def _record_history(posts: List[Dict]) -> None:
    """Remember reposted posts in the quota history so removing them from the queue
    doesn't reset the rolling posting limit. Also prunes very old entries."""
    with _lock:
        caps = load_daily_caps()
        history = caps.setdefault("cycle_history", [])
        existing = {e.get("id") for e in history if e.get("id")}
        changed = False
        for p in posts:
            pid = p.get("id")
            if p.get("status") != "reposted" or not pid or pid in existing:
                continue
            reposted_at = str(p.get("reposted_at") or "")
            history.append({
                "id": pid,
                "timestamp": _iso_to_epoch(reposted_at) or time.time(),
                "source": p.get("source", ""),
                "reposted_at": reposted_at
            })
            existing.add(pid)
            changed = True
        cutoff = time.time() - _HISTORY_RETENTION_SECONDS
        pruned = [e for e in history if (e.get("timestamp") or 0) >= cutoff]
        if len(pruned) != len(history):
            caps["cycle_history"] = pruned
            changed = True
        if changed:
            save_daily_caps(caps)


def clear_posts_queue(scope: str = "all", delete_files: bool = True, reset_quota: bool = False) -> Dict[str, Any]:
    """
    Clears posts from the queue database and deletes downloaded video files from disk.
    scope: 'all', 'reposted', 'pending' (detected/downloaded), 'failed'.
    reset_quota: when False (default) reposted posts stay counted toward the rolling
    quota so Giggles' rate limits aren't breached.
    """
    if scope not in ("all", "reposted", "pending", "failed"):
        return {"success": False, "error": f"Unknown scope '{scope}'"}

    with _lock:
        posts = load_posts()
        to_delete = []
        remaining = []
        for p in posts:
            st = p.get("status", "")
            if (
                scope == "all"
                or (scope == "reposted" and st == "reposted")
                or (scope == "pending" and st in ("detected", "downloaded"))
                or (scope == "failed" and st == "failed")
            ):
                to_delete.append(p)
            else:
                remaining.append(p)

        if reset_quota:
            caps = load_daily_caps()
            caps["cycle_history"] = []
            save_daily_caps(caps)
        else:
            _record_history(to_delete)

        save_posts(remaining)

    total_files_deleted = 0
    total_bytes_freed = 0
    if delete_files:
        if scope == "all":
            total_files_deleted, total_bytes_freed = clear_all_media_files()
        else:
            for p in to_delete:
                f_del, b_del = delete_post_media_files(p.get("id", ""), p)
                total_files_deleted += f_del
                total_bytes_freed += b_del

    from logger import log
    mb_freed = round(total_bytes_freed / (1024 * 1024), 2)
    log(f"Queue cleared: {len(to_delete)} posts removed, {total_files_deleted} media files deleted ({mb_freed} MB freed).", "SUCCESS")

    return {
        "success": True,
        "scope": scope,
        "posts_cleared": len(to_delete),
        "files_deleted": total_files_deleted,
        "bytes_freed": total_bytes_freed,
        "space_freed_mb": mb_freed,
        "remaining_count": len(remaining)
    }


def load_daily_caps() -> Dict:
    with _lock:
        if DAILY_CAPS_FILE.exists():
            try:
                with open(DAILY_CAPS_FILE, "r", encoding="utf-8") as f:
                    data = json.load(f)
                return data if isinstance(data, dict) else {}
            except Exception:
                return {}
        return {}


def save_daily_caps(caps: Dict) -> None:
    with _lock:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        _atomic_write_json(DAILY_CAPS_FILE, caps)


def _reposts_in_window(cutoff_epoch: float) -> List[Tuple[float, str]]:
    """(epoch, normalized_source) for every repost since cutoff, from the queue plus
    the history of cleared posts, each post counted once."""
    out: List[Tuple[float, str]] = []
    seen = set()
    for p in load_posts():
        if p.get("status") != "reposted":
            continue
        epoch = _iso_to_epoch(p.get("reposted_at"))
        if epoch and epoch >= cutoff_epoch:
            out.append((epoch, normalize_source(p.get("source"))))
            if p.get("id"):
                seen.add(p["id"])
    for entry in load_daily_caps().get("cycle_history", []):
        pid = entry.get("id")
        if pid and pid in seen:
            continue
        epoch = entry.get("timestamp") or 0
        if epoch >= cutoff_epoch:
            out.append((epoch, normalize_source(entry.get("source"))))
            if pid:
                seen.add(pid)
    return out


def _cycle_hours_or_default(cycle_hours: Optional[float]) -> float:
    if cycle_hours is None:
        cycle_hours = float(load_config().get("quota_cycle_hours", 6))
    return max(0.1, float(cycle_hours))


def count_reposts_in_cycle(source_url: Optional[str] = None, cycle_hours: Optional[float] = None) -> int:
    cycle_hours = _cycle_hours_or_default(cycle_hours)
    reposts = _reposts_in_window(time.time() - cycle_hours * 3600)
    if not source_url:
        return len(reposts)
    key = normalize_source(source_url)
    return sum(1 for _, src in reposts if src and src == key)


def count_reposts_today(target_date: Optional[str] = None, source_url: Optional[str] = None) -> int:
    """Fallback helper matching current cycle count or target_date."""
    return count_reposts_in_cycle(source_url=source_url)


def is_daily_limit_reached(cycle_hours: Optional[float] = None) -> bool:
    limit = int(load_config().get("daily_total_limit", 10))
    return count_reposts_in_cycle(cycle_hours=cycle_hours) >= limit


def get_source_quota(source_url: str, conf: Optional[Dict] = None, default: int = 3) -> int:
    """Per-source quota from config, matched on the normalized username."""
    conf = conf or load_config()
    key = normalize_source(source_url)
    for src, q in (conf.get("daily_source_quotas") or {}).items():
        if normalize_source(src) == key:
            try:
                return int(q)
            except (TypeError, ValueError):
                return default
    return default


def get_cycle_quota_summary(cycle_hours: Optional[float] = None) -> Dict:
    conf = load_config()
    cycle_hours = _cycle_hours_or_default(cycle_hours if cycle_hours is not None else conf.get("quota_cycle_hours", 6))
    quotas = conf.get("daily_source_quotas") or {}
    total_limit = int(conf.get("cycle_total_limit", conf.get("daily_total_limit", 10)))

    cycle_seconds = cycle_hours * 3600
    now_epoch = time.time()
    reposts = _reposts_in_window(now_epoch - cycle_seconds)

    total_reposted = len(reposts)
    next_slot_seconds = 0
    if reposts:
        oldest_in_cycle = min(e for e, _ in reposts)
        next_slot_seconds = max(0, int((oldest_in_cycle + cycle_seconds) - now_epoch))

    per_source: Dict[str, int] = {}
    for _, src in reposts:
        per_source[src] = per_source.get(src, 0) + 1

    summary = {
        "date": datetime.date.today().isoformat(),
        "cycle_hours": cycle_hours,
        "cycle_limit": total_limit,
        "daily_limit": total_limit,
        "total_reposted": total_reposted,
        "total_reposted_in_cycle": total_reposted,
        "remaining_total": max(0, total_limit - total_reposted),
        "remaining_in_cycle": max(0, total_limit - total_reposted),
        "next_slot_in_seconds": next_slot_seconds,
        "next_slot_in_minutes": int(round(next_slot_seconds / 60)),
        "is_completed": total_reposted >= total_limit,
        "sources": {}
    }
    for src, q in quotas.items():
        reposted = per_source.get(normalize_source(src), 0)
        summary["sources"][src] = {
            "quota": q,
            "reposted": reposted,
            "remaining": max(0, int(q) - reposted)
        }
    return summary


get_daily_quota_summary = get_cycle_quota_summary
