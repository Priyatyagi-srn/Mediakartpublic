"""
Mediakart Agent Installer v3.0
Captures: company, employee name, EMAIL, department, location
Installs silent Windows service via NSSM
"""
import os, sys, json, socket, platform, subprocess, urllib.request, requests

CONFIG_DIR   = r"C:\ProgramData\Mediakart"
CONFIG_FILE  = os.path.join(CONFIG_DIR, "config.json")
AGENT_DIR    = os.path.dirname(os.path.abspath(__file__))
AGENT_FILE   = os.path.join(AGENT_DIR, "agent.py")
SERVICE_NAME = "MediakartAgent"
NSSM_URL     = "https://nssm.cc/release/nssm-2.24.zip"
NSSM_PATH    = os.path.join(CONFIG_DIR, "nssm.exe")
LOCATIONS    = ["Delhi", "Mumbai", "Bangalore", "Rest"]


def get_mac():
    try:
        r = subprocess.run(["getmac","/fo","csv","/nh"],capture_output=True,text=True)
        for line in r.stdout.strip().splitlines():
            parts = line.strip('"').split('","')
            if parts and parts[0] and parts[0]!="N/A":
                return parts[0].replace("-",":").upper()
    except: pass
    try:
        import uuid
        m=uuid.getnode()
        return ':'.join(f'{(m>>(8*i))&0xff:02X}' for i in reversed(range(6)))
    except: return "unknown"


def get_ip():
    try:
        s=socket.socket(socket.AF_INET,socket.SOCK_DGRAM); s.connect(("8.8.8.8",80))
        ip=s.getsockname()[0]; s.close(); return ip
    except: return "unknown"


def ask_url():
    print()
    print("  ╔══════════════════════════════════════════════════════╗")
    print("  ║  STEP 1 of 5 — IT Admin Dashboard URL               ║")
    print("  ║  Your IT Admin will give you this URL.              ║")
    print("  ║  Example: http://20.40.58.5:4000                    ║")
    print("  ╚══════════════════════════════════════════════════════╝")
    for attempt in range(1,4):
        raw = input(f"\n  Dashboard URL (attempt {attempt}/3): ").strip().rstrip("/")
        if not raw.startswith("http"): print("  ⚠️  Must start with http://"); continue
        print(f"  🔄 Testing connection...")
        try:
            r = requests.get(f"{raw}/api/health", timeout=8)
            if r.status_code==200:
                print("  ✅ Connected!"); return raw
            print(f"  ⚠️  Status {r.status_code}")
        except requests.exceptions.ConnectionError:
            print("  ❌ Could not connect — check IP/port and firewall")
        except requests.exceptions.Timeout:
            print("  ❌ Timed out")
    print("\n  ❌ Failed after 3 attempts. Contact IT Admin."); sys.exit(1)


def register(backend_url, company, emp_name, emp_email, dept, location):
    hostname = socket.gethostname()
    mac      = get_mac()
    ip       = get_ip()
    os_info  = f"{platform.system()} {platform.release()}"
    print(f"\n  Device Info:")
    print(f"  Hostname    : {hostname}")
    print(f"  IP Address  : {ip}")
    print(f"  MAC Address : {mac}")
    print(f"  OS          : {os_info}")
    print(f"  Location    : {location}")
    print(f"  Email       : {emp_email}")
    print(f"  🔄 Registering...")
    try:
        r = requests.post(f"{backend_url}/api/auth/agent/register",
            json={"company_name":company,"employee_name":emp_name,"employee_email":emp_email,
                  "department":dept,"location":location,"hostname":hostname,
                  "ip_address":ip,"mac_address":mac,"os_info":os_info}, timeout=15)
        r.raise_for_status()
        return r.json()
    except requests.exceptions.HTTPError as e:
        err="Unknown"
        try: err=e.response.json().get("error",str(e))
        except: pass
        print(f"\n  ❌ {err}"); sys.exit(1)
    except Exception as e:
        print(f"\n  ❌ {e}"); sys.exit(1)


def save_config(backend_url, token, tenant_id, employee_id, emp_name=""):
    os.makedirs(CONFIG_DIR, exist_ok=True)
    with open(CONFIG_FILE,"w") as f:
        json.dump({"backend_url":backend_url,"token":token,
                   "tenant_id":tenant_id,"employee_id":employee_id,
                   "emp_name":emp_name,
                   "agent_dir":AGENT_DIR},f,indent=2)
    print(f"  ✅ Config saved → {CONFIG_FILE}")


