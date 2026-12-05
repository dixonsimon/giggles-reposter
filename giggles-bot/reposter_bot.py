import datetime
import re
import threading
import time
from pathlib import Path
from typing import Dict, List, Optional

from config import load_config, MEDIA_DIR, normalize_source
from database import (
    load_posts, upsert_post, update_post_status, get_post, is_known,
    get_daily_quota_summary, count_reposts_in_cycle, get_source_quota
)
from giggles_client import GigglesClient
from instagram_service import fetch_reels_from_source, download_reel, inspect_single_url, fetch_was_blocked
from logger import log

_client = GigglesClient()
_is_checking = False
_check_lock = threading.Lock()
_rate_limited_until: float = 0
# Serializes publishing so the scheduler, manual uploads and dashboard clicks can't
# publish the same reel twice at the same moment.
_publish_lock = threading.Lock()


def _is_rate_limit_error(err: str) -> bool:
    e = (err or "").lower()
    return "429" in e or "rate limit" in e


def _new_post_record(item: Dict, source: str, repost_caption: str, url: Optional[str] = None) -> Dict:
    """Fields for a newly discovered reel. Used with upsert_post only when the post is new
    (or not yet reposted), so an existing download isn't thrown away."""
    return {
        "id": item["id"],
        "source": source,
        "uploader": item.get("uploader"),
        "title": item.get("title"),
        "caption": item.get("caption"),
        "repost_caption": repost_caption,
        "url": url or item.get("url"),
        "thumbnail": item.get("thumbnail"),
        "timestamp": item.get("timestamp"),
        "video_file": None,
        "local_thumbnail": None,
        "status": "detected",
        "created_at": datetime.datetime.now().isoformat(),
        "reposted_at": None,
        "error": ""
    }


def _upsert_discovered(record: Dict) -> Dict:
    existing = get_post(record["id"])
    if existing:
        # Keep the existing download and history; only refresh caption/metadata.
        keep = {k: v for k, v in record.items()
                if k not in ("video_file", "local_thumbnail", "status", "created_at", "reposted_at", "error")}
        return upsert_post(keep)
    return upsert_post(record)


def format_caption(original_caption: Optional[str], template: str) -> str:
    original_caption = original_caption or ""
    if not template:
        return original_caption
    if "{caption}" in template:
        return template.replace("{caption}", original_caption)
    return template


