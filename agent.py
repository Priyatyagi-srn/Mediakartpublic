"""
Mediakart Agent v3.0
Features:
  - Blocks websites per policy (hosts file)
  - 30-minute policy sync with smart comparison
  - Reports hosts file modified timestamp to dashboard
  - Only pushes policy if hosts file timestamp mismatches
  - Session login/logout tracking
  - Activity tracking (2-hour backend sync)
  - Tamper detection (watchdog)
"""
import os, sys, json, time, logging, requests, threading, subprocess, socketio
import auto_updater
import history_sync
from datetime import datetime, timezone

CONFIG_FILE  = r"C:\ProgramData\Mediakart\config.json"
HOSTS_PATH   = r"C:\Windows\System32\drivers\etc\hosts"
LOG_FILE     = r"C:\ProgramData\Mediakart\agent.log"
MARKER_START = "# === MEDIAKART MANAGED BLOCK - DO NOT EDIT ==="
MARKER_END   = "# === END MEDIAKART MANAGED BLOCK ==="

os.makedirs(r"C:\ProgramData\Mediakart", exist_ok=True)

# ── Rotating log: 2 MB per file, keep 3 files → 6 MB max on disk ─────────────
from logging.handlers import RotatingFileHandler as _RFH
_fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s")
_fh  = _RFH(LOG_FILE, maxBytes=2*1024*1024, backupCount=3, encoding="utf-8")
_fh.setFormatter(_fmt)
_ch  = logging.StreamHandler(sys.stdout)
_ch.setFormatter(_fmt)
logging.basicConfig(level=logging.INFO, handlers=[_fh, _ch])
log = logging.getLogger("MediakartAgent")


def load_config():
    if not os.path.exists(CONFIG_FILE):
        log.error("Config not found. Run installer.py first."); sys.exit(1)
    with open(CONFIG_FILE) as f: return json.load(f)


# ── Hosts file helpers ──────────────────────────────────────

def get_hosts_mtime():
    """Return ISO timestamp of hosts file last modification."""
    try:
        mtime = os.path.getmtime(HOSTS_PATH)
        return datetime.fromtimestamp(mtime, tz=timezone.utc).isoformat()
    except: return None

def apply_policy(blocked_urls, allowed_urls=None, temp_allowed=None):
    allowed_urls  = allowed_urls  or []
    temp_allowed  = temp_allowed  or []
    try:
        with open(HOSTS_PATH,"r",encoding="utf-8") as f: content = f.read()
    except Exception as e:
        log.error(f"Cannot read hosts: {e}"); return False

    if MARKER_START in content:
        before = content.split(MARKER_START)[0].rstrip()
        after  = content.split(MARKER_END)[-1].lstrip("\n") if MARKER_END in content else ""
        content = before + "\n" + after

    skip  = set(temp_allowed) | set(allowed_urls)
    lines = ["\n", MARKER_START]
    count = 0
    for d in blocked_urls:
        if d and d not in skip:
            clean = d.replace("https://","").replace("http://","").strip("/").lower()
            lines += [f"127.0.0.1 {clean}", f"127.0.0.1 www.{clean}"]
            count += 1
    lines.append(MARKER_END)
    lines.append("")

    global _restoring
    _restoring = True   # suppress HostsWatcher while we write (prevents feedback loop)
    try:
        with open(HOSTS_PATH,"w",encoding="utf-8") as f:
            f.write(content.rstrip() + "\n".join(lines))
        # Flush DNS so blocked sites take effect immediately
        subprocess.run(["ipconfig","/flushdns"], capture_output=True)
        subprocess.run(["net","stop","dnscache"], capture_output=True)
        subprocess.run(["net","start","dnscache"], capture_output=True)
        log.info(f"✅ Policy applied — {count} domains blocked, DNS flushed")
        return True
    except PermissionError:
        log.error("Permission denied — run as Administrator"); return False
    except Exception as e:
        log.error(f"Hosts write error: {e}"); return False
    finally:
        # Re-enable watchdog after a short pause (let OS finish flushing the file)
        def _clear_restoring():
            time.sleep(2)
            global _restoring
            _restoring = False
        threading.Thread(target=_clear_restoring, daemon=True).start()


