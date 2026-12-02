"""Книга рецептов: справочник продуктов и рецепты с расчётом веса, калорийности и БЖУ.

Данные — SPACE_DATA/recipes/recipes.sqlite + photos/. Сид ходовых продуктов
(ккал/Б/Ж/У на 100 г, жидкости — на 100 мл, штучные — вес штуки) зашит в репо как
пересобираемый кеш products_seed.json и копируется в базу при первом запуске.

Рецепт — название, категория, порции, готовый вес, заметка, фото и строки-ингредиенты
(продукт, количество, единица, примечание, «можно без»). Единицы: г, мл, шт (через вес
штуки продукта), «щепотка» и «по вкусу» — законные единицы, в расчёт калорийности не
входят. Продукт без цифр даёт строку «без расчёта», суммы считаются по остальному.

Подбор по ингредиентам: что приготовить из того, что есть (галочки в карточке «Остатки»),
ранжирование по покрытию, бейдж «докупить».
"""
from __future__ import annotations

import difflib
import json
import re
import secrets
import sqlite3
import threading
import unicodedata
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Iterator

import space_config as cfg
import space_llm
import settings_store

HERE = Path(__file__).resolve().parent
SCHEMA_VERSION = 1
DB_PATH = cfg.data_dir("recipes") / "recipes.sqlite"
PHOTOS_DIR = cfg.data_dir("recipes", "photos")
SEED_PATH = HERE / "products_seed.json"

UNITS = {"g": "г", "ml": "мл", "pc": "шт", "pinch": "щепотка", "taste": "по вкусу"}
NON_NUTRITION_UNITS = {"pinch", "taste"}   # щепотка/по вкусу: законные единицы, из калорийности исключаются
FUZZY_MIN = 0.85      # «капустка» -> «Капуста белокочанная»
FUZZY_LEN = 0.7       # и близкая длина: «сырок» -> «сыр» не подходит (3/5 < 0.7), это другой продукт
DEFAULT_CATEGORIES = ["Супы", "Салаты", "Основное", "Выпечка", "Завтраки",
                      "Соусы", "Заготовки", "Напитки", "Другое"]

_db_lock = threading.Lock()


# ---------------------------------------------------------------- база

@contextmanager
def db() -> Iterator[sqlite3.Connection]:
    con = sqlite3.connect(DB_PATH, timeout=10)
    con.row_factory = sqlite3.Row
    try:
        yield con
        con.commit()
    finally:
        con.close()


def init_db() -> None:
    with _db_lock, db() as con:
        if con.execute("PRAGMA user_version").fetchone()[0] < SCHEMA_VERSION:
            con.executescript((HERE / "schema.sql").read_text(encoding="utf-8"))
    _seed()


def _seed() -> None:
    """Первый запуск: сид-каш продуктов из репо копируется в базу пользователя.
    Дальше справочник правит только пользователь — пересборка сида его не трогает."""
    with db() as con:
        if con.execute("SELECT count(*) FROM categories").fetchone()[0] == 0:
            for i, name in enumerate(DEFAULT_CATEGORIES):
                con.execute("INSERT OR IGNORE INTO categories(name, ord) VALUES (?,?)", (name, i))
        if con.execute("SELECT count(*) FROM products").fetchone()[0]:
            return
        for p in json.loads(SEED_PATH.read_text(encoding="utf-8")):
            cur = con.execute("""
                INSERT INTO products(name, name_key, kcal, protein, fat, carb, basis, piece_g,
                                     group_name, note, origin, created_at)
                VALUES (?,?,?,?,?,?,?,?,?,?, 'seed', ?)""",
                (p["name"], name_key(p["name"]), p.get("kcal"), p.get("protein"), p.get("fat"),
                 p.get("carb"), p.get("basis", "g"), p.get("piece_g"), p.get("group"),
                 p.get("note"), now()))
            for alias in p.get("aliases", []):
                key = name_key(alias)
                if key and key != name_key(p["name"]):
                    con.execute("INSERT OR IGNORE INTO product_aliases(alias_key, product_id, alias) VALUES (?,?,?)",
                                (key, cur.lastrowid, alias.strip()))