def check_sources_now() -> Dict:
    global _is_checking, _rate_limited_until
    with _check_lock:
        if _is_checking:
            return {"status": "already_running", "message": "A check is already in progress"}
        _is_checking = True

    try:
        config = load_config()
        sources = config.get("sources", [])
        auto_repost = config.get("auto_repost", False)
        caption_tmpl = config.get("caption_template", "{caption}")

        # Check rolling cycle quota status
        cycle_hours = float(config.get("quota_cycle_hours", 6))
        today_summary = get_daily_quota_summary(cycle_hours=cycle_hours)
        if today_summary.get("is_completed"):
            log(
                f"Cycle repost limit reached ({today_summary['total_reposted']}/{today_summary['daily_limit']} reels in last {int(cycle_hours)}h). "
                f"Active cycle complete. Next posting will resume as earlier posts age out of the {int(cycle_hours)}-hour cycle.",
                "INFO"
            )
            return {"status": "cycle_limit_reached", "summary": today_summary}

        remaining_total = today_summary.get("remaining_total", 10)
        log(f"Starting check for {len(sources)} Instagram sources... (Remaining: {remaining_total}/{today_summary['daily_limit']} in last {int(cycle_hours)}h)", "INFO")
        new_count = 0

        max_age_hours = int(config.get("max_age_hours", 24))
        cutoff_timestamp = time.time() - (max_age_hours * 3600)

        for src_idx, src in enumerate(sources):
            if remaining_total <= 0:
                log(f"Cycle limit reached for the last {int(cycle_hours)}h. Stopping scan.", "INFO")
                break

            if src_idx > 0:
                time.sleep(6)  # Pause briefly between accounts to respect Instagram rate limits

            quota = get_source_quota(src, config, default=5)
            reposted_so_far = count_reposts_in_cycle(source_url=src, cycle_hours=cycle_hours)
            src_remaining = max(0, quota - reposted_so_far)

            if src_remaining <= 0:
                log(f"Cycle quota reached for {src} ({reposted_so_far}/{quota} reels in last {int(cycle_hours)}h). Skipping for now.", "INFO")
                continue

            max_needed = min(src_remaining, remaining_total)
            reels = fetch_reels_from_source(src, max_items=15)

            # Filter reels posted within the last max_age_hours (default 24h)
            recent_reels = [item for item in reels if (item.get("timestamp") or 0) >= cutoff_timestamp]
            if not recent_reels and reels:
                # If no reels in 24h, fallback to latest non-pinned reels (up to 90 days)
                fallback_cutoff = time.time() - (90 * 86400)
                recent_reels = [item for item in reels if (item.get("timestamp") or 0) >= fallback_cutoff]

            # Filter out already known reels
            new_candidates = [item for item in recent_reels if not is_known(item["id"])][:max_needed]

            for item in new_candidates:
                pid = item["id"]
                upsert_post(_new_post_record(
                    item, item.get("source") or src, format_caption(item.get("caption") or "", caption_tmpl)
                ))
                new_count += 1
                log(f"Discovered reel for {src} (target {reposted_so_far + 1}/{quota}): {item.get('title') or pid}", "SUCCESS")

                # If auto_repost is enabled, immediately download and repost!
                if auto_repost:
                    if time.time() < _rate_limited_until:
                        rem = int(_rate_limited_until - time.time())
                        log(f"Giggles rate limit active ({rem}s left). Downloading {pid} to queue.", "INFO")
                        download_post_video(pid)
                    else:
                        try:
                            res = download_and_repost(pid)
                            if res.get("success"):
                                remaining_total -= 1
                                reposted_so_far += 1
                                if remaining_total <= 0:
                                    break
                                post_delay = int(config.get("post_delay_seconds", 180))
                                log(f"Reel {pid} published. Waiting {post_delay // 60}m ({post_delay}s) break before next reel to prevent suspicion...", "INFO")
                                time.sleep(post_delay)
                            else:
                                err = res.get("error", "")
                                log(f"Auto-repost for {pid} failed: {err}", "WARN")
                                if not _client.is_authenticated():
                                    break
                        except Exception as post_err:
                            log(f"Auto-repost error for {pid}: {post_err}", "WARN")

        # Also process any previously detected/downloaded but unposted reels if auto_repost is on and quota remains
        if auto_repost and _client.is_authenticated() and remaining_total > 0:
            if time.time() < _rate_limited_until:
                rem = int(_rate_limited_until - time.time())
                log(f"Giggles hourly post quota active ({rem}s left). Will retry after reset.", "WARN")
            else:
                post_delay = int(config.get("post_delay_seconds", 180))
                monitored = {normalize_source(s) for s in sources}
                for p in load_posts():
                    if remaining_total <= 0:
                        break
                    if p.get("status") not in ("detected", "downloaded") or p.get("giggles_post_id"):
                        continue
                    # Respect per-source quotas for queued reels from monitored accounts too
                    p_src = p.get("source") or ""
                    if normalize_source(p_src) in monitored:
                        src_quota = get_source_quota(p_src, config, default=5)
                        if count_reposts_in_cycle(source_url=p_src, cycle_hours=cycle_hours) >= src_quota:
                            continue
                    log(f"Auto-reposting pending reel {p['id']}...", "INFO")
                    res = download_and_repost(p["id"])
                    if res.get("success"):
                        remaining_total -= 1
                        if remaining_total > 0:
                            log(f"Reel {p['id']} published. Waiting {post_delay // 60}m ({post_delay}s) before the next reel...", "INFO")
                            time.sleep(post_delay)
                    elif _is_rate_limit_error(res.get("error", "")) or not _client.is_authenticated():
                        break

        log(f"Source check complete. Discovered {new_count} new reels.", "INFO")
        return {"status": "success", "new_posts_found": new_count}
    except Exception as e:
        log(f"Error checking sources: {e}", "ERROR")
        return {"status": "error", "message": str(e)}
    finally:
        with _check_lock:
            _is_checking = False


