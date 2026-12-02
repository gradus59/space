"""Тесты фильмов: схема v4, рекомендации «под себя» (счёт, триггер, скрытие), страницы, настройки.

Запуск: data/core/server/.venv/Scripts/python.exe data/collections/films/test_films.py
Данные — во временную папку; сеть и API-ключ не нужны: рекомендации считаются локально.
"""
import json
import os
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
for sub in ("core/server", "core/llm", "core/ai"):
    sys.path.insert(0, str(HERE.parents[1] / sub))
os.environ["SPACE_DATA"] = tempfile.mkdtemp(prefix="space-films-test-")

import app as space_app  # noqa: E402  (sys.path для space_web и пр.; films.init_db() внутри)
from fastapi.testclient import TestClient  # noqa: E402

import films  # noqa: E402
import recommend  # noqa: E402
import settings_store  # noqa: E402

CHECKS = []


def check(name, cond):
    CHECKS.append((name, bool(cond)))
    print(("  ok  " if cond else "FAIL  ") + name)


# ---------------------------------------------------------------- данные
T0 = "2026-11-20T10:00:00"
with films.db() as con:
    con.executemany(
        "INSERT INTO films(kp_id, name, year, type, rating_kp, detail_level, fetched_at)"
        " VALUES (?,?,?,?,?, 'full', ?)",
        [(101, "Семь", 1995, "movie", 8.1, T0),
         (102, "Бегущий по лезвию 2049", 2017, "movie", 7.9, T0),
         (201, "Зодиак", 2007, "movie", 7.7, T0),
         (204, "Робот", 2015, "movie", 8.0, T0)])
    # мой список: 101 оценён и просмотрен (источник «похожих» и «сиквелов»), 102 — нет
    con.execute("INSERT INTO my_films(kp_id, watched, rating, added_at) VALUES (101, 1, 9, ?)", (T0,))
    con.execute("INSERT INTO my_films(kp_id, watched, rating, added_at) VALUES (102, 0, NULL, ?)", (T0,))
    con.executemany("INSERT INTO film_genres VALUES (?, ?)",
                    [(101, "триллер"), (101, "драма"), (102, "фантастика"), (201, "триллер")])
    con.executemany("INSERT INTO film_links VALUES (?,?,?,?,?,?,?,?,?,?)", [
        (101, 201, "similar", "Зодиак", None, None, 2007, "movie", "https://p/201", 7.7),
        (101, 202, "sequel", "Семь 2", None, None, 2003, "movie", None, 6.0),
        (101, 203, "similar", "Скучный", None, None, 2001, "movie", None, 5.0),
        (102, 204, "similar", "Робот", None, None, 2015, "movie", None, 8.0),
    ])

# ---------------------------------------------------------------- сборка и счёт
with films.db() as con:
    tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
check("схема v4: таблицы рекомендаций на месте", {"recommendations", "rec_feedback"} <= tables)

recommend.build()
stored = json.loads(recommend.current()["items"])
ids = [c["kp_id"] for c in stored]
check("сборка: порядок 201 (похожий+жанр), 202 (сиквел), 203", ids == [201, 202, 203])
check("сборка: связь с неоценённым фильмом не считается", 204 not in ids)
check("сборка: «почему» с источником", stored[0]["why"] == "похоже на «Семь»"
      and stored[1]["why"] == "сиквел «Семь»")
check("сборка: счёт = похожий(9-6) + жанр 0.6 + КП 0.3*(7.7-7)",
      abs(stored[0]["score"] - 3.81) < 0.01 and abs(stored[1]["score"] - 3.0) < 0.01)

# ---------------------------------------------------------------- триггер и прогресс
with films.db() as con:  # отметку сборки в прошлое — считаем детерминированно
    con.execute("UPDATE recommendations SET built_at = '2026-11-20T10:00:01'")
check("триггер: после сборки не сработал", not recommend.due())
check("прогресс: 2/2 до пересчёта", recommend.needed() == {"added": 2, "watched": 2})
with films.db() as con:
    con.execute("INSERT INTO my_films(kp_id, watched, added_at) VALUES (204, 0, '2026-11-21T10:00:00')")
check("триггер: +1 добавления — ещё нет", not recommend.due())
with films.db() as con:
    con.execute("UPDATE my_films SET watched_at = '2026-11-21T11:00:00' WHERE kp_id = 102")
check("триггер: +1 просмотра — ещё нет (порог 2/2)", not recommend.due())
with films.db() as con:
    con.execute("INSERT INTO my_films(kp_id, watched, added_at) VALUES (205, 0, '2026-11-21T12:00:00')")
