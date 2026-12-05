import json
import os
import re
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from typing import List, Dict, Optional, Tuple

from config import YT_DLP_PATH, MEDIA_DIR, COOKIE_FILE, load_config
from logger import log


_BROWSER_CACHE: Dict[str, Optional[str]] = {}


def _headless_works(path: str) -> bool:
    """Some installs (seen with Edge) exit silently in headless mode and dump nothing."""
    tmp = tempfile.mkdtemp(prefix="giggles_probe_")
    try:
        proc = subprocess.run(
            [path, "--headless=new", "--disable-gpu", f"--user-data-dir={tmp}", "--dump-dom", "data:text/html,<p>ok</p>"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30
        )
        return b"ok" in proc.stdout
    except Exception:
        return False
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def find_system_browser() -> Optional[str]:
    """Finds an installed Chrome or Edge whose headless mode actually works (result is cached)."""
    if "path" in _BROWSER_CACHE:
        return _BROWSER_CACHE["path"]
    candidates = [
        os.environ.get("GIGGLES_BROWSER"),
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
        os.path.expandvars(r"%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe"),
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
        shutil.which("chrome"),
        shutil.which("google-chrome"),
        shutil.which("chromium"),
        shutil.which("msedge"),
    ]
    found = None
    for c in candidates:
        if c and os.path.exists(c) and _headless_works(c):
            found = c
            break
    if not found:
        log("No working Chrome/Edge found for headless profile scanning.", "WARN")
    _BROWSER_CACHE["path"] = found
    return found


# Why the most recent fetch_reels_from_source call came back empty, keyed by source URL.
# Lets callers tell "no new reels" apart from "Instagram blocked the scan".
LAST_FETCH_BLOCKED: Dict[str, str] = {}


def fetch_was_blocked(source_url: str) -> Optional[str]:
    return LAST_FETCH_BLOCKED.get(source_url.strip())


PINNED_SHORTCODES_BLACKLIST: set = set()  # add reel shortcodes here to always skip them


def _ds_user_id(session_id: str) -> str:
    if "%3A" in session_id:
        return session_id.split("%3A")[0]
    if ":" in session_id:
        return session_id.split(":")[0]
    return ""


def _entry_to_item(entry: Dict, source: str, fallback_path: str = "reel") -> Optional[Dict]:
    """Converts a yt-dlp info dict into the item shape the bot stores."""
    if not entry or not isinstance(entry, dict):
        return None
    item_id = str(entry.get("id") or entry.get("display_id") or "")
    if not item_id:
        return None
    title = entry.get("title") or ""
    return {
        "id": item_id,
        "url": entry.get("webpage_url") or entry.get("url") or f"https://www.instagram.com/{fallback_path}/{item_id}/",
        "title": title,
        "caption": entry.get("description") or title,
        "thumbnail": entry.get("thumbnail") or "",
        "timestamp": entry.get("timestamp") or 0,
        "uploader": entry.get("uploader") or entry.get("channel") or "",
        "source": source
    }


def _parse_json_lines(text: str, source: str) -> List[Dict]:
    results = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            item = _entry_to_item(json.loads(line), source)
        except Exception:
            continue
        if item:
            results.append(item)
    return results


def _filter_pinned(results: List[Dict], source: str) -> List[Dict]:
    filtered = []
    for item in results:
        item_id = item["id"]
        ts = item.get("timestamp") or 0
        if item_id in PINNED_SHORTCODES_BLACKLIST:
            log(f"Filtering out known pinned reel {item_id} from {source}", "INFO")
            continue
        if ts and (time.time() - ts > 90 * 86400):
            # Reels older than ~3 months are almost always pinned posts, not new uploads.
            log(f"Filtering out old (likely pinned) reel {item_id} from {source}", "INFO")
            continue
        filtered.append(item)
    return filtered


def extract_pinned_from_dom(dom_text: str) -> set:
    """Extracts shortcodes of reels/posts marked as pinned in the Instagram DOM."""
    pinned = set()
    # Check for Pinned post icon aria-labels or title tags
    for m in re.finditer(r'Pinned\s*(?:post\s*icon)?', dom_text, re.IGNORECASE):
        idx = m.start()
        win = dom_text[max(0, idx - 400):min(len(dom_text), idx + 400)]
        for c in re.findall(r'/(?:reel|p)/([A-Za-z0-9_-]{11})', win):
            pinned.add(c)
    # Check for clips_tab_pinned_user_ids with user id
    for m in re.finditer(r'"clips_tab_pinned_user_ids":\s*\[\s*"[^"]+"', dom_text):
        idx = m.start()
        win = dom_text[max(0, idx - 300):min(len(dom_text), idx + 300)]
        for c in re.findall(r'"code":"([A-Za-z0-9_-]{10,12})"', win):
            if c != "en_GB":
                pinned.add(c)
    return pinned


class _CDPSession:
    """Minimal Chrome DevTools Protocol client over a WebSocket, standard library only."""

    def __init__(self, ws_url: str, timeout: float = 30):
        import base64, socket, urllib.parse
        u = urllib.parse.urlparse(ws_url)
        self.sock = socket.create_connection((u.hostname, u.port), timeout=timeout)
        key = base64.b64encode(os.urandom(16)).decode()
        req = (f"GET {u.path} HTTP/1.1\r\nHost: {u.hostname}:{u.port}\r\nUpgrade: websocket\r\n"
               f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n")
        self.sock.sendall(req.encode())
        resp = b""
        while b"\r\n\r\n" not in resp:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise ConnectionError("DevTools handshake failed")
            resp += chunk
        if b" 101 " not in resp.split(b"\r\n", 1)[0]:
            raise ConnectionError("DevTools handshake rejected")
        self._buf = resp.split(b"\r\n\r\n", 1)[1]
        self._next_id = 0

    def _recv_exact(self, n: int) -> bytes:
        while len(self._buf) < n:
            chunk = self.sock.recv(65536)
            if not chunk:
                raise ConnectionError("DevTools connection closed")
            self._buf += chunk
        data, self._buf = self._buf[:n], self._buf[n:]
        return data

    def _send_frame(self, payload: bytes) -> None:
        import struct
        header = bytearray([0x81])  # FIN + text frame
        n = len(payload)
        if n < 126:
            header.append(0x80 | n)
        elif n < 65536:
            header += bytes([0x80 | 126]) + struct.pack(">H", n)
        else:
            header += bytes([0x80 | 127]) + struct.pack(">Q", n)
        mask = os.urandom(4)
        self.sock.sendall(bytes(header) + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(payload)))

    def _recv_message(self) -> str:
        import struct
        parts = []
        while True:
            b1, b2 = self._recv_exact(2)
            n = b2 & 0x7F
            if n == 126:
                n = struct.unpack(">H", self._recv_exact(2))[0]
            elif n == 127:
                n = struct.unpack(">Q", self._recv_exact(8))[0]
            data = self._recv_exact(n)
            opcode = b1 & 0x0F
            if opcode == 0x8:
                raise ConnectionError("DevTools connection closed")
            if opcode in (0x9, 0xA):  # ping/pong: ignore
                continue
            parts.append(data)
            if b1 & 0x80:
                return b"".join(parts).decode("utf-8", errors="ignore")

    def call(self, method: str, params: Optional[Dict] = None) -> Dict:
        self._next_id += 1
        msg_id = self._next_id
        self._send_frame(json.dumps({"id": msg_id, "method": method, "params": params or {}}).encode())
        while True:
            msg = json.loads(self._recv_message())
            if msg.get("id") == msg_id:
                if "error" in msg:
                    raise RuntimeError(f"{method}: {msg['error'].get('message')}")
                return msg.get("result", {})

    def close(self) -> None:
        try:
            self.sock.close()
        except Exception:
            pass


def render_page_html(url: str, cookies: Optional[List[Dict]] = None, wait_seconds: float = 10) -> str:
    """Loads `url` in headless Chrome/Edge (optionally with cookies set first) and returns the rendered HTML."""
    import urllib.request
    browser = find_system_browser()
    if not browser:
        return ""
    temp_dir = tempfile.mkdtemp(prefix="giggles_user_")
    proc = subprocess.Popen(
        [browser, "--headless=new", "--disable-gpu", "--no-first-run", "--no-default-browser-check",
         "--remote-debugging-port=0", "--remote-allow-origins=*", f"--user-data-dir={temp_dir}", "about:blank"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
    )
    cdp = None
    try:
        # Chrome writes the port it picked to DevToolsActivePort
        port_file = Path(temp_dir) / "DevToolsActivePort"
        deadline = time.time() + 20
        while time.time() < deadline and not (port_file.exists() and port_file.read_text().strip()):
            time.sleep(0.2)
        port = int(port_file.read_text().split()[0])
        targets = []
        while time.time() < deadline and not targets:
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/json/list", timeout=5) as r:
                    targets = [t for t in json.loads(r.read()) if t.get("type") == "page"]
            except Exception:
                time.sleep(0.3)
        cdp = _CDPSession(targets[0]["webSocketDebuggerUrl"])
        for c in cookies or []:
            cdp.call("Network.setCookie", c)
        cdp.call("Page.enable")
        cdp.call("Page.navigate", {"url": url})
        time.sleep(wait_seconds)  # let the React app fetch and render the grid
        res = cdp.call("Runtime.evaluate", {"expression": "document.documentElement.outerHTML", "returnByValue": True})
        return res.get("result", {}).get("value", "") or ""
    except Exception as e:
        log(f"Headless render failed for {url}: {e}", "DEBUG")
        return ""
    finally:
        if cdp:
            cdp.close()
        proc.kill()
        try:
            proc.wait(timeout=10)
        except Exception:
            pass
        shutil.rmtree(temp_dir, ignore_errors=True)


def fetch_reel_urls_via_browser(profile_url: str, max_items: int = 15) -> List[str]:
    """
    Renders the Instagram profile's reels page in headless Chrome/Edge and extracts recent reel URLs.
    The Instagram session cookie is set through the DevTools protocol so the page loads as signed in.
    """
    session_id = load_config().get("instagram_session_id", "").strip()
    cookies = []
    if session_id:
        base = {"domain": ".instagram.com", "path": "/", "secure": True}
        cookies.append({**base, "name": "sessionid", "value": session_id, "httpOnly": True})
        uid = _ds_user_id(session_id)
        if uid:
            cookies.append({**base, "name": "ds_user_id", "value": uid})

    clean_url = profile_url.rstrip("/") + "/"
    reels_url = clean_url if clean_url.endswith("/reels/") else (clean_url + "reels/")

    codes: List[str] = []
    seen = set()

    def _render_and_collect(label: str) -> None:
        out = render_page_html(reels_url, cookies)
        urls = re.findall(r'/(?:reel|p)/([A-Za-z0-9_-]{11})', out)
        shortcodes = [c for c in re.findall(r'"code":"([A-Za-z0-9_-]{10,12})"', out) if c != "en_GB"]
        dom_pinned = extract_pinned_from_dom(out)
        for c in (urls + shortcodes):
            if c in PINNED_SHORTCODES_BLACKLIST or c in dom_pinned:
                log(f"Ignoring pinned shortcode {c} {label}for {reels_url}", "DEBUG")
                continue
            if c not in seen:
                seen.add(c)
                codes.append(c)

    try:
        _render_and_collect("")
        # If 0 codes found, retry once after a short backoff (Instagram burst rate-limiting)
        if not codes:
            time.sleep(4)
            _render_and_collect("retry ")
        return [f"https://www.instagram.com/reel/{c}/" for c in codes[:max_items]]
    except Exception as e:
        log(f"Browser profile extraction error for {profile_url}: {e}", "DEBUG")
        return []


def get_ytdlp_command(extra_args: List[str], use_cookies: bool = True) -> List[str]:
    exe = str(YT_DLP_PATH) if YT_DLP_PATH.exists() else (shutil.which("yt-dlp") or str(YT_DLP_PATH))
    cmd = [exe]
    config = load_config()

    if use_cookies:
        session_id = config.get("instagram_session_id", "").strip()
        if session_id:
            try:
                COOKIE_FILE.parent.mkdir(parents=True, exist_ok=True)
                ds_user_id = _ds_user_id(session_id)
                lines = [
                    "# Netscape HTTP Cookie File",
                    f".instagram.com\tTRUE\t/\tTRUE\t2147483647\tsessionid\t{session_id}"
                ]
                if ds_user_id:
                    lines.append(f".instagram.com\tTRUE\t/\tTRUE\t2147483647\tds_user_id\t{ds_user_id}")
                COOKIE_FILE.write_text("\n".join(lines) + "\n", encoding="utf-8")
            except Exception as e:
                log(f"Failed to write cookie file: {e}", "WARN")

        if COOKIE_FILE.exists() and COOKIE_FILE.stat().st_size > 10:
            cmd.extend(["--cookies", str(COOKIE_FILE)])
        else:
            cookie_browser = config.get("cookie_browser", "").strip().lower()
            if cookie_browser and cookie_browser in ["chrome", "edge", "firefox", "brave", "opera", "safari"]:
                cmd.extend(["--cookies-from-browser", cookie_browser])

    cmd.extend(extra_args)
    return cmd


def fetch_reels_from_source(source_url: str, max_items: int = 15) -> List[Dict]:
    """
    Fetches the latest reels/posts from an Instagram account or URL.
    Returns metadata list without downloading full videos yet.
    """
    MEDIA_DIR.mkdir(parents=True, exist_ok=True)
    clean_url = source_url.strip()
    if not clean_url:
        return []

    # If it's just a username like @example or example, format as URL
    if not clean_url.startswith("http"):
        username = clean_url.lstrip("@").strip()
        clean_url = f"https://www.instagram.com/{username}/"

    log(f"Fetching posts from {clean_url} (limit: {max_items})...", "INFO")
    LAST_FETCH_BLOCKED.pop(clean_url, None)

    # If it's a profile URL, use headless browser extraction for recent reels
    is_profile = "/reel/" not in clean_url and "/p/" not in clean_url
    if is_profile:
        reel_urls = fetch_reel_urls_via_browser(clean_url, max_items=max_items)
        if reel_urls:
            log(f"Discovered {len(reel_urls)} recent reels from {clean_url}, retrieving metadata...", "INFO")
            args = ["--no-warnings", "--ignore-errors", "--dump-json", "--no-download"] + reel_urls
            # Try without cookies first (most reliable for public reel JSON metadata)
            cmd = get_ytdlp_command(args, use_cookies=False)
            try:
                proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=90)
                results = _parse_json_lines(proc.stdout.decode("utf-8", errors="ignore"), clean_url)

                # If no results retrieved, fallback to trying with cookies
                if not results:
                    cmd_cookies = get_ytdlp_command(args, use_cookies=True)
                    proc = subprocess.run(cmd_cookies, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=90)
                    results = _parse_json_lines(proc.stdout.decode("utf-8", errors="ignore"), clean_url)

                filtered_results = _filter_pinned(results, clean_url)
                log(f"Successfully retrieved metadata for {len(filtered_results)} reels from {clean_url}", "SUCCESS")
                return filtered_results
            except Exception as e:
                log(f"Failed to retrieve metadata for reels from {clean_url}: {e}", "WARN")

    # Fallback to direct yt-dlp profile/post extraction
    args = [
        "--no-warnings",
        "--dump-single-json",
        "--playlist-end", str(max_items),
        "--no-download",
        clean_url
    ]

    cmd = get_ytdlp_command(args)
    try:
        proc = subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=120
        )
        stdout_str = proc.stdout.decode("utf-8", errors="ignore")
        stderr_str = proc.stderr.decode("utf-8", errors="ignore")
        if proc.returncode != 0:
            err = stderr_str.strip() or stdout_str.strip()
            if "login" in err.lower() or "redirect" in err.lower() or "unable to extract" in err.lower():
                log(f"Instagram profile scraping limited for {clean_url}.", "WARN")
                LAST_FETCH_BLOCKED[clean_url] = "login"
            else:
                log(f"yt-dlp notice for {clean_url}: {err[:150]}", "WARN")
                LAST_FETCH_BLOCKED[clean_url] = "error"
            return []

        if not stdout_str.strip():
            return []

        try:
            data = json.loads(stdout_str)
        except Exception:
            return []

        if not data or not isinstance(data, dict):
            return []

        entries = data.get("entries") or [data]
        results = [it for it in (_entry_to_item(e, clean_url, "p") for e in entries) if it]
        filtered_results = _filter_pinned(results, clean_url)

        log(f"Found {len(filtered_results)} posts from {clean_url}", "INFO")
        return filtered_results

    except subprocess.TimeoutExpired:
        log(f"Timeout fetching from {clean_url}", "ERROR")
        return []
    except Exception as e:
        log(f"Failed to fetch from {clean_url}: {e}", "ERROR")
        return []


