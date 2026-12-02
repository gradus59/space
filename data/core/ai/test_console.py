"""Тесты консоли pi (моста WebSocket <-> фейковый `pi --mode rpc`).

Запуск: data/core/server/.venv/Scripts/python.exe data/core/ai/test_console.py
Фейковый pi подменяется через SPACE_CONSOLE_PI_CMD, данные — во временную папку.
"""
import json
import os
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
SERVER = HERE.parent / "server"
sys.path.insert(0, str(SERVER))

os.environ["SPACE_DATA"] = tempfile.mkdtemp(prefix="space-console-test-")
os.environ["SPACE_CONSOLE_PI_CMD"] = json.dumps([sys.executable, str(HERE / "fake_pi_rpc.py")])
# сессии — во временном корне, чтобы тест не трогал настоящий ~/.pi/agent/sessions
SESS_ROOT = Path(tempfile.mkdtemp(prefix="space-console-sess-"))
os.environ["SPACE_CONSOLE_SESSIONS"] = str(SESS_ROOT)

import app as space_app  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

CWD = tempfile.mkdtemp(prefix="space-console-cwd-")


def make_session(name: str, text: str) -> str:
    """Файл сессии pi в тестовом корне: заголовок с cwd + сообщение пользователя."""
    p = SESS_ROOT / f"{name}.jsonl"
    p.write_text(json.dumps({"cwd": CWD}) + "\n" +
                 json.dumps({"type": "message", "message": {"role": "user", "content": text}}) + "\n",
                 encoding="utf-8")
    return str(p)

CHECKS = []


def check(name, cond):
    CHECKS.append((name, bool(cond)))
    print(("  ok  " if cond else "FAIL  ") + name)


def recv_until(ws, wanted, limit=200):
    """Принимать записи, пока не придёт запись с type == wanted (она же возвращается)."""
    seen = []
    for _ in range(limit):
        rec = json.loads(ws.receive_text())
        seen.append(rec)
        if rec.get("type") == wanted:
            return rec, seen
    raise AssertionError(f"не дождались {wanted} среди {[s.get('type') for s in seen]}")


def main():
    # сессии и «текущая» для фейка — ДО старта фейкового pi: окружение снапшотится при спавне
    s_old = make_session("old-session", "старый разговор")
    s_cur = make_session("cur-session", "текущий разговор")
    os.environ["SPACE_FAKE_SESSION_FILE"] = s_cur

    with TestClient(space_app.app) as client:
        page = client.get("/ai/console")
        check("страница /ai/console отвечает 200", page.status_code == 200)
        check("на странице есть чат и сайдбар", "c-feed" in page.text and "Консоль" in page.text)

        with client.websocket_connect("/ai/console/ws") as ws:
            ws.send_text(json.dumps({"type": "init", "cwd": CWD}))
            hello, seen = recv_until(ws, "hello")
            check("hello: pi запущен в запрошенной папке", hello.get("cwd") == CWD)
            _, seen2 = recv_until(ws, "sessions")  # снапшот приходит после hello
            types = [s.get("type") for s in seen + seen2]
            check("после init приходит снапшот (state/messages/models/thinking_levels/sessions)",
                  all(t in types for t in ("state", "messages", "models", "thinking_levels", "sessions")))
            levels = [s for s in seen + seen2 if s.get("type") == "thinking_levels"][0]
            check("уровни размышлений приходят списком",
                  levels.get("data", {}).get("levels") == ["off", "low", "medium", "high"])

            ws.send_text(json.dumps({"type": "prompt", "text": "проверка"}))
            settled, seen = recv_until(ws, "agent_settled")
            types = [s.get("type") for s in seen]
            check("стрим: agent_start, message_update, tool_execution_end",
                  all(t in types for t in ("agent_start", "message_update", "tool_execution_end")))
            ends = [s for s in seen if s.get("type") == "message_end"]
            final = [s["message"] for s in ends if s.get("message", {}).get("role") == "assistant"]
            check("итоговое assistant-сообщение с toolCall", final and
                  any(b.get("type") == "toolCall" for b in final[-1]["content"]))

            stats, _ = recv_until(ws, "stats")
            check("после settled приходит статистика (контекст 2.5%)",
                  stats.get("data", {}).get("contextUsage", {}).get("percent") == 2.5)

            ws.send_text(json.dumps({"type": "prompt", "text": "dialog"}))
            dialog, _ = recv_until(ws, "extension_ui_request")
            check("диалог расширения пришёл в браузер", dialog.get("method") == "select")
            ws.send_text(json.dumps({"type": "dialog_response", "id": dialog["id"], "value": "Да"}))
            ack, _ = recv_until(ws, "agent_settled")
            check("ответ диалога уходит в pi", ack.get("type") == "agent_settled")

            ws.send_text(json.dumps({"type": "set_model", "id": "test/m2"}))
            state2, _ = recv_until(ws, "state")
            check("смена модели подтверждена свежим состоянием",
                  state2.get("data", {}).get("model", {}).get("id") == "test-model")

            ws.send_text(json.dumps({"type": "prompt", "text": "status"}))
            st, _ = recv_until(ws, "extension_ui_request")
            check("статус расширения (setStatus коннектора) доходит до браузера",
                  st.get("method") == "setStatus" and st.get("statusText") == "vpn: on")

            ws.send_text(json.dumps({"type": "set_thinking", "level": "high"}))
            stt, _ = recv_until(ws, "state")
            check("смена уровня размышлений подтверждена состоянием",
                  stt.get("data", {}).get("thinkingLevel") == "high")

            # --- сессии: список и удаление ---
            ws.send_text(json.dumps({"type": "new_session"}))  # перечитает список сессий
            sess, _ = recv_until(ws, "sessions")
            paths = [s["path"] for s in sess.get("data", [])]
            check("обе сессии в списке, текущая помечена",
                  s_old in paths and s_cur in paths and sess.get("current") == s_cur)

            ws.send_text(json.dumps({"type": "delete_session", "path": s_cur}))
            errdel, _ = recv_until(ws, "error")
            check("текущую сессию удалить нельзя", "текущую" in errdel.get("message", ""))

            outside = Path(tempfile.mkstemp(suffix=".jsonl")[1])
            ws.send_text(json.dumps({"type": "delete_session", "path": str(outside)}))
            errout, _ = recv_until(ws, "error")
            check("файл вне корня сессий не удаляется", "не файл сессии" in errout.get("message", ""))

            ws.send_text(json.dumps({"type": "delete_session", "path": s_old}))
            sess2, _ = recv_until(ws, "sessions")
            check("старая сессия удалена и исчезла из списка",
                  s_old not in [s["path"] for s in sess2.get("data", [])] and not Path(s_old).exists())

            ws.send_text(json.dumps({"type": "abort"}))
            state3, _ = recv_until(ws, "state")
            check("abort возвращает состояние (isStreaming=false)",
                  state3.get("data", {}).get("isStreaming") is False)
        # websocket закрыт

    failed = [n for n, ok in CHECKS if not ok]
    print(f"\n{len(CHECKS) - len(failed)}/{len(CHECKS)} проверок прошло")
    if failed:
        sys.exit(1)


if __name__ == "__main__":
    try:
        main()
    except AssertionError as e:
        print("FAIL  " + str(e))
        sys.exit(1)
