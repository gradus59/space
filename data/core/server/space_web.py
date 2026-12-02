"""Shared web pieces for sections: templates with the common layout (base.html) and filters."""
from __future__ import annotations

from pathlib import Path
from urllib.parse import quote

from fastapi.templating import Jinja2Templates

import space_net

CORE_TEMPLATES = Path(__file__).resolve().parent / "templates"
STATIC = Path(__file__).resolve().parent / "static"


def static_v(name: str) -> str:
    """Версия статики для ?v= — mtime файла: правка -> новый URL -> браузер забирает новую копию
    даже с «свежим» кешем (инцидент «залипшая кнопка» 2026-12-01: в браузере жил старый space.js)."""
    try:
        return str(int((STATIC / name).stat().st_mtime))
    except OSError:
        return "0"


def template_cache_key() -> str:
    """Версия для ?v= у css/js в общих шаблонах — максимум mtime всех .html в шаблонах + самих файлов.
    Почему не mtime самих файлов: шаблоны подхватываются на лету, а Python-код — только после
    перезапуска. Если менять только mtime статики, старый процесс (ленивый импорт space_web мог быть
    со старой версией) отдаёт шаблоны с новой ссылкой ?v= — и кеш перестаёт их спасать. Ключ по
    шаблонам меняется именно тогда, когда уже отдаваемый шаблон другой (инцидент 2026-12-01:
    500 на всех страницах — `static_v is undefined` в живом процессе)."""
    latest = 0.0
    for f in [*STATIC.glob("space.*"), *CORE_TEMPLATES.rglob("*.html")]:
        try:
            latest = max(latest, f.stat().st_mtime)
        except OSError:
            pass
    return str(int(latest))


def _plural(n: int, one: str, few: str, many: str) -> str:
    n = abs(int(n or 0))
    if n % 10 == 1 and n % 100 != 11:
        return one
    if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14:
        return few
    return many


def _num(value) -> str:
    try:
        return f"{int(value):,}".replace(",", " ")
    except (TypeError, ValueError):
        return ""


def _rating(value) -> str:
    try:
        return f"{float(value):.1f}"
    except (TypeError, ValueError):
        return ""


def _short(value) -> str:
    """Compact token counts: 1.2M / 350K / 42."""
    try:
        v = float(value or 0)
    except (TypeError, ValueError):
        return ""
    if v >= 1e9:
        return f"{v / 1e9:.1f}B"
    if v >= 1e6:
        return f"{v / 1e6:.1f}M"
    if v >= 1e3:
        return f"{v / 1e3:.0f}K"
    return f"{v:.0f}"


def templates(*dirs: Path) -> Jinja2Templates:
    """Шаблоны раздела + общие (core/server/templates); extra dirs — например, шаблоны
    настроек для страницы «Новости» модуля news."""
    t = Jinja2Templates(directory=[*[str(d) for d in dirs], str(CORE_TEMPLATES)])
    t.env.filters.update(plural=_plural, num=_num, rating=_rating, short=_short,
                         urlpath=lambda s: quote(str(s), safe="/"))
    t.env.globals["lan_url"] = space_net.lan_url     # адрес для телефона в меню ⏻ (base.html)
    t.env.globals["static_v"] = static_v             # ?v=<mtime> у space.css / space.js
    t.env.globals["template_cache_key"] = template_cache_key  # ?v= в base.html: меняется при правке шаблона
    return t
