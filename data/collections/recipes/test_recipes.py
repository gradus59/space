"""Тесты книги рецептов: сид-справочник, нормализация имён, расчёты, страницы, подбор.

Запуск: data/core/server/.venv/Scripts/python.exe data/collections/recipes/test_recipes.py
Данные — во временную папку, сервер не нужен.
"""
import os
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
for sub in ("core/server", "core/llm", "core/ai"):
    sys.path.insert(0, str(HERE.parents[1] / sub))
os.environ["SPACE_DATA"] = tempfile.mkdtemp(prefix="space-recipes-test-")

from unittest import mock  # noqa: E402

import recipes  # noqa: E402
import settings_store  # noqa: E402
import app as space_app  # noqa: E402  (sys.path для space_web и пр.)
from fastapi.testclient import TestClient  # noqa: E402

CHECKS = []


def check(name, cond):
    CHECKS.append((name, bool(cond)))
    print(("  ok  " if cond else "FAIL  ") + name)


recipes.init_db()
c = TestClient(space_app.app)

# ---------------------------------------------------------------- сид-справочник
stats = recipes.stats()
check("сид: продуктов больше 200", stats["products"] >= 200)
check("сид: 9 стартовых категорий", len(recipes.categories()) == 9)
egg = recipes.product_find("яйцо")
check("алиас: «яйцо» -> «Яйцо куриное»", egg and egg["name"] == "Яйцо куриное")
check("штучное: вес яйца 55 г", egg["piece_g"] == 55)
check("жидкость: молоко на 100 мл", recipes.product_find("молоко")["basis"] == "ml")

# ---------------------------------------------------------------- нормализация имён
check("fuzzy: «помидорка» -> «Помидор»",
      (recipes.product_fuzzy("помидорка") or {}).get("name") == "Помидор")
check("fuzzy: «капустка» -> «Капуста белокочанная»",
      (recipes.product_fuzzy("капустка") or {}).get("name") == "Капуста белокочанная")
check("fuzzy: «сырок» не становится «сыром»", recipes.product_fuzzy("сырок") is None)
check("fuzzy: «цветная капуста» -> «Капуста цветная»",
      (recipes.product_fuzzy("цветная капуста") or {}).get("name") == "Капуста цветная")
check("lookup: алиас -> ok и цифры на месте",
      recipes.product_lookup("яйцо")[1] == "ok" and recipes.product_lookup("яйцо")[0]["kcal"] is not None)
check("lookup: «помидорка» -> fuzzy (с именем продукта)",
      recipes.product_lookup("помидорка")[1] == "fuzzy")
check("lookup: незнакомое имя -> new", recipes.product_lookup("абракадабра южная")[1] == "new")

# ---------------------------------------------------------------- сохранение рецепта
rid, msgs = recipes.recipe_save(None, name="Омлет", category="Завтраки", portions=2, output_g=300,
                                note="взбить и на сковороду",
                                items=[{"name": "яйца", "qty": 3, "unit": "pc"},
                                       {"name": "молоко", "qty": 100, "unit": "ml"},
                                       {"name": "соль", "qty": None, "unit": "pinch"},
                                       {"name": "сырок", "qty": 1, "unit": "pc", "optional": True}])
check("рецепт сохранён", rid > 0)
check("новый продукт «сырок» создан без расчёта", any("сырок" in m for m in msgs))
r = recipes.recipe(rid)
t = r["totals"]
check("вес: яйца 165 г + молоко 100 мл", abs(t["weight"] - 265) < 0.01)
check("ккал: 3 яйца + молоко посчитаны", abs(t["kcal"] - (165 * 157 / 100 + 52)) < 0.5)
check("порция: половина калорий", abs(t["per_serving"]["kcal"] - t["kcal"] / 2) < 0.01)
check("щепотка не ломает суммы и не «без расчёта»",
      [i["no_calc_kind"] for i in r["items"] if i["unit"] == "pinch"] == ["taste"])
check("«по вкусу» без лишнего нуля в количестве",
      [i["qty_text"] for i in r["items"] if i["unit"] == "pinch"] == ["щепотка"])
check("«без расчёта» помечен", t["missing"] == 1)
check("выход 300 г переопределяет вес", abs(t["per100_kcal"] - t["kcal"] / 3) < 0.5)

r2 = recipes.recipe(rid, scale=2.0)
check("масштаб ×2: количество удвоено", r2["items"][0]["qty_text"].startswith("6"))
check("масштаб ×2: калории удвоены", abs(r2["totals"]["kcal"] - t["kcal"] * 2) < 0.5)

rid2, msgs2 = recipes.recipe_save(rid, name="Омлет сырный", category="Завтраки", portions=2,
                                  items=[{"name": "яйцо", "qty": 2, "unit": "pc"},
                                         {"name": "сыр твёрдый", "qty": 50, "unit": "g"}])
