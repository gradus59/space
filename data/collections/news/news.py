"""News collection: RSS/Atom sources pulled in the background and sorted by the agent.

The flow:
  1. sources are added in «Настройки» → «Новости» (RSS/Atom urls, category by default);
  2. news.refresher() (a background task of the server) pulls the feeds on a common interval,
     dedups by guid, stores the raw text of every item;
  3. classify_pending() sends batches of ~10 items to the agent (news_agent): category from the
     closed list, tags, noise verdict. The raw answer is kept per item for audit;
  4. «Личное» → «Новости» reads by category. Reading never blocks on the agent: if the model is
     down, items stay in «Не разобрано» with their default category and the run is retried;
  5. digests: one digest per calendar day (a section per category), built by the agent from the
     day's «ok» items (latest 100 per category). The day's digest is rebuilt on demand; opening
     it marks its items read with read_via='digest' (manual read time is never overwritten).
     After midnight the background loop builds yesterday's digest automatically.

Storage: SPACE_DATA/news/news.sqlite. Noise expires after news_noise_days (14); other news are
kept news_keep_days (7 by default, 0 = forever) — digests keep a snapshot and survive cleanup.
Interest signals for digests: read_at / faved_at / opened.
"""
from __future__ import annotations

import asyncio
import html
import json
import re
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from pathlib import Path
from typing import Callable, Iterator

import httpx

import news_agent
import settings_store
import space_config as cfg

HERE = Path(__file__).resolve().parent
SCHEMA_VERSION = 2
DB_PATH = cfg.data_dir("news") / "news.sqlite"

FETCH_TIMEOUT = 10
MAX_FEED_BYTES = 3_000_000
USER_AGENT = "SpaceNews/1.0 (personal space, RSS reader)"
DEFAULT_CATEGORIES = ["Биржа и Акции", "Новости РФ", "AI и IT", "Политика"]
DEFAULT_INTERVAL_MIN = 60
DEFAULT_NOISE_DAYS = 14
DEFAULT_KEEP_DAYS = 7  # новости старше удаляются (дайджесты хранят снимок и не ломаются); 0 — вечно
TEXT_FILL_MAX = 40  # сколько страниц дотягиваем за один заход (ленты без описания)
DIGEST_MAX_ITEMS = 100  # новостей на категорию в дайджесте (свежие сверху)

TAG_RE = re.compile(r"<[^>]+>")
DROP_RE = re.compile(r"<(script|style)[^>]*>.*?</\1>", re.S | re.I)

_fetch_lock = threading.Lock()  # «Обновить сейчас» и refresher не должны бежать вдвоём
_digest_lock = threading.Lock()  # авто-сбор и ручной «Собрать за день» не должны бежать вдвоём


# ---------------------------------------------------------------- database

@contextmanager
def db() -> Iterator[sqlite3.Connection]:
    con = sqlite3.connect(DB_PATH, timeout=10)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys = ON")  # иначе ON DELETE CASCADE не работает
    try:
        yield con
        con.commit()
    finally:
        con.close()


def init_db() -> None:
    with db() as con:
        if con.execute("PRAGMA user_version").fetchone()[0] < SCHEMA_VERSION:
            con.executescript((HERE / "schema.sql").read_text(encoding="utf-8"))
        try:  # колонки добавлялись после первого релиза: база уже существует — добавляем на лету
            con.execute("ALTER TABLE items ADD COLUMN text_tried INTEGER NOT NULL DEFAULT 0")
        except sqlite3.OperationalError:
            pass
        try:
            con.execute("ALTER TABLE items ADD COLUMN read_via TEXT")
        except sqlite3.OperationalError:
            pass
        try:
            con.execute("ALTER TABLE digest_sections ADD COLUMN snap TEXT")
        except sqlite3.OperationalError:
            pass
        try:
            con.execute("ALTER TABLE digests ADD COLUMN read_at TEXT")
        except sqlite3.OperationalError:
            pass
        _backfill_snaps(con)
        for i, name in enumerate(DEFAULT_CATEGORIES):
            con.execute("INSERT OR IGNORE INTO categories (name, ord) VALUES (?, ?)", (name, i))


