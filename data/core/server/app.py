"""Space core server: one local web app on 127.0.0.1 that hosts the sections (films, disk, dashboards).

Run: data/core/server/run.cmd  (uv installs the dependencies into data/core/server/.venv)
"""
from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import threading
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import quote

HERE = Path(__file__).resolve().parent
DATA_ROOT = HERE.parents[1]  # E:/projects/space/data
for sub in ("core/server", "core/llm", "core/dashboards", "core/tokens", "core/ai", "core/tools",
            "core/settings", "core/agentlog", "core/health", "core/home", "core/search", "integrations/poiskkino",
            "collections/films", "collections/disk", "collections/recipes", "collections/news"):
    sys.path.insert(0, str(DATA_ROOT / sub))

from fastapi import FastAPI, Request, Response  # noqa: E402
from fastapi.responses import HTMLResponse, RedirectResponse  # noqa: E402
from fastapi.staticfiles import StaticFiles  # noqa: E402

import dash  # noqa: E402
import disk  # noqa: E402
import films  # noqa: E402
import news  # noqa: E402
import recipes  # noqa: E402
import showcase  # noqa: E402
import tokens  # noqa: E402
import dash_web  # noqa: E402  (before tokens_web/disk_dash: they append their dashboards to DASHBOARDS)
import disk_web  # noqa: E402
import films_web  # noqa: E402
import tokens_web  # noqa: E402
import disk_dash  # noqa: E402
import tools_web  # noqa: E402
import ai_web  # noqa: E402
import settings_web  # noqa: E402
import recipes_web  # noqa: E402
import news_web  # noqa: E402
import info_web  # noqa: E402
import health_web  # noqa: E402
import search_web  # noqa: E402
import space_web  # noqa: E402
import space_auth  # noqa: E402
import space_net  # noqa: E402
import space_config as cfg  # noqa: E402
import collect  # noqa: E402  (agentlog collector: cleanup)
import settings_store  # noqa: E402
import home as home_stats  # noqa: E402  (счётчики непрочитанного для главной)

films.init_db()
recipes.init_db()
news.init_db()

templates = space_web.templates(HERE / "templates")


async def _agentlog_cleanup_loop():
    """Раз в сутки чистит журнал агентов старше agentlog_keep_days (по умолчанию 60, 0 — вечно).
    Чистится на старте и дальше каждые 24 ч; VACUUM внутри чистки возвращает место файлу."""
    while True:
        try:
            days = settings_store.get_int("agentlog_keep_days", 60)
            if days > 0:
                await asyncio.to_thread(collect.cleanup, days)
        except Exception:  # noqa: BLE001 - чистка не должна ронять сервер, повторится через сутки
            pass
        await asyncio.sleep(24 * 60 * 60)


@asynccontextmanager
async def lifespan(_: FastAPI):
    tasks = [asyncio.create_task(tokens.refresher()),       # keeps token numbers fresh, never raises
             asyncio.create_task(news.refresher()),          # feeds -> agent -> cleanup, never raises
             asyncio.create_task(showcase.refresher()),      # films showcase: once a day, never raises
             asyncio.create_task(_agentlog_cleanup_loop())]  # журнал агентов: чистка по сроку
    yield
    for task in tasks:
        task.cancel()


app = FastAPI(title="Space", docs_url=None, redoc_url=None, lifespan=lifespan)
app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
app.mount("/media/films/posters", StaticFiles(directory=films.POSTERS_DIR), name="posters")
app.mount("/media/recipes/photos", StaticFiles(directory=recipes.PHOTOS_DIR), name="recipe_photos")
app.include_router(films_web.router)
app.include_router(films_web.srouter)
app.include_router(recipes_web.router)
app.include_router(news_web.router)
app.include_router(news_web.srouter)
app.include_router(disk_web.router)
app.include_router(dash_web.router)
app.include_router(disk_dash.router)
app.include_router(tools_web.router)
app.include_router(tokens_web.router)
app.include_router(ai_web.router)
app.include_router(settings_web.router)
app.include_router(info_web.router)
app.include_router(health_web.router)
app.include_router(search_web.router)


# ---------- вход (доступ с телефона/из сети): пароль из space-data/.env ----------
def _safe_next(value: str) -> str:
    v = (value or "/").strip()
    return v if v.startswith("/") and not v.startswith("//") else "/"


