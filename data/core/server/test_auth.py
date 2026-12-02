"""Тесты входа (space_auth + middleware): редиректы, кука, статика, безопасный next.

Запуск: data/core/server/.venv/Scripts/python.exe data/core/server/test_auth.py
Данные — во временную папку, пароль задаётся тестом.
"""
import os
import re
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
os.environ["SPACE_DATA"] = tempfile.mkdtemp(prefix="space-auth-test-")

import app as space_app  # noqa: E402
import space_auth  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

CHECKS = []


def check(name, cond):
    CHECKS.append((name, bool(cond)))
    print(("  ok  " if cond else "FAIL  ") + name)


os.environ["SPACE_ACCESS_PASSWORD"] = "test-pass-123"
c = TestClient(space_app.app)

# без куки: страницы редиректят на вход, статика открыта
check("GET / без куки -> 303 /login", c.get("/", follow_redirects=False).status_code == 303)
check("редирект ведёт на /login", "/login" in c.get("/", follow_redirects=False).headers.get("location", ""))
check("GET /films без куки -> 303", c.get("/films", follow_redirects=False).status_code == 303)
check("POST без куки -> 401", c.post("/server/restart", follow_redirects=False).status_code == 401)
check("статика без куки -> 200", c.get("/static/space.css").status_code == 200)
# правки css/js должны доезжать до браузера: без no-cache Chromium при F5 берёт статику из кеша
# по эвристике и показывает старую копию (инциденты «маленький iframe» 2026-11-17, «залипшая
# кнопка Переименовать…» 2026-12-01 — старый space.js)
for _name in ("space.css", "space.js"):
    check(f"{_name} не кешируется (no-cache)",
          c.get(f"/static/{_name}").headers.get("cache-control") == "no-cache")
# ?v=<ключ шаблонов>: смена URL при правке шаблона/статики доставляет новую копию даже с «свежим» кешем
for _page in ("/", "/login"):
    check(f"{_page}: space.js подключён с ?v= (ключ шаблонов)", "/static/space.js?v=" in c.get(_page).text)

# шаблон не должен зависеть от нового Python-кода: старый живой процесс подхватывает шаблоны на лету,
# и неизвестная функция в них — 500 на всех страницах (инциденты 2026-12-01: lan_url, static_v).
# Проверяем на пустом окружении: страницы обязаны отрисоваться и без наших глобалов.
_orig_globals = dict(space_app.templates.env.globals)
for _g in ("lan_url", "static_v", "template_cache_key"):
    space_app.templates.env.globals.pop(_g, None)
try:
    _bare = c.get("/login")
    check("login рендерится без глобалов окружения (защита от старого процесса)",
          _bare.status_code == 200)
    check("без глобалов ссылки на статику без ?v= остаются рабочими",
          '/static/space.css"' in _bare.text)
    # без глобалов в href не должно остаться мусора вроде "?v=" — такой файл браузер не загрузит
    _bare_paths = [m.group(1) for m in
                   (re.search(r'"(/static/space\.(?:css|js)[^"]*)"', ln)
                    for ln in _bare.text.splitlines()
                    if ("href" in ln or "src" in ln) and "/static/space." in ln)
                   if m]
    check("ссылки на статику чистые (без ?v= или ровно один)",
          len(_bare_paths) == 2 and all(p.count("?v=") <= 1 and not p.endswith("?v=") for p in _bare_paths))
finally:
    space_app.templates.env.globals.update(_orig_globals)
check("страница входа без куки -> 200", c.get("/login").status_code == 200)

# неверный пароль: остаёмся на входе с ошибкой, куки нет
r = c.post("/login", data={"password": "wrong", "next": "/films"}, follow_redirects=False)
check("неверный пароль -> 401", r.status_code == 401)
check("текст ошибки", "Неверный пароль" in r.text)
check("кука не выдана", space_auth.COOKIE not in (r.cookies or {}))

# верный пароль: кука выдана, next соблюдён
r = c.post("/login", data={"password": "test-pass-123", "next": "/films"}, follow_redirects=False)
check("верный пароль -> 303", r.status_code == 303)
check("редирект на next", r.headers.get("location") == "/films")
token = r.cookies.get(space_auth.COOKIE)
check("кука выдана", bool(token))
check("кука принимается", space_auth.check_token(token))

# с кукой всё открывается
check("GET / с кукой -> 200", c.get("/", follow_redirects=False).status_code == 200)
check("GET /films с кукой -> 200", c.get("/films", follow_redirects=False).status_code == 200)