def _backfill_snaps(con) -> None:
    """Дайджесты, собранные до появления снимка: заполняем из живых новостей (один раз)."""
    rows = con.execute(
        "SELECT ds.id, ds.item_ids FROM digest_sections ds WHERE ds.snap IS NULL").fetchall()
    for r in rows:
        ids = json.loads(r["item_ids"] or "[]")
        snap = [{"id": i["id"], "t": i["title"], "s": i["sn"]}
                for i in con.execute(
                    "SELECT i.id, i.title, s.name AS sn FROM items i"
                    f" JOIN sources s ON s.id=i.source_id WHERE i.id IN ({','.join('?' * len(ids))})",
                    ids)] if ids else []
        con.execute("UPDATE digest_sections SET snap=? WHERE id=?",
                    (json.dumps(snap, ensure_ascii=False), r["id"]))


def now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _rows(cur) -> list[dict]:
    return [dict(r) for r in cur.fetchall()]


def meta_get(key: str, default: str = "") -> str:
    with db() as con:
        row = con.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return row["value"] if row else default


def meta_set(key: str, value: str) -> None:
    with db() as con:
        con.execute("INSERT INTO meta (key, value) VALUES (?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))


# ---------------------------------------------------------------- источники и категории

def categories() -> list[str]:
    with db() as con:
        return [r["name"] for r in con.execute("SELECT name FROM categories ORDER BY ord, id")]


def category_rows() -> list[dict]:
    """id + name — для настроек (удаление по id)."""
    with db() as con:
        return _rows(con.execute("SELECT id, name FROM categories ORDER BY ord, id"))


def category_add(name: str) -> None:
    name = name.strip()
    if not name:
        raise ValueError("пустая категория")
    with db() as con:
        con.execute("INSERT INTO categories (name, ord) VALUES (?, "
                    "COALESCE((SELECT MAX(ord) FROM categories), 0) + 1)", (name,))


def category_delete(cat_id: int) -> None:
    """Категория удаляется, её новости становятся «без категории» (не пропадают)."""
    with db() as con:
        row = con.execute("SELECT name FROM categories WHERE id=?", (cat_id,)).fetchone()
        if not row:
            raise ValueError("категория не найдена")
        con.execute("UPDATE items SET category='' WHERE category=?", (row["name"],))
        con.execute("UPDATE sources SET category='' WHERE category=?", (row["name"],))
        con.execute("DELETE FROM categories WHERE id=?", (cat_id,))


def sources(only_enabled: bool = False) -> list[dict]:
    # alias cnt, не items: у dict в шаблоне d.items достаёт встроенный метод, а не ключ
    sql = ("SELECT s.*, (SELECT COUNT(*) FROM items i WHERE i.source_id = s.id) AS cnt "
           "FROM sources s")
    if only_enabled:
        sql += " WHERE s.enabled = 1"
    sql += " ORDER BY s.id"
    with db() as con:
        return _rows(con.execute(sql))


def source_add(url: str, name: str = "", category: str = "") -> int:
    url = url.strip()
    if not url.startswith(("http://", "https://")):
        raise ValueError("ссылка должна начинаться с http:// или https://")
    name = (name.strip() or url.split("//", 1)[-1].split("/", 1)[0])
    with db() as con:
        cur = con.execute("INSERT INTO sources (name, url, category, created_at) VALUES (?, ?, ?, ?)",
                          (name, url, category, now()))
        return cur.lastrowid


def source_save(source_id: int, name: str, url: str, category: str, enabled: bool) -> None:
    with db() as con:
        cur = con.execute("UPDATE sources SET name=?, url=?, category=?, enabled=? WHERE id=?",
                          (name.strip() or "без имени", url.strip(), category, int(enabled), source_id))
        if not cur.rowcount:
            raise ValueError("источник не найден")


def source_delete(source_id: int) -> None:
    with db() as con:
        con.execute("DELETE FROM sources WHERE id=?", (source_id,))


# ---------------------------------------------------------------- загрузка лент

def strip_html(text: str | None) -> str:
    if not text:
        return ""
    t = DROP_RE.sub(" ", text)
    t = TAG_RE.sub(" ", t)
    return re.sub(r"\s+", " ", html.unescape(t)).strip()


def parse_date(value: str | None) -> str | None:
    """Любая дата ленты -> локальное iso-время; нераспознанная — None (сортируется по загрузке)."""
    if not value:
        return None
    v = value.strip()
    try:
        dt = datetime.fromisoformat(v.replace("Z", "+00:00"))
    except ValueError:
        try:
            dt = parsedate_to_datetime(v)
        except (TypeError, ValueError):
            return None
    if dt is None:
        return None
    if dt.tzinfo is not None:
        dt = dt.astimezone().replace(tzinfo=None)
    return dt.isoformat(timespec="seconds")


def _text(node, path: str) -> str:
    el = node.find(path)
    return "".join(el.itertext()).strip() if el is not None else ""


def _atom_link(entry) -> str:
    links = entry.findall("{*}link")
    for el in links:
        if el.get("href") and el.get("rel", "alternate") == "alternate":
            return el.get("href").strip()
    for el in links:
        if el.get("href"):
            return el.get("href").strip()
    return ""


def parse_feed(data: bytes) -> list[dict]:
    """RSS 2.0 (<item>) и Atom (<entry>) -> единый список записей. Кривой xml — пустой список."""
    import xml.etree.ElementTree as ET

    try:
        root = ET.fromstring(data)
    except (ET.ParseError, ValueError):
        return []
    out = []
    for node in list(root.iter()):
        tag = node.tag.rsplit("}", 1)[-1].lower()
        if tag not in ("item", "entry"):
            continue
        title = strip_html(_text(node, "{*}title"))
        if tag == "item":
            link = (_text(node, "{*}link") or "").strip()
            guid = _text(node, "{*}guid") or link
            content = _text(node, "{*}encoded") or _text(node, "{*}description")
            published = _text(node, "{*}pubDate") or _text(node, "{*}date")
        else:
            link = _atom_link(node)
            guid = _text(node, "{*}id") or link
            content = _text(node, "{*}content") or _text(node, "{*}summary")
            published = _text(node, "{*}published") or _text(node, "{*}updated")
        text = strip_html(content)
        if not title and not text:
            continue
        out.append({"guid": (guid or link or title)[:500], "link": link[:1000],
                    "title": title[:500], "summary": text[:600], "content": text,
                    "published": parse_date(published)})
    return out


def fetch_url(url: str) -> bytes:
    r = httpx.get(url, timeout=FETCH_TIMEOUT, follow_redirects=True,
                  headers={"User-Agent": USER_AGENT})
    r.raise_for_status()
    return r.content[:MAX_FEED_BYTES]


class _TextExtractor(HTMLParser):
    """Текст статьи из html без зависимостей: og/meta description + абзацы <p>."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.meta = ""
        self.paras: list[str] = []
        self._in_p = False
        self._buf: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag == "meta":
            a = dict(attrs)
            if not self.meta and (a.get("property") == "og:description"
                                  or a.get("name") == "description"):
                self.meta = (a.get("content") or "").strip()
        elif tag == "p":
            self._in_p, self._buf = True, []

    def handle_endtag(self, tag):
        if tag == "p" and self._in_p:
            text = re.sub(r"\s+", " ", "".join(self._buf)).strip()
            if len(text) > 40:
                self.paras.append(text)
            self._in_p = False

    def handle_data(self, data):
        if self._in_p:
            self._buf.append(data)


def extract_article(page: bytes) -> str:
    """Текст статьи: лид (og/meta description) + абзацы — чтобы агенту и читателю хватало текста."""
    ex = _TextExtractor()
    try:
        ex.feed(page.decode("utf-8", "replace"))
    except Exception:  # noqa: BLE001 - кривой html: берём что удалось
        pass
    parts = ([ex.meta] if ex.meta else []) + ex.paras
    return " ".join(parts)[:2000]


def _fill_texts(fetch: Callable[[str], bytes], limit: int) -> int:
    """Ленты без описания (Лента.ру, Ведомости) — дотягиваем текст страницы, один раз на запись."""
    with db() as con:
        rows = _rows(con.execute("SELECT id, link FROM items WHERE text_tried=0"
                                " AND (summary IS NULL OR summary='') LIMIT ?", (limit,)))
    for r in rows:
        text = ""
        if r["link"]:
            try:
                text = extract_article(fetch(r["link"]))
            except Exception:  # noqa: BLE001 - страница не открылась, второй раз не мучаем
                pass
        with db() as con:
            con.execute("UPDATE items SET summary=?, content=?, text_tried=1 WHERE id=?",
                        (text[:600] or None, text or None, r["id"]))
    return len(rows)


def fetch_all(fetch: Callable[[str], bytes] | None = None) -> dict:
    """Тянем все включённые источники; новые записи идут в базу со своей категорией по умолчанию.

    Возвращает {"new": N, "errors": M}; статус каждого источника пишется в last_status.
    """
    fetch = fetch or fetch_url
    result = {"new": 0, "errors": 0, "texts": 0, "skipped": False}
    if not _fetch_lock.acquire(blocking=False):
        result["skipped"] = True
        return result
    try:
        for s in sources(only_enabled=True):
            try:
                entries = parse_feed(fetch(s["url"]))
                n = 0
                with db() as con:
                    for e in entries:
                        cur = con.execute(
                            "INSERT OR IGNORE INTO items (source_id, guid, link, title, summary,"
                            " content, published, fetched_at, category) VALUES (?,?,?,?,?,?,?,?,?)",
                            (s["id"], e["guid"], e["link"], e["title"], e["summary"], e["content"],
                             e["published"], now(), s["category"]))
                        n += cur.rowcount
                result["new"] += n
                with db() as con:
                    con.execute("UPDATE sources SET last_fetch=?, last_status=? WHERE id=?",
                                (now(), f"ok, новых: {n}", s["id"]))
            except Exception as e:  # noqa: BLE001 - статус виден в настройках, цикл продолжается
                result["errors"] += 1
                with db() as con:
                    con.execute("UPDATE sources SET last_fetch=?, last_status=? WHERE id=?",
                                (now(), f"ошибка: {str(e)[:120]}", s["id"]))
        result["texts"] = _fill_texts(fetch, TEXT_FILL_MAX)
        meta_set("last_refresh", now())
    finally:
        _fetch_lock.release()
    return result

# ---------------------------------------------------------------- чтение

VIEW_FILTERS = {
    "all": "i.verdict != 'noise'",
    "unread": "i.verdict != 'noise' AND i.read_at IS NULL",
    "fav": "i.faved_at IS NOT NULL",
    "pending": "i.verdict IN ('pending','error')",
    "noise": "i.verdict = 'noise'",
}


def items(view: str = "all", cat: str = "", q: str = "", limit: int = 400) -> list[dict]:
    where = [VIEW_FILTERS.get(view, VIEW_FILTERS["all"])]
    args: list = []
    if cat == "_none":
        where.append("i.category = ''")
    elif cat:
        where.append("i.category = ?")
        args.append(cat)
    if q:
        where.append("(i.title LIKE ? OR i.summary LIKE ?)")
        args += [f"%{q}%"] * 2
    sql = ("SELECT i.*, s.name AS source_name FROM items i JOIN sources s ON s.id = i.source_id"
           f" WHERE {' AND '.join(where)}"
           " ORDER BY COALESCE(i.published, i.fetched_at) DESC, i.id DESC LIMIT ?")
    with db() as con:
        return _rows(con.execute(sql, (*args, limit)))


def item(item_id: int) -> dict | None:
    with db() as con:
        row = con.execute("SELECT i.*, s.name AS source_name, s.url AS source_url"
                          " FROM items i JOIN sources s ON s.id = i.source_id WHERE i.id=?",
                          (item_id,)).fetchone()
    return dict(row) if row else None


def stats() -> dict:
    with db() as con:
        views = {k: con.execute(f"SELECT COUNT(*) FROM items i WHERE {cond}").fetchone()[0]
                 for k, cond in VIEW_FILTERS.items()}
        cats = _rows(con.execute("SELECT i.category, COUNT(*) AS n FROM items i"
                                 " WHERE i.verdict != 'noise' GROUP BY i.category"))
    return {"views": views,
            "cats": [(r["category"], r["n"]) for r in cats],
            "none": next((r["n"] for r in cats if not r["category"]), 0)}


# ---------------------------------------------------------------- состояние чтения

def set_read(item_id: int, read: bool = True) -> None:
    with db() as con:
        con.execute("UPDATE items SET read_at=? WHERE id=?",
                    (now() if read else None, item_id))


def set_fav(item_id: int, fav: bool = True) -> None:
    with db() as con:
        con.execute("UPDATE items SET faved_at=? WHERE id=?",
                    (now() if fav else None, item_id))


def set_opened(item_id: int) -> None:
    """Переход по оригиналу: сигнал интереса + считается прочитанным."""
    with db() as con:
        con.execute("UPDATE items SET opened=1, read_at=COALESCE(read_at, ?) WHERE id=?",
                    (now(), item_id))


def set_category(item_id: int, category: str) -> None:
    with db() as con:
        con.execute("UPDATE items SET category=? WHERE id=?", (category, item_id))


def restore_noise(item_id: int) -> None:
    """Вернуть из шума: остаётся категория и теги, которые проставил агент."""
    with db() as con:
        con.execute("UPDATE items SET verdict='ok' WHERE id=? AND verdict='noise'", (item_id,))


# ---------------------------------------------------------------- разбор агентом

def pending(limit: int = 10) -> list[dict]:
    with db() as con:
        return _rows(con.execute("SELECT id, title, summary, content, category, tags FROM items"
                                 " WHERE verdict IN ('pending','error')"
                                 " ORDER BY fetched_at, id LIMIT ?", (limit,)))


def apply_verdict(item_id: int, category: str, tags: str, verdict: str, raw: str) -> None:
    with db() as con:
        con.execute("UPDATE items SET category=?, tags=?, verdict=?, agent_raw=? WHERE id=?",
                    (category, tags, verdict, raw, item_id))


def classify_pending(max_batches: int = 100_000,
                     progress: Callable[[int, int], None] | None = None) -> dict:
    """Разбираем очередь батчами: категория из списка, теги, шум. Ошибки — в verdict='error'
    (следующий вызов повторит), текст ответа агента сохраняется в каждой записи для аудита.
    За один вызов каждая запись берётся один раз: упавшие не перебираются по кругу.
    По умолчанию — вся очередь; progress(done, total) зовётся после каждого батча."""
    cats = categories()
    out = {"checked": 0, "ok": 0, "noise": 0, "errors": 0}
    queue = pending(limit=max_batches * news_agent.BATCH)
    if progress:
        progress(0, len(queue))
    for start in range(0, len(queue), news_agent.BATCH):
        rows = queue[start:start + news_agent.BATCH]
        try:
            results, raw = news_agent.classify(
                [{"id": r["id"], "title": r["title"],
                  "summary": r["summary"] or (r["content"] or "")[:300]} for r in rows], cats)
        except Exception as e:  # noqa: BLE001 - очередь не теряется, повтор позже
            for r in rows:
                apply_verdict(r["id"], r["category"], r["tags"], "error", str(e)[:300])
            out["errors"] += len(rows)
            continue
        by_id = {x.get("id"): x for x in results}
        for r in rows:
            x = by_id.get(r["id"]) or {}
            cat = x.get("category") or ""
            if cat not in cats:
                cat = r["category"]  # агент выдумал категорию — оставляем как было
            verdict = "noise" if x.get("noise") else "ok"
            apply_verdict(r["id"], cat, _tags(x.get("tags")), verdict, raw)
            out["checked"] += 1
            out["noise" if verdict == "noise" else "ok"] += 1
        if progress:
            progress(min(start + news_agent.BATCH, len(queue)), len(queue))
    return out


def _tags(value) -> str:
    if isinstance(value, str):
        value = value.split(",")
    seen, out = set(), []
    for t in value or []:
        t = str(t).strip().lower().strip("#")
        if t and t not in seen:
            seen.add(t)
            out.append(t)
    return ",".join(out[:3])


def cleanup_noise(days: int | None = None) -> int:
    """Шум — единственный с ограниченным сроком хранения (news_noise_days, по умолчанию 14)."""
    days = days if days is not None else settings_store.get_int("news_noise_days", DEFAULT_NOISE_DAYS)
    if days <= 0:
        return 0
    cutoff = (datetime.now() - timedelta(days=days)).isoformat(timespec="seconds")
    with db() as con:
        cur = con.execute("DELETE FROM items WHERE verdict='noise' AND fetched_at < ?", (cutoff,))
        return cur.rowcount


def cleanup_items(days: int | None = None) -> int:
    """Новости старше news_keep_days дней удаляются — дайджесты хранят свой снимок
    (заголовки, источники) и переживают удаление. 0 — хранить вечно."""
    days = days if days is not None else settings_store.get_int("news_keep_days", DEFAULT_KEEP_DAYS)
    if days <= 0:
        return 0
    cutoff = (datetime.now() - timedelta(days=days)).isoformat(timespec="seconds")
    with db() as con:
        cur = con.execute("DELETE FROM items WHERE COALESCE(published, fetched_at) < ?", (cutoff,))
        return cur.rowcount


# ---------------------------------------------------------------- дайджесты

_DAY_WHERE = "i.verdict='ok' AND i.category=? AND date(COALESCE(i.published, i.fetched_at))=?"


def _day_items(con, day: str, cat: str, limit: int | None = None) -> list[sqlite3.Row]:
    """Разобранные (не шум) новости категории за день, свежие сверху; limit — на дайджест."""
    sql = ("SELECT i.id, i.title, s.name AS src, COALESCE(i.summary, substr(i.content, 1, 250)) AS lead"
           " FROM items i JOIN sources s ON s.id=i.source_id"
           f" WHERE {_DAY_WHERE} ORDER BY COALESCE(i.published, i.fetched_at) DESC, i.id DESC")
    args: list = [cat, day]
    if limit:
        sql += " LIMIT ?"
        args.append(limit)
    return con.execute(sql, args).fetchall()


def build_digest(day: str, progress: Callable[[int, int], None] | None = None) -> dict:
    """Собрать (или пересобрать) дайджест за день: секция на категорию с новостями, темы — агент.

    В дайджест берутся последние DIGEST_MAX_ITEMS разобранных новостей категории (свежие сверху).
    Сырой ответ агента хранится в секции (аудит); упавшая секция не мешает остальным.
    """
    if not _digest_lock.acquire(blocking=False):
        return {"day": day, "skipped": True}
    try:
        with db() as con:  # пересборка: старый дайджест дня заменяется целиком
            con.execute("DELETE FROM digest_sections WHERE digest_id IN"
                        " (SELECT id FROM digests WHERE day=?)", (day,))
            con.execute("DELETE FROM digests WHERE day=?", (day,))
            cur = con.execute("INSERT INTO digests (day, created_at) VALUES (?, ?)", (day, now()))
            dig_id = cur.lastrowid
            todo = [(c, _day_items(con, day, c, DIGEST_MAX_ITEMS)) for c in categories()]
            todo = [(c, rows) for c, rows in todo if rows]
        model = news_agent.model_id()
        errors: list[str] = []
        covered = 0
        if progress:
            progress(0, len(todo))
        for done, (cat, rows) in enumerate(todo, 1):
            try:
                bullets, raw = news_agent.digest(
                    [{"id": r["id"], "title": r["title"], "lead": r["lead"]} for r in rows], cat)
            except Exception as e:  # noqa: BLE001 - секция падает, остальные собираются
                errors.append(f"{cat}: {str(e)[:150]}")
            else:
                with db() as con:
                    con.execute("INSERT INTO digest_sections (digest_id, category, bullets, item_ids,"
                                " agent_raw, snap) VALUES (?,?,?,?,?,?)",
                                (dig_id, cat, json.dumps(bullets, ensure_ascii=False),
                                 json.dumps([r["id"] for r in rows]), raw,
                                 json.dumps([{"id": r["id"], "t": r["title"], "s": r["src"]}
                                            for r in rows], ensure_ascii=False)))
                covered += len(rows)
            if progress:
                progress(done, len(todo))
        with db() as con:
            sections = con.execute("SELECT COUNT(*) FROM digest_sections WHERE digest_id=?",
                                   (dig_id,)).fetchone()[0]
            status = "done" if sections or not todo else "error"  # день без новостей — тоже done
            con.execute("UPDATE digests SET status=?, error=?, model=?, finished_at=? WHERE id=?",
                        (status, "; ".join(errors)[:500] or None, model, now(), dig_id))
        return {"day": day, "sections": sections, "items": covered, "errors": len(errors)}
    finally:
        _digest_lock.release()


def digests() -> list[dict]:
    """Список дней для страницы дайджестов: статус, секции, охвачено новостей."""
    with db() as con:
        rows = _rows(con.execute(
            "SELECT d.*, (SELECT COUNT(*) FROM digest_sections s WHERE s.digest_id=d.id) AS sections"
            " FROM digests d ORDER BY day DESC, d.id DESC"))
        for r in rows:
            arr = con.execute("SELECT item_ids FROM digest_sections WHERE digest_id=?",
                              (r["id"],)).fetchall()
            # ключ covered, не items: {{ d.items }} в шаблоне отдаёт встроенный метод dict
            r["covered"] = sum(len(json.loads(a["item_ids"])) for a in arr)
    return rows


def digest(day: str) -> dict | None:
    """Дайджест дня для страницы: секции (bullets/item_ids из JSON), покрытие за день
    и сами новости (byid) — заголовок, источник, состояние чтения."""
    with db() as con:
        row = con.execute("SELECT * FROM digests WHERE day=?", (day,)).fetchone()
        if not row:
            return None
        d = dict(row)
        d["sections"] = []
        ids: list[int] = []
        for s in con.execute("SELECT * FROM digest_sections WHERE digest_id=? ORDER BY id",
                             (row["id"],)):
            sec = dict(s)
            sec["bullets"] = json.loads(sec["bullets"] or "[]")
            sec["item_ids"] = json.loads(sec["item_ids"] or "[]")
            sec["snap"] = json.loads(sec["snap"] or "null")
            if sec["snap"] is None:  # секция без снимка (собрана до его появления)
                sec["snap"] = [{"id": i, "t": "", "s": ""} for i in sec["item_ids"]]
            sec["total_day"] = max(
                con.execute(f"SELECT COUNT(*) FROM items i WHERE {_DAY_WHERE}",
                            (sec["category"], day)).fetchone()[0],
                len(sec["snap"]))  # после чистки живых меньше, чем вошло в дайджест
            d["sections"].append(sec)
            ids += sec["item_ids"]
        d["byid"] = {r["id"]: dict(r) for r in con.execute(
            "SELECT i.id, i.title, i.read_at, i.read_via, s.name AS source_name FROM items i"
            " JOIN sources s ON s.id=i.source_id"
            f" WHERE i.id IN ({','.join('?' * len(ids))})", ids)} if ids else {}
    return d


def digest_mark_read(day: str) -> int:
    """Открытие дайджеста: его новости становятся прочитанными. Ранее прочитанные не перетираются
    (остаётся своё время; метка «дайджест» ставится только непрочитанным). Сам дайджест получает
    read_at (в списке видно, что прочитан); пересборка сбрасывает его. Возвращает сколько помечено."""
    with db() as con:
        con.execute("UPDATE digests SET read_at=COALESCE(read_at, ?) WHERE day=?", (now(), day))
        rows = con.execute("SELECT item_ids FROM digest_sections WHERE digest_id="
                           "(SELECT id FROM digests WHERE day=?)", (day,)).fetchall()
        ids = list(dict.fromkeys(i for r in rows for i in json.loads(r["item_ids"])))
        if not ids:
            return 0
        ph = ",".join("?" * len(ids))
        n = con.execute(f"SELECT COUNT(*) FROM items WHERE read_at IS NULL AND id IN ({ph})",
                        ids).fetchone()[0]
        con.execute("UPDATE items SET read_at=COALESCE(read_at, ?),"
                    " read_via=CASE WHEN read_at IS NULL THEN 'digest' ELSE read_via END"
                    f" WHERE id IN ({ph})", (now(), *ids))
    return n


def auto_digest_day() -> str | None:
    """Какой день нужно собрать автоматически: вчера, если дайджеста за него ещё нет.
    Сам сбор запускается отдельным потоком — вызовы модели длинные, цикл обновления не ждёт."""
    yesterday = (datetime.now() - timedelta(days=1)).date().isoformat()
    with db() as con:
        if con.execute("SELECT 1 FROM digests WHERE day=?", (yesterday,)).fetchone():
            return None
    return yesterday


# ---------------------------------------------------------------- фоновая работа страницы

_job_lock = threading.Lock()
_job: dict = {"state": "idle", "stage": "", "done": 0, "total": 0, "result": None,
              "finished_at": "", "redirect": "/news?fresh=1"}


def job_status() -> dict:
    return dict(_job)


def last_job() -> dict | None:
    """Итог последней фоновой работы — плашка «сколько успеха» на странице новостей."""
    try:
        data = json.loads(meta_get("last_job"))
        return data if isinstance(data, dict) else None
    except ValueError:
        return None


def job_start(mode: str = "all", day: str = "") -> bool:
    """Фоновая работа страницы новостей: загрузка лент и/или разбор агентом, либо сбор дайджеста
    за день. False — уже идёт (страница просто подхватывает прогресс)."""
    with _job_lock:
        if _job["state"] == "running":
            return False
        _job.update(state="running", stage="старт", done=0, total=0, result=None, finished_at="",
                    redirect=f"/news/digest/{day}" if mode == "digest" and day else "/news?fresh=1")
    threading.Thread(target=_job_run, args=(mode, day), daemon=True).start()
    return True


def _job_run(mode: str, day: str = "") -> None:
    result: dict = {"mode": mode}
    try:
        if mode == "digest":
            _job["stage"] = "собираем дайджест"
            result["digest"] = build_digest(
                day, progress=lambda done, total: _job.update(done=done, total=total))
        else:
            if mode != "classify":
                _job["stage"] = "тянем ленты"
                result["load"] = fetch_all()
            _job.update(stage="разбираем агентом", done=0, total=0)
            result["parse"] = classify_pending(
                progress=lambda done, total: _job.update(done=done, total=total))
            _job["stage"] = "чистим шум"
            cleanup_noise()
    except Exception as e:  # noqa: BLE001 - итог показывается и после падения
        result["error"] = str(e)[:200]
    result["finished_at"] = now()
    meta_set("last_job", json.dumps(result, ensure_ascii=False))
    _job.update(state="done", stage="", result=result, finished_at=result["finished_at"])


# ---------------------------------------------------------------- фоновый цикл

async def refresher() -> None:
    """Background task started by the server: feeds -> agent -> noise cleanup -> auto digest.
    Never raises."""
    while True:
        try:
            await asyncio.to_thread(fetch_all)
            await asyncio.to_thread(classify_pending)
            await asyncio.to_thread(cleanup_noise)
            await asyncio.to_thread(cleanup_items)
            day = await asyncio.to_thread(auto_digest_day)  # после полуночи — дайджест за вчера
            if day:
                threading.Thread(target=build_digest, args=(day,), daemon=True).start()
        except Exception:  # noqa: BLE001 - цикл живёт, статусы видны в настройках
            pass
        minutes = max(5, settings_store.get_int("news_interval_min", DEFAULT_INTERVAL_MIN))
        await asyncio.sleep(minutes * 60)
