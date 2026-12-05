import datetime
import sys
import threading
from collections import deque
from typing import List, Dict

# Keep recent 200 log messages in memory for UI viewing
_log_buffer = deque(maxlen=200)
_log_lock = threading.Lock()


def log(message: str, level: str = "INFO") -> None:
    now = datetime.datetime.now().strftime("%H:%M:%S")
    entry = {
        "time": now,
        "level": level.upper(),
        "message": str(message)
    }
    with _log_lock:
        _log_buffer.append(entry)
    line = f"[{entry['time']}] [{entry['level']}] {entry['message']}"
    try:
        print(line, flush=True)
    except UnicodeEncodeError:
        # Windows consoles default to cp1252; captions with emoji/CJK used to crash the caller here.
        enc = getattr(sys.stdout, "encoding", None) or "ascii"
        print(line.encode(enc, errors="replace").decode(enc, errors="replace"), flush=True)
    except Exception:
        pass


def get_logs() -> List[Dict]:
    with _log_lock:
        return list(_log_buffer)
