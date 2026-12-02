"""Films collection: the catalog (cache of ПоискКино) and the user's own list.

Adding a film is one film at a time, in three steps, each stored in `inbox`:
  1. start_add(text)    clean the input, look in own database, ask the local LLM for the real title
                        (no API request);
  2. search(id, query)  after the user confirms the query: 1 API request, candidates are stored;
  3. pick(id, kp_id)    the user picks a candidate: the film goes to the catalog and to my_films
                        (no API request; the poster is downloaded in the background).

Full records (persons, similar, sequels) are fetched by enrich_pending(): all films still at
'search' level go in one request (up to 250 ids).
"""
from __future__ import annotations

import difflib
import html
import json
import re
import sqlite3
import threading
import unicodedata
from contextlib import contextmanager
from datetime import date, datetime
from pathlib import Path
from typing import Iterator

import httpx

import space_config as cfg
import space_llm
import settings_store
from poiskkino import ApiError, NoApiKey, Poiskkino

HERE = Path(__file__).resolve().parent
SCHEMA_VERSION = 4
DAILY_LIMIT = 200
LOW_CONFIDENCE = 0.5  # below this the model's guess is only offered, the typed text is searched
POSTERS_DIR = cfg.data_dir("films", "posters")
DB_PATH = cfg.data_dir("films") / "films.sqlite"

TYPE_LABELS = {
    "movie": "фильм", "tv-series": "сериал", "cartoon": "мультфильм",
    "anime": "аниме", "animated-series": "мультсериал", "tv-show": "ТВ-шоу",
}

TITLE_SYSTEM = """Ты помогаешь искать фильмы в каталоге. Пользователь пишет название фильма \
(возможно с опечатками) или описание сюжета. Определи, какой это фильм, и верни его \
название на русском — строкой для поискового запроса, без кавычек, без года и без пояснений, \
в формате:
Фильм: Терминатор 2: Судный день
Одна строка, ничего больше."""

TITLE_RE = re.compile(r"^(?:фильм|film)\s*:\s*(.+)$", re.IGNORECASE)
STRIP_CHARS = " «»\"«»'“”«».,;:!?"

_db_lock = threading.Lock()
_enrich_lock = threading.Lock()


# ---------------------------------------------------------------- database

@contextmanager
def db() -> Iterator[sqlite3.Connection]:
    con = sqlite3.connect(DB_PATH, timeout=10)
    con.row_factory = sqlite3.Row
    try:
        yield con
        con.commit()
    finally:
        con.close()


def init_db() -> None:
    with _db_lock, db() as con:
        if con.execute("PRAGMA user_version").fetchone()[0] < SCHEMA_VERSION:
            con.executescript((HERE / "schema.sql").read_text(encoding="utf-8"))


def now() -> str:
    return datetime.now().isoformat(timespec="seconds")


# ---------------------------------------------------------------- API

def _log_call(endpoint: str, params: dict, status: int | None, ms: int, error: str | None) -> None:
    with db() as con:
        con.execute("INSERT INTO api_calls(ts, endpoint, params, status, ms, error) VALUES (?,?,?,?,?,?)",
                    (now(), endpoint, json.dumps(params, ensure_ascii=False), status, ms, error))


def api() -> Poiskkino:
    return Poiskkino(cfg.secret("POISKKINO_API_KEY"), on_call=_log_call)


def has_api_key() -> bool:
    return bool(cfg.secret("POISKKINO_API_KEY"))


def calls_today() -> int:
    with db() as con:
        return con.execute("SELECT count(*) FROM api_calls WHERE ts >= ? AND status IS NOT NULL",
                           (date.today().isoformat(),)).fetchone()[0]


# ---------------------------------------------------------------- text helpers

YEAR_RE = re.compile(r"\b(18[89]\d|19\d\d|20\d\d)\b")


def clean(text: str) -> str:
    text = unicodedata.normalize("NFKC", text or "")
    return re.sub(r"\s+", " ", text).strip()


