// Рецепты: подсказка ккал/БЖУ нового продукта моделью («предложено ИИ» — в справочник попадает
// только после сохранения формы, модель ничего не пишет сама) и подсветка строки ингредиента:
// кто продукт (справочник / похожее имя / новое) и сколько в нём ккал — по мере ввода имени.

// Кнопка [data-ai-nutrition] ищет рядом с собой поля с именами *kcal / *protein / *fat / *carb
// (мини-форма строки рецепта или форма продукта) и заполняет их ответом /recipes/ai/nutrition.
async function askNutrition(scope) {
  const nameInput = scope.querySelector(".ing-name, [name=name]");
  const name = (nameInput?.value || "").trim();
  const mark = scope.querySelector(".ai-mark");
  const say = (text, fail) => {
    if (!mark) return;
    mark.textContent = text;
    mark.classList.add("on");
    mark.classList.toggle("fail", !!fail);
  };
  if (!name) return say("сначала введи название продукта", true);
  say("спрашиваю модель…");
  try {
    const resp = await fetch("/recipes/ai/nutrition", {
      method: "POST",
      headers: { "Content-Type": "application/x-www-form-urlencoded" },
      body: new URLSearchParams({ name }),
    });
    const data = await resp.json();
    if (!data.ok) throw new Error(data.error || "не получилось");
    for (const key of ["kcal", "protein", "fat", "carb"]) {
      const field = scope.querySelector(`[name$="${key}"]`);
      if (field && data[key] !== null && data[key] !== undefined) {
        field.value = data[key];
        field.classList.add("ai-suggested");
      }
    }
    say("предложено ИИ — проверь");
  } catch (err) {
    say(String(err.message || err).slice(0, 120), true);
  }
}

document.addEventListener("click", async (event) => {
  const btn = event.target.closest?.("[data-ai-nutrition]");
  if (!btn) return;
  const scope = btn.closest(".ingrow") || btn.closest(".pform") || btn.closest("form");
  if (!scope) return;
  btn.disabled = true;
  try {
    await askNutrition(scope);
  } finally {
    btn.disabled = false;
  }
});

// -- строка ингредиента: что известно о продукте ------------------------------------------
// /recipes/products/lookup отвечает так же, как сохранение рецепта: точное имя/алиас, близкое
// имя («помидорка» -> «Помидор») или новый продукт. Бейдж показывает калорийность сразу,
// новое имя подсвечивается и раскрывает поля цифр; для нового продукта сама просит модель
// подсказать цифры (один раз на строку, только если поля пустые).
function setBadge(row, text, cls) {
  const badge = row.querySelector(".ing-badge");
  if (!badge) return;
  badge.textContent = text;
  badge.className = "ing-badge" + (cls ? " " + cls : "");
}

function openDigits(row) {
  const qnum = row.querySelector(".qnum");
  if (qnum) qnum.open = true;
}

function digitsEmpty(row) {
  return !row.querySelector('[name$="kcal"]')?.value;
}

async function lookupRow(row) {
  const input = row.querySelector(".ing-name");
  const name = (input?.value || "").trim();
  if (!name) {
    setBadge(row, "", "");
    row.classList.remove("unknown");
    return null;
  }
  setBadge(row, "смотрю справочник…", "");
  let data;
  try {
    const resp = await fetch("/recipes/products/lookup?name=" + encodeURIComponent(name));
    data = await resp.json();
  } catch {
    setBadge(row, "справочник недоступен", "warn");
    return null;
  }
  if (input.value.trim() !== name) return null;          // уже набрано другое имя
  const per = data.basis === "ml" ? "100 мл" : "100 г";
  if (!data.found) {
    row.classList.add("unknown");
    setBadge(row, "новый продукт — впиши цифры или попроси AI", "new");
    openDigits(row);
    return "new";
  }
  row.classList.remove("unknown");
  const who = data.match === "fuzzy" ? `→ «${data.name}» (похоже)` : `✓ «${data.name}»`;
  if (data.kcal === null || data.kcal === undefined) {
    setBadge(row, `${who} · без расчёта — впиши цифры`, "warn");
    openDigits(row);
  } else {
    setBadge(row, `${who} · ${Math.round(data.kcal)} ккал/${per}`, "ok");
  }
  return data.match;
}

document.addEventListener("input", (event) => {
  const input = event.target;
  if (!input.matches?.(".ing-name")) return;
  const row = input.closest(".ingrow");
  clearTimeout(input._lookupTimer);
  input._lookupTimer = setTimeout(() => lookupRow(row), 350);
});

document.addEventListener("change", async (event) => {
  const input = event.target;
  if (!input.matches?.(".ing-name")) return;
  const row = input.closest(".ingrow");
  const state = await lookupRow(row);
  if (state === "new" && digitsEmpty(row) && row.dataset.aiAsked !== "1") {
    row.dataset.aiAsked = "1";                            // один раз на строку, дальше — кнопка
    await askNutrition(row);
  }
});

document.addEventListener("DOMContentLoaded", () => {
  document.querySelectorAll(".ingrow").forEach((row) => lookupRow(row));
});
