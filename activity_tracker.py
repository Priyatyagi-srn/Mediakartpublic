"""
Mediakart Activity Tracker v11.0
=================================
Three tracking methods, all writing through ONE unified file function:

1. psutil app scan     — tracks every running known application every 3s
2. Browser History DB  — reads Chrome/Edge/Firefox history every 30s
                         Gets exact URLs + Chrome-measured duration
3. Extension HTTP      — receives POST from browser extension (localhost:27182)

JSONL FILE DESIGN (one entry per type+key, never lost, never duplicated):
  application / website  → UPSERT by name
  browser_url            → UPSERT by url_domain  (one per domain per day)
  ext_url                → UPSERT by name/domain  (one per domain per day)
  session / download     → APPEND (each event unique, never replaced)
"""

import os, re, json, time, glob, threading, logging, subprocess
import sqlite3, shutil, ctypes, ctypes.wintypes, requests
from datetime import datetime, timezone, timedelta
from urllib.parse import urlparse

log = logging.getLogger("MediakartAgent")

LOCAL_DIR          = r"C:\ProgramData\Mediakart\activity_local"
STATE_FILE         = r"C:\ProgramData\Mediakart\sync_state.json"

SYNC_INTERVAL_S    = 7200
LOCAL_FLUSH_S      = 60
HEARTBEAT_S        = 300
POLL_S             = 3
IDLE_THRESHOLD_SEC = 180   # 3 minutes of no keyboard/mouse = idle
RETRY_ATTEMPTS     = 3
RETRY_WAIT_SEC     = 300
LOCAL_DAYS         = 30

os.makedirs(LOCAL_DIR, exist_ok=True)

# ─────────────────────────────────────────────────────────────
# APP NAMES
# ─────────────────────────────────────────────────────────────
APP_NAMES = {
    "chrome.exe":"Google Chrome","msedge.exe":"Microsoft Edge",
    "firefox.exe":"Mozilla Firefox","brave.exe":"Brave Browser",
    "opera.exe":"Opera Browser","iexplore.exe":"Internet Explorer",
    "vivaldi.exe":"Vivaldi","winword.exe":"Microsoft Word",
    "excel.exe":"Microsoft Excel","powerpnt.exe":"Microsoft PowerPoint",
    "outlook.exe":"Microsoft Outlook","onenote.exe":"Microsoft OneNote",
    "msaccess.exe":"Microsoft Access","publisher.exe":"Microsoft Publisher",
    "teams.exe":"Microsoft Teams","slack.exe":"Slack","zoom.exe":"Zoom",
    "telegram.exe":"Telegram","whatsapp.exe":"WhatsApp","skype.exe":"Skype",
    "discord.exe":"Discord","code.exe":"VS Code","devenv.exe":"Visual Studio",
    "pycharm64.exe":"PyCharm","idea64.exe":"IntelliJ IDEA",
    "sublime_text.exe":"Sublime Text","obsidian.exe":"Obsidian",
    "notepad++.exe":"Notepad++","putty.exe":"PuTTY",
    "filezilla.exe":"FileZilla","postman.exe":"Postman",
    "explorer.exe":"File Explorer","notepad.exe":"Notepad",
    "mspaint.exe":"MS Paint","paint.exe":"Paint",
    "paintstudio.view.exe":"Paint 3D","calc.exe":"Calculator",
    "mstsc.exe":"Remote Desktop","taskmgr.exe":"Task Manager",
    "control.exe":"Control Panel","systemsettings.exe":"Windows Settings",
    "snippingtool.exe":"Snipping Tool","wordpad.exe":"WordPad",
    "vlc.exe":"VLC Media Player","spotify.exe":"Spotify",
    "acrobat.exe":"Adobe Acrobat","acrord32.exe":"Adobe Reader",
    "wps.exe":"WPS Office","dbeaver.exe":"DBeaver",
    "anydesk.exe":"AnyDesk","teamviewer.exe":"TeamViewer",
    "winrar.exe":"WinRAR","7zfm.exe":"7-Zip",
    "gimp-2.10.exe":"GIMP","inkscape.exe":"Inkscape",
}

BROWSER_EXES = {
    "chrome.exe","msedge.exe","firefox.exe",
    "brave.exe","opera.exe","iexplore.exe","vivaldi.exe",
}

BROWSER_SUFFIXES = [
    " - Google Chrome"," - Microsoft Edge"," - Mozilla Firefox",
    " - Firefox"," - Brave"," - Opera"," - Vivaldi",
    " - Internet Explorer"," | Microsoft Edge",
]

TITLE_MAP = {
    "gmail":"mail.google.com","google docs":"docs.google.com",
    "google sheets":"sheets.google.com","google slides":"slides.google.com",
    "google drive":"drive.google.com","google meet":"meet.google.com",
    "google calendar":"calendar.google.com","youtube":"youtube.com",
    "facebook":"facebook.com","instagram":"instagram.com",
    "twitter":"twitter.com","x.com":"x.com","linkedin":"linkedin.com",
    "github":"github.com","gitlab":"gitlab.com","stackoverflow":"stackoverflow.com",
    "whatsapp":"web.whatsapp.com","netflix":"netflix.com",
    "amazon prime":"primevideo.com","amazon":"amazon.in",
    "flipkart":"flipkart.com","myntra":"myntra.com","swiggy":"swiggy.com",
    "zomato":"zomato.com","naukri":"naukri.com","indeed":"indeed.com",
    "slack":"app.slack.com","zoom":"zoom.us",
    "microsoft teams":"teams.microsoft.com","teams":"teams.microsoft.com",
    "outlook":"outlook.office.com","hotmail":"outlook.live.com",
    "office 365":"office.com","onedrive":"onedrive.live.com",
    "sharepoint":"sharepoint.com","salesforce":"salesforce.com",
    "jira":"atlassian.net","confluence":"atlassian.net","trello":"trello.com",
    "asana":"asana.com","notion":"notion.so","figma":"figma.com",
    "canva":"canva.com","chatgpt":"chatgpt.com","claude":"claude.ai",
    "gemini":"gemini.google.com","openai":"openai.com",
    "perplexity":"perplexity.ai","aws":"aws.amazon.com",
    "azure":"portal.azure.com","google cloud":"console.cloud.google.com",
    "reddit":"reddit.com","medium":"medium.com","wikipedia":"wikipedia.org",
    "monday":"monday.com","hubspot":"hubspot.com","zendesk":"zendesk.com",
    "zoho":"zoho.com","tally":"tallysolutions.com","gst":"gst.gov.in",
    "income tax":"incometax.gov.in","irctc":"irctc.co.in",
    "paytm":"paytm.com","phonepe":"phonepe.com","razorpay":"razorpay.com",
    "hdfc":"hdfcbank.com","icici":"icicibank.com","sbi":"onlinesbi.sbi",
    "axis bank":"axisbank.com","kotak":"kotak.com",
    "indiamart":"indiamart.com","meesho":"meesho.com",
    "udemy":"udemy.com","coursera":"coursera.org",
}

# ─────────────────────────────────────────────────────────────
# BROWSER HISTORY DB HELPERS
# ─────────────────────────────────────────────────────────────
_CHROME_EPOCH_DELTA = 11644473600
_MIN_VISIT_SEC      = 2
_IGNORE_DOMAINS = {
    "doubleclick.net","googlesyndication.com","googletagmanager.com",
    "google-analytics.com","scorecardresearch.com","omtrdc.net",
    "amazon-adsystem.com","adsystem.amazon.com","cloudfront.net",
}

def _chrome_ts_to_ist(chrome_ts):
    unix = (chrome_ts / 1_000_000) - _CHROME_EPOCH_DELTA
    dt   = datetime.fromtimestamp(unix, tz=timezone.utc) + timedelta(hours=5.5)
    return dt.strftime("%Y-%m-%dT%H:%M:%S+05:30")

def _extract_domain(url):
    if not url:
        return None
    try:
        parsed = urlparse(url)
        if parsed.scheme not in ("http", "https"):
            return None
        d = parsed.netloc.lower().replace("www.", "")
        if not d or any(ign in d for ign in _IGNORE_DOMAINS):
            return None
        return d
    except Exception:
        return None

def _find_history_dbs():
    """Find Chrome/Edge/Firefox history DBs for all users."""
    dbs = []
    users = r"C:\Users"
    if not os.path.isdir(users):
        return dbs
    try:
        for user in os.listdir(users):
            local   = os.path.join(users, user, "AppData", "Local")
            roaming = os.path.join(users, user, "AppData", "Roaming")
            # Chromium-based browsers
            for browser, rel in [
                ("Chrome", os.path.join("Google", "Chrome", "User Data")),
                ("Edge",   os.path.join("Microsoft", "Edge", "User Data")),
                ("Brave",  os.path.join("BraveSoftware", "Brave-Browser", "User Data")),
            ]:
                base = os.path.join(local, rel)
                if not os.path.isdir(base):
                    continue
                for profile in os.listdir(base):
                    db = os.path.join(base, profile, "History")
                    if os.path.isfile(db):
                        dbs.append((browser, db))
            # Firefox
            ff = os.path.join(roaming, "Mozilla", "Firefox", "Profiles")
            if os.path.isdir(ff):
                for profile in os.listdir(ff):
                    db = os.path.join(ff, profile, "places.sqlite")
                    if os.path.isfile(db):
                        dbs.append(("Firefox", db))
    except Exception as e:
        log.debug(f"find_history_dbs: {e}")
    return dbs

