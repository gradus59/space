"""Unified search page: one box across films, recipes, news and disk notes."""
from __future__ import annotations

from pathlib import Path

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse

import search
import space_web

HERE = Path(__file__).resolve().parent
templates = space_web.templates(HERE / "templates")
router = APIRouter(prefix="/search")

LABELS = {"films": "Фильмы", "recipes": "Рецепты", "news": "Новости", "disk": "Диск"}


@router.get("", response_class=HTMLResponse)
def page(request: Request, q: str = ""):
    return templates.TemplateResponse(request, "search.html", {
        "request": request, "section": "search", "q": q, "labels": LABELS,
        "result": search.search(q),
    })
