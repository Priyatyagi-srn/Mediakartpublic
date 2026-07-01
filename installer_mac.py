#!/usr/bin/env python3
"""
Mediakart Agent Installer for macOS v1.0
==========================================
Run with: sudo python3 installer_mac.py

Installs agent as a macOS LaunchDaemon:
  - Starts automatically on boot
  - Runs as root (needed to edit /etc/hosts)
  - Completely invisible to the user
  - Logs to ~/Library/Application Support/Mediakart/agent.log
"""
import os
import sys
import json
import socket
import platform
import subprocess
import plistlib
import requests
from pathlib import Path

PLIST_NAME   = 'com.mediakart.agent'
PLIST_PATH   = Path(f'/Library/LaunchDaemons/{PLIST_NAME}.plist')
CONFIG_DIR   = Path.home() / 'Library' / 'Application Support' / 'Mediakart'
CONFIG_FILE  = CONFIG_DIR / 'config.json'
AGENT_FILE   = Path(__file__).parent.absolute() / 'agent_mac.py'
LOG_FILE     = CONFIG_DIR / 'agent.log'
LOCATIONS    = ['Delhi', 'Mumbai', 'Bangalore', 'Rest']

CONFIG_DIR.mkdir(parents=True, exist_ok=True)


def get_mac_address():
    try:
        result = subprocess.run(['ifconfig', 'en0'], capture_output=True, text=True)
        for line in result.stdout.splitlines():
            if 'ether' in line:
                return line.strip().split()[1].upper()
    except Exception:
        pass
    try:
        import uuid
        m = uuid.getnode()
        return ':'.join(f'{(m>>(8*i))&0xff:02X}' for i in reversed(range(6)))
    except Exception:
        return 'unknown'