check("правка того же рецепта", rid2 == rid and recipes.recipe(rid)["name"] == "Омлет сырный")
check("строки перезаписаны", len(recipes.recipe(rid)["items"]) == 2)

# ---------------------------------------------------------------- готовил и сортировка
recipes.cook(rid)
check("«Готовил сегодня»: счётчик вырос", recipes.recipe(rid)["cooked_n"] == 1)
rid3, _ = recipes.recipe_save(None, name="Тосты", category="Завтраки",
                              items=[{"name": "хлеб пшеничный", "qty": 100, "unit": "g"}])
check("«давно не готовил»: неготовленный первый", recipes.recipes(sort="cooked")[0]["id"] == rid3)

# ---------------------------------------------------------------- подбор по ингредиентам
egg_id = egg["id"]
picked = recipes.pick([egg_id])
check("подбор: найден рецепт с яйцом", any(p["id"] == rid for p in picked))
mine = next(p for p in picked if p["id"] == rid)
check("подбор: бейдж «докупить» назвал продукты", mine["missing_names"] == ["Сыр твёрдый"])
check("подбор: «только где всё есть» скрывает неполные",
      all(p["missing"] == 0 for p in recipes.pick([egg_id], only=True)))
check("подбор: без выбора пусто", recipes.pick([]) == [])

# ---------------------------------------------------------------- страницы
for path in ["/recipes", "/recipes/new", "/recipes/products", "/recipes/pick", "/"]:
    check(f"GET {path} -> 200", c.get(path).status_code == 200)
check("GET /recipes/products не уезжает в карточку", "Продукты" in c.get("/recipes/products").text)
check("форма рецепта показывает модель AI для рецептов", "Модель AI для рецептов" in c.get("/recipes/new").text)
check("страница продуктов показывает модель AI для рецептов",
      "Модель AI для рецептов" in c.get("/recipes/products").text)

# -- подсказка продукта в строке рецепта
r = c.get("/recipes/products/lookup?name=яйцо")
check("lookup-ручка: JSON с калорийностью", r.status_code == 200 and r.json()["found"] and r.json()["kcal"])
r = c.get("/recipes/products/lookup?name=абракадабра")
check("lookup-ручка: новое имя -> found=false", r.status_code == 200 and r.json()["found"] is False)
r = c.get("/recipes/products/lookup?name=помидорка")
check("lookup-ручка: близкое имя -> match=fuzzy", r.json()["match"] == "fuzzy")

page = c.get(f"/recipes/{rid}")
check("карточка: калорийность на странице", "ккал всего" in page.text)
check("карточка: БЖУ плиткой, а не строкой", "белки · на порцию" in page.text and "nutri-line" not in page.text)
check("карточка: ингредиенты на странице", "Сыр твёрдый" in page.text)
check("карточка: БЖУ по строкам ингредиентов",
      '<th class="num" title="Белки">Б</th>' in page.text and 'class="share"' in page.text)

r = c.post(f"/recipes/{rid}/cooked")
check("кнопка «Готовил сегодня» вернула блок", r.status_code == 200 and "Готовил" in r.text)

# ---------------------------------------------------------------- форма рецепта через HTTP
form = {"name": "Плов", "category": "Основное", "portions": "4", "output_g": "", "note": "варить",
        "i_name": ["рис", "морковка", "соль", "купаж"], "i_qty": ["300", "200", "", "10"],
        "i_unit": ["g", "g", "pinch", "g"], "i_note": ["", "тёртая", "", ""],
        "i_opt": ["0", "0", "0", "0"],
        "i_kcal": ["", "", "", "50"], "i_protein": ["", "", "", "1"],
        "i_fat": ["", "", "", "2"], "i_carb": ["", "", "", "5"], "i_piece": ["", "", "", ""]}
r = c.post("/recipes", data=form, follow_redirects=False)
check("создание рецепта -> 303 на карточку", r.status_code == 303 and "/recipes/" in r.headers["location"])
check("сообщение о новом продукте едет в m=", "m=" in r.headers["location"])
new_id = int(r.headers["location"].split("?")[0].rstrip("/").split("/")[-1])
page = c.get(f"/recipes/{new_id}")
check("плов на странице", "Плов" in page.text and "300 г" in page.text)
check("примечание строки — отдельной колонкой в таблице",
      "Примечание" in page.text and "тёртая" in page.text)
check("цифры нового продукта применились",
      recipes.product_find("купаж")["kcal"] == 50)

form["i_qty"][0] = ""
r = c.post("/recipes", data=form)
check("без количества -> 400 и форма цела", r.status_code == 400 and "Плов" in r.text and "укажи количество" in r.text)

# ---------------------------------------------------------------- справочник через HTTP
r = c.post("/recipes/products", data={"name": "Сыр Чеддер", "kcal": "380", "protein": "25",
                                      "fat": "30", "carb": "0", "basis": "g"}, follow_redirects=False)
