# space: Windows Firewall setup for LAN access to the local server.
# Runs elevated (lan-firewall.cmd self-elevates). Details go to space-data\logs\lan-firewall.log.
# Idempotent: safe to run again. Comments in English: ASCII-only files survive cmd/PS codepages.
#
# What it does:
#   1. Recreates the allow rule "space-server-8800" (inbound TCP 8800, any network profile).
#   2. Disables enabled inbound BLOCK rules for python (auto-created by the Windows security
#      prompt when python first listened). In Windows Firewall a block rule beats an allow
#      rule, so the phone saw a white page: python.exe was blocked on the "Public" profile
#      and our allow rule could not win. Rules are disabled, not deleted - python stays
#      closed everywhere except port 8800 (default inbound action is block).
#   3. Logs every enabled inbound block rule (any program) to help with leftovers,
#      e.g. a third-party firewall.

$ErrorActionPreference = 'Continue'

$logdir = Join-Path $PSScriptRoot '..\..\..\space-data\logs'
if (-not (Test-Path $logdir)) { New-Item -ItemType Directory -Path $logdir -Force | Out-Null }
$log = Join-Path $logdir 'lan-firewall.log'

function Log($msg) {
    $line = '{0}  {1}' -f (Get-Date -Format 'yyyy-MM-dd HH:mm:ss'), $msg
    Add-Content -Path $log -Value $line -Encoding UTF8
    Write-Host $line
}

if (-not ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()
        ).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    Log 'ERROR: not elevated - run lan-firewall.cmd instead'
    exit 1
}

Log '=== lan-firewall start'

# 1) allow rule for the space server (recreate - the old script could leave duplicates)
Get-NetFirewallRule -DisplayName 'space-server-8800' -ErrorAction SilentlyContinue | ForEach-Object {
    Log ('removed old rule "{0}"' -f $_.DisplayName)
    $_ | Remove-NetFirewallRule
}
New-NetFirewallRule -DisplayName 'space-server-8800' -Direction Inbound -Action Allow `
    -Protocol TCP -LocalPort 8800 -Profile Any -ErrorAction Stop | Out-Null
Log 'created rule "space-server-8800": inbound, allow, TCP 8800, profile any'

# 2) disable inbound block rules for python (block rules beat allow rules)
$py = @(Get-NetFirewallApplicationFilter -ErrorAction SilentlyContinue | Where-Object { $_.Program -like '*python*' })
$programs = @($py | Select-Object -ExpandProperty Program -Unique)
Log ('python application rules found for: {0}' -f ($programs -join ', '))

$blocked = @()
if ($py.Count -gt 0) {
    $blocked = @(Get-NetFirewallRule -AssociatedNetFirewallApplicationFilter $py -ErrorAction SilentlyContinue | Where-Object {
            $_.Enabled -eq 'True' -and $_.Action -eq 'Block' -and $_.Direction -eq 'Inbound'
        })
}
foreach ($r in $blocked) {
    $r | Disable-NetFirewallRule
    Log ('disabled block rule: "{0}" profile(s)={1}' -f $r.DisplayName, ($r.Profile -join '+'))
}
# complement sweep by display name in case a rule is not tied to the program filter
foreach ($r in @(Get-NetFirewallRule -DisplayName 'Python*' -ErrorAction SilentlyContinue | Where-Object {
            $_.Enabled -eq 'True' -and $_.Action -eq 'Block' -and $_.Direction -eq 'Inbound'
        })) {
    if ($blocked.Name -notcontains $r.Name) {
        $r | Disable-NetFirewallRule
        Log ('disabled block rule by name: "{0}" profile(s)={1}' -f $r.DisplayName, ($r.Profile -join '+'))
    }
}
if ($blocked.Count -eq 0) { Log 'no enabled inbound block rules tied to python found' }

# 3) diagnostics: what is still blocking inbound, and firewall profile state
foreach ($r in @(Get-NetFirewallRule -Direction Inbound -Action Block -Enabled True -ErrorAction SilentlyContinue)) {
    Log ('still enabled inbound block rule: "{0}" profile(s)={1}' -f $r.DisplayName, ($r.Profile -join '+'))
}
foreach ($p in @(Get-NetFirewallProfile)) {
    Log ('profile {0}: enabled={1}, default inbound={2}' -f $p.Name, $p.Enabled, $p.DefaultInboundAction)
}

Log '=== lan-firewall done'
