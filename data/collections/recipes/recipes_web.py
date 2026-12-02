"""Страницы книги рецептов: галерея, карточка, форма рецепта, справочник продуктов, подбор.

Формы обычные (полная отправка), маленькие действия — fetch-формы с data-target (space.js).
После сохранения рецепта — редирект на карточку, сообщения о новых/сопоставленных
продуктах едут в параметрах m=. Порядок маршрутов важен: литеральные (/products, /pick,
/new) объявляются до /{rid}, иначе они уедут в «карточку» с ошибкой 422.
"""
from __future__ import annotations

from pathlib import Path
from urllib.parse import quote

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response

import recipes
import settings_store
import space_web

HERE = Path(__file__).resolve().parent
templates = space_web.templates(HERE / "templates")
router = APIRouter(prefix="/recipes")

SCALES = [0.5, 1, 2]


def _ctx(request: Request, **kw) -> dict:
    return {"request": request, "section": "personal", "item_id": "recipes", **kw}


def _redirect(url: str, msgs: list[str] | None = None) -> Response:
    tail = "".join(f"&m={quote(m)}" for m in (msgs or []))
    return RedirectResponse((f"{url}?{tail[1:]}" if tail else url), status_code=303)


def _msgs(request: Request) -> list[str]:
    return [m for m in request.query_params.getlist("m") if m]


def _ai_ctx() -> dict:
    """Модель AI для рецептов (парсер текста, подсказка цифр) — видно на страницах раздела
    и меняется отсюда же, отдельно от остальных агентов (см. /settings/ai)."""
    all_models = settings_store.model_presets()
    model = settings_store.get("recipes_model")
    if model not in all_models:
        all_models.append(model)
    grouped: dict[str, list[str]] = {}
    for m in all_models:
        grouped.setdefault(m.split("/", 1)[0], []).append(m)
    return {"ai_model": model, "ai_grouped": grouped}


# ---------------------------------------------------------------- галерея

@router.get("", response_class=HTMLResponse)
def gallery(request: Request, q: str = "", cat: str = "", sort: str = "name"):
    category_id = int(cat) if cat.isdigit() else None
    return templates.TemplateResponse(request, "recipes.html", _ctx(
        request, items=recipes.recipes(q=q, category_id=category_id, sort=sort),
        categories=recipes.categories(), q=q, cat=cat, sort=sort, stats=recipes.stats()))


# ---------------------------------------------------------------- справочник продуктов

@router.get("/products", response_class=HTMLResponse)
def products_page(request: Request, q: str = "", new: int = 0):
    return templates.TemplateResponse(request, "products.html", _ctx(
        request, items=recipes.products(q), q=q, open_new=bool(new), msgs=_msgs(request), **_ai_ctx()))


@router.get("/products/lookup")
def products_lookup(name: str = ""):
    """Кто продукт в строке рецепта: справочник/алиас, близкое имя или новый — и его цифры.
    Форма рецепта опрашивает это при вводе имени: сразу видно калорийность и новые продукты."""
    p, match = recipes.product_lookup(name)
    if not p:
        return JSONResponse({"found": False, "match": "new"})
    return JSONResponse({"found": True, "match": match, "name": p["name"],
                         "kcal": p["kcal"], "protein": p["protein"], "fat": p["fat"],
                         "carb": p["carb"], "piece_g": p["piece_g"], "basis": p["basis"]})


@router.post("/products", response_class=HTMLResponse)
def products_create(request: Request, name: str = Form(""), kcal: str = Form(""), protein: str = Form(""),
                    fat: str = Form(""), carb: str = Form(""), basis: str = Form("g"), piece_g: str = Form(""),
                    group_name: str = Form(""), note: str = Form("")):
    try:
        p = recipes.product_create(name, kcal=kcal or None, protein=protein or None, fat=fat or None,
                                   carb=carb or None, basis=basis, piece_g=piece_g or None,
                                   group_name=group_name, note=note)
    except ValueError as e:
        return templates.TemplateResponse(request, "products.html", _ctx(
            request, items=recipes.products(""), q="", open_new=True, error=str(e), **_ai_ctx()), status_code=400)
    return _redirect("/recipes/products", [f"добавлен продукт «{p['name']}»"])


