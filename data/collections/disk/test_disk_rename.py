"""Тесты переименования на диске: обычное, стаб сейфа (папка/файл), внутри открытого сейфа.

Запуск: data/core/server/.venv/Scripts/python.exe data/collections/disk/test_disk_rename.py
Данные — во временную папку SPACE_DATA; сеть не нужна.
"""
import os
import sys
import tempfile
from pathlib import Path
from urllib.parse import quote

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parents[1] / "core/server"))
os.environ["SPACE_DATA"] = tempfile.mkdtemp(prefix="space-rename-test-")

import app as space_app  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

import disk  # noqa: E402
import vault  # noqa: E402

c = TestClient(space_app.app)
ROOT = Path(disk.ROOT)
CHECKS = []
PW = "пароль-диска-1"


def check(name, cond):
    CHECKS.append((name, bool(cond)))
    print(("  ok  " if cond else "FAIL  ") + name)


def names(rel=""):
    return sorted(p.name for p in (ROOT / rel).iterdir())


def rn(path, name, back=""):
    """path="." — корень диска в разметке страниц; пустой data={"path": ""} starlette считает
    отсутствующим полем и отвечает 422 (исключение, не правило)."""
    return c.post("/disk/rename", data={"path": path or ".", "name": name, "back": back})


def redirect_of(resp):
    return resp.headers.get("x-redirect", "")


# ---------------------------------------------------------------- правила имён
check("имя: пустое → ошибка", disk.check_new_name("   ", is_dir=False) != "")
check("имя: только точки → ошибка", disk.check_new_name("...", is_dir=False) != "")
check("имя: запрещённые символы", all(disk.check_new_name(f"a{ch}b", is_dir=False) != ""
                                     for ch in '<>:"/\\|?*'))
check("имя: точка в конце", disk.check_new_name("отчёт.", is_dir=False) != "")
check("имя: пробел в начале", disk.check_new_name(" отчёт", is_dir=False) != "")
check("имя: служебное имя Windows (con.txt)", disk.check_new_name("con.txt", is_dir=False) != "")
check("имя: служебное имя Windows (LPT1)", disk.check_new_name("LPT1", is_dir=True) != "")
check("имя: маркер сейфа", disk.check_new_name(".space-safe", is_dir=True) != "")
check("имя: .sealed у обычного файла", disk.check_new_name("x.sealed", is_dir=False) != "")
check("имя: .sealed у папки — можно", disk.check_new_name("x.sealed", is_dir=True) == "")
check("имя: длиннее 255", disk.check_new_name("я" * 256, is_dir=False) != "")
check("имя: полный путь длиннее 259", disk.check_new_name("я" * 200, is_dir=False,
                                                          rel="/".join(["я" * 40] * 2)) != "")
check("имя: обычное с кириллицей, цифрами, скобками — годится",
      disk.check_new_name("Схема (черновик) v2", is_dir=False) == "" and
      disk.check_new_name("Проект 2026", is_dir=True) == "")
check("имя: с эмодзи — годится", disk.check_new_name("заметка 👍.md", is_dir=False) == "")

# ---------------------------------------------------------------- обычный файл
(ROOT / "схема (черновик).drawio").write_text("<mxfile/>", encoding="utf-8")
r = rn("схема (черновик).drawio", "серконс схема")
check("файл: 204 + редирект в листинг", r.status_code == 204 and redirect_of(r) == "/disk")
check("файл: переименован на диске", names() == ["серконс схема"])
check("файл: содержимое не тронуто", (ROOT / "серконс схема").read_text(encoding="utf-8") == "<mxfile/>")
check("файл: старый адрес — 404", c.get("/disk/view/" + "схема (черновик).drawio").status_code == 404)
check("файл: новый адрес открывается", c.get("/disk/view/серконс схема").status_code == 200)

r = rn("серконс схема", "серконс схема", back="view/серконс схема")
check("файл: то же имя → просто редирект на просмотр",
      r.status_code == 204 and redirect_of(r) == "/disk/view/%D1%81%D0%B5%D1%80%D0%BA%D0%BE%D0%BD%D1%81%20%D1%81%D1%85%D0%B5%D0%BC%D0%B0")

r = rn("серконс схема", "серконс схема.drawio", back="view/серконс схема")
check("файл: со страницы просмотра → редирект на новый адрес",
      r.status_code == 204 and redirect_of(r).startswith("/disk/view/") and "drawio" in redirect_of(r))