def title_key(text: str | None) -> str:
    """Comparison key: lower case, ё=е, no punctuation, single spaces."""
    t = clean(text or "").lower().replace("ё", "е")
    t = re.sub(r"[^\w\s]", " ", t)
    return re.sub(r"\s+", " ", t).strip()


TAG_RE = re.compile(r"<[^>]+>")


def strip_html(value: str | None) -> str:
    """Provider facts contain Kinopoisk links and entities: keep the text only."""
    return clean(html.unescape(TAG_RE.sub("", value or "")))


def _to_year(value) -> int | None:
    try:
        y = int(value)
    except (TypeError, ValueError):
        return None
    return y if 1880 <= y <= 2100 else None


def _parse_title(text: str | None) -> str | None:
    """'Фильм: Терминатор' -> 'Терминатор'; fallback: the first non-empty line, cleaned."""
    if not text:
        return None
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        m = TITLE_RE.match(line)
        value = (m.group(1) if m else line).strip().strip(STRIP_CHARS)
        return value or None
    return None





# ---------------------------------------------------------------- step 1: normalize

def local_matches(text: str, limit: int = 5) -> list[dict]:
    """Own database first: collection, catalog and linked titles (similar/sequels)."""
    key = title_key(YEAR_RE.sub(" ", text))
    if len(key) < 2:
        return []
    found: dict[int, dict] = {}
    with db() as con:
        rows = con.execute("""
            SELECT f.kp_id, f.name, f.en_name, f.alternative_name, f.year,
                   (m.kp_id IS NOT NULL) AS in_collection, 'catalog' AS source
            FROM films f LEFT JOIN my_films m USING (kp_id)
            UNION ALL
            SELECT l.linked_id, l.name, l.en_name, l.alternative_name, l.year,
                   (m.kp_id IS NOT NULL), 'link'
            FROM film_links l LEFT JOIN my_films m ON m.kp_id = l.linked_id
        """).fetchall()
    for r in rows:
        best = max(difflib.SequenceMatcher(None, key, title_key(n)).ratio()
                   for n in (r["name"], r["en_name"], r["alternative_name"]) if n) if any(
            (r["name"], r["en_name"], r["alternative_name"])) else 0
        if best < 0.82:
            continue
        prev = found.get(r["kp_id"])
        if prev is None or best > prev["score"] or (r["source"] == "catalog" and prev["source"] == "link"):
            found[r["kp_id"]] = {**dict(r), "score": round(best, 3), "in_collection": bool(r["in_collection"])}
    return sorted(found.values(), key=lambda x: -x["score"])[:limit]


def start_add(text: str, use_llm: bool = True) -> int:
    """Step 1. Returns the inbox id. use_llm=False skips the model (the 'AI' checkbox, off by default).
    With the model: one call answers both 'fix the title' and 'name the film from this description'
    (TITLE_SYSTEM); the answer 'Фильм: X' is parsed leniently, the user confirms before any API call."""
    cleaned = clean(text)
    local = local_matches(cleaned)
    exact_owned = any(m["in_collection"] and m["score"] >= 0.99 for m in local)
    llm_text = llm_ms = llm_error = None
    if use_llm and not exact_owned:
        try:
            llm_text, llm_ms = space_llm.ask(TITLE_SYSTEM, cleaned,
                                             model=settings_store.get("films_model"))
        except Exception as e:  # degrade to "search as typed", the error is shown to the user
            llm_error = str(e)[:300]
    year = _to_year(YEAR_RE.search(cleaned).group(0)) if YEAR_RE.search(cleaned) else None
    title = _parse_title(llm_text)
    suggestion = {"title": title, "original": None, "year": year,
                  "confidence": None} if title else None
    with db() as con:
        cur = con.execute("""
            INSERT INTO inbox(created_at, input, cleaned, local_match, llm_json, llm_text, llm_ms, llm_error, status)
            VALUES (?,?,?,?,?,?,?,?, 'normalized')""",
            (now(), text, cleaned, json.dumps(local, ensure_ascii=False) if local else None,
             json.dumps(suggestion, ensure_ascii=False) if suggestion else None,
             llm_text if llm_text else None, llm_ms if llm_ms else None, llm_error))
        return cur.lastrowid