@router.get("/products/{pid}", response_class=HTMLResponse)
def product_page(request: Request, pid: int):
    p = recipes.product(pid)
    if not p:
        raise HTTPException(404)
    return templates.TemplateResponse(request, "product.html", _ctx(
        request, p=p, error=None, msgs=_msgs(request), **_ai_ctx()))


@router.post("/products/{pid}", response_class=HTMLResponse)
def product_save(request: Request, pid: int, name: str = Form(""), kcal: str = Form(""),
                 protein: str = Form(""), fat: str = Form(""), carb: str = Form(""),
                 basis: str = Form("g"), piece_g: str = Form(""),
                 group_name: str = Form(""), note: str = Form("")):
    try:
        recipes.product_update(pid, name=name, kcal=kcal, protein=protein, fat=fat, carb=carb,
                               basis=basis, piece_g=piece_g, group_name=group_name, note=note)
    except ValueError as e:
        return templates.TemplateResponse(request, "product.html", _ctx(
            request, p=recipes.product(pid), error=str(e), **_ai_ctx()), status_code=400)
    return _redirect(f"/recipes/products/{pid}", ["сохранено"])


@router.post("/products/{pid}/delete")
def product_delete(pid: int):
    try:
        recipes.product_delete(pid)
    except ValueError as e:
        raise HTTPException(400, str(e))
    return _redirect("/recipes/products", ["продукт удалён"])


@router.post("/products/{pid}/alias", response_class=HTMLResponse)
def product_alias_add(request: Request, pid: int, alias: str = Form("")):
    if not recipes.alias_add(pid, alias):
        return HTMLResponse('<p class="hint">Такое имя уже занято.</p>')
    return templates.TemplateResponse(request, "_aliases.html", _ctx(request, p=recipes.product(pid)))


@router.post("/alias/remove", response_class=HTMLResponse)
def product_alias_remove(request: Request, key: str = Form(""), pid: int = Form(0)):
    recipes.alias_remove(key)
    return templates.TemplateResponse(request, "_aliases.html", _ctx(request, p=recipes.product(pid)))


# ---------------------------------------------------------------- подбор по ингредиентам

def _parse_cats(value: str) -> tuple[set[int], set[int]]:
    include, exclude = set(), set()
    for token in (value or "").split(","):
        token = token.strip()
        if token.startswith("+") and token[1:].isdigit():
            include.add(int(token[1:]))
        elif token.startswith("-") and token[1:].isdigit():
            exclude.add(int(token[1:]))
    return include, exclude


def _cats_value(include: set[int], exclude: set[int]) -> str:
    return ",".join([*(f"+{c}" for c in sorted(include)), *(f"-{c}" for c in sorted(exclude))])


@router.get("/pick", response_class=HTMLResponse)
def pick_page(request: Request, ing: str = "", cat: str = "", only: int = 0):
    chunks = request.query_params.getlist("ing")            # и «1,2», и повторяющиеся ing= из чекбоксов
    ids = [int(x) for chunk in chunks for x in chunk.split(",") if x.strip().isdigit()]
    include, exclude = _parse_cats(cat)
    chosen = [p for p in (recipes.product(pid) for pid in ids) if p]
    results = recipes.pick(ids, include, exclude, bool(only))
    ing_value = ",".join(str(i) for i in ids)
    # чип категории: выкл -> включить -> исключить -> выкл
    chips = []
    for c in recipes.categories():
        state = "inc" if c["id"] in include else "exc" if c["id"] in exclude else "off"
        inc, exc = set(include), set(exclude)
        if state == "off":
            inc.add(c["id"])
        elif state == "inc":
            inc.discard(c["id"])
            exc.add(c["id"])
        else:
            exc.discard(c["id"])
        chips.append({**c, "state": state,
                      "href": f"/recipes/pick?ing={ing_value}&cat={_cats_value(inc, exc)}&only={only}"})
    return templates.TemplateResponse(request, "pick.html", _ctx(
        request, results=results, chosen=chosen, chosen_ids=set(ids), ing=ing_value, cat=cat, only=only,
        chips=chips, products=recipes.products()))


# ---------------------------------------------------------------- форма рецепта

def _empty_form() -> dict:
    return {"name": "", "category": "", "portions": "2", "output_g": "", "note": "",
            "rows": [_empty_item() for _ in range(3)], "photo": None}


