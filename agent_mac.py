"""
Mediakart Agent for macOS v1.0
================================
Silent background agent for MacBook/Mac devices.
Installed as a LaunchDaemon — starts automatically on boot.

Features:
  - Website blocking via /etc/hosts
  - 30-minute policy sync with smart comparison
  - Activity tracking (apps + websites)
  - Idle detection (no keyboard/mouse ≥ 4 minutes)
  - Incremental 2-hour sync to backend
  - Local JSONL log backup
  - Session login/logout tracking
  - Retry logic: 5-min retry × 3, then wait for next 2h window
  - Reports OS type = macOS to backend
"""

import os
import re
import sys
import json
import time
import socket
import signal
import logging
import threading
import subprocess
import requests
import auto_updater
from datetime import datetime, timezone, timedelta
from pathlib import Path

CONFIG_DIR   = Path.home() / 'Library' / 'Application Support' / 'Mediakart'
CONFIG_FILE  = CONFIG_DIR / 'config.json'
LOG_FILE     = CONFIG_DIR / 'agent.log'
LOCAL_DIR    = CONFIG_DIR / 'activity_local'
STATE_FILE   = CONFIG_DIR / 'sync_state.json'
HOSTS_PATH   = '/etc/hosts'
MARKER_START = '# === MEDIAKART MANAGED BLOCK - DO NOT EDIT ==='
MARKER_END   = '# === END MEDIAKART MANAGED BLOCK ==='

CONFIG_DIR.mkdir(parents=True, exist_ok=True)
LOCAL_DIR.mkdir(parents=True, exist_ok=True)

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s [%(levelname)s] %(message)s',
    handlers=[
        logging.FileHandler(str(LOG_FILE), encoding='utf-8'),
        logging.StreamHandler(sys.stdout)
    ]
)
log = logging.getLogger('MediakartAgent')

IDLE_THRESHOLD_SEC = 240  # 4 minutes = idle
SYNC_HOURS         = 2
RETRY_ATTEMPTS     = 3
RETRY_WAIT_SEC     = 300  # 5 minutes between retries


# ── Config ─────────────────────────────────────────────────
def load_config():
    if not CONFIG_FILE.exists():
        log.error('Config not found. Run installer_mac.py first.')
        sys.exit(1)
    return json.loads(CONFIG_FILE.read_text())


# ── Hosts file ──────────────────────────────────────────────
def get_hosts_mtime():
    try:
        return datetime.fromtimestamp(os.path.getmtime(HOSTS_PATH), tz=timezone.utc).isoformat()
    except Exception:
        return None


def apply_policy(blocked_urls, allowed_urls=None, temp_allowed=None):
    allowed_urls = allowed_urls or []
    temp_allowed = temp_allowed or []
    try:
        content = Path(HOSTS_PATH).read_text(encoding='utf-8')
    except Exception as e:
        log.error(f'Cannot read hosts: {e}')
        return False

    if MARKER_START in content:
        before = content.split(MARKER_START)[0].rstrip()
        after  = content.split(MARKER_END)[-1].lstrip('\n') if MARKER_END in content else ''
        content = before + '\n' + after

    skip  = set(temp_allowed) | set(allowed_urls)
    lines = ['\n', MARKER_START]
    count = 0
    for d in blocked_urls:
        if d and d not in skip:
            clean = d.replace('https://','').replace('http://','').strip('/').lower()
            lines += [f'127.0.0.1 {clean}', f'127.0.0.1 www.{clean}']
            count += 1
    lines.append(MARKER_END)
    lines.append('')

    try:
        # macOS requires sudo for /etc/hosts — agent runs as root via LaunchDaemon
        tmp = Path('/tmp/mk_hosts_tmp')
        tmp.write_text(content.rstrip() + '\n'.join(lines))
        subprocess.run(['cp', str(tmp), HOSTS_PATH], check=True)
        subprocess.run(['dscacheutil', '-flushcache'], capture_output=True)
        subprocess.run(['killall', '-HUP', 'mDNSResponder'], capture_output=True)
        log.info(f'✅ Policy applied — {count} domains blocked (macOS)')
        return True
    except Exception as e:
        log.error(f'Hosts write error: {e}')
        return False


# ── Idle detection (macOS) ──────────────────────────────────
def get_idle_seconds():
    """
    Returns seconds since last keyboard/mouse input on macOS.
    Uses `ioreg` to query HID idle time.
    """
    try:
        result = subprocess.run(
            ['ioreg', '-c', 'IOHIDSystem'],
            capture_output=True, text=True, timeout=5
        )
        for line in result.stdout.splitlines():
            if 'HIDIdleTime' in line:
                ns = int(re.search(r'=\s*(\d+)', line).group(1))
                return ns // 1_000_000_000  # nanoseconds → seconds
    except Exception:
        pass
    return 0


# ── Active window (macOS) ────────────────────────────────────
def get_active_app():
    """Returns (app_name, window_title) using AppleScript."""
    try:
        script = '''
        tell application "System Events"
            set frontApp to first application process whose frontmost is true
            set appName to name of frontApp
        end tell
        return appName
        '''
        result = subprocess.run(
            ['osascript', '-e', script],
            capture_output=True, text=True, timeout=5
        )
        app = result.stdout.strip()
        return app, app
    except Exception:
        return None, None


BROWSER_APPS = {'Google Chrome', 'Safari', 'Firefox', 'Brave Browser', 'Microsoft Edge', 'Opera'}
APP_IGNORE   = {'loginwindow', 'Dock', 'Finder', 'SystemUIServer', 'WindowServer', '',
                'ControlStrip', 'NotificationCenter', 'AirPlayUIAgent', 'Spotlight'}


def get_browser_url(app_name):
    """Extract current URL from browser via AppleScript."""
    scripts = {
        'Google Chrome': 'tell application "Google Chrome" to return URL of active tab of front window',
        'Safari':        'tell application "Safari" to return URL of current tab of front window',
        'Firefox':       None,  # Firefox doesn't expose URL via AppleScript easily
        'Brave Browser': 'tell application "Brave Browser" to return URL of active tab of front window',
        'Microsoft Edge':'tell application "Microsoft Edge" to return URL of active tab of front window',
    }
    script = scripts.get(app_name)
    if not script:
        return None
    try:
        r = subprocess.run(['osascript', '-e', script], capture_output=True, text=True, timeout=3)
        url = r.stdout.strip()
        if url and url.startswith('http'):
            from urllib.parse import urlparse
            return urlparse(url).netloc.replace('www.','')
    except Exception:
        pass
    return None


