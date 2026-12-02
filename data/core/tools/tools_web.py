"""Tools section: one window for the agent environment — pi (always) and, when SPACE_CONNECTOR
points to the connector repo, the connector (left bar, status, buttons). Without the variable the
connector is absent entirely: no item, no page, no buttons.

Connector: repo presence (path from space_config), build binaries,
pi-package registration, live tunnel (TCP 127.0.0.1:13128) and a "Включить" button that starts
connector-tray.exe from the repo root — the tray owns connecting/disconnecting (it calls the
connector's own start.ps1), logging and rollback, space never touches those.
pi: PATH + version, python (the agent journal extension needs it), extension registrations
in ~/.pi/agent/settings.json. Install: npm for pi, winget for python, careful settings.json
edit (with a backup) for raw .ts extensions, `pi install` for the connector package.
"""
from __future__ import annotations

import ctypes
import json
import shutil
import socket
import subprocess
import sys
from ctypes import wintypes
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse

import space_config as cfg
import space_web

HERE = Path(__file__).resolve().parent
templates = space_web.templates(HERE / "templates")
router = APIRouter(prefix="/tools")

# Коннектор — только когда задан SPACE_CONNECTOR (внешний репозиторий). Иначе его нет нигде.
CONNECTOR_REPO = cfg.CONNECTOR_REPO
CONNECTOR_PORT = 13128
CONNECTOR_PACKAGE = CONNECTOR_REPO / "data" / "integrations" / "pi" if CONNECTOR_REPO else None
CONNECTOR_TRAY = CONNECTOR_REPO / "connector-tray.exe" if CONNECTOR_REPO else None  # значок у часов
CONNECTOR_BINS = [  # console prefers the reconnect-build tree, n9-build is the fresh build
    CONNECTOR_REPO / "data" / ".cache" / "reconnect-build" / "bin" / "connector-native.exe",
    CONNECTOR_REPO / "data" / ".cache" / "n9-build" / "bin" / "connector-native.exe",
] if CONNECTOR_REPO else []

TOOLS_ITEMS = ([{"id": "connector", "name": "Коннектор"}] if CONNECTOR_REPO else []) + [
    {"id": "pi", "name": "pi"}]

PI_SETTINGS = Path.home() / ".pi" / "agent" / "settings.json"
NPM_PACKAGE = "@earendil-works/pi-coding-agent"

# id -> what "installed" means: source files exist and the path is registered in settings
SOURCES: dict[str, dict] = {
    "agentlog": {"name": "Журнал агентов · расширение pi",
                 "path": cfg.REPO / "data" / "core" / "agentlog" / "pi",
                 "registry": "extensions"},
    "llm": {"name": "Локальные модели (LM Studio) · провайдер space в pi",
            "path": cfg.REPO / "data" / "core" / "llm" / "pi-provider.ts",
            "registry": "extensions"},
    "router": {"name": "Думатель / делатель · расширение pi",
               "path": cfg.REPO / "data" / "core" / "ai" / "pi-router",
               "registry": "extensions"},
}
if CONNECTOR_REPO:
    SOURCES["connector"] = {"name": "Коннектор · пакет pi", "path": CONNECTOR_PACKAGE, "registry": "packages"}


def _ctx(request: Request, **kw) -> dict:
    return {"request": request, "section": "tools", "items": TOOLS_ITEMS, **kw}


def _settings() -> dict:
    try:
        return json.loads(PI_SETTINGS.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _run(cmd: str, timeout: int = 120) -> bool:
    """Commands are built from internal constants only, no user input reaches them."""
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, shell=True)
        return r.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def _norm(p) -> str:
    return str(p).replace("\\", "/").rstrip("/").lower()


def _tcp_up(port: int) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.3):
            return True
    except OSError:
        return False


