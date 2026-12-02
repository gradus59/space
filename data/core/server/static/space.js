// Space: tiny progressive enhancement, no framework.
//   form[data-target]   submit via fetch, put the HTML answer into the target; X-Redirect header navigates
//   form[data-busy]     text shown on the submit button while waiting
//   form[data-autostart] submitted once on page load
//   form[data-confirm]  asks before submitting (fetch-driven and plain forms)
//   select[data-autosubmit] submits its form on change
//   [data-fill][data-value] click copies the value into the form field named by data-fill

document.addEventListener("submit", async (event) => {
  const form = event.target;
  if (!(form instanceof HTMLFormElement) || !form.dataset.target) {
    // plain form: the same confirm, before the browser sends it
    if (form instanceof HTMLFormElement && form.dataset.confirm && !confirm(form.dataset.confirm)) event.preventDefault();
    return;
  }
  event.preventDefault();
  if (form.dataset.confirm && !confirm(form.dataset.confirm)) return;
  const target = document.querySelector(form.dataset.target);
  const submitter = event.submitter;
  const body = new FormData(form, submitter || undefined);
  const busyText = form.dataset.busy;
  const label = submitter ? submitter.innerHTML : null;
  form.classList.add("busy");
  form.querySelectorAll("button").forEach((b) => (b.disabled = true));
  if (submitter && busyText) submitter.textContent = busyText;
  try {
    const resp = await fetch(form.action, { method: "POST", body });
    const redirect = resp.headers.get("X-Redirect");
    if (redirect) { location.href = redirect; return; }
    const html = await resp.text();
    if (!resp.ok) throw new Error(`HTTP ${resp.status}: ${html.slice(0, 300)}`);
    if (target) {
      target.innerHTML = html;
      (target.querySelector("[autofocus]") || target).focus?.({ preventScroll: true });
      target.scrollIntoView({ block: "nearest", behavior: "smooth" });
    }
  } catch (err) {
    if (target) target.innerHTML = `<div class="error">Ошибка: ${String(err.message || err).replace(/</g, "&lt;")}</div>`;
  } finally {
    if (document.body.contains(form)) {
      form.classList.remove("busy");
      form.querySelectorAll("button").forEach((b) => (b.disabled = b.hasAttribute("data-keep-disabled")));
      if (submitter && label !== null) submitter.innerHTML = label;
    }
  }
});

document.addEventListener("change", (event) => {
  const el = event.target;
  if (el.matches?.("select[data-autosubmit]")) el.form.submit();
});

document.addEventListener("click", (event) => {
  const el = event.target.closest?.("[data-fill]");
  if (!el) return;
  const field = el.closest("form")?.querySelector(`[name="${el.dataset.fill}"]`);
  if (field) { field.value = el.dataset.value; field.focus(); }
});

document.addEventListener("DOMContentLoaded", () => {
  document.querySelectorAll("form[data-autostart]").forEach((f) => f.requestSubmit());

  // --top-h: высота шапки, от неё консоль считает свою высоту (меняется при переносе навигации)
  const topbar = document.querySelector(".top");
  if (topbar) {
    const setTopH = () => document.documentElement.style.setProperty("--top-h", topbar.offsetHeight + "px");
    setTopH();
    new ResizeObserver(setTopH).observe(topbar);
  }
});

// .rn (details) с полем имени: раскрыл — фокус в поле, старый текст выделен (пишешь — заменяется).
// Закрытие — после доставки клика (-1 = фаза после всплытия), во всех `details`, кроме содержащих
// цель: раньше внешний бургер опрашивался до всплывашки, и клик по полю «Переименовать…» закрывал
// родителя — у кнопки «залипал» фон открытого меню и не сбрасывалось :focus.
document.addEventListener("click", (event) => {
  setTimeout(() => {
    document.querySelectorAll("details[open]").forEach((d) => {
      if (!d.contains(event.target)) d.removeAttribute("open");
    });
  }, 0);
});

