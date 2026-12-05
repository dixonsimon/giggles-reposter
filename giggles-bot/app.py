from contextlib import asynccontextmanager
import webbrowser
from typing import Dict, Any

from fastapi import FastAPI, HTTPException, Body
from fastapi.responses import HTMLResponse, FileResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.trustedhost import TrustedHostMiddleware
import uvicorn

from config import load_config, update_config, DEFAULT_CONFIG, MEDIA_DIR, BASE_DIR
from database import load_posts, delete_post, clear_posts_queue, get_daily_quota_summary
from giggles_client import GigglesClient
from logger import log, get_logs
from reposter_bot import (
    check_sources_now, download_post_video, repost_to_giggles, quick_repost_url,
    start_manual_upload, get_manual_upload_status
)
from scheduler import start_scheduler, stop_scheduler

@asynccontextmanager
async def lifespan(app: FastAPI):
    log("Giggles Reposter Bot service started.", "INFO")
    start_scheduler()
    yield
    stop_scheduler()
    log("Giggles Reposter Bot service stopped.", "INFO")


app = FastAPI(title="Giggles Reposter Bot", lifespan=lifespan)

# The dashboard is served from this same origin, so no CORS is needed. (The old
# allow_origins=["*"] let any website you visited read /api/settings, including your
# Instagram session cookie, and trigger reposts.) Only accept local Host headers to
# block DNS-rebinding attacks as well.
app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost", "[::1]"])

# Ensure directories exist
MEDIA_DIR.mkdir(parents=True, exist_ok=True)
app.mount("/media", StaticFiles(directory=str(MEDIA_DIR)), name="media")

client = GigglesClient()


@app.get("/", response_class=HTMLResponse)
async def serve_dashboard():
    index_path = BASE_DIR / "templates" / "index.html"
    return FileResponse(index_path)


@app.get("/auth/callback", response_class=HTMLResponse)
async def serve_callback():
    cb_path = BASE_DIR / "templates" / "callback.html"
    return FileResponse(cb_path)


@app.get("/api/config")
def get_client_config():
    conf = load_config()
    return {
        "supabase_url": conf.get("supabase_url"),
        "supabase_anon_key": conf.get("supabase_anon_key"),
        "port": conf.get("port", 8462)
    }


@app.get("/api/auth/status")
def auth_status():
    return client.get_user_info()


@app.post("/api/auth/pkce")
def auth_pkce(body: Dict[str, Any] = Body(...)):
    auth_code = body.get("auth_code")
    code_verifier = body.get("code_verifier")
    if not auth_code:
        raise HTTPException(status_code=400, detail="Missing auth_code")
    try:
        session = client.exchange_pkce(auth_code, code_verifier or "")
        return {"ok": True, "user": session.get("user")}
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/api/auth/signout")
def auth_signout():
    client.clear_session()
    return {"ok": True}


@app.get("/api/posts")
def get_posts():
    return load_posts()


@app.get("/api/daily-quota")
def get_daily_quota():
    return get_daily_quota_summary()


@app.post("/api/posts/check")
def trigger_check():
    return check_sources_now()


@app.post("/api/posts/download/{post_id}")
def download_post(post_id: str):
    vpath = download_post_video(post_id)
    if vpath:
        return {"success": True, "video_file": vpath.name}
    return {"success": False, "error": "Download failed"}


@app.post("/api/posts/repost/{post_id}")
def repost_post(post_id: str, body: Dict[str, Any] = Body(...)):
    custom_caption = body.get("custom_caption")
    return repost_to_giggles(post_id, custom_caption, allow_duplicate=bool(body.get("allow_duplicate")))


@app.post("/api/posts/quick-repost")
def quick_repost(body: Dict[str, Any] = Body(...)):
    url = body.get("url")
    custom_caption = body.get("custom_caption")
    if not url:
        raise HTTPException(status_code=400, detail="Missing URL")
    return quick_repost_url(url, custom_caption, allow_duplicate=bool(body.get("allow_duplicate")))