@app.middleware("http")
async def access_middleware(request: Request, call_next):
    path = request.url.path
    if not space_auth.enabled() or path.startswith("/static/") or path in ("/login", "/logout"):
        resp = await call_next(request)
    elif space_auth.check_token(request.cookies.get(space_auth.COOKIE)):
        resp = await call_next(request)
    elif request.method in ("GET", "HEAD"):
        return RedirectResponse(f"/login?next={quote(path, safe='/')}", status_code=303)
    else:
        return HTMLResponse("Требуется вход", status_code=401)
    # наши стили и скрипты правятся на лету, а без этого заголовка браузер ходит по эвристике кеша
    # и показывает старую копию. Инциденты: «маленький iframe» 2026-11-17 (старый space.css),
    # «залипшая» кнопка «Переименовать…» 2026-12-01 (старый space.js — no-cache был забыт для js).
    # Вдобавок шаблоны подключают их с ?v=<mtime> (space_web.static_v): смена URL доставляет
    # новую копию даже тому, у кого в кеше ещё лежит «свежая» старая.
    if path in ("/static/space.css", "/static/space.js"):
        resp.headers["Cache-Control"] = "no-cache"
    return resp


@app.get("/login", response_class=HTMLResponse)
def login_page(request: Request, next: str = "/"):
    nxt = _safe_next(next)
    if space_auth.check_token(request.cookies.get(space_auth.COOKIE)):
        return RedirectResponse(nxt, status_code=303)
    return templates.TemplateResponse(request, "login.html", {
        "next": nxt, "error": None,
        "auth_enabled": space_auth.enabled(), "logged": False,
    })


@app.post("/login")
async def login_submit(request: Request):
    form = await request.form()
    nxt = _safe_next(str(form.get("next") or "/"))
    if not space_auth.enabled():
        return RedirectResponse(nxt, status_code=303)
    if space_auth.check_password(str(form.get("password") or "")):
        return space_auth.issue_cookie(RedirectResponse(nxt, status_code=303))
    await asyncio.sleep(0.8)  # перебор пароля — с паузой на попытку
    return templates.TemplateResponse(request, "login.html", {
        "next": nxt, "error": "Неверный пароль",
        "auth_enabled": True, "logged": False,
    }, status_code=401)


@app.get("/logout")
def logout():
    resp = RedirectResponse("/login", status_code=303)
    resp.delete_cookie(space_auth.COOKIE)
    return resp


@app.get("/lan/qr.svg")
def lan_qr():
    """QR of the LAN address for a phone camera (menu ⏻ and «Настройки → Доступ»).
    Empty 404 = nothing to show: the server listens only on this PC or the address is unknown.
    Black on white regardless of the theme — scanners need contrast. No caching: DHCP may
    hand the machine a different address at any time."""
    url = space_net.lan_url()
    if not url:
        return Response(status_code=404)
    import io
    import segno
    buf = io.BytesIO()
    segno.make("http://" + url, error="m").save(buf, kind="svg", border=4, dark="black", light="white")
    return Response(buf.getvalue(), media_type="image/svg+xml",
                    headers={"Cache-Control": "no-store"})


@app.get("/", response_class=HTMLResponse)
def home(request: Request):
    disk_files, disk_folders = disk.counts()
    s = dash.summary() or {}
    return templates.TemplateResponse(request, "home.html", {
        "request": request, "section": "home",
        "films_stats": films.stats(), "disk_files": disk_files, "disk_folders": disk_folders,
        "recipes_stats": recipes.stats(),
        "events": s.get("total", 0), "db_mb": s.get("size_mb", 0),
        "unread": home_stats.unread(),
    })


@app.get("/personal")
def personal():
    """Раздел «Личное» — первый пункт: фильмы."""
    return RedirectResponse("/films", status_code=303)


_restarting = False  # двойной клик по «Перезагрузить» не должен плодить конкурирующие копии


def _hidden_python():
    """pythonw.exe рядом с текущим интерпретатором (вместо python.exe).

    Лаунчер uv (.venv/Scripts/python.exe) перезапускает базовый python, и в этой
    цепочке создаётся видимое консольное окно (инцидент 2026-11-11). pythonw —
    подсистема GUI: консоль не создаётся никогда. Если pythonw нет — тот же exe.
    """
    exe = sys.executable
    if exe.lower().endswith("python.exe"):
        w = exe[:-len("python.exe")] + "pythonw.exe"
        if os.path.exists(w):
            return w
    return exe


def _port_free(timeout: float = 0.4) -> bool:
    """True — на порту никто не слушает (connection refused), т.е. bind пройдёт."""
    import socket
    s = socket.socket()
    s.settimeout(timeout)
    try:
        s.connect(("127.0.0.1", cfg.PORT))
        return False
    except OSError:
        return True
    finally:
        s.close()


def _space_alive(timeout: float = 3.0) -> bool:
    """True — на порту уже отвечает здоровая копия Space (/login открыт без авторизации)."""
    import urllib.request
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{cfg.PORT}/login", timeout=timeout) as r:
            return r.status == 200
    except Exception:  # noqa: BLE001 — любой сбой = живого сервера там нет
        return False


