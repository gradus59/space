// Живая headless-проверка консоли: селектор размышлений, чипы статусов расширений.
// Запуск: node <скрипт> — сервер поднимается сам на :8877 с фейковым pi (fake_pi_rpc.py).
"use strict";
const { chromium } = require("playwright-core");
const { spawnSync, spawn } = require("child_process");
const fs = require("fs");
const os = require("os");
const path = require("path");

// repository root: data/core/ai/ -> up three levels
const SPACE = path.resolve(__dirname, "..", "..", "..");
const PORT = 8877;

function sh(cmd, args, opts = {}) {
  const r = spawnSync(cmd, args, { encoding: "utf8", shell: false, ...opts });
  if (r.status !== 0) throw new Error(`${cmd} failed: ${r.stdout}\n${r.stderr}`);
  return r.stdout;
}

(async () => {
  const dataDir = fs.mkdtempSync(path.join(os.tmpdir(), "space-headless-"));
  const cwdDir = fs.mkdtempSync(path.join(os.tmpdir(), "space-cwd-"));
  const sessDir = fs.mkdtempSync(path.join(os.tmpdir(), "space-sess-"));
  const py = `${SPACE}/data/core/server/.venv/Scripts/python.exe`;
  const fake = `${SPACE}/data/core/ai/fake_pi_rpc.py`;
  // сессии: «текущая» (cur, без кнопки удаления) и «старая» (old, удалим кликами)
  const sessCur = path.join(sessDir, "cur.jsonl");
  const sessOld = path.join(sessDir, "old.jsonl");
  const cwdHeader = JSON.stringify({ cwd: "E:\\projects\\space" });
  fs.writeFileSync(sessCur, cwdHeader + "\n" +
    JSON.stringify({ type: "message", message: { role: "user", content: "текущий разговор" } }) + "\n");
  fs.writeFileSync(sessOld, cwdHeader + "\n" +
    JSON.stringify({ type: "message", message: { role: "user", content: "старый разговор подольше" } }) + "\n");
  const env = {
    ...process.env, SPACE_DATA: dataDir, SPACE_PORT: String(PORT),
    SPACE_CONSOLE_PI_CMD: JSON.stringify([py, fake]),
    SPACE_CONSOLE_SESSIONS: sessDir, SPACE_FAKE_SESSION_FILE: sessCur,
  };
  const srv = spawn(py, ["-m", "uvicorn", "app:app", "--host", "127.0.0.1", "--port", String(PORT)],
    { cwd: `${SPACE}/data/core/server`, env, stdio: ["ignore", "pipe", "pipe"] });
  const errBuf = [];
  srv.stderr.on("data", (d) => errBuf.push(String(d)));

  const checks = [];
  const check = (name, cond) => { checks.push([name, !!cond]); console.log((cond ? "  ok  " : "FAIL  ") + name); };

  try {
    let up = false;
    for (let i = 0; i < 40 && !up; i++) {
      await new Promise((r) => setTimeout(r, 250));
      try { sh(path.join(process.env.SystemRoot || "C:\\Windows", "System32", "curl.exe"), ["-s", "-o", "NUL", `http://127.0.0.1:${PORT}/ai/console`]); up = true; } catch {}
    }
    if (!up) throw new Error("server did not start:\n" + errBuf.join("").slice(-1500));

    const browser = await chromium.launch({
      executablePath: process.env.SPACE_CHROME || "C:/Program Files/Google/Chrome/Application/chrome.exe",
      headless: true,
    });
    const page = await browser.newPage();
    const jsErrors = [];
    page.on("pageerror", (e) => jsErrors.push(String(e)));
    const wsErrors = [];
    page.on("console", (m) => { if (m.type() === "error") wsErrors.push(m.text()); });

    await page.goto(`http://127.0.0.1:${PORT}/ai/console`, { waitUntil: "networkidle" });

    // снапшот пришёл: селектор размышлений заполнен и виден (фейк отдаёт 4 уровня)
    await page.waitForSelector("#c-think:not([hidden])", { timeout: 5000 });
    const opts = await page.$$eval("#c-think option", (os2) => os2.map((o) => o.value));
    check("селектор размышлений заполнен уровнями", opts.join(",") === "off,low,medium,high");
    check("текущий уровень из state (medium) выбран", await page.$eval("#c-think", (s) => s.value) === "medium");

    // смена уровня -> set_thinking_level -> свежий state с thinkingLevel=high
    await page.selectOption("#c-think", "high");
    await page.waitForFunction(() => document.getElementById("c-think").value === "high", null, { timeout: 5000 });
    check("переключение размышлений на high подтверждено", true);

    // статус расширения (как коннектор): setStatus -> чип «vpn: on»
    await page.fill("#c-input", "status");
    await page.click("#c-send");
    await page.waitForSelector("#c-extstat .statchip", { timeout: 5000 });
    const chip = await page.$eval("#c-extstat .statchip", (c) => c.textContent.trim());
    const chipTitle = await page.$eval("#c-extstat .statchip", (c) => c.title);
    check("чип статуса коннектора «vpn: on» появился", chip === "vpn: on");
    check("чип подписан ключом расширения", /connector/.test(chipTitle));

    // сессии: список, кнопка удаления только у не-текущей, двухшаговое удаление
    await page.click("#c-sessdrop summary");
    await page.waitForSelector("#c-sessions .sessitem", { timeout: 5000 });
    const items = await page.$$eval("#c-sessions .sessitem", (ns) => ns.map((n) => n.textContent));
    check("в списке две сессии", items.length === 2);
    const delBtns = await page.$$("#c-sessions .sessdel");
    check("кнопка удаления только у не-текущей (одна)", delBtns.length === 1);
    await delBtns[0].click();
    const armed = await delBtns[0].evaluate((b) => b.textContent);
    check("первый клик — подтверждение «удалить?»", /удалить/.test(armed));
    await delBtns[0].click();
    await page.waitForFunction(() =>
      document.querySelectorAll("#c-sessions .sessitem").length === 1, null, { timeout: 5000 });
    check("второй клик — сессия удалена из списка", true);
    check("файл сессии удалён с диска", !fs.existsSync(sessOld));

    check("JS-ошибок на странице нет", jsErrors.length === 0);

    await browser.close();
  } finally {
    srv.kill();
  }

  const failed = checks.filter(([, ok]) => !ok);
  console.log(`\n${checks.length - failed.length}/${checks.length} проверок прошло`);
  process.exit(failed.length ? 1 : 0);
})().catch((e) => { console.error("FAIL " + e.message); process.exit(1); });