class _ProcessEntry(ctypes.Structure):
    # PROCESSENTRY32W from tlhelp32.h; th32DefaultHeapID is pointer-sized.
    _fields_ = [
        ("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD),
        ("th32ProcessID", wintypes.DWORD), ("th32DefaultHeapID", ctypes.c_size_t),
        ("th32ModuleID", wintypes.DWORD), ("cntThreads", wintypes.DWORD),
        ("th32ParentProcessID", wintypes.DWORD), ("pcPriClassBase", wintypes.LONG),
        ("dwFlags", wintypes.DWORD), ("szExeFile", wintypes.WCHAR * 260),
    ]


def _tray_up() -> bool:
    """Check the running tray's executable path without launching a console process."""
    if sys.platform != "win32":
        return False
    k32 = ctypes.windll.kernel32
    k32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    k32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    first, next_process = k32.Process32FirstW, k32.Process32NextW
    for step in (first, next_process):
        step.argtypes = [wintypes.HANDLE, ctypes.POINTER(_ProcessEntry)]
        step.restype = wintypes.BOOL
    k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    k32.OpenProcess.restype = wintypes.HANDLE
    image_path = k32.QueryFullProcessImageNameW
    image_path.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR,
                           ctypes.POINTER(wintypes.DWORD)]
    image_path.restype = wintypes.BOOL
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    k32.CloseHandle.restype = wintypes.BOOL

    want = _norm(CONNECTOR_TRAY.absolute())
    image_name = CONNECTOR_TRAY.name.lower()
    snapshot = k32.CreateToolhelp32Snapshot(0x00000002, 0)  # TH32CS_SNAPPROCESS
    if snapshot == ctypes.c_void_p(-1).value:  # INVALID_HANDLE_VALUE
        return False
    try:
        entry = _ProcessEntry(dwSize=ctypes.sizeof(_ProcessEntry))
        found = first(snapshot, ctypes.byref(entry))
        while found:
            if entry.szExeFile.lower() == image_name:
                process = k32.OpenProcess(0x1000, False, entry.th32ProcessID)  # QUERY_LIMITED_INFORMATION
                if process:
                    try:
                        path = ctypes.create_unicode_buffer(32768)
                        size = wintypes.DWORD(len(path))
                        if image_path(process, 0, path, ctypes.byref(size)) and _norm(path.value) == want:
                            return True
                    finally:
                        k32.CloseHandle(process)
            found = next_process(snapshot, ctypes.byref(entry))
        return False
    finally:
        k32.CloseHandle(snapshot)


def _register_extension(path: Path) -> bool:
    """Raw .ts extensions are not `pi install`-able: edit the extensions array carefully."""
    s = _settings()
    if not s:
        return False
    exts = s.setdefault("extensions", [])
    key = path.resolve().as_posix()
    if _norm(key) not in {_norm(x) for x in exts}:
        exts.append(key)
    try:
        shutil.copy2(PI_SETTINGS, PI_SETTINGS.parent / (PI_SETTINGS.name + ".bak"))
        tmp = PI_SETTINGS.parent / (PI_SETTINGS.name + ".tmp")
        tmp.write_text(json.dumps(s, ensure_ascii=False), encoding="utf-8")
        tmp.replace(PI_SETTINGS)
        return True
    except OSError:
        return False


def pi_status() -> dict:
    pi_exe = shutil.which("pi")
    pi_ver = ""
    if pi_exe:
        try:
            r = subprocess.run('"' + pi_exe + '" --version', capture_output=True,
                               text=True, timeout=20, shell=True)
            pi_ver = (r.stdout or r.stderr or "").strip()
        except (OSError, subprocess.TimeoutExpired):
            pass
    s = _settings()
    registered = {k: {_norm(x) for x in s.get(k, [])} for k in ("extensions", "packages")}
    components = []
    for cid, info in SOURCES.items():
        src: Path = info["path"]
        on_disk = src.exists()
        reg = _norm(src) in registered[info["registry"]]
        if on_disk and reg:
            detail = str(src)
        elif on_disk:
            detail = f"исходники есть, не зарегистрировано ({info['registry']})"
        else:
            detail = f"не найдено: {src}"
        components.append({"id": cid, "name": info["name"], "ok": on_disk and reg,
                           "on_disk": on_disk, "registered": reg, "detail": detail,
                           "installable": cid != "connector" or on_disk})
    return {"pi": {"ok": bool(pi_exe), "version": pi_ver, "path": pi_exe or ""},
            "python": {"ok": bool(shutil.which("python")),
                       "path": shutil.which("python") or "",
                       "winget": bool(shutil.which("winget"))},
            "components": components}