def download_post_video(post_id: str) -> Optional[Path]:
    post = get_post(post_id)
    if not post:
        log(f"Post {post_id} not found in database", "ERROR")
        return None

    # Check if already downloaded
    if post.get("video_file"):
        vp = MEDIA_DIR / post["video_file"]
        if vp.exists():
            return vp

    vpath, tpath = download_reel(post["url"], post_id)
    if vpath:
        update_post_status(post_id, "downloaded", extra={
            "video_file": vpath.name,
            "local_thumbnail": tpath.name if tpath else None,
            "error": ""
        })
        return vpath
    else:
        update_post_status(post_id, "failed", error="Download failed")
        return None


def repost_to_giggles(post_id: str, custom_caption: Optional[str] = None, allow_duplicate: bool = False) -> Dict:
    with _publish_lock:
        return _repost_to_giggles_locked(post_id, custom_caption, allow_duplicate)


def _repost_to_giggles_locked(post_id: str, custom_caption: Optional[str], allow_duplicate: bool) -> Dict:
    global _rate_limited_until
    post = get_post(post_id)
    if not post:
        return {"success": False, "error": f"Post {post_id} not found"}

    if post.get("status") == "reposted" and not allow_duplicate:
        msg = f"Reel {post_id} was already reposted to Giggles (post {post.get('giggles_post_id') or 'unknown'})."
        log(msg, "WARN")
        return {"success": False, "error": msg, "already_reposted": True}

    if not _client.is_authenticated():
        msg = "Cannot repost: Giggles account not connected. Please click 'Connect Giggles Account' first."
        log(msg, "WARN")
        return {"success": False, "error": msg}

    if time.time() < _rate_limited_until:
        rem = int(_rate_limited_until - time.time())
        msg = f"Cannot repost now: Giggles hourly limit active. Resuming in {rem}s."
        log(msg, "WARN")
        return {"success": False, "error": msg}

    # Ensure video is downloaded
    video_path = None
    if post.get("video_file"):
        vp = MEDIA_DIR / post["video_file"]
        if vp.exists():
            video_path = vp

    if not video_path:
        log(f"Downloading video for {post_id} before publishing...", "INFO")
        video_path = download_post_video(post_id)
        if not video_path:
            return {"success": False, "error": "Failed to download video"}

    caption = custom_caption or post.get("repost_caption") or post.get("caption") or ""

    thumb_path = None
    if post.get("local_thumbnail"):
        tp = MEDIA_DIR / post["local_thumbnail"]
        if tp.exists():
            thumb_path = tp

    try:
        log(f"Posting {post_id} to Giggles...", "INFO")
        res = _client.publish_post(video_path, caption, thumbnail_path=thumb_path)
        now_str = datetime.datetime.now().isoformat()
        update_post_status(post_id, "reposted", extra={
            "reposted_at": now_str,
            "repost_caption": caption,
            "giggles_post_id": res.get("post_id"),
            "error": ""
        })
        log(f"Reel {post_id} reposted to Giggles successfully! (Post ID: {res.get('post_id')})", "SUCCESS")
        return {"success": True, "details": res}
    except Exception as e:
        err = str(e)
        if _is_rate_limit_error(err):
            retry_after = 900
            match = re.search(r'"retryAfter"\s*:\s*(\d+)', err)
            if match:
                retry_after = int(match.group(1)) + 15
            _rate_limited_until = time.time() + retry_after
            update_post_status(post_id, "downloaded", extra={
                "error": f"Rate limited by Giggles (10/hr). Queued to auto-retry in {retry_after}s."
            })
            log(f"Giggles rate limit reached (10 posts/hour). Pausing automatic publishing for {retry_after}s.", "WARN")
            return {"success": False, "error": f"Rate limited by Giggles. Will automatically retry in {retry_after}s."}
        else:
            update_post_status(post_id, "failed", error=err)
            log(f"Failed to post {post_id} to Giggles: {err}", "ERROR")
            return {"success": False, "error": err}


