"""Space: создать или обновить базы данных пространства. Идемпотентно, ничего не удаляет.

Запуск:
    data\\core\\server\\setup-db.cmd                                  (двойной клик)
    uv run --project data\\core\\server python data\\core\\server\\setup_db.py

Что делает - то же, что сервер при первом старте, только явно и с отчётом:
  1. Каталоги в SPACE_DATA: films/posters, news, recipes/photos, disk, sealed, tokens,
     logs, ai-sandbox.
  2. Каждую базу инициализирует её собственная служба (schema.sql, миграции, сид):
       films.init_db(), news.init_db(), recipes.init_db()   - справочник продуктов из
       products_seed.json заливается при первом запуске;
       collect.connect()   - журнал агентов (data/core/agentlog/store/);
       tokens.conn()       - токены и бакеты.
     Существующие базы не пересоздаются: применяется только то, что отстаёт по
     PRAGMA user_version. Данные не трогаются.
  3. Отчёт: путь, версия схемы, число таблиц, quick_check, размер.

Ключи, пароль и сеть не нужны. Переменные SPACE_DATA / AGENTLOG_DB / SPACE_TOKENS_DB
действуют как обычно (docs/space.md).
"""
from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
DATA_ROOT = HERE.parents[1]  # <repo>/data
for sub in ("core/server", "core/llm", "core/dashboards", "core/tokens", "core/ai", "core/tools",
            "core/settings", "core/agentlog", "core/health", "core/home", "core/search", "integrations/poiskkino",
            "collections/films", "collections/disk", "collections/recipes", "collections/news"):
    sys.path.insert(0, str(DATA_ROOT / sub))  # как в app.py

import space_config as cfg  # noqa: E402

# Что должно существовать в SPACE_DATA (службы создают свои каталоги сами - здесь для отчёта)
DIRS = (("films",), ("films", "posters"), ("news",), ("recipes",), ("recipes", "photos"),
        ("disk",), ("sealed",), ("tokens",), ("logs",), ("ai-sandbox",))


def human(n: int) -> str:
    for unit in ("Б", "КБ", "МБ", "ГБ"):
        if n < 1024 or unit == "ГБ":
            return f"{n:.0f} {unit}" if unit == "Б" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} ГБ"


def inspect_db(path: Path) -> str:
    """Версия схемы, число таблиц, quick_check, размер - только чтение."""
    if not path.exists():
        return "нет файла"
    con = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True, timeout=10)
    try:
        version = con.execute("PRAGMA user_version").fetchone()[0]
        tables = con.execute("SELECT count(*) FROM sqlite_master WHERE type = 'table'").fetchone()[0]
        check = con.execute("PRAGMA quick_check").fetchone()[0]
    finally:
        con.close()
    return f"{'схема v' + str(version) if version else 'без версии'}, таблиц {tables}, quick_check {check}, {human(path.stat().st_size)}"


def main() -> int:
    # Консоль Windows печатает Unicode сама; в файл/pipe Python пишет в ANSI-кодировке - принудительно UTF-8
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding=None if sys.stdout.isatty() else "utf-8", errors="replace")
    print(f"SPACE_DATA = {cfg.SPACE_DATA}")

    created: list[str] = []
    for parts in DIRS:
        p = cfg.SPACE_DATA.joinpath(*parts)
        if not p.exists():
            p.mkdir(parents=True)
            created.append("/".join(parts))
    print(f"Каталоги: {len(DIRS)} всего, создано {len(created)}"
          + (f" ({', '.join(created)})" if created else ""))

    import collect  # noqa: E402
    import films  # noqa: E402
    import news  # noqa: E402
    import recipes  # noqa: E402
    import tokens  # noqa: E402

    steps = (
        ("films", films.DB_PATH, films.init_db),
        ("news", news.DB_PATH, news.init_db),
        ("recipes", recipes.DB_PATH, recipes.init_db),
        ("agentlog", collect.DB_PATH, lambda: collect.connect().close()),
        ("tokens", tokens.DB_PATH, lambda: tokens.conn().close()),
    )
    failed = 0
    for name, path, init in steps:
        try:
            init()
            status = "ok   "
        except Exception as e:  # noqa: BLE001 - отчёт, а не трейсбек в консоль
            status = f"FAIL {e!r}"
            failed += 1
        print(f"  {status}  {name:<9} {path}\n          {inspect_db(path)}")

    print("Готово." if not failed else f"Ошибок: {failed}.")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
