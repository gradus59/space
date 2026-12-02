"""Фейковый pi --mode rpc для тестов консоли: отвечает на команды и стримит события."""
import json
import os
import sys
import tempfile


def send(obj):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def ok(cid, command, data=None):
    send({"id": cid, "type": "response", "command": command, "success": True, "data": data or {}})


def main():
    thinking = "medium"  # текущий уровень размышлений (меняется set_thinking_level)

    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        cmd = json.loads(line)
        t, cid = cmd.get("type"), cmd.get("id")

        if t == "get_state":
            ok(cid, t, {"model": {"id": "test-model", "name": "Test Model", "provider": "test",
                                  "api": "x"},
                        "thinkingLevel": thinking, "isStreaming": False,
                        "sessionId": "abc123def456",
                        "sessionFile": os.environ.get("SPACE_FAKE_SESSION_FILE") or os.path.join(tempfile.gettempdir(), "space-fake-sess.jsonl"),
                        "sessionName": "тест-сессия", "messageCount": 2})
        elif t == "get_messages":
            ok(cid, t, {"messages": [
                {"role": "user", "content": "привет", "timestamp": 1731000000000},
                {"role": "assistant", "content": [{"type": "text", "text": "Привет! **Как дела?**"}],
                 "api": "x", "provider": "test", "model": "test-model",
                 "usage": {"totalTokens": 10, "cost": {"total": 0}},
                 "stopReason": "stop", "timestamp": 1731000001000}]})
        elif t == "get_available_models":
            ok(cid, t, {"models": [
                {"id": "m1", "name": "Model One", "provider": "test"},
                {"id": "m2", "name": "Model Two", "provider": "test"}]})
        elif t == "prompt":
            ok(cid, t, {"disposition": "started"})
            text = cmd.get("message", "")
            if text == "status":  # сценарий статусов расширений (как коннектор)
                send({"type": "extension_ui_request", "id": "st1", "method": "setStatus",
                      "statusKey": "connector", "statusText": "vpn: on"})
                send({"type": "agent_settled", "aborted": False})
                continue
            if text == "dialog":  # сценарий проверки диалогов расширений
                send({"type": "extension_ui_request", "id": "dlg1", "method": "select",
                      "title": "Разрешить действие?", "options": ["Да", "Нет"]})
                continue
            send({"type": "agent_start"})
            send({"type": "message_start", "message": {"role": "user", "content": text, "timestamp": 1}})
            send({"type": "message_end", "message": {"role": "user", "content": text, "timestamp": 1}})
            send({"type": "message_start", "message": {"role": "assistant", "content": [],
                                                       "stopReason": "pending"}})
            send({"type": "message_update", "usage": {},
                  "assistantMessageEvent": {"type": "text_delta", "contentIndex": 0, "delta": "Ответ "}})
            send({"type": "message_update", "usage": {},
                  "assistantMessageEvent": {"type": "toolcall_start", "contentIndex": 1,
                                            "id": "call_1", "toolName": "bash"}})
            send({"type": "tool_execution_start", "toolCallId": "call_1", "toolName": "bash",
                  "args": {"command": "echo hi"}})
            send({"type": "tool_execution_end", "toolCallId": "call_1", "toolName": "bash",
                  "result": {"content": [{"type": "text", "text": "hi"}], "details": {}},
                  "isError": False, "durationMs": 12})
            send({"type": "message_end", "message": {
                "role": "assistant",
                "content": [{"type": "text", "text": "Ответ готов"},
                            {"type": "toolCall", "id": "call_1", "name": "bash",
                             "arguments": {"command": "echo hi"}}],
                "api": "x", "provider": "test", "model": "test-model",
                "usage": {"totalTokens": 42, "cost": {"total": 0.01}},
                "stopReason": "stop", "timestamp": 2}})
            send({"type": "agent_settled", "aborted": False})
        elif t == "extension_ui_response":
            send({"type": "agent_settled", "aborted": False})  # сигнал: ответ доставлен
        elif t == "get_session_stats":
            ok(cid, t, {"tokens": {"total": 4200}, "cost": 0.05,
                        "contextUsage": {"tokens": 5000, "contextWindow": 200000, "percent": 2.5}})
        elif t == "set_model":
            ok(cid, t, {"id": cmd.get("modelId"), "name": cmd.get("modelId"),
                        "provider": cmd.get("provider")})
        elif t == "get_available_thinking_levels":
            ok(cid, t, {"levels": ["off", "low", "medium", "high"]})
        elif t == "set_thinking_level":
            thinking = cmd.get("level", thinking)
            ok(cid, t)
        else:  # clear_queue, abort, new_session, switch_session…
            ok(cid, t)


if __name__ == "__main__":
    main()