def _wait_port_free(seconds: float = 15.0) -> None:
    """При рестарте из GUI родитель умирает через 0.8 с после спавна ребёнка; ждём его порт,
    чтобы первая попытка бинда не садилась на живой сокет (инцидент «рестарт выключает» 2026-11-19)."""
    import time
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if _port_free():
            return
        time.sleep(0.3)


@app.post("/server/restart")
def server_restart():
    """Spawn a fresh detached copy (logs -> space-data/logs/server.log) and exit this one."""
    global _restarting
    if _restarting:
        return RedirectResponse("/", status_code=303)  # копия уже поднята — вторая не нужна
    _restarting = True
    log = open(cfg.data_dir("logs") / "server.log", "ab", buffering=0)
    env = {**os.environ, "SPACE_TAKEOVER_PID": str(os.getpid())}  # ребёнок дождётся нашей смерти
    subprocess.Popen([_hidden_python(), str(HERE / "app.py")], cwd=str(HERE), env=env,
                     creationflags=0x00000008,  # DETACHED_PROCESS: runs in background
                     stdin=subprocess.DEVNULL, stdout=log, stderr=log, close_fds=True)
    threading.Timer(0.8, lambda: os._exit(0)).start()
    return RedirectResponse("/", status_code=303)


_instance_lock = None  # keep the Windows byte-range lock until the process exits


def _acquire_single_instance() -> None:
    """OS lock, not a PID liveness check: Windows can reuse a stale lock file's PID."""
    import msvcrt
    global _instance_lock
    lock = cfg.data_dir("logs") / "server.lock"
    fd = os.open(str(lock), os.O_RDWR | os.O_CREAT, 0o666)
    handle = os.fdopen(fd, "r+b")
    try:
        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
    except OSError:
        handle.close()
        print(f"server already starting or running (lock {lock}) - exiting", flush=True)
        os._exit(0)
    _instance_lock = handle
    handle.seek(0)
    handle.write(str(os.getpid()).encode("ascii"))
    handle.truncate()
    handle.flush()


def _bind_listen_socket():
    """Свой слушающий сокет с SO_REUSEADDR для uvicorn (uvicorn.run(..., sock=...)).

    asyncio на Windows не ставит SO_REUSEADDR, и после os._exit убитого родителя остаточные
    сокеты держат порт: bind даёт 10048 до минуты, попытки внутри uvicorn.run зависают
    (инцидент «рестарт выключает сервер» 2026-11-19). Свой сокет: bind либо мгновенно
    удался, либо честно бросил OSError — ничего не зависает.
    """
    import socket
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.bind((cfg.HOST, cfg.PORT))
    s.listen(2048)
    s.set_inheritable(False)
    return s


@app.post("/server/stop")
def server_stop():
    threading.Timer(0.8, lambda: os._exit(0)).start()
    return RedirectResponse("/", status_code=303)


if __name__ == "__main__":
    import time
    import socket
    import uvicorn

    # Рестарт из GUI: ребёнок стартует раньше, чем родитель отдал порт (os._exit через 0.8 с
    # после спавна) — сначала ждём его смерти, потом решаем дальше (инцидент 2026-11-19:
    # попытка бинда на живой порт давала лотерею 10048 и выглядела как «выключение»).
    if os.environ.get("SPACE_TAKEOVER_PID"):
        _wait_port_free(15)

    # Дубль запуска (двойной клик run.cmd, рестарт поверх живого): раз на порту отвечает
    # здоровая копия — тихо выходим. Прежняя копия-неудачник зависала и висела зомби.
    if _space_alive():
        print(f"server already running on port {cfg.PORT} - exiting", flush=True)
        os._exit(0)
    _acquire_single_instance()

    # 30 попыток: старая копия может держать порт дольше секунды (живые WS-клиенты,
    # двойной рестарт), а молча умереть — худший исход (инцидент 2026-11-10)
    for attempt in range(30):
        try:
            server_sock = _bind_listen_socket()
        except OSError as e:
            if attempt < 29:
                time.sleep(1)
                continue
            print(f"FATAL: port {cfg.PORT} still busy after 30 attempts ({e!r}), exiting",
                  file=sys.stderr, flush=True)
            os._exit(3)  # жёстко: даже FATAL не должен оставлять висеть процесс-зомби
        try:
            # готовый сокет -> uvicorn.Server.run(sockets=[...]): без его внутренних биндов,
            # где попытки замирали (инцидент 2026-11-19)
            server = uvicorn.Server(uvicorn.Config(app=app, log_level="warning"))
            server.run(sockets=[server_sock])
            break
        except (OSError, SystemExit) as e:
            # uvicorn raises bare SystemExit (code None) on bind failure; OSError for other cases
            server_sock.close()
            if attempt < 29:
                time.sleep(1)
                continue
            print(f"FATAL: uvicorn failed after 30 attempts ({e!r}), exiting",
                  file=sys.stderr, flush=True)
            os._exit(3)