# ── State ────────────────────────────────────────────────────
_policy      = {"blocked_urls":[],"allowed_urls":[]}
_temp_allowed= {}
_restoring   = False

def get_policy():    return _policy
def set_policy(p):   global _policy; _policy = p

def active_temp():
    now = datetime.now(timezone.utc)
    return [u for u,exp in _temp_allowed.items() if exp>now]

def reapply():
    p = get_policy()
    apply_policy(p.get("blocked_urls",[]),p.get("allowed_urls",[]),active_temp())


# ── Tamper watcher ───────────────────────────────────────────
try:
    from watchdog.observers import Observer
    from watchdog.events    import FileSystemEventHandler

    class HostsWatcher(FileSystemEventHandler):
        def __init__(self): self._busy=False
        def on_modified(self,event):
            global _restoring
            if "hosts" in event.src_path.lower() and not self._busy and not _restoring:
                self._busy=True; time.sleep(0.5)
                try:
                    log.warning("⚠️  Hosts modified externally — restoring...")
                    reapply()
                finally: self._busy=False

    _use_watchdog = True
except Exception:
    _use_watchdog = False
    log.warning("Watchdog not available — tamper detection disabled")


# ── Main agent ───────────────────────────────────────────────
def start_agent():
    cfg = load_config()
    backend_url = cfg["backend_url"]
    token       = cfg["token"]
    employee_id = cfg["employee_id"]
    ws_url      = backend_url.replace("https://","wss://").replace("http://","ws://")

    # ── Auto-Updater — check GitHub daily for new agent files ──────────
    try:
        agent_dir = cfg.get("agent_dir", os.path.dirname(os.path.abspath(__file__)))
        auto_updater.start_updater(agent_dir, backend_url=backend_url, token=token)
    except Exception as ue:
        log.debug(f"Auto-updater start: {ue}")

    # ── Start browser history sync ───────────────────────────
    try:
        history_sync.start_history_sync(backend_url, token)
    except Exception as e:
        log.warning(f"History sync not started: {e}")

    # ── Start activity tracker ───────────────────────────────
    try:
        from activity_tracker import ActivityTracker
        tracker = ActivityTracker(backend_url,token,cfg.get("tenant_id",""),employee_id)
        tracker.start()
    except Exception as e:
        log.warning(f"Activity tracker not started: {e}")
        tracker = None

    # ── Start hosts file watcher ─────────────────────────────
    observer = None
    if _use_watchdog:
        try:
            observer = Observer()
            observer.schedule(HostsWatcher(),path=os.path.dirname(HOSTS_PATH),recursive=False)
            observer.start()
            log.info("👁️  Tamper detection active")
        except Exception as e:
            log.warning(f"Tamper detection failed: {e}")
            observer = None

    # ── WebSocket ────────────────────────────────────────────
    sio = socketio.Client(reconnection=True,reconnection_attempts=0,
                          reconnection_delay=10,reconnection_delay_max=60,
                          logger=False,engineio_logger=False)

    @sio.event
    def connect():
        log.info(f"🔌 Connected to {backend_url}")
        # Report current agent version to backend
        def _report_ver():
            try:
                ver = auto_updater.get_current_version()
                requests.post(f"{backend_url}/api/update/agent/version",
                    json={"version": ver},
                    headers={"Authorization": f"Bearer {token}"}, timeout=5)
            except Exception as ve:
                log.debug(f"Version report: {ve}")
        threading.Thread(target=_report_ver, daemon=True).start()
        # Fetch fresh policy via HTTP immediately (more reliable than socket callback)
        def _fetch_policy_on_connect():
            time.sleep(1)  # brief pause for auth to settle
            try:
                r = requests.get(f"{backend_url}/api/policies/agent/pending-policy",
                    headers={"Authorization":f"Bearer {token}"}, timeout=10)
                if r.status_code == 200:
                    p = r.json()
                    log.info(f"📋 Policy on connect: {len(p.get('blocked_urls',[]))} domains blocked (source: {p.get('source','?')})")
                    set_policy(p)
                    apply_policy(p.get("blocked_urls",[]), p.get("allowed_urls",[]), active_temp())
                    report_hosts_status(backend_url, token)
            except Exception as ce:
                log.debug(f"Policy fetch on connect: {ce}")
                sio.emit("get_policy",{},callback=on_policy)  # fallback to socket
        threading.Thread(target=_fetch_policy_on_connect, daemon=True).start()
        # Apply current incognito settings on startup (restore state after reboot)
        def _apply_incognito_on_start():
            time.sleep(3)
            try:
                ri = requests.get(f"{backend_url}/api/incognito/agent/pending",
                    headers={"Authorization":f"Bearer {token}"}, timeout=8)
                if ri.status_code == 200:
                    idata = ri.json()
                    if idata.get("pending"):
                        results = apply_incognito_settings(
                            chrome=idata.get("chrome", False),
                            edge=idata.get("edge", False),
                            firefox=idata.get("firefox", False),
                            safari=idata.get("safari", False),
                        )
                        report_incognito_status(backend_url, token, results,
                            idata.get("chrome"), idata.get("edge"), idata.get("firefox"), idata.get("safari"))
                        return
                # No pending — fetch current settings from DB
                rs = requests.get(f"{backend_url}/api/incognito/agent/current",
                    headers={"Authorization":f"Bearer {token}"}, timeout=8)
                if rs.status_code == 200:
                    sd = rs.json()
                    if sd.get("found"):
                        apply_incognito_settings(
                            chrome=sd.get("chrome", False),
                            edge=sd.get("edge", False),
                            firefox=sd.get("firefox", False),
                            safari=sd.get("safari", False),
                        )
            except Exception as ie:
                log.debug(f"Startup incognito: {ie}")
        threading.Thread(target=_apply_incognito_on_start, daemon=True).start()

        # Restore USB control settings on startup
        def _restore_usb():
            time.sleep(5)
            try:
                rp = requests.get("%s/api/usb/agent/pending" % backend_url,
                    headers={"Authorization": "Bearer %s" % token}, timeout=8)
                if rp.status_code == 200 and rp.json().get("pending"):
                    d = rp.json()
                    results = apply_usb_control(disabled=d.get("disabled", False))
                    report_usb_status(backend_url, token, results, d.get("disabled", False))
                    return
                rc = requests.get("%s/api/usb/agent/current" % backend_url,
                    headers={"Authorization": "Bearer %s" % token}, timeout=8)
                if rc.status_code == 200 and rc.json().get("found"):
                    d = rc.json()
                    apply_usb_control(disabled=d.get("disabled", False))
            except Exception as ue:
                log.debug("Startup USB restore: %s" % ue)
        threading.Thread(target=_restore_usb, daemon=True).start()

        # Restore screen lock settings on startup
        def _restore_screenlock():
            time.sleep(4)
            try:
                rp = requests.get("%s/api/screenlock/agent/pending" % backend_url,
                    headers={"Authorization":"Bearer %s" % token}, timeout=8)
                if rp.status_code == 200 and rp.json().get("pending"):
                    d = rp.json()
                    results = apply_screenlock(enabled=d.get("enabled",False),
                        timeout_secs=int(d.get("timeout_secs",180)))
                    report_screenlock_status(backend_url, token, results,
                        d.get("enabled"), d.get("timeout_secs",180))
                    return
                rc = requests.get("%s/api/screenlock/agent/current" % backend_url,
                    headers={"Authorization":"Bearer %s" % token}, timeout=8)
                if rc.status_code == 200 and rc.json().get("found"):
                    d = rc.json()
                    apply_screenlock(enabled=d.get("enabled",False),
                        timeout_secs=int(d.get("timeout_secs",180)))
            except Exception as se:
                log.debug("Startup screen lock restore: %s" % se)
        threading.Thread(target=_restore_screenlock, daemon=True).start()

        # Send boot time so dashboard shows correct first-boot timestamp
        try:
            import datetime, time as _time
            boot_ts = datetime.datetime.now(datetime.timezone.utc).astimezone(
                datetime.timezone(datetime.timedelta(hours=5.5))
            ).isoformat()
            requests.post(f"{backend_url}/api/sessions/login",
                json={"boot_time": boot_ts},
                headers={"Authorization": f"Bearer {token}"}, timeout=8)
        except Exception as _e:
            log.debug(f"Boot time send: {_e}")

    @sio.event
    def disconnect():
        log.warning("🔌 Disconnected — reconnecting...")

    def on_policy(p):
        if not isinstance(p,dict): return
        log.info(f"📋 Policy: {len(p.get('blocked_urls',[]))} blocked")
        set_policy(p)
        apply_policy(p.get("blocked_urls",[]),p.get("allowed_urls",[]),active_temp())
        report_hosts_status(backend_url,token)

    @sio.on("usb_control")
    def on_usb(data):
        """Received from dashboard — apply USB storage registry setting immediately."""
        disabled = data.get("disabled", False)
        log.info("🔌 USB control: disabled=%s" % disabled)
        results = apply_usb_control(disabled=disabled)
        report_usb_status(backend_url, token, results, disabled)

    @sio.on("screenlock_control")
    def on_screenlock(data):
        """Received from dashboard — apply screen lock registry setting immediately."""
        enabled      = data.get("enabled", False)
        timeout_secs = int(data.get("timeout_secs", 180))
        log.info("🔐 Screen lock control: enabled=%s timeout=%ds" % (enabled, timeout_secs))
        results = apply_screenlock(enabled=enabled, timeout_secs=timeout_secs)
        report_screenlock_status(backend_url, token, results, enabled, timeout_secs)

    @sio.on("incognito_control")
    def on_incognito(data):
        """Received from dashboard — apply incognito registry settings immediately."""
        log.info(f"🔒 Incognito control received: chrome={data.get('chrome')} edge={data.get('edge')} firefox={data.get('firefox')}")
        results = apply_incognito_settings(
            chrome=data.get("chrome", False),
            edge=data.get("edge", False),
            firefox=data.get("firefox", False),
            safari=data.get("safari", False),
        )
        report_incognito_status(backend_url, token, results,
            data.get("chrome"), data.get("edge"), data.get("firefox"), data.get("safari"))

    @sio.on("force_update")
    def on_force_update(data):
        """Dashboard admin triggered an update — run immediately in background thread."""
        log.info(f"📡 Force update received from dashboard (requested_by={data.get('requested_by','?')})")
        threading.Thread(target=auto_updater.check_and_update, kwargs={"force": True},
                         daemon=True, name="ForceUpdate").start()

    @sio.on("policy_update")
    def on_update(data):
        log.info("📡 Policy update received")
        if data.get("type")=="temp_access":
            from datetime import datetime,timezone
            _temp_allowed[data["url"]] = datetime.fromisoformat(data["granted_until"].replace("Z","+00:00"))
        else:
            tid = data.get("employee_id")
            if tid and tid!=employee_id: return
            new_pol = {"blocked_urls":data.get("blocked_urls",[]),"allowed_urls":data.get("allowed_urls",[])}
            is_force = data.get("force", False)
            cur_blocked = set(_policy.get("blocked_urls",[]))
            new_blocked = set(new_pol["blocked_urls"])
            if is_force or cur_blocked != new_blocked:
                log.info(f"📋 Policy changed: {len(new_blocked)} domains blocked (force={is_force})")
                set_policy(new_pol)
                reapply()
                report_hosts_status(backend_url,token)
            else:
                log.info("📋 Policy unchanged — no reapply needed")

    # ── Policy sync loop — runs every 30 seconds ──────────────
    def sync_loop():
        """
        Every 30 seconds:
        1. Check /pending-policy endpoint — picks up any push that arrived via
           HTTP fallback (covers offline agent, Redis down, WebSocket drop)
        2. If pending push found → apply immediately
        3. Else check current policy — if changed vs cached → apply
        4. Always verify hosts file integrity — restore if block missing
        """
        while True:
            time.sleep(30)
            try:
                # Check for pending incognito command (HTTP fallback)
                ri = requests.get(f"{backend_url}/api/incognito/agent/pending",
                    headers={"Authorization":f"Bearer {token}"}, timeout=8)
                if ri.status_code == 200:
                    idata = ri.json()
                    if idata.get("pending"):
                        log.info(f"📬 Pending incognito command picked up via HTTP poll")
                        results = apply_incognito_settings(
                            chrome=idata.get("chrome", False),
                            edge=idata.get("edge", False),
                            firefox=idata.get("firefox", False),
                            safari=idata.get("safari", False),
                        )
                        report_incognito_status(backend_url, token, results,
                            idata.get("chrome"), idata.get("edge"), idata.get("firefox"), idata.get("safari"))

                # Check for pending USB control command (HTTP fallback)
                try:
                    rusb = requests.get("%s/api/usb/agent/pending" % backend_url,
                        headers={"Authorization": "Bearer %s" % token}, timeout=8)
                    if rusb.status_code == 200:
                        ud = rusb.json()
                        if ud.get("pending"):
                            log.info("📬 Pending USB control command picked up")
                            results = apply_usb_control(disabled=ud.get("disabled", False))
                            report_usb_status(backend_url, token, results, ud.get("disabled", False))
                except Exception as ue:
                    log.debug("USB poll: %s" % ue)

                # Check for pending screen lock command (HTTP fallback)
                try:
                    rsl = requests.get("%s/api/screenlock/agent/pending" % backend_url,
                        headers={"Authorization":"Bearer %s" % token}, timeout=8)
                    if rsl.status_code == 200:
                        sld = rsl.json()
                        if sld.get("pending"):
                            log.info("📬 Pending screen lock command picked up")
                            results = apply_screenlock(
                                enabled=sld.get("enabled", False),
                                timeout_secs=int(sld.get("timeout_secs", 180)),
                            )
                            report_screenlock_status(backend_url, token, results,
                                sld.get("enabled"), sld.get("timeout_secs", 180))
                except Exception as sle:
                    log.debug("Screen lock poll: %s" % sle)

                # Step 1: Check for pending push (HTTP fallback — works without Redis)
                r = requests.get(f"{backend_url}/api/policies/agent/pending-policy",
                    headers={"Authorization":f"Bearer {token}"}, timeout=10)

                if r.status_code != 200:
                    log.debug(f"Pending policy check failed: {r.status_code}")
                    continue

                new_policy = r.json()
                source = new_policy.get("source", "unknown")
                current = get_policy()
                current_urls = set(current.get("blocked_urls", []))
                new_urls     = set(new_policy.get("blocked_urls", []))

                report_hosts_status(backend_url, token)

                if source == "pending_push":
                    # A push was waiting for us — apply it immediately
                    log.info(f"📬 Pending policy push received — {len(new_urls)} domains blocked")
                    set_policy(new_policy)
                    apply_policy(new_policy.get("blocked_urls", []),
                                 new_policy.get("allowed_urls", []), active_temp())
                    report_hosts_status(backend_url, token)

                elif current_urls != new_urls:
                    # Policy changed in DB but no pending push — apply
                    log.info(f"🔄 Policy changed ({len(current_urls)} → {len(new_urls)} domains) — applying")
                    set_policy(new_policy)
                    apply_policy(new_policy.get("blocked_urls", []),
                                 new_policy.get("allowed_urls", []), active_temp())
                    report_hosts_status(backend_url, token)

                else:
                    # Policy unchanged — but verify hosts file integrity
                    try:
                        with open(HOSTS_PATH, "r") as f: hosts_content = f.read()
                        if MARKER_START not in hosts_content:
                            log.warning("⚠️  Hosts block missing — restoring policy")
                            apply_policy(new_policy.get("blocked_urls", []),
                                         new_policy.get("allowed_urls", []), active_temp())
                            report_hosts_status(backend_url, token)
                        elif new_urls:
                            # Verify actual domains are in the file
                            sample = next(iter(new_urls))
                            clean_sample = sample.replace("https://","").replace("http://","").strip("/").lower()
                            if clean_sample not in hosts_content:
                                log.warning(f"⚠️  Domain {clean_sample} missing from hosts — restoring")
                                apply_policy(new_policy.get("blocked_urls", []),
                                             new_policy.get("allowed_urls", []), active_temp())
                                report_hosts_status(backend_url, token)
                            else:
                                log.info(f"✅ Hosts file in sync ({len(new_urls)} domains blocked)")
                        else:
                            log.info("✅ No policy assigned — hosts file clean")
                    except Exception as fe:
                        log.debug(f"Hosts integrity check: {fe}")

            except Exception as e:
                log.debug(f"Sync loop error: {e}")

    threading.Thread(target=sync_loop, daemon=True, name="PolicySync").start()

    # ── Windows Shutdown / Restart / Logoff detection ────────
    import atexit, signal as _signal
    
    def _on_shutdown(event_name="Laptop Shutdown"):
        """Called by Windows before shutdown/restart/logoff."""
        log.info(f"⚡ {event_name} detected — saving final state...")
        if tracker:
            tracker._logout(event_name)

    # atexit fires on clean Python exit (service stop, KeyboardInterrupt)
    atexit.register(_on_shutdown)

    # Windows console control handler (Ctrl+C, logoff, shutdown signal)
    try:
        import ctypes
        CTRL_C_EVENT        = 0
        CTRL_BREAK_EVENT    = 1
        CTRL_CLOSE_EVENT    = 2
        CTRL_LOGOFF_EVENT   = 5
        CTRL_SHUTDOWN_EVENT = 6

        HandlerRoutine = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_ulong)

        def _ctrl_handler(ctrl_type):
            if ctrl_type == CTRL_LOGOFF_EVENT:
                _on_shutdown("User Logoff")
            elif ctrl_type in (CTRL_SHUTDOWN_EVENT, CTRL_CLOSE_EVENT):
                _on_shutdown("Laptop Shutdown")
            elif ctrl_type == CTRL_BREAK_EVENT:
                _on_shutdown("Agent Stopped")
            return False  # pass to default handler too

        _handler_ref = HandlerRoutine(_ctrl_handler)
        ctypes.windll.kernel32.SetConsoleCtrlHandler(_handler_ref, True)
        log.info("✅ Shutdown/logoff detection active")
    except Exception as e:
        log.debug(f"Console ctrl handler: {e}")

    # ── Connect ──────────────────────────────────────────────
    try:
        sio.connect(ws_url, auth={"token":token})
        sio.wait()
    except KeyboardInterrupt:
        log.info("Agent stopping...")
        _on_shutdown("Agent Stopped")
        if tracker: tracker.stop()
        if observer: observer.stop()
    except Exception as e:
        log.error(f"Agent error: {e}")
        p=get_policy()
        if p.get("blocked_urls"):
            log.info("Applying cached policy (offline mode)")
            apply_policy(p["blocked_urls"],p.get("allowed_urls",[]))
        time.sleep(60)
        start_agent()


