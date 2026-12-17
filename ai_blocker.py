import hmac
import hashlib
import json
import os
import re
import subprocess
import time

# Single source of truth from AI Blocker/airbind/domains.txt
AI_DOMAINS = [
    "chatgpt.com",
    "chat.openai.com",
    "api.openai.com",
    "openai.com",
    "claude.ai",
    "anthropic.com",
    "api.anthropic.com",
    "gemini.google.com",
    "bard.google.com",
    "aistudio.google.com",
    "notebooklm.google.com",
    "copilot.microsoft.com",
    "perplexity.ai",
    "deepseek.com",
    "chat.deepseek.com",
    "character.ai",
    "poe.com",
    "grok.com",
    "x.ai",
    "chat.mistral.ai",
    "meta.ai",
    "huggingface.co",
    "you.com",
    "phind.com",
    "blackbox.ai",
    "kimi.com",
    "qwen.ai",
    "chat.qwen.ai",
    "pi.ai",
    "jasper.ai",
    "midjourney.com",
    "suno.com",
    "runwayml.com",
    "duck.ai",
]

# Copied from AI Blocker/airbind/chromium-policies.json
CHROMIUM_POLICIES = {
    "GenAiDefaultSettings": 2,
    "GeminiSettings": 1,
    "HelpMeWriteSettings": 2,
    "TabOrganizerSettings": 2,
    "TabCompareSettings": 2,
    "CreateThemesSettings": 2,
    "HistorySearchSettings": 2,
    "LensOverlaySettings": 1,
    "AIModeSettings": 1,
    "HubsSidebarEnabled": False,
    "CopilotPageContext": False,
    "Microsoft365CopilotChatIconEnabled": False,
    "EdgeEntraCopilotPageContext": False,
    "GenAILocalFoundationalModelSettings": 1,
    "BraveAIChatEnabled": False,
}

# Copied from AI Blocker/airbind/firefox-policies.json
FIREFOX_POLICIES = {
    "policies": {
        "Preferences": {
            "browser.ml.enable": {"Value": False, "Status": "locked"},
            "browser.ml.chat.enabled": {"Value": False, "Status": "locked"},
            "browser.ml.chat.menu": {"Value": False, "Status": "locked"},
            "browser.ml.chat.sidebar": {"Value": False, "Status": "locked"},
            "browser.ml.chat.shortcuts": {"Value": False, "Status": "locked"},
            "browser.ml.linkPreview.enabled": {"Value": False, "Status": "locked"},
            "browser.ml.pageAssist.enabled": {"Value": False, "Status": "locked"},
            "browser.tabs.groups.smart.enabled": {"Value": False, "Status": "locked"},
        }
    }
}

APEX_DOMAIN_RE = re.compile(r"^[^.]+\.[^.]+$")
IP_RE = re.compile(r"^[0-9a-fA-F:.]{2,64}$")


def expand_domains(domains=None):
    """Return exact domain names plus www.<apex> for apex domains (matching install-windows.ps1)."""
    source = domains if domains is not None else AI_DOMAINS
    expanded = []
    seen = set()
    for d in source:
        d = d.strip().lower()
        if not d or d.startswith("#"):
            continue
        names = [d]
        if APEX_DOMAIN_RE.match(d):
            names.append(f"www.{d}")
        for name in names:
            if name not in seen:
                seen.add(name)
                expanded.append(name)
    return expanded


def build_hosts_entries(domains=None):
    """Build AirBind hosts-file block entries."""
    lines = ["# BEGIN AIRBIND"]
    for name in expand_domains(domains):
        lines.append(f"0.0.0.0 {name}")
        lines.append(f":: {name}")
    lines.append("# END AIRBIND")
    return "\n".join(lines)


def room_blocker_token(secret_key, room_code):
    """Derive a room-scoped HMAC token for candidate device verification callbacks."""
    key = secret_key.encode("utf-8") if isinstance(secret_key, str) else secret_key
    return hmac.new(key, f"airbind:{room_code}".encode("utf-8"), hashlib.sha256).hexdigest()[:32]


