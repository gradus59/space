"""Тесты сейфа: смена пароля на закрытом и открытом сейфе (регресс 2026-12-01)
и ключ восстановления (2026-12-02).

Запуск: data/core/server/.venv/Scripts/python.exe data/collections/disk/test_vault.py
Данные — во временную папку SPACE_DATA; сеть не нужна.
Баг: форма «Сменить пароль» живёт на гейте закрытого сейфа, а change_password()
требовал открытый — смена была невозможна в принципе.
"""
import io
import json
import os
import re
import sys
import tempfile
import time
import zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parents[1] / "core/server"))
os.environ["SPACE_DATA"] = tempfile.mkdtemp(prefix="space-vault-test-")

import app as space_app  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

import disk  # noqa: E402
import vault  # noqa: E402

c = TestClient(space_app.app)
CHECKS = []
OLD, NEW = "старый-пароль-1", "новый-пароль-2"
RECOVER_OPEN = '<details class="vsub" id="recover" open>'   # блок «Забыли пароль?» раскрыт
KEY_RE = re.compile(r"\d{6}-\d{6}-\d{6}-\d{6}-\d{6}-\d{6}-\d{6}-\d{6}")   # 123456-789012-…


def digits(formatted):
    return formatted.replace("-", "")


def key_on(html):
    """Ключ со страницы (группы на странице разнесены по <span>) или пусто."""
    m = KEY_RE.search(re.sub(r"<[^>]+>", "", html))
    return m.group(0) if m else ""


def refused(key, pw):
    """Сообщение об отказе recover(); пусто — если не отказал."""
    try:
        vault.recover(key, pw)
    except vault.VaultError as e:
        return str(e)
    return ""


def plaintext_on_disk(*secrets):
    """True — если какая-то из строк лежит открытым текстом в каком-нибудь файле SPACE_DATA."""
    root = Path(os.environ["SPACE_DATA"])
    blobs = [p.read_bytes() for p in root.rglob("*") if p.is_file()]
    return [s for s in secrets if any(s.encode() in b for b in blobs)]


def check(name, cond):
    CHECKS.append((name, bool(cond)))
    print(("  ok  " if cond else "FAIL  ") + name)


def gate_has(r, text):
    return r.status_code == 200 and text in r.text


# ---------------------------------------------------------------- закрытый сейф
r = c.post("/disk/vault/setup", data={"pw1": OLD, "pw2": OLD, "next": "/disk"}, follow_redirects=False)
check("setup → 303", r.status_code == 303)
vault.lock()
meta_before = vault.KEY_META.read_bytes()

r = c.post("/disk/vault/passwd", data={"old": "неверный", "new1": NEW, "new2": NEW})
check("закрытый: неверный старый → ошибка на гейте", gate_has(r, "Старый пароль неверен"))
check("закрытый: ключ не тронут", vault.KEY_META.read_bytes() == meta_before)
check("закрытый: карточка смены раскрыта при ошибке", '<details class="vsub" open>' in r.text)

r = c.post("/disk/vault/passwd", data={"old": OLD, "new1": NEW, "new2": NEW + "x"})
check("закрытый: несовпадение новых", gate_has(r, "Новые пароли не совпадают"))
r = c.post("/disk/vault/passwd", data={"old": OLD, "new1": "коротко", "new2": "коротко"})
check("закрытый: короткий новый", gate_has(r, "короче 8"))
r = c.post("/disk/vault/passwd", data={"old": OLD, "new1": OLD, "new2": OLD})
check("закрытый: новый = старый", gate_has(r, "совпадает со старым"))
check("закрытый: ключ всё ещё не тронут", vault.KEY_META.read_bytes() == meta_before)

r = c.post("/disk/vault/passwd", data={"old": OLD, "new1": NEW, "new2": NEW})
check("закрытый: смена прошла → гейт с извещением", gate_has(r, "Пароль изменён"))
check("закрытый: после смены сейф по-прежнему закрыт", not vault.is_open())
check("закрытый: key.meta перезаписан", vault.KEY_META.read_bytes() != meta_before)

r = c.post("/disk/vault/unlock", data={"password": OLD}, follow_redirects=False)
check("закрытый: старый пароль больше не подходит", gate_has(r, "Неверный пароль"))
r = c.post("/disk/vault/unlock", data={"password": NEW}, follow_redirects=False)
check("закрытый: новый пароль открывает", r.status_code == 303 and vault.is_open())
vault.lock()

