"""
Mediakart Agent Auto-Updater
Checks GitHub repo for new version on startup + every 24 hours.
Can also be triggered immediately via WebSocket 'force_update' event from dashboard.
Repo: https://github.com/Priyatyagi-srn/mediakart-agent
"""
import os, sys, shutil, time, logging, threading
import urllib.request, urllib.error

log = logging.getLogger("MediakartAgent")

GITHUB_RAW      = "https://raw.githubusercontent.com/Priyatyagi-srn/mediakart-agent/main"
FILES_TO_UPDATE = [
    "agent.py", "agent_mac.py", "history_sync.py",
    "auto_updater.py", "activity_tracker.py",
]

# Set by start_updater() — module-level shared state
_agent_dir   = None
_backend_url = None
_token       = None
_lock        = threading.Lock()   # prevents concurrent updates


# ── Version helpers ──────────────────────────────────────────────────────────

def get_current_version():
    """Read version from local version.txt in agent directory."""
    try:
        vf = os.path.join(_agent_dir or _self_dir(), "version.txt")
        if os.path.exists(vf):
            return open(vf, encoding="utf-8").read().strip()
    except Exception:
        pass
    return "1.0.0"


def _self_dir():
    return os.path.dirname(os.path.abspath(__file__))


def _gh_fetch(path):
    """Download text from a GitHub raw URL. Returns content string."""
    url = f"{GITHUB_RAW}/{path}"
    req = urllib.request.Request(url, headers={"User-Agent": "MediakartAgent/1.0"})
    with urllib.request.urlopen(req, timeout=15) as r:
        return r.read()


def _fetch_github_version():
    return _gh_fetch("version.txt").decode().strip()


# ── Core update logic ────────────────────────────────────────────────────────

def check_and_update(force=False):
    """
    Compare local version.txt with GitHub version.txt.
    If newer (or force=True): download FILES_TO_UPDATE, write new version.txt,
    report status to backend, then restart agent process via os.execv().
    Returns False if no update needed or on error.
    """
    if not _lock.acquire(blocking=False):
        log.info("🔄 Update already in progress — skipping")
        return False

    try:
        local_ver = get_current_version()

        try:
            github_ver = _fetch_github_version()
        except Exception as e:
            log.warning(f"⚠️  Cannot reach GitHub for update check: {e}")
            return False

        if not force and github_ver == local_ver:
            log.info(f"✅ Agent up to date (v{local_ver})")
            _report_version(local_ver)
            return False

        action = "Force update" if force else f"New version v{local_ver} → v{github_ver}"
        log.info(f"🔄 {action} — downloading from GitHub...")

        agent_dir = _agent_dir or _self_dir()
        failed    = []

        for fname in FILES_TO_UPDATE:
            try:
                content = _gh_fetch(fname)
                dest = os.path.join(agent_dir, fname)
                tmp  = dest + ".update_tmp"
                with open(tmp, "wb") as f:
                    f.write(content)
                shutil.move(tmp, dest)
                log.info(f"  ✅ {fname}")
            except urllib.error.HTTPError as e:
                if e.code == 404:
                    log.debug(f"  ℹ️  {fname} not on GitHub — skipping")
                else:
                    log.warning(f"  ❌ {fname}: HTTP {e.code}")
                    failed.append(fname)
            except Exception as e:
                log.warning(f"  ❌ {fname}: {e}")
                failed.append(fname)

        if failed:
            log.warning(f"⚠️  Update incomplete — failed files: {failed}")
            _report_update_status(local_ver, "partial_fail",
                                  f"Failed to download: {failed}")
            return False

        # Write new version file
        vf = os.path.join(agent_dir, "version.txt")
        with open(vf, "w", encoding="utf-8") as f:
            f.write(github_ver)

        log.info(f"🎉 Update complete → v{github_ver}. Restarting agent in 3s...")
        _report_update_status(github_ver, "updated",
                               f"Updated from v{local_ver} to v{github_ver}")

        time.sleep(3)
        # Replace current process in-place — picks up updated files immediately
        os.execv(sys.executable, [sys.executable] + sys.argv)

    except Exception as e:
        log.warning(f"⚠️  Auto-update error: {e}")
        return False
    finally:
        try:
            _lock.release()
        except Exception:
            pass


# ── Backend reporting ────────────────────────────────────────────────────────

def _report_version(version):
    """Report current version to backend — stored in devices.agent_version."""
    if not _backend_url or not _token:
        return
    try:
        import requests as _req
        _req.post(
            f"{_backend_url}/api/update/agent/version",
            json={"version": version},
            headers={"Authorization": f"Bearer {_token}"},
            timeout=5
        )
    except Exception:
        pass


def _report_update_status(version, status, message=""):
    """Report update outcome to backend for dashboard display."""
    if not _backend_url or not _token:
        return
    try:
        import requests as _req
        _req.post(
            f"{_backend_url}/api/update/agent/status",
            json={"version": version, "status": status, "message": message},
            headers={"Authorization": f"Bearer {_token}"},
            timeout=5
        )
    except Exception:
        pass


# ── Background 24-hour loop ──────────────────────────────────────────────────

def _update_loop():
    """Daemon thread: waits 5 min after startup, then checks every 24 hours."""
    time.sleep(300)   # 5-minute grace period — let agent fully connect first
    while True:
        try:
            check_and_update()
        except Exception as e:
            log.debug(f"Update loop error: {e}")
        time.sleep(86400)   # 24 hours


# ── Public entry point ───────────────────────────────────────────────────────

def start_updater(agent_dir, backend_url=None, token=None):
    """
    Call once from start_agent().
    Runs an immediate version check, then checks every 24 hours in a daemon thread.
    """
    global _agent_dir, _backend_url, _token
    _agent_dir   = agent_dir
    _backend_url = backend_url
    _token       = token

    # Immediate check on startup
    check_and_update()

    # 24-hour background loop
    t = threading.Thread(target=_update_loop, daemon=True, name="AutoUpdater")
    t.start()
    log.info(f"🔄 Auto-updater active — repo: Priyatyagi-srn/mediakart-agent | current: v{get_current_version()}")