def get_inbox(inbox_id: int) -> dict | None:
    with db() as con:
        r = con.execute("SELECT * FROM inbox WHERE id = ?", (inbox_id,)).fetchone()
    if not r:
        return None
    item = dict(r)
    item["local"] = json.loads(item["local_match"]) if item["local_match"] else []
    item["suggestion"] = json.loads(item["llm_json"]) if item["llm_json"] else None
    item["candidates"] = json.loads(item["candidates_json"]) if item["candidates_json"] else None
    s = item["suggestion"]
    item["unsure"] = bool(s and s["confidence"] is not None and s["confidence"] < LOW_CONFIDENCE)
    if s and not item["unsure"]:
        item["query"], item["year"] = s["title"], s["year"]
    else:  # an unsure guess must not replace what the user typed: the provider's search is typo tolerant
        m = YEAR_RE.search(item["cleaned"] or "")
        item["query"] = clean(YEAR_RE.sub(" ", item["cleaned"] or "")) or item["cleaned"]
        item["year"] = int(m.group(0)) if m else None
    if item["confirmed_query"]:
        item["query"] = item["confirmed_query"]
    return item


# ---------------------------------------------------------------- step 2: search (1 API request)

def search(inbox_id: int, query: str, year: int | None) -> list[dict]:
    query = clean(query)
    docs = api().search(query, limit=10)
    if year:  # the provider's relevance order stays, the requested year goes first
        docs.sort(key=lambda d: d.get("year") != year)
    with db() as con:
        con.execute("UPDATE inbox SET confirmed_query = ?, candidates_json = ?, status = 'searched' WHERE id = ?",
                    (query, json.dumps(docs, ensure_ascii=False), inbox_id))
    return docs


def candidate_view(doc: dict, owned: set[int]) -> dict:
    poster = doc.get("poster") or {}
    rating = doc.get("rating") or {}
    votes = doc.get("votes") or {}
    return {
        "kp_id": doc.get("id"),
        "name": doc.get("name") or doc.get("alternativeName") or doc.get("enName") or "без названия",
        "original": doc.get("alternativeName") or doc.get("enName"),
        "year": doc.get("year"),
        "type": TYPE_LABELS.get(doc.get("type"), doc.get("type")),
        "poster": poster.get("previewUrl") or poster.get("url"),
        "rating_kp": rating.get("kp") or None,
        "rating_imdb": rating.get("imdb") or None,
        "votes_kp": votes.get("kp") or 0,
        "genres": ", ".join(g.get("name", "") for g in (doc.get("genres") or [])[:3]),
        "countries": ", ".join(c.get("name", "") for c in (doc.get("countries") or [])[:2]),
        "length": doc.get("movieLength") or doc.get("seriesLength"),
        "description": doc.get("shortDescription") or doc.get("description"),
        "owned": doc.get("id") in owned,
    }


def owned_ids() -> set[int]:
    with db() as con:
        return {r[0] for r in con.execute("SELECT kp_id FROM my_films")}


# ---------------------------------------------------------------- step 3: pick (no API request)

def seed_from_links(con: sqlite3.Connection, kp_id: int) -> bool:
    """Строка каталога уровня 'link' из film_links (фильм, известный как похожий/сиквел).
    True — фильм теперь есть в каталоге (уже был или только что добавлен)."""
    if con.execute("SELECT 1 FROM films WHERE kp_id = ?", (kp_id,)).fetchone():
        return True
    link = con.execute("SELECT * FROM film_links WHERE linked_id = ? LIMIT 1", (kp_id,)).fetchone()
    if not link:
        return False
    con.execute("""INSERT INTO films(kp_id, name, en_name, alternative_name, year, type, poster_url,
                                     rating_kp, detail_level, fetched_at)
                   VALUES (?,?,?,?,?,?,?,?, 'link', ?)""",
                (kp_id, link["name"], link["en_name"], link["alternative_name"], link["year"],
                 link["type"], link["poster_url"], link["rating_kp"], now()))
    return True


