// WB Seller Bot — позиции ваших товаров в поиске WB (запускается в вашем браузере).
// www.wildberries.ru → Ctrl+Shift+J (Console) → вставить скрипт → Enter → поискать любое слово на сайте.
// Скрипт берёт поисковый запрос сайта (с его ключом) и повторяет его для частых запросов.
// В конце скачается wb_positions.json — отправьте его боту.
(async () => {
  const ITEMS = __ITEMS__;  // заполняет бот: [{q, count, subject}]
  const OWN = new Set(__OWN__);  // nmId ваших карточек
  const PAGES = __PAGES__;
  const WAIT_SECONDS = 180;
  const MAX_RECAPTURES = 20;
  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
  const extract = (js) => (js && (js.products || (js.data && js.data.products))) || [];
  const isSearch = (u) => /exactmatch/.test(u) && /\/search\?/.test(u) && /[?&]query=/.test(u);

  // ---- 1) Ловим поисковый запрос самого сайта (fetch и XHR)
  let captured = null;
  let listening = false;
  const toObj = (h) => {
    const o = {};
    if (!h) return o;
    if (typeof Headers !== "undefined" && h instanceof Headers) h.forEach((v, k) => { o[k] = v; });
    else if (Array.isArray(h)) h.forEach(([k, v]) => { o[k] = v; });
    else Object.assign(o, h);
    return o;
  };
  const origFetch = window.fetch;
  window.fetch = function (input, init) {
    try {
      const isReq = typeof Request !== "undefined" && input instanceof Request;
      const url = typeof input === "string" ? input : (input && input.url) || String(input);
      if (listening && !captured && isSearch(url)) {
        captured = {
          url: new URL(url, location.href).toString(),
          headers: Object.assign({}, isReq ? toObj(input.headers) : {}, toObj(init && init.headers)),
          credentials: (init && init.credentials) || (isReq ? input.credentials : "include"),
        };
      }
    } catch (e) { /* запрос сайта уходит в любом случае */ }
    return origFetch.apply(this, arguments);
  };
  const XP = XMLHttpRequest.prototype;
  const xOpen = XP.open, xHeader = XP.setRequestHeader, xSend = XP.send;
  XP.open = function (m, u) { this.__rsUrl = String(u); this.__rsHeaders = {}; return xOpen.apply(this, arguments); };
  XP.setRequestHeader = function (k, v) { if (this.__rsHeaders) this.__rsHeaders[k] = v; return xHeader.apply(this, arguments); };
  XP.send = function () {
    try {
      if (listening && !captured && this.__rsUrl && isSearch(this.__rsUrl)) {
        captured = { url: new URL(this.__rsUrl, location.href).toString(), headers: this.__rsHeaders || {},
                     credentials: this.withCredentials ? "include" : "same-origin" };
      }
    } catch (e) { /* пропускаем */ }
    return xSend.apply(this, arguments);
  };
  const restore = () => { window.fetch = origFetch; XP.open = xOpen; XP.setRequestHeader = xHeader; XP.send = xSend; };

  const WORDS = ["галоши", "сапоги", "кроссовки", "тапочки", "ботинки"];
  async function capture(reason) {
    const previous = captured;
    captured = null;
    listening = true;
    const word = WORDS[Math.floor(Math.random() * WORDS.length)];
    console.log(`%c👉 ${reason}Введите любое слово в поиск сайта вверху и нажмите Enter (например, ${word}).`,
                "font-size:16px;font-weight:bold;color:#a73afd");
    for (let s = 0; s < WAIT_SECONDS && !captured; s++) await sleep(1000);
    listening = false;
    if (!captured) { captured = previous; return false; }
    console.log("✅ Поисковый запрос сайта пойман:", captured.url.split("?")[0]);
    return true;
  }

  if (!(await capture(""))) {
    restore();
    console.error("❌ Поиск сайта не пойман. Обновите страницу (F5), вставьте скрипт заново и поищите слово на сайте.");
    return;
  }

  // ---- 2) Повторяем этот запрос для каждого частого запроса, по PAGES страниц
  let lastError = "";
  let recaptures = 0;
  let gaveUp = false;
  async function pageOnce(q, page) {
    const u = new URL(captured.url);
    u.searchParams.set("query", q);
    u.searchParams.set("page", String(page));
    u.searchParams.set("resultset", "catalog");
    u.searchParams.set("sort", "popular");
    try {
      const r = await origFetch(u.toString(), { headers: captured.headers, credentials: captured.credentials });
      if (!r.ok) { lastError = `HTTP ${r.status}`; return null; }
      return extract(await r.json());
    } catch (e) {
      lastError = String(e).slice(0, 80);
      return null;
    }
  }
  // 498/403 — ключ сайта устарел: просим поискать ещё раз и повторяем.
  async function page(q, n) {
    let ps = await pageOnce(q, n);
    while (ps === null && /HTTP (498|403)/.test(lastError) && recaptures < MAX_RECAPTURES) {
      recaptures++;
      if (!(await capture("Ключ сайта устарел (" + lastError + "). "))) { gaveUp = true; break; }
      await sleep(1500);
      ps = await pageOnce(q, n);
    }
    return ps;
  }

  const rows = [];
  const done = [];
  let failedInRow = 0;
  console.log(`%c🔎 Проверяю ${ITEMS.length} запросов, первые ${PAGES * 100} мест...`, "font-weight:bold");
  for (let i = 0; i < ITEMS.length && !gaveUp; i++) {
    const it = ITEMS[i];
    const mine = [];
    let ok = false;
    for (let p = 1; p <= PAGES; p++) {
      const ps = await page(it.q, p);
      if (ps === null) break;
      ok = true;
      ps.forEach((x, k) => { if (x && OWN.has(String(x.id))) mine.push([String(x.id), (p - 1) * 100 + k + 1]); });
      if (ps.length < 100) break;
      await sleep(800 + Math.random() * 700);
    }
    if (ok) {
      done.push(it);
      mine.forEach(([nm, pos]) => rows.push([it.q, nm, pos]));
      failedInRow = 0;
    } else if (++failedInRow >= 3) {
      console.error(`❌ WB не отвечает 3 запроса подряд (${lastError}) — сохраняю то, что успел.`);
      break;
    }
    const best = mine.length ? Math.min(...mine.map((m) => m[1])) : null;
    console.log(`${i + 1}/${ITEMS.length} «${it.q}»: ${ok ? (best ? "ваш товар на " + best + " месте" : "ваших нет") : lastError}`);
    await sleep(1200 + Math.random() * 1200);  // медленно, чтобы сайт не принял за робота
  }
  restore();

  if (!done.length) {
    console.error(`❌ Ни один запрос не прошёл (${lastError}). Пришлите боту снимок этого экрана.`);
    return;
  }
  const dest = new URL(captured.url).searchParams.get("dest") || "";
  const blob = new Blob([JSON.stringify({ v: 1, kind: "positions", dest, pages: PAGES, total: ITEMS.length, own: [...OWN], done, rows })],
                        { type: "application/json" });
  const a = document.createElement("a");
  a.href = URL.createObjectURL(blob);
  a.download = "wb_positions.json";
  document.body.appendChild(a);
  a.click();
  console.log(`%c✅ Готово: скачан wb_positions.json (${done.length}/${ITEMS.length} запросов). Отправьте его боту.`,
              "color:green;font-weight:bold");
})();
