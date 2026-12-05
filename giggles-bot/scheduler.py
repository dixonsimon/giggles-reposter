import threading
import time
from config import load_config
from reposter_bot import check_sources_now
from logger import log

_scheduler_thread = None
_running = False


def _worker_loop():
    global _running
    log("Background monitor scheduler started.", "INFO")
    # Wait 10 seconds after startup before the first automated check
    time.sleep(10)
    while _running:
        try:
            config = load_config()
            if config.get("auto_check", True):
                log("Running scheduled source check...", "DEBUG")
                check_sources_now()
            
            interval_min = max(1, int(config.get("check_interval_minutes", 15)))
            # Sleep in 1-second chunks so we can stop quickly if needed
            for _ in range(interval_min * 60):
                if not _running:
                    break
                time.sleep(1)
        except Exception as e:
            log(f"Scheduler exception: {e}", "ERROR")
            time.sleep(30)


def start_scheduler():
    global _scheduler_thread, _running
    if _scheduler_thread is not None and _scheduler_thread.is_alive():
        return
    _running = True
    _scheduler_thread = threading.Thread(target=_worker_loop, daemon=True)
    _scheduler_thread.start()


def stop_scheduler():
    global _running
    _running = False