def ensure_film(kp_id: int) -> bool:
    """Каталожная строка для фильма, на который ссылают связи (клик по рекомендации/похожему).
    Локально, без запроса к API."""
    with db() as con:
        return seed_from_links(con, kp_id)


def pick(inbox_id: int | None, kp_id: int, source_text: str | None = None) -> int:
    item = get_inbox(inbox_id) if inbox_id else None
    doc = next((d for d in (item or {}).get("candidates") or [] if d.get("id") == kp_id), None)
    with db() as con:
        if doc is not None:
            upsert_film(con, doc, "search")
        elif not seed_from_links(con, kp_id):
            raise LookupError(f"film {kp_id} is neither a candidate nor known locally")
        con.execute("""INSERT INTO my_films(kp_id, watched, source_text, added_at, updated_at)
                       VALUES (?, 0, ?, ?, ?) ON CONFLICT(kp_id) DO NOTHING""",
                    (kp_id, source_text or (item or {}).get("input"), now(), now()))
        if inbox_id:
            con.execute("UPDATE inbox SET picked_kp_id = ?, status = 'picked' WHERE id = ?", (kp_id, inbox_id))
    threading.Thread(target=fetch_posters, args=(kp_id,), daemon=True).start()
    return kp_id


# ---------------------------------------------------------------- catalog writes

FILM_COLUMNS = ("name en_name alternative_name type is_series year description short_description slogan "
                "movie_length age_rating rating_kp rating_imdb rating_tmdb votes_kp votes_imdb poster_url "
                "poster_preview_url backdrop_url imdb_id tmdb_id detail_level raw_json fetched_at").split()


