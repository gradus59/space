"""Unified search across the space: films, recipes, news and the disk (.md notes).

MCP-ready by design: the whole engine is the plain `search(query)` function with a
stable result shape and no web dependency — a future MCP server only wraps this one
call (`search` -> `knowledge_search`). Each source is a self-contained provider, so
new sources plug in without touching the rest.

Result shape:
    {"query": str, "hits": [{"source", "title", "snippet", "url", "sub"}], "sources": {...}}

Matching is case-insensitive for Cyrillic (Python .lower()), all query words must be
present in the title or the body. Read-only access to the SQLite stores.
"""
from __future__ import annotations

import os
import sqlite3
from pathlib import Path

import space_config as cfg

FILMS_DB = cfg.SPACE_DATA / "films" / "films.sqlite"
RECIPES_DB = cfg.SPACE_DATA / "recipes" / "recipes.sqlite"
NEWS_DB = cfg.SPACE_DATA / "news" / "news.sqlite"
DISK_ROOT = cfg.SPACE_DATA / "disk"

DISK_TEXT_EXT = {".md", ".txt", ".html", ".htm"}
DISK_MAX_TEXT = 1_000_000        # не читаем бинарники по ошибке

# rel -> (mtime_ns, size, text): инвалидируется по mtime/size
_disk_cache: dict[str, tuple] = {}


def _ro(path: Path) -> sqlite3.Connection:
    return sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True, timeout=5)


def _terms(ql: str) -> list[str]:
    return [t for t in ql.split() if t]


def _matches(low: str, terms: list[str]) -> bool:
    return all(t in low for t in terms)