def apply_incognito_settings(chrome=False, edge=False, firefox=False, safari=False):
    """
    Apply incognito/private mode settings via Windows Registry.
    chrome/edge/firefox/safari: True = DISABLE incognito, False = ENABLE (restore)
    Note: Safari param is accepted but unused on Windows (Safari is macOS only).
    """
    results = {}

    browsers = {
        "chrome": {
            "key":   r"HKLM\SOFTWARE\Policies\Google\Chrome",
            "value": "IncognitoModeAvailability",
        },
        "edge": {
            "key":   r"HKLM\SOFTWARE\Policies\Microsoft\Edge",
            "value": "InPrivateModeAvailability",
        },
        "firefox": {
            "key":   r"HKLM\SOFTWARE\Policies\Mozilla\Firefox",
            "value": "DisablePrivateBrowsing",
        },
    }
    for browser, disable in [("chrome", chrome), ("edge", edge), ("firefox", firefox)]:
        info = browsers[browser]
        try:
            if disable:
                # Disable incognito/private mode
                result = subprocess.run([
                    "reg", "add", info["key"],
                    "/v", info["value"],
                    "/t", "REG_DWORD",
                    "/d", "1",
                    "/f"
                ], capture_output=True, text=True, timeout=10)
                ok = result.returncode == 0
            else:
                # Enable (restore) incognito — delete the registry key
                result = subprocess.run([
                    "reg", "delete", info["key"],
                    "/v", info["value"],
                    "/f"
                ], capture_output=True, text=True, timeout=10)
                # returncode 1 = key didn't exist = already enabled, that's fine
                ok = result.returncode in (0, 1)
            results[browser] = {"ok": ok, "disabled": disable if ok else None}
            log.info(f"{'🚫' if disable else '✅'} Incognito {browser}: {'disabled' if disable else 'enabled'} (rc={result.returncode})")
        except Exception as e:
            results[browser] = {"ok": False, "error": str(e)}
            log.warning(f"Incognito {browser}: {e}")
    return results