def now() -> str:
    return datetime.now().isoformat(timespec="seconds")


# ---------------------------------------------------------------- текст

def clean(text: str) -> str:
    text = unicodedata.normalize("NFKC", text or "")
    return re.sub(r"\s+", " ", text).strip()


def name_key(text: str | None) -> str:
    """Ключ сравнения: нижний регистр, ё=е, без пунктуации, одинарные пробелы."""
    t = clean(text or "").lower().replace("ё", "е")
    t = re.sub(r"[^\w\s]", " ", t)
    return re.sub(r"\s+", " ", t).strip()


def fmt_qty(value) -> str:
    if value is None:
        return ""
    return f"{round(float(value), 2):g}"


# ---------------------------------------------------------------- продукты

def products(q: str = "") -> list[dict]:
    sql = """SELECT p.*, (SELECT count(*) FROM recipe_items i WHERE i.product_id = p.id) AS used
             FROM products p"""
    params: list = []
    if q:
        sql += " WHERE p.name_key LIKE ? OR p.group_name LIKE ?"
        params += [f"%{name_key(q)}%", f"%{clean(q)}%"]
    sql += " ORDER BY p.group_name, p.name"
    with db() as con:
        return [dict(r) for r in con.execute(sql, params).fetchall()]


def products_all() -> list[dict]:
    """Все продукты и алиасы — для автокомплита строк рецепта."""
    out = []
    with db() as con:
        for r in con.execute("SELECT id, name FROM products ORDER BY name"):
            out.append({"id": r["id"], "name": r["name"]})
        for r in con.execute("SELECT product_id, alias FROM product_aliases ORDER BY alias"):
            out.append({"id": r["product_id"], "name": r["alias"]})
    return out


def product(pid: int) -> dict | None:
    with db() as con:
        r = con.execute("SELECT * FROM products WHERE id = ?", (pid,)).fetchone()
        if not r:
            return None
        item = dict(r)
        item["aliases"] = [a["alias"] for a in con.execute(
            "SELECT alias FROM product_aliases WHERE product_id = ? ORDER BY alias", (pid,))]
        item["used_in"] = [dict(x) for x in con.execute("""
            SELECT r.id, r.name FROM recipe_items i JOIN recipes r ON r.id = i.recipe_id
            WHERE i.product_id = ? GROUP BY r.id ORDER BY r.name""", (pid,))]
    return item


def product_find(name: str) -> dict | None:
    """Точное имя или алиас."""
    key = name_key(name)
    if not key:
        return None
    with db() as con:
        r = con.execute("SELECT * FROM products WHERE name_key = ?", (key,)).fetchone()
        if r is None:
            r = con.execute("""
                SELECT p.* FROM product_aliases a JOIN products p ON p.id = a.product_id
                WHERE a.alias_key = ?""", (key,)).fetchone()
    return dict(r) if r else None


def product_fuzzy(name: str) -> dict | None:
    """Близкое имя: «помидорка» -> «Помидор». Сравниваем с полным именем, его словами
    («капустка» живёт в «Капуста белокочанная») и алиасами. Короткие слова (<4 букв) не
    участвуют, а близкая длина обязательна: «сырок» не станет «сыром» — это другой продукт.
    При равенстве побеждает канонический продукт — с более коротким именем и большим числом
    своих алиасов."""
    key = name_key(name)
    if len(key) < 3:
        return None
    with db() as con:
        rows = con.execute("SELECT * FROM products").fetchall()
        aliases: dict[int, list[str]] = {}
        for a in con.execute("SELECT product_id, alias_key FROM product_aliases"):
            aliases.setdefault(a["product_id"], []).append(a["alias_key"])

    def score(candidates: list[str]) -> float:
        best = 0.0
        for cand in candidates:
            if not cand:
                continue
            for variant in (key, " ".join(sorted(key.split()))):   # «цветная капуста» = «Капуста цветная»
                if min(len(variant), len(cand)) / max(len(variant), len(cand)) < FUZZY_LEN:
                    continue
                best = max(best, difflib.SequenceMatcher(None, variant, cand).ratio())
        return best

    top: list[tuple[float, dict]] = []
    for r in rows:
        words = [w for w in r["name_key"].split() if len(w) >= 4]
        sorted_key = " ".join(sorted(r["name_key"].split()))
        s = score([r["name_key"], sorted_key, *words, *aliases.get(r["id"], [])])
        if s < FUZZY_MIN:
            continue
        top.append((s, dict(r)))
    if not top:
        return None
    best = max(s for s, _ in top)
    winners = [p for s, p in top if s == best]
    winners.sort(key=lambda p: (len(p["name_key"]), -len(aliases.get(p["id"], [])), p["id"]))
    return winners[0]