check("триггер: +2 добавлений — сработал", recommend.due())
check("прогресс: добавлений до пересчёта не осталось", recommend.needed()["added"] == 0)

block = recommend.items()  # пересчитает сам, на месте
check("items(): пересчитал по триггеру", not recommend.due() and block
      and [c["kp_id"] for c in block["cards"]] == [201, 202, 203])
check("items(): карточки с «почему» и постером из связи",
      block["cards"][0]["poster"] == "https://p/201" and block["cards"][0]["why"])
check("items(): прогресс после пересчёта снова 2/2",
      (block["need_added"], block["need_watched"]) == (2, 2))

# ---------------------------------------------------------------- «не интересно»
recommend.hide(203)
with films.db() as con:
    row = con.execute("SELECT hidden FROM rec_feedback WHERE kp_id = 203").fetchone()
check("скрытие: сигнал записан в rec_feedback", row and row[0] == 1)
check("скрытие: карточка ушла из показа без пересчёта",
      203 not in [c["kp_id"] for c in recommend.items()["cards"]]
      and not recommend.due())

# ---------------------------------------------------------------- страницы
c = TestClient(space_app.app)
r = c.get("/films")
check("страница фильмов: блок рекомендаций", r.status_code == 200
      and "Рекомендации" in r.text and "Зодиак" in r.text and "Семь 2" in r.text)
check("страница фильмов: строка прогресса", "Пересчёт после" in r.text)
r = c.post("/films/rec/add", data={"kp_id": "201"})
with films.db() as con:
    row = con.execute("SELECT source_text, watched FROM my_films WHERE kp_id = 201").fetchone()
check("«+ В список»: добавила без поиска", r.status_code == 200 and row
      and row[0] == "из рекомендаций" and "в списке" in r.text)
r = c.get("/films")
check("после добавления: карточка помечена", "✓" in r.text and "rc-201" not in r.text)
r = c.post("/films/rec/hide", data={"kp_id": "202"})
check("«не интересно»: ответ-сниппет", r.status_code == 200 and "скрыто" in r.text)
r = c.get("/films")
check("«не интересно»: со страницы ушла", "Семь 2" not in r.text)

# ---------------------------------------------------------------- карточка фильма из связей
r = c.get("/films/203")  # известен только как «похожий» (film_links), в каталоге его нет
check("карточка: фильм из связей открывается (строка уровня link)",
      r.status_code == 200 and "Скучный" in r.text and "+ В коллекцию" in r.text)
with films.db() as con:
    lvl = con.execute("SELECT detail_level FROM films WHERE kp_id = 203").fetchone()
check("карточка: сидирован в каталог уровнем link", lvl and lvl[0] == "link")
r = c.get("/films/999999")
check("карточка: неизвестный фильм — 404", r.status_code == 404)

r = c.get("/films/101")
check("карточка: похожие/сиквелы — ссылки на карточки + быстрая кнопка",
      'href="/films/201"' in r.text and 'href="/films/202"' in r.text
      and 'badge plus" title="Добавить' in r.text)
r = c.post("/films/202/add", follow_redirects=False)
check("плюс у мини-карточки: добавляет и ведёт на карточку",
      r.status_code == 204 and r.headers.get("X-Redirect") == "/films/202?added=1")

# ---------------------------------------------------------------- настройки
r = c.get("/settings/films")
check("вкладка «Настройки → Фильмы»", r.status_code == 200
      and "пересчёт после добавлений" in r.text)
r = c.post("/settings/films/prefs", data={"trigger_added": "3", "trigger_watched": "5"},
           follow_redirects=False)
check("настройки: пороги сохраняются", r.status_code == 303
      and settings_store.get_int("rec_trigger_added", 0) == 3
      and settings_store.get_int("rec_trigger_watched", 0) == 5)
c.post("/settings/films/prefs", data={"trigger_added": "0", "trigger_watched": "-1"})
check("настройки: порог не ниже 1", settings_store.get_int("rec_trigger_added", 0) == 1
      and settings_store.get_int("rec_trigger_watched", 0) == 1)
check("настройки: триггер читает новый порог", recommend.trigger() == (1, 1))

# ---------------------------------------------------------------- итог
failed = [name for name, ok in CHECKS if not ok]
print(f"\n{len(CHECKS) - len(failed)}/{len(CHECKS)} ok")
if failed:
    print("FAILURES:")
    for name in failed:
        print("  -", name)
sys.exit(1 if failed else 0)