def apply_screenlock(enabled=False, timeout_secs=180):
    """
    Apply or remove Windows screen lock (inactivity timeout) via Registry.
    Windows ONLY - returns immediately with a warning on any other OS.

    Enable:  reg add HKLM/SOFTWARE/Microsoft/Windows/CurrentVersion/Policies/System
                      /v InactivityTimeoutSecs /t REG_DWORD /d <secs> /f
    Disable: reg delete same key /v InactivityTimeoutSecs /f
             (removes the policy - Windows reverts to user own setting)
    """
    # Safety guard — this function is Windows-only
    if sys.platform != 'win32':
        log.info('Screen lock: skipped — Windows-only feature (platform=%s)' % sys.platform)
        return {'ok': False, 'reason': 'Windows-only'}

    results = {}
    reg_key    = r"HKLM\SOFTWARE\Microsoft\Windows\CurrentVersion\Policies\System"
    reg_value  = "InactivityTimeoutSecs"

    # Secondary key: force password-on-wake (makes screen lock meaningful)
    sec_key    = r"HKLM\SOFTWARE\Policies\Microsoft\Windows\Control Panel\Desktop"

    try:
        if enabled:
            # Primary: set inactivity timeout
            r1 = subprocess.run([
                "reg", "add", reg_key,
                "/v", reg_value, "/t", "REG_DWORD",
                "/d", str(int(timeout_secs)), "/f"
            ], capture_output=True, text=True, timeout=10)

            # Secondary: enforce screen saver + password
            subprocess.run([
                "reg", "add", sec_key,
                "/v", "ScreenSaveTimeOut", "/t", "REG_SZ",
                "/d", str(int(timeout_secs)), "/f"
            ], capture_output=True, timeout=10)
            subprocess.run([
                "reg", "add", sec_key,
                "/v", "ScreenSaverIsSecure", "/t", "REG_SZ",
                "/d", "1", "/f"
            ], capture_output=True, timeout=10)
            subprocess.run([
                "reg", "add", sec_key,
                "/v", "SCRNSAVE.EXE", "/t", "REG_SZ",
                "/d", "scrnsave.scr", "/f"
            ], capture_output=True, timeout=10)

            ok = r1.returncode == 0
            results = {"ok": ok, "enabled": True, "timeout_secs": timeout_secs}
            log.info("🔐 Screen lock ENABLED: %ds timeout (rc=%d)" % (timeout_secs, r1.returncode))
        else:
            # Remove inactivity timeout policy
            r1 = subprocess.run([
                "reg", "delete", reg_key,
                "/v", reg_value, "/f"
            ], capture_output=True, text=True, timeout=10)
            # returncode 1 = key didn't exist = already disabled, that's fine
            subprocess.run([
                "reg", "delete", sec_key,
                "/v", "ScreenSaverIsSecure", "/f"
            ], capture_output=True, timeout=10)

            ok = r1.returncode in (0, 1)
            results = {"ok": ok, "enabled": False}
            log.info("🔓 Screen lock DISABLED (rc=%d)" % r1.returncode)
    except Exception as e:
        results = {"ok": False, "error": str(e)}
        log.warning("Screen lock apply: %s" % e)

    return results