# ---------------------------------------------------------------- данные переживают смену
vault.unlock(NEW)
vault.create_root_file("тайна.txt", b"SECRET-42")
vault.lock()
c.post("/disk/vault/passwd", data={"old": NEW, "new1": OLD, "new2": OLD})
vault.unlock(OLD)
check("закрытый: блоб читается новым паролем", vault.read_file(vault.roots()[0]) == b"SECRET-42")
vault.lock()

# ---------------------------------------------------------------- открытый сейф (прямой POST)
vault.unlock(OLD)
NEW2 = "третий-пароль-3"
r = c.post("/disk/vault/passwd", data={"old": OLD, "new1": NEW2, "new2": NEW2}, follow_redirects=False)
check("открытый: смена → 303 назад, сеанс жив", r.status_code == 303 and vault.is_open())
check("открытый: блоб читается в открытом сеансе после смены", vault.read_file(vault.roots()[0]) == b"SECRET-42")
vault.lock()
vault.unlock(NEW2)
check("открытый: после запирания открывает новый пароль", vault.is_open())
vault.lock()

# ---------------------------------------------------------------- не настроен
KEY_META = vault.KEY_META
KEY_META.unlink()
try:
    vault.change_password(OLD, NEW)
    check("не настроен: отказ", False)
except vault.VaultError as e:
    check("не настроен: отказ", "не настроен" in str(e))

# ---------------------------------------------------------------- ключ восстановления: setup
# Новый сейф получает ключ сразу и показывает его один раз — на странице ключа, куда ведёт
# редирект после setup. Повторный GET того же URL ключа уже не показывает. next — реальный
# случай «Защитить» до создания сейфа: путь с query-строкой, она должна дожить до «Продолжить».
NEXT = "/disk/vault/protect?path=%D0%94%D0%B5%D0%BB%D0%B0&back="
r = c.post("/disk/vault/setup", data={"pw1": OLD, "pw2": OLD, "next": NEXT}, follow_redirects=False)
check("setup → 303 на страницу ключа", r.status_code == 303 and r.headers["location"].startswith("/disk/vault/recovery?new=1&"))
check("setup: next защитён в ссылке страницы ключа", "next=%2Fdisk%2Fvault%2Fprotect%3F" in r.headers["location"])
check("setup: сейф открыт и recovery в key.meta", vault.is_open() and vault.has_recovery())
loc = r.headers["location"]
r = c.get(loc)
key1 = key_on(r.text)
check("после setup: ключ показан", r.status_code == 200 and bool(key1))
check("ключ: 48 цифр, 8 групп по 6", len(digits(key1)) == 48 and digits(key1).isdigit())
check("страница ключа: no-store (кеш не удержит ключ)", "no-store" in r.headers.get("cache-control", ""))
check("страница ключа: предупреждение «не на этом ПК»", "не на этом ПК" in r.text)
check("страница ключа: «Продолжить» ведёт на next с query без искажений",
      'href="/disk/vault/protect?path=%D0%94%D0%B5%D0%BB%D0%B0&amp;back="' in r.text)
r = c.get(loc)
check("повторный GET той же страницы: ключа нет, только «перевыпустить»",
      r.status_code == 200 and not key_on(r.text) and "Перевыпустить" in r.text)
check("ключа нет открытым текстом ни в одном файле SPACE_DATA", not plaintext_on_disk(key1, digits(key1)))
vault.lock()

# ---------------------------------------------------------------- страница ключа: состояния
r = c.get("/disk/vault/recovery", follow_redirects=False)
check("закрытый: страница ключа → гейт с возвратом", r.status_code == 303 and
      r.headers["location"].startswith("/disk/vault/gate?next=") and "recovery" in r.headers["location"])
check("закрытый: на панели диска кнопки ключа нет", 'href="/disk/vault/recovery' not in c.get("/disk").text)
check("гейт: есть блок «Забыли пароль?»", "Забыли пароль" in c.get("/disk/vault/gate").text)
vault.unlock(OLD)
r = c.get("/disk/vault/recovery")
check("открытый: страница без ключа, с датой и «Перевыпустить»",
      r.status_code == 200 and not key_on(r.text) and "Перевыпустить" in r.text and "создан" in r.text.lower())