def get_ip():
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(('8.8.8.8', 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return 'unknown'


def ask_url():
    print()
    print('  ╔══════════════════════════════════════════════════════╗')
    print('  ║  STEP 1 of 5 — IT Admin Dashboard URL               ║')
    print('  ║  Your IT Admin will provide this URL.               ║')
    print('  ║  Example: http://20.40.58.5:4000                    ║')
    print('  ╚══════════════════════════════════════════════════════╝')
    for attempt in range(1, 4):
        raw = input(f'\n  Dashboard URL (attempt {attempt}/3): ').strip().rstrip('/')
        if not raw.startswith('http'):
            print('  ⚠️  Must start with http:// or https://')
            continue
        print(f'  🔄 Testing connection...')
        try:
            r = requests.get(f'{raw}/api/health', timeout=8)
            if r.status_code == 200:
                print('  ✅ Connected!')
                return raw
        except requests.exceptions.ConnectionError:
            print('  ❌ Cannot connect — check IP/port and server status')
        except requests.exceptions.Timeout:
            print('  ❌ Connection timed out')
    print('\n  ❌ Failed after 3 attempts. Contact IT Admin.')
    sys.exit(1)


def register(backend_url, company, reg_code, emp_name, emp_email, dept, location):
    hostname   = socket.gethostname()
    mac        = get_mac_address()
    ip         = get_ip()
    os_info    = f'macOS {platform.mac_ver()[0]}'
    mac_model  = subprocess.run(['sysctl', '-n', 'hw.model'], capture_output=True, text=True).stdout.strip()

    print(f'\n  Device Info:')
    print(f'  Hostname  : {hostname}')
    print(f'  Mac Model : {mac_model}')
    print(f'  IP        : {ip}')
    print(f'  MAC       : {mac}')
    print(f'  OS        : {os_info}')
    print(f'  Location  : {location}')
    print(f'  🔄 Registering...')

    payload = {
        'company_name':   company,
        'reg_code':       reg_code,
        'employee_name':  emp_name,
        'employee_email': emp_email,
        'department':     dept,
        'location':       location,
        'hostname':       hostname,
        'ip_address':     ip,
        'mac_address':    mac,
        'os_info':        os_info,
        'os_type':        'macOS',
    }
    try:
        r = requests.post(f'{backend_url}/api/auth/agent/register', json=payload, timeout=15)
        r.raise_for_status()
        return r.json()
    except requests.exceptions.HTTPError as e:
        err = 'Unknown'
        try: err = e.response.json().get('error', str(e))
        except: pass
        print(f'\n  ❌ {err}')
        sys.exit(1)
    except Exception as e:
        print(f'\n  ❌ {e}')
        sys.exit(1)


def install_launchdaemon():
    """Install as macOS LaunchDaemon — starts on boot, runs as root, invisible."""
    python_path = sys.executable

    plist = {
        'Label': PLIST_NAME,
        'ProgramArguments': [python_path, str(AGENT_FILE)],
        'RunAtLoad': True,
        'KeepAlive': True,
        'StandardOutPath': str(LOG_FILE),
        'StandardErrorPath': str(LOG_FILE),
        'WorkingDirectory': str(AGENT_FILE.parent),
    }

    with open(str(PLIST_PATH), 'wb') as f:
        plistlib.dump(plist, f)

    # Set correct permissions
    subprocess.run(['chown', 'root:wheel', str(PLIST_PATH)], check=True)
    subprocess.run(['chmod', '644', str(PLIST_PATH)], check=True)

    # Unload if already loaded
    subprocess.run(['launchctl', 'unload', str(PLIST_PATH)], capture_output=True)
    # Load the daemon
    result = subprocess.run(['launchctl', 'load', '-w', str(PLIST_PATH)], capture_output=True, text=True)

    if result.returncode == 0:
        print(f'  ✅ LaunchDaemon installed — agent running silently')
        print(f'     Plist : {PLIST_PATH}')
        print(f'     Log   : {LOG_FILE}')
        print(f'     Starts: automatically on every boot')
        return True
    else:
        print(f'  ⚠️  LaunchDaemon issue: {result.stderr}')
        return False


def main():
    print()
    print('  ╔══════════════════════════════════════════════════╗')
    print('  ║   🛡️   Mediakart Agent Installer — macOS        ║')
    print('  ║   Silent background security agent              ║')
    print('  ╚══════════════════════════════════════════════════╝')

    if os.geteuid() != 0:
        print('\n  ❌ Must be run with sudo:')
        print('     sudo python3 installer_mac.py')
        sys.exit(1)

    # Step 1: Backend URL
    backend_url = ask_url()

    # Step 2: Registration Code
    print('\n  ╔══════════════════════════════════════════════════╗')
    print('  ║  STEP 2 of 5 — Registration Code                ║')
    print('  ║  Your IT Admin generates this from dashboard.   ║')
    print('  ║  Example: MK-R4HUL                              ║')
    print('  ╚══════════════════════════════════════════════════╝')
    reg_code = input('\n  Registration Code: ').strip().upper()

    # Step 3: Employee details
    print('\n  ╔══════════════════════════════════════════════════╗')
    print('  ║  STEP 3 of 5 — Your Details                     ║')
    print('  ╚══════════════════════════════════════════════════╝')
    emp_name   = input('\n  Full Name      : ').strip()
    emp_email  = input('  Work Email     : ').strip()
    while '@' not in emp_email or '.' not in emp_email:
        print('  ⚠️  Please enter a valid work email')
        emp_email = input('  Work Email     : ').strip()
    department = input('  Department     : ').strip()

    # Step 4: Location
    print('\n  ╔══════════════════════════════════════════════════╗')
    print('  ║  STEP 4 of 5 — Office Location                  ║')
    for i, loc in enumerate(LOCATIONS, 1):
        print(f'  ║    {i}. {loc:<44}║')
    print('  ╚══════════════════════════════════════════════════╝')
    location = None
    while not location:
        choice = input('\n  Enter number (1-4): ').strip()
        if choice in ['1','2','3','4']:
            location = LOCATIONS[int(choice)-1]
            print(f'  ✅ Location: {location}')
        else:
            print('  ⚠️  Enter 1, 2, 3, or 4')

    # Step 5: Company
    print('\n  ╔══════════════════════════════════════════════════╗')
    print('  ║  STEP 5 of 5 — Registering & Installing         ║')
    print('  ╚══════════════════════════════════════════════════╝')
    company = input('\n  Company Name: ').strip()

    # Register device
    result = register(backend_url, company, reg_code, emp_name, emp_email, department, location)
    blocked = result.get('policy', {}).get('blocked_urls', [])
    print(f'\n  ✅ Registered! Policy: {len(blocked)} URLs blocked')

    # Save config
    CONFIG_FILE.write_text(json.dumps({
        'backend_url':  backend_url,
        'token':        result['token'],
        'tenant_id':    result['tenant_id'],
        'employee_id':  result['employee_id'],
        'os_type':      'macOS',
    }, indent=2))
    print(f'  ✅ Config saved → {CONFIG_FILE}')

    # Install LaunchDaemon
    install_launchdaemon()

    print()
    print('  ╔══════════════════════════════════════════════════╗')
    print('  ║  ✅  Installation Complete!                      ║')
    print('  ║                                                  ║')
    print('  ║  • Agent runs silently in the background        ║')
    print('  ║  • Starts automatically on every reboot         ║')
    print('  ║  • Employee sees nothing                        ║')
    print('  ║  • Website restrictions are now active          ║')
    print('  ║                                                  ║')
    print('  ║  Useful commands (run with sudo):               ║')
    print('  ║  Check status: sudo launchctl list | grep mk    ║')
    print(f' ║  View log    : tail -f {str(LOG_FILE)[:35]}  ║')
    print('  ║  Stop agent  : sudo launchctl unload            ║')
    print('  ║               /Library/LaunchDaemons/           ║')
    print('  ║               com.mediakart.agent.plist         ║')
    print('  ╚══════════════════════════════════════════════════╝')
    print()


if __name__ == '__main__':
    main()
