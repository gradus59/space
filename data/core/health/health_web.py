"""Health dashboard: read-only diagnostics across the space (databases, sizes, safe, disk)."""
from __future__ import annotations

from pathlib import Path

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse

import dash_web
import health
import space_web

HERE = Path(__file__).resolve().parent
templates = space_web.templates(HERE / "templates")
templates.env.loader.searchpath.insert(  # _sidebar.html lives with the other dashboards
    0, str(Path(dash_web.__file__).resolve().parent / "templates"))


def _hsize(n: float) -> str:
    n = float(n or 0)
    for unit in ("Б", "КБ", "МБ", "ГБ", "ТБ"):
        if n < 1000 or unit == "ТБ":
            return f"{n:.0f} {unit}" if unit == "Б" else f"{n:.1f} {unit}"
        n /= 1000
    return f"{n:.1f} ТБ"


def _ago(days: float | None) -> str:
    if days is None:
        return "—"
    days = max(0.0, float(days))
    if days < 1:
        return "сегодня"
    if days < 30:
        d = int(days)
        if d % 10 == 1 and d % 100 != 11:
            return f"{d} день назад"
        if 2 <= d % 10 <= 4 and not 12 <= d % 100 <= 14:
            return f"{d} дня назад"
        return f"{d} дней назад"
    m = days / 30
    return f"{m:.0f} мес. назад" if m < 24 else f"{days / 365:.1f} лет назад"


templates.env.filters["hsize"] = _hsize
templates.env.filters["ago"] = _ago

router = APIRouter(prefix="/dash/health")
dash_web.DASHBOARDS.append({"id": "health", "name": "Здоровье"})


@router.get("", response_class=HTMLResponse)
def page(request: Request):
    return templates.TemplateResponse(
        request, "health.html",
        {"request": request, "section": "dash", "dashboards": dash_web.DASHBOARDS,
         "dash_id": "health", "d": health.scan()})