def download_reel(url: str, post_id: str) -> Tuple[Optional[Path], Optional[Path]]:
    """
    Downloads the video file and thumbnail for a given reel URL.
    Returns (video_path, thumbnail_path).
    Tries direct download without cookies first (which reliably works for public reels without Instagram's account-API JSON decode issues),
    and falls back to downloading with cookies if direct download fails.
    """
    MEDIA_DIR.mkdir(parents=True, exist_ok=True)
    video_out_tmpl = str(MEDIA_DIR / f"{post_id}.%(ext)s")

    log(f"Downloading reel {post_id} from {url}...", "INFO")
    args = [
        "--no-warnings",
        "--no-playlist",
        "--write-thumbnail",
        "--write-info-json",
        "-o", video_out_tmpl,
        url
    ]

    def _find_downloaded_files():
        v_path = None
        t_path = None
        for file in MEDIA_DIR.iterdir():
            if file.name.startswith(f"{post_id}."):
                ext = file.suffix.lower()
                if ext in [".mp4", ".webm", ".mkv", ".mov"]:
                    v_path = file
                elif ext in [".jpg", ".jpeg", ".png", ".webp"]:
                    t_path = file
        return v_path, t_path

    try:
        # Attempt 1: Without cookies (public stream extraction)
        cmd1 = get_ytdlp_command(args, use_cookies=False)
        proc1 = subprocess.run(cmd1, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=180)

        if proc1.returncode == 0:
            video_path, thumb_path = _find_downloaded_files()
            if video_path and video_path.exists():
                log(f"Downloaded reel successfully: {video_path.name}", "SUCCESS")
                return video_path, thumb_path

        err1 = proc1.stderr.decode("utf-8", errors="ignore").strip() or proc1.stdout.decode("utf-8", errors="ignore").strip()
        log(f"Direct download attempt unsuccessful for {post_id} ({err1[:80]}), trying with cookies...", "DEBUG")

        # Attempt 2: With cookies
        cmd2 = get_ytdlp_command(args, use_cookies=True)
        proc2 = subprocess.run(cmd2, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=180)

        if proc2.returncode == 0:
            video_path, thumb_path = _find_downloaded_files()
            if video_path and video_path.exists():
                log(f"Downloaded reel successfully with cookies: {video_path.name}", "SUCCESS")
                return video_path, thumb_path

        err2 = proc2.stderr.decode("utf-8", errors="ignore").strip() or proc2.stdout.decode("utf-8", errors="ignore").strip()
        log(f"Download failed for {post_id}: {err2[:200] or err1[:200]}", "ERROR")
        return None, None

    except Exception as e:
        log(f"Error downloading reel {post_id}: {e}", "ERROR")
        return None, None