def _empty_item() -> dict:
    return {"name": "", "qty": "", "unit": "g", "note": "", "optional": False,
            "kcal": "", "protein": "", "fat": "", "carb": "", "piece_g": ""}


def _form_from_recipe(r: dict) -> dict:
    items = [{"name": i["name"], "qty": recipes.fmt_qty(i["qty"]), "unit": i["unit"],
              "note": i["note"] or "", "optional": i["optional"],
              "kcal": "", "protein": "", "fat": "", "carb": "", "piece_g": ""}
             for i in r["items"]] or _empty_form()["rows"]
    return {"name": r["name"], "category": r["category"] or "", "portions": str(r["portions"]),
            "output_g": recipes.fmt_qty(r["output_g"]), "note": r["note"] or "",
            "photo": r["photo"], "rows": items}


def _form_from_post(form) -> tuple[dict, list[dict]]:
    names = form.getlist("i_name")
    cols = {k: form.getlist(k) for k in ("i_qty", "i_unit", "i_note", "i_opt", "i_kcal",
                                         "i_protein", "i_fat", "i_carb", "i_piece")}
    items = []
    for idx in range(len(names)):
        def get(key):
            return cols[key][idx] if idx < len(cols[key]) else ""
        items.append({"name": names[idx], "qty": get("i_qty"), "unit": get("i_unit") or "g",
                      "note": get("i_note"), "optional": get("i_opt") == "1",
                      "kcal": get("i_kcal"), "protein": get("i_protein"), "fat": get("i_fat"),
                      "carb": get("i_carb"), "piece_g": get("i_piece")})
    view = {"name": str(form.get("name") or ""),
            "category": str(form.get("category_custom") or form.get("category") or ""),
            "portions": str(form.get("portions") or "1"),
            "output_g": str(form.get("output_g") or ""), "note": str(form.get("note") or ""),
            "photo": None, "rows": items}
    return view, items


async def _save(request: Request, rid: int | None) -> Response:
    form = await request.form()
    view, items = _form_from_post(form)
    try:
        photo_name = None
        photo_file = form.get("photo")
        if photo_file is not None and hasattr(photo_file, "read"):
            content = await photo_file.read()
            if content:
                photo_name = recipes.photo_save(content, photo_file.filename)
        old_photo = (recipes.recipe(rid) or {}).get("photo") if rid else None
        new_id, msgs = recipes.recipe_save(
            rid, name=view["name"], category=view["category"],
            portions=view["portions"], output_g=view["output_g"] or None, note=view["note"],
            items=items, photo=photo_name, remove_photo=form.get("photo_remove") == "1")
        if photo_name and old_photo:
            recipes.photo_delete(old_photo)
        return _redirect(f"/recipes/{new_id}", msgs)
    except ValueError as e:                       # форма не теряется: вернём введённое
        view["photo"] = (recipes.recipe(rid) or {}).get("photo") if rid else None
        return templates.TemplateResponse(request, "recipe_form.html",
                                          _form_ctx(request, view, str(e), rid), status_code=400)


def _form_ctx(request: Request, form: dict, error: str | None, rid: int | None = None,
              ai_note: str | None = None) -> dict:
    return _ctx(request, form=form, categories=recipes.categories(), error=error,
                rid=rid, products=recipes.products_all(), ai_note=ai_note, **_ai_ctx())


def _form_from_parsed(data: dict) -> dict:
    """Структура модели -> поля формы: человек проверяет и жмёт «Сохранить», ничего не пишется само."""
    rows = []
    for it in (data.get("items") or []):
        if not isinstance(it, dict):
            continue
        unit = it.get("unit") if it.get("unit") in recipes.UNITS else "g"
        rows.append({"name": str(it.get("name") or "").strip(),
                     "qty": recipes.fmt_qty(it.get("qty")) if unit not in recipes.NON_NUTRITION_UNITS else "",
                     "unit": unit, "note": str(it.get("note") or ""),
                     "optional": bool(it.get("optional")),
                     "kcal": "", "protein": "", "fat": "", "carb": "", "piece_g": ""})
    rows = [r for r in rows if r["name"]] or _empty_form()["rows"]
    portions = recipes._num(data.get("portions"))
    return {"name": str(data.get("name") or "").strip(),
            "category": str(data.get("category") or "").strip(),
            "portions": str(max(1, int(portions or 1))),
            "output_g": recipes.fmt_qty(data.get("output_g")),
            "note": str(data.get("note") or "").strip(), "photo": None, "rows": rows}