def _read_chromium_db(db_path, last_vt):
    """Read new visits from a Chromium History DB. Returns (visits, max_vt)."""
    tmp = os.path.join(os.environ.get("TEMP", r"C:\Windows\Temp"),
                       f"mk_hist_{os.getpid()}.db")
    visits = []
    max_vt = last_vt
    try:
        shutil.copy2(db_path, tmp)
        conn = sqlite3.connect(tmp)
        conn.row_factory = sqlite3.Row
        cur  = conn.cursor()
        # Check if duration column exists
        cur.execute("PRAGMA table_info(visits)")
        cols = {r["name"] for r in cur.fetchall()}
        has_dur = "duration" in cols
        if has_dur:
            cur.execute("""
                SELECT v.visit_time, v.duration, u.url, u.title
                FROM visits v JOIN urls u ON v.url=u.id
                WHERE v.visit_time > ?
                ORDER BY v.visit_time ASC
            """, (last_vt,))
        else:
            cur.execute("""
                SELECT v.visit_time, 0 AS duration, u.url, u.title
                FROM visits v JOIN urls u ON v.url=u.id
                WHERE v.visit_time > ?
                ORDER BY v.visit_time ASC
            """, (last_vt,))
        rows = cur.fetchall()
        conn.close()
        for i, row in enumerate(rows):
            vt     = row["visit_time"]
            dur_us = row["duration"]
            if dur_us == 0 and i + 1 < len(rows):
                dur_us = min(rows[i+1]["visit_time"] - vt, 30*60*1_000_000)
            # If duration is 0 (Chrome hasn't written it yet — current page or quick nav),
            # use 30s as a minimum so the visit is still captured
            if dur_us == 0:
                dur_us = 30 * 1_000_000
            dur_sec = max(0, dur_us // 1_000_000)
            if dur_sec < _MIN_VISIT_SEC:
                continue
            domain = _extract_domain(row["url"])
            if not domain:
                continue
            visits.append({
                "visit_time": vt,
                "url":        row["url"] or "",
                "domain":     domain,
                "title":      (row["title"] or "")[:200],
                "dur_sec":    int(dur_sec),
                "ts":         _chrome_ts_to_ist(vt),
            })
            if vt > max_vt:
                max_vt = vt
    except Exception as e:
        log.debug(f"chromium_db read: {e}")
    finally:
        try:
            os.remove(tmp)
        except Exception:
            pass
    return visits, max_vt

def _read_firefox_db(db_path, last_vt):
    """Read new visits from Firefox places.sqlite. Returns (visits, max_vt)."""
    tmp = os.path.join(os.environ.get("TEMP", r"C:\Windows\Temp"),
                       f"mk_ff_{os.getpid()}.db")
    visits = []
    max_vt = last_vt
    try:
        shutil.copy2(db_path, tmp)
        conn = sqlite3.connect(tmp)
        conn.row_factory = sqlite3.Row
        cur  = conn.cursor()
        cur.execute("""
            SELECT h.visit_date, p.url, p.title
            FROM moz_historyvisits h JOIN moz_places p ON h.place_id=p.id
            WHERE h.visit_date > ?
            ORDER BY h.visit_date ASC
        """, (last_vt,))
        rows = cur.fetchall()
        conn.close()
        for i, row in enumerate(rows):
            vt = row["visit_date"]
            if i + 1 < len(rows):
                dur_sec = min((rows[i+1]["visit_date"] - vt) // 1_000_000, 1800)
            else:
                dur_sec = 30
            if dur_sec < _MIN_VISIT_SEC:
                continue
            domain = _extract_domain(row["url"])
            if not domain:
                continue
            ist = (datetime.fromtimestamp(vt/1_000_000, tz=timezone.utc)
                   + timedelta(hours=5.5)).strftime("%Y-%m-%dT%H:%M:%S+05:30")
            visits.append({
                "visit_time": vt,
                "url":        row["url"] or "",
                "domain":     domain,
                "title":      (row["title"] or "")[:200],
                "dur_sec":    int(dur_sec),
                "ts":         ist,
            })
            if vt > max_vt:
                max_vt = vt
    except Exception as e:
        log.debug(f"firefox_db read: {e}")
    finally:
        try:
            os.remove(tmp)
        except Exception:
            pass
    return visits, max_vt



# ═══════════════════════════════════════════════════════════════════════════════
# WINDOWS EVENT LOG TRACKER
# Reads System event log to get real boot/shutdown/restart/sleep/wake times.
# Writes to a SEPARATE file: LOCAL_DIR/<date>_events.jsonl
# Does NOT touch the existing activity JSONL files.
# Event IDs used (from Windows System log):
#   12    Kernel-General  — Boot start (OS kernel started)
#   6005  EventLog        — System boot complete (Event Log service started)
#   6006  EventLog        — System shutdown (clean)
#   6008  EventLog        — Unexpected shutdown
#   13    Kernel-General  — Shutdown initiated
#   1074  User32          — Restart initiated by user/app
#   41    Kernel-Power    — Unexpected/forced shutdown (power loss etc.)
#   42    Kernel-Power    — Sleep/hibernate
#   1     Power-Troubleshooter — Wake from sleep
# ═══════════════════════════════════════════════════════════════════════════════

class WindowsEventLogTracker:
    """
    Reads Windows System event log to build accurate laptop uptime sessions.
    Each session = Boot → Shutdown/Restart (with sleep/wake breaks inside).
    Writes <date>_events.jsonl alongside existing activity JSONL files.
    Uploads to backend which stores in DB and serves the Laptop Active Hours dashboard.
    """

    # EVENTS_FILE built dynamically using emp_name — see _events_file()
    POLL_INTERVAL = 300                    # read event log every 5 minutes
    HISTORY_DAYS  = 180                    # 6 months of event log history
    RETAIN_DAYS   = 180                    # purge sessions older than 6 months
    
    # Windows event IDs we care about
    BOOT_IDS     = {12, 6005}           # system booted
    SHUTDOWN_IDS = {6006, 13}           # clean shutdown
    CRASH_IDS    = {6008, 41}           # unexpected shutdown
    RESTART_IDS  = {1074}               # restart
    SLEEP_IDS    = {42}                 # sleep/hibernate
    WAKE_IDS     = {1}                  # wake from sleep

    def __init__(self, tracker):
        self._tracker  = tracker
        self._running  = False
        self._lock     = threading.Lock()
        self._uploaded = set()          # dates already uploaded this run

    def _events_file(self):
        """Path to: laptop_events_EmpName.jsonl"""
        emp = self._tracker.emp_name
        return os.path.join(LOCAL_DIR, f"laptop_events_{emp}.jsonl")

    def _ist_str(self, dt_utc):
        """Convert UTC datetime to IST string YYYY-MM-DDTHH:MM:SS+05:30"""
        if dt_utc is None:
            return None
        ist = dt_utc + timedelta(hours=5, minutes=30)
        return ist.strftime("%Y-%m-%dT%H:%M:%S+05:30")

    def _ist_date(self, dt_utc):
        """Get IST date string YYYY-MM-DD from UTC datetime."""
        if dt_utc is None:
            return None
        ist = dt_utc + timedelta(hours=5, minutes=30)
        return ist.strftime("%Y-%m-%d")

    def _read_windows_events(self, days=1):
        """
        Read System event log using PowerShell for the given number of days back.
        Returns list of dicts: {id, time_utc, message}
        Falls back gracefully if PowerShell unavailable.
        """
        try:
            ps_script = f"""
$ids = 12,6005,6006,6008,13,1074,41,42,1
$since = (Get-Date).AddDays(-{days})
$events = Get-WinEvent -FilterHashtable @{{
    LogName='System'
    Id=$ids
    StartTime=$since
}} -ErrorAction SilentlyContinue | Sort-Object TimeCreated
if ($events) {{
    $events | ForEach-Object {{
        $utc = $_.TimeCreated.ToUniversalTime()
        Write-Output "$($_.Id)|$($utc.ToString('yyyy-MM-ddTHH:mm:ssZ'))|$($_.Message.Substring(0, [Math]::Min(80, $_.Message.Length)).Replace('|','').Replace("`n",' ').Replace("`r",''))"
    }}
}}
"""
            result = subprocess.run(
                ["powershell", "-NoProfile", "-NonInteractive", "-Command", ps_script],
                capture_output=True, text=True, timeout=30, encoding='utf-8', errors='ignore'
            )
            events = []
            for line in result.stdout.strip().split('\n'):
                line = line.strip()
                if not line or '|' not in line:
                    continue
                parts = line.split('|', 2)
                if len(parts) < 2:
                    continue
                try:
                    evt_id   = int(parts[0].strip())
                    evt_time = datetime.fromisoformat(parts[1].strip().replace('Z', '+00:00'))
                    evt_msg  = parts[2].strip() if len(parts) > 2 else ''
                    events.append({'id': evt_id, 'time_utc': evt_time, 'message': evt_msg})
                except Exception:
                    continue
            return events
        except Exception as e:
            log.debug(f"EventLog read error: {e}")
            return []

    def _build_sessions(self, events):
        """
        Process raw events into sessions (boot→shutdown with sleep breaks inside).
        Returns list of session dicts grouped by IST date.
        Mirrors the PowerShell logic from the reference script.
        """
        sessions   = []
        cur_boot   = None
        cur_type   = None
        sleep_start= None
        sleep_mins = 0.0

        for evt in sorted(events, key=lambda e: e['time_utc']):
            eid = evt['id']
            ts  = evt['time_utc']

            if eid in self.BOOT_IDS:
                if cur_boot is None:
                    cur_boot  = ts
                    cur_type  = 'boot'
                    sleep_start = None
                    sleep_mins  = 0.0

            elif eid in self.SLEEP_IDS:
                if cur_boot and sleep_start is None:
                    sleep_start = ts

            elif eid in self.WAKE_IDS:
                if sleep_start:
                    sleep_mins += (ts - sleep_start).total_seconds() / 60.0
                    sleep_start = None

            elif eid in self.RESTART_IDS:
                if cur_boot:
                    # Finalize current session as ended by restart
                    if sleep_start:
                        sleep_mins += (ts - sleep_start).total_seconds() / 60.0
                        sleep_start = None
                    uptime_secs = max(0, (ts - cur_boot).total_seconds() - sleep_mins * 60)
                    sessions.append({
                        'date':         self._ist_date(cur_boot),
                        'boot_time':    self._ist_str(cur_boot),
                        'shutdown_time':self._ist_str(ts),
                        'event_type':   'restart',
                        'uptime_min':   round(uptime_secs / 60, 2),
                        'sleep_min':    round(sleep_mins, 2),
                        'duration_min': round((ts - cur_boot).total_seconds() / 60, 2),
                        'idle_min':     0.0,
                        'active_min':   round(uptime_secs / 60, 2),
                    })
                    cur_boot   = ts    # restart = new boot
                    cur_type   = 'restart'
                    sleep_start = None
                    sleep_mins  = 0.0

            elif eid in self.SHUTDOWN_IDS or eid in self.CRASH_IDS:
                if cur_boot:
                    if sleep_start:
                        sleep_mins += (ts - sleep_start).total_seconds() / 60.0
                        sleep_start = None
                    uptime_secs = max(0, (ts - cur_boot).total_seconds() - sleep_mins * 60)
                    sessions.append({
                        'date':         self._ist_date(cur_boot),
                        'boot_time':    self._ist_str(cur_boot),
                        'shutdown_time':self._ist_str(ts),
                        'event_type':   'crash' if eid in self.CRASH_IDS else 'shutdown',
                        'uptime_min':   round(uptime_secs / 60, 2),
                        'sleep_min':    round(sleep_mins, 2),
                        'duration_min': round((ts - cur_boot).total_seconds() / 60, 2),
                        'idle_min':     0.0,
                        'active_min':   round(uptime_secs / 60, 2),
                    })
                    cur_boot   = None
                    sleep_start = None
                    sleep_mins  = 0.0

        # If still booted (no shutdown seen yet)
        if cur_boot:
            now = datetime.now(timezone.utc)
            if sleep_start:
                sleep_mins += (now - sleep_start).total_seconds() / 60.0
            uptime_secs = max(0, (now - cur_boot).total_seconds() - sleep_mins * 60)
            # Get current idle/active from the main tracker for the running segment
        try:
            seg_idle_min   = round(self._tracker._idle_sec   / 60, 2)
            seg_active_min = round(self._tracker._active_sec / 60, 2)
        except Exception:
            seg_idle_min   = 0.0
            seg_active_min = round(uptime_secs / 60, 2)

        sessions.append({
                'date':         self._ist_date(cur_boot),
                'boot_time':    self._ist_str(cur_boot),
                'shutdown_time': None,
                'event_type':   'running',
                'uptime_min':   round(uptime_secs / 60, 2),
                'sleep_min':    round(sleep_mins, 2),
                'duration_min': round((now - cur_boot).total_seconds() / 60, 2),
                'idle_min':     seg_idle_min,
                'active_min':   seg_active_min,
            })

        return sessions

    def _write_events_file(self, all_sessions):
        """
        Write ALL sessions into a single laptop_events.jsonl file.
        Purges entries older than 6 months.
        Overwrites the file each time (event log is the source of truth).
        """
        fp = self._events_file()
        cutoff = (datetime.now(timezone.utc) + timedelta(hours=5.5)
                  - timedelta(days=self.RETAIN_DAYS)).strftime("%Y-%m-%d")
        # Filter to 6 months only
        retained = [s for s in all_sessions if (s.get('date') or '') >= cutoff]
        try:
            with open(fp, 'w', encoding='utf-8') as f:
                for s in retained:
                    f.write(json.dumps(s, ensure_ascii=False) + '\n')
            log.debug(f"laptop_events.jsonl: {len(retained)} sessions (6-month window)")
        except Exception as e:
            log.warning(f"Events file write error: {e}")

    def _upload_events_file(self):
        """Upload the single laptop_events.jsonl file to backend."""
        fp = self._events_file()
        if not os.path.exists(fp):
            return
        try:
            file_content = open(fp, 'r', encoding='utf-8', errors='ignore').read()
            if not file_content.strip():
                return
            mac = self._tracker._get_mac_address()
            r = requests.post(
                f"{self._tracker.backend_url}/api/laptop-events/upload",
                json={"date": "merged", "content": file_content, "mac_address": mac},
                headers={
                    "Authorization": f"Bearer {self._tracker.token}",
                    "X-Device-Mac": mac
                },
                timeout=30
            )
            if r.status_code in (200, 201):
                log.info(f"Events uploaded: laptop_events.jsonl → {r.json().get('sessions',0)} sessions")
            else:
                log.warning(f"Events upload failed: {r.status_code}")
        except Exception as e:
            log.debug(f"Events upload error: {e}")

    def _poll(self):
        """Main loop: read events, write files, upload."""
        # On first run: read full history
        first_run = True
        while self._running:
            try:
                days = self.HISTORY_DAYS if first_run else 2
                events   = self._read_windows_events(days=days)
                sessions = self._build_sessions(events)

                # Write ALL sessions into single merged file (6-month window)
                self._write_events_file(sessions)
                self._upload_events_file()

                first_run = False
                log.info(f"EventLog: {len(sessions)} sessions written to laptop_events.jsonl")
            except Exception as e:
                log.warning(f"EventLog tracker error: {e}")

            for _ in range(self.POLL_INTERVAL):
                if not self._running:
                    break
                time.sleep(1)

    def start(self):
        self._running = True
        threading.Thread(target=self._poll, daemon=True, name="EventLog").start()
        log.info("WindowsEventLogTracker started")

    def stop(self):
        self._running = False

# ─────────────────────────────────────────────────────────────
# WINDOWS HELPERS
# ─────────────────────────────────────────────────────────────
def get_idle_seconds():
    try:
        class LII(ctypes.Structure):
            _fields_ = [("cbSize", ctypes.c_uint), ("dwTime", ctypes.c_uint)]
        lii = LII()
        lii.cbSize = ctypes.sizeof(LII)
        ctypes.windll.user32.GetLastInputInfo(ctypes.byref(lii))
        return max(0, (ctypes.windll.kernel32.GetTickCount() - lii.dwTime) // 1000)
    except Exception:
        return 0

def get_running_apps():
    import psutil
    found = {}
    try:
        for p in psutil.process_iter(["name"]):
            exe = p.info["name"].lower()
            if exe in APP_NAMES and exe not in found:
                found[exe] = (APP_NAMES[exe], exe in BROWSER_EXES, exe)
    except Exception as e:
        log.debug(f"psutil: {e}")
    return list(found.values())

def get_active_title():
    ps = (
        "Add-Type -Name W -Member '"
        "[DllImport(\\\"user32.dll\\\")]"
        "public static extern IntPtr GetForegroundWindow();"
        "[DllImport(\\\"user32.dll\\\",CharSet=CharSet.Unicode)]"
        "public static extern int GetWindowText(IntPtr h,System.Text.StringBuilder b,int n);"
        "' -Namespace M;"
        "$h=[M.W]::GetForegroundWindow();"
        "$b=New-Object System.Text.StringBuilder 512;"
        "[M.W]::GetWindowText($h,$b,512)|Out-Null;"
        "Write-Output $b"
    )
    try:
        r = subprocess.run(
            ["powershell","-NoProfile","-NonInteractive","-Command",ps],
            capture_output=True, text=True, timeout=5,
            creationflags=0x08000000
        )
        if r.returncode == 0:
            return r.stdout.strip()
    except Exception:
        pass
    return ""

def title_to_domain(title):
    if not title:
        return None
    t = title
    for sfx in BROWSER_SUFFIXES:
        if t.endswith(sfx):
            t = t[:-len(sfx)].strip()
            break
    m = re.search(r"https?://([a-zA-Z0-9][\w\-.]+\.[a-zA-Z]{2,})", title)
    if m:
        return m.group(1).lower().replace("www.","")
    m2 = re.findall(
        r"\b([a-zA-Z0-9][\w\-]{1,61}[a-zA-Z0-9]"
        r"\.(?:com|org|net|in|io|co|edu|gov|info|biz|app|dev|ai|cloud|us|uk))\b",
        title)
    if m2:
        skip = {"google.com","bing.com","microsoft.com","mozilla.org"}
        f2 = [d.lower() for d in m2 if d.lower() not in skip]
        if f2:
            return f2[0].replace("www.","")
    tl = t.lower()
    for kw in sorted(TITLE_MAP, key=len, reverse=True):
        if kw in tl:
            return TITLE_MAP[kw]
    return None

def fmt_dur(s):
    s = int(s or 0)
    if s < 60:   return f"{s}s"
    if s < 3600: return f"{s//60}m {s%60}s"
    return f"{s//3600}h {(s%3600)//60}m"

def with_retry(fn, attempts=RETRY_ATTEMPTS, wait=RETRY_WAIT_SEC):
    for i in range(attempts):
        try:
            return fn()
        except requests.exceptions.ConnectionError:
            if i < attempts-1:
                time.sleep(wait)
            else:
                return None
        except Exception as e:
            log.debug(f"req: {e}")
            return None


# ─────────────────────────────────────────────────────────────
# BROWSER HISTORY TRACKER
# ─────────────────────────────────────────────────────────────
class BrowserHistoryTracker:
    """
    Polls Chrome/Edge/Firefox history DBs every 30s.

    DATA MODEL:
    _all_days = {
        "2026-04-11": { "gmail.com": {dur_sec, visits, title, url, browser, first_seen} },
        "2026-04-12": { "gmail.com": {dur_sec, visits, ...} },
        ...
    }

    Each day's records written to its own YYYY-MM-DD.jsonl file.
    After each flush: a SUMMARY line is appended to each day's file showing
    total_dur and days_active for each domain across all known days.

    JSONL structure per day file:
      Per-day record  → type="browser_url"  (one per domain per day, UPSERT)
      Summary record  → type="browser_summary" (one per domain, UPSERT, updated daily)
        { domain, total_dur_sec, total_dur_r, days_active, day_breakdown: [{date,dur_sec,dur_r,visits}] }
    """

    POLL_S    = 30
    RETAIN_DAYS = 180   # keep 6 months of history

    def __init__(self, tracker):
        self._tracker  = tracker
        self._running  = False
        self._state    = {}        # db_path → last Chrome visit_time cursor
        self._all_days = {}        # date → domain → {dur_sec, visits, title, url, browser, first_seen}
        self._lock     = threading.Lock()
        self._load_cursor()

    def _cursor_file(self):
        emp = self._tracker.emp_name
        return os.path.join(os.path.dirname(STATE_FILE), f"browser_state_{emp}.json")

    def _load_cursor(self):
        """Restore Chrome/Edge/Firefox cursor positions from disk."""
        try:
            fp = self._cursor_file()
            if os.path.exists(fp):
                saved = json.loads(open(fp).read())
                self._state    = saved.get("cursors", {})
                # Also restore accumulated day totals so summaries survive restarts
                raw_days = saved.get("all_days", {})
                self._all_days = raw_days
                log.info(f"BrowserHistory: resumed {len(self._state)} cursor(s), "
                         f"{len(self._all_days)} days of history")
        except Exception as e:
            log.debug(f"BrowserHistory cursor load: {e}")

    def _save_cursor(self):
        """Persist cursor + ALL accumulated day totals to disk (6 months).
        This is the backup store — if Chrome history is cleared, the
        accumulated _all_days data here is used to rebuild JSONL files."""
        try:
            fp = self._cursor_file()
            # Persist up to 6 months (matching RETAIN_DAYS)
            cutoff = (datetime.now(timezone.utc) + timedelta(hours=5.5)
                      - timedelta(days=self.RETAIN_DAYS)).strftime("%Y-%m-%d")
            trimmed = {d: v for d, v in self._all_days.items() if d >= cutoff}
            with open(fp, "w") as f:
                json.dump({"cursors": self._state, "all_days": trimmed}, f)
        except Exception as e:
            log.debug(f"BrowserHistory cursor save: {e}")

    def _ist_date(self, ts_str):
        """Extract IST date string from IST timestamp like 2026-04-13T14:32:00+05:30."""
        return ts_str[:10] if ts_str else (
            datetime.now(timezone.utc) + timedelta(hours=5.5)).strftime("%Y-%m-%d")

    def _poll(self):
        dbs = _find_history_dbs()
        new_count = 0

        for browser, db_path in dbs:
            last_vt = self._state.get(db_path, 0)
            try:
                if browser == "Firefox":
                    visits, max_vt = _read_firefox_db(db_path, last_vt)
                else:
                    visits, max_vt = _read_chromium_db(db_path, last_vt)
            except Exception as e:
                log.debug(f"BrowserHistory {browser}: {e}")
                continue

            if max_vt > last_vt:
                self._state[db_path] = max_vt
            elif max_vt == 0 and last_vt > 0:
                # Chrome history was cleared — DB has no rows or was recreated.
                # Reset cursor to 0 so we can capture future visits.
                # Existing data in _all_days and JSONL files is preserved.
                log.info(f"BrowserHistory: {browser} history appears cleared — resetting cursor")
                self._state[db_path] = 0

            for v in visits:
                domain   = v["domain"]
                # Use the ACTUAL visit date from Chrome timestamp (not today)
                visit_date = self._ist_date(v["ts"])

                with self._lock:
                    if visit_date not in self._all_days:
                        self._all_days[visit_date] = {}
                    day = self._all_days[visit_date]

                    if domain in day:
                        e = day[domain]
                        e["dur_sec"] += v["dur_sec"]
                        e["visits"]   = e.get("visits", 1) + 1
                        if len(v.get("title","")) > len(e.get("title","")):
                            e["title"] = v["title"]
                        e["url"] = v["url"]   # keep most recent URL
                    else:
                        day[domain] = {
                            "dur_sec":    v["dur_sec"],
                            "visits":     1,
                            "title":      v.get("title", ""),
                            "url":        v["url"],
                            "browser":    browser,
                            "first_seen": v["ts"],
                        }
                new_count += 1

        # Purge data older than RETAIN_DAYS
        cutoff = (datetime.now(timezone.utc) + timedelta(hours=5.5)
                  - timedelta(days=self.RETAIN_DAYS)).strftime("%Y-%m-%d")
        with self._lock:
            old_dates = [d for d in self._all_days if d < cutoff]
            for d in old_dates:
                del self._all_days[d]

        if new_count:
            self._flush()
            self._save_cursor()
            log.info(f"BrowserHistory: {new_count} new visits across {len(self._all_days)} days")

    def _flush(self):
        """
        Write per-day browser_url records to their correct YYYY-MM-DD.jsonl files.
        Also write/update a browser_summary record in each day file with
        cross-day totals (total_dur, days_active, day_breakdown).
        """
        with self._lock:
            all_days_snap = {date: dict(domains) for date, domains in self._all_days.items()}

        if not all_days_snap:
            return

        # Build cross-day summary for every domain seen
        # domain → { total_dur_sec, days: [{date, dur_sec, visits}] }
        domain_summary = {}
        for date_str, domains in all_days_snap.items():
            for domain, d in domains.items():
                if domain not in domain_summary:
                    domain_summary[domain] = {"total_dur_sec": 0, "days": []}
                domain_summary[domain]["total_dur_sec"] += d["dur_sec"]
                domain_summary[domain]["days"].append({
                    "date":    date_str,
                    "dur_sec": d["dur_sec"],
                    "dur_r":   fmt_dur(d["dur_sec"]),
                    "visits":  d.get("visits", 1),
                })

        # Sort each domain's days chronologically
        for ds in domain_summary.values():
            ds["days"].sort(key=lambda x: x["date"])

        # Write per-day records to each day's JSONL file
        for date_str, domains in all_days_snap.items():
            records = []
            for domain, d in domains.items():
                sm = domain_summary[domain]
                # Per-day record (UPSERT by domain)
                records.append({
                    "ts":          d["first_seen"],
                    "type":        "browser_url",
                    "name":        domain,
                    "url":         d["url"],
                    "url_domain":  domain,
                    "title":       d.get("title", domain)[:150],
                    "dur":         d["dur_sec"],
                    "dur_r":       fmt_dur(d["dur_sec"]),
                    "browser":     d.get("browser", "Chrome"),
                    "visits":      d.get("visits", 1),
                    "source":      "history",
                    # Cross-day context embedded per record
                    "total_dur":   sm["total_dur_sec"],
                    "total_dur_r": fmt_dur(sm["total_dur_sec"]),
                    "days_active": len(sm["days"]),
                })
                # Summary record (UPSERT — one per domain, updated with latest cross-day totals)
                records.append({
                    "ts":           date_str + "T23:59:59+05:30",  # sorts to end of day
                    "type":         "browser_summary",
                    "name":         domain,
                    "url_domain":   domain,
                    "total_dur_sec": sm["total_dur_sec"],
                    "total_dur_r":  fmt_dur(sm["total_dur_sec"]),
                    "days_active":  len(sm["days"]),
                    "day_breakdown": sm["days"],
                    "source":       "history",
                })

            if records:
                self._write_to_date_file(date_str, records)

    def _write_to_date_file(self, date_str, new_records):
        """
        Write records to a specific YYYY-MM-DD.jsonl file (not necessarily today).

        IMMUTABILITY RULE — once written, browser data is never reduced:
        - If a domain already has 30m on disk and new data says 0m
          (e.g. employee cleared browser history) → keep the 30m.
        - If a domain exists on disk but is absent from new batch → keep it.
        - Duration only ever increases, visits only ever increase.
        - Only the 6-month purge in _poll() may remove data.

        This means browser history data in the JSONL files is permanent
        within the 6-month window, regardless of what the employee does
        to their browser.
        """
        fp = os.path.join(LOCAL_DIR, f"{date_str}_{self._tracker.emp_name}.jsonl")

        # Read existing file — these are the preserved records
        disk_browser = {}   # key → parsed obj (for browser_url / browser_summary)
        append_lines = []   # non-browser lines kept as-is

        if os.path.exists(fp):
            try:
                with open(fp, "r", encoding="utf-8", errors="ignore") as f:
                    for raw in f:
                        raw = raw.strip()
                        if not raw:
                            continue
                        try:
                            obj = json.loads(raw)
                            t   = obj.get("type", "")
                            if t in ("browser_url", "browser_summary"):
                                k = f"{t}|{obj.get('url_domain') or obj.get('name', '')}"
                                disk_browser[k] = obj          # preserve as parsed obj
                            elif t != "session":
                                append_lines.append(raw)       # keep app/other records
                        except Exception:
                            append_lines.append(raw)
            except Exception as e:
                log.debug(f"_write_to_date_file read {date_str}: {e}")

        # Merge new records into disk records — only ever increasing
        for rec in new_records:
            t = rec.get("type", "")
            if t not in ("browser_url", "browser_summary"):
                append_lines.append(json.dumps(rec, ensure_ascii=False))
                continue

            k = f"{t}|{rec.get('url_domain') or rec.get('name', '')}"

            if k not in disk_browser:
                # Brand new domain — add it
                disk_browser[k] = rec
            else:
                existing = disk_browser[k]
                if t == "browser_url":
                    # Take the MAXIMUM dur_sec (never reduce)
                    new_dur  = int(rec.get("dur", 0))
                    old_dur  = int(existing.get("dur", 0))
                    if new_dur > old_dur:
                        # New data has more time — update everything
                        disk_browser[k] = rec
                    else:
                        # Keep existing (more data) but update cross-day context
                        existing["total_dur"]   = rec.get("total_dur",   existing.get("total_dur", old_dur))
                        existing["total_dur_r"] = rec.get("total_dur_r", existing.get("total_dur_r", ""))
                        existing["days_active"] = max(
                            rec.get("days_active", 1),
                            existing.get("days_active", 1)
                        )
                elif t == "browser_summary":
                    # Take the MAXIMUM total_dur_sec
                    new_total  = int(rec.get("total_dur_sec", 0))
                    old_total  = int(existing.get("total_dur_sec", 0))
                    if new_total >= old_total:
                        disk_browser[k] = rec
                    else:
                        # Keep old total but update day_breakdown if new has more days
                        new_days = len(rec.get("day_breakdown", []))
                        old_days = len(existing.get("day_breakdown", []))
                        if new_days > old_days:
                            existing["day_breakdown"] = rec["day_breakdown"]
                            existing["days_active"]   = rec["days_active"]

        # Write back: preserved + merged records
        all_lines = append_lines + [
            json.dumps(obj, ensure_ascii=False) if isinstance(obj, dict) else obj
            for obj in disk_browser.values()
        ]
        if not all_lines:
            return
        try:
            with open(fp, "w", encoding="utf-8") as f:
                f.write("\n".join(all_lines) + "\n")
        except Exception as e:
            log.warning(f"_write_to_date_file write {date_str}: {e}")

    def _loop(self):
        time.sleep(5)
        while self._running:
            try:
                self._poll()
            except Exception as e:
                log.warning(f"BrowserHistory loop: {e}")
            time.sleep(self.POLL_S)

    def start(self):
        self._running = True
        threading.Thread(target=self._loop, daemon=True, name="BrowserHistory").start()
        log.info("BrowserHistory tracker started")

    def stop(self):
        self._running = False

# ═══════════════════════════════════════════════════════════════════════════════

# ═══════════════════════════════════════════════════════════════════════════════
# INSTALLED SOFTWARE TRACKER
# ═══════════════════════════════════════════════════════════════════════════════

class InstalledSoftwareTracker:
    SCAN_INTERVAL_DAYS = 15   # run every 15 days
    # SOFTWARE_FILE built dynamically using emp_name — see _sw_file()
    STATE_KEY = "last_software_scan"

    def __init__(self, tracker):
        self._tracker = tracker

    def _last_scan_date(self):
        try:
            if os.path.exists(STATE_FILE):
                state = json.loads(open(STATE_FILE).read())
                return state.get(self.STATE_KEY)
        except Exception:
            pass
        return None

    def _save_scan_date(self, date_str):
        try:
            state = {}
            if os.path.exists(STATE_FILE):
                try:
                    state = json.loads(open(STATE_FILE).read())
                except Exception:
                    pass
            state[self.STATE_KEY] = date_str
            with open(STATE_FILE, "w") as f:
                json.dump(state, f)
        except Exception as e:
            log.debug("SoftwareTracker save state: %s" % e)

    def _due_for_scan(self):
        # ALWAYS rescan if the local file has been deleted — even if state says recent
        if not os.path.exists(self._sw_file()):
            log.info("SoftwareTracker: file missing — triggering immediate rescan")
            return True
        last = self._last_scan_date()
        if not last:
            return True
        try:
            last_dt = datetime.strptime(last, "%Y-%m-%d")
            return (datetime.now() - last_dt).days >= self.SCAN_INTERVAL_DAYS
        except Exception:
            return True

    def _run_powershell_scan(self):
        ps = (
            "$paths = @("
            " 'HKLM:/Software/Microsoft/Windows/CurrentVersion/Uninstall/*',"
            " 'HKLM:/Software/Wow6432Node/Microsoft/Windows/CurrentVersion/Uninstall/*',"
            " 'HKCU:/Software/Microsoft/Windows/CurrentVersion/Uninstall/*'"
            ");"
            "$sw = @();"
            "foreach ($p in $paths) {"
            " try { $items = Get-ItemProperty $p -EA SilentlyContinue"
            " | Where-Object { $_.DisplayName -and $_.DisplayName.Trim() -ne '' }"
            " | Select-Object DisplayName,DisplayVersion,InstallDate,Publisher,EstimatedSize;"
            " if ($items) { $sw += $items } } catch {} };"
            "$sw | Sort-Object DisplayName -Unique | ConvertTo-Json -Compress"
        )
        # Replace forward slashes with backslashes (PowerShell registry paths)
        ps = ps.replace("/", "\\")
        try:
            result = subprocess.run(
                ["powershell", "-NoProfile", "-NonInteractive",
                 "-ExecutionPolicy", "Bypass", "-Command", ps],
                capture_output=True, text=True, timeout=60,
                encoding="utf-8", errors="ignore"
            )
            if result.returncode != 0:
                log.warning("SoftwareTracker PS error: %s" % result.stderr[:200])
                return []
            raw = result.stdout.strip()
            if not raw:
                return []
            data = json.loads(raw)
            if isinstance(data, dict):
                data = [data]
            software = []
            seen = set()
            for item in data:
                name = (item.get("DisplayName") or "").strip()
                if not name:
                    continue
                version = (item.get("DisplayVersion") or "").strip()
                key = "%s|%s" % (name, version)
                if key in seen:
                    continue
                seen.add(key)
                raw_date = str(item.get("InstallDate") or "")
                install_date = ""
                if len(raw_date) == 8 and raw_date.isdigit():
                    install_date = "%s-%s-%s" % (raw_date[:4], raw_date[4:6], raw_date[6:8])
                software.append({
                    "name":         name,
                    "version":      version,
                    "install_date": install_date,
                    "publisher":    (item.get("Publisher") or "").strip(),
                    "size_kb":      int(item.get("EstimatedSize") or 0),
                })
            software.sort(key=lambda x: x["name"].lower())
            return software
        except json.JSONDecodeError as e:
            log.warning("SoftwareTracker JSON parse: %s" % e)
            return []
        except Exception as e:
            log.warning("SoftwareTracker PS run: %s" % e)
            return []

    def _sw_file(self):
        """Path to: installed_software_EmpName.json"""
        emp = self._tracker.emp_name
        return os.path.join(LOCAL_DIR, f"installed_software_{emp}.json")

    def _save_local(self, scan_record):
        try:
            with open(self._sw_file(), "w", encoding="utf-8") as f:
                json.dump(scan_record, f, ensure_ascii=False, indent=2)
            log.info("SoftwareTracker: saved %d apps → %s" % (scan_record["count"], os.path.basename(self._sw_file())))
        except Exception as e:
            log.warning("SoftwareTracker save local: %s" % e)

    def _upload(self, scan_record):
        try:
            mac = self._tracker._get_mac_address()
            r = requests.post(
                "%s/api/devices/software" % self._tracker.backend_url,
                json=scan_record,
                headers={"Authorization": "Bearer %s" % self._tracker.token,
                         "X-Device-Mac": mac},
                timeout=30,
            )
            if r.status_code in (200, 201):
                log.info("SoftwareTracker: uploaded %d apps to backend" % scan_record["count"])
                return True
            log.warning("SoftwareTracker upload failed: %s" % r.status_code)
            return False
        except Exception as e:
            log.debug("SoftwareTracker upload: %s" % e)
            return False

    def _scan(self):
        ist_today = (datetime.now(timezone.utc) + timedelta(hours=5.5)).strftime("%Y-%m-%d")
        log.info("SoftwareTracker: starting monthly scan (%s)" % ist_today)
        software = self._run_powershell_scan()
        if not software:
            log.warning("SoftwareTracker: no software found or scan failed")
            return
        try:
            import socket
            hostname = socket.gethostname()
        except Exception:
            hostname = "unknown"
        ist_now = (datetime.now(timezone.utc) + timedelta(hours=5.5)).strftime("%Y-%m-%dT%H:%M:%S+05:30")
        next_scan = (datetime.now() + timedelta(days=self.SCAN_INTERVAL_DAYS)).strftime("%Y-%m-%d")
        scan_record = {
            "scan_date":      ist_today,           # date of this scan (YYYY-MM-DD IST)
            "scanned_at_ist": ist_now,             # exact IST timestamp this scan ran
            "next_scan_date": next_scan,           # when the next scan will run
            "scan_interval_days": self.SCAN_INTERVAL_DAYS,
            "hostname":    hostname,
            "employee_id": self._tracker.employee_id,
            "tenant_id":   self._tracker.tenant_id,
            "count":       len(software),
            "software":    software,
        }
        self._save_local(scan_record)   # saves to activity_local/installed_software.json
        self._upload(scan_record)       # POSTs to backend → stores in DB + server disk
        self._save_scan_date(ist_today)

    def _run(self):
        time.sleep(10)   # wait for agent login/token to settle
        # On startup: re-upload existing file immediately so server stays in sync
        self._upload_if_exists()
        while True:
            try:
                if self._due_for_scan():
                    self._scan()
                else:
                    # Re-upload existing file every hour so server always has latest
                    self._upload_if_exists()
            except Exception as e:
                log.warning("SoftwareTracker run: %s" % e)
            time.sleep(3600)    # recheck every 1h

    def _upload_if_exists(self):
        """Upload the existing installed_software.json to server if it exists on disk.
        This ensures the server file is always in sync even after server/agent restarts."""
        try:
            if os.path.exists(self._sw_file()):
                existing = json.loads(open(self._sw_file(), encoding="utf-8").read())
                if existing.get("software"):
                    log.info("SoftwareTracker: re-uploading existing scan (%d apps)" % len(existing["software"]))
                    self._upload(existing)
        except Exception as e:
            log.debug("SoftwareTracker upload_if_exists: %s" % e)

    def start(self):
        threading.Thread(target=self._run, daemon=True, name="SoftwareScan").start()
        log.info("InstalledSoftwareTracker: scans every %d days" % self.SCAN_INTERVAL_DAYS)


# MAIN ACTIVITY TRACKER
# ═══════════════════════════════════════════════════════════════════════════════

class ActivityTracker:
    """
    Core activity tracker. Runs three tracking methods:
    1. psutil app scan every 3s (applications + idle detection)
    2. BrowserHistoryTracker (Chrome/Edge/Firefox history every 30s)
    3. WindowsEventLogTracker (Windows Event Log every 5min)
    All data flows through _write_jsonl() to a single daily JSONL file.
    """

    # Types that are UPSERTED (one entry per key per day, latest replaces old)
    _UPSERT_TYPES = frozenset({"application","website","browser_url","ext_url",
                                "incognito_url","browser_summary"})
    # Types that are APPENDED (each event is unique, never replaced)
    _APPEND_TYPES = frozenset({"session","download","upload"})

    def __init__(self, backend_url, token, tenant_id, employee_id):
        self.backend_url = backend_url
        self.token       = token
        self.tenant_id   = tenant_id
        self.employee_id = employee_id
        # Load employee name from config.json (saved during installation)
        # Used to name local log files: YYYY-MM-DD_EmpName.jsonl etc.
        try:
            _cfg = json.loads(open(STATE_FILE.replace("sync_state.json","config.json"),
                                   encoding="utf-8").read())
            raw_name = _cfg.get("emp_name","")
        except Exception:
            raw_name = ""
        # Safe name: letters, digits, underscore only
        self.emp_name = re.sub(r'[^a-zA-Z0-9_]', '_',
                               raw_name.strip()).strip('_') or "unknown"
        self._running    = False
        self._buf        = {}          # merge_key → record dict
        self._lock       = threading.Lock()
        self._last_sync  = None
        self._active_sec = 0
        self._idle_sec   = 0
        self._uptime_sec = 0
        self._history    = None        # BrowserHistoryTracker
        self._event_log  = None        # WindowsEventLogTracker

    # ── IST helpers ────────────────────────────────────────

    def _ist(self, dt=None):
        dt = dt or datetime.now(timezone.utc)
        return (dt + timedelta(hours=5.5)).strftime("%Y-%m-%dT%H:%M:%S+05:30")

    def _fmt_ist(self, dt):
        if not dt: return "—"
        return (dt + timedelta(hours=5.5)).strftime("%d/%m/%Y %H:%M IST")

    def _today_file(self):
        day = (datetime.now(timezone.utc) + timedelta(hours=5.5)).strftime("%Y-%m-%d")
        return os.path.join(LOCAL_DIR, f"{day}_{self.emp_name}.jsonl")

    # ── Merge key for upsert logic ─────────────────────────

    def _merge_key(self, obj):
        """Return upsert key for upsert-types, None for append-types."""
        t = obj.get("type", "")
        if t in self._UPSERT_TYPES:
            k = obj.get("url_domain") or obj.get("url") or obj.get("name", "")
            return f"{t}|{k}"
        return None

    # ── THE ONE UNIFIED FILE WRITER ────────────────────────

    def _write_jsonl(self, new_records):
        """
        Atomic read-modify-write for the daily JSONL file.
        UPSERT: latest record for a given key replaces existing.
        APPEND: always added, never removed.
        """
        if not new_records:
            return

        fp = self._today_file()
        upsert_existing = {}   # merge_key → raw JSON line
        append_existing = []   # raw lines for append-only types

        if os.path.exists(fp):
            try:
                with open(fp, "r", encoding="utf-8", errors="ignore") as f:
                    for raw in f:
                        raw = raw.strip()
                        if not raw:
                            continue
                        try:
                            obj = json.loads(raw)
                            key = self._merge_key(obj)
                            if key:
                                upsert_existing[key] = raw
                            else:
                                append_existing.append(raw)
                        except Exception:
                            append_existing.append(raw)
            except Exception as e:
                log.debug(f"_write_jsonl read: {e}")

        for rec in new_records:
            line = json.dumps(rec, ensure_ascii=False)
            key  = self._merge_key(rec)
            if key:
                upsert_existing[key] = line
            else:
                append_existing.append(line)

        all_lines = append_existing + list(upsert_existing.values())
        if not all_lines:
            return
        try:
            with open(fp, "w", encoding="utf-8") as f:
                f.write("\n".join(all_lines) + "\n")
        except Exception as e:
            log.warning(f"_write_jsonl write: {e}")

    # ── Sync state (cursor) ────────────────────────────────

    def _load_sync(self):
        try:
            if os.path.exists(STATE_FILE):
                d = json.loads(open(STATE_FILE).read())
                ts = d.get("last_sync")
                if ts:
                    return datetime.fromisoformat(ts)
        except Exception:
            pass
        return None

    def _save_sync(self, dt):
        try:
            state = {}
            if os.path.exists(STATE_FILE):
                try:
                    state = json.loads(open(STATE_FILE).read())
                except Exception:
                    pass
            state["last_sync"] = dt.isoformat()
            with open(STATE_FILE, "w") as f:
                json.dump(state, f)
        except Exception as e:
            log.debug(f"_save_sync: {e}")

    def init_sync(self):
        """Set _last_sync from backend, local file, or midnight IST."""
        def fetch():
            r = requests.get(f"{self.backend_url}/api/activity/last-sync",
                headers={"Authorization": f"Bearer {self.token}"}, timeout=8)
            if r.status_code == 200:
                ts = r.json().get("last_sync")
                if ts:
                    return datetime.fromisoformat(ts.replace("Z", "+00:00"))
            return None
        ts = with_retry(fetch, attempts=2, wait=10)
        if ts:
            self._last_sync = ts
            self._save_sync(ts)
            log.info(f"Resume backend: {self._fmt_ist(ts)}")
            return
        ts = self._load_sync()
        if ts:
            self._last_sync = ts
            log.info(f"Resume local: {self._fmt_ist(ts)}")
            return
        now = datetime.now(timezone.utc)
        ist = now + timedelta(hours=5.5)
        self._last_sync = ist.replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(hours=5.5)
        log.info("Starting from midnight IST")

    # ── In-memory buffer ───────────────────────────────────

    def _snapshot(self):
        """Clean list of buffer entries for writing/sending."""
        with self._lock:
            rows = []
            for v in self._buf.values():
                if v.get("duration_sec", 0) < POLL_S:
                    continue
                is_web = v["type"] == "website"
                rows.append({
                    "type":         v["type"],
                    "name":         v["name"],
                    "url":          v.get("url") if is_web else None,
                    "duration_sec": v["duration_sec"],
                    "idle_sec":     v.get("idle_sec", 0),
                    "recorded_at":  v["recorded_at"],
                })
        return sorted(rows, key=lambda x: x["recorded_at"])

    def _buf_to_records(self, rows):
        """Convert snapshot rows to record dicts for _write_jsonl."""
        records = []
        for r in rows:
            try:
                ist = self._ist(datetime.fromisoformat(
                    r["recorded_at"].replace("Z", "+00:00")))
            except Exception:
                ist = self._ist()
            rec = {
                "ts":   ist,
                "type": r.get("type", "application"),
                "name": r.get("name", ""),
                "dur":  r.get("duration_sec", 0),
                "idle": r.get("idle_sec", 0),
                "dur_r": fmt_dur(r.get("duration_sec", 0)),
            }
            url = r.get("url")
            if url:
                rec["url"] = url
            records.append(rec)
        return records

    def _add(self, atype, name, url, is_idle, now_ts, now_iso):
        """Add or update a record in the in-memory buffer."""
        url_domain = _extract_domain(url) if url else None
        key = f"{atype}|{url_domain or name}"
        with self._lock:
            if key in self._buf:
                e = self._buf[key]
                e["duration_sec"] += POLL_S
                if is_idle:
                    e["idle_sec"] = e.get("idle_sec", 0) + POLL_S
            else:
                self._buf[key] = {
                    "type":         atype,
                    "name":         url_domain if atype in ("website", "browser_url") else name,
                    "url":          url,
                    "duration_sec": POLL_S,
                    "idle_sec":     POLL_S if is_idle else 0,
                    "recorded_at":  now_iso,
                }

    # ── Sync (upload to backend) ───────────────────────────

    def _do_sync(self):
        """
        Every-2-hour sync.
        LOCAL FILE IS WRITTEN FIRST regardless of backend availability.
        Then uploads only the delta since last_sync to backend (not full resend).
        If backend is offline: local file is already up to date; next sync sends the gap.
        """
        sync_start = self._last_sync
        sync_end   = datetime.now(timezone.utc)
        rows = self._snapshot()

        # 1. ALWAYS write to local JSONL file first (even if backend is offline)
        #    This ensures local file is always current
        if rows:
            self._write_jsonl(self._buf_to_records(rows))
            with self._lock:
                self._buf.clear()
            log.debug(f"Local JSONL updated: {len(rows)} records written")

        # 2. Convert last_sync to IST string for delta filtering
        #    since_ts = the last time backend was successfully reached
        since_ts_ist = None
        if sync_start:
            ist_sync_start = sync_start + timedelta(hours=5.5)
            since_ts_ist = ist_sync_start.strftime("%Y-%m-%dT%H:%M:%S+05:30")
            log.info(
                f"Delta sync: sending records since {since_ts_ist[:19]} IST "
                f"(~{round((sync_end-sync_start).total_seconds()/3600,1)}h window)"
            )

        # 3. Upload ONLY new records since last sync (incremental / delta)
        upload_ok = False
        try:
            self._upload_jsonl_files(since_ts=since_ts_ist)
            upload_ok = True
        except Exception as ue:
            log.debug(f"JSONL upload error: {ue}")

        # 4. POST activity summary to backend
        def send():
            return requests.post(
                f"{self.backend_url}/api/activity/report",
                json={
                    "sync_from":  sync_start.isoformat() if sync_start else None,
                    "sync_to":    sync_end.isoformat(),
                    "active_sec": self._active_sec,
                    "idle_sec":   self._idle_sec,
                    "uptime_sec": self._uptime_sec,
                },
                headers={"Authorization": f"Bearer {self.token}"},
                timeout=15,
            )
        result = with_retry(send)
        if result and result.status_code in (200, 201):
            self._last_sync = sync_end
            self._save_sync(sync_end)
            # Reset session counters after successful sync
            self._active_sec = self._idle_sec = self._uptime_sec = 0
            log.info(f"✅ Sync OK: {len(rows)} records | next window starts {sync_end.strftime('%H:%M')} UTC")
        else:
            log.warning(
                "⚠️ Backend unreachable — local file updated, will retry next cycle. "
                "Delta will be sent on next successful sync."
            )

    def _upload_jsonl_files(self, since_ts=None):
        """
        Upload JSONL activity files to backend — DELTA/INCREMENTAL sync.
        since_ts: IST timestamp string or None (full sync).
        Only sends lines with ts >= since_ts. Local file always stays complete.
        """
        ist_now   = (datetime.now(timezone.utc) + timedelta(hours=5.5))
        ist_today = ist_now.strftime("%Y-%m-%d")
        ist_yest  = (ist_now - timedelta(days=1)).strftime("%Y-%m-%d")

        state_key = "last_full_upload_date"
        try:
            state = json.loads(open(STATE_FILE).read()) if os.path.exists(STATE_FILE) else {}
        except Exception:
            state = {}

        need_full = state.get(state_key) != ist_today or since_ts is None
        if need_full:
            files = sorted(glob.glob(os.path.join(LOCAL_DIR, f"*_{self.emp_name}.jsonl")))
            files = [f for f in files if "_events" not in os.path.basename(f)]
        else:
            files = []
            for date in [ist_today, ist_yest]:
                fp = os.path.join(LOCAL_DIR, f"{date}_{self.emp_name}.jsonl")
                if os.path.exists(fp):
                    files.append(fp)

        uploaded = 0
        total_sent = 0

        for fp in files:
            date = os.path.basename(fp).replace(".jsonl","").split("_")[0]
            try:
                raw_data = open(fp, "r", encoding="utf-8", errors="ignore").read()
                if not raw_data.strip():
                    continue

                if since_ts:
                    # Delta: only lines with ts >= since_ts
                    kept = []
                    for ln in raw_data.splitlines():
                        ln = ln.strip()
                        if not ln:
                            continue
                        try:
                            obj = json.loads(ln)
                            if obj.get("ts","") >= since_ts:
                                kept.append(ln)
                        except Exception:
                            pass
                    if not kept:
                        log.debug("Delta sync: %s no new records since %s" % (date, since_ts[:19]))
                        continue
                    send_content = "\n".join(kept) + "\n"
                    log.info("Delta sync: %s — %d records since %s" % (date, len(kept), since_ts[:19]))
                else:
                    send_content = raw_data
                    kept = raw_data.splitlines()

                mac = self._get_mac_address()
                r = requests.post(
                    "%s/api/logs/upload" % self.backend_url,
                    json={"date": date, "content": send_content,
                          "mac_address": mac, "is_delta": bool(since_ts)},
                    headers={"Authorization": "Bearer %s" % self.token,
                             "X-Device-Mac": mac},
                    timeout=30,
                )
                if r.status_code in (200, 201):
                    uploaded += 1
                    total_sent += len(kept)
                    log.debug("Uploaded: %s.jsonl" % date)
                else:
                    log.warning("Upload failed %s: %s" % (date, r.status_code))
            except Exception as e:
                log.debug("Upload error %s: %s" % (date, e))

        if uploaded > 0:
            log.info("JSONL sync: %d files, %d records sent" % (uploaded, total_sent))
            if need_full:
                try:
                    state[state_key] = ist_today
                    with open(STATE_FILE, "w") as f:
                        json.dump(state, f)
                except Exception:
                    pass

    def _upload_one(self, fp, date):
        """Upload a single JSONL file. Returns True on success."""
        try:
            content = open(fp, "r", encoding="utf-8", errors="ignore").read()
            if not content.strip():
                return True
            mac = self._get_mac_address()
            r = requests.post(
                f"{self.backend_url}/api/logs/upload",
                json={"date": date, "content": content, "mac_address": mac},
                headers={"Authorization": f"Bearer {self.token}",
                         "X-Device-Mac": mac},
                timeout=30,
            )
            return r.status_code in (200, 201)
        except Exception as e:
            log.debug(f"_upload_one {date}: {e}")
            return False

    def _upload_log(self):
        """Upload today's JSONL file immediately."""
        ist_today = (datetime.now(timezone.utc) + timedelta(hours=5.5)).strftime("%Y-%m-%d")
        fp = os.path.join(LOCAL_DIR, f"{ist_today}_{self.emp_name}.jsonl")
        if os.path.exists(fp):
            self._upload_one(fp, ist_today)

    def _upload_all_logs(self):
        """Upload all historical JSONL files (called once on startup)."""
        files = sorted(glob.glob(os.path.join(LOCAL_DIR, "*.jsonl")))
        files = [f for f in files if "_events" not in os.path.basename(f)]
        log.info(f"Startup sync: {len(files)} JSONL files to upload")
        for fp in files:
            # Extract pure date (YYYY-MM-DD) from YYYY-MM-DD_EmpName.jsonl
            date = os.path.basename(fp).replace(".jsonl", "").split("_")[0]
            self._upload_one(fp, date)

    # ── Session events ─────────────────────────────────────

    def _get_os_boot_time(self):
        """Get actual OS boot time from Windows."""
        try:
            import psutil
            boot_epoch = psutil.boot_time()
            return datetime.fromtimestamp(boot_epoch, tz=timezone.utc)
        except Exception:
            return datetime.now(timezone.utc)

    def _get_mac_address(self):
        """Get this machine's MAC address."""
        try:
            import uuid
            mac_int = uuid.getnode()
            mac = ":".join(f"{(mac_int >> (8*i)) & 0xff:02x}" for i in range(5, -1, -1))
            return mac
        except Exception:
            return "00:00:00:00:00:00"

    def _login(self, event_name="Laptop Started"):
        """Called on boot — opens a session segment on the backend.
        NOTE: Does NOT write to activity JSONL — that file captures
        applications and browser history only, not session events.
        Session events are handled by WindowsEventLogTracker."""
        boot_time = self._get_os_boot_time()
        boot_ist  = self._ist(boot_time)
        log.info(f"Login: {event_name} at {boot_ist}")
        def send():
            return requests.post(
                f"{self.backend_url}/api/sessions/login",
                json={"boot_time": boot_ist, "event_name": event_name},
                headers={"Authorization": f"Bearer {self.token}"},
                timeout=8,
            )
        with_retry(send, attempts=2, wait=10)

    def _logout(self, event_name="Laptop Shutdown"):
        """Called on shutdown — closes session segment on the backend."""
        now_ist = self._ist()
        log.info(f"Logout: {event_name} at {now_ist}")
        # Final flush of activity buffer
        rows = self._snapshot()
        if rows:
            self._write_jsonl(self._buf_to_records(rows))
        self._upload_log()
        try:
            requests.post(
                f"{self.backend_url}/api/sessions/active",
                json={
                    "active_sec": self._active_sec,
                    "idle_sec":   self._idle_sec,
                    "uptime_sec": self._uptime_sec,
                    "seg_active": self._active_sec,
                    "seg_idle":   self._idle_sec,
                },
                headers={"Authorization": f"Bearer {self.token}"},
                timeout=8,
            )
            requests.post(
                f"{self.backend_url}/api/sessions/logout",
                json={
                    "shutdown_time": now_ist,
                    "event_name":    event_name,
                    "seg_active":    self._active_sec,
                    "seg_idle":      self._idle_sec,
                },
                headers={"Authorization": f"Bearer {self.token}"},
                timeout=8,
            )
        except Exception as e:
            log.debug(f"Logout POST: {e}")

    # ── Main poll loop ──────────────────────────────────────

    def _poll(self):
        """
        Core 3-second loop:
        - Checks keyboard/mouse idle time (GetLastInputInfo)
        - Scans running applications (psutil)
        - Updates _active_sec / _idle_sec / _uptime_sec
        - Handles midnight IST rollover (new day = new JSONL file)
        """
        last_day = (datetime.now(timezone.utc) + timedelta(hours=5.5)).strftime("%Y-%m-%d")

        while self._running:
            idle = get_idle_seconds()
            is_idle = idle >= IDLE_THRESHOLD_SEC

            # Time counters
            if is_idle:
                self._idle_sec   += POLL_S
            else:
                self._active_sec += POLL_S
            self._uptime_sec += POLL_S

            # App scan
            try:
                apps = get_running_apps()
                title = get_active_title()
                now_ts  = datetime.now(timezone.utc)
                now_iso = now_ts.isoformat()
                for app_name in apps:
                    self._add("application", app_name, None, is_idle, now_ts, now_iso)
                if title:
                    domain = _extract_domain(title)
                    if domain:
                        self._add("website", domain, domain, is_idle, now_ts, now_iso)
            except Exception as e:
                log.debug(f"Poll scan: {e}")

            # Midnight IST rollover
            cur_day = (datetime.now(timezone.utc) + timedelta(hours=5.5)).strftime("%Y-%m-%d")
            if cur_day != last_day:
                log.info(f"Midnight rollover: {last_day} → {cur_day}")
                rows = self._snapshot()
                if rows:
                    self._write_jsonl(self._buf_to_records(rows))
                    with self._lock:
                        self._buf.clear()
                self._login("Session Continued (Overnight)")
                self._active_sec = 0
                self._idle_sec   = 0
                self._uptime_sec = 0
                last_day = cur_day

            time.sleep(POLL_S)

    # ── Background threads ─────────────────────────────────

    def _flush(self):
        """
        Flush in-memory buffer to local JSONL every 60s.
        LOCAL WRITE HAPPENS ALWAYS — even when backend is offline.
        This is the primary data store. Backend receives deltas every 2h.
        """
        while self._running:
            time.sleep(LOCAL_FLUSH_S)
            if not self._running:
                break
            try:
                rows = self._snapshot()
                if rows:
                    self._write_jsonl(self._buf_to_records(rows))
                    with self._lock:
                        self._buf.clear()
                    log.debug(f"Local flush: {len(rows)} records written")
            except Exception as e:
                log.debug(f"Flush: {e}")

    def _sync_loop(self):
        """
        Delta sync to backend every 2 hours from laptop start time.
        Sends ONLY records since last successful sync — never resends old data.
        If backend offline: local file already has full data; next sync sends the gap.
        """
        time.sleep(SYNC_INTERVAL_S)
        while self._running:
            try:
                self._do_sync()
                self._upload_log()
            except Exception as e:
                log.warning(f"Sync loop: {e}")
            time.sleep(SYNC_INTERVAL_S)

    def _heartbeat(self):
        """POST active/idle delta to backend every 5 minutes."""
        last_active = 0
        last_idle   = 0
        while self._running:
            time.sleep(HEARTBEAT_S)
            if not self._running:
                break
            try:
                delta_active = self._active_sec - last_active
                delta_idle   = self._idle_sec   - last_idle
                last_active  = self._active_sec
                last_idle    = self._idle_sec
                requests.post(
                    f"{self.backend_url}/api/sessions/active",
                    json={
                        "active_sec": delta_active,
                        "idle_sec":   delta_idle,
                        "uptime_sec": HEARTBEAT_S,
                        "seg_active": self._active_sec,
                        "seg_idle":   self._idle_sec,
                    },
                    headers={"Authorization": f"Bearer {self.token}"},
                    timeout=8,
                )
                requests.post(
                    f"{self.backend_url}/api/devices/heartbeat",
                    json={
                        "active_sec":  delta_active,
                        "idle_sec":    delta_idle,
                        "mac_address": self._get_mac_address(),
                    },
                    headers={"Authorization": f"Bearer {self.token}"},
                    timeout=8,
                )
            except Exception as e:
                log.debug(f"Heartbeat: {e}")

    # ── Lifecycle ───────────────────────────────────────────

    def _cleanup_old_event_files(self):
        """Delete old per-date *_events.jsonl files left over from previous versions.
        They are replaced by the single laptop_events.jsonl file."""
        try:
            import glob as _glob
            old_files = _glob.glob(os.path.join(LOCAL_DIR, "*_events.jsonl"))
            # Keep only laptop_events.jsonl, delete all YYYY-MM-DD_events.jsonl
            for f in old_files:
                bname = os.path.basename(f)
                if bname != "laptop_events.jsonl":
                    try:
                        os.remove(f)
                        log.info(f"Removed old events file: {bname}")
                    except Exception:
                        pass
        except Exception as e:
            log.debug(f"Cleanup old event files: {e}")

    def start(self):
        self._running = True
        # Clean up old per-date *_events.jsonl files (replaced by single laptop_events.jsonl)
        self._cleanup_old_event_files()
        self.init_sync()
        self._login("Laptop Started")
        # Start sub-trackers
        self._history = BrowserHistoryTracker(self)
        self._history.start()
        self._event_log = WindowsEventLogTracker(self)
        self._event_log.start()
        self._software = InstalledSoftwareTracker(self)
        self._software.start()
        # Start threads
        threading.Thread(target=self._poll,       daemon=True, name="Poll").start()
        threading.Thread(target=self._flush,      daemon=True, name="Flush").start()
        threading.Thread(target=self._sync_loop,  daemon=True, name="Sync").start()
        threading.Thread(target=self._heartbeat,  daemon=True, name="HB").start()
        threading.Thread(target=self._upload_all_logs, daemon=True, name="StartupSync").start()
        log.info(f"ActivityTracker started — idle threshold {IDLE_THRESHOLD_SEC//60}min")

    def stop(self):
        self._running = False
        if self._history:   self._history.stop()
        if self._event_log: self._event_log.stop()
        self._logout("Laptop Shutdown")

