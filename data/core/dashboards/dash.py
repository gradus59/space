"""Dashboards data: read-only looks into the agent journal (agentlog SQLite).

The journal is written by hooks and extensions concurrently, so every connection
is opened read-only (mode=ro) and closed right away. Time filters compare ISO-8601
strings lexicographically: ts and the cutoff use the same format and local offset.
"""
from __future__ import annotations

import json
import os
import sqlite3
from datetime import datetime, timedelta
from html import escape
from pathlib import Path

DB_PATH = Path(__file__).resolve().parents[1] / "agentlog" / "store" / "agentlog.sqlite"

WINDOWS = [(1, "1ч"), (5, "5ч"), (12, "12ч"), (24, "24ч"), (0, "всё")]


def db() -> sqlite3.Connection | None:
    if not DB_PATH.exists():
        return None
    conn = sqlite3.connect(f"file:{DB_PATH.as_posix()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def size_mb() -> float:
    try:
        return os.path.getsize(DB_PATH) / 1e6
    except OSError:
        return 0.0


def _now() -> datetime:
    return datetime.now().astimezone()


def _ts(dt: datetime) -> str:
    return dt.isoformat(timespec="milliseconds")


def model_key(row_model: str | None) -> str:
    """Rows with NULL model (claude hooks don't report it) get the 'none' key."""
    return row_model or "none"


def model_label(key: str) -> str:
    return "(без модели)" if key == "none" else key


def summary() -> dict | None:
    conn = db()
    if conn is None:
        return None
    midnight = _ts(_now().replace(hour=0, minute=0, second=0, microsecond=0))
    with conn:
        total, first_ts, last_ts = conn.execute(
            "SELECT count(*), min(ts), max(ts) FROM events").fetchone()
        today = conn.execute("SELECT count(*) FROM events WHERE ts >= ?", (midnight,)).fetchone()[0]
        agents = conn.execute(
            "SELECT agent, count(*) n, max(ts) last_ts FROM events GROUP BY agent ORDER BY n DESC").fetchall()
        models = conn.execute(
            "SELECT coalesce(model, 'none') m, count(*) n, max(ts) last_ts, count(DISTINCT agent) agents "
            "FROM events GROUP BY m ORDER BY n DESC").fetchall()
        presets = conn.execute(
            "SELECT model_selection p, count(*) n, count(DISTINCT model) models, "
            "max(ts) last_ts FROM events WHERE model_selection IS NOT NULL "
            "GROUP BY p ORDER BY n DESC").fetchall()
        actions = conn.execute(
            "SELECT action, count(*) n FROM events GROUP BY action ORDER BY n DESC").fetchall()
        tables = []
        for name, kind in conn.execute(
                "SELECT name, type FROM sqlite_master WHERE type IN ('table','view') ORDER BY type, name"):
            tables.append({"name": name, "kind": kind,
                           "rows": conn.execute(f'SELECT count(*) FROM "{name}"').fetchone()[0]})
        try:  # per-table size needs the dbstat vtab; ok to live without it
            for name, pgsize in conn.execute("SELECT name, sum(pgsize) FROM dbstat GROUP BY name"):
                for t in tables:
                    if t["name"] == name:
                        t["size_mb"] = pgsize / 1e6
        except sqlite3.OperationalError:
            pass
    conn.close()
    return {"total": total, "today": today, "first_ts": first_ts, "last_ts": last_ts,
            "size_mb": size_mb(), "agents": agents, "models": models, "presets": presets,
            "actions": actions, "tables": tables}


def _diff_html(diff: str) -> str:
    parts = []
    for ln in diff.splitlines():
        cls = ("add" if ln.startswith("+") else
               "del" if ln.startswith("-") else
               "hunk" if ln.startswith("@@") else "ctx")
        parts.append(f'<span class="{cls}">{escape(ln)}</span>')
    return "\n".join(parts)


def _fill_hours(counts: dict[str, int], hours: int, cutoff: str | None,
                first_ts: str | None) -> list[dict]:
    """Continuous buckets: every hour of the window (or every day for 'всё')."""
    out: list[dict] = []
    if hours and cutoff:
        t = _now().replace(minute=0, second=0, microsecond=0) - timedelta(hours=hours - 1)
        end = _now().replace(minute=0, second=0, microsecond=0)
        while t <= end:
            key = t.strftime("%Y-%m-%dT%H")
            out.append({"label": t.strftime("%H:00"), "title": t.strftime("%d.%m %H:00"),
                        "n": counts.get(key, 0)})
            t += timedelta(hours=1)
    elif first_ts:
        day = datetime.fromisoformat(first_ts).replace(hour=0, minute=0, second=0, microsecond=0)
        end = _now().replace(hour=0, minute=0, second=0, microsecond=0)
        while day <= end:
            key = day.strftime("%Y-%m-%d")
            out.append({"label": day.strftime("%d.%m"), "title": key, "n": counts.get(key, 0)})
            day += timedelta(days=1)
    return out


def drill(model: str = "", agent: str = "", preset: str = "", hours: int = 12) -> dict | None:
    conn = db()
    if conn is None:
        return None
    where, args = ["1=1"], []
    if model:
        if model == "none":
            where.append("model IS NULL")
        else:
            where.append("model = ?")
            args.append(model)
    if agent:
        where.append("agent = ?")
        args.append(agent)
    if preset:
        where.append("model_selection = ?")
        args.append(preset)
    cutoff = _ts(_now() - timedelta(hours=hours)) if hours else None
    wsql = " AND ".join(where) + (" AND ts >= ?" if cutoff else "")
    cargs = list(args) + ([cutoff] if cutoff else [])
    bucket = "substr(ts,1,13)" if hours else "substr(ts,1,10)"
    with conn:
        total = conn.execute(f"SELECT count(*) FROM events WHERE {wsql}", cargs).fetchone()[0]
        ok = conn.execute(f"SELECT count(*) FROM events WHERE {wsql} AND ok = 1", cargs).fetchone()[0]
        fail = conn.execute(f"SELECT count(*) FROM events WHERE {wsql} AND ok = 0", cargs).fetchone()[0]
        first_ts, last_ts = conn.execute(
            f"SELECT min(ts), max(ts) FROM events WHERE {wsql}", cargs).fetchone()
        actions = conn.execute(
            f"SELECT action, count(*) n FROM events WHERE {wsql} AND event <> 'PreToolUse' "
            "GROUP BY action ORDER BY n DESC", cargs).fetchall()
        feed = conn.execute(
            f"SELECT id, ts, agent, model, model_selection, event, action, tool, target, scope, ok "
            f"FROM events WHERE {wsql} AND event <> 'PreToolUse' ORDER BY id DESC LIMIT 300",
            cargs).fetchall()
        raw_buckets = dict(conn.execute(
            f"SELECT {bucket} b, count(*) n FROM events WHERE {wsql} GROUP BY b", cargs).fetchall())
    conn.close()
    return {"total": total, "ok": ok, "fail": fail, "first_ts": first_ts, "last_ts": last_ts,
            "actions": actions, "feed": feed,
            "hist": _fill_hours(raw_buckets, hours, cutoff, first_ts)}


LONG_PERIODS = [(24, "24ч"), (72, "3д"), (168, "7д"), (720, "30д"), (0, "всё")]


def _cutoff(hours: int) -> str | None:
    return _ts(_now() - timedelta(hours=hours)) if hours else None


def _abs_path(target: str, cwd: str | None) -> str:
    """Journal targets are absolute or relative to the session cwd; normalize to absolute."""
    p = target.replace("/", "\\")
    if len(p) < 2 or p[1] != ":":
        base = (cwd or "").replace("/", "\\").rstrip("\\")
        p = f"{base}\\{p}" if base else p
    return os.path.normpath(p)


def project_of(path: str) -> str:
    r"""Grouping root: <drive>:\projects\<name>, C:\Users\<user>\<dotdir>, otherwise drive:\<dir>."""
    parts = path.split("\\")
    if len(parts) >= 3 and parts[1].lower() == "projects":
        return "\\".join(parts[:3])
    if len(parts) >= 4 and parts[:2] == ["C:", "Users"]:
        return "\\".join(parts[:4])
    return "\\".join(parts[:2]) if len(parts) > 2 else path


def file_activity(hours: int) -> dict | None:
    """Which files agents read / wrote / edited in the window, per file and per project root."""
    conn = db()
    if conn is None:
        return None
    cutoff = _cutoff(hours)
    sql = ("SELECT target, cwd, action, agent, added, removed, ts FROM events "
           "WHERE event LIKE 'PostToolUse%' AND ok = 1 AND action IN ('read','write','edit')")
    args: tuple = (cutoff,) if cutoff else ()
    if cutoff:
        sql += " AND ts >= ?"
    with conn:
        rows = conn.execute(sql, args).fetchall()
    conn.close()

    files: dict[str, dict] = {}
    projects: dict[str, dict] = {}
    reads = edits = writes = added = removed = 0
    for r in rows:
        path = _abs_path(r["target"], r["cwd"])
        f = files.setdefault(path, {"path": path, "reads": 0, "edits": 0, "writes": 0,
                                    "added": 0, "removed": 0, "last_ts": r["ts"], "agents": set()})
        proj = projects.setdefault(project_of(path),
                                   {"name": project_of(path), "files": set(), "reads": 0,
                                    "edits": 0, "writes": 0, "added": 0, "removed": 0,
                                    "last_ts": r["ts"]})
        f["agents"].add(r["agent"])
        proj["files"].add(path)
        proj["last_ts"] = max(proj["last_ts"], r["ts"])
        if r["action"] == "read":
            reads += 1
            f["reads"] += 1
            proj["reads"] += 1
        elif r["action"] == "edit":
            edits += 1
            f["edits"] += 1
            proj["edits"] += 1
        else:
            writes += 1
            f["writes"] += 1
            proj["writes"] += 1
        f["added"] += r["added"] or 0
        f["removed"] += r["removed"] or 0
        proj["added"] += r["added"] or 0
        proj["removed"] += r["removed"] or 0
        added += r["added"] or 0
        removed += r["removed"] or 0
        if r["ts"] > f["last_ts"]:
            f["last_ts"] = r["ts"]

    def _ops(d: dict) -> int:
        return d["reads"] + d["edits"] + d["writes"]

    top_files = sorted(files.values(), key=_ops, reverse=True)[:40]
    top_projects = sorted(projects.values(), key=_ops, reverse=True)[:15]
    for f in top_files:
        f["agents"] = ", ".join(sorted(f["agents"]))
        f["ops"] = _ops(f)
    for p in top_projects:
        p["files"] = len(p["files"])
        p["ops"] = _ops(p)
    return {"ops": len(rows), "files": len(files), "reads": reads, "edits": edits,
            "writes": writes, "added": added, "removed": removed,
            "top_files": top_files, "top_projects": top_projects}


def _error_preview(output: str | None) -> str:
    if not output:
        return ""
    s = output
    try:
        j = json.loads(s)
        if isinstance(j, dict):
            s = j.get("text") or j.get("error") or s
    except ValueError:
        pass
    return " ".join(s.split())[:160]


def tool_errors(hours: int) -> dict | None:
    """Failed tool calls (ok = 0): per agent/model/tool rates plus a recent errors feed."""
    conn = db()
    if conn is None:
        return None
    cutoff = _cutoff(hours)
    cond = "event LIKE 'PostToolUse%' AND ok IS NOT NULL"
    args: tuple = ()
    if cutoff:
        cond += " AND ts >= ?"
        args = (cutoff,)
    with conn:
        fails, attempts, last_fail = conn.execute(
            f"SELECT sum(ok = 0), count(*), max(CASE WHEN ok = 0 THEN ts END) "
            f"FROM events WHERE {cond}", args).fetchone()
        by = conn.execute(
            f"SELECT agent, coalesce(model, 'none') model, tool, sum(ok = 0) fails, count(*) n, "
            f"max(CASE WHEN ok = 0 THEN ts END) last_fail FROM events WHERE {cond} "
            "GROUP BY 1, 2, 3 HAVING fails > 0 ORDER BY fails DESC", args).fetchall()
        feed = conn.execute(
            f"SELECT id, ts, agent, coalesce(model, 'none') model, tool, action, target, "
            f"coalesce(output_text, '') output FROM events WHERE {cond} AND ok = 0 "
            "ORDER BY id DESC LIMIT 50", args).fetchall()
    conn.close()
    feed = [dict(e, preview=_error_preview(e["output"])) for e in feed]
    return {"fails": fails or 0, "attempts": attempts, "last_fail": last_fail,
            "rate": (100.0 * (fails or 0) / attempts) if attempts else 0.0,
            "by": by, "feed": feed}


def _usage_line(raw_json: str | None) -> str | None:
    """Token usage of a pi AssistantMessage, kept by the journal in raw_json."""
    if not raw_json or "usage" not in raw_json:
        return None
    try:
        u = json.loads(raw_json).get("usage") or {}
    except (ValueError, TypeError):
        return None
    if not isinstance(u, dict) or not u.get("totalTokens"):
        return None

    def n(v) -> str:
        return f"{int(v or 0):,}".replace(",", " ")

    parts = [f"{n(u.get('totalTokens'))} всего",
             f"вход {n(u.get('input'))}", f"выход {n(u.get('output'))}"]
    if u.get("reasoning"):
        parts.append(f"reasoning {n(u.get('reasoning'))} (в составе выхода)")
    if u.get("cacheRead"):
        parts.append(f"чтение кэша {n(u.get('cacheRead'))}")
    if u.get("cacheWrite"):
        parts.append(f"запись кэша {n(u.get('cacheWrite'))}")
    cost = (u.get("cost") or {}).get("total")
    if cost:
        parts.append(f"${cost:.4f}")
    return " · ".join(parts)


def event(event_id: int) -> dict | None:
    conn = db()
    if conn is None:
        return None
    with conn:
        row = conn.execute("SELECT * FROM events WHERE id = ?", (event_id,)).fetchone()
    conn.close()
    if not row:
        return None
    e = dict(row)
    if e.get("input_json"):
        try:
            e["input_pretty"] = json.dumps(json.loads(e["input_json"]),
                                           ensure_ascii=False, indent=2)
        except (ValueError, TypeError):
            e["input_pretty"] = e["input_json"]
    if e.get("diff"):
        e["diff_html"] = _diff_html(e["diff"])
    e["usage_line"] = _usage_line(e.get("raw_json"))
    return e
