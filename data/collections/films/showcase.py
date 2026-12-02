"""Витринка фильмов: раз в сутки новинки мира, снимок дня (как дайджесты новостей).

Два списка:
  * popular — новинки текущего года по числу голосов (мировые релизы, без шума);
  * rated   — высоко оценённые (rating.kp 7-10, votes.kp >= 5000), шум жанров
              (документальный/короткометражка/концерт/реальное ТВ) отсеивается локально.

Фильмы кладутся в каталог на уровне 'search' (upsert_film не перетирает 'full'), постеры
скачиваются в фоне. Снимок хранится в таблице showcase: popular/rated — JSON-списки kp_id.
"""
from __future__ import annotations

import asyncio
import json
import threading
from datetime import date, datetime

import films
from poiskkino import ApiError, NoApiKey

NOISE_GENRES = {"документальный", "короткометражка", "концерт", "реальное ТВ"}
POPULAR_LIMIT = 20
RATED_LIMIT = 20
RATED_FETCH = 30            # тянем с запасом, шум уйдёт при фильтрации

_build_lock = threading.Lock()


def _day_disp(day: str) -> str:
    try:
        return datetime.strptime(day, "%Y-%m-%d").strftime("%d.%m.%Y")
    except ValueError:
        return day


def _pull(kind: str) -> list[dict]:
    year = date.today().year
    if kind == "popular":
        params = {"year": year, "type": "movie", "sortField": "votes.kp", "sortType": -1}
        limit = POPULAR_LIMIT
    else:
        params = {"year": year, "rating.kp": "7-10", "votes.kp": "5000-100000000",
                  "sortField": "rating.kp", "sortType": -1}
        limit = RATED_FETCH
    docs = films.api().filter(params, limit=limit)
    if kind == "rated":
        docs = [d for d in docs if not (NOISE_GENRES & {g.get("name") for g in (d.get("genres") or [])})]
        docs = docs[:RATED_LIMIT]
    return [d for d in docs if d.get("id")]


def build(day: str | None = None) -> dict:
    """Собрать (или пересобрать) витринку за день. 2 запроса к API."""
    day = day or date.today().isoformat()
    if not films.has_api_key():
        return {"day": day, "error": "nokey"}
    if not _build_lock.acquire(blocking=False):
        return {"day": day, "skipped": True}
    try:
        popular = _pull("popular")
        rated = _pull("rated")
        all_docs = popular + rated
        with films.db() as con:
            for doc in all_docs:
                films.upsert_film(con, doc, "search")
            con.execute(
                "INSERT INTO showcase(day, popular, rated, built_at) VALUES (?,?,?,?)"
                " ON CONFLICT(day) DO UPDATE SET popular=excluded.popular,"
                " rated=excluded.rated, built_at=excluded.built_at",
                (day, json.dumps([d["id"] for d in popular]),
                 json.dumps([d["id"] for d in rated]), films.now()))
        for doc in all_docs:
            threading.Thread(target=films.fetch_posters, args=(doc["id"],), daemon=True).start()
        return {"day": day, "popular": len(popular), "rated": len(rated)}
    except (ApiError, NoApiKey) as e:
        return {"day": day, "error": str(e)[:200]}
    finally:
        _build_lock.release()


def current() -> dict | None:
    with films.db() as con:
        row = con.execute("SELECT * FROM showcase ORDER BY day DESC, id DESC LIMIT 1").fetchone()
    return dict(row) if row else None


def _load(ids_json: str, owned: set[int]) -> list[dict]:
    ids = json.loads(ids_json or "[]")
    if not ids:
        return []
    ph = ",".join("?" * len(ids))
    with films.db() as con:
        rows = con.execute(
            f"SELECT kp_id, name, alternative_name, en_name, year, type, rating_kp, votes_kp,"
            f" poster_file, poster_small_file, poster_preview_url, poster_url"
            f" FROM films WHERE kp_id IN ({ph})", ids).fetchall()
    by_id = {r["kp_id"]: dict(r) for r in rows}
    out = []
    for kp in ids:
        r = by_id.get(kp)
        if not r:
            continue
        r["owned"] = kp in owned
        r["type_label"] = films.TYPE_LABELS.get(r["type"], r["type"])
        out.append(r)
    return out


def items() -> dict | None:
    """Последняя витринка для страницы: день + два упорядоченных списка карточек."""
    row = current()
    if not row:
        return None
    owned = films.owned_ids()
    return {"day": row["day"], "day_disp": _day_disp(row["day"]),
            "popular": _load(row["popular"], owned),
            "rated": _load(row["rated"], owned)}


async def refresher() -> None:
    """Фоновый цикл: раз в час, если витринки за сегодня нет — собрать. Никогда не падает."""
    while True:
        try:
            today = date.today().isoformat()
            c = current()
            if c is None or c["day"] != today:
                await asyncio.to_thread(build, today)
        except Exception:  # noqa: BLE001 - сбой сбора не должен ронять цикл
            pass
        await asyncio.sleep(3600)
