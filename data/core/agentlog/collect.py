#!/usr/bin/env python3
"""agentlog collector: agent hook payload (JSON on stdin) -> SQLite journal.

Called by an agent hook (Claude Code) or adapter (pi extension):
    python E:/projects/space/data/core/agentlog/collect.py --agent claude

Maintenance:
    python collect.py --renormalize     # recompute action/target/scope/diff for all stored tool rows
    python collect.py --split-router-models  # old preset rows -> physical model + model_selection

Rules:
  * never break the agent: errors go to store/agentlog-errors.log, exit code is always 0;
  * print nothing to stdout (agents interpret hook stdout);
  * keep the raw payload, so normalization can be recomputed later.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sqlite3
import sys
import traceback
from datetime import datetime, timedelta
from pathlib import Path

HERE = Path(__file__).resolve().parent
DB_PATH = Path(os.environ.get("AGENTLOG_DB") or HERE / "store" / "agentlog.sqlite")
ERR_PATH = DB_PATH.with_name("agentlog-errors.log")
SCHEMA_VERSION = 5
MAX_TEXT = 2_000_000   # chars stored per output; len/sha256 always describe the full value
MAX_TARGET = 2_000
MAX_SPANS_SHOWN = 5

# Columns added after v1, applied with ALTER TABLE on older journals (order matters only for readability).
ADDED_COLUMNS = [
    ("model", "TEXT"), ("model_selection", "TEXT"), ("scope", "TEXT"),
    ("line_from", "INTEGER"), ("line_to", "INTEGER"), ("file_lines", "INTEGER"),
    ("added", "INTEGER"), ("removed", "INTEGER"), ("diff", "TEXT"),
]
DETAIL_FIELDS = ("scope", "line_from", "line_to", "file_lines", "added", "removed", "diff")

# Native tool name (lowercased) -> normalized action. Covers Claude Code, pi, Codex, Kimi.
ACTIONS = {
    "read":   {"read", "readfile", "read_file", "view", "view_image", "readmediafile"},
    "write":  {"write", "writefile", "write_file", "create_file"},
    "edit":   {"edit", "multiedit", "notebookedit", "strreplacefile", "str_replace",
               "apply_patch", "edit_file"},
    "search": {"grep", "glob", "ls", "list_dir", "list_directory", "find", "search"},
    "exec":   {"bash", "powershell", "shell", "exec_command", "local_shell",
               "run_command", "unified_exec", "write_stdin"},
    "fetch":  {"webfetch", "websearch", "fetchurl", "searchweb", "web_search", "fetch"},
    "agent":  {"agent", "task"},
}
TOOL_ACTION = {name: action for action, names in ACTIONS.items() for name in names}

PATCH_FILE_RE = re.compile(r"^\*\*\* (?:Add|Update|Delete) File: (.+)$", re.MULTILINE)
HUNK_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@", re.MULTILINE)
PI_SHOWING_RE = re.compile(r"\[Showing lines (\d+)-(\d+) of (\d+)")
PI_MORE_RE = re.compile(r"\[(\d+) more lines in file\. Use offset=(\d+) to continue\.\]\s*$")


def now() -> str:
    return datetime.now().astimezone().isoformat(timespec="milliseconds")


def as_text(value) -> str | None:
    if value is None:
        return None
    if isinstance(value, str):
        return value
    return json.dumps(value, ensure_ascii=False)


def first(d: dict, *keys):
    for k in keys:
        v = d.get(k)
        if v not in (None, "", []):
            return v
    return None


def normalize(event: str, tool: str | None, tool_input, payload: dict) -> tuple[str, str | None]:
    """Return (action, target) for one event."""
    if event == "UserPromptSubmit":
        return "prompt", payload.get("prompt")
    if event == "AssistantMessage":
        return "response", payload.get("text")
    if not tool:
        return "session", payload.get("source") or payload.get("reason")

    low = tool.lower()
    action = "mcp" if low.startswith("mcp__") else TOOL_ACTION.get(low, "other")
    ti = tool_input if isinstance(tool_input, dict) else {"input": tool_input}

    if action == "search":
        pattern = first(ti, "pattern", "query", "glob")
        where = first(ti, "path", "dir", "directory") or payload.get("cwd")
        target = f"{pattern} in {where}" if pattern else where
    elif action == "exec":
        cmd = first(ti, "command", "cmd", "input")
        target = " ".join(map(str, cmd)) if isinstance(cmd, list) else cmd
    elif low == "apply_patch":
        patch = as_text(first(ti, "input", "patch", "command")) or ""
        files = PATCH_FILE_RE.findall(patch)
        target = "; ".join(f.strip() for f in files) or patch[:200]
    else:
        target = first(ti, "file_path", "notebook_path", "path", "filePath",
                       "url", "query", "prompt", "description", "command")
        if isinstance(target, list):
            target = " ".join(map(str, target))
    return action, as_text(target)


# ---------------------------------------------------------------- file details: which part was touched

def count_lines(text: str | None) -> int:
    return len(text.splitlines()) if text else 0


def spans_text(spans: list[tuple[int, int]]) -> str:
    parts = [f"{a}–{b}" if b != a else f"{a}" for a, b in spans[:MAX_SPANS_SHOWN]]
    more = f" и ещё {len(spans) - MAX_SPANS_SHOWN}" if len(spans) > MAX_SPANS_SHOWN else ""
    return ", ".join(parts) + more


def change_scope(added: int, removed: int, spans: list[tuple[int, int]]) -> str:
    head = f"+{added} −{removed}"
    if not spans:
        return head
    if len(spans) == 1:
        word = "строка" if spans[0][0] == spans[0][1] else "строки"
        return f"{head}, {word} {spans_text(spans)}"
    return f"{head}, {len(spans)} {plural(len(spans), 'место', 'места', 'мест')}: {spans_text(spans)}"


def plural(n: int, one: str, few: str, many: str) -> str:
    if n % 10 == 1 and n % 100 != 11:
        return one
    if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14:
        return few
    return many


def read_scope(a: int, b: int, total: int | None) -> str:
    if total is not None and a <= 1 and b >= total:
        return f"весь файл, {total} стр."
    if total is not None:
        return f"строки {a}–{b} из {total}"
    return f"строки {a}–{b}"


class ChangeCounter:
    """Walks hunk lines and records the exact changed lines (new-file numbering), not the context."""

    def __init__(self) -> None:
        self.marks: set[int] = set()
        self.added = 0
        self.removed = 0
        self.line = 0

    def start_hunk(self, new_start: int) -> None:
        self.line = new_start

    def feed(self, line: str) -> None:
        if line.startswith("+"):
            self.marks.add(self.line)
            self.added += 1
            self.line += 1
        elif line.startswith("-"):
            self.marks.add(max(self.line, 1))   # deletion point: the line that now stands there
            self.removed += 1
        elif line.startswith("\\"):             # "\ No newline at end of file"
            pass
        else:                                   # context line
            self.line += 1

    def spans(self) -> list[tuple[int, int]]:
        spans: list[list[int]] = []
        for n in sorted(self.marks):
            if spans and n <= spans[-1][1] + 1:
                spans[-1][1] = n
            else:
                spans.append([n, n])
        return [(a, b) for a, b in spans]


def changes_from_structured(hunks: list) -> tuple[list, int, int, str]:
    """Claude Code structuredPatch -> (changed spans, added, removed, unified diff body)."""
    counter, out = ChangeCounter(), []
    for h in hunks:
        start = int(h.get("newStart", 0))
        counter.start_hunk(start)
        out.append(f"@@ -{h.get('oldStart')},{h.get('oldLines')} +{start},{h.get('newLines')} @@")
        for line in h.get("lines") or []:
            out.append(line)
            counter.feed(line)
    return counter.spans(), counter.added, counter.removed, "\n".join(out)


def changes_from_patch(patch: str) -> tuple[list, int, int]:
    """Unified diff text -> (changed spans in new file, added, removed)."""
    counter, in_hunk = ChangeCounter(), False
    for line in patch.splitlines():
        if m := HUNK_RE.match(line):
            counter.start_hunk(int(m.group(3)))
            in_hunk = True
        elif in_hunk:
            counter.feed(line)
    return counter.spans(), counter.added, counter.removed


def file_details(action: str, tool_input, response) -> dict:
    """What part of a file a successful read/edit/write touched. Empty dict when unknown."""
    if action not in ("read", "edit", "write"):
        return {}
    ti = tool_input if isinstance(tool_input, dict) else {}
    if isinstance(response, str) and response[:1] == "{":
        try:
            response = json.loads(response)
        except ValueError:
            pass
    resp = response if isinstance(response, dict) else {}
    path = first(ti, "file_path", "path", "notebook_path") or ""

    if action == "read":
        f = resp.get("file")
        if isinstance(f, dict):                                    # Claude Code Read
            if resp.get("type") != "text" or "startLine" not in f:
                return {"scope": resp.get("type") or "не текст"}
            a, n, total = int(f["startLine"]), int(f.get("numLines") or 0), f.get("totalLines")
            b = a + max(n, 1) - 1
            return {"line_from": a, "line_to": b, "file_lines": total, "scope": read_scope(a, b, total)}
        text = resp.get("text") if resp else (response if isinstance(response, str) else "")
        text = text or ""
        if text.startswith(("[image", "Read image file")):
            return {"scope": "изображение"}
        start = int(ti.get("offset") or 1)                         # pi read
        if m := PI_SHOWING_RE.search(text):
            a, b, total = int(m.group(1)), int(m.group(2)), int(m.group(3))
        elif m := PI_MORE_RE.search(text):
            a, b = start, int(m.group(2)) - 1
            total = b + int(m.group(1))
        else:                                                      # no notice: read to the end of the file
            a, b = start, start + max(count_lines(text), 1) - 1
            total = b
        return {"line_from": a, "line_to": b, "file_lines": total, "scope": read_scope(a, b, total)}

    if action == "edit":
        if isinstance(resp.get("structuredPatch"), list):          # Claude Code Edit / MultiEdit
            spans, added, removed, body = changes_from_structured(resp["structuredPatch"])
            original = resp.get("originalFile")
            total = count_lines(original) + added - removed if isinstance(original, str) else None
            return {"line_from": min((s[0] for s in spans), default=None),
                    "line_to": max((s[1] for s in spans), default=None),
                    "file_lines": total, "added": added, "removed": removed,
                    "scope": change_scope(added, removed, spans),
                    "diff": f"--- {path}\n+++ {path}\n{body}" if body else None}
        patch = (resp.get("details") or {}).get("patch") if isinstance(resp.get("details"), dict) else None
        if isinstance(patch, str) and patch:                       # pi edit
            spans, added, removed = changes_from_patch(patch)
            return {"line_from": min((s[0] for s in spans), default=None),
                    "line_to": max((s[1] for s in spans), default=None),
                    "added": added, "removed": removed,
                    "scope": change_scope(added, removed, spans), "diff": patch}
        return {}

    # write
    content = ti.get("content") if isinstance(ti.get("content"), str) else None
    n = count_lines(content)
    if resp.get("type") == "create":                               # Claude Code Write, new file
        return {"line_from": 1, "line_to": n, "file_lines": n, "added": n, "removed": 0,
                "scope": f"новый файл, {n} стр."}
    if resp.get("type") == "update" and isinstance(resp.get("structuredPatch"), list):
        spans, added, removed, body = changes_from_structured(resp["structuredPatch"])
        return {"line_from": min((s[0] for s in spans), default=None),
                "line_to": max((s[1] for s in spans), default=None),
                "file_lines": n, "added": added, "removed": removed,
                "scope": f"перезапись, {n} стр. (+{added} −{removed})",
                "diff": f"--- {path}\n+++ {path}\n{body}" if body else None}
    if content is not None:                                        # pi write: no new/overwrite info
        return {"line_from": 1, "line_to": n, "file_lines": n, "scope": f"записан целиком, {n} стр."}
    return {}


# ---------------------------------------------------------------- storage

def ok_flag(event: str, response) -> int | None:
    if event.endswith("Failure"):
        return 0
    if event == "PostToolUse":
        if isinstance(response, dict) and (response.get("is_error") or response.get("error")):
            return 0
        return 1
    return None


def connect() -> sqlite3.Connection:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(DB_PATH, timeout=10)
    con.execute("PRAGMA busy_timeout = 10000")
    if con.execute("PRAGMA user_version").fetchone()[0] < SCHEMA_VERSION:
        migrate(con)
    return con


def migrate(con: sqlite3.Connection) -> None:
    """Bring an older journal up to SCHEMA_VERSION. Safe to run concurrently and repeatedly."""
    columns = {row[1] for row in con.execute("PRAGMA table_info(events)")}
    if columns:
        for name, sql_type in ADDED_COLUMNS:
            if name not in columns:
                try:
                    con.execute(f"ALTER TABLE events ADD COLUMN {name} {sql_type}")
                except sqlite3.OperationalError as e:      # another process added it first
                    if "duplicate column" not in str(e):
                        raise
    con.executescript((HERE / "schema.sql").read_text(encoding="utf-8"))


def record(agent: str, payload: dict, event_override: str | None = None) -> None:
    event = payload.get("hook_event_name") or event_override or "unknown"
    tool = payload.get("tool_name")
    tool_input = payload.get("tool_input")
    response = payload.get("tool_response")
    if response is None and event.endswith("Failure"):
        response = first(payload, "error", "tool_error", "message")

    action, target = normalize(event, tool, tool_input, payload)
    ok = ok_flag(event, response)
    details = file_details(action, tool_input, response) if ok == 1 else {}
    out = as_text(response)
    rest = {k: v for k, v in payload.items() if k not in ("tool_input", "tool_response")}

    row = {
        "ts": now(), "agent": agent, "model": as_text(payload.get("model")),
        "model_selection": as_text(payload.get("model_selection")), "event": event,
        "session_id": payload.get("session_id"),
        "tool_use_id": first(payload, "tool_use_id", "tool_call_id", "call_id"),
        "cwd": payload.get("cwd"), "tool": tool, "action": action,
        "target": target[:MAX_TARGET] if target else None,
        **{k: details.get(k) for k in DETAIL_FIELDS},
        "input_json": as_text(tool_input),
        "output_text": out[:MAX_TEXT] if out is not None else None,
        "output_len": len(out) if out is not None else None,
        "output_sha256": hashlib.sha256(out.encode("utf-8", "replace")).hexdigest() if out is not None else None,
        "ok": ok,
        "raw_json": json.dumps(rest, ensure_ascii=False),
    }
    con = connect()
    try:
        with con:
            con.execute(
                f"INSERT INTO events ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})",
                list(row.values()),
            )
    finally:
        con.close()


def renormalize() -> int:
    """Recompute action, target and file details for every stored tool row from its raw input/output."""
    con = connect()
    rows = con.execute(
        "SELECT id, event, tool, cwd, input_json, output_text, ok FROM events WHERE tool IS NOT NULL"
    ).fetchall()
    with con:
        for id_, event, tool, cwd, inp, out, ok in rows:
            try:
                tool_input = json.loads(inp) if inp else None
            except ValueError:
                tool_input = None
            action, target = normalize(event, tool, tool_input, {"cwd": cwd})
            details = file_details(action, tool_input, out) if ok == 1 else {}
            con.execute(
                "UPDATE events SET action = ?, target = ?, "
                + ", ".join(f"{k} = ?" for k in DETAIL_FIELDS) + " WHERE id = ?",
                [action, target[:MAX_TARGET] if target else None,
                 *(details.get(k) for k in DETAIL_FIELDS), id_],
            )
    con.close()
    return len(rows)


# ---------------------------------------------------------------- preset backfill

def _usage_key(usage: dict) -> tuple:
    """Numbers that identify one assistant response within a session (cumulative usage differs)."""
    def n(name: str) -> int:
        try:
            return int(usage.get(name) or 0)
        except (TypeError, ValueError):
            return 0
    return (n("input"), n("output"), n("cacheRead"), n("cacheWrite"))


def _epoch(iso) -> float | None:
    if not isinstance(iso, str) or not iso:
        return None
    try:
        return datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _session_index(session_file: str, cache: dict) -> dict:
    """usage key -> [(message epoch, "provider/model")] for assistant entries of a pi session file."""
    if session_file in cache:
        return cache[session_file]
    index: dict[tuple, list] = {}
    try:
        with open(session_file, encoding="utf-8") as stream:
            for line in stream:
                try:
                    entry = json.loads(line)
                except ValueError:
                    continue
                msg = entry.get("message") or {}
                if (entry.get("type") != "message" or msg.get("role") != "assistant"
                        or not msg.get("provider") or not msg.get("model")):
                    continue
                index.setdefault(_usage_key(msg.get("usage") or {}), []).append(
                    (_epoch(entry.get("timestamp")), f"{msg['provider']}/{msg['model']}"))
    except OSError:
        pass                                    # session file rotated away: rows stay as they are
    cache[session_file] = index
    return index


def split_router_models() -> str:
    """Old preset rows -> physical model in `model`, preset kept in `model_selection`.

    pi session files name the physical model of every assistant message; journal rows written
    before 2026-11-26 store only the selected preset there (one "model" per preset). Assistant
    rows are matched to their session file by usage numbers - unique within a session - and the
    rest of the session takes the model of the closest preceding assistant message. Idempotent:
    rows whose model already matches the session file are left alone.
    """
    con = connect()
    con.row_factory = sqlite3.Row
    cache: dict[str, dict] = {}
    updates: list[tuple] = []           # (physical model, old model, row id)
    fixed_assistant: dict[int, str] = {}  # row id -> physical model
    selections: set[str] = set()        # replaced values: the presets, e.g. space-router/glm-ds
    sessions: set[str] = set()
    no_file = unmatched = 0
    for r in con.execute(
            "SELECT id, ts, model, session_id, raw_json FROM events "
            "WHERE agent = 'pi' AND event = 'AssistantMessage' ORDER BY id").fetchall():
        try:
            payload = json.loads(r["raw_json"] or "{}")
        except ValueError:
            continue
        usage = payload.get("usage")
        if not isinstance(usage, dict) or not payload.get("session_file"):
            no_file += 1
            continue
        candidates = _session_index(payload["session_file"], cache).get(_usage_key(usage)) or []
        if not candidates:
            unmatched += 1
            continue
        if len(candidates) == 1:
            physical = candidates[0][1]
        else:                            # same numbers twice: take the closest in time
            ts = _epoch(r["ts"]) or 0
            physical = min((abs((c[0] or 0) - ts), c[1]) for c in candidates)[1]
        if physical == r["model"]:       # not routed through a preset, or already fixed
            continue
        fixed_assistant[r["id"]] = physical
        selections.add(r["model"])
        updates.append((physical, r["model"], r["id"]))
        if r["session_id"]:
            sessions.add(r["session_id"])

    # Other events of the affected sessions belong to the model that answered just before them.
    for session_id in sessions:
        current = None
        for r in con.execute(
                "SELECT id, model FROM events WHERE session_id = ? ORDER BY id",
                (session_id,)).fetchall():
            if r["id"] in fixed_assistant:
                current = fixed_assistant[r["id"]]
            elif current and r["model"] in selections:
                updates.append((current, r["model"], r["id"]))

    with con:
        con.executemany("UPDATE events SET model = ?, model_selection = ? WHERE id = ?", updates)
    con.close()
    return (f"split {len(fixed_assistant)} assistant + "
            f"{len(updates) - len(fixed_assistant)} other rows in {len(sessions)} sessions "
            f"(selections: {', '.join(sorted(selections)) or '-'}; "
            f"no session file: {no_file}, unmatched usage: {unmatched})")


def log_error(raw: bytes) -> None:
    try:
        ERR_PATH.parent.mkdir(parents=True, exist_ok=True)
        with ERR_PATH.open("a", encoding="utf-8") as f:
            f.write(f"--- {now()} {' '.join(sys.argv[1:])}\n{traceback.format_exc()}")
            f.write(f"payload: {raw[:2000].decode('utf-8', 'replace')}\n")
    except Exception:
        pass


def cleanup(days: int) -> int:
    """Delete events older than `days` (local date) and VACUUM the file back.
    Returns how many rows were deleted; days <= 0 -> nothing (keep forever)."""
    if days <= 0:
        return 0
    cutoff = (datetime.now() - timedelta(days=days)).date().isoformat()
    con = connect()
    try:
        deleted = con.execute("DELETE FROM events WHERE substr(ts, 1, 10) < ?", (cutoff,)).rowcount
        con.commit()
        if deleted:
            con.execute("VACUUM")  # вернуть место файлу: база не должна расти вечно
    finally:
        con.close()
    return deleted


def main() -> int:
    parser = argparse.ArgumentParser(description="Write one agent hook event to the agentlog journal.")
    parser.add_argument("--agent", help="claude | pi | ...")
    parser.add_argument("--event", help="event name if the payload has no hook_event_name")
    parser.add_argument("--renormalize", action="store_true",
                        help="recompute action/target/scope/diff for all stored tool rows and exit")
    parser.add_argument("--split-router-models", action="store_true",
                        help="backfill: old preset rows get the physical model from pi session "
                             "files, the preset moves to model_selection; exit")
    parser.add_argument("--cleanup", type=int, metavar="DAYS",
                        help="delete events older than DAYS and vacuum, then exit")
    args = parser.parse_args()

    if args.renormalize:
        print(f"renormalized {renormalize()} rows in {DB_PATH}")
        return 0
    if args.split_router_models:
        print(split_router_models())
        return 0
    if args.cleanup is not None:
        print(f"deleted {cleanup(args.cleanup)} rows from {DB_PATH}")
        return 0
    if not args.agent:
        parser.error("--agent is required")

    raw = b""
    try:
        raw = sys.stdin.buffer.read()
        payload = json.loads(raw.decode("utf-8-sig") or "{}")
        if not isinstance(payload, dict):
            payload = {"value": payload}
        record(args.agent, payload, args.event)
    except Exception:
        log_error(raw)
    return 0


if __name__ == "__main__":
    sys.exit(main())
