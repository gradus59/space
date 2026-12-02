"""Dashboards pages: left bar with the dashboard list, first one is the agent journal."""
from __future__ import annotations

from pathlib import Path
from urllib.parse import urlencode

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse

import dash
import space_web

HERE = Path(__file__).resolve().parent
templates = space_web.templates(HERE / "templates")
router = APIRouter(prefix="/dash")

DASHBOARDS = [{"id": "agentlog", "name": "Журнал агентов"},
             {"id": "files", "name": "Активность файлов"},
             {"id": "errors", "name": "Ошибки инструментов"}]


def _ctx(request: Request, **kw) -> dict:
    return {"request": request, "section": "dash", "dashboards": DASHBOARDS, **kw}


@router.get("", response_class=HTMLResponse)
def root():
    return RedirectResponse("/dash/agentlog")


@router.get("/agentlog", response_class=HTMLResponse)
def agentlog(request: Request):
    s = dash.summary()
    return templates.TemplateResponse(request, "agentlog.html",
                                      _ctx(request, dash_id="agentlog", s=s))


def _hours(value, allowed: dict, default: int) -> int:
    """`h` comes from links; empty or garbage means the default, never a 422."""
    try:
        hours = int(value)
    except (TypeError, ValueError):
        return default
    return hours if hours in allowed else default


@router.get("/agentlog/drill", response_class=HTMLResponse)
def drill(request: Request, model: str = "", agent: str = "", preset: str = "", h: str = "12"):
    hours = _hours(h, dict(dash.WINDOWS), 12)
    d = dash.drill(model=model, agent=agent, preset=preset, hours=hours)
    qs = urlencode({k: v for k, v in (("model", model), ("agent", agent), ("preset", preset)) if v})
    title = " · ".join(x for x in (dash.model_label(model) if model else "",
                                   f"агент {agent}" if agent else "",
                                   f"пресет {preset}" if preset else "") if x)
    return templates.TemplateResponse(request, "drilldown.html", _ctx(
        request, dash_id="agentlog", d=d, hours=hours, windows=dash.WINDOWS,
        model=model, agent=agent, preset=preset, qs=qs, title=title or "Журнал"))


@router.get("/files", response_class=HTMLResponse)
def files(request: Request, h: str = "168"):
    hours = _hours(h, dict(dash.LONG_PERIODS), 168)
    d = dash.file_activity(hours)
    return templates.TemplateResponse(request, "files.html",
                                      _ctx(request, dash_id="files", d=d, hours=hours,
                                           periods=dash.LONG_PERIODS))


@router.get("/errors", response_class=HTMLResponse)
def errors(request: Request, h: str = "720"):
    hours = _hours(h, dict(dash.LONG_PERIODS), 720)
    d = dash.tool_errors(hours)
    return templates.TemplateResponse(request, "errors.html",
                                      _ctx(request, dash_id="errors", d=d, hours=hours,
                                           periods=dash.LONG_PERIODS, model_label=dash.model_label))


@router.get("/agentlog/event/{event_id}", response_class=HTMLResponse)
def event(request: Request, event_id: int):
    e = dash.event(event_id)
    if not e:
        raise HTTPException(404)
    return templates.TemplateResponse(request, "_event_detail.html", _ctx(request, e=e))