@router.post("/ai/parse", response_class=HTMLResponse)
async def ai_parse(request: Request):
    """Вставленный текст -> поля формы рецепта (AI, по образцу фильмов: только по кнопке,
    результат показывается на проверку, сохранение — руками)."""
    form = await request.form()
    text = str(form.get("text") or "").strip()
    if not text:
        return templates.TemplateResponse(request, "recipe_form.html", _form_ctx(
            request, _empty_form(), "Вставь текст рецепта"), status_code=400)
    res = recipes.parse_text(text)
    if not res.data:
        return templates.TemplateResponse(request, "recipe_form.html", _form_ctx(
            request, _empty_form(), f"Модель не разобрала текст: {res.error or 'пустой ответ'}"),
            status_code=400)
    view = _form_from_parsed(res.data)
    if not view["name"]:
        view["name"] = text.splitlines()[0][:60]
    if not any(r["name"] for r in view["rows"]):
        return templates.TemplateResponse(request, "recipe_form.html", _form_ctx(
            request, _empty_form(), "Модель не нашла ингредиенты в тексте"), status_code=400)
    note = f"Поля предложила модель {settings_store.get('recipes_model')} — проверь и нажми «Сохранить»."
    return templates.TemplateResponse(request, "recipe_form.html", _form_ctx(
        request, view, None, ai_note=note))


@router.post("/ai/nutrition")
def ai_nutrition(name: str = Form("")):
    """Подсказка ккал/БЖУ для нового продукта. В справочник — только когда человек сохранит форму."""
    name = recipes.clean(name)
    if not name:
        return JSONResponse({"ok": False, "error": "название пустое"})
    res = recipes.suggest_nutrition(name)
    if not res.data:
        return JSONResponse({"ok": False, "error": res.error or "модель не ответила"})
    out = {k: recipes._num(res.data.get(k)) for k in ("kcal", "protein", "fat", "carb")}
    if out["kcal"] is None:
        return JSONResponse({"ok": False, "error": "модель не дала калорийность"})
    return JSONResponse({"ok": True, **out})


@router.get("/new", response_class=HTMLResponse)
def recipe_new(request: Request):
    return templates.TemplateResponse(request, "recipe_form.html",
                                      _form_ctx(request, _empty_form(), None))


@router.post("", response_class=HTMLResponse)
async def recipe_create(request: Request):
    return await _save(request, None)


# ---------------------------------------------------------------- карточка

@router.get("/{rid}", response_class=HTMLResponse)
def recipe_page(request: Request, rid: int):
    scale = _scale(request)
    r = recipes.recipe(rid, scale=scale)
    if not r:
        raise HTTPException(404)
    return templates.TemplateResponse(request, "recipe.html", _ctx(
        request, r=r, scale=scale, scales=SCALES, msgs=_msgs(request),
        pick_form=[i for i in r["items"] if i["unit"] not in ("pinch", "taste")]))


@router.get("/{rid}/edit", response_class=HTMLResponse)
def recipe_edit_page(request: Request, rid: int):
    r = recipes.recipe(rid)
    if not r:
        raise HTTPException(404)
    return templates.TemplateResponse(request, "recipe_form.html",
                                      _form_ctx(request, _form_from_recipe(r), None, rid))


@router.post("/{rid}/edit", response_class=HTMLResponse)
async def recipe_save_route(request: Request, rid: int):
    return await _save(request, rid)


@router.post("/{rid}/delete")
def recipe_delete(rid: int):
    try:
        recipes.photo_delete(recipes.recipe_delete(rid))
    except ValueError as e:
        raise HTTPException(404, str(e))
    return _redirect("/recipes")


@router.post("/{rid}/cooked", response_class=HTMLResponse)
def recipe_cooked(request: Request, rid: int):
    try:
        recipes.cook(rid)
    except ValueError as e:
        raise HTTPException(404, str(e))
    return templates.TemplateResponse(request, "_cooked.html",
                                      _ctx(request, r=recipes.recipe(rid)))


def _scale(request: Request) -> float:
    try:
        s = float(request.query_params.get("scale", "1"))
    except ValueError:
        s = 1.0
    return s if s > 0 else 1.0
