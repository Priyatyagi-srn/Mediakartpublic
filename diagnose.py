"""
Mediakart Diagnostic Script
============================
Run this DIRECTLY on the employee laptop (not as a service):

    python diagnose.py

It will tell you exactly:
1. Which processes psutil can see
2. Whether Chrome/Edge window titles can be read
3. What the agent.log says
4. Exactly what's broken and how to fix it

Run as: python diagnose.py
Or as Admin: Right-click CMD > Run as Administrator > python diagnose.py
"""

import os, sys, subprocess, time, ctypes, ctypes.wintypes

SEP = "=" * 60

print(SEP)
print("  Mediakart Diagnostic Tool")
print(SEP)
print()

# ── 1. Check Python version ──────────────────────────────────
print("[ 1 ] Python version:", sys.version)
print()

# ── 2. Check psutil ──────────────────────────────────────────
print("[ 2 ] Checking psutil...")
try:
    import psutil
    print("  ✅ psutil version:", psutil.__version__)

    # List ALL running processes that match our known apps
    KNOWN = {
        "chrome.exe", "msedge.exe", "firefox.exe", "brave.exe",
        "mspaint.exe", "paint.exe", "notepad.exe", "winword.exe",
        "excel.exe", "code.exe", "explorer.exe", "teams.exe",
        "slack.exe", "zoom.exe", "outlook.exe", "powerpnt.exe",
        "acrobat.exe", "vlc.exe", "discord.exe", "spotify.exe",
    }

    print()
    print("  Processes found by psutil (known apps only):")
    found_any = False
    for proc in psutil.process_iter(["pid", "name", "status"]):
        try:
            name = proc.info["name"].lower()
            if name in KNOWN:
                print(f"    PID={proc.info['pid']:6}  status={proc.info['status']:15}  name={proc.info['name']}")
                found_any = True
        except Exception as e:
            pass

    if not found_any:
        print("  ⚠️  NO known apps found! Either none are running or psutil can't see them.")
        print("  → Try running this script as Administrator")
    print()

except ImportError:
    print("  ❌ psutil not installed!")
    print("  Fix: pip install psutil")
    print()

# ── 3. Test PowerShell window title reading ──────────────────
print("[ 3 ] Testing PowerShell window title reading...")
ps_script = """
$browsers = @('msedge','chrome','firefox','brave')
foreach ($b in $browsers) {
    $procs = [Diagnostics.Process]::GetProcessesByName($b)
    foreach ($p in $procs) {
        if ($p.MainWindowTitle -ne '') {
            Write-Output ($b + ".exe|||" + $p.MainWindowTitle)
        }
    }
}
"""
try:
    result = subprocess.run(
        ["powershell", "-NoProfile", "-NonInteractive", "-Command", ps_script],
        capture_output=True, text=True, timeout=15
    )
    print(f"  PowerShell exit code: {result.returncode}")
    if result.stdout.strip():
        print("  ✅ Browser titles found:")
        for line in result.stdout.strip().splitlines():
            print(f"    {line}")
    else:
        print("  ⚠️  No browser titles returned")
        if result.stderr:
            print(f"  PowerShell stderr: {result.stderr[:200]}")
    print()
except subprocess.TimeoutExpired:
    print("  ❌ PowerShell timed out after 15 seconds!")
    print("  → PowerShell is very slow on this machine")
    print()
except FileNotFoundError:
    print("  ❌ PowerShell not found!")
    print()
except Exception as e:
    print(f"  ❌ PowerShell error: {e}")
    print()

# ── 4. Test wmic ─────────────────────────────────────────────
print("[ 4 ] Testing wmic...")
try:
    result = subprocess.run(
        'wmic process where "Name=\'msedge.exe\' or Name=\'chrome.exe\'" get Name,ProcessId /FORMAT:CSV',
        capture_output=True, text=True, timeout=10, shell=True
    )
    lines = [l for l in result.stdout.strip().splitlines() if l.strip() and l.strip() != "Node,Name,ProcessId"]
    if lines:
        print(f"  ✅ wmic found {len(lines)} browser processes")
        for line in lines[:5]:
            print(f"    {line}")
    else:
        print("  ⚠️  wmic found no browser processes")
    print()
except Exception as e:
    print(f"  ❌ wmic error: {e}")
    print()