# ── Retry wrapper ────────────────────────────────────────────
def with_retry(fn, attempts=RETRY_ATTEMPTS, wait=RETRY_WAIT_SEC):
    """
    Call fn() up to `attempts` times, waiting `wait` seconds between retries.
    If all fail, return None. Next attempt is at the regular 2h sync window.
    """
    for i in range(attempts):
        try:
            return fn()
        except requests.exceptions.ConnectionError:
            if i < attempts - 1:
                log.warning(f'Backend offline — retry {i+2}/{attempts} in {wait//60}min')
                time.sleep(wait)
            else:
                log.warning(f'Backend unreachable after {attempts} attempts — will retry at next 2h window')
                return None
        except Exception as e:
            log.debug(f'Request error: {e}')
            return None


# ══════════════════════════════════════════════════════════════
# BROWSER HISTORY TRACKER — macOS
# Reads Safari, Chrome, Edge, Firefox history DBs
# Same architecture as Windows version
# ══════════════════════════════════════════════════════════════

import sqlite3, shutil
from urllib.parse import urlparse

_CHROME_EPOCH_DELTA = 11644473600
_MIN_VISIT_SEC      = 2
_IGNORE_DOMAINS = {
    "doubleclick.net","googlesyndication.com","googletagmanager.com",
    "google-analytics.com","scorecardresearch.com","omtrdc.net",
}

def _extract_domain_mac(url):
    if not url: return None
    try:
        p = urlparse(url)
        if p.scheme not in ("http","https"): return None
        d = p.netloc.lower().replace("www.","")
        return d if d and d not in _IGNORE_DOMAINS else None
    except: return None

def _chrome_ts_to_ist(chrome_ts):
    unix = (chrome_ts / 1_000_000) - _CHROME_EPOCH_DELTA
    from datetime import datetime, timezone, timedelta
    dt = datetime.fromtimestamp(unix, tz=timezone.utc) + timedelta(hours=5.5)
    return dt.strftime("%Y-%m-%dT%H:%M:%S+05:30")

def _find_history_dbs_mac():
    """Find Chrome/Edge/Safari/Firefox history DBs on macOS."""
    dbs = []
    home = Path.home()
    # Chromium-based
    for browser, rel in [
        ("Chrome", home/"Library"/"Application Support"/"Google"/"Chrome"),
        ("Edge",   home/"Library"/"Application Support"/"Microsoft Edge"),
        ("Brave",  home/"Library"/"Application Support"/"BraveSoftware"/"Brave-Browser"),
    ]:
        base = rel / "Default" / "History"
        if base.is_file():
            dbs.append((browser, str(base)))
        # Also check other profiles
        if (rel/"User Data").is_dir():
            for profile in (rel/"User Data").iterdir():
                db = profile/"History"
                if db.is_file() and str(db) not in [d[1] for d in dbs]:
                    dbs.append((browser, str(db)))
    # Safari
    safari_db = home/"Library"/"Safari"/"History.db"
    if safari_db.is_file():
        dbs.append(("Safari", str(safari_db)))
    # Firefox
    ff_base = home/"Library"/"Application Support"/"Firefox"/"Profiles"
    if ff_base.is_dir():
        for profile in ff_base.iterdir():
            db = profile/"places.sqlite"
            if db.is_file():
                dbs.append(("Firefox", str(db)))
    return dbs

