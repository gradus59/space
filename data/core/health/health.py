"""Health of the space: read-only diagnostics across all stores, databases and the safe.

Everything here must be cheap, synchronous and never raise to the caller: a health page
must render even when some part is broken, so each probe swallows its own errors and
reports them as a finding instead of crashing.
"""
from __future__ import annotations

import os
import shutil
import sqlite3
import time
from pathlib import Path

import space_config as cfg

HERE = Path(__file__).resolve().parent          # data/core/health
DATA = HERE.parents[1]                           # data
AGENTLOG_DB = DATA / "core" / "agentlog" / "store" / "agentlog.sqlite"
SEALED_DIR = cfg.SPACE_DATA / "sealed"       # не data_dir: проверка не должна создавать папку

BIG_DB_MB = 50.0      # «крупная база» — обратить внимание
LOW_FREE_GB = 5.0     # «мало места»


def _db_probe(path: Path) -> dict:
    """Size, quick_check, user_version and row counts of the main tables."""
    out = {"name": path.stem, "path": str(path), "exists": path.exists(), "size_mb": 0.0,
           "check": None, "version": None, "tables": [], "error": None}
    if not path.exists():
        out["check"] = "нет файла"
        return out
    try:
        out["size_mb"] = path.stat().st_size / 1e6
        con = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True, timeout=5)
        try:
            out["check"] = con.execute("PRAGMA quick_check").fetchone()[0]
            try:
                out["version"] = con.execute("PRAGMA user_version").fetchone()[0]
            except sqlite3.DatabaseError:
                pass
            tables = con.execute(
                "SELECT name FROM sqlite_master WHERE type='table' "
                "AND name NOT LIKE 'sqlite_%' ORDER BY name").fetchall()
            for (name,) in tables:
                try:
                    out["tables"].append({"name": name,
                                          "rows": con.execute(f'SELECT count(*) FROM "{name}"').fetchone()[0]})
                except sqlite3.DatabaseError:
                    pass
        finally:
            con.close()
    except sqlite3.DatabaseError as e:
        out["check"] = f"ошибка: {str(e)[:120]}"
    return out


def _data_usage() -> dict:
    """Sizes of top-level entries of space-data (files at the root counted separately)."""
    root = cfg.SPACE_DATA
    entries: dict[str, dict] = {}
    root_files: list[dict] = []
    try:
        for dirpath, dirnames, filenames in os.walk(root):
            rel = os.path.relpath(dirpath, root)
            top = rel.split(os.sep)[0] if rel != "." else None
            for name in filenames:
                p = Path(dirpath) / name
                try:
                    size = p.stat().st_size
                except OSError:
                    continue
                if top is None:
                    root_files.append({"name": name, "size": size})
                else:
                    d = entries.setdefault(top, {"name": top, "size": 0, "files": 0})
                    d["size"] += size
                    d["files"] += 1
    except OSError:
        pass
    rows = sorted(entries.values(), key=lambda d: -d["size"])
    total = sum(d["size"] for d in rows) + sum(f["size"] for f in root_files)
    return {"total": total, "rows": rows, "root_files": root_files}


def _sealed_probe() -> dict:
    out = {"exists": SEALED_DIR.exists(), "key": False, "index": False, "files": 0,
           "size_mb": 0.0, "age_days": None, "error": None}
    if not out["exists"]:
        return out
    out["key"] = (SEALED_DIR / "key.meta").exists()
    out["index"] = (SEALED_DIR / "index.enc").exists()
    files_dir = SEALED_DIR / "files"
    newest = oldest = None
    try:
        for dirpath, _dirnames, filenames in os.walk(SEALED_DIR):
            for name in filenames:
                p = Path(dirpath) / name
                try:
                    st = p.stat()
                except OSError:
                    continue
                out["size_mb"] += st.st_size / 1e6
                if p.parent == files_dir:
                    out["files"] += 1
                if newest is None or st.st_mtime > newest:
                    newest = st.st_mtime
                if oldest is None or st.st_mtime < oldest:
                    oldest = st.st_mtime
    except OSError:
        pass
    if newest is not None:
        out["age_days"] = max(0.0, (time.time() - newest) / 86400)
    return out


def scan() -> dict:
    dbs = {
        "agentlog": AGENTLOG_DB,
        "films": cfg.SPACE_DATA / "films" / "films.sqlite",
        "recipes": cfg.SPACE_DATA / "recipes" / "recipes.sqlite",
        "news": cfg.SPACE_DATA / "news" / "news.sqlite",
        "tokens": cfg.SPACE_DATA / "tokens" / "tokens.sqlite",
    }
    db_rows = [_db_probe(p) for p in dbs.values()]

    usage = _data_usage()
    safe = _sealed_probe()
    try:
        du = shutil.disk_usage(cfg.SPACE_DATA)
        disk = {"total_gb": du.total / 1e9, "free_gb": du.free / 1e9, "used_gb": du.used / 1e9}
    except OSError:
        disk = {"total_gb": 0.0, "free_gb": 0.0, "used_gb": 0.0}

    # журнал агентов: сколько событий и насколько давно первое
    agentlog = {"exists": AGENTLOG_DB.exists(), "events": None, "oldest_days": None}
    if agentlog["exists"]:
        try:
            con = sqlite3.connect(f"file:{AGENTLOG_DB.as_posix()}?mode=ro", uri=True, timeout=5)
            try:
                agentlog["events"] = con.execute("SELECT count(*) FROM events").fetchone()[0]
                first = con.execute("SELECT min(ts) FROM events").fetchone()[0]
                if first:
                    agentlog["oldest_days"] = max(0.0, (time.time() - _ts_epoch(first)) / 86400)
            finally:
                con.close()
        except sqlite3.DatabaseError:
            pass

    warnings = _warnings(db_rows, usage, safe, disk, agentlog)
    return {"dbs": db_rows, "usage": usage, "safe": safe, "disk": disk,
            "agentlog": agentlog, "warnings": warnings}


def _ts_epoch(ts: str) -> float:
    """Журнал пишет ISO-8601 с локальным смещением; парсим как умеем."""
    from datetime import datetime
    try:
        return datetime.fromisoformat(str(ts).replace("Z", "+00:00")).timestamp()
    except (ValueError, TypeError):
        return time.time()


def _warnings(dbs, usage, safe, disk, agentlog) -> list[str]:
    out: list[str] = []
    for d in dbs:
        if not d["exists"]:
            out.append(f"База «{d['name']}» не найдена: {d['path']}")
        elif d["check"] not in (None, "ok"):
            out.append(f"База «{d['name']}»: {d['check']}")
        elif d["size_mb"] >= BIG_DB_MB:
            out.append(f"База «{d['name']}» большая: {d['size_mb']:.0f} МБ — стоит почистить/VACUUM")
    if safe["exists"] and (not safe["key"] or not safe["index"]):
        out.append("Сейф: нет key.meta или index.enc — восстановление потребует бэкапа")
    if disk["free_gb"] and disk["free_gb"] < LOW_FREE_GB:
        out.append(f"На диске мало места: свободно {disk['free_gb']:.1f} ГБ")
    if agentlog["events"] is None and not agentlog["exists"]:
        out.append("Журнал агентов отсутствует")
    return out