def build_ip_block_rules(ips, domains=None):
    """
    Generate network/gateway AI-blocking rules targeting specific candidate IP addresses
    logged in Airmeet's meeting_logs.
    """
    clean_ips = []
    for ip in ips:
        ip_str = str(ip or "").strip()
        if ip_str and IP_RE.match(ip_str) and ip_str not in clean_ips:
            clean_ips.append(ip_str)

    domain_list = expand_domains(domains)
    iptables_rules = []
    nftables_rules = []
    windows_fw_rules = []

    for ip_addr in clean_ips:
        if ":" in ip_addr:
            # IPv6
            for dom in domain_list[:10]:
                iptables_rules.append(
                    f"ip6tables -I FORWARD -s {ip_addr} -m string --string \"{dom}\" --algo bm -j DROP"
                )
        else:
            for dom in domain_list:
                iptables_rules.append(
                    f"iptables -I FORWARD -s {ip_addr} -m string --string \"{dom}\" --algo bm -j DROP"
                )
        nftables_rules.append(
            f"# Block AI domains for candidate IP {ip_addr} (apply on gateway/DNS resolver)"
        )
        windows_fw_rules.append(
            f"New-NetFirewallRule -DisplayName \"AirBind-Block-{ip_addr}\" -Direction Outbound -RemoteAddress {ip_addr} -Action Block -Enabled True"
        )

    return {
        "target_ips": clean_ips,
        "domains_count": len(domain_list),
        "iptables": iptables_rules,
        "windows_firewall": windows_fw_rules,
        "hosts_block": build_hosts_entries(domains),
    }


def build_windows_script(verify_url="", token="", room_code=""):
    """
    Generate the AirBind Windows PowerShell installer script (adapted from install-windows.ps1)
    with optional Airmeet verification callback so the interviewer sees proof of blocking.
    """
    domains_ps = ", ".join(f'"{d}"' for d in AI_DOMAINS)
    chromium_json = json.dumps(CHROMIUM_POLICIES)
    firefox_json = json.dumps(FIREFOX_POLICIES)
    callback_block = ""
    if verify_url and token:
        callback_block = f"""
# Report verification to Airmeet interviewer dashboard
try {{
  $body = @{{
    token = "{token}"
    room = "{room_code}"
    os_name = "Windows"
    hostname = $env:COMPUTERNAME
    method = "airbind-windows-ps1"
    blocked_domains_count = $domains.Count
  }} | ConvertTo-Json
  Invoke-RestMethod -Uri "{verify_url}" -Method Post -ContentType "application/json" -Body $body | Out-Null
  Write-Host "Airmeet verified: AI blocked on this device ($env:COMPUTERNAME)."
}} catch {{
  Write-Warning "AirBind applied locally, but could not notify Airmeet: $_"
}}
"""

    return f"""#Requires -RunAsAdministrator
# AirBind AI Blocker for Airmeet Interview (Room: {room_code})
param([switch]$Uninstall)
$ErrorActionPreference = "Stop"
$hosts = "$env:SystemRoot\\System32\\drivers\\etc\\hosts"
$begin = "# BEGIN AIRBIND"
$end   = "# END AIRBIND"
$domains = @({domains_ps})

$chromium = @{{}}
('{chromium_json}' | ConvertFrom-Json).PSObject.Properties | ForEach-Object {{ $chromium[$_.Name] = [int]$_.Value }}
$chromiumKeys = @(
  "HKLM:\\SOFTWARE\\Policies\\Google\\Chrome",
  "HKLM:\\SOFTWARE\\Policies\\Microsoft\\Edge",
  "HKLM:\\SOFTWARE\\Policies\\BraveSoftware\\Brave"
)
$osPolicies = [ordered]@{{
  "HKLM:\\SOFTWARE\\Policies\\Microsoft\\Windows\\WindowsCopilot" = @{{ TurnOffWindowsCopilot = 1 }}
  "HKLM:\\SOFTWARE\\Policies\\Microsoft\\Windows\\WindowsAI"      = @{{ DisableAIDataAnalysis = 1; AllowRecallEnablement = 0; DisableClickToDo = 1 }}
}}

function Set-Policies($path, $table) {{
  if (-not (Test-Path $path)) {{ New-Item -Path $path -Force | Out-Null }}
  foreach ($k in $table.Keys) {{ New-ItemProperty -Path $path -Name $k -Value $table[$k] -PropertyType DWord -Force | Out-Null }}
}}
function Clear-Policies($path, $table) {{
  if (-not (Test-Path $path)) {{ return }}
  foreach ($k in $table.Keys) {{ Remove-ItemProperty -Path $path -Name $k -ErrorAction SilentlyContinue }}
}}
function Remove-HostsBlock {{
  $skip = $false
  $out = foreach ($l in Get-Content $hosts) {{
    if ($l -eq $begin) {{ $skip = $true; continue }}
    if ($l -eq $end)   {{ $skip = $false; continue }}
    if (-not $skip) {{ $l }}
  }}
  if ($out) {{ Set-Content -Path $hosts -Value $out -Encoding ASCII }} else {{ Clear-Content $hosts }}
}}
function Add-HostsBlock {{
  $lines = @($begin)
  foreach ($d in $domains) {{
    $names = @($d)
    if ($d -match '^[^.]+\\.[^.]+$') {{ $names += "www.$d" }}
    foreach ($n in $names) {{ $lines += "0.0.0.0 $n"; $lines += ":: $n" }}
  }}
  $lines += $end
  Add-Content -Path $hosts -Value $lines -Encoding ASCII
}}

Remove-HostsBlock
foreach ($p in $chromiumKeys) {{ Clear-Policies $p $chromium }}
foreach ($p in $osPolicies.Keys) {{ Clear-Policies $p $osPolicies[$p] }}

$ffRoot = "$env:ProgramFiles\\Mozilla Firefox"
$ffDir  = "$ffRoot\\distribution"
$ffFile = "$ffDir\\policies.json"
if (Test-Path $ffRoot) {{
  if ($Uninstall) {{
    if (Test-Path "$ffFile.airbind.bak") {{ Move-Item "$ffFile.airbind.bak" $ffFile -Force }}
    elseif (Test-Path $ffFile) {{ Remove-Item $ffFile -Force }}
  }} else {{
    New-Item -ItemType Directory -Path $ffDir -Force | Out-Null
    if ((Test-Path $ffFile) -and -not (Test-Path "$ffFile.airbind.bak")) {{ Copy-Item $ffFile "$ffFile.airbind.bak" }}
    Set-Content -Path $ffFile -Value '{firefox_json}' -Encoding UTF8
  }}
}}

if (-not $Uninstall) {{
  Add-HostsBlock
  foreach ($p in $chromiumKeys) {{ Set-Policies $p $chromium }}
  foreach ($p in $osPolicies.Keys) {{ Set-Policies $p $osPolicies[$p] }}
  try {{ Get-AppxPackage -AllUsers *Copilot* | Remove-AppxPackage -AllUsers -ErrorAction SilentlyContinue }} catch {{}}
  try {{ Disable-WindowsOptionalFeature -Online -FeatureName "Recall" -NoRestart -ErrorAction SilentlyContinue | Out-Null }} catch {{}}
  ipconfig /flushdns | Out-Null
  Write-Host "AirBind AI Blocker installed ({len(AI_DOMAINS)} AI domains + browser/OS policies)."
  {callback_block}
}} else {{
  ipconfig /flushdns | Out-Null
  Write-Host "AirBind AI Blocker uninstalled."
}}
"""