def download_and_repost(post_id: str) -> Dict:
    vpath = download_post_video(post_id)
    if not vpath:
        return {"success": False, "error": "Download failed"}
    return repost_to_giggles(post_id)


def quick_repost_url(url: str, custom_caption: Optional[str] = None, allow_duplicate: bool = False) -> Dict:
    """
    Directly fetches a single Instagram Reel URL, downloads it, and reposts it to Giggles.
    """
    clean_url = url.strip()
    if "instagram.com/" not in clean_url.lower():
        return {"success": False, "error": "Please paste an Instagram post or reel URL."}
    log(f"Quick Repost requested for URL: {clean_url}", "INFO")

    # Inspect metadata
    meta = inspect_single_url(clean_url)
    if not meta or not meta.get("id"):
        return {"success": False, "error": "Could not extract video metadata from Instagram. Ensure the URL is valid and public."}

    pid = meta["id"]
    existing = get_post(pid)
    if existing and existing.get("status") == "reposted" and not allow_duplicate:
        return {
            "success": False,
            "already_reposted": True,
            "post_id": pid,
            "error": f"This reel was already reposted to Giggles on {str(existing.get('reposted_at') or '')[:16].replace('T', ' ')}."
        }

    config = load_config()
    caption_tmpl = config.get("caption_template", "{caption}")
    final_caption = custom_caption or format_caption(meta.get("caption") or "", caption_tmpl)

    _upsert_discovered(_new_post_record(meta, "quick_repost", final_caption, url=clean_url))

    # Download (reuses an existing local file if there is one)
    vpath = download_post_video(pid)
    if not vpath:
        return {"success": False, "error": "Failed to download video file"}

    # Repost if connected
    if _client.is_authenticated():
        return repost_to_giggles(pid, custom_caption=final_caption, allow_duplicate=allow_duplicate)
    log(f"Reel {pid} downloaded and saved to queue! Connect Giggles to publish it.", "INFO")
    return {
        "success": True,
        "message": "Video downloaded successfully and added to queue. Please connect your Giggles account to publish.",
        "post_id": pid
    }


# ==========================================
# Manual Account Upload Support
# ==========================================
_manual_lock = threading.Lock()
_manual_status: Dict = {
    "running": False,
    "source": "",
    "total": 0,
    "current": 0,
    "step": "idle",
    "message": "Idle",
    "break_seconds_left": 0,
    "uploaded_ids": [],
    "error": None
}


def get_manual_upload_status() -> Dict:
    global _manual_status
    with _manual_lock:
        st = _manual_status.copy()
        st["uploaded_ids"] = list(st.get("uploaded_ids", []))
        return st


def start_manual_upload(source_url: str, count: int = 1, custom_caption: Optional[str] = None) -> Dict:
    global _manual_status
    with _manual_lock:
        if _manual_status.get("running"):
            return {
                "success": False,
                "error": "A manual upload task is already in progress. Please wait for it to complete."
            }
        _manual_status = {
            "running": True,
            "source": source_url,
            "total": count,
            "current": 0,
            "step": "starting",
            "message": f"Starting manual upload for {source_url} ({count} reels)...",
            "break_seconds_left": 0,
            "uploaded_ids": [],
            "error": None
        }

    t = threading.Thread(target=_manual_upload_worker, args=(source_url, count, custom_caption), daemon=True)
    t.start()
    return {"success": True, "message": f"Manual upload started for {source_url}"}


