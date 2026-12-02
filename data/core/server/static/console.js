/* Консоль pi: WebSocket-мост к `pi --mode rpc`. Без сборки, без зависимостей. */
"use strict";

(() => {
  const $ = (id) => document.getElementById(id);
  const feed = $("c-feed"), input = $("c-input"), sendBtn = $("c-send"), stopBtn = $("c-stop");
  const statusEl = $("c-statline"), sessEl = $("c-sess"), modelSel = $("c-model");
  const thinkSel = $("c-think"), extStatEl = $("c-extstat"), widgetsEl = $("c-widgets");
  const cwdInput = $("c-cwd"), sessionsEl = $("c-sessions");

  let ws = null, running = false, currentSessionFile = null, lastStats = null;
  let thinkLevels = null;         // уровни размышлений текущей модели (null — ещё не знаем)
  let curThinking = null;        // текущий уровень из get_state
  const extStatuses = new Map(); // статус-чипы расширений: key -> text (коннектор: «vpn: on»)
  const widgets = new Map();     // виджеты расширений: key -> элемент
  let live = null;          // идёт стриминг assistant-сообщения: {el, blocks: Map(ci->el)}
  let reconnectTimer = null;

  // ---------- утилиты ----------

  const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) =>
    ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

  const fmtTime = (ts) => {
    if (!ts) return "";
    const d = new Date(ts);
    return d.getHours().toString().padStart(2, "0") + ":" + d.getMinutes().toString().padStart(2, "0");
  };

  const fmtTokens = (n) => {
    n = Number(n || 0);
    if (n >= 1e6) return (n / 1e6).toFixed(1) + "M";
    if (n >= 1e3) return Math.round(n / 1e3) + "K";
    return String(n);
  };

  // мини-markdown: экранирование -> код-блоки -> инлайн-код -> жирный -> заголовки -> списки
  function mdLite(src) {
    const parts = String(src ?? "").split(/```/);
    let out = "";
    for (let i = 0; i < parts.length; i++) {
      if (i % 2 === 1) {  // код-блок: первая строка может быть языком
        const block = parts[i].replace(/^[a-zA-Z0-9_-]*\n/, "");
        out += "<pre>" + esc(block) + "</pre>";
      } else {
        let t = esc(parts[i]);
        t = t.replace(/`([^`\n]+)`/g, "<code>$1</code>");
        t = t.replace(/\*\*([^*\n]+)\*\*/g, "<b>$1</b>");
        t = t.replace(/^### (.*)$/gm, '<div class="mdh3">$1</div>');
        t = t.replace(/^## (.*)$/gm, '<div class="mdh2">$1</div>');
        t = t.replace(/^# (.*)$/gm, '<div class="mdh2">$1</div>');
        t = t.replace(/^[-*] (.*)$/gm, '<div class="mdli">• $1</div>');
        t = t.replace(/\n{2,}/g, '<div class="mdp"></div>');
        t = t.replace(/\n/g, "<br>");
        out += t;
      }
    }
    return out;
  }

  // наивный построчный диф (LCS, с ограничением размера)
  function lineDiff(oldText, newText) {
    const a = String(oldText ?? "").split("\n"), b = String(newText ?? "").split("\n");
    if (a.length * b.length > 250000) return null;
    const n = a.length, m = b.length;
    const dp = Array.from({ length: n + 1 }, () => new Uint32Array(m + 1));
    for (let i = n - 1; i >= 0; i--)
      for (let j = m - 1; j >= 0; j--)
        dp[i][j] = a[i] === b[j] ? dp[i + 1][j + 1] + 1 : Math.max(dp[i + 1][j], dp[i][j + 1]);
    const rows = [];
    let i = 0, j = 0;
    while (i < n && j < m) {
      if (a[i] === b[j]) { rows.push([" ", a[i]]); i++; j++; }
      else if (dp[i + 1][j] >= dp[i][j + 1]) { rows.push(["-", a[i]]); i++; }
      else { rows.push(["+", b[j]]); j++; }
    }
    while (i < n) rows.push(["-", a[i++]]);
    while (j < m) rows.push(["+", b[j++]]);
    return rows;
  }

  function diffCounts(oldText, newText) {
    const rows = lineDiff(oldText, newText);
    if (!rows) return { add: 0, del: 0 };
    let add = 0, del = 0;
    for (const [t] of rows) { if (t === "+") add++; else if (t === "-") del++; }
    return { add, del };
  }

  function scrollBottom() { feed.scrollTop = feed.scrollHeight; }

  function setStatus(html) { statusEl.innerHTML = html; }  // совместимость

  function applyThinking() {
    // пока уровни не пришли — селектора нет; дальше виден всегда, чтобы было понятно,
    // что его нет именно потому, что модель не поддерживает размышления
    if (!thinkLevels) { thinkSel.hidden = true; return; }
    thinkSel.hidden = false;
    const cur = thinkSel.value;
    thinkSel.replaceChildren(...thinkLevels.map((lv) => new Option(lv, lv)));
    if (thinkLevels.length > 1) {
      thinkSel.disabled = false;
      thinkSel.title = "Уровень размышлений модели";
      thinkSel.value = thinkLevels.includes(curThinking) ? curThinking
        : (thinkLevels.includes(cur) ? cur : thinkLevels[0]);
    } else {
      thinkSel.disabled = true;
      thinkSel.title = "Модель не поддерживает размышления — переключать нечего";
      thinkSel.value = thinkLevels[0] || "—";
    }
  }

  function refreshStatus() {
    const bits = [];
    if (running) bits.push('<span class="spin"></span> агент работает');
    if (lastStats) {
      const cu = lastStats.contextUsage;
      if (cu && cu.percent != null) bits.push("контекст " + Math.round(cu.percent) + "%");
      if (lastStats.cost != null && lastStats.cost > 0) bits.push("$" + Number(lastStats.cost).toFixed(2));
      const tk = lastStats.tokens;
      if (tk) bits.push(fmtTokens(tk.total) + " ток.");
    }
    statusEl.innerHTML = bits.length ? bits.join(' <span class="muted">·</span> ') : '<span class="muted">—</span>';
    stopBtn.hidden = !running;
    sendBtn.textContent = running ? "Вмешаться" : "Отправить";
  }

  // ---------- статусы и виджеты расширений ----------

  function refreshExtStatus() {
    extStatEl.replaceChildren();
    for (const [key, text] of extStatuses) {
      const chip = document.createElement("span");
      chip.className = "statchip" + (/\b(off|error|fail)/i.test(text) ? " off" : " on");
      chip.textContent = text;
      chip.title = "расширение: " + key;
      extStatEl.appendChild(chip);
    }
  }

  function setExtStatus(key, text) {
    if (text == null || text === "") extStatuses.delete(key);
    else extStatuses.set(key, String(text));
    refreshExtStatus();
  }

  function setWidget(key, lines) {
    let el = widgets.get(key);
    if (!Array.isArray(lines) || !lines.length) {
      if (el) { el.remove(); widgets.delete(key); }
    } else {
      if (!el) {
        el = document.createElement("details");
        el.className = "conswidget";
        el.innerHTML = '<summary class="muted"></summary><pre></pre>';
        widgetsEl.appendChild(el);
        widgets.set(key, el);
      }
      el.querySelector("summary").textContent = key;
      el.querySelector("pre").textContent = lines.join("\n");
    }
    widgetsEl.hidden = widgets.size === 0;
  }

  // ---------- рендер сообщений ----------

  function toolSummary(name, args) {
    args = args || {};
    if (args.path) return args.path + (args.pattern ? ` · ${args.pattern}` : "");
    if (args.command) return args.command;
    if (args.prompt) return String(args.prompt).slice(0, 60);
    try { return JSON.stringify(args).slice(0, 60); } catch { return name; }
  }

  function toolBodyEl(name, args) {
    const body = document.createElement("div");
    body.className = "toolbody";
    args = args || {};
    if ((name === "edit" || name === "write") && (args.oldText != null || args.newText != null)) {
      const rows = lineDiff(args.oldText, args.newText);
      if (rows) {
        const pre = document.createElement("pre");
        pre.className = "difftable";
        for (const [t, s] of rows.slice(0, 400)) {
          const row = document.createElement("div");
          row.className = "d" + (t === "+" ? "a" : t === "-" ? "d" : "c");
          row.textContent = t + " " + s;
          pre.appendChild(row);
        }
        if (rows.length > 400) pre.append(document.createTextNode(`… (${rows.length - 400} строк скрыто)`));
        body.appendChild(pre);
        return body;
      }
    }
    const pre = document.createElement("pre");
    try { pre.textContent = JSON.stringify(args, null, 2); } catch { pre.textContent = String(args); }
    body.appendChild(pre);
    return body;
  }

  // детали вызова инструмента; результат дописывается позже по toolCallId
  function toolBlock(callOrName, args, toolCallId) {
    const name = typeof callOrName === "string" ? callOrName : (callOrName.name || "?");
    args = args ?? (typeof callOrName === "object" ? callOrName.arguments : {});
    const det = document.createElement("details");
    det.className = "tool";
    det.dataset.tid = toolCallId || (typeof callOrName === "object" ? callOrName.id : "");
    const counts = (name === "edit" && args)
      ? (() => { const c = diffCounts(args.oldText, args.newText);
                 return ` <span class="difftag">+${c.add} −${c.del}</span>`; })() : "";
    det.innerHTML = `<summary><span class="tdot"></span><span class="tname">${esc(name)}</span>` +
      `<span class="targs">${esc(toolSummary(name, args))}</span>${counts}` +
      '<span class="tresult muted">выполняется…</span></summary>';
    det.appendChild(toolBodyEl(name, args));
    return det;
  }

  function attachResult(det, result) {
    det.classList.add(result.isError ? "toolerr" : "tooldone");
    const badge = det.querySelector(".tresult");
    const texts = (result.content || []).filter((b) => b.type === "text").map((b) => b.text).join("\n");
    const head = result.isError ? "ошибка" : "готово";
    if (badge) badge.textContent = ` ${head}` + (result.durationMs != null ? ` · ${(result.durationMs / 1000).toFixed(1)}с` : "");
    const out = document.createElement("pre");
    out.className = "toolout" + (result.isError ? " err" : "");
    out.textContent = texts.length > 4000 ? texts.slice(0, 4000) + "\n…" : texts;
    det.appendChild(out);
  }

  function blockEl(block) {
    if (block.type === "text") {
      const el = document.createElement("div");
      el.className = "mtext";
      el.innerHTML = mdLite(block.text || "");
      return el;
    }
    if (block.type === "thinking") {
      const det = document.createElement("details");
      det.className = "think";
      det.innerHTML = "<summary>размышления</summary><div class=\"thinkbody\">" +
        mdLite(block.thinking || "") + "</div>";
      return det;
    }
    if (block.type === "toolCall") return toolBlock(block, block.arguments, block.id);
    if (block.type === "image") {
      const el = document.createElement("div");
      el.className = "muted small";
      el.textContent = "[изображение]";
      return el;
    }
    return null;
  }

  function renderMessage(m) {
    const role = m.role;
    const wrap = document.createElement("div");
    if (role === "user") {
      wrap.className = "msg user";
      const text = typeof m.content === "string"
        ? m.content
        : (Array.isArray(m.content) ? m.content.map((b) => b.type === "text" ? b.text : "").join("\n") : "");
      wrap.innerHTML = `<div class="mtext">${mdLite(text)}</div>` +
        `<div class="mmeta muted">${fmtTime(m.timestamp)}</div>`;
      return wrap;
    }
    if (role === "assistant") {
      wrap.className = "msg assistant";
      for (const block of m.content || []) {
        const el = blockEl(block);
        if (el) wrap.appendChild(el);
      }
      if (m.errorMessage) {
        const err = document.createElement("div");
        err.className = "errmsg";
        err.textContent = m.errorMessage;
        wrap.appendChild(err);
      }
      const meta = [];
      if (m.model) meta.push(esc(m.provider + "/" + m.model));
      if (m.usage) meta.push(fmtTokens(m.usage.totalTokens) + " ток.");
      if (m.timestamp) meta.push(fmtTime(m.timestamp));
      if (meta.length) wrap.innerHTML += `<div class="mmeta muted">${meta.join(" · ")}</div>`;
      return wrap;
    }
    if (role === "toolResult") {
      const det = feed.querySelector(`details.tool[data-tid="${m.toolCallId}"]`);
      if (det) { attachResult(det, m); return null; }
      const el = document.createElement("div");
      el.className = "msg assistant";
      const det2 = document.createElement("details");
      det2.className = "tool tooldone";
      det2.innerHTML = `<summary><span class="tdot"></span><span class="tname">${esc(m.toolName || "?")}</span>` +
        `<span class="tresult muted">${m.isError ? "ошибка" : "готово"}</span></summary>`;
      el.appendChild(det2);
      return el;
    }
    if (role === "compactionSummary" || role === "branchSummary") {
      const el = document.createElement("div");
      el.className = "sysnote muted";
      el.textContent = (role === "compactionSummary" ? "Сжатие контекста: " : "Сводка ветки: ") +
        String(m.summary || "").slice(0, 200);
      return el;
    }
    if (role === "bashExecution") {
      const el = document.createElement("div");
      el.className = "msg assistant";
      const det = document.createElement("details");
      det.className = "tool tooldone";
      det.innerHTML = `<summary><span class="tdot"></span><span class="tname">bash</span>` +
        `<span class="targs">${esc(m.command || "")}</span><span class="tresult muted">код ${m.exitCode ?? "?"}</span></summary>`;
      const pre = document.createElement("pre");
      pre.className = "toolout";
      pre.textContent = String(m.output || "").slice(0, 4000);
      det.appendChild(pre);
      el.appendChild(det);
      return el;
    }
    return null;  // system и неизвестные роли не показываем
  }

  function note(text, cls) {
    const el = document.createElement("div");
    el.className = "sysnote " + (cls || "");
    el.textContent = text;
    feed.appendChild(el);
    scrollBottom();
    return el;
  }

  // ---------- диалоги расширений (confirm/select/input/editor/notify) ----------

  function renderDialog(req) {
    // fire-and-forget-методы — не диалоги: статусы идут в чипы, виджеты — над вводом
    if (req.method === "setStatus") { setExtStatus(req.statusKey || "ext", req.statusText); return; }
    if (req.method === "setWidget") { setWidget(req.widgetKey || "ext", req.widgetLines); return; }
    if (req.method === "setTitle") {
      if (req.title) document.title = String(req.title) + " · консоль";
      else document.title = "Консоль";
      return;
    }
    if (req.method === "notify") {  // уведомление — карточка без кнопок, сама исчезает
      const card = document.createElement("div");
      card.className = "msg dialog notify " + (req.notifyType || "info");
      if (req.title) {
        const t = document.createElement("div");
        t.className = "dtitle";
        t.textContent = req.title;
        card.appendChild(t);
      }
      const m = document.createElement("div");
      m.style.whiteSpace = "pre-wrap";
      m.textContent = req.message || "";
      card.appendChild(m);
      feed.appendChild(card);
      scrollBottom();
      setTimeout(() => card.remove(), 15000);
      return;
    }

    const card = document.createElement("div");
    card.className = "msg dialog";
    card.dataset.did = req.id;
    const title = document.createElement("div");
    title.className = "dtitle";
    title.textContent = req.title || "Подтверди действие";
    card.appendChild(title);
    if (req.message) {
      const msg = document.createElement("div");
      msg.className = "muted";
      msg.textContent = req.message;
      card.appendChild(msg);
    }
    const reply = (obj) => {
      card.classList.add("done");
      card.replaceChildren(Object.assign(document.createElement("div"),
        { textContent: "✓ отвечено" }));
      send({ type: "dialog_response", id: req.id, ...obj });
    };
    if (req.method === "confirm") {
      const row = document.createElement("div");
      row.className = "drow";
      for (const [label, val] of [["Да", true], ["Нет", false]]) {
        const b = document.createElement("button");
        b.textContent = label;
        if (val) b.className = "yes"; else b.className = "ghost";
        b.onclick = () => reply({ confirmed: val });
        row.appendChild(b);
      }
      card.appendChild(row);
    } else if (req.method === "select") {
      const row = document.createElement("div");
      row.className = "drow";
      for (const opt of req.options || []) {
        const b = document.createElement("button");
        b.className = "ghost";
        b.textContent = opt;
        b.onclick = () => reply({ value: opt });
        row.appendChild(b);
      }
      card.appendChild(row);
    } else if (req.method === "input") {
      const row = document.createElement("div");
      row.className = "drow";
      const inp = document.createElement("input");
      inp.placeholder = req.placeholder || "";
      row.appendChild(inp);
      const b = document.createElement("button");
      b.textContent = "ОК";
      b.onclick = () => reply({ value: inp.value });
      inp.onkeydown = (e) => { if (e.key === "Enter") b.click(); };
      row.appendChild(b);
      card.appendChild(row);
    } else if (req.method === "editor") {
      const ta = document.createElement("textarea");
      ta.rows = 6;
      ta.value = req.prefill || "";
      card.appendChild(ta);
      const row = document.createElement("div");
      row.className = "drow";
      const b = document.createElement("button");
      b.textContent = "Сохранить";
      b.onclick = () => reply({ value: ta.value });
      row.appendChild(b);
      card.appendChild(row);
    } else {  // неизвестный метод без кнопок — тихая карточка
      if (req.message) card.classList.add("notify", req.notifyType || "info");
      setTimeout(() => card.remove(), 15000);
    }
    feed.appendChild(card);
    scrollBottom();
  }

  // ---------- живой стриминг ----------

  function liveStart() {
    live = { el: null, blocks: new Map(), raw: new Map() };
  }

  function liveEl() {
    if (!live.el) {
      live.el = document.createElement("div");
      live.el.className = "msg assistant streaming";
      feed.appendChild(live.el);
    }
    return live.el;
  }

  function liveBlock(ci, kind) {
    if (!live.blocks.has(ci)) {
      const el = kind === "think"
        ? Object.assign(document.createElement("details"), { className: "think", open: false },
            { innerHTML: "<summary>размышления…</summary><div class=\"thinkbody\"></div>" })
        : Object.assign(document.createElement("div"), { className: "mtext" });
      live.blocks.set(ci, el);
      liveEl().appendChild(el);
    }
    return live.blocks.get(ci);
  }

  function liveFinish(message) {
    if (live && live.el) live.el.remove();
    live = null;
    if (message && message.role === "assistant") {
      const el = renderMessage(message);
      if (el) { feed.appendChild(el); scrollBottom(); }
    }
  }

  // ---------- события протокола ----------

  const handlers = {
    hello(d) {
      $("c-boot")?.remove();
      cwdInput.value = d.cwd;
      note(`pi запущен в ${d.cwd}`, "muted");
    },
    state(rec) {
      const d = rec.data || {};
      currentSessionFile = d.sessionFile || null;
      const parts = [];
      if (d.sessionName) parts.push(d.sessionName);
      parts.push(`#${(d.sessionId || "").slice(0, 8)}`);
      sessEl.textContent = parts.join(" · ");
      if (d.model) {
        const full = d.model.provider + "/" + d.model.id;
        if (![...modelSel.options].some((o) => o.value === full)) {
          modelSel.append(new Option(d.model.name || full, full));
        }
        modelSel.value = full;
      }
      curThinking = d.thinkingLevel || null;
      applyThinking();
      running = !!d.isStreaming;
      refreshStatus();
    },
    messages(rec) {
      feed.replaceChildren();
      for (const m of (rec.data || {}).messages || []) {
        const el = renderMessage(m);
        if (el) feed.appendChild(el);
      }
      scrollBottom();
    },
    models(rec) {
      const cur = modelSel.value;
      modelSel.replaceChildren();
      const groups = new Map();
      for (const m of (rec.data || {}).models || []) {
        const full = m.provider + "/" + m.id;
        if (!groups.has(m.provider)) groups.set(m.provider, []);
        groups.get(m.provider).push([m.name || m.id, full]);
      }
      for (const [prov, list] of groups) {
        const og = document.createElement("optgroup");
        og.label = prov;
        for (const [label, value] of list) og.append(new Option(label, value));
        modelSel.appendChild(og);
      }
      if (cur && [...modelSel.options].some((o) => o.value === cur)) modelSel.value = cur;
    },
    sessions(rec) {
      const d = rec;
      sessionsEl.replaceChildren();
      const items = d.data || [];
      if (!items.length) {
        sessionsEl.innerHTML = '<div class="muted sessitem">пока нет сессий в этой папке</div>';
        return;
      }
      for (const s of items) {
        const div = document.createElement("div");
        div.className = "sessitem" + (s.path === d.current ? " on" : "");
        const when = new Date(s.mtime * 1000);
        const date = when.toLocaleDateString("ru") + " " + fmtTime(s.mtime * 1000);
        div.innerHTML = `<div class="sessp">${esc(s.name || s.preview)}</div>` +
          `<div class="muted small">${date} · ${s.size_kb} КБ${s.path === d.current ? " · текущая" : ""}</div>`;
        div.onclick = () => { $("c-sessdrop").removeAttribute("open"); send({ type: "open_session", path: s.path }); };
        if (s.path !== d.current) {  // текущую удалить нельзя — у неё и кнопки нет
          const del = document.createElement("button");
          del.className = "sessdel";
          del.title = "Удалить сессию";
          del.textContent = "✕";
          let armed = false, t = null;
          del.onclick = (e) => {
            e.stopPropagation();
            if (!armed) {  // двухшаговое подтверждение без модалок
              armed = true;
              del.classList.add("armed");
              del.textContent = "удалить?";
              t = setTimeout(() => { armed = false; del.classList.remove("armed"); del.textContent = "✕"; }, 3000);
              return;
            }
            clearTimeout(t);
            send({ type: "delete_session", path: s.path });
          };
          div.appendChild(del);
        }
        sessionsEl.appendChild(div);
      }
    },
    thinking_levels(rec) {
      thinkLevels = ((rec.data || {}).levels || []).slice();
      applyThinking();
    },
    stats(rec) { lastStats = rec.data; refreshStatus(); },

    agent_start() { running = true; refreshStatus(); },
    agent_settled(d) { running = false; liveFinish(null); refreshStatus(); if (d && d.aborted) note("остановлено", "muted"); },
    agent_end() { liveFinish(null); },

    message_start(d) {
      if (d.message && d.message.role === "assistant") liveStart();
      else if (d.message && d.message.role === "user") {
        const el = renderMessage(d.message);
        if (el) { feed.appendChild(el); scrollBottom(); }
      }
    },
    message_update(d) {
      if (!live) return;
      const ev = d.assistantMessageEvent;
      if (!ev) return;
      if (ev.type === "text_delta") liveBlock(ev.contentIndex).insertAdjacentHTML("beforeend", esc(ev.delta));
      else if (ev.type === "thinking_delta") {
        const tb = liveBlock(ev.contentIndex, "think").querySelector(".thinkbody");
        tb.insertAdjacentHTML("beforeend", esc(ev.delta));
      } else if (ev.type === "toolcall_start") {
        const det = toolBlock(ev.toolName, null, ev.id);
        det.dataset.tid = ev.id;
        live.blocks.set(ev.contentIndex, det);
        liveEl().appendChild(det);
      } else if (ev.type === "toolcall_end") {
        const det = live.blocks.get(ev.contentIndex);
        if (det && ev.toolCall) {
          det.replaceChildren(det.querySelector("summary") || document.createElement("summary"));
          det.appendChild(toolBodyEl(ev.toolCall.name, ev.toolCall.arguments));
          const sum = det.querySelector(".targs");
          if (sum) sum.textContent = toolSummary(ev.toolCall.name, ev.toolCall.arguments);
        }
      }
      scrollBottom();
    },
    message_end(d) { liveFinish(d.message); scrollBottom(); },

    tool_execution_start(d) {
      const det = feed.querySelector(`details.tool[data-tid="${d.toolCallId}"]`);
      if (det) det.classList.add("toolrun");
    },
    tool_execution_end(d) {
      const det = feed.querySelector(`details.tool[data-tid="${d.toolCallId}"]`);
      if (det) { det.classList.remove("toolrun"); attachResult(det, d); }
    },

    queue_update(d) {
      const q = ((d.steering || []).length) + ((d.followUp || []).length);
      if (q) note(`в очереди: ${q}`, "muted");
    },
    compaction_start() { note("сжимаю контекст…", "muted"); },
    compaction_end() { note("контекст сжат", "muted"); },
    auto_retry_start(d) { note(`повтор ${d.attempt}/${d.maxAttempts} через ${Math.round((d.delayMs || 0) / 1000)}с: ${d.errorMessage || ""}`, "warn"); },

    extension_ui_request(d) { renderDialog(d); },
    extension_error(d) { note(`расширение: ${d.error || ""}`, "warn"); },

    error(d) { note("ошибка: " + (d.message || ""), "err"); },
    pi_exit(d) { note(`процесс pi завершился (код ${d.code}) — переподключаюсь…`, "err"); scheduleReconnect(); },
  };

  // ---------- соединение ----------

  function send(obj) {
    if (ws && ws.readyState === WebSocket.OPEN) ws.send(JSON.stringify(obj));
  }

  function connect() {
    const proto = location.protocol === "https:" ? "wss" : "ws";
    ws = new WebSocket(`${proto}://${location.host}/ai/console/ws`);
    ws.onopen = () => {
      send({ type: "init", cwd: cwdInput.value || "" });
    };
    ws.onmessage = (e) => {
      let rec;
      try { rec = JSON.parse(e.data); } catch { return; }
      const h = handlers[rec.type];
      if (h) h(rec);
      else if (rec.type === "response") { /* ответы команд приходят сюда только при ошибках моста */ }
    };
    ws.onclose = () => { if (!reconnectTimer) scheduleReconnect(); };
  }

  function scheduleReconnect() {
    clearTimeout(reconnectTimer);
    reconnectTimer = setTimeout(() => { reconnectTimer = null; connect(); }, 2000);
  }

  // ---------- ввод ----------

  function doSend() {
    const text = input.value.trim();
    if (!text) return;
    input.value = "";
    input.style.height = "auto";
    send({ type: "prompt", text });
  }

  sendBtn.onclick = doSend;
  stopBtn.onclick = () => send({ type: "abort" });
  $("c-new").onclick = () => send({ type: "new_session", cwd: cwdInput.value });
  $("c-cwd-apply").onclick = () => send({ type: "new_session", cwd: cwdInput.value });
  modelSel.onchange = () => { if (modelSel.value) send({ type: "set_model", id: modelSel.value }); };
  thinkSel.onchange = () => { if (thinkSel.value) send({ type: "set_thinking", level: thinkSel.value }); };

  input.addEventListener("keydown", (e) => {
    if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); doSend(); }
  });
  input.addEventListener("input", () => {
    input.style.height = "auto";
    input.style.height = Math.min(input.scrollHeight, 180) + "px";
  });

  connect();
})();