# открытый редирект не пропускаем
r = c.post("/login", data={"password": "test-pass-123", "next": "//evil.com"}, follow_redirects=False)
check("next=//evil.com -> домой", r.headers.get("location") == "/")
r = c.post("/login", data={"password": "test-pass-123", "next": "https://evil.com"}, follow_redirects=False)
check("next=https://evil.com -> домой", r.headers.get("location") == "/")

# смена пароля убивает старые куки
os.environ["SPACE_ACCESS_PASSWORD"] = "another-pass"
check("старая кука мертва после смены пароля", not space_auth.check_token(token))
check("GET / после смены пароля -> 303", c.get("/", follow_redirects=False).status_code == 303)
os.environ["SPACE_ACCESS_PASSWORD"] = "test-pass-123"

# logout чистит куку
r = c.get("/logout", follow_redirects=False)
check("logout -> 303", r.status_code == 303)
check("кука удалена", r.cookies.get(space_auth.COOKIE) in (None, ""))

# без пароля (как раньше): всё открыто
del os.environ["SPACE_ACCESS_PASSWORD"]
check("без пароля вход выключен", not space_auth.enabled())
check("без пароля GET / -> 200", c.get("/", follow_redirects=False).status_code == 200)
check("без пароля WS-логика: токен не требуется", not space_auth.check_token(None) and not space_auth.enabled())

# свойства токена
os.environ["SPACE_ACCESS_PASSWORD"] = "test-pass-123"
t = space_auth.make_token()
check("токен: срок в будущем", int(t.split(".")[0]) > 10**9)
check("токен: чужой не принимается", not space_auth.check_token("12345.forged"))
check("токен: мусор не роняет", not space_auth.check_token("abc") and not space_auth.check_token("") and not space_auth.check_token(None))
check("токен: просроченный не принимается",
      not space_auth.check_token(space_auth.make_token(now=10**9), now=10**9 + 31 * 86400))

# пароль из .env перечитывается на лету (смена без перезапуска сервера)
env_path = Path(os.environ["SPACE_DATA"]) / ".env"
env_path.write_text("SPACE_ACCESS_PASSWORD=from-dot-env\n", encoding="utf-8")
os.utime(env_path, (time.time() + 5, time.time() + 5))
check("пароль берётся из .env", space_auth.password() == "from-dot-env")
env_path.write_text("SPACE_ACCESS_PASSWORD=changed-now\n", encoding="utf-8")
os.utime(env_path, (time.time() + 10, time.time() + 10))
check("смена пароля в .env видна сразу", space_auth.password() == "changed-now")
t_old = space_auth.make_token()
env_path.write_text("SPACE_ACCESS_PASSWORD=other-now\n", encoding="utf-8")
os.utime(env_path, (time.time() + 15, time.time() + 15))
check("кука старого пароля мертва после смены", not space_auth.check_token(t_old))
env_path.write_text("# ключа нет\n", encoding="utf-8")
os.utime(env_path, (time.time() + 20, time.time() + 20))
check("без ключа в .env — пароль из окружения", space_auth.password() == "test-pass-123")
env_path.write_text("SPACE_ACCESS_PASSWORD=\n", encoding="utf-8")
os.utime(env_path, (time.time() + 25, time.time() + 25))
check("пустой пароль в .env — вход выключен", space_auth.password() is None and not space_auth.enabled())
env_path.unlink()

# ---- смена пароля из «Настройки → Доступ»: запись в .env, куки, адрес для телефона ----
# пароля в .env нет — берётся из окружения (test-pass-123), вход включён
c.post("/login", data={"password": "test-pass-123", "next": "/"})
old_token = c.cookies.get(space_auth.COOKIE)
r = c.post("/settings/access/passwd", data={"old": "wrong", "new1": "phone-pass-1", "new2": "phone-pass-1"},
            follow_redirects=False)
check("access: неверный текущий → назад с ошибкой",
      r.status_code == 303 and "error=" in r.headers.get("location", "") and space_auth.password() == "test-pass-123")
env_path.write_text("# Space secrets\nPOISKKINO_API_KEY=abc\n", encoding="utf-8")
space_auth.reload()
r = c.post("/settings/access/passwd", data={"old": "test-pass-123", "new1": "phone-pass-1", "new2": "phone-pass-1"},
            follow_redirects=False)
check("access: смена → 303 saved=changed", r.status_code == 303 and r.headers.get("location") == "/settings/access?saved=changed")
check("access: строка добавлена в .env, прочие на месте",
      env_path.read_text(encoding="utf-8") == "# Space secrets\nPOISKKINO_API_KEY=abc\n\nSPACE_ACCESS_PASSWORD=phone-pass-1\n")