def inspect_single_url(url: str) -> Optional[Dict]:
    """
    Fetches info for a single Instagram reel URL.
    """
    clean_url = url.strip()
    log(f"Inspecting single URL: {clean_url}", "INFO")
    args = [
        "--no-warnings",
        "--dump-single-json",
        "--no-download",
        clean_url
    ]
    try:
        cmd1 = get_ytdlp_command(args, use_cookies=False)
        proc = subprocess.run(cmd1, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60)
        stdout_str = proc.stdout.decode("utf-8", errors="ignore")
        if proc.returncode != 0 or not stdout_str.strip():
            cmd2 = get_ytdlp_command(args, use_cookies=True)
            proc = subprocess.run(cmd2, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60)
            stdout_str = proc.stdout.decode("utf-8", errors="ignore")

        if proc.returncode != 0 or not stdout_str.strip():
            err = proc.stderr.decode("utf-8", errors="ignore").strip()
            log(f"Failed to inspect URL: {err[:200]}", "ERROR")
            return None

        entry = json.loads(stdout_str)
        if isinstance(entry, dict) and entry.get("_type") == "playlist" and entry.get("entries"):
            # Carousel posts come back as playlists; use the first video entry
            entry = next((e for e in entry["entries"] if e), entry)
        item = _entry_to_item(entry, clean_url)
        if item and not entry.get("webpage_url"):
            item["url"] = clean_url
        return item
    except Exception as e:
        log(f"Error inspecting {clean_url}: {e}", "ERROR")
        return None
