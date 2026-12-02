"""Stale files dashboard: what lies large and old on the space Disk (space-data/disk).

A lightweight walk (os.walk, symlinks not followed) — not the deferred system-wide
disk analyzer: it only looks at the files the user keeps in the space.
"""
from __future__ import annotations

import os
import time
from pathlib import Path

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse

import dash_web
import disk
import space_web

templates = space_web.templates(Path(__file__).resolve().parent / "templates")
templates.env.loader.searchpath.insert(  # _sidebar.html lives with the other dashboards
    0, str(Path(dash_web.__file__).resolve().parent / "templates"))
router = APIRouter(prefix="/dash/stale")
dash_web.DASHBOARDS.append({"id": "stale", "name": "Старьё на диске"})

OLD_DAYS = 180      # "старое" = не менялось полгода
BIG_BYTES = 1_000_000  # "крупное" = от 1 МБ


def _hsize(n: float) -> str:
    n = float(n or 0)
    for unit in ("Б", "КБ", "МБ", "ГБ", "ТБ"):
        if n < 1000 or unit == "ТБ":
            return f"{n:.0f} {unit}" if unit == "Б" else f"{n:.1f} {unit}"
        n /= 1000
    return f"{n:.1f} ТБ"


def _ago(age_days: float) -> str:
    if age_days >= 365:
        y = age_days / 365
        pl = "год" if y < 2 else ("года" if y < 5 else "лет")
        return f"{y:.1f} {pl}"
    if age_days >= 30:
        m = age_days / 30
        return f"{m:.0f} мес."
    d = int(age_days)
    if d == 0:
        return "сегодня"
    if d % 10 == 1 and d % 100 != 11:
        return f"{d} день"
    if 2 <= d % 10 <= 4 and not 12 <= d % 100 <= 14:
        return f"{d} дня"
    return f"{d} дней"


templates.env.filters["hsize"] = _hsize
templates.env.filters["ago"] = _ago


def scan() -> dict:
    root = disk.ROOT
    now = time.time()
    files = []
    for dirpath, _dirnames, filenames in os.walk(root):  # symlinks/junctions not followed
        for name in filenames:
            try:
                st = os.stat(Path(dirpath) / name)
            except OSError:
                continue
            files.append({
                "rel": os.path.relpath(Path(dirpath) / name, root).replace("\\", "/"),
                "size": st.st_size,
                "age": max(0.0, (now - st.st_mtime) / 86400),
                "mtime": time.strftime("%d.%m.%Y", time.localtime(st.st_mtime)),
            })

    folders: dict[str, dict] = {}
    for f in files:
        top = f["rel"].split("/")[0]
        d = folders.setdefault(top, {"name": top, "size": 0, "files": 0, "oldest": 0.0})
        d["size"] += f["size"]
        d["files"] += 1
        d["oldest"] = max(d["oldest"], f["age"])

    big_old = [f for f in files if f["size"] >= BIG_BYTES and f["age"] >= OLD_DAYS]
    big_old.sort(key=lambda f: -f["size"])
    return {
        "count": len(files),
        "total": sum(f["size"] for f in files),
        "folders": sorted(folders.values(), key=lambda d: -d["size"]),
        "biggest": sorted(files, key=lambda f: -f["size"])[:15],
        "stalest": sorted(files, key=lambda f: -f["age"])[:15],
        "big_old": big_old[:15],
    }


@router.get("", response_class=HTMLResponse)
def stale(request: Request):
    return templates.TemplateResponse(
        request, "stale.html",
        {"request": request, "section": "dash", "dashboards": dash_web.DASHBOARDS,
         "dash_id": "stale", "d": scan(), "old_days": OLD_DAYS})