check("открытый: кнопка на панели диска (возвращает в ту же папку)",
      'href="/disk/vault/recovery?next=%2Fdisk"' in c.get("/disk").text)

# ---------------------------------------------------------------- перевыпуск
r = c.post("/disk/vault/recovery", data={"next": "/disk"}, follow_redirects=False)
key2 = key_on(r.text)
check("перевыпуск → 200 с новым ключом (не редирект: F5 не пересоздаст молча)", r.status_code == 200 and bool(key2))
check("перевыпуск: ключи разные, тоже no-store", key1 != key2 and "no-store" in r.headers.get("cache-control", ""))
check("перевыпуск: страница говорит, что ключ перевыпущен", "перевыпущен" in r.text.lower())
vault.lock()
refused_key1 = refused(key1, NEW)
check("после перевыпуска старый ключ мёртв", "Ключ неверен" in refused_key1)

# ---------------------------------------------------------------- recover: отказы
meta_before = vault.KEY_META.read_bytes()
check("recover неверным ключом → «Ключ неверен»", "Ключ неверен" in refused("0" * 48, NEW))
check("recover неверным ключом: key.meta не тронут, сейф закрыт",
      vault.KEY_META.read_bytes() == meta_before and not vault.is_open())
for bad, label in [("0" * 47, "47 цифр"), ("0" * 49, "49 цифр"), ("abc", "буквы"),
                   (digits(key2)[:24] + "x" + digits(key2)[25:], "буква внутри"), ("", "пусто")]:
    check(f"recover: {label} → отказ", "Ключ неверен" in refused(bad, NEW))
    check(f"recover: {label} → key.meta не тронут", vault.KEY_META.read_bytes() == meta_before)
check("recover: короткий новый пароль → отказ", "короче 8" in refused(key2, "коротко"))

# подмена wrap ↔ recovery.wrap ловится тегом GCM (AAD у обёрток разный)
meta = json.loads(meta_before)
swapped = json.loads(meta_before)
swapped["wrap"], swapped["recovery"]["wrap"] = meta["recovery"]["wrap"], meta["wrap"]
vault.KEY_META.write_text(json.dumps(swapped), encoding="utf-8")
check("подмена wrap ↔ recovery.wrap: ключом не открывается", "Ключ неверен" in refused(key2, NEW))
try:
    vault.unlock(OLD)
    by_pw = False
except vault.VaultError:
    by_pw = True
check("подмена wrap ↔ recovery.wrap: паролем не открывается", by_pw)
vault.KEY_META.write_bytes(meta_before)

# ---------------------------------------------------------------- recover: вход по ключу через гейт
# «тайна.txt» лежит в сейфе честно — со стабом на диске; «сирота.txt» без стаба (сбой, снесли
# руками) — при входе вычищается, как после unlock.
vault.unlock(OLD)
node = vault.create_root_file("тайна.txt", b"RECOVERY-42")
(disk.ROOT / "тайна.sealed").write_text(vault.marker_line(node["uuid"]), encoding="utf-8")
vault.create_root_file("сирота.txt", b"ORPHAN")
vault.lock()
r = c.post("/disk/vault/recover", data={"key": key2, "pw1": NEW, "pw2": NEW + "x", "next": "/disk"})
check("гейт: несовпадение новых паролей → ошибка, блок раскрыт",
      gate_has(r, "Новые пароли не совпадают") and RECOVER_OPEN in r.text)
r = c.post("/disk/vault/recover", data={"key": "0" * 48, "pw1": NEW, "pw2": NEW, "next": "/disk"})
check("гейт: неверный ключ → «Ключ неверен», блок раскрыт",
      gate_has(r, "Ключ неверен") and RECOVER_OPEN in r.text)
check("гейт: при ошибке ключа карточка «Сменить пароль» закрыта", '<details class="vsub" open>' not in r.text)
check("гейт: введённый ключ остался в поле", ">" + "0" * 48 + "</textarea>" in r.text)
r = c.post("/disk/vault/recover", data={"key": "</textarea><script>alert(1)</script>", "pw1": NEW, "pw2": NEW, "next": "/disk"})
check("гейт: введённый ключ экранируется (нельзя закрыть textarea)",
      gate_has(r, "Ключ неверен") and "<script>alert" not in r.text and "&lt;/textarea&gt;" in r.text)
