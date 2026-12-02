"""Рекомендации «под себя» (тёплый блок под витринкой на странице фильмов).

Витринка — «что в мире»: раз в сутки из API ПоискКино. Рекомендации — «что тебе»:
считаются целиком локально из своих таблиц (my_films, film_links, film_genres), ни одного
запроса к API. Пересчёт по триггеру «+N добавлений ИЛИ +M просмотров» с момента прошлой
сборки (N и M — «Настройки → Фильмы», по умолчанию 2/2); под списком строка прогресса.
Триггер проверяется при открытии страницы фильмов, пересчёт быстрый и идёт на месте.

Кандидаты и счёт:
  * сиквелы/приквелы просмотренного  +3.0 за связь — самый сильный сигнал;
  * «похожие» у фильмов с оценкой 7+  +(оценка − 6) за связь, то есть +1..+4;
  * жанровый буст                     +0.6 за каждый общий жанр с жанрами оценённых 7+;
  * буст мировой оценки               +0.3 × (КП − 7), если КП кандидата выше 7.
Исключаются: всё из списка (my_films) и скрытое «не интересно» (rec_feedback).

«Не интересно» (× на карточке) пока только скрывает карточку и пишет строку в rec_feedback.
Как учитывать сигнал в счёте (например, занижать «похожие» того же фильма-источника) —
открытый вопрос; данные копятся с первого дня, чтобы решение было чем подкрепить.
"""
from __future__ import annotations

import json
import sqlite3
import threading
from datetime import datetime

import films
import settings_store

REC_LIMIT = 12
DEFAULT_TRIGGER = 2  # пересчёт после +N добавлений / +M просмотров (настройки /settings/films)

_build_lock = threading.Lock()


# ---------------------------------------------------------------- триггер и прогресс

def trigger() -> tuple[int, int]:
    """Порог пересчёта: (добавлений, просмотров)."""
    return (settings_store.get_int("rec_trigger_added", DEFAULT_TRIGGER),
            settings_store.get_int("rec_trigger_watched", DEFAULT_TRIGGER))


def _hidden_ids() -> set[int]:
    with films.db() as con:
        return {r[0] for r in con.execute("SELECT kp_id FROM rec_feedback WHERE hidden = 1")}


def current() -> dict | None:
    with films.db() as con:
        row = con.execute("SELECT * FROM recommendations ORDER BY id DESC LIMIT 1").fetchone()
    return dict(row) if row else None


def since(built_at: str) -> tuple[int, int]:
    """Сколько добавлений и (первых) просмотров случилось после built_at."""
    with films.db() as con:
        added = con.execute("SELECT count(*) FROM my_films WHERE added_at > ?", (built_at,)).fetchone()[0]
        watched = con.execute("SELECT count(*) FROM my_films WHERE watched_at > ?", (built_at,)).fetchone()[0]
    return added, watched


def due() -> bool:
    snap = current()
    if not snap:
        return True
    added, watched = since(snap["built_at"])
    ta, tw = trigger()
    return added >= ta or watched >= tw


def needed() -> dict:
    """Сколько осталось до пересчёта — для строки прогресса под списком."""
    snap = current()
    added, watched = since(snap["built_at"]) if snap else (0, 0)
    ta, tw = trigger()
    return {"added": max(0, ta - added), "watched": max(0, tw - watched)}


# ---------------------------------------------------------------- сборка

def _scored(con: sqlite3.Connection) -> list[dict]:
    """Кандидаты со счётом и пояснением «почему», отсортированные. Всё локально."""
    cand: dict[int, dict] = {}

    def add(link: sqlite3.Row, points: float, why: str) -> None:
        kp = link["linked_id"]
        c = cand.setdefault(kp, {"kp_id": kp, "score": 0.0, "why": [], "rating": 0.0})
        c["score"] += points
        if why not in c["why"]:
            c["why"].append(why)
        c["rating"] = max(c["rating"], link["rating_kp"] or 0.0)

    # «похожие» у фильмов с моей оценкой 7+
    for r in con.execute("""
            SELECT l.*, m.rating AS seed_rating, f.name AS seed_name
            FROM film_links l
            JOIN my_films m ON m.kp_id = l.kp_id
            JOIN films f ON f.kp_id = l.kp_id
            WHERE l.kind = 'similar' AND m.rating >= 7"""):
        add(r, (r["seed_rating"] or 7) - 6, f"похоже на «{r['seed_name']}»")

    # сиквелы и приквелы просмотренного
    for r in con.execute("""
            SELECT l.*, f.name AS seed_name
            FROM film_links l
            JOIN my_films m ON m.kp_id = l.kp_id
            JOIN films f ON f.kp_id = l.kp_id
            WHERE l.kind = 'sequel' AND m.watched = 1"""):
        add(r, 3.0, f"сиквел «{r['seed_name']}»")

    # жанровый буст: общие жанры с жанрами оценённых фильмов (у связанных жанров может не быть)
    top_genres = {g for g, in con.execute(
        """SELECT DISTINCT g.genre FROM film_genres g JOIN my_films m ON m.kp_id = g.kp_id
           WHERE m.rating >= 7""")}
    if top_genres and cand:
        ids = list(cand)
        ph = ",".join("?" * len(ids))
        overlap = {}
        for kp, genre in con.execute(f"SELECT kp_id, genre FROM film_genres WHERE kp_id IN ({ph})", ids):
            if genre in top_genres:
                overlap[kp] = overlap.get(kp, 0) + 1
        for kp, n in overlap.items():
            cand[kp]["score"] += 0.6 * n

    # буст мировой оценки: рейтинг КП кандидата (в каталоге он точнее, чем в строке связи)
    ids = [kp for kp, c in cand.items() if c["rating"] < 7]
    if ids:
        ph = ",".join("?" * len(ids))
        for kp, rating in con.execute(f"SELECT kp_id, rating_kp FROM films WHERE kp_id IN ({ph})", ids):
            if rating:
                cand[kp]["rating"] = max(cand[kp]["rating"], rating)
    for c in cand.values():
        if c["rating"] > 7:
            c["score"] += 0.3 * (c["rating"] - 7)

    # исключения и порядок
    owned = films.owned_ids()
    hidden = _hidden_ids()
    out = [c for kp, c in cand.items() if kp not in owned and kp not in hidden]
    out.sort(key=lambda c: (-c["score"], -c["rating"]))
    for c in out:
        c["why"] = ", ".join(c["why"][:2])
    return out[:REC_LIMIT]