def upsert_film(con: sqlite3.Connection, doc: dict, level: str) -> None:
    """Write a provider record. A 'search' record never overwrites a 'full' one."""
    kp_id = doc["id"]
    current = con.execute("SELECT detail_level FROM films WHERE kp_id = ?", (kp_id,)).fetchone()
    if current and current[0] == "full" and level != "full":
        return
    rating, votes = doc.get("rating") or {}, doc.get("votes") or {}
    poster, backdrop, ext = doc.get("poster") or {}, doc.get("backdrop") or {}, doc.get("externalId") or {}
    row = {
        "name": doc.get("name"), "en_name": doc.get("enName"), "alternative_name": doc.get("alternativeName"),
        "type": doc.get("type"), "is_series": int(bool(doc.get("isSeries"))), "year": doc.get("year"),
        "description": doc.get("description"), "short_description": doc.get("shortDescription"),
        "slogan": doc.get("slogan"), "movie_length": doc.get("movieLength") or doc.get("seriesLength"),
        "age_rating": doc.get("ageRating"),
        "rating_kp": rating.get("kp") or None, "rating_imdb": rating.get("imdb") or None,
        "rating_tmdb": rating.get("tmdb") or None,
        "votes_kp": votes.get("kp") or None, "votes_imdb": votes.get("imdb") or None,
        "poster_url": poster.get("url"), "poster_preview_url": poster.get("previewUrl"),
        "backdrop_url": backdrop.get("url"), "imdb_id": ext.get("imdb"), "tmdb_id": ext.get("tmdb"),
        "detail_level": level, "raw_json": json.dumps(doc, ensure_ascii=False), "fetched_at": now(),
    }
    cols = ", ".join(FILM_COLUMNS)
    marks = ", ".join("?" for _ in FILM_COLUMNS)
    updates = ", ".join(f"{c} = excluded.{c}" for c in FILM_COLUMNS)
    con.execute(f"INSERT INTO films(kp_id, {cols}) VALUES (?, {marks}) ON CONFLICT(kp_id) DO UPDATE SET {updates}",
                (kp_id, *(row[c] for c in FILM_COLUMNS)))

    if doc.get("genres") is not None:
        con.execute("DELETE FROM film_genres WHERE kp_id = ?", (kp_id,))
        con.executemany("INSERT OR IGNORE INTO film_genres VALUES (?, ?)",
                        [(kp_id, g["name"]) for g in doc["genres"] if g.get("name")])
    if doc.get("countries") is not None:
        con.execute("DELETE FROM film_countries WHERE kp_id = ?", (kp_id,))
        con.executemany("INSERT OR IGNORE INTO film_countries VALUES (?, ?)",
                        [(kp_id, c["name"]) for c in doc["countries"] if c.get("name")])
    if level != "full":
        return

    con.execute("DELETE FROM film_persons WHERE kp_id = ?", (kp_id,))
    for i, p in enumerate(doc.get("persons") or []):
        if not p.get("id"):
            continue
        con.execute("""INSERT INTO persons(id, name, en_name, photo) VALUES (?,?,?,?)
                       ON CONFLICT(id) DO UPDATE SET name = coalesce(excluded.name, name),
                           en_name = coalesce(excluded.en_name, en_name), photo = coalesce(excluded.photo, photo)""",
                    (p["id"], p.get("name"), p.get("enName"), p.get("photo")))
        con.execute("INSERT INTO film_persons VALUES (?,?,?,?,?,?)",
                    (kp_id, i, p["id"], p.get("profession"), p.get("enProfession"), p.get("description")))

    con.execute("DELETE FROM film_facts WHERE kp_id = ?", (kp_id,))
    for i, fact in enumerate(doc.get("facts") or []):
        text = strip_html(fact.get("value"))
        if text:
            con.execute("INSERT INTO film_facts VALUES (?,?,?,?,?)",
                        (kp_id, i, fact.get("type"), int(bool(fact.get("spoiler"))), text))

    con.execute("DELETE FROM film_links WHERE kp_id = ?", (kp_id,))
    for kind, key in (("similar", "similarMovies"), ("sequel", "sequelsAndPrequels")):
        for m in doc.get(key) or []:
            if not m.get("id"):
                continue
            con.execute("INSERT OR REPLACE INTO film_links VALUES (?,?,?,?,?,?,?,?,?,?)",
                        (kp_id, m["id"], kind, m.get("name"), m.get("enName"), m.get("alternativeName"),
                         m.get("year"), m.get("type"),
                         (m.get("poster") or {}).get("previewUrl") or (m.get("poster") or {}).get("url"),
                         (m.get("rating") or {}).get("kp") or None))


def pending_enrich() -> list[int]:
    with db() as con:
        return [r[0] for r in con.execute(
            "SELECT kp_id FROM my_films JOIN films USING (kp_id) WHERE detail_level != 'full' ORDER BY added_at")]


def enrich_ids(ids: list[int]) -> int:
    """Полные записи для перечисленных фильмов: 1 запрос до 250 фильмов. И очередь коллекции
    (enrich_pending), и одна открытая карточка идут через здесь."""
    if not ids:
        return 0
    if not _enrich_lock.acquire(blocking=False):
        return 0
    try:
        docs = api().movies_by_ids(ids)
        with db() as con:
            for doc in docs:
                if doc.get("id"):
                    upsert_film(con, doc, "full")
        for doc in docs:  # a full record may bring a better poster
            if doc.get("id"):
                fetch_posters(doc["id"], only_missing=True)
        return len(docs)
    finally:
        _enrich_lock.release()


def enrich_pending() -> int:
    """Full records for every collection film not yet at 'full' level: 1 request per 250 films."""
    return enrich_ids(pending_enrich())


# ---------------------------------------------------------------- posters (not part of the API quota)

