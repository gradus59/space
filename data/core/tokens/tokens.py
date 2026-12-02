"""Tokens & buckets: what models burned, and how big the subscription buckets actually are.

Trimmed migration of the user's C:/projects/my/monitor (2026-11-06):
kept - token accounting per model/agent, periods 24h/3d/7d/30d, dynamics,
       quota snapshots for Claude, capacity calibration (tokens per 1pp of quota);
dropped - session reviews, multi-account dimension, Codex/Kimi live collectors
          (their history is imported once; live parsing is claude + pi).

Sources:
  - agentlog (pi AssistantMessage events carry usage: input/output/cache/reasoning + cost);
  - ~/.claude/projects/*.jsonl (assistant messages with usage), incremental by file offset;
  - ~/.claude/.credentials.json -> api.anthropic.com/api/oauth/usage (quota percents, resets);
  - one-time import of the old monitor's usage.sqlite3 (history before the first run).

Storage: space-data/tokens/tokens.sqlite (WAL). All timestamps are epoch seconds.
Never crashes the caller: collectors swallow their own errors into the status log.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import sqlite3
import subprocess
import time
from datetime import datetime
from pathlib import Path

import space_config as cfg

DB_PATH = Path(os.environ.get("SPACE_TOKENS_DB") or cfg.data_dir("tokens") / "tokens.sqlite")
AGENTLOG_DB = Path(__file__).resolve().parents[1] / "agentlog" / "store" / "agentlog.sqlite"
MONITOR_DB = Path(os.environ.get("SPACE_MONITOR_DB") or "C:/projects/my/monitor/data/usage.sqlite3")
CLAUDE_HOME = Path.home() / ".claude"
QUOTA_SCRIPT = Path(__file__).resolve().parent / "quota_fetch.mjs"

POLL_SECONDS = int(os.environ.get("SPACE_TOKENS_POLL", "300"))
QUOTA_MAX_GAP = POLL_SECONDS * 3 + 60          # quota snapshots further apart don't calibrate
CALIBRATION_MIN_DELTA = 5.0                    # percentage points
PERIODS = [(24, "24ч"), (72, "3д"), (168, "7д"), (720, "30д")]


# ---------------------------------------------------------------- storage

def conn() -> sqlite3.Connection:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(DB_PATH, timeout=30)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA journal_mode=WAL")
    _init(c)
    return c


def _init(c: sqlite3.Connection) -> None:
    c.executescript("""
    CREATE TABLE IF NOT EXISTS token_events (
        id TEXT PRIMARY KEY,          -- stable hash: safe to re-run any collector
        ts REAL NOT NULL, agent TEXT NOT NULL, model TEXT NOT NULL, effort TEXT,
        preset TEXT,                  -- selected preset/virtual model (space-router/...) when routed
        input INTEGER DEFAULT 0, cache_read INTEGER DEFAULT 0,
        cache_write INTEGER DEFAULT 0, output INTEGER DEFAULT 0,
        reasoning INTEGER, cost_usd REAL, session TEXT, source TEXT
    );
    CREATE INDEX IF NOT EXISTS ix_tokens_ts ON token_events(ts);
    CREATE INDEX IF NOT EXISTS ix_tokens_model ON token_events(agent, model, ts);
    CREATE TABLE IF NOT EXISTS quotas (
        id INTEGER PRIMARY KEY, ts REAL NOT NULL, provider TEXT NOT NULL,
        window TEXT NOT NULL, used REAL NOT NULL, reset_at REAL, duration REAL
    );
    CREATE INDEX IF NOT EXISTS ix_quotas ON quotas(provider, window, ts);
    CREATE TABLE IF NOT EXISTS files (
        path TEXT PRIMARY KEY, offset INTEGER, state TEXT, size INTEGER, modified INTEGER
    );
    CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
    """)
    # databases created before the preset column: ALTER appends it at the end, INSERTs name columns
    if "preset" not in {r[1] for r in c.execute("PRAGMA table_info(token_events)")}:
        c.execute("ALTER TABLE token_events ADD COLUMN preset TEXT")
    c.execute("CREATE INDEX IF NOT EXISTS ix_tokens_preset ON token_events(preset, ts)")


def meta_get(c: sqlite3.Connection, key: str, default: str = "") -> str:
    row = c.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return row["value"] if row else default


def meta_set(c: sqlite3.Connection, key: str, value: str) -> None:
    c.execute("INSERT OR REPLACE INTO meta VALUES (?,?)", (key, str(value)))


def _key(*parts) -> str:
    return hashlib.sha256("|".join(str(p) for p in parts).encode()).hexdigest()


def put_event(c: sqlite3.Connection, agent: str, ts: float, model: str, effort: str,
              inp: int, cache_read: int, cache_write: int, out: int,
              reasoning: int | None, cost: float | None, session: str, source: str,
              identity: str, preset: str | None = None) -> bool:
    if ts is None or inp + cache_read + cache_write + out <= 0:
        return False
    cur = c.execute(
        "INSERT OR IGNORE INTO token_events (id, ts, agent, model, effort, preset, "
        "input, cache_read, cache_write, output, reasoning, cost_usd, session, source) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (_key(agent, identity), ts, agent, model, effort, preset, inp, cache_read, cache_write,
         out, reasoning, cost, session, source))
    return cur.rowcount > 0


def put_quota(c: sqlite3.Connection, provider: str, window: str, used: float,
              reset_at: float | None, duration: float | None, ts: float) -> None:
    if used is None:
        return
    c.execute("INSERT INTO quotas(ts, provider, window, used, reset_at, duration) VALUES (?,?,?,?,?,?)",
              (ts, provider, window, float(used), reset_at, duration))


# ---------------------------------------------------------------- epoch helpers

def epoch(value) -> float | None:
    if isinstance(value, (int, float)):
        return float(value) / 1000 if value > 1e11 else float(value)
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
        except ValueError:
            pass
    return None


def _num(value) -> int:
    try:
        return max(0, int(value or 0))
    except (ValueError, TypeError):
        return 0


# ---------------------------------------------------------------- collectors

def ingest_agentlog(c: sqlite3.Connection) -> int:
    """pi models report usage on every assistant message; the journal already stores it."""
    if not AGENTLOG_DB.exists():
        return 0
    cursor = int(meta_get(c, "agentlog_cursor", "0") or 0)
    src = sqlite3.connect(f"file:{AGENTLOG_DB.as_posix()}?mode=ro", uri=True)
    src.row_factory = sqlite3.Row
    added = 0
    rows = src.execute(
        "SELECT id, ts, agent, model, model_selection, session_id, raw_json FROM events "
        "WHERE id > ? AND event = 'AssistantMessage' AND raw_json LIKE '%usage%' ORDER BY id",
        (cursor,)).fetchall()
    for r in rows:
        try:
            raw = json.loads(r["raw_json"])
            usage = raw.get("usage") or {}
            if not isinstance(usage, dict) or not usage.get("totalTokens"):
                continue
            cost = (usage.get("cost") or {}).get("total")
            ts = epoch(r["ts"])
            reasoning = _num(usage.get("reasoning"))
            # pi reports reasoning separately from output; the dashboard total is
            # input+cache_read+cache_write+output, so fold it into output and drop the
            # separate column. Claude is unaffected: its output_tokens already include
            # thinking (see _parse_claude_line).
            if put_event(c, "pi", ts, r["model"] or "?", "-",
                         _num(usage.get("input")), _num(usage.get("cacheRead")),
                         _num(usage.get("cacheWrite")), _num(usage.get("output")) + reasoning,
                         None,
                         cost if cost else None,
                         str(r["session_id"] or ""), "agentlog", f"pi:{r['id']}",
                         r["model_selection"] or raw.get("model_selection")):
                added += 1
        except (ValueError, TypeError):
            continue
    new_cursor = src.execute("SELECT coalesce(max(id), ?) FROM events", (cursor,)).fetchone()[0]
    src.close()
    meta_set(c, "agentlog_cursor", str(new_cursor))
    c.commit()
    return added


def _parse_claude_line(row: dict, session: str, position: int) -> dict | None:
    if row.get("type") != "assistant":
        return None
    msg = row.get("message") or {}
    usage = msg.get("usage") if isinstance(msg, dict) else None
    if not usage:
        return None
    details = (usage.get("output_tokens_details") or {})
    thinking = details.get("thinking_tokens")
    inp = _num(usage.get("input_tokens"))
    cached = _num(usage.get("cache_read_input_tokens"))
    written = _num(usage.get("cache_creation_input_tokens"))
    out = _num(usage.get("output_tokens"))
    if inp + cached + written + out == 0:
        return None
    return dict(
        ts=epoch(row.get("timestamp")),
        model=str(msg.get("model") or "unknown"),
        effort=str(row.get("effort") or row.get("perTurnEffort") or "-"),
        input=inp, cache_read=cached, cache_write=written, output=out,
        reasoning=_num(thinking) if thinking is not None else None,
        session=str(row.get("sessionId") or row.get("session_id") or session),
        identity=str(row.get("requestId") or msg.get("id") or f"{session}:{position}"),
    )


def ingest_claude(c: sqlite3.Connection) -> int:
    """Tail ~/.claude/projects/*.jsonl incrementally; only rows newer than first run count."""
    since = float(meta_get(c, "live_since", "0") or 0) - 60
    root = CLAUDE_HOME / "projects"
    if not root.is_dir():
        return 0
    added = 0
    for path in root.rglob("*.jsonl"):
        try:
            stat = path.stat()
            prev = c.execute("SELECT * FROM files WHERE path=?", (str(path),)).fetchone()
            if prev and prev["size"] == stat.st_size and prev["modified"] == stat.st_mtime_ns:
                continue
            session = path.stem
            offset = prev["offset"] if prev and prev["offset"] < stat.st_size else 0
            with path.open("rb") as stream:
                stream.seek(offset)
                position = offset
                while True:
                    start = stream.tell()
                    line = stream.readline()
                    if not line or not line.endswith(b"\n"):
                        offset = start          # partial append: retry next scan
                        break
                    position = offset = stream.tell()
                    try:
                        row = json.loads(line)
                        event = _parse_claude_line(row, session, position) if isinstance(row, dict) else None
                        if event and (event["ts"] or 0) >= since:
                            if put_event(c, "claude", event["ts"], event["model"], event["effort"],
                                         event["input"], event["cache_read"], event["cache_write"],
                                         event["output"], event["reasoning"], None, event["session"],
                                         "claude-jsonl", event["identity"]):
                                added += 1
                    except (ValueError, TypeError):
                        continue
            c.execute("INSERT OR REPLACE INTO files VALUES (?,?,?,?,?)",
                      (str(path), offset, "{}", stat.st_size, stat.st_mtime_ns))
            c.commit()
        except OSError:
            continue
    return added


def parse_claude_quota(payload: dict) -> list[dict]:
    out = []
    for name, duration in [("five_hour", 18000), ("seven_day", 604800),
                           ("seven_day_opus", 604800), ("seven_day_sonnet", 604800)]:
        window = payload.get(name) or {}
        if window.get("utilization") is not None:
            out.append(dict(window=name, used=float(window["utilization"]),
                            reset_at=epoch(window.get("resets_at")), duration=duration))
    return out


def fetch_quotas(c: sqlite3.Connection) -> int:
    """Claude subscription quotas via the OAuth token (node fetch: python gets 403 here)."""
    try:
        creds = json.loads((CLAUDE_HOME / ".credentials.json").read_text(encoding="utf-8"))
        token = (creds.get("claudeAiOauth") or {}).get("accessToken")
    except (OSError, ValueError):
        return 0
    if not token:
        return 0
    try:
        proc = subprocess.run(                                    # noqa: S603 - fixed script
            ["node", str(QUOTA_SCRIPT)], input=json.dumps(dict(
                url="https://api.anthropic.com/api/oauth/usage", token=token,
                extra={"anthropic-beta": "oauth-2025-04-20"})),
            capture_output=True, text=True, timeout=30,
            creationflags=subprocess.CREATE_NO_WINDOW)  # без окна: сервер скрыт и без консоли,
            # иначе node (консольное приложение) плодит видимые окна cmd при каждом обновлении квот
        result = json.loads(proc.stdout or "{}")
        payload = result.get("payload") if result.get("status") == 200 else None
        if not payload:
            return 0
        ts = time.time()
        for quota in parse_claude_quota(payload):
            put_quota(c, "claude", quota["window"], quota["used"], quota["reset_at"],
                      quota["duration"], ts)
        c.commit()
        return len(parse_claude_quota(payload))
    except (OSError, ValueError, subprocess.SubprocessError):
        return 0


def import_monitor(c: sqlite3.Connection, before_ts: float) -> tuple[int, int]:
    """One-time history import from the old monitor's database (events + quota snapshots)."""
    if meta_get(c, "monitor_imported"):
        return 0, 0
    if not MONITOR_DB.exists():
        return 0, 0
    src = sqlite3.connect(f"file:{MONITOR_DB.as_posix()}?mode=ro", uri=True)
    src.row_factory = sqlite3.Row
    events = quotas = 0
    for r in src.execute(
            "SELECT id, ts, provider, session, model, effort, input, cache_read, "
            "cache_write, output, reasoning FROM events WHERE ts < ?", (before_ts,)):
        if put_event(c, r["provider"], r["ts"], r["model"], r["effort"], r["input"],
                     r["cache_read"], r["cache_write"], r["output"], r["reasoning"],
                     None, str(r["session"] or ""), "monitor-import", f"mon:{r['id']}"):
            events += 1
    for r in src.execute(
            "SELECT ts, provider, window, used, reset, duration FROM quotas WHERE ts < ?",
            (before_ts,)):
        put_quota(c, r["provider"], r["window"], r["used"], r["reset"], r["duration"], r["ts"])
        quotas += 1
    src.close()
    meta_set(c, "monitor_imported", str(int(time.time())))
    c.commit()
    return events, quotas


# ---------------------------------------------------------------- refresh

def sync_journal_models(c: sqlite3.Connection) -> int:
    """Re-ingest rows whose journal model was fixed after they were ingested.

    Keyed inserts never update, so preset rows split by collect.py --split-router-models
    keep the stale model here until their journal rows are re-read. Deletes the stale rows
    and rewinds the cursor: the next ingest re-inserts them with the current journal values
    (everything else is deduplicated by the stable id hash). Runs on every refresh; after
    the sync it matches zero rows and costs one indexed lookup.
    """
    if not AGENTLOG_DB.exists():
        return 0
    stale = c.execute(
        "SELECT count(*) FROM token_events WHERE agent = 'pi' AND source = 'agentlog' "
        "AND model LIKE 'space-router/%'").fetchone()[0]
    if not stale:
        return 0
    c.execute("DELETE FROM token_events WHERE agent = 'pi' AND source = 'agentlog' "
              "AND model LIKE 'space-router/%'")
    meta_set(c, "agentlog_cursor", "0")
    c.commit()
    return stale


def sync_and_ingest(c: sqlite3.Connection) -> int:
    """Journal fixes first (drop stale rows, rewind the cursor), then the incremental ingest."""
    sync_journal_models(c)
    return ingest_agentlog(c)

def first_run(c: sqlite3.Connection) -> None:
    """Import the monitor's history once, then live collectors take over from 'now'."""
    if meta_get(c, "live_since"):
        return
    now = time.time()
    import_monitor(c, now)
    meta_set(c, "live_since", str(now))
    c.commit()


def fold_reasoning_into_output(c: sqlite3.Connection) -> None:
    """One-time backfill: pi's reasoning was stored apart from output, but the dashboard
    total is input+cache_read+cache_write+output. Fold it in for existing pi rows.
    Claude is untouched: its output already includes thinking tokens."""
    if meta_get(c, "reasoning_folded"):
        return
    c.execute("UPDATE token_events SET output = output + COALESCE(reasoning, 0), reasoning = NULL "
              "WHERE agent = 'pi' AND COALESCE(reasoning, 0) > 0")
    meta_set(c, "reasoning_folded", str(int(time.time())))
    c.commit()


def refresh_all() -> dict:
    c = conn()
    try:
        first_run(c)
        fold_reasoning_into_output(c)
        pi = sync_and_ingest(c)
        claude = ingest_claude(c)
        quotas = fetch_quotas(c)
        meta_set(c, "last_refresh", str(time.time()))
        c.commit()
        return {"pi": pi, "claude": claude, "quotas": quotas}
    finally:
        c.close()


def refresh_if_stale(max_age: int = 120) -> None:
    c = conn()
    try:
        last = float(meta_get(c, "last_refresh", "0") or 0)
    finally:
        c.close()
    if time.time() - last > max_age:
        refresh_all()


async def refresher() -> None:
    """Background task started by the server; keeps the numbers fresh, never raises."""
    while True:
        try:
            await asyncio.to_thread(refresh_all)
        except Exception:                                        # noqa: BLE001 - keep the loop alive
            pass
        await asyncio.sleep(POLL_SECONDS)


# ---------------------------------------------------------------- analytics

TOTAL = "input + cache_read + cache_write + output"


def _preset_where(preset: str | None) -> tuple[str, list]:
    """SQL condition (placeholder-free prefix + args) filtering rows to one preset."""
    return (" AND preset = ?", [preset]) if preset else ("", [])


def list_presets(c: sqlite3.Connection) -> list[str]:
    return [r[0] for r in c.execute(
        "SELECT DISTINCT preset FROM token_events WHERE preset IS NOT NULL ORDER BY preset")]


def model_totals(c: sqlite3.Connection, hours: int, preset: str = "") -> list[dict]:
    since = time.time() - hours * 3600
    where, args = _preset_where(preset or None)
    rows = c.execute(f"""
        SELECT agent, model, count(*) AS requests, sum(input) AS input,
               sum(cache_read) AS cache_read, sum(cache_write) AS cache_write,
               sum(output) AS output, sum(cost_usd) AS cost, sum({TOTAL}) AS tokens,
               group_concat(DISTINCT preset) AS preset, max(ts) AS last_ts
        FROM token_events WHERE ts >= ?{where} GROUP BY agent, model ORDER BY tokens DESC
    """, [since, *args]).fetchall()
    return [dict(r) for r in rows]


def period_grand_totals(c: sqlite3.Connection, preset: str = "") -> dict[int, int]:
    out = {}
    now = time.time()
    where, args = _preset_where(preset or None)
    for hours, _label in PERIODS:
        out[hours] = c.execute(
            f"SELECT coalesce(sum({TOTAL}), 0) FROM token_events WHERE ts >= ?{where}",
            [now - hours * 3600, *args]).fetchone()[0]
    return out


def dynamics(c: sqlite3.Connection, hours: int, preset: str = "") -> list[dict]:
    """Continuous buckets: hourly for 24h, 6-hourly for 3d, daily for 7d/30d."""
    step = 3600 if hours <= 24 else 6 * 3600 if hours <= 72 else 86400
    now = time.time()
    start = now - hours * 3600
    where, args = _preset_where(preset or None)
    rows = c.execute(f"""
        SELECT (CAST(ts / {step} AS INTEGER)) * {step} AS bucket,
               agent, model, sum({TOTAL}) AS tokens
        FROM token_events WHERE ts >= ?{where} GROUP BY bucket, agent, model ORDER BY bucket
    """, [start, *args]).fetchall()
    agg: dict[int, dict] = {}
    for r in rows:
        slot = agg.setdefault(int(r["bucket"]), {"tokens": 0, "models": {}})
        slot["tokens"] += r["tokens"]
        slot["models"][f"{r['agent']}/{r['model']}"] = \
            slot["models"].get(f"{r['agent']}/{r['model']}", 0) + r["tokens"]
    out = []
    t = int(start // step) * step
    while t <= now:
        slot = agg.get(t, {"tokens": 0, "models": {}})
        top = sorted(slot["models"].items(), key=lambda kv: -kv[1])[:3]
        label = (datetime.fromtimestamp(t).strftime("%H:00") if step < 86400
                 else datetime.fromtimestamp(t).strftime("%d.%m"))
        out.append({"label": label, "tokens": slot["tokens"], "top": top})
        t += step
    return out


def quota_latest(c: sqlite3.Connection, max_age: int = POLL_SECONDS * 6,
                 show_max_age: int = 48 * 3600) -> list[dict]:
    """Latest snapshot per (provider, window); windows silent for 2+ days are noise (old monitor data)."""
    out = []
    fresh_floor = time.time() - show_max_age
    for r in c.execute("""
            SELECT provider, window, used, reset_at, duration, ts FROM quotas q
            WHERE ts > ? AND ts = (SELECT max(ts) FROM quotas q2
                        WHERE q2.provider = q.provider AND q2.window = q.window)
            ORDER BY provider, window""", (fresh_floor,)):
        d = dict(r)
        d["stale"] = time.time() - d["ts"] > max_age
        out.append(d)
    return out


def capacity(c: sqlite3.Connection, days: int = 30) -> tuple[list[dict], dict]:
    """The monitor's calibration, trimmed: tokens per 1pp of quota on clean growing intervals."""
    since = time.time() - days * 86400
    quotas = [dict(r) for r in c.execute(
        "SELECT ts, provider, window, used, reset_at, duration FROM quotas WHERE ts >= ? ORDER BY ts",
        (since,))]
    events = [dict(r) for r in c.execute(
        f"SELECT ts, agent, model, effort, input, cache_read, cache_write, output FROM token_events "
        f"WHERE ts >= ? ORDER BY ts", (since,))]
    generic_windows = {("claude", "five_hour"), ("claude", "seven_day")}
    by_agent: dict[str, list[dict]] = {}
    for e in events:
        by_agent.setdefault(e["agent"], []).append(e)
    times = {agent: [e["ts"] for e in rows] for agent, rows in by_agent.items()}

    import bisect
    matches = []
    excluded: dict[str, int] = {}
    grouped_quotas: dict[tuple, list[dict]] = {}
    for q in quotas:
        grouped_quotas.setdefault((q["provider"], q["window"]), []).append(q)
    for (provider, window), samples in grouped_quotas.items():
        anchor = previous = None
        for q in samples:
            if anchor is None:
                anchor = previous = q
                continue
            reset_changed = (q["reset_at"] is None or anchor["reset_at"] is None or
                             abs(q["reset_at"] - anchor["reset_at"]) > 60 or
                             q["ts"] >= anchor["reset_at"])
            if reset_changed or q["used"] < previous["used"] or q["ts"] - previous["ts"] > QUOTA_MAX_GAP:
                excluded["reset_or_gap"] = excluded.get("reset_or_gap", 0) + 1
                anchor = previous = q
                continue
            previous = q
            delta = q["used"] - anchor["used"]
            if delta < CALIBRATION_MIN_DELTA:
                continue
            if (provider, window) not in generic_windows:
                excluded["special_quota"] = excluded.get("special_quota", 0) + 1
            else:
                rows = by_agent.get(provider, [])
                lo = bisect.bisect_right(times[provider], anchor["ts"])
                hi = bisect.bisect_right(times[provider], q["ts"])
                activity = rows[lo:hi]
                total = sum(e["input"] + e["cache_read"] + e["cache_write"] + e["output"]
                            for e in activity)
                if not total:
                    excluded["no_local_tokens"] = excluded.get("no_local_tokens", 0) + 1
                else:
                    models = {(e["model"], e["effort"]) for e in activity}
                    model, effort = next(iter(models)) if len(models) == 1 else ("mixed", "mixed")
                    matches.append(dict(provider=provider, window=window, model=model, effort=effort,
                                        delta=delta, tokens=total, per_percent=total / delta,
                                        duration=q["duration"],
                                        cache_share=sum(e["cache_read"] for e in activity) / total))
            anchor = q

    estimates: dict[tuple, list[dict]] = {}
    for m in matches:
        estimates.setdefault((m["provider"], m["window"], m["model"], m["effort"]), []).append(m)
    latest = {(q["provider"], q["window"]): q for q in quota_latest(c, max_age=10**9)}
    out = []
    now = time.time()
    for (provider, window, model, effort), intervals in estimates.items():
        rate = sum(m["tokens"] for m in intervals) / sum(m["delta"] for m in intervals)
        current = latest.get((provider, window))
        fresh = current and current["reset_at"] and current["reset_at"] > now
        out.append(dict(
            provider=provider, window=window, model=model, effort=effort,
            per_percent=rate, capacity=rate * 100,
            samples=len(intervals), measured_percent=sum(m["delta"] for m in intervals),
            cache_share=sum(m["cache_share"] for m in intervals) / len(intervals),
            remaining=rate * max(0, 100 - current["used"]) if fresh else None,
            reset_at=current["reset_at"] if fresh else None))
    out.sort(key=lambda e: (-e["samples"], e["model"]))
    return out, excluded
