"""Консоль pi в AI-вкладке: веб-интерфейс агента поверх `pi --mode rpc`.

Сервер держит один долгоживущий процесс pi (JSONL-команды в stdin, события из stdout)
и мостит его в браузер по WebSocket: команды из браузера идут в stdin, события рассылаются
всем открытым вкладкам. Сессии pi персистентны сами (~/.pi/agent/sessions, группировка по
рабочей папке), поэтому разговор можно продолжить за компом в обычном TUI и наоборот.
Вызовы попадают в журнал агентов расширением из настроек pi.

Доступ: только с этого ПК (loopback-проверка клиента). У агента есть bash, открывать
консоль в сеть раньше появления авторизации нельзя. Смена рабочей папки перезапускает
процесс (cwd в pi — свойство процесса, сессии при этом не теряются).
"""
from __future__ import annotations

import asyncio
import atexit
import json
import os
import subprocess
import threading
import uuid
from concurrent.futures import Future
from pathlib import Path

from fastapi import APIRouter, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse

import settings_store
import space_auth
import space_config as cfg
import space_llm
import space_web

HERE = Path(__file__).resolve().parent
templates = space_web.templates(HERE / "templates")
router = APIRouter(prefix="/console")  # включается в /ai из ai_web

SESSIONS_ROOT = Path(os.environ.get("SPACE_CONSOLE_SESSIONS") or Path.home() / ".pi" / "agent" / "sessions")
COMMAND_TIMEOUT_S = 90


def _default_cwd() -> str:
    """Рабочая папка консоли: последняя использованная или корень репозитория space."""
    saved = settings_store.get("console_cwd")
    if saved:
        return saved
    return str(HERE.parents[2])  # data/core/ai -> репозиторий (parents: core, data, корень)


def _norm_cwd(path: str) -> str:
    return str(path).strip().lower().replace("/", "\\")


def _pi_args() -> list[str]:
    """Команда запуска pi. Тесты подменяют через SPACE_CONSOLE_PI_CMD (JSON-массив)."""
    override = os.environ.get("SPACE_CONSOLE_PI_CMD")
    if override:
        return json.loads(override)
    # node + cli.js, не pi.cmd: без cmd.exe-квотинга (как в space_llm)
    return [*space_llm._pi_cli(), "--mode", "rpc", "-e", str(space_llm.PROVIDER_EXT)]


def list_sessions(cwd: str, limit: int = 30) -> list[dict]:
    """Недавние сессии текущего проекта: сканируем jsonl-файлы, сверяя cwd в заголовке."""
    root = SESSIONS_ROOT
    if not root.is_dir():
        return []
    want = _norm_cwd(cwd)
    items: list[dict] = []
    for f in root.rglob("*.jsonl"):
        try:
            with open(f, encoding="utf-8") as fh:
                head = fh.readline()
                if not head.strip():
                    continue
                header = json.loads(head)
                if _norm_cwd(header.get("cwd", "")) != want:
                    continue
                name, preview = "", ""
                for i, line in enumerate(fh):
                    if i > 150:
                        break
                    try:
                        entry = json.loads(line)
                    except ValueError:
                        continue
                    etype = entry.get("type", "")
                    if not name and "name" in entry and etype != "message":
                        name = str(entry["name"])[:80]
                    if not preview and etype == "message":
                        msg = entry.get("message", {})
                        if msg.get("role") == "user":
                            content = msg.get("content")
                            if isinstance(content, str):
                                preview = content
                            elif isinstance(content, list):
                                preview = " ".join(
                                    b.get("text", "") for b in content
                                    if isinstance(b, dict) and b.get("type") == "text")
                            preview = " ".join(preview.split())[:100]
            st = f.stat()
            items.append({"path": str(f), "name": name, "preview": preview or "(пусто)",
                          "mtime": int(st.st_mtime), "size_kb": round(st.st_size / 1024)})
        except (OSError, ValueError):
            continue
    items.sort(key=lambda x: -x["mtime"])
    return items[:limit]