@app.post("/api/posts/manual-upload")
def trigger_manual_upload(body: Dict[str, Any] = Body(...)):
    source = body.get("source")
    try:
        count = int(body.get("count", 1))
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="Count must be a number")
    custom_caption = body.get("custom_caption")
    if not source:
        raise HTTPException(status_code=400, detail="Missing source")
    if count < 1 or count > 50:
        raise HTTPException(status_code=400, detail="Count must be between 1 and 50")
    res = start_manual_upload(source_url=source, count=count, custom_caption=custom_caption)
    return res


@app.get("/api/posts/manual-upload/status")
def get_manual_upload_progress():
    return get_manual_upload_status()


@app.delete("/api/posts/{post_id}")
def remove_post(post_id: str, delete_files: bool = True):
    res = delete_post(post_id, delete_files=delete_files)
    return res


@app.post("/api/posts/clear")
def clear_posts(body: Dict[str, Any] = Body(default={})):
    scope = body.get("scope", "all")
    delete_files = body.get("delete_files", True)
    reset_quota = body.get("reset_quota", False)
    res = clear_posts_queue(scope=scope, delete_files=delete_files, reset_quota=reset_quota)
    return res


@app.get("/api/settings")
def get_settings():
    return load_config()


@app.post("/api/settings")
def update_settings(body: Dict[str, Any] = Body(...)):
    # Merge into the stored config (unknown keys are ignored) instead of replacing it
    # wholesale, and coerce numbers so a bad value can't crash the scheduler.
    changes = {k: v for k, v in body.items() if k in DEFAULT_CONFIG or k == "cycle_total_limit"}
    numeric = {
        "quota_cycle_hours": (float, 0.5, 168),
        "daily_total_limit": (int, 1, 1000),
        "post_delay_seconds": (int, 0, 86400),
        "check_interval_minutes": (int, 1, 1440),
        "max_age_hours": (int, 1, 24 * 90),
        "port": (int, 1, 65535),
    }
    for key, (typ, lo, hi) in numeric.items():
        if key in changes:
            try:
                changes[key] = min(hi, max(lo, typ(changes[key])))
            except (TypeError, ValueError):
                raise HTTPException(status_code=400, detail=f"Invalid value for {key}")
    if "sources" in changes and not isinstance(changes["sources"], list):
        raise HTTPException(status_code=400, detail="sources must be a list")
    if "daily_source_quotas" in changes:
        quotas = changes["daily_source_quotas"]
        if not isinstance(quotas, dict):
            raise HTTPException(status_code=400, detail="daily_source_quotas must be an object")
        try:
            changes["daily_source_quotas"] = {k: max(0, int(v)) for k, v in quotas.items()}
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail="Quotas must be numbers")
    update_config(changes)
    return {"ok": True}


@app.get("/api/logs")
def read_logs():
    return get_logs()


@app.get("/api/giggles/feed")
def get_feed():
    try:
        return client.get_feed()
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.get("/api/giggles/me")
def get_me():
    try:
        return client.get_me()
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


def free_port_if_occupied(port: int):
    """Stops a previous instance still holding the dashboard port (Windows only)."""
    import socket, subprocess, os
    if os.name != "nt":
        return
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.settimeout(0.4)
            if s.connect_ex(("127.0.0.1", port)) != 0:
                return
        current_pid = os.getpid()
        out = subprocess.check_output(["netstat", "-ano", "-p", "TCP"]).decode(errors="ignore")
        for line in out.splitlines():
            parts = line.split()
            # Proto  Local Address  Foreign Address  State  PID
            if len(parts) >= 5 and parts[3] == "LISTENING" and parts[1].endswith(f":{port}"):
                pid = parts[-1]
                if pid.isdigit() and int(pid) not in (0, current_pid):
                    subprocess.run(["taskkill", "/F", "/PID", pid], capture_output=True)
    except Exception:
        pass


def main():
    conf = load_config()
    host = conf.get("host", "127.0.0.1")
    port = int(conf.get("port", 8462))
    free_port_if_occupied(port)
    url = f"http://{host}:{port}/"
    print(f"\n==========================================")
    print(f"  Giggles Reposter Bot Dashboard Running")
    print(f"  Open in browser: {url}")
    print(f"==========================================\n")
    # Automatically open the browser
    webbrowser.open(url)
    uvicorn.run(app, host=host, port=port, log_level="warning")


if __name__ == "__main__":
    main()
