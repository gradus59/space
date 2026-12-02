"""AI section: browser console for the pi agent (left bar).

Settings (model choice for space tasks) moved to the «Настройки» section (2026-11-11):
they live at /settings/ai. Old address /ai/settings redirects there.
"""
from __future__ import annotations

from fastapi import APIRouter
from fastapi.responses import HTMLResponse, RedirectResponse

import console as pi_console

router = APIRouter(prefix="/ai")


@router.get("", response_class=HTMLResponse)
def root():
    return RedirectResponse("/ai/console", status_code=303)


@router.get("/settings")  # старый адрес настроек модели — теперь в разделе «Настройки»
def settings_old():
    return RedirectResponse("/settings/ai", status_code=303)


router.include_router(pi_console.router)