class PiConsole:
    """Один процесс pi --mode rpc + подписчики-вебсокеты."""

    def __init__(self) -> None:
        self.proc: subprocess.Popen | None = None
        self.cwd: str = ""
        self.loop: asyncio.AbstractEventLoop | None = None
        self.clients: set[WebSocket] = set()
        self.pending: dict[str, Future] = {}
        self.running = False  # агент работает (между agent_start и agent_settled)
        self.ext_status: dict[str, str] = {}   # статусы расширений (ключ -> текст), для реплея новым вкладкам
        self.ext_widgets: dict[str, list] = {}  # виджеты расширений (ключ -> строки)
        self._lock = threading.Lock()
        self._log = None

    # ---------- процесс ----------

    def alive(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def ensure(self, cwd: str) -> None:
        """Живой процесс в той же папке — переиспользуем; иначе (пере)запуск."""
        self.loop = asyncio.get_running_loop()
        if self.alive() and _norm_cwd(self.cwd) == _norm_cwd(cwd):
            return
        self.stop()
        self.cwd = cwd
        self.ext_status.clear()  # новый процесс — статусы придут заново (session_start)
        self.ext_widgets.clear()
        self._log = open(cfg.data_dir("logs") / "pi-console.log", "ab", buffering=0)
        # Скрытая КОНСОЛЬ (не CREATE_NO_WINDOW): у pi нет windowsHide, и его bash-команды —
        # консольные процессы — без своей консоли у родителя получают НОВОЕ ВИДИМОЕ окно.
        # Со скрытой консолью дети наследуют её и окон не открывают (инцидент «висящее cmd»).
        si = subprocess.STARTUPINFO()
        si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        si.wShowWindow = 0  # SW_HIDE — окно новой консоли создаётся сразу скрытым
        self.proc = subprocess.Popen(
            _pi_args(), cwd=cwd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=self._log, encoding="utf-8", errors="replace",
            startupinfo=si, creationflags=subprocess.CREATE_NEW_CONSOLE)
        threading.Thread(target=self._reader, daemon=True, name="pi-rpc-out").start()

    def stop(self) -> None:
        proc, self.proc = self.proc, None
        self.running = False
        if self._log is not None:
            try:
                self._log.close()
            except OSError:
                pass
            self._log = None
        if proc is None:
            return
        for fut in self.pending.values():
            if not fut.done():
                fut.set_exception(RuntimeError("процесс pi перезапущен"))
        self.pending.clear()
        try:
            proc.terminate()
            proc.wait(timeout=5)
        except Exception:
            proc.kill()

    def _reader(self) -> None:
        """Поток чтения stdout: response-ы будущим, события — всем клиентам."""
        proc = self.proc
        assert proc is not None and proc.stdout is not None
        for line in proc.stdout:
            line = line.strip()
            if not line:
                continue
            try:
                record = json.loads(line)
            except ValueError:
                continue
            rtype = record.get("type")
            if rtype == "response":
                fut = self.pending.pop(record.get("id", ""), None)
                if fut is not None and not fut.done():
                    fut.set_result(record)
                continue
            if self.loop is not None:
                self.loop.call_soon_threadsafe(self._on_event, record)
        # EOF: процесс умер
        if self.loop is not None and self.proc is proc:
            code = proc.poll()
            self.proc = None
            for fut in self.pending.values():
                if not fut.done():
                    fut.set_exception(RuntimeError(f"процесс pi завершился (код {code})"))
            self.pending.clear()
            self.loop.call_soon_threadsafe(
                self._broadcast, {"type": "pi_exit", "code": code})

    def _on_event(self, record: dict) -> None:
        rtype = record.get("type")
        if rtype == "agent_start":
            self.running = True
        elif rtype in ("agent_settled",):
            self.running = False
        elif rtype == "extension_ui_request":  # запоминаем статусы/виджеты для реплея перезагрузившимся
            method = record.get("method")
            if method == "setStatus":
                key, text = record.get("statusKey"), record.get("statusText")
                if text:
                    self.ext_status[key] = text
                else:
                    self.ext_status.pop(key, None)
            elif method == "setWidget":
                key, lines = record.get("widgetKey"), record.get("widgetLines")
                if isinstance(lines, list) and lines:
                    self.ext_widgets[key] = lines
                else:
                    self.ext_widgets.pop(key, None)
        self._broadcast(record)
        if rtype == "agent_settled":
            asyncio.create_task(self._push_stats())

    # ---------- команды ----------

    async def command(self, payload: dict, timeout: float = COMMAND_TIMEOUT_S) -> dict:
        if not self.alive():
            raise RuntimeError("процесс pi не запущен")
        cid = uuid.uuid4().hex[:12]
        payload = {**payload, "id": cid}
        fut: Future = Future()
        self.pending[cid] = fut
        try:
            self.send(payload)
            response = await asyncio.wait_for(asyncio.wrap_future(fut), timeout)
        finally:
            self.pending.pop(cid, None)
        if not response.get("success"):
            raise RuntimeError(str(response.get("error", "команда не удалась")))
        return response.get("data") or {}

    def send(self, payload: dict) -> None:
        proc = self.proc
        if proc is None or proc.stdin is None:
            raise RuntimeError("процесс pi не запущен")
        with self._lock:
            proc.stdin.write(json.dumps(payload, ensure_ascii=False) + "\n")
            proc.stdin.flush()

    async def _push_stats(self) -> None:
        try:
            stats = await self.command({"type": "get_session_stats"})
            self._broadcast({"type": "stats", "data": stats})
        except Exception:
            pass  # статистика не критична

    # ---------- клиенты ----------

    def _broadcast(self, record: dict) -> None:
        if not self.clients:
            return
        msg = json.dumps(record, ensure_ascii=False)
        for ws in list(self.clients):
            asyncio.create_task(self._safe_send(ws, msg))

    @staticmethod
    async def _safe_send(ws: WebSocket, msg: str) -> None:
        try:
            await ws.send_text(msg)
        except Exception:
            pass


console = PiConsole()
atexit.register(console.stop)  # при обычном останове сервера; os._exit (кнопка питания) не ловим —
# pi завершается сам по EOF на stdin, когда умирает родитель


# ---------- страница и WebSocket ----------

@router.get("", response_class=HTMLResponse)
def console_page(request: Request):
    return templates.TemplateResponse(
        request, "console.html",
        {"request": request, "section": "ai", "items": _sidebar_items(),
         "item_id": "console", "default_cwd": _default_cwd()})


def _sidebar_items() -> list[dict]:
    return AI_ITEMS


AI_ITEMS = [{"id": "console", "name": "Консоль"}]  # настройки модели переехали в раздел «Настройки»


async def _snapshot(con: PiConsole) -> None:
    """Полное состояние в браузер: параметры, история, модели, список сессий."""
    state = await con.command({"type": "get_state"})
    con._broadcast({"type": "state", "data": state})
    messages = await con.command({"type": "get_messages"})
    con._broadcast({"type": "messages", "data": messages})
    models = await con.command({"type": "get_available_models"})
    con._broadcast({"type": "models", "data": models})
    try:  # уровни размышлений зависят от модели, отдельно от get_state
        levels = await con.command({"type": "get_available_thinking_levels"})
        con._broadcast({"type": "thinking_levels", "data": levels})
    except Exception:
        pass  # старый pi без команды — селектор просто не покажется
    con._broadcast({"type": "sessions", "data": list_sessions(con.cwd),
                    "current": state.get("sessionFile")})
    # реплей статусов/виджетов расширений: они прилетают один раз при старте pi,
    # а перезагрузившаяся вкладка должна увидеть чип коннектора сразу
    for key, text in con.ext_status.items():
        con._broadcast({"type": "extension_ui_request", "method": "setStatus",
                        "statusKey": key, "statusText": text})
    for key, lines in con.ext_widgets.items():
        con._broadcast({"type": "extension_ui_request", "method": "setWidget",
                        "widgetKey": key, "widgetLines": lines})


@router.websocket("/ws")
async def console_ws(ws: WebSocket):
    # агент с bash: либо этот ПК, либо аутентифицированный пользователь из сети (кука входа)
    peer = (ws.client.host or "").lower()
    loopback = peer in ("127.0.0.1", "::1", "localhost", "testclient")
    authed = bool(space_auth.enabled() and space_auth.check_token(ws.cookies.get(space_auth.COOKIE)))
    if not (loopback or authed):
        await ws.close(code=4403)
        return
    await ws.accept()
    console.clients.add(ws)
    try:
        while True:
            raw = await ws.receive_text()
            try:
                msg = json.loads(raw)
            except ValueError:
                continue
            try:
                await _handle(ws, msg)
            except Exception as e:  # ошибки моста не рвут соединение
                await ws.send_text(json.dumps(
                    {"type": "error", "message": str(e)[:300]}, ensure_ascii=False))
    except WebSocketDisconnect:
        pass
    finally:
        console.clients.discard(ws)


async def _handle(ws: WebSocket, msg: dict) -> None:
    mtype = msg.get("type")

    if mtype == "init":
        cwd = str(msg.get("cwd") or _default_cwd()).strip()
        if not Path(cwd).is_dir():
            raise RuntimeError(f"папки нет: {cwd}")
        console.ensure(cwd)
        settings_store.set_value("console_cwd", cwd)
        console._broadcast({"type": "hello", "cwd": console.cwd,
                            "restarted": not console.running})
        await _snapshot(console)
        return

    if not console.alive():
        raise RuntimeError("процесс pi не запущен — обновите страницу")

    if mtype == "prompt":
        text = str(msg.get("text") or "").strip()
        if not text:
            return
        payload = {"type": "prompt", "message": text}
        if console.running:  # во время работы pi требует явное поведение
            payload["streamingBehavior"] = "steer"
        await console.command(payload)
        return

    if mtype == "abort":
        await console.command({"type": "clear_queue"})
        await console.command({"type": "abort"})
        console._broadcast({"type": "state",
                            "data": await console.command({"type": "get_state"})})
        return

    if mtype == "new_session":
        if console.running:
            raise RuntimeError("агент работает — дождись или нажми «Стоп»")
        new_cwd = str(msg.get("cwd") or console.cwd).strip()
        if not Path(new_cwd).is_dir():
            raise RuntimeError(f"папки нет: {new_cwd}")
        if _norm_cwd(new_cwd) != _norm_cwd(console.cwd):
            console.ensure(new_cwd)
            settings_store.set_value("console_cwd", new_cwd)
            console._broadcast({"type": "hello", "cwd": console.cwd, "restarted": True})
        else:
            await console.command({"type": "new_session"})
        await _snapshot(console)
        return

    if mtype == "open_session":
        if console.running:
            raise RuntimeError("агент работает — дождись или нажми «Стоп»")
        await console.command({"type": "switch_session",
                               "sessionPath": msg.get("path")})
        await _snapshot(console)
        return

    if mtype == "delete_session":
        p = Path(str(msg.get("path") or ""))
        try:
            resolved = p.resolve()
            in_root = SESSIONS_ROOT.resolve() in resolved.parents
        except OSError:
            raise RuntimeError("не удалось разобрать путь сессии")
        if not in_root or resolved.suffix != ".jsonl":
            raise RuntimeError("это не файл сессии pi")
        if not resolved.is_file():
            raise RuntimeError("сессия не найдена — обнови список")
        current = None
        if console.alive():  # текущую сессию живого процесса удалять нельзя
            state = await console.command({"type": "get_state"})
            current = state.get("sessionFile")
            if current and _norm_cwd(current) == _norm_cwd(str(resolved)):
                raise RuntimeError("нельзя удалить текущую сессию — сначала открой другую или нажми «＋ Новая»")
        resolved.unlink()
        console._broadcast({"type": "sessions",
                            "data": list_sessions(console.cwd), "current": current})
        return

    if mtype == "set_model":
        model_id = str(msg.get("id") or "")
        if "/" not in model_id:
            raise RuntimeError("модель должна быть «провайдер/id»")
        provider, _, mid = model_id.partition("/")
        await console.command({"type": "set_model", "provider": provider, "modelId": mid})
        console._broadcast({"type": "state",
                            "data": await console.command({"type": "get_state"})})
        try:  # новая модель — другой набор уровней размышлений
            levels = await console.command({"type": "get_available_thinking_levels"})
            console._broadcast({"type": "thinking_levels", "data": levels})
        except Exception:
            pass
        return

    if mtype == "set_thinking":
        level = str(msg.get("level") or "")
        if level not in ("off", "minimal", "low", "medium", "high", "xhigh", "max"):
            raise RuntimeError(f"неизвестный уровень размышлений: {level}")
        await console.command({"type": "set_thinking_level", "level": level})
        console._broadcast({"type": "state",
                            "data": await console.command({"type": "get_state"})})
        return

    if mtype == "dialog_response":
        console.send({"type": "extension_ui_response", "id": msg.get("id"),
                      **{k: v for k, v in msg.items()
                     if k in ("confirmed", "value", "cancelled")}})
        return

    raise RuntimeError(f"неизвестная команда: {mtype}")