check("access: пароль действует сразу", space_auth.password() == "phone-pass-1")
check("access: старая кука умерла", not space_auth.check_token(old_token))
check("access: этот ПК остаётся вошедшим (свежая кука)", space_auth.check_token(c.cookies.get(space_auth.COOKIE)))
page = c.get("/settings/access", follow_redirects=False)
check("access: страница открывается с новой кукой, форма смены на месте",
      page.status_code == 200 and 'action="/settings/access/passwd"' in page.text and "Текущий пароль" in page.text)
check("access: после смены видно извещение", "Пароль изменён" in c.get("/settings/access?saved=changed").text)
r = c.post("/settings/access/passwd", data={"old": "phone-pass-1", "new1": "phone-pass-2", "new2": "phone-pass-2"},
            follow_redirects=False)
check(".env: строка заменена на месте, не задублирована",
      env_path.read_text(encoding="utf-8") == "# Space secrets\nPOISKKINO_API_KEY=abc\n\nSPACE_ACCESS_PASSWORD=phone-pass-2\n")
check(".env: временного файла нет", not env_path.with_name(".env.tmp").exists())
for bad in ("short", 'with"quote', "phone-pass-2", " space-pad"):
    r = c.post("/settings/access/passwd", data={"old": "phone-pass-2", "new1": bad, "new2": bad},
                follow_redirects=False)
    check(f"access: пароль {bad!r} отклонён", "error=" in r.headers.get("location", ""))
check("access: отклонённые пароли не записываются", space_auth.password() == "phone-pass-2")
r = c.post("/settings/access/passwd", data={"old": "phone-pass-2", "new1": "phone-pass-3", "new2": "phone-pass-3"},
            follow_redirects=False)
check("access: нормальная смена проходит", r.headers.get("location") == "/settings/access?saved=changed")

# меню ⏻ и страница «Доступ»: адрес этого ПК для телефона — только когда сервер слушает сеть
import space_config as cfg  # noqa: E402
import space_net  # noqa: E402

saved_host = cfg.HOST
cfg.HOST = "127.0.0.1"
check("меню ⏻: при 127.0.0.1 адреса нет", "menuinfo" not in c.get("/").text and space_net.lan_url() is None)
cfg.HOST = "0.0.0.0"
ip = space_net.refresh()
url = space_net.lan_url()
check("space_net: адрес найден и с портом сервера", bool(ip) and url == f"{ip}:{cfg.PORT}")
check("space_net: домашний 192.168.* приоритетнее VPN/виртуальных 10.*",
      space_net._score("192.168.1.7", "10.66.0.44") > space_net._score("10.66.0.44", "10.66.0.44"))
check("space_net: петля и 169.254.* отброшены",
      space_net._usable("127.0.0.1") is None and space_net._usable("169.254.1.1") is None)
page = c.get("/").text
check("меню ⏻: адрес показан некликабельным пунктом", url in page and '<div class="menuinfo"' in page)
page = c.get("/settings/access").text
check("Настройки → Доступ: адрес на странице", f"http://{url}" in page)

# QR-код адреса: тот же маршрут обслуживает меню ⏻ и страницу «Доступ»
r = c.get("/lan/qr.svg")
check("/lan/qr.svg → 200 svg", r.status_code == 200 and r.headers.get("content-type", "").startswith("image/svg+xml"))
check("/lan/qr.svg → это настоящий svg с рисунком", r.text.lstrip().startswith("<?xml") and "<svg" in r.text and "<path" in r.text)
check("/lan/qr.svg не кешируется (адрес может смениться)", r.headers.get("cache-control") == "no-store")
check("меню ⏻: картинка QR на месте", 'src="/lan/qr.svg"' in page and "lanqr" in page)
check("Настройки → Доступ: QR крупнее и подсказка про камеру",
      'class="lanqr big"' in page and "камеру телефона" in page)
cfg.HOST = "127.0.0.1"
check("QR: при 127.0.0.1 маршрут пустой (404), картинки в меню нет",
      c.get("/lan/qr.svg").status_code == 404 and 'src="/lan/qr.svg"' not in c.get("/").text)
cfg.HOST = saved_host

failed = [n for n, ok in CHECKS if not ok]
print(f"\n{len(CHECKS) - len(failed)}/{len(CHECKS)} проверок прошло")
sys.exit(1 if failed else 0)
