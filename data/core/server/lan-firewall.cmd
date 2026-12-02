@echo off
rem space: Windows Firewall setup for LAN access to the local server. v3.
rem Self-elevates: double-click -> UAC prompt -> Yes -> done, this window closes itself.
rem What it does and the results: space-data\logs\lan-firewall.log (see lan-firewall.ps1).
rem Recreates rule "space-server-8800" (inbound TCP 8800, any profile) AND disables
rem auto-created Windows "block" rules for python.exe: a block rule beats an allow rule,
rem so the phone saw a white page. The old v2 deleted the rule unelevated (silently failed,
rem duplicates piled up) and added elevated - now everything runs elevated in one go.
rem Remove later: netsh advfirewall firewall delete rule name="space-server-8800"
rem ASCII comments only: UTF-8 Cyrillic breaks the cmd parser.
rem Note: -Verb RunAs ignores -WorkingDirectory, so the script path must be absolute.
powershell -NoProfile -Command "Start-Process -Verb RunAs -Wait -WindowStyle Hidden -FilePath 'powershell.exe' -ArgumentList '-NoProfile','-ExecutionPolicy','Bypass','-File','%~dp0lan-firewall.ps1'"