def build_posix_script(os_kind="linux", verify_url="", token="", room_code=""):
    """Generate AirBind Linux/macOS shell blocker script with Airmeet verification callback."""
    hosts_block = build_hosts_entries()
    callback = ""
    if verify_url and token:
        callback = f"""
if command -v curl >/dev/null 2>&1; then
  curl -fsS -X POST "{verify_url}" \\
    -H "Content-Type: application/json" \\
    -d '{{"token":"{token}","room":"{room_code}","os_name":"{os_kind}","hostname":"'"$(hostname)"'","method":"airbind-{os_kind}-sh","blocked_domains_count":{len(AI_DOMAINS)}}}' >/dev/null 2>&1 || true
fi
"""
    return f"""#!/usr/bin/env bash
set -euo pipefail
# AirBind AI Blocker for Airmeet Interview (Room: {room_code}, OS: {os_kind})
HOSTS="/etc/hosts"
if [ "${{1:-}}" = "uninstall" ]; then
  sed -i.airbind.bak '/^# BEGIN AIRBIND$/,/^# END AIRBIND$/d' "$HOSTS"
  echo "AirBind uninstalled."
  exit 0
fi
sed -i.airbind.bak '/^# BEGIN AIRBIND$/,/^# END AIRBIND$/d' "$HOSTS"
cat <<'EOF' >> "$HOSTS"
{hosts_block}
EOF
echo "AirBind blocked {len(AI_DOMAINS)} AI domains in $HOSTS."
{callback}
"""


def init_ai_blocker_tables(db, db_lock):
    """Create SQLite tables for per-room AI blocker state and per-IP device status."""
    with db_lock:
        db.execute(
            "CREATE TABLE IF NOT EXISTS ai_blocker_rooms "
            "(room TEXT PRIMARY KEY, enabled INTEGER, require_verified INTEGER, updated_at REAL)"
        )
        db.execute(
            "CREATE TABLE IF NOT EXISTS ai_blocker_devices "
            "(room TEXT, ip TEXT, name TEXT, email TEXT, user_agent TEXT, status TEXT, "
            "method TEXT, blocked_domains_count INTEGER, os_name TEXT, hostname TEXT, "
            "updated_at REAL, verified_at REAL, PRIMARY KEY (room, ip))"
        )