def connector_status() -> dict:
    s = _settings()
    pkgs = {_norm(x) for x in s.get("packages", [])}
    package_reg = _norm(CONNECTOR_PACKAGE) in pkgs
    bins = [p for p in CONNECTOR_BINS if p.exists()]
    tray = CONNECTOR_TRAY.exists()
    return {"repo": str(CONNECTOR_REPO), "repo_ok": CONNECTOR_REPO.exists(),
            "bins": bins, "bins_ok": bool(bins),
            "tray": str(CONNECTOR_TRAY), "tray_ok": tray, "tray_up": tray and _tray_up(),
            "running": _tcp_up(CONNECTOR_PORT), "port": CONNECTOR_PORT,
            "package_reg": package_reg,
            "package_path": str(CONNECTOR_PACKAGE)}


def _no_connector() -> HTTPException:
    return HTTPException(404, "Коннектор не настроен (SPACE_CONNECTOR не задан).")


@router.get("", response_class=HTMLResponse)
def root():
    return RedirectResponse("/tools/connector" if CONNECTOR_REPO else "/tools/pi")


@router.get("/connector", response_class=HTMLResponse)
def connector(request: Request, tray: str = "", err: str = ""):
    if not CONNECTOR_REPO:
        raise _no_connector()
    return templates.TemplateResponse(
        request, "connector.html", _ctx(request, item_id="connector",
                                        c=connector_status(), tray=tray, err=err))


@router.get("/pi", response_class=HTMLResponse)
def pi(request: Request, ok: str = "", err: str = ""):
    return templates.TemplateResponse(
        request, "pi.html", _ctx(request, item_id="pi", s=pi_status(),
                                 okmsg=ok, errmsg=err, connector=bool(CONNECTOR_REPO),
                                 settings_path=str(PI_SETTINGS), npm_pkg=NPM_PACKAGE))


@router.post("/install/{cid}")
def install(cid: str):
    if cid == "connector" and not CONNECTOR_REPO:
        raise _no_connector()
    if cid == "pi":
        ok = _run(f'npm install -g {NPM_PACKAGE}', timeout=600)
    elif cid == "python":
        ok = _run('winget install --id Python.Python.3.12 -e --accept-source-agreements '
                  '--accept-package-agreements', timeout=600) if shutil.which("winget") else False
    elif cid in ("agentlog", "llm", "router"):
        ok = SOURCES[cid]["path"].exists() and _register_extension(SOURCES[cid]["path"])
    elif cid == "connector":
        pi_exe = shutil.which("pi")
        if not pi_exe or not CONNECTOR_PACKAGE.exists():
            return RedirectResponse("/tools/connector?err=connector", status_code=303)
        ok = _run(f'"{pi_exe}" install "{CONNECTOR_PACKAGE.as_posix()}"', timeout=120)
    else:
        return RedirectResponse("/tools/pi?err=unknown", status_code=303)
    back = "/tools/connector" if cid == "connector" else "/tools/pi"
    return RedirectResponse(f"{back}?{'ok' if ok else 'err'}={cid}", status_code=303)


@router.post("/connector/connect")
def connect():
    """Запускает значок коннектора у часов (connector-tray.exe) — без аргументов и без консоли.

    Трей сам показывает состояние и даёт «Подключить»/«Отключить»: он вызывает те же
    start.ps1 -Connect / -Disconnect. Имя берётся из константы, пользовательский ввод в
    команду не попадает.
    """
    if not CONNECTOR_REPO:
        raise _no_connector()
    if not CONNECTOR_TRAY.exists():
        return RedirectResponse("/tools/connector?err=tray", status_code=303)
    if _tray_up():  # вкладка могла быть открыта давно: второй экземпляр значка не нужен
        return RedirectResponse("/tools/connector", status_code=303)
    # Без окна консоли (в репозитории может лежать консольная сборка под тем же именем)
    CREATE_NO_WINDOW = 0x08000000
    try:
        subprocess.Popen([str(CONNECTOR_TRAY)], cwd=str(CONNECTOR_REPO),
                         creationflags=CREATE_NO_WINDOW)
        return RedirectResponse("/tools/connector?tray=1", status_code=303)
    except OSError:
        return RedirectResponse("/tools/connector?err=start", status_code=303)