def fetch_posters(kp_id: int, only_missing: bool = False) -> None:
    with db() as con:
        r = con.execute("SELECT poster_url, poster_preview_url, poster_file, poster_small_file FROM films "
                        "WHERE kp_id = ?", (kp_id,)).fetchone()
    if not r:
        return
    updates = {}
    for column, url, suffix in (("poster_small_file", r["poster_preview_url"] or r["poster_url"], "_s"),
                                ("poster_file", r["poster_url"], "")):
        if not url or (only_missing and r[column]):
            continue
        try:
            resp = httpx.get(url, timeout=20, follow_redirects=True)
            resp.raise_for_status()
        except httpx.HTTPError:
            continue
        ctype = resp.headers.get("content-type", "")
        ext = ".png" if "png" in ctype else ".webp" if "webp" in ctype else ".jpg"
        name = f"{kp_id}{suffix}{ext}"
        (POSTERS_DIR / name).write_bytes(resp.content)
        updates[column] = name
    if updates:
        with db() as con:
            con.execute(f"UPDATE films SET {', '.join(f'{c} = ?' for c in updates)} WHERE kp_id = ?",
                        (*updates.values(), kp_id))


# ---------------------------------------------------------------- the user's list

SORTS = {
    "added": "m.added_at DESC",
    "year": "f.year DESC, f.name",
    "mine": "m.rating IS NULL, m.rating DESC, f.name",
    "kp": "f.rating_kp IS NULL, f.rating_kp DESC",
    "name": "f.name COLLATE NOCASE",
}


def gallery(status: str = "all", q: str = "", genre: str = "", sort: str = "added") -> list[dict]:
    where, args = [], []
    if status == "watched":
        where.append("m.watched = 1")
    elif status == "unwatched":
        where.append("m.watched = 0")
    if genre:
        where.append("EXISTS (SELECT 1 FROM film_genres g WHERE g.kp_id = f.kp_id AND g.genre = ?)")
        args.append(genre)
    sql = (f"SELECT f.*, m.watched, m.rating, m.added_at FROM my_films m JOIN films f USING (kp_id) "
           f"{'WHERE ' + ' AND '.join(where) if where else ''} ORDER BY {SORTS.get(sort, SORTS['added'])}")
    with db() as con:
        rows = [dict(r) for r in con.execute(sql, args)]
    if q:  # SQLite lower() is ASCII-only, so Cyrillic matching is done here
        k = title_key(q)
        rows = [r for r in rows if any(k in title_key(r[c]) for c in ("name", "en_name", "alternative_name") if r[c])]
    return rows


def stats() -> dict:
    with db() as con:
        r = con.execute("SELECT count(*) total, coalesce(sum(watched), 0) watched FROM my_films").fetchone()
        genres = [g[0] for g in con.execute(
            "SELECT genre FROM film_genres JOIN my_films USING (kp_id) GROUP BY genre ORDER BY count(*) DESC, genre")]
    return {"total": r["total"], "watched": r["watched"], "unwatched": r["total"] - r["watched"], "genres": genres}


def film(kp_id: int) -> dict | None:
    with db() as con:
        r = con.execute("SELECT f.*, m.watched, m.rating, m.note, m.source_text, m.added_at, m.watched_at, "
                        "(m.kp_id IS NOT NULL) AS in_collection "
                        "FROM films f LEFT JOIN my_films m USING (kp_id) WHERE f.kp_id = ?", (kp_id,)).fetchone()
        if not r:
            return None
        f = dict(r)
        f["type_label"] = TYPE_LABELS.get(f["type"], f["type"])
        f["genres"] = [g[0] for g in con.execute("SELECT genre FROM film_genres WHERE kp_id = ?", (kp_id,))]
        f["countries"] = [c[0] for c in con.execute("SELECT country FROM film_countries WHERE kp_id = ?", (kp_id,))]
        people = [dict(p) for p in con.execute(
            """SELECT p.id, coalesce(p.name, p.en_name) AS name, p.en_name, p.photo,
                      fp.profession, fp.en_profession, fp.role
               FROM film_persons fp JOIN persons p ON p.id = fp.person_id
               WHERE fp.kp_id = ? ORDER BY fp.ord""", (kp_id,))]
        f["directors"] = [p for p in people if p["en_profession"] == "director"]
        f["actors"] = [p for p in people if p["en_profession"] == "actor"]
        f["crew"] = []  # [(label, [names])] in a fixed order, actors and dubbing excluded
        for prof in CREW_ORDER:
            names = [p["name"] for p in people if p["en_profession"] == prof and p["name"]]
            if names:
                f["crew"].append((CREW_LABELS.get(prof, prof), names))
        f["facts"] = [dict(x) for x in con.execute(
            "SELECT type, spoiler, text FROM film_facts WHERE kp_id = ? ORDER BY ord", (kp_id,))]
        f.update(extras(json.loads(f["raw_json"]) if f["raw_json"] else {}))
        owned = owned_ids()
        f["links"] = {kind: [{**dict(l), "owned": l["linked_id"] in owned} for l in con.execute(
            "SELECT * FROM film_links WHERE kp_id = ? AND kind = ? ORDER BY rating_kp IS NULL, rating_kp DESC",
            (kp_id, kind))] for kind in ("sequel", "similar")}
    return f


