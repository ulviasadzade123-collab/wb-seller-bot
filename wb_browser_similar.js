// WB Seller Bot — поиск ОДИНАКОВЫХ товаров через «Похожие» самого WB (визуальная нейросеть WB).
// Использование: откройте www.wildberries.ru, Ctrl+Shift+J (Console), вставьте скрипт → Enter.
// Затем откройте карточку ЛЮБОГО своего товара и прокрутите вниз до «Похожие товары».
// Скрипт запомнит запросы этих блоков и повторит их для всех ваших товаров.
// В конце скачается wb_rivals.json — отправьте его боту в Telegram.
(async () => {
  const ITEMS = __ITEMS__;  // бот подставляет: [{nm, q, subject}]
  const WAIT_SECONDS = 180;
  const EXTRA_SECONDS = 20;  // после первого блока ждём ещё, чтобы поймать остальные блоки
  const MAX_RECAPTURES = 20;
  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
  const pageNm = () => ((location.pathname.match(/catalog\/(\d+)/) || [])[1] || "");

  // ---- товары из ответа: массив объектов с id/nmId или массив nmId под ключом nms/ids/products
  function extract(js) {
    const out = [];
    const walk = (v, depth) => {
      if (!v || depth > 6 || out.length > 400) return;
      if (Array.isArray(v)) { v.forEach((x) => walk(x, depth + 1)); return; }
      if (typeof v !== "object") return;
      for (const [k, val] of Object.entries(v)) {
        if (Array.isArray(val) && /^(nms?|ids?|nmids?|products?|items?)$/i.test(k)) {
          val.forEach((x) => {
            if (typeof x === "number" && x > 100000) out.push({ id: x });
            else if (x && typeof x === "object" && (x.id || x.nmId || x.nmID)) out.push(x);
          });
        } else if (val && typeof val === "object") {
          walk(val, depth + 1);
        }
      }
    };
    walk(js, 0);
    return out;
  }

  // ---- 1) Перехват запросов блоков «Похожие» на открытой карточке
  let listening = false;
  const templates = new Map();  // путь → {url, nm, headers, credentials}
  const toObj = (h) => {
    const o = {};
    if (!h) return o;
    if (typeof Headers !== "undefined" && h instanceof Headers) h.forEach((v, k) => { o[k] = v; });
    else if (Array.isArray(h)) h.forEach(([k, v]) => { o[k] = v; });
    else Object.assign(o, h);
    return o;
  };
  // Только блоки рекомендаций («Похожие», «С этим покупают»…). u-card/cards — это детали карточек списка,
  // их адрес с подменой nm бессмыслен, а повтор быстро получает 498.
  const RECOM = /recom|similar|visual/i;
  function consider(url, headers, credentials, js) {
    const nm = pageNm();
    if (!listening || !nm || !url.includes(nm) || !RECOM.test(url.split("?")[0])) return;
    const found = extract(js).filter((p) => String(p.id || p.nmId || p.nmID) !== nm);
    if (found.length < 3) return;
    const key = url.split("?")[0];
    if (!templates.has(key)) {
      templates.set(key, { url: new URL(url, location.href).toString(), nm, headers, credentials });
      console.log(`✅ Пойман блок: ${key} (${found.length} товаров)`);
    }
  }
  const origFetch = window.fetch;
  window.fetch = async function (input, init) {
    const res = await origFetch.apply(this, arguments);
    try {
      const isReq = typeof Request !== "undefined" && input instanceof Request;
      const url = typeof input === "string" ? input : (input && input.url) || String(input);
      if (listening && pageNm() && url.includes(pageNm())) {
        const js = await res.clone().json();
        consider(url, Object.assign({}, isReq ? toObj(input.headers) : {}, toObj(init && init.headers)),
                 (init && init.credentials) || (isReq ? input.credentials : "include"), js);
      }
    } catch (e) { /* не JSON — пропускаем */ }
    return res;
  };
  const XP = XMLHttpRequest.prototype;
  const xOpen = XP.open, xHeader = XP.setRequestHeader, xSend = XP.send;
  XP.open = function (m, u) { this.__rsUrl = String(u); this.__rsHeaders = {}; return xOpen.apply(this, arguments); };
  XP.setRequestHeader = function (k, v) { if (this.__rsHeaders) this.__rsHeaders[k] = v; return xHeader.apply(this, arguments); };
  XP.send = function () {
    const xhr = this;
    try {
      xhr.addEventListener("load", () => {
        try { consider(xhr.__rsUrl, xhr.__rsHeaders || {}, xhr.withCredentials ? "include" : "same-origin",
                       JSON.parse(xhr.responseText)); } catch (e) { /* не JSON */ }
      });
    } catch (e) { /* пропускаем */ }
    return xSend.apply(this, arguments);
  };
  const restore = () => { window.fetch = origFetch; XP.open = xOpen; XP.setRequestHeader = xHeader; XP.send = xSend; };

  async function capture(reason) {
    templates.clear();
    listening = true;
    console.log(`%c👉 ${reason}Откройте карточку ЛЮБОГО своего товара и прокрутите вниз до «Похожие товары».`,
                "font-size:16px;font-weight:bold;color:#a73afd");
    for (let s = 0; s < WAIT_SECONDS && !templates.size; s++) await sleep(1000);
    if (templates.size) {
      console.log(`⏳ Жду ещё ${EXTRA_SECONDS} сек. — прокрутите страницу до конца, чтобы поймать все блоки.`);
      await sleep(EXTRA_SECONDS * 1000);
    }
    listening = false;
    return templates.size > 0;
  }

  if (!(await capture(""))) {
    restore();
    console.error("❌ Блок «Похожие» не пойман. Обновите страницу (F5), вставьте скрипт заново, "
                  + "откройте карточку своего товара и прокрутите до «Похожие товары».");
    return;
  }

  // ---- 2) Повторяем пойманные запросы для каждого своего товара
  let lastError = "";
  let recaptures = 0;
  let gaveUp = false;
  async function fetchFor(t, nm) {
    const url = t.url.split(t.nm).join(nm);
    try {
      const r = await origFetch(url, { headers: t.headers, credentials: t.credentials });
      if (!r.ok) { lastError = `HTTP ${r.status}`; return null; }
      return extract(await r.json());
    } catch (e) { lastError = String(e).slice(0, 80); return null; }
  }
  // Повторяем все пойманные блоки; ключ сайта переловим, только если НИ ОДИН блок не ответил.
  async function tryAll(nm) {
    const all = [];
    let ok = 0, blocked = false;
    for (const t of [...templates.values()]) {
      const ps = await fetchFor(t, nm);
      if (ps !== null) { ok++; ps.forEach((p, i) => all.push({ p, rank: i })); }
      else if (/HTTP (498|403)/.test(lastError)) blocked = true;
      await sleep(700 + Math.random() * 700);
    }
    return { all, ok, blocked };
  }
  async function similar(nm) {
    let res = await tryAll(nm);
    while (!res.ok && res.blocked && recaptures < MAX_RECAPTURES && !gaveUp) {
      recaptures++;
      if (!(await capture("Срок ключа сайта истёк (" + lastError + "). "))) { gaveUp = true; break; }
      await sleep(1500);
      res = await tryAll(nm);
    }
    return res.all;
  }

  const slim = (p, rank) => {
    const size = (p.sizes || [])[0] || {};
    return {
      id: p.id || p.nmId || p.nmID, name: p.name || p.imtName || "", brand: p.brand || "",
      supplier: p.supplier || "", supplierId: p.supplierId, subjectId: p.subjectId,
      price: (size.price && size.price.product) || p.salePriceU || null, visual: true, rank,
    };
  };

  const out = {};
  let empty = 0;
  console.log(`%c🔎 Ищу одинаковые товары для ${ITEMS.length} артикулов...`, "font-weight:bold");
  for (let i = 0; i < ITEMS.length; i++) {
    const it = ITEMS[i];
    const found = await similar(it.nm);
    const uniq = new Map();
    found.forEach(({ p, rank }) => {
      const id = String(p.id || p.nmId || p.nmID || "");
      if (id && id !== it.nm && !uniq.has(id)) uniq.set(id, slim(p, rank));
    });
    out[it.nm] = [...uniq.values()].slice(0, 150);
    if (!uniq.size) empty++;
    console.log(`${i + 1}/${ITEMS.length} ${it.nm}: ${uniq.size} кандидатов${uniq.size ? "" : " (" + lastError + ")"}`);
    if (gaveUp) { console.error("❌ Поиск остановлен — скачиваю найденное. Остальное: /rival_script yeni"); break; }
    if (i === 2 && empty === 3) {
      restore();
      console.error(`❌ Для первых 3 товаров ничего не найдено (${lastError}). Пришлите снимок экрана.`);
      return;
    }
    await sleep(800 + Math.random() * 800);
  }
  restore();

  const blob = new Blob([JSON.stringify({ v: 2, mode: "similar", items: out })], { type: "application/json" });
  const a = document.createElement("a");
  a.href = URL.createObjectURL(blob);
  a.download = "wb_rivals.json";
  document.body.appendChild(a);
  a.click();
  const done = Object.values(out).filter((v) => v.length).length;
  console.log(`%c✅ Готово: wb_rivals.json скачан (${done}/${ITEMS.length} товаров). Отправьте файл боту.`,
              "color:green;font-weight:bold");
})();