def product_lookup(name: str) -> tuple[dict | None, str]:
    """Кто такой продукт — без записи в базу: (продукт, 'ok'|'fuzzy') или (None, 'new').
    Используется в форме рецепта, чтобы сразу показать калорийность и отметить новое имя."""
    name = clean(name)
    if not name:
        return None, "new"
    p = product_find(name)
    if p:
        return p, "ok"
    p = product_fuzzy(name)
    return (p, "fuzzy") if p else (None, "new")


def product_resolve(name: str, quick: dict | None = None) -> tuple[dict, str]:
    """Продукт строки рецепта: точное имя/алиас, близкое имя (запоминаем алиасом) или новый.
    quick — цифры нового продукта (с этикетки), без них продукт создаётся «без расчёта»."""
    name = clean(name)
    p, match = product_lookup(name)
    if match == "ok":
        return p, "ok"
    if match == "fuzzy":
        alias_add(p["id"], name)
        return p, "fuzzy"
    return product_create(name, origin="auto", **(quick or {})), "created"


def product_create(name: str, kcal=None, protein=None, fat=None, carb=None, basis: str = "g",
                   piece_g=None, group_name: str = "", note: str = "", origin: str = "user") -> dict:
    name = clean(name)
    if not name:
        raise ValueError("пустое название продукта")
    with db() as con:
        if con.execute("SELECT 1 FROM products WHERE name_key = ?", (name_key(name),)).fetchone():
            raise ValueError(f"продукт «{name}» уже есть")
        cur = con.execute("""
            INSERT INTO products(name, name_key, kcal, protein, fat, carb, basis, piece_g,
                                 group_name, note, origin, created_at)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
            (name, name_key(name), _num(kcal), _num(protein), _num(fat), _num(carb),
             basis if basis in ("g", "ml") else "g", _num(piece_g), clean(group_name), clean(note),
             origin, now()))
        pid = cur.lastrowid
    return product(pid)


def product_update(pid: int, **fields) -> dict:
    allowed = {"name", "kcal", "protein", "fat", "carb", "basis", "piece_g", "group_name", "note"}
    sets, params = [], []
    for key, value in fields.items():
        if key not in allowed:
            continue
        if key == "name":
            value = clean(value)
            if not value:
                raise ValueError("пустое название продукта")
        elif key == "basis":
            value = value if value in ("g", "ml") else "g"
        elif key in ("kcal", "protein", "fat", "carb", "piece_g"):
            value = _num(value)
        else:
            value = clean(value)
        sets.append(f"{key} = ?")
        params.append(value)
    if not sets:
        return product(pid)
    if "name" in fields:
        sets.append("name_key = ?")
        params.append(name_key(fields["name"]))
    sets.append("updated_at = ?")
    params.append(now())
    params.append(pid)
    with db() as con:
        cur = con.execute(f"UPDATE products SET {', '.join(sets)} WHERE id = ?", params)
        if not cur.rowcount:
            raise ValueError("продукт не найден")
    return product(pid)


def product_delete(pid: int) -> None:
    with db() as con:
        used = con.execute("SELECT count(*) FROM recipe_items WHERE product_id = ?", (pid,)).fetchone()[0]
        if used:
            raise ValueError(f"продукт используется в {used} рецептах — сначала убери его оттуда")
        cur = con.execute("DELETE FROM products WHERE id = ?", (pid,))
        if not cur.rowcount:
            raise ValueError("продукт не найден")


def alias_add(pid: int, alias: str) -> bool:
    alias = clean(alias)
    if not alias:
        return False
    key = name_key(alias)
    with db() as con:
        if con.execute("SELECT 1 FROM products WHERE name_key = ?", (key,)).fetchone():
            return False                                     # имя занято продуктом
        cur = con.execute("INSERT OR IGNORE INTO product_aliases(alias_key, product_id, alias) VALUES (?,?,?)",
                          (key, pid, alias))
    return bool(cur.rowcount)


def alias_remove(alias_key: str) -> None:
    with db() as con:
        con.execute("DELETE FROM product_aliases WHERE alias_key = ?", (name_key(alias_key),))


def _num(value):
    try:
        return float(value) if value not in (None, "") else None
    except (TypeError, ValueError):
        return None


# ---------------------------------------------------------------- категории

def categories() -> list[dict]:
    with db() as con:
        return [dict(r) for r in con.execute("""
            SELECT c.*, (SELECT count(*) FROM recipes r WHERE r.category_id = c.id) AS n
            FROM categories c ORDER BY c.ord, c.name""")]


def category_ensure(name: str) -> int | None:
    name = clean(name)
    if not name:
        return None
    with db() as con:
        r = con.execute("SELECT id FROM categories WHERE name = ?", (name,)).fetchone()
        if r:
            return r["id"]
        cur = con.execute("INSERT INTO categories(name, ord) VALUES (?,?)", (name, 100))
        return cur.lastrowid


# ---------------------------------------------------------------- расчёт строки

def _item_view(row, scale: float = 1.0) -> dict:
    """Вес строки и её вклад в калорийность. no_calc: 'по вкусу' (законно) или 'без расчёта'/'нет веса штуки'."""
    unit = row["unit"] or "g"
    qty = (row["qty"] or 0) * scale
    qty_text = (UNITS[unit] if unit in NON_NUTRITION_UNITS       # «по вкусу», а не «0 по вкусу»
                else f"{fmt_qty(qty)} {UNITS.get(unit, unit)}".strip())
    view = {
        "product_id": row["product_id"], "name": row["product_name"],
        "qty": qty, "unit": unit, "unit_label": UNITS.get(unit, unit),
        "qty_text": qty_text,
        "note": row["note"], "optional": bool(row["optional"]),
        "weight_g": None, "kcal": None, "protein": None, "fat": None, "carb": None,
        "no_calc": None, "no_calc_kind": None,
    }
    if unit in NON_NUTRITION_UNITS:
        view["no_calc"], view["no_calc_kind"] = UNITS[unit], "taste"
        return view
    if unit == "pc":
        if not row["piece_g"]:
            view["no_calc"], view["no_calc_kind"] = "нет веса штуки", "missing"
            return view
        weight = qty * row["piece_g"]
    else:                       # г и мл считаются 1:1 (жидкости — цифры на 100 мл)
        weight = qty
    view["weight_g"] = weight
    if row["kcal"] is None:
        view["no_calc"], view["no_calc_kind"] = "без расчёта", "missing"
        return view
    view["kcal"] = weight * row["kcal"] / 100
    view["protein"] = weight * (row["protein"] or 0) / 100
    view["fat"] = weight * (row["fat"] or 0) / 100
    view["carb"] = weight * (row["carb"] or 0) / 100
    return view


def _totals(views: list[dict], portions: int, output_g, scale: float = 1.0) -> dict:
    weight = sum(v["weight_g"] or 0 for v in views)
    kcal = sum(v["kcal"] or 0 for v in views)
    protein = sum(v["protein"] or 0 for v in views)
    fat = sum(v["fat"] or 0 for v in views)
    carb = sum(v["carb"] or 0 for v in views)
    missing = sum(1 for v in views if v["no_calc_kind"] == "missing")
    base = ((output_g or 0) * scale) if output_g else weight
    per = portions or 1
    return {
        "weight": weight, "output_g": (output_g or 0) * scale if output_g else None,
        "kcal": kcal, "protein": protein, "fat": fat, "carb": carb,
        "missing": missing, "base": base,
        "per100_kcal": kcal / base * 100 if base else None,
        "per_serving": {"kcal": kcal / per, "protein": protein / per, "fat": fat / per, "carb": carb / per},
    }


def items_view(items: list[dict], scale: float = 1.0) -> list[dict]:
    return [_item_view(i, scale) for i in items]


def totals(views: list[dict], portions: int, output_g, scale: float = 1.0) -> dict:
    return _totals(views, portions, output_g, scale)


# ---------------------------------------------------------------- рецепты

_ITEMS_SQL = """
    SELECT i.*, p.name AS product_name, p.kcal, p.protein, p.fat, p.carb, p.basis, p.piece_g
    FROM recipe_items i JOIN products p ON p.id = i.product_id"""


def _load_items(con: sqlite3.Connection, recipe_ids: list[int]) -> dict[int, list[dict]]:
    if not recipe_ids:
        return {}
    marks = ",".join("?" * len(recipe_ids))
    out: dict[int, list[dict]] = {}
    for r in con.execute(f"{_ITEMS_SQL} WHERE i.recipe_id IN ({marks}) ORDER BY i.ord", recipe_ids):
        out.setdefault(r["recipe_id"], []).append(dict(r))
    return out


def recipes(q: str = "", category_id: int | None = None, sort: str = "name") -> list[dict]:
    sql = ("SELECT r.*, c.name AS category,"
           " (SELECT count(*) FROM cooked_log cl WHERE cl.recipe_id = r.id) AS cooked_n,"
           " (SELECT max(cooked_at) FROM cooked_log cl WHERE cl.recipe_id = r.id) AS cooked_last"
           " FROM recipes r LEFT JOIN categories c ON c.id = r.category_id")
    where, params = [], []
    if q:
        where.append("(r.name LIKE ? OR r.note LIKE ? OR EXISTS (SELECT 1 FROM recipe_items i "
                     "JOIN products p ON p.id = i.product_id WHERE i.recipe_id = r.id AND p.name LIKE ?))")
        params += [f"%{q}%"] * 3
    if category_id:
        where.append("r.category_id = ?")
        params.append(category_id)
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += {"name": " ORDER BY r.name", "added": " ORDER BY r.created_at DESC, r.id DESC",
            "cooked": " ORDER BY cooked_last IS NOT NULL, cooked_last ASC"}[sort]
    with db() as con:
        rows = [dict(r) for r in con.execute(sql, params)]
        items = _load_items(con, [r["id"] for r in rows])
    out = []
    for r in rows:
        views = [_item_view(i) for i in items.get(r["id"], [])]
        r["items"] = views
        r["totals"] = _totals(views, r["portions"], r["output_g"])
        out.append(r)
    return out


def recipe(rid: int, scale: float = 1.0) -> dict | None:
    with db() as con:
        r = con.execute("SELECT r.*, c.name AS category FROM recipes r "
                        "LEFT JOIN categories c ON c.id = r.category_id WHERE r.id = ?", (rid,)).fetchone()
        if not r:
            return None
        item = dict(r)
        rows = con.execute(f"{_ITEMS_SQL} WHERE i.recipe_id = ? ORDER BY i.ord", (rid,)).fetchall()
        cooked = con.execute("SELECT count(*) AS n, max(cooked_at) AS last FROM cooked_log WHERE recipe_id = ?",
                             (rid,)).fetchone()
    views = [_item_view(dict(i), scale) for i in rows]
    item["items"] = views
    item["totals"] = _totals(views, item["portions"], item["output_g"], scale)
    item["cooked_n"], item["cooked_last"] = cooked["n"], cooked["last"]
    return item


def recipe_save(rid: int | None, *, name: str, category: str = "", portions=1, output_g=None,
                note: str = "", items: list[dict], photo: str | None = None,
                remove_photo: bool = False) -> tuple[int, list[str]]:
    """Сохранить рецепт. items: {name, qty, unit, note, optional, kcal, protein, fat, carb, piece_g}.
    Возвращает (id, сообщения): что создано/сопоставлено в справочнике продуктов."""
    name = clean(name)
    if not name:
        raise ValueError("без названия не сохранить")
    rows = [i for i in items if clean(i.get("name") or "")]
    if not rows:
        raise ValueError("добавь хотя бы один ингредиент")
    try:
        portions_i = max(1, int(portions or 1))
    except (TypeError, ValueError):
        portions_i = 1
    output = _num(output_g)
    messages: list[str] = []

    # Справочник — до транзакции рецепта: у product_resolve/category_ensure свои соединения.
    category_id = category_ensure(category)
    resolved: list[tuple[dict, str, dict]] = []
    for i in rows:
        quick = {k: _num(i.get(k)) for k in ("kcal", "protein", "fat", "carb", "piece_g")}
        quick = {k: v for k, v in quick.items() if v is not None}
        p, how = product_resolve(i["name"], quick)
        if how == "fuzzy":
            messages.append(f"«{clean(i['name'])}» — это «{p['name']}», запомнил как алиас")
        elif how == "created":
            messages.append(f"создан продукт «{p['name']}»" + ("" if quick else " без расчёта"))
        unit = i.get("unit") if i.get("unit") in UNITS else "g"
        qty = _num(i.get("qty")) if unit not in NON_NUTRITION_UNITS else None
        if unit not in NON_NUTRITION_UNITS and not qty:
            raise ValueError(f"«{p['name']}»: укажи количество")
        resolved.append((p, unit, {"qty": qty, "note": clean(i.get("note") or ""),
                                   "optional": bool(i.get("optional"))}))

    with db() as con:
        old = con.execute("SELECT photo FROM recipes WHERE id = ?", (rid,)).fetchone() if rid else None
        if rid and not old:
            raise ValueError("рецепт не найден")
        photo_name = photo if photo else (None if remove_photo else (old["photo"] if old else None))
        if rid:
            con.execute("""UPDATE recipes SET name=?, category_id=?, portions=?, output_g=?, note=?,
                           photo=?, updated_at=? WHERE id=?""",
                        (name, category_id, portions_i, output, clean(note),
                         photo_name, now(), rid))
            con.execute("DELETE FROM recipe_items WHERE recipe_id = ?", (rid,))
            new_id = rid
        else:
            cur = con.execute("""INSERT INTO recipes(name, category_id, portions, output_g, note, photo, created_at)
                                 VALUES (?,?,?,?,?,?,?)""",
                              (name, category_id, portions_i, output, clean(note),
                               photo_name, now()))
            new_id = cur.lastrowid

        for ord_, (p, unit, extra) in enumerate(resolved):
            con.execute("""INSERT INTO recipe_items(recipe_id, ord, product_id, qty, unit, note, optional)
                           VALUES (?,?,?,?,?,?,?)""",
                        (new_id, ord_, p["id"], extra["qty"], unit, extra["note"],
                         1 if extra["optional"] else 0))
    return new_id, messages


def recipe_delete(rid: int) -> str | None:
    """Удаляет рецепт и его фото. Возвращает имя удалённого файла фото."""
    with db() as con:
        r = con.execute("SELECT photo FROM recipes WHERE id = ?", (rid,)).fetchone()
        if not r:
            raise ValueError("рецепт не найден")
        con.execute("DELETE FROM recipes WHERE id = ?", (rid,))
    return r["photo"]


def cook(rid: int) -> None:
    with db() as con:
        if not con.execute("SELECT 1 FROM recipes WHERE id = ?", (rid,)).fetchone():
            raise ValueError("рецепт не найден")
        con.execute("INSERT INTO cooked_log(recipe_id, cooked_at) VALUES (?,?)", (rid, now()))


# ---------------------------------------------------------------- фото

PHOTO_EXT = {".jpg": "jpg", ".jpeg": "jpg", ".png": "png", ".webp": "webp", ".gif": "gif"}


def photo_save(content: bytes, filename: str) -> str:
    ext = PHOTO_EXT.get(Path(filename or "").suffix.lower())
    if not ext or not content:
        raise ValueError("нужно изображение: jpg, png, webp или gif")
    name = f"{secrets.token_hex(8)}.{ext}"
    (PHOTOS_DIR / name).write_bytes(content)
    return name


def photo_delete(name: str | None) -> None:
    if name:
        (PHOTOS_DIR / name).unlink(missing_ok=True)


# ---------------------------------------------------------------- подбор по ингредиентам

def pick(product_ids, include_cats=None, exclude_cats=None, only: bool = False) -> list[dict]:
    """Что приготовить из этих продуктов: ранжирование по покрытию, бейдж «докупить».
    Обязательные строки без «по вкусу» — это и есть список покупки; «можно без» не считается."""
    product_ids = {int(p) for p in (product_ids or [])}
    include_cats = {int(c) for c in (include_cats or [])}
    exclude_cats = {int(c) for c in (exclude_cats or [])}
    if not product_ids:
        return []
    with db() as con:
        rows = [dict(r) for r in con.execute(
            "SELECT r.*, c.name AS category FROM recipes r LEFT JOIN categories c ON c.id = r.category_id")]
        items = _load_items(con, [r["id"] for r in rows])
    out = []
    for r in rows:
        if include_cats and r["category_id"] not in include_cats:
            continue
        if exclude_cats and r["category_id"] in exclude_cats:
            continue
        need = [i for i in items.get(r["id"], [])
                if not i["optional"] and (i["unit"] or "g") not in NON_NUTRITION_UNITS]
        matched = [i for i in need if i["product_id"] in product_ids]
        missing = [i for i in need if i["product_id"] not in product_ids]
        if not matched or (only and missing):
            continue
        views = [_item_view(i) for i in items.get(r["id"], [])]
        r.update(matched=len(matched), need=len(need), missing=len(missing),
                 missing_names=[i["product_name"] for i in missing],
                 totals=_totals(views, r["portions"], r["output_g"]))
        out.append(r)
    out.sort(key=lambda r: (-r["matched"], r["missing"], r["name"].lower()))
    return out


# ---------------------------------------------------------------- AI (по образцу фильмов)
# Чекбокс/кнопка — только по явному действию, модель ничего не пишет без подтверждения:
# парсинг заполняет форму («Сохранить» жмёт человек), подсказка цифр — поля нового продукта.

PARSE_SYSTEM = """Ты разбираешь рецепт из свободного текста в структуру. Верни ТОЛЬКО JSON без пояснений:
{
  "name": "название блюда",
  "category": "одна категория: Супы, Салаты, Основное, Выпечка, Завтраки, Соусы, Заготовки, Напитки, Другое",
  "portions": 4,
  "output_g": 1200,
  "note": "приготовление и заметки из текста",
  "items": [
    {"name": "продукт простым именем", "qty": 300, "unit": "g", "note": "", "optional": false}
  ]
}
Единицы unit: "g" (граммы), "ml" (миллилитры), "pc" (штуки), "pinch" (щепотка), "taste" (по вкусу).
Количество qty — только число без единиц; для pinch и taste qty не нужен.
Названия продуктов — общие имена в именительном падеже («куриное филе», «сметана 20%»),
без брендов и пояснений в скобках. optional (можно без) — true только если текст это прямо говорит.
Если поля в тексте нет — не выдумывай, оставь null или не включай."""

NUTRITION_SYSTEM = """Ты подбираешь пищевую ценность продукта. Верни ТОЛЬКО JSON без пояснений:
{"kcal": 0, "protein": 0, "fat": 0, "carb": 0}
Значения — на 100 г продукта (для жидкостей — на 100 мл), классические таблицы химсостава,
средние значения для обычного продукта."""


def parse_text(text: str):
    """Разбор вставленного текста в структуру рецепта — только предложение, без записи."""
    return space_llm.ask_json(PARSE_SYSTEM, clean(text), model=settings_store.get("recipes_model"))


def suggest_nutrition(name: str):
    """Подсказка ккал/БЖУ для нового продукта («предложено ИИ» — в справочник после подтверждения)."""
    return space_llm.ask_json(NUTRITION_SYSTEM, clean(name), model=settings_store.get("recipes_model"))


def stats() -> dict:
    with db() as con:
        return {"recipes": con.execute("SELECT count(*) FROM recipes").fetchone()[0],
                "products": con.execute("SELECT count(*) FROM products").fetchone()[0]}
