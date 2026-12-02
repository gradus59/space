"""Films pages: gallery, film card, add flow (input -> confirm -> candidates -> pick).

Раздел «Настройки → Фильмы» (srouter) — пороги пересчёта рекомендаций.
Порядок маршрутов важен: литеральные пути (/showcase/add, /rec/…) объявлены до /{kp_id}.
"""
from __future__ import annotations

import json
from pathlib import Path
from urllib.parse import quote

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

import films
import recommend
import settings_store
import settings_web
import showcase
import space_web

HERE = Path(__file__).resolve().parent
templates = space_web.templates(HERE / "templates",
                                HERE.parents[1] / "core" / "settings" / "templates")
router = APIRouter(prefix="/films")
srouter = APIRouter(prefix="/settings/films")


def _redirect(url: str) -> Response:
    """For fetch-driven forms: space.js follows X-Redirect."""
    return Response(status_code=204, headers={"X-Redirect": url})


def _ctx(request: Request, **kw) -> dict:
    return {"request": request, "api_calls": films.calls_today(), "api_limit": films.DAILY_LIMIT,
            "has_key": films.has_api_key(), "section": "personal", "item_id": "films", **kw}


def _sctx(request: Request, **kw) -> dict:
    return {"request": request, "section": "settings", "item_id": "films",
            "items": settings_web.SETTINGS_ITEMS, **kw}


# ---------------------------------------------------------------- gallery

@router.get("", response_class=HTMLResponse)
def gallery(request: Request, status: str = "all", q: str = "", genre: str = "", sort: str = "added"):
    return templates.TemplateResponse(request, "gallery.html", _ctx(
        request, items=films.gallery(status, q, genre, sort), stats=films.stats(),
        status=status, q=q, genre=genre, sort=sort, sc=showcase.items(), rec=recommend.items()))


# ---------------------------------------------------------------- add flow

@router.get("/add", response_class=HTMLResponse)
def add_page(request: Request, text: str = ""):
    return templates.TemplateResponse(request, "add.html", _ctx(request, text=text))


@router.post("/add/start", response_class=HTMLResponse)
def add_start(request: Request, text: str = Form(...), ai: bool = Form(False)):
    """Dispatch: with 'AI' on, the model refines the title first; without it, search as typed."""
    if not text.strip():
        return HTMLResponse('<p class="note">Введите название.</p>')
    inbox_id = films.start_add(text, use_llm=ai)
    if ai:
        return templates.TemplateResponse(request, "_add_confirm.html",
                                          _ctx(request, item=films.get_inbox(inbox_id)))
    item = films.get_inbox(inbox_id)
    return _search_candidates(request, inbox_id, item["cleaned"], None)


def _search_candidates(request: Request, inbox_id: int, query: str, year_n: int | None) -> HTMLResponse:
    error = None
    candidates = []
    try:
        owned = films.owned_ids()
        candidates = [films.candidate_view(d, owned) for d in films.search(inbox_id, query, year_n)]
    except films.NoApiKey:
        error = "nokey"
    except films.ApiError as e:
        error = str(e)
    item = films.get_inbox(inbox_id)
    return templates.TemplateResponse(request, "_add_candidates.html", _ctx(
        request, item=item, query=query, year=year_n, candidates=candidates, error=error))


@router.post("/add/{inbox_id}/search", response_class=HTMLResponse)
def add_search(request: Request, inbox_id: int, query: str = Form(...), year: str = Form("")):
    item = films.get_inbox(inbox_id)
    if not item:
        raise HTTPException(404)
    return _search_candidates(request, inbox_id, query, films._to_year(year))


@router.post("/add/{inbox_id}/pick")
def add_pick(inbox_id: int, kp_id: int = Form(...)):
    films.pick(inbox_id, kp_id)
    return _redirect(f"/films/{kp_id}?added=1")


@router.post("/showcase/add", response_class=HTMLResponse)
def showcase_add(kp_id: int = Form(...)):
    """Добавить фильм из витринки (он уже в каталоге на уровне 'search'): без запроса поиска."""
    try:
        films.pick(None, kp_id, source_text="из витринки")
    except LookupError:
        raise HTTPException(404)
    return HTMLResponse('<span class="added">✓ в списке</span>')