def download_nssm():
    if os.path.exists(NSSM_PATH): return True
    print("  🔄 Downloading NSSM...")
    try:
        zip_path = os.path.join(CONFIG_DIR,"nssm.zip")
        urllib.request.urlretrieve(NSSM_URL, zip_path)
        import zipfile
        with zipfile.ZipFile(zip_path,'r') as z:
            for name in z.namelist():
                if "win64" in name and name.endswith("nssm.exe"):
                    with z.open(name) as s, open(NSSM_PATH,'wb') as d:
                        d.write(s.read())
                    break
        os.remove(zip_path)
        if os.path.exists(NSSM_PATH): print("  ✅ NSSM ready"); return True
    except Exception as e:
        print(f"  ⚠️  NSSM download failed: {e}")
    return False


def get_windows_user():
    """Get the current interactive (logged-in) Windows username."""
    import getpass, os
    for method in [
        lambda: os.environ.get("USERNAME",""),
        lambda: os.environ.get("USERPROFILE","").split("\\")[-1],
        lambda: getpass.getuser(),
    ]:
        try:
            u = method()
            if u and u.upper() not in ("SYSTEM",""):
                return u
        except Exception:
            pass
    return None


def install_service(win_user=None, win_pass=None):
    """
    Install NSSM service running as the LOGGED-IN USER account.

    CRITICAL: Must NOT use LocalSystem. Reason: LocalSystem runs in
    Session 0 with no desktop. All window/browser detection APIs return
    nothing from Session 0. The service MUST run as the real user account
    to capture browser URLs and active applications.
    """
    python_exe = sys.executable
    subprocess.run([NSSM_PATH,"stop",   SERVICE_NAME], capture_output=True)
    subprocess.run([NSSM_PATH,"remove", SERVICE_NAME,"confirm"], capture_output=True)

    cmds = [
        [NSSM_PATH,"install",    SERVICE_NAME, python_exe],
        [NSSM_PATH,"set",SERVICE_NAME,"AppParameters",  AGENT_FILE],
        [NSSM_PATH,"set",SERVICE_NAME,"AppDirectory",   AGENT_DIR],
        [NSSM_PATH,"set",SERVICE_NAME,"AppRestartDelay","10000"],
        [NSSM_PATH,"set",SERVICE_NAME,"AppExit","Default","Restart"],
        [NSSM_PATH,"set",SERVICE_NAME,"AppStdout",      os.path.join(CONFIG_DIR,"agent.log")],
        [NSSM_PATH,"set",SERVICE_NAME,"AppStderr",      os.path.join(CONFIG_DIR,"agent.log")],
        [NSSM_PATH,"set",SERVICE_NAME,"AppNoConsole",   "1"],
        [NSSM_PATH,"set",SERVICE_NAME,"DisplayName",    "Mediakart Security Agent"],
        [NSSM_PATH,"set",SERVICE_NAME,"Description",    "Manages website policies. Do not stop."],
        [NSSM_PATH,"set",SERVICE_NAME,"Start",          "SERVICE_AUTO_START"],
    ]
    for cmd in cmds:
        subprocess.run(cmd, capture_output=True)

    # Set account — MUST be the logged-in user for window detection to work
    if win_user and win_pass:
        account = f".\\{win_user}" if "\\" not in win_user else win_user
        r = subprocess.run(
            [NSSM_PATH,"set",SERVICE_NAME,"ObjectName", account, win_pass],
            capture_output=True, text=True
        )
        if r.returncode == 0:
            print(f"  ✅ Service account set to: {account}")
        else:
            print(f"  ⚠️  Could not set account ({r.stdout.strip()}) — using LocalSystem")
            subprocess.run([NSSM_PATH,"set",SERVICE_NAME,"ObjectName","LocalSystem"], capture_output=True)
    else:
        subprocess.run([NSSM_PATH,"set",SERVICE_NAME,"ObjectName","LocalSystem"], capture_output=True)
        print("  ⚠️  Running as LocalSystem — browser URL tracking disabled")

    result = subprocess.run([NSSM_PATH,"start",SERVICE_NAME], capture_output=True, text=True)
    if result.returncode == 0:
        print("  ✅ Agent service started"); return True
    print(f"  ⚠️  Service start issue: {result.stdout.strip() or result.stderr.strip()}")
    return False


def install_task_fallback():
    subprocess.run(["schtasks","/Delete","/TN",SERVICE_NAME,"/F"],capture_output=True)
    cmd=["schtasks","/Create","/F","/SC","ONSTART","/RU","SYSTEM","/RL","HIGHEST",
         "/TN",SERVICE_NAME,"/TR",f'"{sys.executable}" "{AGENT_FILE}"',"/DELAY","0000:30"]
    r=subprocess.run(cmd,capture_output=True,text=True)
    if r.returncode==0:
        subprocess.run(["schtasks","/Run","/TN",SERVICE_NAME],capture_output=True)
        print("  ✅ Auto-start task created"); return True
    return False


