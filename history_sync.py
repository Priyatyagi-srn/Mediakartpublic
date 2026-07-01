"""
Mediakart Browser History Sync
- Detects Chrome, Edge, Brave, Chromium, Firefox on the machine
- Copies and uploads the History / places.sqlite file once per 24 hours
- File is named: History_<Username>_<Browser>_<YYYY-MM-DD>
- Runs as a daemon thread inside the main agent
"""

import os, sys, shutil, time, logging, requests, threading, tempfile, getpass
from datetime import datetime, timezone

log = logging.getLogger("MediakartAgent")

# Username used in filenames — sanitised to be filesystem-safe
_USERNAME = getpass.getuser().replace(" ", "_")

# Browser History file paths (use real username)
def _browser_paths():
    home = os.path.expanduser("~")
    if sys.platform == "darwin":
        return {
            "Chrome":   os.path.join(home, "Library", "Application Support", "Google", "Chrome", "Default", "History"),
            "Edge":     os.path.join(home, "Library", "Application Support", "Microsoft Edge", "Default", "History"),
            "Brave":    os.path.join(home, "Library", "Application Support", "BraveSoftware", "Brave-Browser", "Default", "History"),
            "Chromium": os.path.join(home, "Library", "Application Support", "Chromium", "Default", "History"),
        }
    else:  # Windows
        user = os.environ.get("USERPROFILE") or home
        return {
            "Chrome":   os.path.join(user, "AppData", "Local", "Google", "Chrome", "User Data", "Default", "History"),
            "Edge":     os.path.join(user, "AppData", "Local", "Microsoft", "Edge", "User Data", "Default", "History"),
            "Brave":    os.path.join(user, "AppData", "Local", "BraveSoftware", "Brave-Browser", "User Data", "Default", "History"),
            "Chromium": os.path.join(user, "AppData", "Local", "Chromium", "User Data", "Default", "History"),
        }

def _firefox_path():
    """Find Firefox places.sqlite — profile folder has a random suffix."""
    home = os.path.expanduser("~")
    if sys.platform == "darwin":
        profiles_dir = os.path.join(home, "Library", "Application Support", "Firefox", "Profiles")
    else:
        user = os.environ.get("USERPROFILE") or home
        profiles_dir = os.path.join(user, "AppData", "Roaming", "Mozilla", "Firefox", "Profiles")
    if not os.path.isdir(profiles_dir):
        return None
    for entry in os.listdir(profiles_dir):
        candidate = os.path.join(profiles_dir, entry, "places.sqlite")
        if os.path.isfile(candidate):
            return candidate
    return None

def _safari_path():
    """Safari history on macOS — only exists on Mac."""
    if sys.platform != "darwin":
        return None
    safari_db = os.path.join(os.path.expanduser("~"), "Library", "Safari", "History.db")
    return safari_db if os.path.isfile(safari_db) else None


def _copy_locked_file(src):
    """
    SQLite History files are locked while the browser is open.
    Copy via temp file to get a consistent snapshot without disturbing the browser.
    Returns path to the temp copy, or None on failure.
    """
    try:
        tmp = tempfile.NamedTemporaryFile(delete=False, suffix=".db")
        tmp.close()
        shutil.copy2(src, tmp.name)
        return tmp.name
    except PermissionError:
        # Browser has an exclusive lock — try the WAL / journal trick
        try:
            with open(src, "rb") as f:
                data = f.read()
            with open(tmp.name, "wb") as f:
                f.write(data)
            return tmp.name
        except Exception as e:
            log.debug(f"History copy failed for {src}: {e}")
            return None
    except Exception as e:
        log.debug(f"History copy error {src}: {e}")
        return None


def _upload(backend_url, token, browser, file_path, sync_date):
    """Upload a single history file to the backend."""
    try:
        file_size = os.path.getsize(file_path)
        file_name = f"History_{_USERNAME}_{browser}_{sync_date}"
        with open(file_path, "rb") as f:
            r = requests.post(
                f"{backend_url}/api/browser-history/upload",
                headers={"Authorization": f"Bearer {token}"},
                data={
                    "browser": browser,
                    "sync_date": sync_date,
                    "username": _USERNAME,
                    "file_size": file_size,
                },
                files={"file": (file_name, f, "application/octet-stream")},
                timeout=60,
            )
        if r.status_code == 200:
            log.info(f"📂 History synced: {browser} ({file_size // 1024} KB)")
            return True
        else:
            log.warning(f"History upload {browser}: HTTP {r.status_code} — {r.text[:120]}")
            return False
    except Exception as e:
        log.debug(f"History upload error {browser}: {e}")
        return False


def run_sync(backend_url, token):
    """Detect installed browsers, copy and upload history files."""
    sync_date = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    uploaded = []

    # Chromium-based browsers
    for browser, path in _browser_paths().items():
        if not os.path.isfile(path):
            continue
        tmp = _copy_locked_file(path)
        if tmp:
            try:
                if _upload(backend_url, token, browser, tmp, sync_date):
                    uploaded.append(browser)
            finally:
                try:
                    os.unlink(tmp)
                except Exception:
                    pass

    # Firefox
    ff_path = _firefox_path()
    if ff_path:
        tmp = _copy_locked_file(ff_path)
        if tmp:
            try:
                if _upload(backend_url, token, "Firefox", tmp, sync_date):
                    uploaded.append("Firefox")
            finally:
                try:
                    os.unlink(tmp)
                except Exception:
                    pass

    # Safari (macOS only)
    sf_path = _safari_path()
    if sf_path:
        tmp = _copy_locked_file(sf_path)
        if tmp:
            try:
                if _upload(backend_url, token, "Safari", tmp, sync_date):
                    uploaded.append("Safari")
            finally:
                try:
                    os.unlink(tmp)
                except Exception:
                    pass

    if uploaded:
        log.info(f"✅ Browser history sync complete: {', '.join(uploaded)}")
    else:
        log.info("ℹ️  Browser history sync: no browsers found or all uploads failed")


def start_history_sync(backend_url, token):
    """Start the 24-hour history sync loop in a daemon thread."""

    def _loop():
        # Run once immediately on startup
        try:
            run_sync(backend_url, token)
        except Exception as e:
            log.debug(f"History sync startup: {e}")

        # Then repeat every 24 hours
        while True:
            time.sleep(86400)
            try:
                run_sync(backend_url, token)
            except Exception as e:
                log.debug(f"History sync loop: {e}")

    t = threading.Thread(target=_loop, daemon=True, name="HistorySync")
    t.start()
    log.info("📂 Browser history sync started (24h interval)")
