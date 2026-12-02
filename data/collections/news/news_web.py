"""News pages: reading list («Личное» → «Новости»), article, digests, settings tab.

The reading list is filtered by view (Все / Непрочитанные / Избранное / Шум) and by category.
Small actions (read, fav, restore from noise) are fetch-forms that redraw the item row
(`_nrow.html`); settings forms are plain posts with a redirect back. Digests live per day:
the list page offers building any day, opening a digest marks its items read.

Route order matters: literal paths (/refresh, /classify, /go, /digests, /digest) are declared
before /{item_id}.
"""
from __future__ import annotations

import re
from datetime import date
from pathlib import Path
from urllib.parse import quote, urlencode

from fastapi import APIRouter, Form, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response

import news
import settings_store
import settings_web
import space_web

HERE = Path(__file__).resolve().parent
templates = space_web.templates(HERE / "templates",
                                HERE.parents[1] / "core" / "settings" / "templates")
router = APIRouter(prefix="/news")
srouter = APIRouter(prefix="/settings/news")

VIEW_LABELS = [("all", "Все"), ("unread", "Непрочитанные"), ("fav", "Избранное"),
               ("noise", "Шум")]

# Вкладки внутренней навигации настроек новостей (URL: ?tab=).
SETTINGS_TABS = [("sources", "Источники"), ("categories", "Категории"), ("agent", "Агент и обновление")]
SETTINGS_TAB_IDS = dict(SETTINGS_TABS)


def _ctx(request: Request, **kw) -> dict:
    return {"request": request, "section": "personal", "item_id": "news", **kw}


def _sctx(request: Request, **kw) -> dict:
    return {"request": request, "section": "settings", "item_id": "news",
            "items": settings_web.SETTINGS_ITEMS, **kw}


def _redirect(url: str) -> Response:
    """For fetch-driven forms: space.js follows X-Redirect."""
    return Response(status_code=204, headers={"X-Redirect": url})


# ---------------------------------------------------------------- лента чтения

@router.get("", response_class=HTMLResponse)
def news_page(request: Request, view: str = "all", cat: str = "", q: str = "",
              wait: int = 0, fresh: int = 0):
    if view not in dict(VIEW_LABELS):
        view = "all"
    job = news.job_status()
    s = news.stats()
    counts = dict(s["cats"])
    return templates.TemplateResponse(request, "news.html", _ctx(
        request, items=news.items(view=view, cat=cat, q=q), stats=s,
        views=VIEW_LABELS, view=view, cat=cat, q=q,
        cats=[(name, counts.get(name, 0)) for name in news.categories()],
        banner=news.last_job() if fresh else None,
        wait=bool(wait) or job["state"] == "running",
        last_refresh=news.meta_get("last_refresh")))


@router.get("/job")
def news_job():
    """Прогресс фоновой работы: страница опрашивает её сама и перезагружается по завершении."""
    return JSONResponse(news.job_status())


@router.post("/refresh")
def news_refresh():
    """Загрузка лент + разбор агентом в фоне; страница уходит в режим ожидания с прогрессом."""
    news.job_start("all")
    return RedirectResponse("/news?wait=1", status_code=303)


@router.post("/classify")
def news_classify():
    """Разобрать очередь агентом без загрузки лент (после добавления источников)."""
    news.job_start("classify")
    return RedirectResponse("/news?wait=1", status_code=303)


@router.get("/go/{item_id}")
def news_go(item_id: int):
    """Переход по оригиналу: opened=1 (сигнал интереса) и редирект на ссылку новости."""
    it = news.item(item_id)
    if not it:
        raise HTTPException(404)
    news.set_opened(item_id)
    if not it["link"]:
        return RedirectResponse(f"/news/{item_id}", status_code=303)
    return RedirectResponse(it["link"], status_code=303)


# ---------------------------------------------------------------- дайджесты

@router.get("/digests", response_class=HTMLResponse)
def digests_page(request: Request, wait: int = 0, m: str = ""):
    return templates.TemplateResponse(request, "digests.html", _ctx(
        request, digests=news.digests(), today=date.today().isoformat(), m=m,
        wait=bool(wait) or news.job_status()["state"] == "running"))


@router.post("/digests/build")
def digest_build(day: str = Form(...)):
    """Собрать/пересобрать дайджест за день (не позже сегодня) фоновой работой."""
    day = (day or "").strip()
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day) or day > date.today().isoformat():
        return _digests_back("дата должна быть не позже сегодня")
    if not news.job_start("digest", day=day):
        return _digests_back("уже что-то собирается — дождитесь завершения")
    return RedirectResponse("/news/digests?wait=1", status_code=303)


def _digests_back(msg: str) -> Response:
    return RedirectResponse(f"/news/digests?m={quote(msg)}", status_code=303)


@router.get("/digest/{day}", response_class=HTMLResponse)
def digest_page(request: Request, day: str):
    """Дайджест за день; открытие помечает его новости прочитанными (read_via='digest')."""
    d = news.digest(day)
    if not d:
        raise HTTPException(404)
    marked = news.digest_mark_read(day) if d["status"] == "done" else 0
    return templates.TemplateResponse(request, "digest.html", _ctx(request, d=d, marked=marked))


# ---------------------------------------------------------------- карточка новости

@router.get("/{item_id}", response_class=HTMLResponse)
def item_page(request: Request, item_id: int):
    it = news.item(item_id)
    if not it:
        raise HTTPException(404)
    if not it["read_at"]:
        news.set_read(item_id, True)
        it = news.item(item_id)
    return templates.TemplateResponse(request, "news_item.html", _ctx(
        request, i=it, cats=news.categories()))