check("гейт: после отказов сейф всё ещё закрыт", not vault.is_open())
r = c.post("/disk/vault/recover", data={"key": key2.replace("-", " "), "pw1": NEW, "pw2": NEW, "next": "/disk"},
           follow_redirects=False)
check("гейт: вход по ключу (с пробелами вместо дефисов) → 303 на next, сейф открыт",
      r.status_code == 303 and r.headers["location"] == "/disk" and vault.is_open())
check("recover: корни-сироты вычищены, как после unlock",
      [x["name"] for x in vault.roots()] == ["тайна.txt"])
check("recover: блобы читаются тем же DEK", vault.read_file(vault.roots()[0]) == b"RECOVERY-42")
vault.lock()
try:
    vault.unlock(OLD)
    old_dead = False
except vault.VaultError:
    old_dead = True
check("recover: старый пароль мёртв", old_dead)
vault.unlock(NEW)
check("recover: новый пароль открывает", vault.is_open())
vault.lock()
r = c.post("/disk/vault/recover", data={"key": key2, "pw1": OLD, "pw2": OLD, "next": "/disk"}, follow_redirects=False)
check("recover: ключ продолжает работать и после восстановления (пароль-то новый)",
      r.status_code == 303 and vault.is_open())
r = c.post("/disk/vault/recover", data={"key": "0" * 48, "pw1": "другой-пароль-9", "pw2": "другой-пароль-9",
                                        "next": "/disk"}, follow_redirects=False)
vault.lock()
try:
    vault.unlock(OLD)
    kept = True
except vault.VaultError:
    kept = False
check("открытый сейф: POST recover → просто редирект, пароль не меняется", r.status_code == 303 and kept)

# ---------------------------------------------------------------- смена пароля и обёртка ключа
meta_before = json.loads(vault.KEY_META.read_text(encoding="utf-8"))
r = c.post("/disk/vault/passwd", data={"old": OLD, "new1": NEW, "new2": NEW})
meta_after = json.loads(vault.KEY_META.read_text(encoding="utf-8"))
check("смена пароля не трогает обёртку ключа (DEK тот же)", meta_after["recovery"] == meta_before["recovery"])
vault.lock()                                 # форма входа по ключу живёт на закрытом гейте
r = c.post("/disk/vault/recover", data={"key": key2, "pw1": OLD, "pw2": OLD, "next": "/disk"}, follow_redirects=False)
check("после смены пароля ключ по-прежнему открывает", r.status_code == 303 and vault.is_open())
vault.lock()

# ---------------------------------------------------------------- бэкап
zdata = c.get("/disk/vault/backup").content
with zipfile.ZipFile(io.BytesIO(zdata)) as z:
    names = z.namelist()
    zmeta = json.loads(z.read("key.meta"))
check("бэкап-zip содержит key.meta с recovery", "key.meta" in names and "recovery" in zmeta)
check("бэкап-zip: ключа открытым текстом нет", not plaintext_on_disk(key2) and
      key2.encode() not in zdata and digits(key2).encode() not in zdata)

# ---------------------------------------------------------------- старый сейф без ключа (key.meta до 2026-12-02)
vault.lock()
meta = json.loads(vault.KEY_META.read_text(encoding="utf-8"))
meta.pop("recovery")
vault.KEY_META.write_text(json.dumps(meta), encoding="utf-8")
check("старый key.meta без recovery: has_recovery() = False", not vault.has_recovery())
check("старый key.meta: паролем открывается как раньше", vault.unlock(OLD) is None and vault.is_open())
r = c.get("/disk/vault/recovery")
check("без ключа: страница предлагает «Создать», без «Перевыпустить»", "Создать ключ" in r.text and "Перевыпустить" not in r.text)
r = c.post("/disk/vault/recovery", data={"next": "/disk"})
key3 = key_on(r.text)
check("старый сейф: создать ключ → показан, recovery записан", r.status_code == 200 and bool(key3) and vault.has_recovery())
vault.lock()
r = c.post("/disk/vault/recover", data={"key": key3, "pw1": NEW, "pw2": NEW, "next": "/disk"}, follow_redirects=False)
check("старый сейф: новый ключ открывает", r.status_code == 303 and vault.is_open())
vault.lock()
meta = json.loads(vault.KEY_META.read_text(encoding="utf-8"))
meta.pop("recovery")
vault.KEY_META.write_text(json.dumps(meta), encoding="utf-8")
check("без recovery в key.meta вход по ключу → отказ", "Ключ неверен" in refused(key3, OLD))

