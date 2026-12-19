// ==UserScript==
// @name         My Shop — позиции WB
// @namespace    wb-seller-bot
// @version      1.4
// @description  Кнопка «🔎 Позиции» на wildberries.ru: проверяет позиции товаров по частым запросам и отправляет отчёт в бота
// @match        https://www.wildberries.ru/*
// @run-at       document-start
// @grant        GM_xmlhttpRequest
// @grant        GM_getValue
// @grant        GM_setValue
// @grant        unsafeWindow
// @connect      __HOST__
// @updateURL    __SERVER__/positions/rs-positions.user.js?k=__KEY__
// @downloadURL  __SERVER__/positions/rs-positions.user.js?k=__KEY__
// ==/UserScript==
(function () {
  "use strict";
  const SERVER = "__SERVER__", KEY = "__KEY__";
  const page = typeof unsafeWindow !== "undefined" ? unsafeWindow : window;
  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
  const extract = (js) => (js && (js.products || (js.data && js.data.products))) || [];
  const isSearch = (u) => /exactmatch/.test(u) && /\/search\?/.test(u) && /[?&]query=/.test(u);
  const WORDS = ["сапоги", "галоши", "сабо", "носки"];
  // цена для покупателя (после СПП), рейтинг, отзывы; реклама — в log карточки (position там — место без рекламы)
  const price = (x) => {
    const s = (x.sizes || []).find((z) => z && z.price && z.price.product);
    const u = s ? s.price.product : x.salePriceU;
    return u ? Math.round(u / 100) : 0;
  };
  const rating = (x) => x.reviewRating || x.nmReviewRating || x.rating || 0;
  const feedbacks = (x) => x.feedbacks || x.nmFeedbacks || 0;
  const advert = (x) => { const l = x.log; return l && (l.promoPosition || l.cpm || l.tp) ? (l.position || -1) : 0; };

  // ---- поисковый запрос самого сайта (с его ключом wbaas) — ловим fetch и XHR страницы
  let captured = null;
  const toObj = (h) => {
    const o = {};
    if (!h) return o;
    if (typeof Headers !== "undefined" && h instanceof Headers) h.forEach((v, k) => { o[k] = v; });
    else if (Array.isArray(h)) h.forEach(([k, v]) => { o[k] = v; });
    else Object.assign(o, h);
    return o;
  };
  const origFetch = page.fetch.bind(page);
  page.fetch = function (input, init) {
    try {
      const isReq = typeof Request !== "undefined" && input instanceof Request;
      const url = typeof input === "string" ? input : (input && input.url) || String(input);
      if (isSearch(url)) {
        captured = { url: new URL(url, location.href).toString(),
                     headers: Object.assign({}, isReq ? toObj(input.headers) : {}, toObj(init && init.headers)),
                     credentials: (init && init.credentials) || (isReq ? input.credentials : "include") };
      }
    } catch (e) { /* запрос сайта уходит в любом случае */ }
    return origFetch(input, init);
  };
  const XP = page.XMLHttpRequest.prototype, xOpen = XP.open, xHeader = XP.setRequestHeader, xSend = XP.send;
  XP.open = function (m, u) { this.__rsUrl = String(u); this.__rsHeaders = {}; return xOpen.apply(this, arguments); };
  XP.setRequestHeader = function (k, v) { if (this.__rsHeaders) this.__rsHeaders[k] = v; return xHeader.apply(this, arguments); };
  XP.send = function () {
    try {
      if (this.__rsUrl && isSearch(this.__rsUrl)) {
        captured = { url: new URL(this.__rsUrl, location.href).toString(), headers: this.__rsHeaders || {},
                     credentials: this.withCredentials ? "include" : "same-origin" };
      }
    } catch (e) { /* пропускаем */ }
    return xSend.apply(this, arguments);
  };

  // ---- сервер панели
  function api(method, path, body) {
    return new Promise((resolve, reject) => GM_xmlhttpRequest({
      method, url: `${SERVER}${path}${path.includes("?") ? "&" : "?"}k=${encodeURIComponent(KEY)}`,
      data: body ? JSON.stringify(body) : undefined, headers: { "Content-Type": "application/json" }, timeout: 180000,
      onload: (r) => r.status === 200 ? resolve(JSON.parse(r.responseText || "{}"))
                                      : reject(new Error(r.status === 403 ? "ключ устарел — /positions_auto" : "сервер " + r.status)),
      onerror: () => reject(new Error("нет связи с сервером бота")),
      ontimeout: () => reject(new Error("сервер бота не ответил")),
    }));
  }

  // результат не потеряется: если сервер бота перезапускается, пробуем ещё, а потом — при следующем нажатии
  async function sendResult(result) {
    GM_setValue("unsent", JSON.stringify(result));
    for (let attempt = 0; attempt < 4; attempt++) {
      try {
        await api("POST", "/positions/result", result);
        GM_setValue("unsent", "");
        return true;
      } catch (e) {
        ui(`⏳ Сервер бота не отвечает, повтор ${attempt + 1}/3…`, "#c98a00");
        if (attempt < 3) await sleep(30000);
      }
    }
    return false;
  }

  // ---- кнопка
  let button;
  function ui(text, color) {
    if (!button) return;
    button.textContent = text;
    button.style.background = color || "#7b3fe4";
  }
  function addButton() {
    if (button || !document.body) return;
    button = document.createElement("button");
    Object.assign(button.style, { position: "fixed", right: "16px", bottom: "16px", zIndex: 2147483647, border: "0",
      borderRadius: "22px", padding: "11px 16px", font: "600 14px -apple-system, Segoe UI, Roboto, sans-serif",
      color: "#fff", background: "#7b3fe4", boxShadow: "0 4px 14px rgba(0,0,0,.25)", cursor: "pointer" });
    button.addEventListener("click", start);
    document.body.appendChild(button);
    const today = new Date().toISOString().slice(0, 10);
    ui(GM_getValue("done_day") === today ? "🔎 Позиции ✓ сегодня" : "🔎 Позиции", GM_getValue("done_day") === today ? "#1f9d55" : null);
    // идёт проверка (страницу обновили ради нового ключа сайта) или кнопку нажали на другой странице — продолжаем
    if (loadJob() || Date.now() - (GM_getValue("pending") || 0) < 3 * 60 * 1000) run();
  }

  function searchPage() {
    const word = WORDS[Math.floor(Math.random() * WORDS.length)];
    location.href = `https://www.wildberries.ru/catalog/0/search.aspx?search=${encodeURIComponent(word)}`;
  }

  function start() {
    if (running) return;
    GM_setValue("pending", Date.now());
    if (captured) run(); else searchPage();
  }

  // ---- задание сохраняется после каждого запроса: страницу можно обновлять, проверка продолжится
  const JOB_HOURS = 3;
  function loadJob() {
    try {
      const job = JSON.parse(GM_getValue("job") || "null");
      return job && Date.now() - job.started < JOB_HOURS * 3600 * 1000 ? job : null;
    } catch (e) { return null; }
  }
  const saveJob = (job) => GM_setValue("job", job ? JSON.stringify(job) : "");

  // ---- проверка
  let running = false;
  async function waitCapture(seconds) {
    for (let s = 0; s < seconds && !captured; s++) await sleep(1000);
    return !!captured;
  }
  async function pageOnce(q, n) {
    const u = new URL(captured.url);
    u.searchParams.set("query", q); u.searchParams.set("page", String(n));
    u.searchParams.set("resultset", "catalog"); u.searchParams.set("sort", "popular");
    try {
      const r = await origFetch(u.toString(), { headers: captured.headers, credentials: captured.credentials });
      if (!r.ok) return { error: `HTTP ${r.status}` };
      return { products: extract(await r.json()) };
    } catch (e) { return { error: String(e).slice(0, 80) }; }
  }

  async function run() {
    if (running) return;
    running = true;
    GM_setValue("pending", 0);
    try {
      const unsent = GM_getValue("unsent");
      if (unsent) {
        ui("⏳ Отправляю прошлую проверку…");
        if (!(await sendResult(JSON.parse(unsent)))) throw new Error("сервер бота не отвечает — нажмите позже");
      }
      let job = loadJob();
      if (!job) {
        ui("⏳ Беру план из бота…");
        const plan = await api("GET", "/positions/plan");
        if (plan.error) throw new Error(plan.error);
        job = { plan, i: 0, rows: [], done: [], failed: 0, refresh: 0, lastError: "", started: Date.now() };
        saveJob(job);
      }
      job.prices = job.prices || {}; job.ads = job.ads || []; job.market = job.market || {};
      const plan = job.plan, own = new Set(plan.own);
      ui(`⏳ ${job.i}/${plan.items.length}: жду поиск сайта…`);
      if (!(await waitCapture(40))) {
        if (job.refresh++ > 3 + plan.items.length / 5) throw new Error("сайт не даёт ключ поиска — нажмите кнопку позже");
        saveJob(job); searchPage(); return;
      }
      for (; job.i < plan.items.length; job.i++) {
        const it = plan.items[job.i];
        ui(`⏳ ${job.i + 1}/${plan.items.length}: ${it.q}`);
        let ok = false;
        const pages = it.pages || plan.pages, found = [], ads = [];
        let market = null;
        for (let p = 1; p <= pages; p++) {
          const res = await pageOnce(it.q, p);
          if (res.error && /HTTP (498|403)/.test(res.error)) {
            // ключ сайта устарел (раз в ~минуту) — сами открываем поиск: новая страница даст новый ключ,
            // проверка продолжится с этого же запроса
            if (job.refresh++ > 3 + plan.items.length / 5) throw new Error("сайт не даёт ключ поиска — нажмите кнопку позже");
            saveJob(job);
            ui(`🔄 ${job.i + 1}/${plan.items.length}: обновляю ключ сайта…`, "#c98a00");
            await sleep(1500);
            searchPage();
            return;
          }
          if (res.error) { job.lastError = res.error; break; }
          ok = true;
          res.products.forEach((x, k) => {
            if (!x || !own.has(String(x.id))) return;
            const pos = (p - 1) * 100 + k + 1, ad = advert(x);
            found.push([it.q, String(x.id), pos]);
            if (price(x)) job.prices[String(x.id)] = price(x);
            if (ad) ads.push([it.q, String(x.id), pos, ad]);
          });
          // рынок — первые 30 карточек главных запросов
          if (p === 1 && !it.tail) market = res.products.slice(0, 30).filter(Boolean)
            .map((x) => [String(x.id), price(x), rating(x), feedbacks(x), advert(x) ? 1 : 0]);
          if (res.products.length < 100) break;
          await sleep(800 + Math.random() * 700);
        }
        if (ok) {
          job.done.push(it); job.rows.push(...found); job.ads.push(...ads); job.failed = 0;
          if (market) job.market[it.q] = market;
        }
        else if (++job.failed >= 3) break;
        saveJob(Object.assign({}, job, { i: job.i + 1 }));   // после обновления страницы — со следующего запроса
        await sleep(1200 + Math.random() * 1200);   // медленно, чтобы сайт не принял за робота
      }
      saveJob(null);
      if (!job.done.length) throw new Error("WB не ответил (" + job.lastError + ")");
      ui("⏳ Отправляю в бота…");
      const sent = await sendResult({ v: 1, kind: "positions", pages: plan.pages, total: plan.items.length,
                                      own: plan.own, done: job.done, rows: job.rows, offset: plan.offset,
                                      tail_total: plan.tail_total, tail_done: job.done.filter((x) => x.tail).length,
                                      prices: job.prices, ads: job.ads, market: job.market });
      if (!sent) throw new Error("сервер бота не ответил — результат сохранён, нажмите кнопку позже");
      GM_setValue("done_day", new Date().toISOString().slice(0, 10));
      ui(`✅ ${job.done.length} запросов — отчёт в боте`, "#1f9d55");
    } catch (e) {
      ui("❌ " + e.message.slice(0, 80), "#d64545");
    } finally {
      running = false;
    }
  }

  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", addButton);
  else addButton();
})();