def _snippet(text: str, needle: str, width: int = 140) -> str:
    text = (text or "").strip()
    if not text:
        return ""
    low = text.lower()
    idx = low.find(needle)
    if idx < 0:
        return text[:width] + ("…" if len(text) > width else "")
    start = max(0, idx - width // 3)
    end = min(len(text), idx + len(needle) + 2 * width // 3)
    return ("…" if start > 0 else "") + " ".join(text[start:end].split()) + ("…" if end < len(text) else "")


def _hit(source: str, title: str, snippet: str, url: str, sub: str, score: int) -> dict:
    return {"source": source, "title": title, "snippet": snippet, "url": url, "sub": sub, "score": score}


# ---------------------------------------------------------------- providers

def _films(terms: list[str], needle: str, limit: int) -> list[dict]:
    if not FILMS_DB.exists():
        return []
    out: list[dict] = []
    con = _ro(FILMS_DB)
    try:
        rows = con.execute(
            "SELECT kp_id, name, en_name, alternative_name, year, description,"
            " short_description, rating_kp FROM films").fetchall()
    except sqlite3.DatabaseError:
        return []
    finally:
        con.close()
    for kp_id, name, en, alt, year, desc, short, rating in rows:
        title = " / ".join(x for x in (name, en) if x)
        title_low = " ".join(x for x in (name, en, alt) if x).lower()
        body_low = " ".join(x for x in (desc, short) if x).lower()
        if _matches(title_low, terms):
            score, snippet = 0, _snippet(short or desc, needle)
        elif _matches(body_low, terms):
            score, snippet = 1, _snippet(desc or short, needle)
        else:
            continue
        sub = "фильм" + (f" · {year}" if year else "") + (f" · {rating:.1f}" if rating else "")
        out.append(_hit("films", title, snippet, f"/films/{kp_id}", sub, score))
        if len(out) >= limit:
            break
    return out


def _recipes(terms: list[str], needle: str, limit: int) -> list[dict]:
    if not RECIPES_DB.exists():
        return []
    out: list[dict] = []
    con = _ro(RECIPES_DB)
    try:
        for rid, name, note in con.execute("SELECT id, name, note FROM recipes").fetchall():
            title_low = (name or "").lower()
            body_low = (note or "").lower()
            if _matches(title_low, terms):
                out.append(_hit("recipes", name, "", f"/recipes/{rid}", "рецепт", 0))
            elif _matches(body_low, terms):
                out.append(_hit("recipes", name, _snippet(note, needle), f"/recipes/{rid}", "рецепт", 1))
            if len(out) >= limit:
                return out
        for pid, pname in con.execute("SELECT id, name FROM products").fetchall():
            if _matches((pname or "").lower(), terms):
                out.append(_hit("recipes", pname, "", f"/recipes/products/{pid}", "продукт", 0))
            if len(out) >= limit:
                break
    except sqlite3.DatabaseError:
        return []
    finally:
        con.close()
    return out


def _news(terms: list[str], needle: str, limit: int) -> list[dict]:
    if not NEWS_DB.exists():
        return []
    out: list[dict] = []
    con = _ro(NEWS_DB)
    try:
        rows = con.execute(
            "SELECT i.id, i.title, i.summary, i.tags, s.name FROM items i"
            " JOIN sources s ON s.id=i.source_id WHERE i.verdict='ok'").fetchall()
    except sqlite3.DatabaseError:
        return []
    finally:
        con.close()
    for iid, title, summary, tags, src in rows:
        title_low = (title or "").lower()
        body_low = " ".join(x for x in (summary, tags) if x).lower()
        if _matches(title_low, terms):
            out.append(_hit("news", title, "", f"/news/{iid}", f"новость · {src or ''}", 0))
        elif _matches(body_low, terms):
            out.append(_hit("news", title, _snippet(summary, needle), f"/news/{iid}", f"новость · {src or ''}", 1))
        if len(out) >= limit:
            break
    return out


def _disk(terms: list[str], needle: str, limit: int) -> list[dict]:
    root = DISK_ROOT
    if not root.is_dir():
        return []
    out: list[dict] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if not d.startswith(".")]
        for name in filenames:
            if name.startswith("."):
                continue
            p = Path(dirpath) / name
            rel = os.path.relpath(p, root).replace("\\", "/")
            try:
                st = p.stat()
            except OSError:
                continue
            name_low = rel.lower()
            name_hit = _matches(name_low, terms)
            content_hit = None
            if not name_hit and p.suffix.lower() in DISK_TEXT_EXT and st.st_size <= DISK_MAX_TEXT:
                cached = _disk_cache.get(rel)
                if cached and cached[:2] == (st.st_mtime_ns, st.st_size):
                    text = cached[2]
                else:
                    try:
                        text = p.read_text(encoding="utf-8", errors="replace")
                    except OSError:
                        text = ""
                    _disk_cache[rel] = (st.st_mtime_ns, st.st_size, text)
                if text and _matches(text.lower(), terms):
                    content_hit = text
            if name_hit or content_hit:
                snippet = _snippet(content_hit, needle) if content_hit else ""
                out.append(_hit("disk", rel, snippet, f"/disk/view/{rel}", "файл", 0 if name_hit else 1))
                if len(out) >= limit:
                    return out
    return out


# ---------------------------------------------------------------- entry point

# Приоритет источников при равном score: свои файлы и данные важнее новостного потока.
SOURCE_PRIORITY = {"disk": 0, "recipes": 1, "films": 2, "news": 3}


def search(query: str, limit: int = 40) -> dict:
    q = (query or "").strip()
    if not q:
        return {"query": "", "hits": [], "sources": {}}
    terms = _terms(q.lower())
    if not terms:
        return {"query": q, "hits": [], "sources": {}}
    needle = terms[0]
    hits = (_films(terms, needle, limit) + _recipes(terms, needle, limit) +
            _news(terms, needle, limit) + _disk(terms, needle, limit))
    hits.sort(key=lambda h: (h["score"], SOURCE_PRIORITY.get(h["source"], 9)))
    hits = hits[:limit]
    sources: dict[str, int] = {}
    for h in hits:
        sources[h["source"]] = sources.get(h["source"], 0) + 1
    return {"query": q, "hits": hits, "sources": sources}