# ── 5. Test GetForegroundWindow from this session ────────────
print("[ 5 ] Testing window detection (from THIS session)...")
try:
    user32 = ctypes.windll.user32
    hwnd = user32.GetForegroundWindow()
    if hwnd:
        length = user32.GetWindowTextLengthW(hwnd)
        buf = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(hwnd, buf, length + 1)
        print(f"  ✅ Foreground window title: '{buf.value}'")
        print(f"  ✅ This works from USER session (not from service)")
    else:
        print("  ⚠️  No foreground window found")
    print()
except Exception as e:
    print(f"  ❌ Window detection error: {e}")
    print()

# ── 6. Check if running as SYSTEM/admin ─────────────────────
print("[ 6 ] Checking execution context...")
try:
    is_admin = ctypes.windll.shell32.IsUserAnAdmin()
    print(f"  Running as Admin: {'✅ YES' if is_admin else '⚠️  NO'}")
except Exception:
    pass

try:
    import getpass
    username = getpass.getuser()
    print(f"  Username: {username}")
    if username.upper() in ("SYSTEM", "NT AUTHORITY\\SYSTEM"):
        print("  ⚠️  Running as SYSTEM — GetForegroundWindow() will return 0!")
        print("  → This is the service context. Window APIs don't work here.")
except Exception:
    pass
print()

# ── 7. Check agent.log ──────────────────────────────────────
print("[ 7 ] Checking agent log (last 30 lines)...")
log_path = r"C:\ProgramData\Mediakart\agent.log"
if os.path.exists(log_path):
    with open(log_path, encoding="utf-8", errors="ignore") as f:
        lines = f.readlines()
    last_lines = lines[-30:]
    print(f"  Log file: {log_path} ({len(lines)} total lines)")
    print()
    for line in last_lines:
        print(f"  {line.rstrip()}")
else:
    print(f"  ❌ Log not found at {log_path}")
print()

# ── 8. Check NSSM service account ───────────────────────────
print("[ 8 ] Checking NSSM service configuration...")
try:
    result = subprocess.run(
        ["sc", "qc", "MediakartAgent"],
        capture_output=True, text=True
    )
    for line in result.stdout.splitlines():
        if any(k in line for k in ["SERVICE_NAME", "START_TYPE", "BINARY", "SERVICE_START", "ACCOUNT"]):
            print(f"  {line.strip()}")
    print()
except Exception as e:
    print(f"  Error: {e}")
    print()

# ── 9. Check NSSM AppEnvironmentExtra ──────────────────────
print("[ 9 ] Checking NSSM service account type...")
try:
    result = subprocess.run(
        [r"C:\ProgramData\Mediakart\nssm.exe", "get", "MediakartAgent", "ObjectName"],
        capture_output=True, text=True
    )
    account = result.stdout.strip()
    print(f"  Service runs as: '{account}'")
    if "LocalSystem" in account or account == "" or "SYSTEM" in account.upper():
        print()
        print("  ⚠️  RUNNING AS LocalSystem (SYSTEM account)")
        print("  This is WHY browser detection fails!")
        print()
        print("  SOLUTION — Change service to run as current user:")
        print("  1. Open Services (services.msc)")
        print("  2. Find 'MediakartAgent'")
        print("  3. Right-click → Properties → Log On tab")
        print("  4. Select 'This account'")
        print("  5. Enter: .\\YourWindowsUsername  (e.g. .\\John)")
        print("  6. Enter your Windows password")
        print("  7. Click OK → Restart service")
        print()
        print("  OR use NSSM command:")
        print(f"  nssm set MediakartAgent ObjectName .\\YourUsername YourPassword")
    else:
        print(f"  ✅ Running as user account: {account}")
        print("  Window detection SHOULD work from this account")
    print()
except Exception as e:
    print(f"  NSSM check: {e}")
    print()

# ── 10. Recommend the real fix ──────────────────────────────
print(SEP)
print("  SUMMARY & RECOMMENDED FIX")
print(SEP)
print()
print("  The core issue: browser window detection requires the service to run")
print("  as the LOGGED-IN USER account, not LocalSystem/SYSTEM.")
print()
print("  THE FIX: Run the NSSM installer again with user credentials:")
print()
print("  Step 1 — Find your Windows username:")
print("    whoami")
print()
print("  Step 2 — Stop current service:")
print("    nssm stop MediakartAgent")
print()
print("  Step 3 — Set service to run as your user:")
print("    nssm set MediakartAgent ObjectName .\\YourUsername YourPassword")
print()
print("  Step 4 — Start service:")
print("    nssm start MediakartAgent")
print()
print("  After this change, the agent will run in YOUR session and")
print("  will correctly see all browser windows and window titles.")
print()
print(SEP)
print("  Run this script again after changing the service account")
print("  to verify everything works.")
print(SEP)