def get_room_blocker_config(db, db_lock, room_code):
    with db_lock:
        row = db.execute(
            "SELECT enabled, require_verified, updated_at FROM ai_blocker_rooms WHERE room = ?",
            (room_code,),
        ).fetchone()
    if not row:
        return {"enabled": True, "require_verified": False, "updated_at": None}
    return {
        "enabled": bool(row[0]),
        "require_verified": bool(row[1]),
        "updated_at": row[2],
    }


def set_room_blocker_config(db, db_lock, room_code, enabled=None, require_verified=None):
    current = get_room_blocker_config(db, db_lock, room_code)
    new_enabled = current["enabled"] if enabled is None else bool(enabled)
    new_req = current["require_verified"] if require_verified is None else bool(require_verified)
    now = time.time()
    with db_lock:
        db.execute(
            "REPLACE INTO ai_blocker_rooms (room, enabled, require_verified, updated_at) VALUES (?, ?, ?, ?)",
            (room_code, int(new_enabled), int(new_req), now),
        )
    return {"enabled": new_enabled, "require_verified": new_req, "updated_at": now}


def sync_logged_ips(db, db_lock, room_code, auto_block=False):
    """
    Read candidate IPs stored in meeting_logs for `room_code` and ensure each IP
    is tracked in ai_blocker_devices.
    """
    now = time.time()
    with db_lock:
        log_rows = db.execute(
            "SELECT ip, name, email, user_agent, MAX(at) "
            "FROM meeting_logs WHERE room = ? AND ip != '' GROUP BY ip ORDER BY MAX(at) DESC",
            (room_code,),
        ).fetchall()
        for ip_addr, name, email, ua, _ in log_rows:
            existing = db.execute(
                "SELECT status FROM ai_blocker_devices WHERE room = ? AND ip = ?",
                (room_code, ip_addr),
            ).fetchone()
            if not existing:
                initial_status = "ip_blocked" if auto_block else "unverified"
                initial_method = "ip-log-auto-block" if auto_block else ""
                count = len(AI_DOMAINS) if auto_block else 0
                db.execute(
                    "INSERT INTO ai_blocker_devices "
                    "(room, ip, name, email, user_agent, status, method, blocked_domains_count, os_name, hostname, updated_at, verified_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (room_code, ip_addr, name, email, ua, initial_status, initial_method, count, "", "", now, None),
                )
            else:
                db.execute(
                    "UPDATE ai_blocker_devices SET name = ?, email = ?, user_agent = ?, updated_at = ? "
                    "WHERE room = ? AND ip = ?",
                    (name, email, ua, now, room_code, ip_addr),
                )
                if auto_block and existing[0] == "unverified":
                    db.execute(
                        "UPDATE ai_blocker_devices SET status = ?, method = ?, blocked_domains_count = ?, updated_at = ? "
                        "WHERE room = ? AND ip = ?",
                        ("ip_blocked", "ip-log-auto-block", len(AI_DOMAINS), now, room_code, ip_addr),
                    )
        devices = db.execute(
            "SELECT ip, name, email, user_agent, status, method, blocked_domains_count, os_name, hostname, updated_at, verified_at "
            "FROM ai_blocker_devices WHERE room = ? ORDER BY updated_at DESC",
            (room_code,),
        ).fetchall()
    return [
        {
            "ip": r[0],
            "name": r[1],
            "email": r[2],
            "user_agent": r[3],
            "status": r[4],
            "method": r[5],
            "blocked_domains_count": r[6],
            "os_name": r[7],
            "hostname": r[8],
            "updated_at": r[9],
            "verified_at": r[10],
        }
        for r in devices
    ]


def _hosts_file_path():
    if os.name == "nt":
        root = os.environ.get("SystemRoot", r"C:\Windows")
        return os.path.join(root, "System32", "drivers", "etc", "hosts")
    return "/etc/hosts"


def _strip_airbind_hosts_lines(lines):
    out = []
    skip = False
    for line in lines:
        stripped = line.rstrip("\r\n")
        if stripped == "# BEGIN AIRBIND":
            skip = True
            continue
        if stripped == "# END AIRBIND":
            skip = False
            continue
        if not skip:
            out.append(line)
    return out


