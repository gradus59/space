@echo off
rem Space: create or upgrade the databases (idempotent, never deletes anything).
rem Runs setup_db.py in the server's uv environment: on a fresh machine uv creates .venv
rem and installs the dependencies first. Same initialisation the server does on first
rem start, plus a report (schema version, tables, quick_check, size).
rem ASCII comments only: UTF-8 Cyrillic breaks the cmd parser.
chcp 65001 >nul
set "HERE=%~dp0"
set "PYEXE=%HERE%.venv\Scripts\python.exe"
if exist "%PYEXE%" (
  "%PYEXE%" "%HERE%setup_db.py"
) else (
  uv run --project "%HERE%." python "%HERE%setup_db.py"
)
echo.
pause