@router.post("/{item_id}/read", response_class=HTMLResponse)
def item_read(request: Request, item_id: int, read: int = Form(...), partial: str = Form("row")):
    news.set_read(item_id, bool(read))
    return _partial(request, item_id, partial)


@router.post("/{item_id}/fav", response_class=HTMLResponse)
def item_fav(request: Request, item_id: int, fav: int = Form(...), partial: str = Form("row")):
    news.set_fav(item_id, bool(fav))
    return _partial(request, item_id, partial)


@router.post("/{item_id}/restore", response_class=HTMLResponse)
def item_restore(request: Request, item_id: int, partial: str = Form("row")):
    news.restore_noise(item_id)
    return _partial(request, item_id, partial)


@router.post("/{item_id}/cat")
def item_cat(item_id: int, category: str = Form("")):
    news.set_category(item_id, category)
    return _redirect(f"/news/{item_id}")


def _partial(request: Request, item_id: int, kind: str) -> HTMLResponse:
    """row — строка ленты (список), acts — кнопки карточки новости."""
    it = news.item(item_id)
    if not it:
        raise HTTPException(404)
    tpl = "_nacts.html" if kind == "acts" else "_nrow.html"
    return templates.TemplateResponse(request, tpl, {"i": it})


# ---------------------------------------------------------------- настройки новостей

@srouter.get("", response_class=HTMLResponse)
def settings_page(request: Request, tab: str = "", m: list[str] = Query(default=[])):
    """Одна вкладка за раз: ?tab=sources|categories|agent (по умолчанию — источники)."""
    if tab not in SETTINGS_TAB_IDS:
        tab = SETTINGS_TABS[0][0]
    msgs = [msg for msg in m if msg]
    cats = news.category_rows()
    counts = {"sources": len(news.sources()), "categories": len(cats), "agent": None}
    return templates.TemplateResponse(request, "settings_news.html", _sctx(
        request,
        tab=tab, msgs=msgs,
        tabs=[(key, label, counts[key]) for key, label in SETTINGS_TABS],
        sources=news.sources(), cats=cats,
        interval=settings_store.get_int("news_interval_min", news.DEFAULT_INTERVAL_MIN),
        noise_days=settings_store.get_int("news_noise_days", news.DEFAULT_NOISE_DAYS),
        keep_days=settings_store.get_int("news_keep_days", news.DEFAULT_KEEP_DAYS),
        model=settings_store.get("news_model"),
        last_refresh=news.meta_get("last_refresh")))


# Формы настроек возвращают на ту вкладку, с которой их отправили (поле tab).
# Вкладка приходит из формы и поэтому проверяется по белому списку.
_TAB_OF_ACTION = {"source": "sources", "category": "categories", "prefs": "agent"}


def _clean_tab(tab: str, fallback: str = "") -> str:
    return tab if tab in SETTINGS_TAB_IDS else (fallback if fallback in SETTINGS_TAB_IDS
                                                else SETTINGS_TABS[0][0])


def _back(*msgs: str, tab: str = "") -> Response:
    params = [(k, v) for k, v in (("tab", _clean_tab(tab)),) if v]
    params += [("m", msg) for msg in msgs if msg]
    tail = urlencode(params)
    return RedirectResponse(f"/settings/news?{tail}" if tail else "/settings/news", status_code=303)


@srouter.post("/source")
def source_add(url: str = Form(...), name: str = Form(""), category: str = Form(""),
               tab: str = Form("")):
    tab = _clean_tab(tab, _TAB_OF_ACTION["source"])
    try:
        news.source_add(url, name, category)
    except ValueError as e:
        return _back(f"не добавлено: {e}", tab=tab)
    return _back("источник добавлен", tab=tab)


@srouter.post("/source/{source_id}")
def source_save(source_id: int, name: str = Form(...), url: str = Form(...),
                category: str = Form(""), enabled: bool = Form(False), tab: str = Form("")):
    tab = _clean_tab(tab, _TAB_OF_ACTION["source"])
    try:
        news.source_save(source_id, name, url, category, enabled)
    except ValueError as e:
        return _back(f"не сохранено: {e}", tab=tab)
    return _back("источник сохранён", tab=tab)


@srouter.post("/source/{source_id}/delete")
def source_delete(source_id: int, tab: str = Form("")):
    news.source_delete(source_id)
    return _back("источник удалён", tab=_clean_tab(tab, _TAB_OF_ACTION["source"]))


@srouter.post("/category")
def category_add(name: str = Form(...), tab: str = Form("")):
    tab = _clean_tab(tab, _TAB_OF_ACTION["category"])
    try:
        news.category_add(name)
    except ValueError as e:
        return _back(f"не добавлено: {e}", tab=tab)
    return _back("категория добавлена", tab=tab)


@srouter.post("/category/{cat_id}/delete")
def category_delete(cat_id: int, tab: str = Form("")):
    tab = _clean_tab(tab, _TAB_OF_ACTION["category"])
    try:
        news.category_delete(cat_id)
    except ValueError as e:
        return _back(f"не удалено: {e}", tab=tab)
    return _back("категория удалена", tab=tab)


@srouter.post("/prefs")
def prefs_save(interval_min: int = Form(60), noise_days: int = Form(14), keep_days: int = Form(7),
               tab: str = Form("")):
    settings_store.set_value("news_interval_min", str(max(5, interval_min)))
    settings_store.set_value("news_noise_days", str(max(0, noise_days)))
    settings_store.set_value("news_keep_days", str(max(0, keep_days)))
    return _back("сохранено", tab=_clean_tab(tab, _TAB_OF_ACTION["prefs"]))