def main():
    print()
    print("  ╔══════════════════════════════════════════════════╗")
    print("  ║   🛡️   Mediakart Agent Installer v3.0           ║")
    print("  ║   Silent background agent · website control     ║")
    print("  ╚══════════════════════════════════════════════════╝")

    os.makedirs(CONFIG_DIR, exist_ok=True)

    # Step 1: Backend URL
    backend_url = ask_url()

    # Step 2: Company
    print("\n  ╔══════════════════════════════════════════════════╗")
    print("  ║  STEP 2 of 5 — Company Details                  ║")
    print("  ╚══════════════════════════════════════════════════╝")
    company = input("\n  Company Name (must match dashboard exactly): ").strip()

    # Step 3: Employee details
    print("\n  ╔══════════════════════════════════════════════════╗")
    print("  ║  STEP 3 of 5 — Your Details                     ║")
    print("  ╚══════════════════════════════════════════════════╝")
    emp_name  = input("\n  Your Full Name      : ").strip()
    emp_email = input("  Your Work Email     : ").strip()
    while "@" not in emp_email or "." not in emp_email:
        print("  ⚠️  Please enter a valid email address")
        emp_email = input("  Your Work Email     : ").strip()
    department = input("  Department          : ").strip()

    # Step 4: Location
    print("\n  ╔══════════════════════════════════════════════════╗")
    print("  ║  STEP 4 of 5 — Your Office Location             ║")
    print("  ╠══════════════════════════════════════════════════╣")
    for i,loc in enumerate(LOCATIONS,1):
        print(f"  ║   {i}. {loc:<45}║")
    print("  ╚══════════════════════════════════════════════════╝")
    location = None
    while not location:
        choice = input("\n  Enter location number (1-4): ").strip()
        if choice in ["1","2","3","4"]:
            location = LOCATIONS[int(choice)-1]
            print(f"  ✅ Location: {location}")
        else:
            print("  ⚠️  Please enter 1, 2, 3 or 4")

    # Step 5: Register + install
    print("\n  ╔══════════════════════════════════════════════════╗")
    print("  ║  STEP 5 of 5 — Registering & Installing         ║")
    print("  ╚══════════════════════════════════════════════════╝")
    result = register(backend_url, company, emp_name, emp_email, department, location)

    blocked = result.get("policy",{}).get("blocked_urls",[])
    print(f"\n  ✅ Registered! Policy: {len(blocked)} URLs blocked")

    save_config(backend_url, result["token"], result["tenant_id"], result["employee_id"], emp_name)

    # ── Step: Ask for Windows login password for service account ──────────
    print()
    print("  ╔══════════════════════════════════════════════════════╗")
    print("  ║  STEP — Windows Service Account                     ║")
    print("  ║                                                      ║")
    print("  ║  The agent needs your Windows LOGIN PASSWORD to      ║")
    print("  ║  run as your user account (not as SYSTEM).           ║")
    print("  ║                                                      ║")
    print("  ║  WHY: Running as your account lets the agent see     ║")
    print("  ║  which browser tabs and apps you have open.          ║")
    print("  ║  Without this, only basic app names are tracked.     ║")
    print("  ╚══════════════════════════════════════════════════════╝")
    import getpass as _gp
    win_user = _gp.getuser()
    print(f"\n  Windows username detected: {win_user}")
    print("  Enter your Windows login password (input is hidden):")
    win_pass = _gp.getpass("  Password: ").strip()
    if not win_pass:
        print("  ⚠️  No password entered — service will run as LocalSystem")
        print("      (website URL tracking will not work)")
        win_user = None

    nssm_ok = download_nssm()
    if nssm_ok:
        ok = install_service(win_user=win_user, win_pass=win_pass if win_pass else None)
    else:
        ok = False
    if not ok:
        install_task_fallback()

    print()
    print("  ╔══════════════════════════════════════════════════╗")
    print("  ║  ✅  Installation Complete!                      ║")
    print("  ║  Agent runs silently · auto-starts on boot       ║")
    print("  ║  IT Admin controls all restrictions              ║")
    print("  ║  Policy syncs every 30 minutes                   ║")
    print(f" ║  Log: {os.path.join(CONFIG_DIR,'agent.log'):<43}║")
    print("  ╚══════════════════════════════════════════════════╝")
    print()
    input("  Press Enter to close...")


if __name__=="__main__":
    if sys.platform=="win32":
        import ctypes
        if not ctypes.windll.shell32.IsUserAnAdmin():
            ctypes.windll.shell32.ShellExecuteW(None,"runas",sys.executable,' '.join(f'"{a}"' for a in sys.argv),None,1)
            sys.exit()
    main()
