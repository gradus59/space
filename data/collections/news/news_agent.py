"""Agent for news: category, tags and the noise verdict — one call per ~10 items.

The model is news_model from the AI settings (default mimo/mimo-v2.6-flash); thinking is
"low" — a cheap middle ground for filtering (an explicit suffix in the model id wins,
e.g. "zai/glm-5.3-flash:off"). Calls run through pi (space_llm): no tools, no session,
cwd = sandbox — and every call lands in the agent journal.

This module only talks to the model and parses the answer; it never touches the database.
news.py applies the verdicts and keeps the raw answer per item for audit.
"""
from __future__ import annotations

import settings_store
import space_llm

MODEL_KEY = "news_model"
DEFAULT_MODEL = "mimo/mimo-v2.6-flash"
THINKING = ":low"
BATCH = 10  # новостей на один вызов: дёшево для облачных, быстро для локальных

SYSTEM_TEMPLATE = """Ты раскладываешь новости в личном пространстве. На вход — пронумерованные \
новости: заголовок и краткое описание.

Для каждой новости реши:
- "category" — строго одна из списка: {cats}. Если ни одна не подходит — пустая строка.
- "tags" — 1–3 коротких тега: темы новости, нижний регистр, без символики (например: "ставки", "llm", "выборы").
- "noise" — true, если новость не несёт полезной информации: реклама и продажи, гороскопы \
и астрология, поздравления, анонсы вебинаров/курсов, слухи без источника, повтор одной и той же \
новости в других словах.

Ответь только JSON, без пояснений:
{{"items": [{{"n": 1, "category": "AI и IT", "tags": ["llm", "стартапы"], "noise": false}}]}}
"""

DIGEST_SYSTEM_TEMPLATE = """Ты составляешь дневной дайджест новостей в личном пространстве. \
На вход — пронумерованные новости одной категории: заголовок и краткое описание.

Сгруппируй события в 3–8 тем, по важности. Одна тема — одно-два предложения на русском: \
что произошло и почему это важно, без воды и рекламных оборотов. Повторы одного события \
от разных источников объединяй в одну тему. Не выдумывай фактов, которых нет в новостях.

Ответь только JSON, без пояснений:
{{"bullets": [{{"text": "ЦБ сохранил ключевую ставку и впервые за год намекнул на снижение к концу года", "items": [1, 4, 7]}}]}}
"items" — номера новостей из входа, из которых состоит тема (одна новость может входить только в одну тему)."""


def model_id() -> str:
    """Модель разбора; без явного суффикса в id — размышления :low (см. докstring модуля)."""
    model = settings_store.get(MODEL_KEY) or DEFAULT_MODEL
    if ":" not in model.split("/", 1)[-1]:
        model = f"{model}{THINKING}"
    return model


def classify(rows: list[dict], categories: list[str], model: str | None = None
             ) -> tuple[list[dict], str]:
    """rows — [{"id", "title", "summary"}]. Возвращает ([{"id","category","tags","noise"}], сырой ответ).

    Бросает RuntimeError, если модель не ответила или ответ не разбирается в JSON:
    вызов решает, что делать с очередью (news.classify_pending помечает её на повтор).
    """
    if not rows:
        return [], ""
    cats = ", ".join(categories)
    system = SYSTEM_TEMPLATE.format(cats=cats)
    lines = []
    for n, r in enumerate(rows, 1):
        summary = (r.get("summary") or "").strip()
        lines.append(f"{n}. {r.get('title') or ''}" + (f"\n{summary}" if summary else ""))
    res = space_llm.ask_json(system, "\n\n".join(lines), model=model or model_id())
    if res.error or not res.data:
        raise RuntimeError(res.error or "пустой ответ модели")
    out = []
    for x in res.data.get("items") or []:
        if not isinstance(x, dict):
            continue
        try:
            n = int(x.get("n"))
        except (TypeError, ValueError):
            continue
        if not 1 <= n <= len(rows):
            continue
        tags = x.get("tags") or []
        out.append({"id": rows[n - 1]["id"], "category": str(x.get("category") or "").strip(),
                    "tags": tags, "noise": bool(x.get("noise"))})
    return out, res.text


def digest(rows: list[dict], category: str, model: str | None = None
           ) -> tuple[list[dict], str]:
    """Дайджест одной категории за день: rows — [{"id", "title", "lead"}]. Возвращает
    ([{"text", "items": [item_id, ...]}], сырой ответ). Номера из ответа модели
    переводятся в id новостей; вне диапазона — отбрасываются. Бросает RuntimeError,
    если модель не ответила или тем не осталось (вызов решает, что с секцией)."""
    if not rows:
        return [], ""
    lines = [f"Категория: {category}", ""]
    for n, r in enumerate(rows, 1):
        lead = (r.get("lead") or "").strip()
        lines.append(f"{n}. {r.get('title') or ''}" + (f"\n{lead}" if lead else ""))
    res = space_llm.ask_json(DIGEST_SYSTEM_TEMPLATE, "\n".join(lines), model=model or model_id())
    if res.error or not res.data:
        raise RuntimeError(res.error or "пустой ответ модели")
    out = []
    for x in res.data.get("bullets") or []:
        if not isinstance(x, dict):
            continue
        text = str(x.get("text") or "").strip()
        ids: list[int] = []
        for n in x.get("items") or []:
            try:
                n = int(n)
            except (TypeError, ValueError):
                continue
            if 1 <= n <= len(rows) and rows[n - 1]["id"] not in ids:
                ids.append(rows[n - 1]["id"])
        if text:
            out.append({"text": text, "ids": ids})
    if not out:
        raise RuntimeError("модель не вернула тем")
    return out, res.text