@router.post("/rec/add", response_class=HTMLResponse)
def rec_add(kp_id: int = Form(...)):
    """Добавить из рекомендаций: фильм известен локально (film_links), поиск не нужен."""
    try:
        films.pick(None, kp_id, source_text="из рекомендаций")
    except LookupError:
        raise HTTPException(404)
    return HTMLResponse(f'<span class="added">✓ <a href="/films/{kp_id}">в списке</a></span>')


@router.post("/rec/hide", response_class=HTMLResponse)
def rec_hide(kp_id: int = Form(...)):
    """«Не интересно»: скрыть карточку и записать сигнал (учёт в счёте — следующий шаг)."""
    recommend.hide(kp_id)
    return HTMLResponse('<span class="muted small">скрыто</span>')


# ---------------------------------------------------------------- настройки фильмов

@srouter.get("", response_class=HTMLResponse)
def films_settings(request: Request):
    snap = recommend.current()
    stored = json.loads(snap["items"] or "[]") if snap else []
    ta, tw = recommend.trigger()
    return templates.TemplateResponse(request, "settings_films.html", _sctx(
        request, trigger_added=ta, trigger_watched=tw, snap=snap, snap_n=len(stored),
        snap_disp=recommend.disp(snap["built_at"]) if snap else None, msgs=_msgs(request)))


def _msgs(request: Request) -> list[str]:
    return [m for m in request.query_params.getlist("m") if m]


@srouter.post("/prefs")
def films_prefs(trigger_added: int = Form(2), trigger_watched: int = Form(2)):
    ta, tw = min(50, max(1, trigger_added)), min(50, max(1, trigger_watched))
    settings_store.set_value("rec_trigger_added", str(ta))
    settings_store.set_value("rec_trigger_watched", str(tw))
    return RedirectResponse(
        f"/settings/films?m={quote(f'порог пересчёта: +{ta} добавлений / +{tw} просмотров')}",
        status_code=303)


@router.post("/{kp_id}/add")
def add_known(kp_id: int):
    """Add a film already known locally (e.g. from 'similar' or 'sequels'): no search request."""
    films.pick(None, kp_id, source_text="из связанных")
    return _redirect(f"/films/{kp_id}?added=1")


# ---------------------------------------------------------------- film card

@router.get("/{kp_id}", response_class=HTMLResponse)
def film_page(request: Request, kp_id: int, added: int = 0):
    f = films.film(kp_id)
    if not f:  # фильм известен только по связям (рекомендация, «похожий», сиквел): кладём строку
        if not films.ensure_film(kp_id):
            raise HTTPException(404)
        f = films.film(kp_id)
    enrich_error = None
    if f["detail_level"] != "full" and films.has_api_key():
        try:  # один запрос: вся очередь ожидающих (если фильм в коллекции) или только эта карточка
            if f["in_collection"]:
                films.enrich_pending()
            else:
                films.enrich_ids([kp_id])
            f = films.film(kp_id)
        except (films.ApiError, films.NoApiKey) as e:
            enrich_error = str(e)
    return templates.TemplateResponse(request, "film.html", _ctx(
        request, f=f, added=added, enrich_error=enrich_error))


def _mine(request: Request, kp_id: int) -> HTMLResponse:
    return templates.TemplateResponse(request, "_mine.html", _ctx(request, f=films.film(kp_id)))


@router.post("/{kp_id}/watched", response_class=HTMLResponse)
def film_watched(request: Request, kp_id: int, watched: int = Form(...)):
    films.set_watched(kp_id, bool(watched))
    return _mine(request, kp_id)


@router.post("/{kp_id}/rating", response_class=HTMLResponse)
def film_rating(request: Request, kp_id: int, rating: int = Form(...)):
    films.set_rating(kp_id, rating or None)
    return _mine(request, kp_id)


@router.post("/{kp_id}/remove")
def film_remove(kp_id: int):
    films.remove(kp_id)
    return _redirect("/films")