CREW_ORDER = ["director", "writer", "producer", "operator", "composer", "design", "editor"]
CREW_LABELS = {"director": "Режиссёр", "writer": "Сценарий", "producer": "Продюсеры", "operator": "Оператор",
               "composer": "Композитор", "design": "Художники", "editor": "Монтаж"}
PREMIERE_LABELS = {"world": "в мире", "russia": "в России", "digital": "цифровая", "dvd": "DVD",
                   "bluray": "Blu-ray", "cinema": "в кино"}


def _money(m: dict | None) -> str | None:
    if not m or not m.get("value"):
        return None
    return f"{m.get('currency') or ''}{int(m['value']):,}".replace(",", " ")


def _day(value: str | None) -> str | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).strftime("%d.%m.%Y")
    except ValueError:
        return value[:10]


def extras(raw: dict) -> dict:
    """Card facts taken straight from the stored provider record (everything is kept in raw_json)."""
    fees = raw.get("fees") or {}
    premiere = raw.get("premiere") or {}
    videos = raw.get("videos") or {}
    return {
        "budget": _money(raw.get("budget")),
        "fees": [(label, _money(fees.get(key))) for key, label in
                 (("world", "в мире"), ("usa", "в США"), ("russia", "в России")) if _money(fees.get(key))],
        "premieres": [(PREMIERE_LABELS.get(k, k), _day(v)) for k, v in premiere.items()
                      if k in PREMIERE_LABELS and _day(v)],
        "top250": raw.get("top250"),
        "top10": raw.get("top10"),
        "mpaa": (raw.get("ratingMpaa") or "").upper() or None,
        "trailers": [v for v in (videos.get("trailers") or []) if v.get("url")][:3],
        "watch": [w for w in ((raw.get("watchability") or {}).get("items") or []) if w.get("url")],
        "critics": (raw.get("rating") or {}).get("filmCritics") or None,
        "seasons": len(raw.get("seasonsInfo") or []) or None,
    }


def set_watched(kp_id: int, watched: bool) -> None:
    with db() as con:
        if watched:
            con.execute("UPDATE my_films SET watched = 1, watched_at = coalesce(watched_at, ?), updated_at = ? "
                        "WHERE kp_id = ?", (now(), now(), kp_id))
        else:
            con.execute("UPDATE my_films SET watched = 0, rating = NULL, watched_at = NULL, updated_at = ? "
                        "WHERE kp_id = ?", (now(), kp_id))


def set_rating(kp_id: int, rating: int | None) -> None:
    if rating is not None and not 1 <= rating <= 10:
        raise ValueError("rating must be 1..10")
    with db() as con:
        con.execute("UPDATE my_films SET rating = ?, watched = 1, watched_at = coalesce(watched_at, ?), "
                    "updated_at = ? WHERE kp_id = ?", (rating, now(), now(), kp_id))


def remove(kp_id: int) -> None:
    """Removes the film from the user's list; the catalog record stays as a cache."""
    with db() as con:
        con.execute("DELETE FROM my_films WHERE kp_id = ?", (kp_id,))


__all__ = ["ApiError", "NoApiKey"]