check("создание продукта -> 303", r.status_code == 303)
cheddar = recipes.product_find("сыр чеддер")
check("продукт в справочнике", cheddar and cheddar["kcal"] == 380)
page = c.get(f"/recipes/products/{cheddar['id']}")
check("карточка продукта -> 200", page.status_code == 200 and "Сыр Чеддер" in page.text)
r = c.post(f"/recipes/products/{cheddar['id']}/alias", data={"alias": "чеддер"})
check("алиас добавлен фрагментом", r.status_code == 200 and "чеддер" in r.text)
check("алиас работает", recipes.product_find("чеддер")["id"] == cheddar["id"])
r = c.post("/recipes/alias/remove", data={"key": "чеддер", "pid": cheddar["id"]})
check("алиас удалён фрагментом", r.status_code == 200 and recipes.product_find("чеддер") is None)

used = recipes.product_find("рис")
r = c.post(f"/recipes/products/{used['id']}/delete", follow_redirects=False)
check("занятый продукт не удалить", r.status_code == 400)

# ---------------------------------------------------------------- подбор через HTTP
r = c.get(f"/recipes/pick?ing={egg_id}")
check("страница подбора с выбором -> 200", r.status_code == 200 and "докупить" in r.text)
r = c.get(f"/recipes/pick?ing={egg_id}&cat=-1")
check("чип-исключение категории действует", r.status_code == 200)
r = c.get(f"/recipes/pick?ing={egg_id}&ing={used['id']}")
check("чекбоксы списком (повторяющиеся ing)", r.status_code == 200)

# ---------------------------------------------------------------- удаление
r = c.post(f"/recipes/{new_id}/delete", follow_redirects=False)
check("удаление рецепта -> 303", r.status_code == 303 and recipes.recipe(new_id) is None)

# ---------------------------------------------------------------- AI (модель замокана)
llm = recipes.space_llm
parsed = {"name": "Каша овсяная", "category": "Завтраки", "portions": 2, "output_g": 500,
          "note": "варить до загустения", "items": [
              {"name": "овсянка", "qty": 100, "unit": "g"},
              {"name": "молоко", "qty": 300, "unit": "ml"},
              {"name": "соль", "unit": "pinch"}]}
before = len(recipes.recipes())
with mock.patch.object(llm, "ask_json", return_value=llm.LlmResult(parsed, "", 5, None)):
    r = c.post("/recipes/ai/parse", data={"text": "Овсянка 100 г, молоко 300 мл, соль"})
check("AI-парсер заполнил форму", r.status_code == 200 and "Каша овсяная" in r.text
      and "овсянка" in r.text and "300" in r.text)
check("AI-парсер: предупреждение «проверь» на странице", "проверь и нажми" in r.text)
check("AI-парсер ничего не сохранил", len(recipes.recipes()) == before)
with mock.patch.object(llm, "ask_json", return_value=llm.LlmResult(None, "", 0, "модель молчит")):
    r = c.post("/recipes/ai/parse", data={"text": "какой-то текст"})
check("AI-парсер: ошибка модели -> 400", r.status_code == 400)

with mock.patch.object(llm, "ask_json", return_value=llm.LlmResult(
        {"kcal": 52, "protein": 2.8, "fat": 2.5, "carb": 4.7}, "", 5, None)):
    r = c.post("/recipes/ai/nutrition", data={"name": "кефир"})
check("AI-подсказка цифр: JSON с калорийностью", r.status_code == 200 and r.json()["kcal"] == 52)
with mock.patch.object(llm, "ask_json", return_value=llm.LlmResult(None, "", 0, "нет связи")):
    r = c.post("/recipes/ai/nutrition", data={"name": "кефир"})
check("AI-подсказка цифр: ошибка -> ok=false", r.json()["ok"] is False)
check("AI-подсказка без имени -> ok=false", c.post("/recipes/ai/nutrition", data={"name": ""}).json()["ok"] is False)

# ---------------------------------------------------------------- настройки AI
page = c.get("/settings/ai")
check("настройки: агент для рецептов на странице", "Агент для рецептов" in page.text)
r = c.post("/settings/ai/save", data={"key": "recipes_model", "model": "zai/glm-4.7"})
check("recipes_model сохранён", settings_store.get("recipes_model") == "zai/glm-4.7")
check("films_model не задет", settings_store.get("films_model") == "space/gemma-4-e4b-it-qat")
check("presets: локальная модель в списке выбора", "space/gemma-4-e4b-it-qat" in settings_store.model_presets())

print()
failed = [n for n, ok in CHECKS if not ok]
print(f"{len(CHECKS) - len(failed)}/{len(CHECKS)} проверок прошло")
if failed:
    print("ПРОВАЛ:", *failed, sep="\n  - ")
    sys.exit(1)