// Закрытый родитель не держит раскрытых детей: как бы ни закрыли (клик вне, клик по ⋮, Enter
// на summary), при следующем открытии «Переименовать…» не покажется уже нажатой.
document.addEventListener("toggle", (event) => {
  const d = event.target;
  if (!(d instanceof HTMLDetailsElement) || d.open) return;
  d.querySelectorAll("details[open]").forEach((nested) => nested.removeAttribute("open"));
}, true);

// .rn: раскрыл — фокус в поле имени, старый текст выделен. toggle не всплывает — фаза перехвата;
// браузер выделяет текст асинхронно. При разворачивании снимаем :focus со сводки, чтобы у неё не
// осталась подсветка «открытого меню» после закрытия.
document.addEventListener("toggle", (event) => {
  const d = event.target;
  if (!(d instanceof HTMLDetailsElement) || !d.classList.contains("rn") || !d.open) return;
  const input = d.querySelector("input[name='name']");
  if (!input) return;
  input.focus();
  requestAnimationFrame(() => input.select());
  const head = d.querySelector("summary");
  if (head && !head.contains(input)) head.blur();
}, true);

// [data-power]: server restart/stop from the header menu (available on every page)
let ptoast = null;
function powerToast(text) {
  if (!ptoast) {
    ptoast = document.createElement("div");
    ptoast.className = "ptoast";
    document.body.appendChild(ptoast);
  }
  ptoast.textContent = text;
  ptoast.classList.add("on");
}
document.addEventListener("click", async (event) => {
  const btn = event.target.closest?.("[data-power]");
  if (!btn) return;
  const what = btn.dataset.power;
  document.querySelectorAll("[data-power]").forEach((b) => (b.disabled = true));
  document.querySelector("details.pmenu")?.removeAttribute("open");
  if (what === "restart") {
    powerToast("перезапускаю…");
    try { await fetch("/server/restart", { method: "POST" }); } catch (err) {}
    for (let i = 0; i < 60; i++) {
      await new Promise((r) => setTimeout(r, 1000));
      try { if ((await fetch("/", { cache: "no-store" })).ok) { location.href = "/"; return; } }
      catch (err) {}
    }
    powerToast("не поднялся за 60 с — лог: space-data/logs");
  } else {
    try { await fetch("/server/stop", { method: "POST" }); } catch (err) {}
    powerToast("Сервер выключен — страницу можно закрыть.");
  }
});

// [data-detail]: fetch the URL lazily, show the fragment in a fixed overlay (stable size,
// inner scroll). Esc, backdrop click or [data-close] closes it.
let detailOverlay = null;
function ensureOverlay() {
  if (detailOverlay) return detailOverlay;
  detailOverlay = document.createElement("div");
  detailOverlay.id = "detail-overlay";
  detailOverlay.innerHTML =
    '<div class="detail"><header><span class="dtitle"></span>' +
    '<button class="dclose" data-close title="Закрыть (Esc)">✕</button></header>' +
    '<div class="dbody"></div></div>';
  document.body.appendChild(detailOverlay);
  return detailOverlay;
}
function openDetail(url, title) {
  const ov = ensureOverlay();
  ov.classList.add("on");
  ov.querySelector(".dtitle").textContent = title || "";
  const body = ov.querySelector(".dbody");
  body.scrollTop = 0;
  body.innerHTML = '<p class="muted">Загрузка…</p>';
  fetch(url)
    .then((r) => (r.ok ? r.text() : Promise.reject(new Error("HTTP " + r.status))))
    .then((html) => { body.innerHTML = html; })
    .catch((err) => { body.innerHTML = '<p class="error">Ошибка: ' + String(err.message || err) + "</p>"; });
}
document.addEventListener("click", (event) => {
  const btn = event.target.closest?.("[data-detail]");
  if (btn) {
    event.preventDefault();
    openDetail(btn.dataset.detail, btn.dataset.title || "");
    return;
  }
  const ov = document.getElementById("detail-overlay");
  if (ov?.classList.contains("on") && (event.target.closest("[data-close]") || event.target === ov)) {
    ov.classList.remove("on");
  }
});
document.addEventListener("keydown", (event) => {
  if (event.key === "Escape") document.getElementById("detail-overlay")?.classList.remove("on");
});