def _read_chromium_db_mac(db_path, last_vt):
    tmp = f"/tmp/mk_hist_{os.getpid()}.db"
    visits, max_vt = [], last_vt
    try:
        shutil.copy2(db_path, tmp)
        conn = sqlite3.connect(tmp); conn.row_factory = sqlite3.Row; cur = conn.cursor()
        cur.execute("PRAGMA table_info(visits)")
        cols = {r["name"] for r in cur.fetchall()}
        has_dur = "duration" in cols
        q = ("""SELECT v.visit_time, v.duration, u.url, u.title
               FROM visits v JOIN urls u ON v.url=u.id
               WHERE v.visit_time > ? AND v.duration > 0 ORDER BY v.visit_time"""
             if has_dur else
             """SELECT v.visit_time, 0 AS duration, u.url, u.title
               FROM visits v JOIN urls u ON v.url=u.id
               WHERE v.visit_time > ? ORDER BY v.visit_time""")
        cur.execute(q, (last_vt,)); rows = cur.fetchall(); conn.close()
        for i, row in enumerate(rows):
            vt = row["visit_time"]; dur_us = row["duration"]
            if dur_us == 0 and i+1 < len(rows):
                dur_us = min(rows[i+1]["visit_time"]-vt, 30*60*1_000_000)
            dur_sec = max(0, dur_us//1_000_000)
            if dur_sec < _MIN_VISIT_SEC: continue
            domain = _extract_domain_mac(row["url"])
            if not domain: continue
            visits.append({"visit_time":vt,"url":row["url"],"domain":domain,
                           "title":(row["title"]or"")[:200],"dur_sec":int(dur_sec),
                           "ts":_chrome_ts_to_ist(vt)})
            if vt > max_vt: max_vt = vt
    except Exception as e:
        log.debug(f"chromium_db_mac: {e}")
    finally:
        try: os.remove(tmp)
        except: pass
    return visits, max_vt

def _read_safari_db(db_path, last_vt):
    """Read Safari History.db. Safari uses a different schema than Chromium/Firefox."""
    tmp = f"/tmp/mk_safari_{os.getpid()}.db"
    visits, max_vt = [], last_vt
    try:
        shutil.copy2(db_path, tmp)
        conn = sqlite3.connect(tmp); conn.row_factory = sqlite3.Row; cur = conn.cursor()
        # Safari schema: history_items, history_visits
        cur.execute("""
            SELECT hv.visit_time, hi.url, hi.title,
                   COALESCE(hv.duration, 0) as duration
            FROM history_visits hv JOIN history_items hi ON hv.history_item=hi.id
            WHERE hv.visit_time > ?
            ORDER BY hv.visit_time ASC
        """, (last_vt,))
        rows = cur.fetchall(); conn.close()
        for i, row in enumerate(rows):
            vt = row["visit_time"]  # Safari uses Unix timestamp (seconds since 2001-01-01)
            # Safari epoch: Jan 1, 2001
            unix_ts = vt + 978307200  # seconds from 1970 to 2001
            from datetime import datetime, timezone, timedelta
            ist = (datetime.fromtimestamp(unix_ts, tz=timezone.utc) +
                   timedelta(hours=5.5)).strftime("%Y-%m-%dT%H:%M:%S+05:30")
            dur_sec = int(row["duration"] or 0)
            if dur_sec == 0 and i+1 < len(rows):
                dur_sec = min(int(rows[i+1]["visit_time"]-vt), 1800)
            if dur_sec < _MIN_VISIT_SEC: continue
            domain = _extract_domain_mac(row["url"])
            if not domain: continue
            visits.append({"visit_time":vt,"url":row["url"],"domain":domain,
                           "title":(row["title"]or"")[:200],"dur_sec":dur_sec,"ts":ist})
            if vt > max_vt: max_vt = vt
    except Exception as e:
        log.debug(f"safari_db: {e}")
    finally:
        try: os.remove(tmp)
        except: pass
    return visits, max_vt

def _read_firefox_db_mac(db_path, last_vt):
    tmp = f"/tmp/mk_ff_{os.getpid()}.db"
    visits, max_vt = [], last_vt
    try:
        shutil.copy2(db_path, tmp)
        conn = sqlite3.connect(tmp); conn.row_factory = sqlite3.Row; cur = conn.cursor()
        cur.execute("""SELECT h.visit_date, p.url, p.title
                      FROM moz_historyvisits h JOIN moz_places p ON h.place_id=p.id
                      WHERE h.visit_date > ? ORDER BY h.visit_date""", (last_vt,))
        rows = cur.fetchall(); conn.close()
        from datetime import datetime, timezone, timedelta
        for i, row in enumerate(rows):
            vt = row["visit_date"]
            dur_sec = min((rows[i+1]["visit_date"]-vt)//1_000_000, 1800) if i+1<len(rows) else 30
            if dur_sec < _MIN_VISIT_SEC: continue
            domain = _extract_domain_mac(row["url"])
            if not domain: continue
            ist = (datetime.fromtimestamp(vt/1_000_000, tz=timezone.utc)+
                   timedelta(hours=5.5)).strftime("%Y-%m-%dT%H:%M:%S+05:30")
            visits.append({"visit_time":vt,"url":row["url"],"domain":domain,
                           "title":(row["title"]or"")[:200],"dur_sec":int(dur_sec),"ts":ist})
            if vt > max_vt: max_vt = vt
    except Exception as e:
        log.debug(f"firefox_db_mac: {e}")
    finally:
        try: os.remove(tmp)
        except: pass
    return visits, max_vt


class BrowserHistoryTrackerMac:
    """Polls Safari/Chrome/Edge/Firefox history DBs every 30s on macOS."""
    POLL_S = 30

    def __init__(self, tracker):
        self._tracker    = tracker
        self._running    = False
        self._state      = {}
        self._day_totals = {}
        self._lock       = threading.Lock()
        self._today      = self._get_today()

    def _get_today(self):
        from datetime import datetime, timezone, timedelta
        return (datetime.now(timezone.utc)+timedelta(hours=5.5)).strftime("%Y-%m-%d")

    def _check_rollover(self):
        today = self._get_today()
        if today != self._today:
            with self._lock: self._day_totals.clear()
            self._today = today

    def _poll(self):
        self._check_rollover()
        dbs = _find_history_dbs_mac()
        new_count = 0
        for browser, db_path in dbs:
            last_vt = self._state.get(db_path, 0)
            try:
                if browser == "Safari":
                    visits, max_vt = _read_safari_db(db_path, last_vt)
                elif browser == "Firefox":
                    visits, max_vt = _read_firefox_db_mac(db_path, last_vt)
                else:
                    visits, max_vt = _read_chromium_db_mac(db_path, last_vt)
            except Exception as e:
                log.debug(f"BrowserHistory {browser}: {e}"); continue
            if max_vt > last_vt: self._state[db_path] = max_vt
            for v in visits:
                domain = v["domain"]
                with self._lock:
                    if domain in self._day_totals:
                        e = self._day_totals[domain]
                        e["dur_sec"] += v["dur_sec"]; e["visits"] = e.get("visits",1)+1
                        if len(v["title"]) > len(e.get("title","")): e["title"] = v["title"]
                        e["url"] = v["url"]
                    else:
                        self._day_totals[domain] = {"domain":domain,"url":v["url"],
                            "title":v["title"],"dur_sec":v["dur_sec"],"browser":browser,
                            "first_seen":v["ts"],"visits":1}
                new_count += 1
        if new_count:
            self._flush()
            log.info(f"BrowserHistory: {new_count} new visits, {len(self._day_totals)} domains")

    def _flush(self):
        from datetime import datetime, timezone, timedelta
        with self._lock: totals = dict(self._day_totals)
        if not totals: return
        def fmt(s):
            s=int(s or 0)
            if s<60: return f"{s}s"
            if s<3600: return f"{s//60}m {s%60}s"
            return f"{s//3600}h {(s%3600)//60}m"
        records = []
        for domain, d in totals.items():
            records.append({"ts":d["first_seen"],"type":"browser_url","name":domain,
                "url":d["url"],"url_domain":domain,"title":d.get("title",domain)[:150],
                "dur":d["dur_sec"],"dur_r":fmt(d["dur_sec"]),"browser":d.get("browser","Safari"),
                "visits":d.get("visits",1),"source":"history"})
        self._tracker._write_jsonl(records)

    def _loop(self):
        time.sleep(5)
        while self._running:
            try: self._poll()
            except Exception as e: log.warning(f"BrowserHistory loop: {e}")
            time.sleep(self.POLL_S)

    def start(self):
        self._running = True
        threading.Thread(target=self._loop, daemon=True, name="BrowserHistory").start()
        log.info("BrowserHistory tracker started (Safari/Chrome/Edge/Firefox)")

    def stop(self): self._running = False


# ── Activity Tracker (macOS v2.0 — full parity with Windows v11) ───────────
class ActivityTracker:

    _UPSERT_TYPES = frozenset({"application","website","browser_url","ext_url"})
    _APPEND_TYPES = frozenset({"session","download","upload"})

    def __init__(self, backend_url, token, tenant_id, employee_id):
        self.backend_url = backend_url
        self.token       = token
        self.tenant_id   = tenant_id
        self.employee_id = employee_id
        self._running    = False
        self._buf        = {}
        self._lock       = threading.Lock()
        self._last_sync  = None
        self._active_sec = self._idle_sec = self._uptime_sec = 0
        self._history    = None

    def _ist(self, dt=None):
        from datetime import datetime, timezone, timedelta
        dt = dt or datetime.now(timezone.utc)
        return (dt+timedelta(hours=5.5)).strftime("%Y-%m-%dT%H:%M:%S+05:30")

    def _fmt_ist(self, dt):
        from datetime import timedelta
        if not dt: return "—"
        return (dt+timedelta(hours=5.5)).strftime("%d/%m/%Y %H:%M IST")

    def _today_file(self):
        from datetime import datetime, timezone, timedelta
        day = (datetime.now(timezone.utc)+timedelta(hours=5.5)).strftime("%Y-%m-%d")
        return LOCAL_DIR / f"{day}.jsonl"

    def _merge_key(self, obj):
        t = obj.get("type","")
        if t in self._UPSERT_TYPES:
            k = obj.get("url_domain") or obj.get("url") or obj.get("name","")
            return f"{t}|{k}"
        return None

    def _write_jsonl(self, new_records):
        """Unified atomic read-modify-write. One entry per type+domain per day."""
        if not new_records: return
        fp = self._today_file()
        existing     = {}
        append_lines = []
        if fp.exists():
            try:
                for raw in fp.read_text(encoding="utf-8",errors="ignore").splitlines():
                    raw = raw.strip()
                    if not raw: continue
                    try:
                        obj = json.loads(raw)
                        key = self._merge_key(obj)
                        if key: existing[key] = raw
                        else:   append_lines.append(raw)
                    except: append_lines.append(raw)
            except Exception as e: log.debug(f"write_jsonl read: {e}")
        for rec in new_records:
            line = json.dumps(rec, ensure_ascii=False)
            key  = self._merge_key(rec)
            if key: existing[key] = line
            else:   append_lines.append(line)
        all_lines = append_lines + list(existing.values())
        if not all_lines: return
        try:
                _sep = "\n"
                fp.write_text(_sep.join(all_lines)+_sep, encoding="utf-8")
        except Exception as e: log.warning(f"write_jsonl write: {e}")

    def _upload_log(self):
        """Upload today's JSONL to backend (saves to Azure + feeds dashboard DB)."""
        try:
            fp = self._today_file()
            if not fp.exists(): return
            from datetime import datetime, timezone, timedelta
            date = (datetime.now(timezone.utc)+timedelta(hours=5.5)).strftime("%Y-%m-%d")
            content = fp.read_text(encoding="utf-8",errors="ignore")
            if not content.strip(): return
            r = requests.post(f"{self.backend_url}/api/logs/upload",
                json={"date":date,"content":content},
                headers={"Authorization":f"Bearer {self.token}"},timeout=30)
            if r.status_code==200:
                d=r.json(); log.info(f"Log sync: {d.get('file','?')} → {d.get('upserted',0)} entries")
        except Exception as e: log.debug(f"Log upload: {e}")

    def _load_last_sync(self):
        try:
            if STATE_FILE.exists():
                d=json.loads(STATE_FILE.read_text()); ts=d.get("last_sync")
                if ts: return datetime.fromisoformat(ts)
        except: pass
        return None

    def _save_last_sync(self, dt):
        try: STATE_FILE.write_text(json.dumps({"last_sync":dt.isoformat(),"employee_id":self.employee_id}))
        except: pass

    def initialize_sync_state(self):
        def fetch():
            r=requests.get(f"{self.backend_url}/api/activity/last-sync",
                headers={"Authorization":f"Bearer {self.token}"},timeout=8)
            if r.status_code==200:
                ts=r.json().get("last_sync")
                if ts: return datetime.fromisoformat(ts.replace("Z","+00:00"))
            return None
        from datetime import timedelta
        ts=with_retry(fetch)
        if ts: self._last_sync=ts; self._save_last_sync(ts); log.info(f"Resume backend: {self._fmt_ist(ts)}"); return
        ts=self._load_last_sync()
        if ts: self._last_sync=ts; log.info(f"Resume local: {self._fmt_ist(ts)}"); return
        now=datetime.now(timezone.utc); ist=now+timedelta(hours=5.5)
        self._last_sync=ist.replace(hour=0,minute=0,second=0,microsecond=0)-timedelta(hours=5.5)
        log.info("Starting from midnight IST")

    def _fmt_dur(self, s):
        s=int(s or 0)
        if s<60: return f"{s}s"
        if s<3600: return f"{s//60}m {s%60}s"
        return f"{s//3600}h {(s%3600)//60}m"

    def _snapshot(self):
        with self._lock:
            rows=[]
            for v in self._buf.values():
                if v.get("duration_sec",0)<3: continue
                is_web=v["type"]=="website"
                rows.append({"type":v["type"],"name":v["name"],
                    "url":v.get("url") if is_web else None,
                    "duration_sec":v["duration_sec"],"idle_sec":v.get("idle_sec",0),
                    "recorded_at":v["recorded_at"]})
        return sorted(rows,key=lambda x:x["recorded_at"])

    def _buf_to_records(self, rows):
        records=[]
        for r in rows:
            try: ist=self._ist(datetime.fromisoformat(r["recorded_at"].replace("Z","+00:00")))
            except: ist=self._ist()
            rec={"ts":ist,"type":r.get("type","application"),"name":r.get("name",""),
                 "dur":r.get("duration_sec",0),"idle":r.get("idle_sec",0),
                 "dur_r":self._fmt_dur(r.get("duration_sec",0))}
            if r.get("url"): rec["url"]=r["url"]
            records.append(rec)
        return records

    def _purge(self):
        cutoff=datetime.now()-timedelta(days=30)
        for f in LOCAL_DIR.glob("*.jsonl"):
            try:
                d=datetime.strptime(f.stem,"%Y-%m-%d")
                if d<cutoff: f.unlink()
            except: pass

    def _record_sample(self, app, idle_sec):
        if not app or app in APP_IGNORE: return
        is_browser = app in BROWSER_APPS
        atype      = "website" if is_browser else "application"
        url        = get_browser_url(app) if is_browser else None
        key        = url if (is_browser and url) else app
        is_idle    = idle_sec >= IDLE_THRESHOLD_SEC
        now_ts     = time.monotonic()
        now_iso    = datetime.now(timezone.utc).isoformat()
        if is_idle: self._idle_sec   += 3
        else:       self._active_sec += 3
        self._uptime_sec += 3
        with self._lock:
            if key in self._buf:
                e=self._buf[key]; gap=now_ts-e.get("_ts",now_ts)
                if gap>600:
                    sn=e.get("_sn",1)+1
                    self._buf[f"{key}___s{sn}"]={"type":atype,"name":url if is_browser else app,
                        "url":url if is_browser else None,"duration_sec":3,
                        "idle_sec":3 if is_idle else 0,"recorded_at":now_iso,"_ts":now_ts,"_sn":sn}
                    e["_sn"]=sn; e["_ts"]=now_ts
                else:
                    e["duration_sec"]+=3
                    if is_idle: e["idle_sec"]=e.get("idle_sec",0)+3
                    if url and not e.get("url"): e["url"]=url; e["name"]=url
                    e["_ts"]=now_ts
            else:
                self._buf[key]={"type":atype,"name":url if is_browser else app,
                    "url":url if is_browser else None,"duration_sec":3,
                    "idle_sec":3 if is_idle else 0,"recorded_at":now_iso,"_ts":now_ts,"_sn":1}

    def _do_sync(self):
        sync_start=self._last_sync; sync_end=datetime.now(timezone.utc)
        with self._lock:
            records=[{k:v for k,v in r.items() if not k.startswith("_")}
                     for r in self._buf.values() if r.get("duration_sec",0)>=3]
        if records: self._write_jsonl(self._buf_to_records(self._snapshot()))
        if self._history: self._history._flush()
        def send():
            return requests.post(f"{self.backend_url}/api/activity/report",
                json={"activities":records,
                      "sync_from":sync_start.isoformat() if sync_start else None,
                      "sync_to":sync_end.isoformat(),
                      "active_sec":self._active_sec,"idle_sec":self._idle_sec,
                      "uptime_sec":self._uptime_sec},
                headers={"Authorization":f"Bearer {self.token}"},timeout=20)
        result=with_retry(send)
        if result and result.status_code==200:
            with self._lock: self._buf.clear()
            self._last_sync=sync_end; self._save_last_sync(sync_end)
            log.info(f"Synced {len(records)} records")

    def report_login(self):
        log.info(f"Session start {datetime.now().strftime('%H:%M:%S')}")
        self._write_jsonl([{"ts":self._ist(),"type":"session","name":"Laptop Started",
            "dur":0,"idle":0,"dur_r":"0s"}])
        def send():
            requests.post(f"{self.backend_url}/api/sessions/login",
                headers={"Authorization":f"Bearer {self.token}"},timeout=8)
        with_retry(send,attempts=2,wait=60)

    def report_logout(self):
        log.info(f"Session end {datetime.now().strftime('%H:%M:%S')}")
        self._do_sync(); self._upload_log()
        try:
            requests.post(f"{self.backend_url}/api/sessions/active",
                json={"active_sec":self._active_sec,"idle_sec":self._idle_sec,"uptime_sec":self._uptime_sec},
                headers={"Authorization":f"Bearer {self.token}"},timeout=8)
            requests.post(f"{self.backend_url}/api/sessions/logout",
                headers={"Authorization":f"Bearer {self.token}"},timeout=8)
        except: pass

    def _poll_loop(self):
        while self._running:
            idle=get_idle_seconds(); app,_=get_active_app()
            self._record_sample(app, idle)
            time.sleep(3)

    def _flush_loop(self):
        while self._running:
            time.sleep(60)
            if not self._running: break
            try:
                rows=self._snapshot()
                if rows: self._write_jsonl(self._buf_to_records(rows)); self._purge()
                self._upload_log()
                log.info(f"Flush: {len(rows)} entries")
            except Exception as e: log.warning(f"Flush: {e}")

    def _sync_loop(self):
        time.sleep(SYNC_HOURS * 3600)
        while self._running:
            self._do_sync(); self._upload_log()
            time.sleep(SYNC_HOURS * 3600)

    def _heartbeat_loop(self):
        while self._running:
            time.sleep(300)
            if not self._running: break
            try:
                requests.post(f"{self.backend_url}/api/sessions/active",
                    json={"active_sec":300,"idle_sec":0,"uptime_sec":300},
                    headers={"Authorization":f"Bearer {self.token}"},timeout=5)
                requests.post(f"{self.backend_url}/api/devices/heartbeat",
                    headers={"Authorization":f"Bearer {self.token}"},timeout=5)
            except: pass

    def start(self):
        self._running=True
        self.initialize_sync_state(); self.report_login()
        self._history=BrowserHistoryTrackerMac(self); self._history.start()
        threading.Thread(target=self._poll_loop,   daemon=True,name="Poll").start()
        threading.Thread(target=self._flush_loop,  daemon=True,name="Flush").start()
        threading.Thread(target=self._sync_loop,   daemon=True,name="Sync").start()
        threading.Thread(target=self._heartbeat_loop,daemon=True,name="HB").start()
        log.info("="*50)
        log.info("  Mediakart Activity Tracker macOS v2.0")
        log.info("  Safari + Chrome + Edge + Firefox history")
        log.info(f"  activity_local: {LOCAL_DIR}")
        log.info("="*50)

    def stop(self):
        self._running=False
        if self._history: self._history.stop()
        self.report_logout()


# ── Main Agent ───────────────────────────────────────────────
_policy   = {'blocked_urls': [], 'allowed_urls': []}
_tracker  = None
_running  = True


def apply_incognito_settings_mac(chrome=False, edge=False, firefox=False, safari=False):
    """
    Apply incognito/private browsing restrictions on macOS.
    True = DISABLE private mode. False = ENABLE (restore default).
    """
    results = {}

    # ── Chrome ────────────────────────────────────────────────
    try:
        if chrome:
            subprocess.run([
                'defaults', 'write', 'com.google.Chrome',
                'IncognitoModeAvailability', '-integer', '1'
            ], check=True, capture_output=True, timeout=10)
        else:
            subprocess.run([
                'defaults', 'delete', 'com.google.Chrome',
                'IncognitoModeAvailability'
            ], capture_output=True, timeout=10)  # no check — key may not exist
        results['chrome'] = {'ok': True, 'disabled': chrome}
        log.info(f"{'🚫' if chrome else '✅'} Incognito Chrome: {'disabled' if chrome else 'enabled'} (macOS)")
    except Exception as e:
        results['chrome'] = {'ok': False, 'error': str(e)}
        log.warning(f"Incognito Chrome macOS: {e}")

    # ── Edge ──────────────────────────────────────────────────
    try:
        if edge:
            subprocess.run([
                'defaults', 'write', 'com.microsoft.Edge',
                'InPrivateModeAvailability', '-integer', '1'
            ], check=True, capture_output=True, timeout=10)
        else:
            subprocess.run([
                'defaults', 'delete', 'com.microsoft.Edge',
                'InPrivateModeAvailability'
            ], capture_output=True, timeout=10)
        results['edge'] = {'ok': True, 'disabled': edge}
        log.info(f"{'🚫' if edge else '✅'} Incognito Edge: {'disabled' if edge else 'enabled'} (macOS)")
    except Exception as e:
        results['edge'] = {'ok': False, 'error': str(e)}
        log.warning(f"Incognito Edge macOS: {e}")

    # ── Firefox ───────────────────────────────────────────────
    ff_policies = Path('/Applications/Firefox.app/Contents/Resources/distribution/policies.json')
    try:
        if firefox:
            ff_policies.parent.mkdir(parents=True, exist_ok=True)
            existing = {}
            if ff_policies.exists():
                try: existing = json.loads(ff_policies.read_text())
                except: existing = {}
            existing.setdefault('policies', {})['DisablePrivateBrowsing'] = True
            ff_policies.write_text(json.dumps(existing, indent=2))
        else:
            if ff_policies.exists():
                try:
                    data = json.loads(ff_policies.read_text())
                    data.get('policies', {}).pop('DisablePrivateBrowsing', None)
                    ff_policies.write_text(json.dumps(data, indent=2))
                except: pass
        results['firefox'] = {'ok': True, 'disabled': firefox}
        log.info(f"{'🚫' if firefox else '✅'} Incognito Firefox: {'disabled' if firefox else 'enabled'} (macOS)")
    except Exception as e:
        results['firefox'] = {'ok': False, 'error': str(e)}
        log.warning(f"Incognito Firefox macOS: {e}")

    # ── Safari ────────────────────────────────────────────────
    # Safari on macOS is controlled via managed preferences (MDM profile or
    # com.apple.Safari.SandboxBroker managed preference domain).
    # For non-MDM devices, we use the user-level defaults domain.
    # The key is: PrivateBrowsingEnabled = 0 (disable), delete key to restore.
    # Note: This works fully when agent runs as root (LaunchDaemon).
    safari_profile = Path('/Library/Managed Preferences/com.apple.Safari.plist')
    try:
        if safari:
            # Method 1: Write to managed preferences (requires root — agent runs as root)
            subprocess.run([
                'defaults', 'write',
                '/Library/Managed Preferences/com.apple.Safari',
                'IncludeInternalDebugMenu', '-bool', 'false'
            ], capture_output=True, timeout=5)
            subprocess.run([
                'defaults', 'write',
                '/Library/Managed Preferences/com.apple.Safari',
                'PrivateBrowsingEnabled', '-bool', 'false'
            ], capture_output=True, timeout=10)
            # Also disable via Safari Content Policy restriction
            subprocess.run([
                'defaults', 'write',
                '/Library/Managed Preferences/com.apple.Safari.SandboxBroker',
                'ShowDevelopMenu', '-bool', 'false'
            ], capture_output=True, timeout=5)
            # Force Safari to re-read preferences
            subprocess.run(['killall', '-HUP', 'cfprefsd'], capture_output=True, timeout=5)
        else:
            subprocess.run([
                'defaults', 'delete',
                '/Library/Managed Preferences/com.apple.Safari',
                'PrivateBrowsingEnabled'
            ], capture_output=True, timeout=10)
            subprocess.run(['killall', '-HUP', 'cfprefsd'], capture_output=True, timeout=5)
        results['safari'] = {'ok': True, 'disabled': safari}
        log.info(f"{'🚫' if safari else '✅'} Private Browsing Safari: {'disabled' if safari else 'enabled'} (macOS)")
    except Exception as e:
        results['safari'] = {'ok': False, 'error': str(e)}
        log.warning(f"Incognito Safari macOS: {e}")

    return results


def report_incognito_status_mac(backend_url, token, results, chrome, edge, firefox, safari=False):
    """Report incognito setting application result to dashboard."""
    try:
        requests.post(
            f'{backend_url}/api/incognito/agent/status',
            json={'chrome': chrome, 'edge': edge, 'firefox': firefox, 'safari': safari,
                  'errors': {k: v.get('error') for k, v in results.items() if not v.get('ok')}},
            headers={'Authorization': f'Bearer {token}'},
            timeout=5
        )
    except Exception:
        pass


def report_hosts_status(backend_url, token):
    mtime = get_hosts_mtime()
    try:
        requests.post(f'{backend_url}/api/devices/hosts-status',
            json={'hosts_modified_at': mtime},
            headers={'Authorization': f'Bearer {token}'}, timeout=5)
    except Exception:
        pass


def apply_screenlock_mac(enabled=False, timeout_secs=180):
    """
    Apply or remove macOS screen lock (inactivity timeout).

    Enable:
      defaults -currentHost write com.apple.screensaver idleTime <seconds>
      defaults write com.apple.screensaver Ask-For-Password 1
      defaults write com.apple.screensaver Ask-For-Password-Delay 0
      defaults write /Library/Preferences/com.apple.screensaver loginWindowIdleTime <seconds>

    Disable (remove policy — user gets their own setting back):
      defaults -currentHost delete com.apple.screensaver idleTime
      defaults write com.apple.screensaver Ask-For-Password 0
    """
    results = {}
    try:
        if enabled:
            secs_str = str(int(timeout_secs))

            # Set screensaver idle time (user-level — takes effect immediately)
            subprocess.run([
                'defaults', '-currentHost', 'write',
                'com.apple.screensaver', 'idleTime', '-int', secs_str
            ], check=True, capture_output=True, timeout=10)

            # Require password immediately on wake
            subprocess.run([
                'defaults', 'write',
                'com.apple.screensaver', 'Ask-For-Password', '-int', '1'
            ], capture_output=True, timeout=10)
            subprocess.run([
                'defaults', 'write',
                'com.apple.screensaver', 'Ask-For-Password-Delay', '-int', '0'
            ], capture_output=True, timeout=10)

            # System-level (requires root — agent runs as root via LaunchDaemon)
            subprocess.run([
                'defaults', 'write',
                '/Library/Preferences/com.apple.screensaver',
                'loginWindowIdleTime', '-int', secs_str
            ], capture_output=True, timeout=10)

            # Reload cfprefsd so settings take effect without logout
            subprocess.run(['killall', '-HUP', 'cfprefsd'], capture_output=True, timeout=5)

            results = {'ok': True, 'enabled': True, 'timeout_secs': timeout_secs}
            log.info('🔐 Screen lock ENABLED (macOS): %ds timeout' % timeout_secs)

        else:
            # Remove idle time policy — user can set their own again
            subprocess.run([
                'defaults', '-currentHost', 'delete',
                'com.apple.screensaver', 'idleTime'
            ], capture_output=True, timeout=10)   # ignore error if key doesn't exist
            subprocess.run([
                'defaults', 'write',
                'com.apple.screensaver', 'Ask-For-Password', '-int', '0'
            ], capture_output=True, timeout=10)
            subprocess.run([
                'defaults', 'delete',
                '/Library/Preferences/com.apple.screensaver',
                'loginWindowIdleTime'
            ], capture_output=True, timeout=10)

            subprocess.run(['killall', '-HUP', 'cfprefsd'], capture_output=True, timeout=5)

            results = {'ok': True, 'enabled': False}
            log.info('🔓 Screen lock DISABLED (macOS)')

    except Exception as e:
        results = {'ok': False, 'error': str(e)}
        log.warning('Screen lock apply macOS: %s' % e)

    return results


def report_screenlock_status_mac(backend_url, token, results, enabled, timeout_secs):
    """Report macOS screen lock application result to dashboard."""
    try:
        requests.post(
            '%s/api/screenlock/agent/status' % backend_url,
            json={'enabled': enabled, 'timeout_secs': timeout_secs,
                  'error': results.get('error')},
            headers={'Authorization': 'Bearer %s' % token},
            timeout=5
        )
    except Exception:
        pass


def apply_usb_control_mac(disabled=False):
    """
    Enable or disable USB mass storage on macOS.
    Uses kmutil (macOS 11+) with kextunload as fallback for older systems.
    Agent must run as root (LaunchDaemon) for this to work.
    """
    try:
        bundle_id = 'com.apple.driver.usb.massstorage'
        if disabled:
            r = subprocess.run(['kmutil', 'unload', '-b', bundle_id],
                               capture_output=True, text=True, timeout=15)
            if r.returncode != 0:
                r = subprocess.run(['kextunload', '-b', bundle_id],
                                   capture_output=True, text=True, timeout=15)
        else:
            r = subprocess.run(['kmutil', 'load', '-b', bundle_id],
                               capture_output=True, text=True, timeout=15)
            if r.returncode != 0:
                r = subprocess.run(['kextload', '-b', bundle_id],
                                   capture_output=True, text=True, timeout=15)
        ok = r.returncode == 0
        log.info('USB storage %s (macOS) rc=%d' % ('DISABLED' if disabled else 'ENABLED', r.returncode))
        return {'ok': ok, 'disabled': disabled, 'stderr': r.stderr[:200] if not ok else ''}
    except Exception as e:
        log.warning('USB control macOS: %s' % e)
        return {'ok': False, 'error': str(e), 'disabled': disabled}


def report_usb_status_mac(backend_url, token, results, disabled):
    try:
        requests.post(
            '%s/api/usb/agent/status' % backend_url,
            json={'disabled': disabled, 'ok': results.get('ok'),
                  'error': results.get('error') or results.get('stderr', '')},
            headers={'Authorization': 'Bearer %s' % token},
            timeout=5
        )
    except Exception:
        pass


def sync_policy_loop(backend_url, token):
    while _running:
        time.sleep(1800)  # 30 minutes
        try:
            # Check for pending incognito command (HTTP fallback for when WS missed it)
            # Check for pending screen lock command (HTTP fallback)
            try:
                rsl = requests.get('%s/api/screenlock/agent/pending' % backend_url,
                    headers={'Authorization': 'Bearer %s' % token}, timeout=8)
                if rsl.status_code == 200:
                    sld = rsl.json()
                    if sld.get('pending'):
                        log.info('📬 Pending screen lock command (macOS HTTP fallback)')
                        results = apply_screenlock_mac(
                            enabled=sld.get('enabled', False),
                            timeout_secs=int(sld.get('timeout_secs', 180)),
                        )
                        report_screenlock_status_mac(backend_url, token, results,
                            sld.get('enabled'), sld.get('timeout_secs', 180))
            except Exception as sle:
                log.debug('Screen lock poll macOS: %s' % sle)

            try:
                ri = requests.get(f'{backend_url}/api/incognito/agent/pending',
                    headers={'Authorization': f'Bearer {token}'}, timeout=8)
                if ri.status_code == 200:
                    idata = ri.json()
                    if idata.get('pending'):
                        log.info('📬 Pending incognito command (HTTP fallback)')
                        results = apply_incognito_settings_mac(
                            chrome=idata.get('chrome', False),
                            edge=idata.get('edge', False),
                            firefox=idata.get('firefox', False),
                            safari=idata.get('safari', False),
                        )
                        report_incognito_status_mac(backend_url, token, results,
                            idata.get('chrome'), idata.get('edge'),
                            idata.get('firefox'), idata.get('safari'))
            except Exception as ie:
                log.debug(f'Incognito poll: {ie}')

            try:
                ru = requests.get('%s/api/usb/agent/pending' % backend_url,
                    headers={'Authorization': 'Bearer %s' % token}, timeout=8)
                if ru.status_code == 200:
                    ud = ru.json()
                    if ud.get('pending'):
                        log.info('📬 Pending USB command (macOS HTTP fallback)')
                        ures = apply_usb_control_mac(disabled=ud.get('disabled', False))
                        report_usb_status_mac(backend_url, token, ures, ud.get('disabled', False))
            except Exception as ue:
                log.debug('USB poll macOS: %s' % ue)

            log.info('⏰ 30-min policy sync check')
            def fetch():
                r = requests.get(f'{backend_url}/api/policies/agent/my-policy',
                    headers={'Authorization': f'Bearer {token}'}, timeout=10)
                return r
            r = with_retry(fetch)
            if not r or r.status_code != 200:
                continue
            new_policy = r.json()
            current_urls = set(_policy.get('blocked_urls', []))
            new_urls     = set(new_policy.get('blocked_urls', []))
            content = Path(HOSTS_PATH).read_text()
            if current_urls != new_urls or MARKER_START not in content:
                log.info('🔄 Policy changed — applying')
                _policy.update(new_policy)
                apply_policy(new_policy.get('blocked_urls',[]), new_policy.get('allowed_urls',[]))
                report_hosts_status(backend_url, token)
            else:
                log.info('✅ Hosts in sync — no action')
        except Exception as e:
            log.debug(f'Sync error: {e}')


def handle_exit(sig, frame):
    global _running
    _running = False
    if _tracker:
        _tracker.stop()
    sys.exit(0)


def start_agent():
    global _tracker
    cfg = load_config()
    backend_url = cfg['backend_url']
    token       = cfg['token']
    employee_id = cfg['employee_id']
    tenant_id   = cfg.get('tenant_id', '')

    signal.signal(signal.SIGTERM, handle_exit)
    signal.signal(signal.SIGINT,  handle_exit)

    # Start activity tracker
    _tracker = ActivityTracker(backend_url, token, tenant_id, employee_id)
    _tracker.start()

    # Restore screen lock settings on startup (macOS)
    def _restore_screenlock_mac():
        time.sleep(6)
        try:
            rp = requests.get('%s/api/screenlock/agent/pending' % backend_url,
                headers={'Authorization': 'Bearer %s' % token}, timeout=8)
            if rp.status_code == 200 and rp.json().get('pending'):
                d = rp.json()
                results = apply_screenlock_mac(enabled=d.get('enabled', False),
                    timeout_secs=int(d.get('timeout_secs', 180)))
                report_screenlock_status_mac(backend_url, token, results,
                    d.get('enabled'), d.get('timeout_secs', 180))
                return
            rc = requests.get('%s/api/screenlock/agent/current' % backend_url,
                headers={'Authorization': 'Bearer %s' % token}, timeout=8)
            if rc.status_code == 200 and rc.json().get('found'):
                d = rc.json()
                apply_screenlock_mac(enabled=d.get('enabled', False),
                    timeout_secs=int(d.get('timeout_secs', 180)))
        except Exception as se:
            log.debug('Startup screen lock restore macOS: %s' % se)
    threading.Thread(target=_restore_screenlock_mac, daemon=True).start()

    # Restore incognito settings on startup
    def _restore_incognito():
        time.sleep(5)
        try:
            ri = requests.get(f'{backend_url}/api/incognito/agent/pending',
                headers={'Authorization': f'Bearer {token}'}, timeout=8)
            if ri.status_code == 200 and ri.json().get('pending'):
                idata = ri.json()
                results = apply_incognito_settings_mac(
                    chrome=idata.get('chrome', False),
                    edge=idata.get('edge', False),
                    firefox=idata.get('firefox', False),
                    safari=idata.get('safari', False),
                )
                report_incognito_status_mac(backend_url, token, results,
                    idata.get('chrome'), idata.get('edge'),
                    idata.get('firefox'), idata.get('safari'))
                return
            # No pending — fetch current saved settings
            rs = requests.get(f'{backend_url}/api/incognito/agent/current',
                headers={'Authorization': f'Bearer {token}'}, timeout=8)
            if rs.status_code == 200 and rs.json().get('found'):
                sd = rs.json()
                apply_incognito_settings_mac(
                    chrome=sd.get('chrome', False),
                    edge=sd.get('edge', False),
                    firefox=sd.get('firefox', False),
                    safari=sd.get('safari', False),
                )
        except Exception as ie:
            log.debug(f'Startup incognito restore: {ie}')
    threading.Thread(target=_restore_incognito, daemon=True).start()

    # Restore USB settings on startup (macOS)
    def _restore_usb_mac():
        time.sleep(7)
        try:
            rp = requests.get('%s/api/usb/agent/pending' % backend_url,
                headers={'Authorization': 'Bearer %s' % token}, timeout=8)
            if rp.status_code == 200 and rp.json().get('pending'):
                d = rp.json()
                ures = apply_usb_control_mac(disabled=d.get('disabled', False))
                report_usb_status_mac(backend_url, token, ures, d.get('disabled', False))
                return
            rc = requests.get('%s/api/usb/agent/current' % backend_url,
                headers={'Authorization': 'Bearer %s' % token}, timeout=8)
            if rc.status_code == 200 and rc.json().get('found'):
                d = rc.json()
                apply_usb_control_mac(disabled=d.get('disabled', False))
        except Exception as ue:
            log.debug('Startup USB restore macOS: %s' % ue)
    threading.Thread(target=_restore_usb_mac, daemon=True).start()

    # Start browser history file sync (24h, cross-platform)
    try:
        import history_sync
        history_sync.start_history_sync(backend_url, token)
    except Exception as hse:
        log.debug('History sync start: %s' % hse)

    # ── Auto-Updater — check GitHub daily for new agent files ──────────
    try:
        agent_dir = os.path.dirname(os.path.abspath(__file__))
        auto_updater.start_updater(agent_dir, backend_url=backend_url, token=token)
    except Exception as ue:
        log.debug('Auto-updater start: %s' % ue)

    # Start policy sync
    threading.Thread(target=sync_policy_loop, args=(backend_url, token), daemon=True, name='PolicySync').start()

    # Connect via WebSocket for real-time policy updates
    try:
        import socketio
        sio = socketio.Client(reconnection=True, reconnection_delay=10, logger=False, engineio_logger=False)

        @sio.event
        def connect():
            log.info(f'🔌 WS connected to {backend_url}')
            sio.emit('get_policy', {}, callback=on_policy)
            # Report current agent version to backend
            def _report_ver():
                try:
                    ver = auto_updater.get_current_version()
                    requests.post(f'{backend_url}/api/update/agent/version',
                        json={'version': ver},
                        headers={'Authorization': f'Bearer {token}'}, timeout=5)
                except Exception as ve:
                    log.debug(f'Version report: {ve}')
            threading.Thread(target=_report_ver, daemon=True).start()

        @sio.event
        def disconnect():
            log.warning('🔌 WS disconnected — reconnecting...')

        def on_policy(p):
            if isinstance(p, dict):
                _policy.update(p)
                apply_policy(p.get('blocked_urls',[]), p.get('allowed_urls',[]))
                report_hosts_status(backend_url, token)

        @sio.on('screenlock_control')
        def on_screenlock_mac(data):
            enabled      = data.get('enabled', False)
            timeout_secs = int(data.get('timeout_secs', 180))
            log.info('🔐 Screen lock control (macOS): enabled=%s timeout=%ds' % (enabled, timeout_secs))
            results = apply_screenlock_mac(enabled=enabled, timeout_secs=timeout_secs)
            report_screenlock_status_mac(backend_url, token, results, enabled, timeout_secs)

        @sio.on('incognito_control')
        def on_incognito(data):
            log.info(f"🔒 Incognito control: chrome={data.get('chrome')} edge={data.get('edge')} firefox={data.get('firefox')} safari={data.get('safari')}")
            results = apply_incognito_settings_mac(
                chrome=data.get('chrome', False),
                edge=data.get('edge', False),
                firefox=data.get('firefox', False),
                safari=data.get('safari', False),
            )
            report_incognito_status_mac(backend_url, token, results,
                data.get('chrome'), data.get('edge'), data.get('firefox'), data.get('safari'))

        @sio.on('usb_control')
        def on_usb(data):
            disabled = data.get('disabled', False)
            log.info('USB control (macOS): disabled=%s' % disabled)
            ures = apply_usb_control_mac(disabled=disabled)
            report_usb_status_mac(backend_url, token, ures, disabled)

        @sio.on('force_update')
        def on_force_update(data):
            """Dashboard admin triggered an update — run immediately in background."""
            log.info(f"📡 Force update received from dashboard (requested_by={data.get('requested_by','?')})")
            threading.Thread(target=auto_updater.check_and_update, kwargs={'force': True},
                             daemon=True, name='ForceUpdate').start()

        @sio.on('policy_update')
        def on_update(data):
            if isinstance(data, dict):
                _policy.update({'blocked_urls': data.get('blocked_urls',[]),
                                'allowed_urls': data.get('allowed_urls',[])})
                apply_policy(_policy['blocked_urls'], _policy['allowed_urls'])
                report_hosts_status(backend_url, token)

        ws_url = backend_url.replace('https://','wss://').replace('http://','ws://')

        def connect_ws():
            for _ in range(RETRY_ATTEMPTS):
                try:
                    sio.connect(ws_url, auth={'token': token})
                    return
                except Exception as e:
                    log.warning(f'WS connect failed: {e} — retry in 5min')
                    time.sleep(RETRY_WAIT_SEC)
            log.warning('WS connection failed — running in polling mode only')

        threading.Thread(target=connect_ws, daemon=True).start()

    except ImportError:
        log.warning('python-socketio not installed — WebSocket disabled. Polling only.')

    # Keep main thread alive
    while _running:
        time.sleep(60)


if __name__ == '__main__':
    if os.geteuid() != 0:
        print('⚠️  This agent requires root. Run with sudo or via LaunchDaemon.')
        sys.exit(1)
    log.info('='*50)
    log.info('  🛡️  Mediakart Agent v1.0 (macOS)')
    log.info('='*50)
    start_agent()
