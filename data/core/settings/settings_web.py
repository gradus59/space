"""Настройки пространства: раздел с левым баром (вкладки по темам).

Вкладка AI — модель, которой пространство отвечает на задачи: агент для фильмов
(уточнение названия) и агент для рецептов (парсер текста, подсказка цифр).
Вызов идёт через pi (space_llm) без инструментов и сессий и попадает в журнал агентов.
Настройки перенесены из раздела AI (2026-11-11): AI — консоль, Настройки — отдельно.
Вкладка AI разбита на внутренние вкладки (?tab=agents|presets): выбор моделей под задачи
отделён от пар «думатель + делатель» — на одной странице это было шумно.
Вкладка «Доступ» (2026-12-01): адрес ПК для телефона и смена пароля входа (space-data/.env).
"""
from __future__ import annotations

import time
from pathlib import Path
from urllib.parse import urlencode

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse

import settings_store
import space_auth
import space_llm
import space_net
import space_web

HERE = Path(__file__).resolve().parent
templates = space_web.templates(HERE / "templates")
router = APIRouter(prefix="/settings")

SETTINGS_ITEMS = [{"id": "ai", "name": "AI"}, {"id": "films", "name": "Фильмы"},
                  {"id": "news", "name": "Новости"}, {"id": "access", "name": "Доступ"}]

# Внутренние вкладки страницы AI (URL: /settings/ai?tab=).
AI_TABS = [("agents", "Агенты"), ("presets", "Пресеты")]
AI_TAB_IDS = dict(AI_TABS)

# Кому из агентов выбирается модель в настройках.
AGENTS = [
    {"key": "films_model", "name": "Агент для фильмов",
     "hint": "уточняет название фильма перед поиском в ПоискКино"},
    {"key": "recipes_model", "name": "Агент для рецептов",
     "hint": "разбирает вставленный текст рецепта и подсказывает калорийность продукта"},
    {"key": "news_model", "name": "Агент для новостей",
     "hint": "раскладывает новости по категориям и тегам, отбраковывает шум (без суффикса в id — размышления :low)"},
]

def _ctx(request: Request, **kw) -> dict:
    return {"request": request, "section": "settings", "items": SETTINGS_ITEMS, **kw}


@router.get("", response_class=HTMLResponse)
def root():
    return RedirectResponse("/settings/ai", status_code=303)


@router.get("/ai", response_class=HTMLResponse)
def ai_page(request: Request, tab: str = "", router_error: str = "", router_saved: str = "",
            router_deleted: str = ""):
    """Одна вкладка за раз: агенты под задачи или пресеты думателя и делателя."""
    if tab not in AI_TAB_IDS:
        tab = AI_TABS[0][0]
    all_models = settings_store.model_presets()
    agents = []
    for a in AGENTS:
        model = settings_store.get(a["key"])
        if model not in all_models:
            all_models.append(model)
        agents.append({**a, "model": model})
    grouped: dict[str, list[str]] = {}
    for m in all_models:
        grouped.setdefault(m.split("/", 1)[0], []).append(m)
    return templates.TemplateResponse(
        request, "ai.html",
        _ctx(request, item_id="ai", tab=tab, tabs=AI_TABS, agents=agents, grouped=grouped,
             all=all_models,
             router_levels=settings_store.router_model_levels(),
             router_presets=settings_store.load().get("router_presets", []),
             router_error=router_error, router_saved=router_saved, router_deleted=router_deleted))


def _presets_url(**params: str) -> str:
    """Настройки пресетов живут на вкладке presets — туда и возвращаемся."""
    tail = urlencode({"tab": "presets", **{k: v for k, v in params.items() if v}})
    return f"/settings/ai?{tail}"


@router.post("/ai/router")
def router_save(request: Request, preset_id: str = Form(...), name: str = Form(...),
                thinker_model: str = Form(...), thinker_level: str = Form(...),
                doer_model: str = Form(...), doer_level: str = Form(...)):
    try:
        settings_store.add_router_preset(preset_id, name, thinker_model, thinker_level,
                                         doer_model, doer_level)
    except ValueError as exc:
        return RedirectResponse(_presets_url(router_error=str(exc)), status_code=303)
    return RedirectResponse(_presets_url(router_saved="1"), status_code=303)


@router.post("/ai/router/delete")
def router_delete(preset_id: str = Form(...)):
    try:
        settings_store.delete_router_preset(preset_id)
    except ValueError as exc:
        return RedirectResponse(_presets_url(router_error=str(exc)), status_code=303)
    return RedirectResponse(_presets_url(router_deleted="1"), status_code=303)


def _agent_label(key: str) -> str:
    return next((a["name"] for a in AGENTS if a["key"] == key), key)


@router.post("/ai/save", response_class=HTMLResponse)
def ai_save(request: Request, key: str = Form("films_model"), model: str = Form(...)):
    try:
        value = settings_store.save_value(key, model)
    except ValueError as e:
        return HTMLResponse(f'<p class="note"><span class="failc">{e} — не сохранено.</span></p>')
    return templates.TemplateResponse(request, "_result.html",
                                      _ctx(request, ok=f"Сохранено: {_agent_label(key).lower()} → {value}"))


@router.post("/ai/test", response_class=HTMLResponse)
def ai_test(request: Request, key: str = Form("films_model"), model: str = Form(...)):
    value = model.strip() or settings_store.get(key)
    started = time.monotonic()
    try:
        answer, _ = space_llm.ask("Тест пространства.", "Ответь одним словом: ок", model=value)
        ms = int((time.monotonic() - started) * 1000)
        return templates.TemplateResponse(request, "_result.html",
                                          _ctx(request, ok=f"{value} ответил «{answer[:60]}» за {ms / 1000:.1f} с"))
    except Exception as e:
        return templates.TemplateResponse(request, "_result.html",
                                          _ctx(request, err=f"{value}: {str(e)[:200]}"))


# ---------------------------------------------------------------- доступ с телефона

def _access_url(**params: str) -> str:
    query = urlencode({k: v for k, v in params.items() if v})
    return "/settings/access" + ("?" + query if query else "")


@router.get("/access", response_class=HTMLResponse)
def access_page(request: Request, saved: str = "", error: str = ""):
    """Адрес этого ПК для телефона + пароль входа (задать / сменить)."""
    return templates.TemplateResponse(
        request, "access.html",
        _ctx(request, item_id="access", saved=saved, error=error,
             auth_enabled=space_auth.enabled(), lan_listening=space_net.lan_listening()))


@router.post("/access/passwd")
def access_passwd(old: str = Form(""), new1: str = Form(...), new2: str = Form(...)):
    try:
        changed = space_auth.change_password(old, new1, new2)
    except space_auth.PasswordError as e:
        return RedirectResponse(_access_url(error=str(e)), status_code=303)
    resp = RedirectResponse(_access_url(saved="changed" if changed else "set"), status_code=303)
    # этот ПК остаётся вошедшим (свежая кука в ответе); телефон и другие устройства — вход заново
    return space_auth.issue_cookie(resp)