// [data-copy]: copy the text of the element (selector) to the clipboard; [data-copied] — button label
// for a moment. From a phone over plain http the clipboard API is unavailable — old path then.
document.addEventListener("click", async (event) => {
  const btn = event.target.closest?.("[data-copy]");
  if (!btn) return;
  const text = document.querySelector(btn.dataset.copy)?.textContent.trim() || "";
  let ok = false;
  try { await navigator.clipboard.writeText(text); ok = true; } catch (err) {}
  if (!ok) {
    const ta = document.createElement("textarea");
    ta.value = text; ta.style.position = "fixed"; ta.style.opacity = "0";
    document.body.appendChild(ta); ta.select();
    try { ok = document.execCommand("copy"); } catch (err) {}
    ta.remove();
  }
  if (btn.dataset.copied) {
    const label = btn.innerHTML;
    btn.innerHTML = ok ? btn.dataset.copied : "не вышло — выделите и скопируйте вручную";
    setTimeout(() => { btn.innerHTML = label; }, 1500);
  }
});

// [data-print]: print the page (the recovery key sheet: only the key block is visible in print)
document.addEventListener("click", (event) => {
  if (event.target.closest?.("[data-print]")) window.print();
});

// [data-pwtoggle]: show/hide the linked password field (eye button inside the input)
document.addEventListener("click", (event) => {
  const eye = event.target.closest?.("[data-pwtoggle]");
  if (!eye) return;
  const input = document.getElementById(eye.dataset.pwtoggle);
  if (!input) return;
  const show = input.type === "password";
  input.type = show ? "text" : "password";
  eye.classList.toggle("on", show);
});

// [data-pwbar]/[data-pwhint]: simple strength meter for the linked password field
function pwScore(v) {
  if (!v) return -1;
  let s = 0;
  if (v.length >= 8) s = 1;
  const variety = (/[0-9]/.test(v) ? 1 : 0) + (/[a-zа-яё]/.test(v) ? 1 : 0) + (/[A-ZА-ЯЁ!@#$%^&*_-]/.test(v) ? 1 : 0);
  if (v.length >= 11 && variety >= 2) s = 2;
  if (v.length >= 14 && variety >= 3) s = 3;
  return s;
}
document.addEventListener("input", (event) => {
  const el = event.target;
  const id = el.id;
  if (!id || (el.type !== "password" && el.type !== "text")) return;
  const bar = document.querySelector(`[data-pwbar="${id}"]`);
  const hint = document.querySelector(`[data-pwhint="${id}"]`);
  if (!bar && !hint) return;
  const s = pwScore(el.value);
  const labels = ["короткий", "простой", "хороший", "надёжный"];
  if (bar) {
    bar.classList.remove("s0", "s1", "s2", "s3");
    if (s >= 0) bar.classList.add("s" + s);
  }
  if (hint) hint.textContent = "надёжность: " + (s < 0 ? "—" : labels[s]);
});

// [data-drop] on a form: dragging files onto it fills the form's file input and submits
for (const type of ["dragenter", "dragover"]) {
  document.addEventListener(type, (event) => {
    const zone = event.target.closest?.("[data-drop]");
    if (!zone) return;
    event.preventDefault();
    zone.classList.add("drop");
  });
}
for (const type of ["dragleave", "drop"]) {
  document.addEventListener(type, (event) => {
    const zone = event.target.closest?.("[data-drop]");
    if (!zone) return;
    event.preventDefault();
    zone.classList.remove("drop");
    if (type !== "drop") return;
    const input = zone.closest("form")?.querySelector('input[type=file]');
    if (!input || !event.dataTransfer?.files.length) return;
    const dt = new DataTransfer();
    for (const file of event.dataTransfer.files) dt.items.add(file);
    input.files = dt.files;
    zone.closest("form").requestSubmit();
  });
}