def build() -> dict:
    """Пересчитать рекомендации (локально, без API). Хранится только последний снимок."""
    if not _build_lock.acquire(blocking=False):
        return {"skipped": True}
    try:
        with films.db() as con:
            items = _scored(con)
            ts = films.now()
            con.execute("DELETE FROM recommendations")
            con.execute("INSERT INTO recommendations(built_at, items) VALUES (?, ?)",
                        (ts, json.dumps(items, ensure_ascii=False)))
        return {"built_at": ts, "items": len(items)}
    finally:
        _build_lock.release()


# ---------------------------------------------------------------- показ

def disp(ts: str) -> str:
    """«25.11 19:12» для отметки времени сборки."""
    try:
        return datetime.fromisoformat(ts).strftime("%d.%m %H:%M")
    except (TypeError, ValueError):
        return (ts or "")[:16]


def _cards(ids: list[int]) -> list[dict]:
    """Карточки для показа: данные из строк связей, постер/рейтинг — из каталога, если есть."""
    if not ids:
        return []
    ph = ",".join("?" * len(ids))
    with films.db() as con:
        rows = con.execute(f"""
            SELECT l.linked_id AS kp_id, l.name, l.en_name, l.alternative_name, l.year, l.type,
                   l.poster_url, l.rating_kp,
                   f.poster_small_file, f.poster_preview_url, f.rating_kp AS cat_rating
            FROM film_links l LEFT JOIN films f ON f.kp_id = l.linked_id
            WHERE l.linked_id IN ({ph})
            GROUP BY l.linked_id""", ids).fetchall()
    out = []
    for r in rows:
        c = dict(r)
        c["poster"] = (f"/media/films/posters/{c['poster_small_file']}" if c["poster_small_file"]
                       else c["poster_preview_url"] or c["poster_url"])
        c["rating_kp"] = c["cat_rating"] or c["rating_kp"]
        c["type_label"] = films.TYPE_LABELS.get(c["type"], c["type"])
        out.append(c)
    return out


def items() -> dict | None:
    """Блок для страницы фильмов. Если триггер сработал — сначала пересчёт (быстро, локально)."""
    if due():
        build()
    snap = current()
    if not snap:
        return None
    stored = json.loads(snap["items"] or "[]")
    cards = _cards([c["kp_id"] for c in stored])
    by_id = {c["kp_id"]: c for c in cards}
    owned = films.owned_ids()
    hidden = _hidden_ids()  # скрытое уходит из показа сразу, без пересчёта (прогресс не сбрасываем)
    out = []
    for c in stored:
        card = by_id.get(c["kp_id"])
        if not card or c["kp_id"] in hidden:
            continue
        card["owned"] = card["kp_id"] in owned
        card["why"] = c.get("why")
        out.append(card)
    if not out:
        return None
    need = needed()
    return {"built_disp": disp(snap["built_at"]), "cards": out,
            "need_added": need["added"], "need_watched": need["watched"]}


# ---------------------------------------------------------------- обратная связь

def hide(kp_id: int) -> None:
    """«Не интересно»: скрыть из показа и записать сигнал. В счёте пока не участвует."""
    with films.db() as con:
        con.execute("""INSERT INTO rec_feedback(kp_id, hidden, ts) VALUES (?, 1, ?)
                       ON CONFLICT(kp_id) DO UPDATE SET hidden = 1, ts = excluded.ts""",
                    (kp_id, films.now()))