def report_screenlock_status(backend_url, token, results, enabled, timeout_secs):
    """Report screen lock application result to dashboard."""
    try:
        requests.post(
            "%s/api/screenlock/agent/status" % backend_url,
            json={"enabled": enabled, "timeout_secs": timeout_secs,
                  "error": results.get("error")},
            headers={"Authorization": "Bearer %s" % token},
            timeout=5
        )
    except Exception:
        pass


def report_incognito_status(backend_url, token, results, chrome, edge, firefox, safari=False):
    """Report incognito setting application result to dashboard."""
    try:
        requests.post(
            f"{backend_url}/api/incognito/agent/status",
            json={"chrome": chrome, "edge": edge, "firefox": firefox, "safari": safari,
                  "errors": {k: v.get("error") for k, v in results.items() if not v.get("ok")}},
            headers={"Authorization": f"Bearer {token}"},
            timeout=5
        )
    except Exception: pass


def apply_usb_control(disabled=False):
    """
    Enable or disable USB storage devices via Windows Registry.
    HKLM\\SYSTEM\\CurrentControlSet\\Services\\UsbStor → Start
      3 = Enabled  (USB storage allowed)
      4 = Disabled (USB storage blocked)
    Requires Administrator privileges.
    """
    if sys.platform != 'win32':
        log.info('USB control: skipped — Windows-only feature')
        return {'ok': False, 'reason': 'Windows-only'}

    reg_key   = r"HKLM\SYSTEM\CurrentControlSet\Services\UsbStor"
    reg_value = "Start"
    start_val = "4" if disabled else "3"

    try:
        result = subprocess.run([
            "reg", "add", reg_key,
            "/v", reg_value,
            "/t", "REG_DWORD",
            "/d", start_val,
            "/f"
        ], capture_output=True, text=True, timeout=10)
        ok = result.returncode == 0
        if ok:
            log.info("🔌 USB storage %s (Start=%s)" % ("DISABLED" if disabled else "ENABLED", start_val))
        else:
            log.warning("USB reg write failed (rc=%d): %s" % (result.returncode, result.stderr.strip()))
        return {"ok": ok, "disabled": disabled, "start_val": start_val}
    except Exception as e:
        log.warning("USB control error: %s" % e)
        return {"ok": False, "error": str(e)}


def report_usb_status(backend_url, token, results, disabled):
    """Report USB control application result to dashboard."""
    try:
        requests.post(
            "%s/api/usb/agent/status" % backend_url,
            json={"disabled": disabled, "error": results.get("error")},
            headers={"Authorization": "Bearer %s" % token},
            timeout=5
        )
    except Exception:
        pass


def report_hosts_status(backend_url, token):
    """Report hosts file modified timestamp to dashboard."""
    try:
        mtime = get_hosts_mtime()
        requests.post(f"{backend_url}/api/devices/hosts-status",
            json={"hosts_modified_at":mtime},
            headers={"Authorization":f"Bearer {token}"},
            timeout=5)
    except Exception: pass


if __name__=="__main__":
    if sys.platform=="win32":
        import ctypes
        if not ctypes.windll.shell32.IsUserAnAdmin():
            ctypes.windll.shell32.ShellExecuteW(None,"runas",sys.executable,f'"{__file__}"',None,0)
            sys.exit()
    log.info("="*50)
    log.info("  🛡️  Mediakart Agent v3.0")
    log.info("="*50)
    start_agent()