# ---------------------------------------------------------------- сбой записи при setup
vault.lock()
KEY_META.unlink()
_orig_write = vault._atomic_write


def _boom(path, data):
    raise OSError("disk full")


vault._atomic_write = _boom
try:
    c.post("/disk/vault/setup", data={"pw1": OLD, "pw2": OLD, "next": "/disk"}, follow_redirects=False)
    crashed = False
except OSError:
    crashed = True
finally:
    vault._atomic_write = _orig_write
check("сбой записи при setup: сейф не настроен, ключ не показан и не ждёт показа",
      crashed and not vault.is_setup() and not vault.take_pending_key())
r = c.get("/disk/vault/recovery", follow_redirects=False)
check("сейф не настроен: страница ключа → гейт (режим создания)",
      r.status_code == 303 and r.headers["location"].startswith("/disk/vault/gate?next=") and
      "Создание сейфа" in c.get(r.headers["location"]).text)
r = c.post("/disk/vault/recover", data={"key": "0" * 48, "pw1": NEW, "pw2": NEW, "next": "/disk"})
check("сейф не настроен: вход по ключу → отказ на гейте", gate_has(r, "не настроен"))

# ---------------------------------------------------------------- кэш браузера и подбор пароля (2026-12-02)
# Расшифрованное не должно оставаться в кэше браузера; подбор мастер-пароля — с растущей задержкой.
vault.lock()
c.post("/disk/vault/setup", data={"pw1": OLD, "pw2": OLD, "next": "/disk"}, follow_redirects=False)
vault.take_pending_key()
root = disk.ROOT
(root / "секрет.md").write_text("СЕКРЕТ-ТЕКСТ", encoding="utf-8")
(root / "Папка").mkdir(exist_ok=True)
(root / "Папка" / "внутри.txt").write_text("внутри", encoding="utf-8")
c.get("/disk/vault/protect", params={"path": "секрет.md", "back": "/disk"})
c.get("/disk/vault/protect", params={"path": "Папка", "back": "/disk"})
for url in ("/disk/view/секрет.md", "/disk/raw/секрет.md", "/disk/edit/секрет.md", "/disk/Папка"):
    r = c.get(url)
    check(f"расшифрованное отдаётся с no-store: {url}", r.headers.get("cache-control") == "no-store")
    if url.endswith("raw/секрет.md"):
        check("raw: содержимое на месте", r.text == "СЕКРЕТ-ТЕКСТ")
    if url.endswith("view/секрет.md"):
        check("view: содержимое на месте", "СЕКРЕТ-ТЕКСТ" in r.text)
r = c.get("/disk")
check("обычные страницы заголовок кэша не меняют", r.headers.get("cache-control") != "no-store")

vault.lock()
msgs = []
for _ in range(vault._FAIL_FREE):
    try:
        vault.unlock("неверно")
    except vault.VaultError as e:
        msgs.append(str(e))
check(f"первые {vault._FAIL_FREE} неверных — обычное «Неверный пароль»",
      len(msgs) == vault._FAIL_FREE and all(m == "Неверный пароль." for m in msgs))
t0 = time.time()
try:
    vault.unlock("неверно")
    sixth = ""
except vault.VaultError as e:
    sixth = str(e)
sixth_dt = time.time() - t0
check("следующая попытка — «Подождите» и без Argon2 (мгновенно)", "Подождите" in sixth and sixth_dt < 0.1)
try:
    vault.unlock(OLD)
    refused_correct = False
except vault.VaultError:
    refused_correct = True
check("во время задержки не пускает даже верный пароль", refused_correct and not vault.is_open())
time.sleep(1.1)
vault.unlock(OLD)
check("после задержки верный пароль открывает, счётчик сброшен",
      vault.is_open() and vault._fail_count == 0 and vault._blocked_until == 0)

# ---------------------------------------------------------------- итог
failed = [name for name, ok in CHECKS if not ok]
print(f"\n{len(CHECKS) - len(failed)}/{len(CHECKS)} ok")
if failed:
    print("FAILURES:")
    for name in failed:
        print("  -", name)
sys.exit(1 if failed else 0)
