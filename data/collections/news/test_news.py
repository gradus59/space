"""Тесты новостей: разбор лент, дедуп, разбор агентом, шум, страницы.

Запуск: data/core/server/.venv/Scripts/python.exe data/collections/news/test_news.py
Данные — во временную папку; сеть и модель не нужны: загрузка и вызов LLM подменяются.
"""
import os
import sys
import tempfile
from datetime import datetime, timedelta
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
for sub in ("core/server", "core/llm", "core/ai"):
    sys.path.insert(0, str(HERE.parents[1] / sub))
os.environ["SPACE_DATA"] = tempfile.mkdtemp(prefix="space-news-test-")

from unittest import mock  # noqa: E402

import news  # noqa: E402
import news_agent  # noqa: E402
import settings_store  # noqa: E402
import app as space_app  # noqa: E402  (sys.path для space_web и пр.)
from fastapi.testclient import TestClient  # noqa: E402

CHECKS = []


def check(name, cond):
    CHECKS.append((name, bool(cond)))
    print(("  ok  " if cond else "FAIL  ") + name)


news.init_db()

RSS = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel><title>Lenta</title>
<item><title>ЦБ поднял ставку</title><link>https://a.ru/1</link><guid>a-1</guid>
<description><![CDATA[<p>Ставка выросла до <b>20%</b></p>]]></description>
<pubDate>Mon, 02 Jun 2025 10:00:00 +0300</pubDate></item>
<item><title>Прогноз на неделю</title><link>https://a.ru/2</link><guid>a-2</guid>
<description>Гороскоп, погода и астрология</description></item>
</channel></rss>""".encode("utf-8")

ATOM = """<?xml version="1.0"?>
<feed xmlns="http://www.w3.org/2005/Atom">
<entry><title>Nvidia: record revenue</title><id>urn:1</id>
<link rel="alternate" href="https://b.ru/n1"/>
<summary>AI chips demand grows</summary>
<published>2025-06-02T12:00:00Z</published></entry>
</feed>""".encode("utf-8")

# ---------------------------------------------------------------- разбор лент
entries = news.parse_feed(RSS)
check("rss: две записи", len(entries) == 2)
check("rss: заголовок и ссылка", entries[0]["title"] == "ЦБ поднял ставку"
      and entries[0]["link"] == "https://a.ru/1")
check("rss: html из описания вычищен", entries[0]["summary"] == "Ставка выросла до 20%")
check("rss: дата распознана", (entries[0]["published"] or "").startswith("2025-06-02"))
check("rss: guid на месте", entries[0]["guid"] == "a-1")

atom = news.parse_feed(ATOM)
check("atom: одна запись", len(atom) == 1)
check("atom: ссылка rel=alternate", atom[0]["link"] == "https://b.ru/n1")
check("atom: id как guid", atom[0]["guid"] == "urn:1")
check("atom: дата Z распознана", (atom[0]["published"] or "").startswith("2025-06-02"))
check("битый xml -> пусто", news.parse_feed(b"<rss><item>") == [])

# ---------------------------------------------------------------- источники и загрузка
try:
    news.source_add("ftp://nope")
    check("источник: только http(s)", False)
except ValueError:
    check("источник: только http(s)", True)

sid_a = news.source_add("https://a.ru/rss", "Лента", "Новости РФ")
sid_b = news.source_add("https://b.ru/atom", "Tech", "AI и IT")

r = news.fetch_all(fetch=lambda url: RSS if "a.ru" in url else ATOM)
check("загрузка: 3 новые записи", r["new"] == 3 and r["errors"] == 0)
r2 = news.fetch_all(fetch=lambda url: RSS if "a.ru" in url else ATOM)
check("дедуп: повторно 0 новых", r2["new"] == 0)
check("источник: статус виден", "ok" in news.sources()[0]["last_status"])

# категории по умолчанию из источника
titles = {i["title"]: i for i in news.items()}
check("категория по умолчанию из источника",
      titles["ЦБ поднял ставку"]["category"] == "Новости РФ"
      and titles["Nvidia: record revenue"]["category"] == "AI и IT")

# ---------------------------------------------------------------- категории
check("сид: 4 стартовых направления", news.categories() ==
      ["Биржа и Акции", "Новости РФ", "AI и IT", "Политика"])
news.category_add("Здоровье")
check("категория: добавление", "Здоровье" in news.categories())
cat_id = next(c["id"] for c in news.category_rows() if c["name"] == "Здоровье")
news.category_delete(cat_id)
check("категория: удаление", "Здоровье" not in news.categories())

# ---------------------------------------------------------------- разбор агентом
ids = {i["title"]: i["id"] for i in news.items(view="all")}
LlmResult = news_agent.space_llm.LlmResult
batch_answer = {"items": [
    {"n": 1, "category": "AI и IT", "tags": ["Ставки ", "ставки", "экономика", "лишнее"], "noise": False},
    {"n": 2, "category": "", "tags": [], "noise": True},
    {"n": 3, "category": "Несуществующая", "tags": ["ai"], "noise": False},
]}
with mock.patch.object(news_agent.space_llm, "ask_json",
                       return_value=LlmResult(batch_answer, '{"items": []}', 10)) as m:
    r = news.classify_pending()
by_title = {t: news.item(i) for t, i in ids.items()}
check("агент: разобраны все 3", r["checked"] == 3 and r["noise"] == 1)
check("агент: категория проставлена",
      by_title["ЦБ поднял ставку"]["category"] == "AI и IT")
check("агент: теги нормализованы (3, нижний регистр, без дублей)",
      by_title["ЦБ поднял ставку"]["tags"] == "ставки,экономика,лишнее")
check("агент: шум помечен", by_title["Прогноз на неделю"]["verdict"] == "noise")
check("агент: выдуманная категория -> остаётся прежняя",
      by_title["Nvidia: record revenue"]["category"] == "AI и IT")
check("агент: сырой ответ сохранён", "items" in by_title["ЦБ поднял ставку"]["agent_raw"])
check("агент: очередь пуста", news.pending() == [])

# ошибка модели не теряет очередь: она помечается error и повторяется следующим заходом
bad_id = ids["ЦБ поднял ставку"]
news.apply_verdict(bad_id, "", "", "pending", "")
with mock.patch.object(news_agent.space_llm, "ask_json",
                       side_effect=RuntimeError("модель недоступна")):
    r = news.classify_pending()
check("агент: ошибка -> вердикт error и повтор в очереди",
      r["errors"] == 1 and len(news.pending()) == 1)

# ---------------------------------------------------------------- модель и размышления
check("модель по умолчанию с thinking :low", news_agent.model_id() == "mimo/mimo-v2.6-flash:low")
with mock.patch.object(settings_store, "get", return_value="zai/glm-5.3-flash:off"):
    check("явный суффикс не трогаем", news_agent.model_id() == "zai/glm-5.3-flash:off")

# ---------------------------------------------------------------- шум: срок хранения
with news.db() as con:
    con.execute("UPDATE items SET fetched_at='2020-01-01T00:00:00' WHERE verdict='noise'")
    con.execute("UPDATE items SET fetched_at='2020-01-01T00:00:00' WHERE verdict='error'")
deleted = news.cleanup_noise(days=14)
check("шум старше срока удаляется, остальное остаётся", deleted == 1 and len(news.pending()) == 1)

# ---------------------------------------------------------------- чтение и сигналы интереса
it = by_title["ЦБ поднял ставку"]
news.set_fav(it["id"], True)
news.set_opened(it["id"])
after = news.item(it["id"])
check("сигналы интереса: faved/opened/read", after["faved_at"] and after["opened"] == 1
      and after["read_at"] is not None)
check("избранное в отдельном виде", it["id"] in [i["id"] for i in news.items(view="fav")])
news.set_read(it["id"], False)
check("непрочитанные: вернулся", it["id"] in [i["id"] for i in news.items(view="unread")])
with news.db() as con:
    nid = con.execute("SELECT id FROM items WHERE verdict='noise' LIMIT 1").fetchone()
check("шум после очистки удалён", nid is None)

# ---------------------------------------------------------------- страницы
c = TestClient(space_app.app)
for path, where in [("/news", "Новости"), ("/settings/news", "Источники"),
                    ("/news?view=unread", "Непрочитанные"), ("/news?cat=AI и IT", "AI и IT")]:
    resp = c.get(path)
    check(f"страница {path} -> 200", resp.status_code == 200 and where in resp.text)

resp = c.get(f"/news/{it['id']}")
check("карточка новости -> 200 и помечена прочитанной",
      resp.status_code == 200 and news.item(it["id"])["read_at"] is not None)

resp = c.post(f"/news/{it['id']}/fav", data={"fav": "0", "partial": "acts"})
check("кнопка избранного (карточка)", resp.status_code == 200 and "В избранное" in resp.text)
resp = c.post(f"/news/{it['id']}/read", data={"read": "0"})
check("кнопка прочитанного (строка)", resp.status_code == 200 and "nitem" in resp.text)

resp = c.get(f"/news/go/{it['id']}", follow_redirects=False)
check("оригинал: редирект на ссылку", resp.status_code == 303
      and resp.headers["location"] == "https://a.ru/1")

resp = c.post("/settings/news/prefs", data={"interval_min": "30", "noise_days": "7"},
              follow_redirects=False)
check("настройки: интервал и шум сохраняются",
      resp.status_code == 303 and settings_store.get_int("news_interval_min", 0) == 30
      and settings_store.get_int("news_noise_days", 0) == 7)

resp = c.post("/settings/news/source", data={"url": "https://c.ru/rss", "name": "C", "category": "Политика"},
              follow_redirects=False)
check("настройки: источник добавляется", resp.status_code == 303
      and any(s["url"] == "https://c.ru/rss" for s in news.sources()))

# ---------------------------------------------------------------- дотяжка текста из статей
ARTICLE = ("<html><head><meta property=\"og:description\" content=\"Короткий лид новости\"></head>"
           "<body><article><p>Первый абзац статьи, достаточно длинный, чтобы попасть в текст.\n"
           "И даже с переносом строки внутри.</p><p>Второй абзац с деталями происшествия и цифрами."
           "</p></article></body></html>")
FEED_NOTEXT = ("<?xml version=\"1.0\"?><rss version=\"2.0\"><channel><title>NT</title>"
               "<item><title>Новость без описания</title><link>https://nt.ru/1</link>"
               "<guid>nt-1</guid></item></channel></rss>")
check("текст: og:description и абзацы из статьи",
      "абзац" in news.extract_article(ARTICLE.encode("utf-8"))
      and "Короткий лид" in news.extract_article(ARTICLE.encode("utf-8")))

news.source_add("https://nt.ru/rss", "NT", "Политика")
EMPTY_FEED = b"<rss><channel><title>x</title></channel></rss>"

def fake(url):
    if url == "https://nt.ru/1":
        return ARTICLE.encode("utf-8")
    return FEED_NOTEXT.encode("utf-8") if url == "https://nt.ru/rss" else EMPTY_FEED

r = news.fetch_all(fetch=fake)
nt = next(i for i in news.items() if i["title"] == "Новость без описания")
check("дотяжка: лента без описания -> текст страницы",
      r["texts"] == 1 and "абзац" in nt["summary"])
r = news.fetch_all(fetch=fake)
check("дотяжка: повторно не ходит на страницы", r["texts"] == 0)

# ---------------------------------------------------------------- фоновая работа страницы
check("вкладка «Не разобрано» убрана", "Не разобрано" not in c.get("/news").text)

answer = {"items": [{"n": 1, "category": "Политика", "tags": ["тест"], "noise": False},
                     {"n": 2, "category": "Политика", "tags": ["тест2"], "noise": False}]}
with mock.patch.object(news_agent.space_llm, "ask_json",
                       return_value=LlmResult(answer, '{"items": []}', 10)):
    check("фоновая работа стартует", news.job_start("classify"))
    import time as _time
    for _ in range(100):
        if news.job_status()["state"] == "done":
            break
        _time.sleep(0.1)
    job = news.last_job()
    check("итог работы сохранён для плашки", job and job["parse"]["checked"] == 2)

resp = c.get("/news/job")
check("прогресс отдаётся json", resp.status_code == 200 and resp.json()["state"] == "done")
resp = c.get("/news?fresh=1")
check("плашка с итогом после авто-релоада",
      "Обновление завершено" in resp.text and "разобрано: 2" in resp.text)

with mock.patch.object(news, "fetch_url", side_effect=RuntimeError("offline")):
    resp = c.post("/news/refresh", follow_redirects=False)
    check("кнопка обновления уходит в ожидание",
          resp.status_code == 303 and resp.headers["location"] == "/news?wait=1")
    for _ in range(100):
        if news.job_status()["state"] != "running":
            break
        _time.sleep(0.1)
check("оффлайн-загрузка не роняет работу", news.job_status()["state"] == "done")

# ---------------------------------------------------------------- дайджесты
DAY = "2025-06-02"  # published у записей тестовых лент

# что осталось непрочитанным до дайджеста — все, кроме ЦБ (открыт карточкой выше)
unread_before = {i["id"] for i in news.items(view="unread")}

digest_answer = {"bullets": [
    {"text": "ЦБ поднял ставку до 20% — рынок ждал большего", "items": [1]},
    {"text": "ИИ-сегмент растёт на рекордной выручке Nvidia", "items": [2, "3", 99]},
]}
with mock.patch.object(news_agent.space_llm, "ask_json",
                       return_value=LlmResult(digest_answer, '{"bullets": []}', 10)):
    r = news.build_digest(DAY)
check("дайджест: секция на категорию с новостями", r["sections"] == 2 and r["errors"] == 0)
check("дайджест: покрытие = все новости секций", r["items"] == 2)

d = news.digest(DAY)
check("дайджест:Getter отдаёт секции и новости", d and len(d["sections"]) == 2
      and all(s["bullets"] for s in d["sections"]) and len(d["byid"]) == 2)
nvidia = next(i for t, i in ids.items() if t == "Nvidia: record revenue")
bullets_flat = [b for s in d["sections"] for b in s["bullets"]]
check("дайджест: номера из ответа -> id новостей, мусор отброшен",
      all(set(b["ids"]) <= set(d["byid"]) for b in bullets_flat)
      and any(b["ids"] == [nvidia] for b in bullets_flat))
check("дайджест: сырой ответ хранится для аудита",
      all(s["agent_raw"] for s in d["sections"]))

marked = news.digest_mark_read(DAY)
nv = news.item(nvidia)
check("чтение дайджеста: непрочитанные помечены с read_via",
      marked == len(unread_before & set(d["byid"])) and nv["read_at"] and nv["read_via"] == "digest")
cb_id = ids["ЦБ поднял ставку"]
cb = news.item(cb_id)
check("чтение дайджеста: ручное чтение не перетирается",
      cb["read_at"] and cb["read_via"] is None)
check("чтение дайджеста: повторное открытие ничего не помечает",
      news.digest_mark_read(DAY) == 0)
check("чтение дайджеста: у дайджеста появляется read_at", bool(news.digest(DAY)["read_at"]))
check("дайджест: новости уходят из «Непрочитанных»",
      not ({cb_id, nvidia} & {i["id"] for i in news.items(view="unread")}))

# пересборка: дайджест дня один, секции заменяются, read_at сбрасывается
with mock.patch.object(news_agent.space_llm, "ask_json",
                       return_value=LlmResult(digest_answer, '{"bullets": []}', 10)):
    r = news.build_digest(DAY)
check("дайджест: пересборка не плодит дубли",
      len(news.digests()) == 1 and r["sections"] == 2)
check("дайджест: пересборка сбрасывает read_at", not news.digest(DAY)["read_at"])
news.digest_mark_read(DAY)  # как при открытии страницы

# авто-сбор: вчерашний день без дайджеста, с дайджестом — None
yesterday = (datetime.now() - timedelta(days=1)).date().isoformat()
check("авто: вчерашний день без дайджеста возвращается",
      news.auto_digest_day() == yesterday if yesterday != DAY else True)
with news.db() as con:
    con.execute("INSERT INTO digests (day, status, created_at) VALUES (?, 'done', ?)",
                (yesterday, news.now()))
check("авто: с готовым дайджестом не повторяется", news.auto_digest_day() is None)

# страницы
with news.db() as con:
    con.execute("UPDATE digests SET read_at=NULL WHERE day=?", (DAY,))
resp = c.get("/news/digests")
check("список обновляется при возврате из кэша браузера",
      'event.persisted' in resp.text and 'location.reload()' in resp.text)
c.get(f"/news/digest/{DAY}")
resp = c.get("/news/digests")
check("после открытия дайджест отмечен прочитанным в списке",
      f'Дайджест за {DAY}</a>' in resp.text and 'ntag dig' in resp.text)
check("страница дайджестов -> 200 со списком и меткой прочитанного", resp.status_code == 200
      and DAY in resp.text and "Пересобрать" in resp.text and "прочитан" in resp.text)
check("страница дайджестов: без встроенных методов dict в тексте",
      "built-in method" not in resp.text and "новостей: 2" in resp.text)
check("вкладка «Дайджесты» в ленте", "Дайджесты" in c.get("/news").text)
resp = c.get(f"/news/digest/{DAY}")
check("страница дайджеста -> 200 с темами",
      resp.status_code == 200 and "ставку до 20%" in resp.text
      and "Помечено прочитанными" not in resp.text)  # повторное открытие ничего не помечает
resp = c.get("/news/digest/2001-01-01")
check("чужой день -> 404", resp.status_code == 404)

resp = c.post("/news/digests/build", data={"day": "2030-01-01"}, follow_redirects=False)
check("будущий день отклоняется", resp.status_code == 303 and "m=" in resp.headers["location"])
with mock.patch.object(news, "build_digest",
                       side_effect=lambda day, progress=None: {"day": day, "sections": 2,
                                                               "items": 2, "errors": 0}):
    resp = c.post("/news/digests/build", data={"day": DAY}, follow_redirects=False)
    check("сбор уходит в ожидание", resp.status_code == 303
          and resp.headers["location"] == "/news/digests?wait=1")
    for _ in range(100):
        if news.job_status()["state"] != "running":
            break
        _time.sleep(0.1)
check("фоновый сбор дайджеста завершён и ведёт на страницу",
      news.job_status()["state"] == "done"
      and news.job_status()["redirect"] == f"/news/digest/{DAY}")

# ---------------------------------------------------------------- хранение: чистка и снимки
# снимок секции: заголовки и источники хранятся в дайджесте
d = news.digest(DAY)
check("снимок: заголовки и источники в секциях",
      all(x.get("t") for s in d["sections"] for x in s["snap"])
      and {x["s"] for s in d["sections"] for x in s["snap"]} == {"Лента", "Tech"})

# чистка по сроку: старые удаляются, свежие остаются; 0 — ничего не трогает
nt = next(i for i in news.items() if i["title"] == "Новость без описания")
deleted = news.cleanup_items(days=7)  # тестовые записи датированы 2025 годом
check("чистка: старые новости удаляются", deleted == 2
      and {cb_id, nvidia}.isdisjoint({i["id"] for i in news.items()})
      and nt["id"] in {i["id"] for i in news.items()})
check("чистка: 0 — хранить вечно", news.cleanup_items(days=0) == 0)

# дайджест пережил удаление: темы и список на месте, мёртвые ссылки не рендерятся
resp = c.get(f"/news/digest/{DAY}")
check("дайджест жив после удаления новостей",
      resp.status_code == 200 and "ставку до 20%" in resp.text
      and "news удалена по сроку" not in resp.text
      and f"href=\"/news/{nvidia}\"" not in resp.text
      and "title=\"новость удалена по сроку хранения\"" in resp.text)
check("пометка прочитанным после удаления не падает", news.digest_mark_read(DAY) == 0)

# старый дайджест без снимка: init_db достраивает из живых новостей
with news.db() as con:
    con.execute("UPDATE digest_sections SET snap=NULL")
news.init_db()
d = news.digest(DAY)
check("миграция: снимок достроен", all(s["snap"] is not None for s in d["sections"]))

# настройка срока сохраняется
resp = c.post("/settings/news/prefs", data={"interval_min": "30", "noise_days": "7",
                                           "keep_days": "7"}, follow_redirects=False)
check("настройки: срок хранения новостей",
      resp.status_code == 303 and settings_store.get_int("news_keep_days", 0) == 7)

# ---------------------------------------------------------------- итог
failed = [n for n, ok in CHECKS if not ok]
print(f"\n{len(CHECKS) - len(failed)}/{len(CHECKS)} ok")
sys.exit(1 if failed else 0)