# ---------------------------------------------------------------- обычная папка и конфликты
(ROOT / "Работа").mkdir()
(ROOT / "Работа" / "внутри.md").write_text("x", encoding="utf-8")
r = rn("Работа", "Клиенты")
check("папка: редирект в саму папку", r.status_code == 204 and redirect_of(r) == "/disk/%D0%9A%D0%BB%D0%B8%D0%B5%D0%BD%D1%82%D1%8B")
check("папка: переименована, содержимое на месте",
      (ROOT / "Клиенты" / "внутри.md").is_file() and not (ROOT / "Работа").exists())

r = rn("Клиенты", "серконс схема.drawio")
check("конфликт: файл с таким именем уже есть", "уже есть" in r.text)
check("конфликт: ничего не изменилось", (ROOT / "Клиенты" / "внутри.md").is_file())

r = rn("Клиенты", "КЛИЕНТЫ")
check("смена только регистра разрешена", r.status_code == 204 and "КЛИЕНТЫ" in names())

r = rn("КЛИЕНТЫ", "con.txt")
check("служебное имя → ошибка в #msg", "служебное имя Windows" in r.text)
# Слеш и пробельное имя через HTTP не проверить: starlette декодирует 'а/б' как файл, а
# data={"path": ""} и "   " считает отсутствующим полем (422/404) — браузер шлёт multipart,
# там путь корня тоже обязателен (проверено вживую дальше). Правила имени — юнит-тесты выше.
# Защита от подпапок в маршруте: разделитель режется sanitize_name ещё до проверки.
check("маршрут: слеш в имени превращается в плоское имя (sanitize_name)", disk.sanitize_name("а/б") == "б")
# на корне: пустое имя → «Дайте имя», а не «Корень диска» (пустой path="." в разметке корня)
r = c.post("/disk/rename", data={"path": ".", "name": "  ", "back": ""})
check("корень: пустое имя → «Дайте имя»", "Дайте имя" in r.text)
r = c.post("/disk/rename", data={"path": ".", "name": "<b>x</b>", "back": ""})
check("корень: HTML в имени → ошибка символов", "нельзя использовать" in r.text)
r = rn("", "Новый корень")   # = path "." — корень
check("корень диска переименовать нельзя", "Корень диска" in r.text)
r = rn("нет-такого", "что-то")
check("нет объекта → 404", r.status_code == 404)

# занятость: подменяем Path.rename — как будто файл открыт в Word
orig_rename = Path.rename


def busy(self, target):
    raise PermissionError(13, "файл занят")


Path.rename = busy
try:
    r = rn("серконс схема.drawio", "занятый")
finally:
    Path.rename = orig_rename
check("занято → понятное сообщение", "занят" in r.text)
check("занято → имя на диске прежнее", (ROOT / "серконс схема.drawio").is_file())

# сообщение об ошибке встаёт в #msg и не ломает форму (fetch-ответ HTML)
check("ошибка — HTML-разметка для #msg", r.text.strip().startswith("<") and "<" in r.text)

# ---------------------------------------------------------------- сейф: стабы и внутренние объекты
c.post("/disk/vault/setup", data={"pw1": PW, "pw2": PW, "next": "/disk"})
(ROOT / "секрет.md").write_text("СЕКРЕТ", encoding="utf-8")
(ROOT / "Папка").mkdir()
(ROOT / "Папка" / "внутри.txt").write_text("внутри", encoding="utf-8")
(ROOT / "Папка" / "под").mkdir()
(ROOT / "Папка" / "под" / "глубоко.md").write_text("глубоко", encoding="utf-8")
c.get("/disk/vault/protect", params={"path": "секрет.md", "back": "/disk"})
c.get("/disk/vault/protect", params={"path": "Папка", "back": "/disk"})
check("стабы на диске", (ROOT / "секрет.md.sealed").is_file() and (ROOT / "Папка" / vault.MARKER).is_file())

# стаб-файл
file_uuid = disk.stub_file_uuid(ROOT / "секрет.md.sealed")
r = rn("секрет.md", "тайна.md", back="view/секрет.md")
check("стаб-файл: редирект на новый просмотр", r.status_code == 204 and redirect_of(r) == "/disk/view/%D1%82%D0%B0%D0%B9%D0%BD%D0%B0.md")
check("стаб-файл: артефакт переименован, старый исчез",
      (ROOT / "тайна.md.sealed").is_file() and not (ROOT / "секрет.md.sealed").exists())
