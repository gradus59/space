"""Tokens & buckets dashboard: model totals per period, dynamics, quotas, capacity."""
from __future__ import annotations

import asyncio
import time
from datetime import datetime
from pathlib import Path

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse

import dash_web
import space_web
import tokens as t

templates = space_web.templates(Path(dash_web.__file__).resolve().parent / "templates")
router = APIRouter(prefix="/dash/tokens")
dash_web.DASHBOARDS.append({"id": "tokens", "name": "Токены и бакеты"})

WINDOW_LABELS = {"five_hour": "5 часов", "seven_day": "7 дней",
                 "seven_day_opus": "7 дней (opus)", "seven_day_sonnet": "7 дней (sonnet)"}


def _ctx(request: Request, **kw) -> dict:
    return {"request": request, "section": "dash", "dashboards": dash_web.DASHBOARDS, **kw}


def _reset_str(reset_at: float | None) -> str:
    if not reset_at:
        return ""
    left = reset_at - time.time()
    if left <= 0:
        return "сброс вот-вот"
    if left < 86400:
        h, m = int(left // 3600), int(left % 3600 // 60)
        return f"сброс через {h}ч {m:02d}м"
    return "сброс " + datetime.fromtimestamp(reset_at).strftime("%d.%m %H:%M")


def _short(v) -> str:
    try:
        v = float(v or 0)
    except (TypeError, ValueError):
        return ""
    if v >= 1e9:
        return f"{v / 1e9:.1f}B"
    if v >= 1e6:
        return f"{v / 1e6:.1f}M"
    if v >= 1e3:
        return f"{v / 1e3:.0f}K"
    return f"{v:.0f}"


def _ago(ts: float | None) -> str:
    if not ts:
        return ""
    left = time.time() - ts
    if left < 90:
        return "только что"
    if left < 7200:
        return f"{int(left // 60)} мин назад"
    return datetime.fromtimestamp(ts).strftime("%d.%m %H:%M")


@router.get("", response_class=HTMLResponse)
async def page(request: Request, h: str = "168", preset: str = ""):
    hours = int(h) if h.strip().isdigit() else 168
    hours = hours if hours in dict(t.PERIODS) else 168
    await asyncio.to_thread(t.refresh_if_stale, 120)
    c = t.conn()
    try:
        data = dict(
            grand=t.period_grand_totals(c, preset),
            models=t.model_totals(c, hours, preset),
            dynamics=t.dynamics(c, hours, preset),
            quotas=t.quota_latest(c),
            capacity=t.capacity(c)[0],
            presets=t.list_presets(c),
        )
    finally:
        c.close()
    total_tokens = sum(m["tokens"] or 0 for m in data["models"])
    no_quota_models = sorted({f"{m['agent']}/{m['model']}" for m in data["models"]
                              if m["agent"] != "claude"})
    for q in data["quotas"]:
        q["window_label"] = WINDOW_LABELS.get(q["window"], q["window"])
        q["reset_str"] = "" if (q["stale"] and (q["reset_at"] or 0) <= time.time()) else _reset_str(q["reset_at"])
        q["ago"] = _ago(q["ts"])
    max_bar = max((b["tokens"] for b in data["dynamics"]), default=0) or 1
    for b in data["dynamics"]:
        b["height"] = max(2, round(b["tokens"] / max_bar * 100))
        b["top_str"] = ", ".join(f"{m} ({_short(v)})" for m, v in b["top"]) or "—"
    for e in data["capacity"]:
        e["window_label"] = WINDOW_LABELS.get(e["window"], e["window"])
        e["reset_str"] = _reset_str(e["reset_at"])
    return templates.TemplateResponse(request, "tokens.html", _ctx(
        request, dash_id="tokens", hours=hours, periods=t.PERIODS, d=data, preset=preset,
        total_tokens=total_tokens, no_quota_models=no_quota_models))
