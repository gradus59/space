@echo off
rem Space: local server on http://127.0.0.1:8800 (data in %%SPACE_DATA%% or <repo>\space-data)
chcp 65001 >nul
rem Server control: web UI (power menu in the header). Logs: space-data\logs\*.log
rem If the server is already running - just open the browser, do not start a second copy.
rem
rem Fully hidden launch (2026-11-09): a double-clicked .cmd always opens its own console
rem window, so the very first thing the script does is re-run ITSELF hidden and exit.
rem The visible window lives a split second; everything else happens in the hidden copy.
rem ASCII comments only: UTF-8 Cyrillic breaks the cmd parser.

if not defined SPACE_HIDDEN_LAUNCH (
  rem Fresh machine without .venv needs uv; if it is missing the hidden launch would die silently.
  if not exist "%~dp0.venv\Scripts\pythonw.exe" (
    where uv >nul 2>&1 || (
      echo uv not found. Install it from https://docs.astral.sh/uv/ and run this file again.
      pause
      exit /b 1
    )
  )
  set "SPACE_HIDDEN_LAUNCH=1"
  powershell -NoProfile -Command "Start-Process -WindowStyle Hidden -FilePath '%COMSPEC%' -ArgumentList '/c','\"%~f0\"'"
  exit /b 0
)

set "URL=http://127.0.0.1:8800/"
set "CURL=%SystemRoot%\System32\curl.exe"
set "LOGDIR=%~dp0..\..\..\space-data\logs"
if not exist "%LOGDIR%" mkdir "%LOGDIR%"

%CURL% -s -o NUL -m 2 %URL% && (
  start "" %URL%
  exit /b 0
)

set "PYEXE=%~dp0.venv\Scripts\pythonw.exe"
rem pythonw (not python): GUI subsystem, no console window ever - the uv venv
rem launcher python.exe re-execs base python and that chain shows a console (2026-11-11)
if exist "%PYEXE%" (
  powershell -NoProfile -Command "Start-Process -WindowStyle Hidden -FilePath '%PYEXE%' -ArgumentList 'app.py' -WorkingDirectory '%~dp0.' -RedirectStandardOutput '%LOGDIR%\server-out.log' -RedirectStandardError '%LOGDIR%\server-err.log'"
) else (
  rem fresh machine without .venv: uv creates the env and installs dependencies
  powershell -NoProfile -Command "Start-Process -WindowStyle Hidden -FilePath 'uv' -ArgumentList 'run','--project','%~dp0.','pythonw','app.py' -WorkingDirectory '%~dp0.' -RedirectStandardOutput '%LOGDIR%\server-out.log' -RedirectStandardError '%LOGDIR%\server-err.log'"
)

for /l %%i in (1,1,20) do (
  %CURL% -s -o NUL -m 1 %URL% && goto open
  %SystemRoot%\System32\timeout.exe /t 1 /nobreak >nul
)
:open
start "" %URL%