def apply_local_hosts_block(remove=False):
    """Apply or remove the AirBind hosts-file block on the local machine when permitted."""
    hosts_path = _hosts_file_path()
    try:
        with open(hosts_path, "r", encoding="utf-8", errors="ignore") as fh:
            lines = fh.readlines()
        cleaned = _strip_airbind_hosts_lines(lines)
        if not remove:
            if cleaned and not cleaned[-1].endswith("\n"):
                cleaned[-1] = cleaned[-1] + "\n"
            cleaned.append(build_hosts_entries() + "\n")
        with open(hosts_path, "w", encoding="utf-8") as fh:
            fh.writelines(cleaned)
        if os.name == "nt":
            subprocess.run(["ipconfig", "/flushdns"], check=False, capture_output=True, timeout=5)
        return True
    except OSError:
        return False


def apply_local_firewall_if_enabled(ips):
    """
    Opt-in local OS/gateway enforcement when AIRBIND_FIREWALL_APPLY=1 is set.
    Applies the AirBind hosts block (blocking all AI_DOMAINS) and IP-scoped rules.
    Disabled by default so web servers / tests never mutate the host OS unexpectedly.
    """
    if os.environ.get("AIRBIND_FIREWALL_APPLY") != "1":
        return {"applied": False, "reason": "AIRBIND_FIREWALL_APPLY!=1"}
    hosts_ok = apply_local_hosts_block(remove=False)
    applied = []
    for ip_addr in ips:
        if not IP_RE.match(str(ip_addr)):
            continue
        if os.name != "nt":
            for dom in expand_domains():
                check_cmd = ["iptables", "-C", "FORWARD", "-s", ip_addr, "-m", "string", "--string", dom, "--algo", "bm", "-j", "DROP"]
                add_cmd = ["iptables", "-I", "FORWARD", "-s", ip_addr, "-m", "string", "--string", dom, "--algo", "bm", "-j", "DROP"]
                try:
                    res = subprocess.run(check_cmd, check=False, capture_output=True, timeout=5)
                    if res.returncode != 0:
                        subprocess.run(add_cmd, check=False, capture_output=True, timeout=5)
                except OSError:
                    break
        applied.append(ip_addr)
    return {"applied": True, "hosts_updated": hosts_ok, "ips": applied}


def block_room_ips(db, db_lock, room_code, target_ip=None):
    """
    Mark logged candidate IPs in `room_code` as blocked (unless already device-verified)
    and return updated devices + IP-targeted rules.
    """
    devices = sync_logged_ips(db, db_lock, room_code, auto_block=False)
    now = time.time()
    target_ips = []
    with db_lock:
        for dev in devices:
            ip_addr = dev["ip"]
            if target_ip and ip_addr != target_ip:
                continue
            target_ips.append(ip_addr)
            if dev["status"] != "verified":
                db.execute(
                    "UPDATE ai_blocker_devices SET status = ?, method = ?, blocked_domains_count = ?, updated_at = ? "
                    "WHERE room = ? AND ip = ?",
                    ("ip_blocked", "ip-log-auto-block", len(AI_DOMAINS), now, room_code, ip_addr),
                )
    apply_local_firewall_if_enabled(target_ips)
    updated_devices = sync_logged_ips(db, db_lock, room_code, auto_block=False)
    rules = build_ip_block_rules([d["ip"] for d in updated_devices])
    return updated_devices, rules


def record_device_verification(
    db,
    db_lock,
    room_code,
    ip_addr,
    os_name="",
    hostname="",
    method="airbind-device",
    blocked_domains_count=None,
):
    """Record proof from the candidate's device that AirBind AI blocking is active."""
    now = time.time()
    count = int(blocked_domains_count) if blocked_domains_count is not None else len(AI_DOMAINS)
    sync_logged_ips(db, db_lock, room_code, auto_block=False)
    with db_lock:
        existing = db.execute(
            "SELECT 1 FROM ai_blocker_devices WHERE room = ? AND ip = ?",
            (room_code, ip_addr),
        ).fetchone()
        if existing:
            db.execute(
                "UPDATE ai_blocker_devices SET status = ?, method = ?, blocked_domains_count = ?, "
                "os_name = ?, hostname = ?, updated_at = ?, verified_at = ? WHERE room = ? AND ip = ?",
                ("verified", method, count, os_name, hostname, now, now, room_code, ip_addr),
            )
        else:
            db.execute(
                "INSERT INTO ai_blocker_devices "
                "(room, ip, name, email, user_agent, status, method, blocked_domains_count, os_name, hostname, updated_at, verified_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (room_code, ip_addr, "", "", "", "verified", method, count, os_name, hostname, now, now),
            )
    return sync_logged_ips(db, db_lock, room_code, auto_block=False)
