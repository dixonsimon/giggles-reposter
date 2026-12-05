import copy
import json
import os
import re
import threading
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
MEDIA_DIR = BASE_DIR / "media"
CONFIG_FILE = DATA_DIR / "config.json"
SESSION_FILE = DATA_DIR / "session.json"
DATABASE_FILE = DATA_DIR / "posts_db.json"
COOKIE_FILE = DATA_DIR / "instagram_cookies.txt"
DAILY_CAPS_FILE = DATA_DIR / "daily_caps.json"
YT_DLP_PATH = BASE_DIR / "yt-dlp.exe"

DEFAULT_CONFIG = {
    "sources": [],
    "daily_source_quotas": {},
    "quota_cycle_hours": 6,
    "daily_total_limit": 10,
    "post_delay_seconds": 180,
    "auto_check": True,
    "auto_repost": False,
    "check_interval_minutes": 15,
    "max_age_hours": 24,
    "caption_template": "{caption}",
    "cookie_browser": "",
    "instagram_session_id": "",
    "giggles_api_base_url": "https://api.usegiggles.com",
    "supabase_url": "https://dwxhmelcardeplqxxdsc.supabase.co",
    "supabase_anon_key": "sb_publishable_Ixg-Igch0tK5ZG_b7vfPlw_VD1SCzYD",
    "port": 8462,
    "host": "127.0.0.1"
}


_config_lock = threading.RLock()

PROD_API_URL = "https://api.usegiggles.com"


def normalize_source(src) -> str:
    """Reduce an Instagram source (URL, @handle or plain name) to a lowercase username key.

    Used for exact source matching so that e.g. "@example" and
    "https://www.instagram.com/example/reels/" compare equal, while "example" and
    "example2" do not (the old substring matching mixed those up).
    """
    s = str(src or "").strip().lower()
    m = re.search(r"instagram\.com/([^/?#]+)", s)
    if m:
        s = m.group(1)
    return s.strip("/").lstrip("@").strip()


def _migrate(config: dict) -> dict:
    # Automatically migrate deprecated Railway backend URL to production domain
    if "railway.app" in str(config.get("giggles_api_base_url", "")):
        config["giggles_api_base_url"] = PROD_API_URL
    return config


def load_config() -> dict:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    MEDIA_DIR.mkdir(parents=True, exist_ok=True)
    with _config_lock:
        if not CONFIG_FILE.exists():
            save_config(copy.deepcopy(DEFAULT_CONFIG))
            return copy.deepcopy(DEFAULT_CONFIG)
        try:
            with open(CONFIG_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception:
            return copy.deepcopy(DEFAULT_CONFIG)
    # Ensure any new default keys are present (deep copy so callers can't mutate the defaults)
    merged = copy.deepcopy(DEFAULT_CONFIG)
    if isinstance(data, dict):
        merged.update(data)
    return _migrate(merged)


def save_config(config: dict) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    config = _migrate(dict(config))
    with _config_lock:
        # Write atomically so a crash mid-write can't leave a truncated config behind
        tmp = CONFIG_FILE.with_suffix(".json.tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(config, f, indent=2, ensure_ascii=False)
        os.replace(tmp, CONFIG_FILE)


def update_config(changes: dict) -> dict:
    """Merge `changes` into the stored config and save it. Returns the new config."""
    with _config_lock:
        config = load_config()
        config.update(changes)
        save_config(config)
        return config