check("стаб-файл: uuid тот же", disk.stub_file_uuid(ROOT / "тайна.md.sealed") == file_uuid)
check("стаб-файл: имя в листинге", "тайна.md" in c.get("/disk").text)
check("стаб-файл: содержимое читается по новому адресу", c.get("/disk/raw/тайна.md").content == "СЕКРЕТ".encode())

# стаб-файл: конфликт с обычным файлом с «чистым» именем
(ROOT / "занято.pdf").write_text("x", encoding="utf-8")
r = rn("тайна.md", "занято.pdf")
check("стаб-файл: имя занято обычным файлом → отказ", "уже есть" in r.text)
check("стаб-файл: отказ ничего не тронул", (ROOT / "тайна.md.sealed").is_file() and (ROOT / "занято.pdf").is_file())

# стаб-папка
folder_uuid = disk.stub_uuid_of(ROOT / "Папка")
r = rn("Папка", "Материалы")
check("стаб-папка: редирект в новую папку", r.status_code == 204 and redirect_of(r) == "/disk/%D0%9C%D0%B0%D1%82%D0%B5%D1%80%D0%B8%D0%B0%D0%BB%D1%8B")
check("стаб-папка: папка на диске переименована", (ROOT / "Материалы").is_dir() and not (ROOT / "Папка").exists())
check("стаб-папка: маркер с тем же uuid", disk.stub_uuid_of(ROOT / "Материалы") == folder_uuid)
check("стаб-папка: имя корня в индексе", vault.root(folder_uuid)["name"] == "Материалы")
check("стаб-папка: содержимое в сейфе на месте",
      c.get("/disk/Материалы/под/глубоко.md").status_code == 200)

# внутри открытого сейфа
r = rn("Материалы/внутри.txt", "документ.txt")
check("в сейфе: файл переименован (редирект в листинг)", r.status_code == 204 and redirect_of(r) == "/disk/%D0%9C%D0%B0%D1%82%D0%B5%D1%80%D0%B8%D0%B0%D0%BB%D1%8B")
node = vault.find(vault.root(folder_uuid), ["документ.txt"])
check("в сейфе: узел с новым ключом, блоб честный", node is not None and vault.read_file(node) == "внутри".encode())
check("в сейфе: старый ключ исчез", vault.find(vault.root(folder_uuid), ["внутри.txt"]) is None)

r = rn("Материалы/под", "Подпапка")
check("в сейфе: папка", r.status_code == 204 and redirect_of(r) == "/disk/%D0%9C%D0%B0%D1%82%D0%B5%D1%80%D0%B8%D0%B0%D0%BB%D1%8B/%D0%9F%D0%BE%D0%B4%D0%BF%D0%B0%D0%BF%D0%BA%D0%B0")
check("в сейфе: вложенный файл доступен по новому пути",
      c.get("/disk/Материалы/Подпапка/глубоко.md").status_code == 200)

r = rn("Материалы/документ.txt", "документ.txt")
check("в сейфе: то же имя → редирект", r.status_code == 204)

r = rn("тайна.md", "документ.txt")
check("конфликт между зонами (в сейфе есть документ.txt) — не в той папке, значит можно",
      r.status_code == 204)

# ---------------------------------------------------------------- закрытый сейф
vault.lock()
r = rn("Материалы", "Закрыто")
check("закрытый сейф: стаб не переименовать", "Сейф закрыт" in r.text)
check("закрытый сейф: артефакт на месте", (ROOT / "Материалы").is_dir())
vault.unlock(PW)
r = rn("Материалы/Подпапка/глубоко.md", "новое-имя.md", back="view/Материалы/Подпапка/глубоко.md")
check("сейф снова открыт: переименование работает",
      r.status_code == 204 and redirect_of(r) == "/disk/view/" + quote("Материалы/Подпапка/новое-имя.md", safe="/"))
check("сейф: новый адрес действительно открывается",
      c.get("/disk/view/" + quote("Материалы/Подпапка/новое-имя.md", safe="/")).status_code == 200)

# ---------------------------------------------------------------- итог
failed = [name for name, ok in CHECKS if not ok]
print(f"\n{len(CHECKS) - len(failed)}/{len(CHECKS)} ok")
if failed:
    print("FAILURES:")
    for name in failed:
        print("  -", name)
sys.exit(1 if failed else 0)