def _manual_upload_worker(source_url: str, count: int, custom_caption: Optional[str] = None):
    global _manual_status, _rate_limited_until
    clean_src = source_url.strip()
    if not clean_src.startswith("http"):
        u = clean_src.lstrip("@").strip()
        clean_src = f"https://www.instagram.com/{u}/"

    config = load_config()
    post_delay = int(config.get("post_delay_seconds", 180))
    caption_tmpl = config.get("caption_template", "{caption}")

    def _finish(step: str, message: str, error: Optional[str] = None):
        with _manual_lock:
            _manual_status["running"] = False
            _manual_status["step"] = step
            _manual_status["message"] = message
            _manual_status["break_seconds_left"] = 0
            if error:
                _manual_status["error"] = error

    try:
        if not _client.is_authenticated():
            msg = "Giggles account not connected. Click 'Connect with Google' first."
            log(f"Manual upload: {msg}", "WARN")
            _finish("error", msg, msg)
            return

        with _manual_lock:
            _manual_status["step"] = "fetching"
            _manual_status["message"] = f"Fetching latest reels from {clean_src}..."

        log(f"Manual upload: scanning {clean_src} for up to {count} unposted reels...", "INFO")
        reels = fetch_reels_from_source(clean_src, max_items=15)

        # Filter out already known/posted reels
        unposted = []
        for r in reels:
            rid = r.get("id") or ""
            if not rid:
                continue
            if is_known(rid):
                p = get_post(rid)
                if p and p.get("status") == "reposted":
                    continue
            unposted.append(r)

        if not unposted:
            if not reels and fetch_was_blocked(clean_src):
                msg = (f"Instagram blocked the scan of @{normalize_source(clean_src)}. Your Instagram session may have "
                       "expired: paste a fresh session ID in Settings, or post reels by link instead.")
                log(f"Manual upload: {msg}", "WARN")
                _finish("error", msg, msg)
                return
            msg = f"No new unposted reels found for {clean_src}."
            log(f"Manual upload: {msg}", "WARN")
            _finish("completed", msg)
            return

        targets = unposted[:count]
        with _manual_lock:
            _manual_status["total"] = len(targets)
            _manual_status["message"] = f"Found {len(targets)} unposted reels. Starting upload..."

        uploaded = []
        for idx, item in enumerate(targets):
            pid = item["id"]
            final_cap = custom_caption or format_caption(item.get("caption") or "", caption_tmpl)
            _upsert_discovered(_new_post_record(item, item.get("source") or clean_src, final_cap))

            with _manual_lock:
                _manual_status["current"] = idx + 1
                _manual_status["step"] = "downloading"
                _manual_status["message"] = f"Downloading reel {idx + 1} of {len(targets)} ({pid})..."

            vpath = download_post_video(pid)
            if not vpath:
                log(f"Manual upload: Failed to download reel {pid}", "ERROR")
                continue

            with _manual_lock:
                _manual_status["step"] = "uploading"
                _manual_status["message"] = f"Publishing reel {idx + 1} of {len(targets)} to Giggles..."

            res = repost_to_giggles(pid, custom_caption=final_cap)
            if res.get("success"):
                uploaded.append(pid)
                with _manual_lock:
                    _manual_status["uploaded_ids"] = list(uploaded)
                log(f"Manual upload: Reel {idx + 1}/{len(targets)} ({pid}) published successfully!", "SUCCESS")
            else:
                err = res.get("error", "Upload failed")
                log(f"Manual upload: Failed to publish {pid}: {err}", "ERROR")
                if _is_rate_limit_error(err):
                    _finish("error", f"Giggles rate limit reached: {err}", err)
                    return
                continue  # nothing was posted, so no need for the cooldown

            # Wait the configured break between posts (only after a successful post)
            if idx < len(targets) - 1 and post_delay > 0:
                log(f"Manual upload: Waiting {post_delay // 60}m ({post_delay}s) break before next reel...", "INFO")
                for sec in range(post_delay, 0, -1):
                    with _manual_lock:
                        _manual_status["step"] = "waiting_break"
                        _manual_status["break_seconds_left"] = sec
                        _manual_status["message"] = f"Reel {idx + 1}/{len(targets)} posted! Cooling down: {sec}s remaining before next reel..."
                    time.sleep(1)
                with _manual_lock:
                    _manual_status["break_seconds_left"] = 0

        _finish("completed", f"Uploaded {len(uploaded)} of {len(targets)} reels from {clean_src}.")
        log(f"Manual upload completed: {len(uploaded)} reels posted.", "SUCCESS")

    except Exception as e:
        log(f"Manual upload exception: {e}", "ERROR")
        _finish("error", f"Manual upload error: {e}", str(e))
