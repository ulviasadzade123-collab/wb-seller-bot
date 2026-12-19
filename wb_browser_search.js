// WB Seller Bot — rəqib namizədlərini WB saytında, sizin brauzerinizdə axtarır.
// İstifadə: www.wildberries.ru açın, F12 → Console → bu skripti yapışdırın → Enter.
// Sonra saytın axtarış xanasında istənilən sözü axtarın — skript saytın öz axtarış sorğusunu
// (başlıqları ilə) tutub sizin məhsullar üçün təkrarlayır. Bitəndə wb_rivals.json yüklənəcək,
// həmin faylı Telegram-da bota göndərin.
(async () => {
  const ITEMS = __ITEMS__;  // bot tərəfindən doldurulur: [{nm, q, subject}]
  const PER_QUERY = 60;
  const WAIT_SECONDS = 180;
  const MAX_RECAPTURES = 20;  // açar (token) vaxtı bitəndə neçə dəfə yenidən tutmaq olar
  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
  const extract = (js) => (js && (js.products || (js.data && js.data.products))) || [];
  const isSearch = (u) => /exactmatch/.test(u) && /\/search\?/.test(u) && /[?&]query=/.test(u);

  // ---- 1) Saytın öz axtarış sorğusunu tuturuq (fetch və XHR)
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
    } catch (e) { /* tutmaq alınmasa da saytın sorğusu getsin */ }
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
    } catch (e) { /* yox say */ }
    return xSend.apply(this, arguments);
  };
  const restore = () => { window.fetch = origFetch; XP.open = xOpen; XP.setRequestHeader = xHeader; XP.send = xSend; };

  const WORDS = ["галоши", "сапоги", "кроссовки", "тапочки", "ботинки", "носки"];
  async function capture(reason) {
    const previous = captured;
    captured = null;
    listening = true;
    const word = WORDS[Math.floor(Math.random() * WORDS.length)];
    console.log(`%c👉 ${reason}Saytın yuxarısındakı axtarış xanasına bir söz yazıb Enter basın (məs. ${word}).`,
                "font-size:16px;font-weight:bold;color:#a73afd");
    for (let s = 0; s < WAIT_SECONDS && !captured; s++) await sleep(1000);
    listening = false;
    if (!captured) { captured = previous; return false; }
    console.log("✅ Axtarış sorğusu tutuldu:", captured.url.split("?")[0]);
    return true;
  }

  if (!(await capture(""))) {
    restore();
    console.error("❌ Saytın axtarış sorğusu tutulmadı. Səhifəni yeniləyin (F5), skripti yenidən yapışdırın, "
                  + "sonra saytda axtarış edin.");
    return;
  }

  // ---- 2) Eyni sorğunu öz məhsullarınız üçün təkrarlayırıq
  let lastError = "";
  let recaptures = 0;
  let gaveUp = false;  // açar bitdi, istifadəçi yenidən axtarmadı — tapılanları yükləyirik
  // 498/403 — saytın açarının vaxtı bitib: istifadəçidən yenidən axtarış istəyib təkrar sınayırıq.
  async function search(q) {
    let ps = await searchOnce(q);
    while (!ps.length && /HTTP (498|403)/.test(lastError) && recaptures < MAX_RECAPTURES) {
      recaptures++;
      if (!(await capture("Saytın açarının vaxtı bitdi (" + lastError + "). "))) { gaveUp = true; break; }
      await sleep(1500);
      ps = await searchOnce(q);
    }
    return ps;
  }

  async function searchOnce(q) {
    const u = new URL(captured.url);
    u.searchParams.set("query", q);
    u.searchParams.set("page", "1");
    u.searchParams.set("resultset", "catalog");
    try {
      const r = await origFetch(u.toString(), { headers: captured.headers, credentials: captured.credentials });
      if (!r.ok) { lastError = `HTTP ${r.status}`; return []; }
      return extract(await r.json());
    } catch (e) {
      lastError = String(e).slice(0, 80);
      return [];
    }
  }

  const slim = (p) => {
    const size = (p.sizes || [])[0] || {};
    return {
      id: p.id, name: p.name, brand: p.brand, supplier: p.supplier, supplierId: p.supplierId,
      subjectId: p.subjectId, feedbacks: p.feedbacks,
      price: (size.price && size.price.product) || p.salePriceU || null,
    };
  };

  const out = {};
  let empty = 0;
  console.log(`%c🔎 ${ITEMS.length} məhsul axtarılır...`, "font-weight:bold");
  for (let i = 0; i < ITEMS.length; i++) {
    const it = ITEMS[i];
    let ps = await search(it.q);
    if (!gaveUp && ps.length < 30 && it.subject && it.subject !== it.q) {
      await sleep(700);
      ps = ps.concat(await search(it.subject));
    }
    if (gaveUp || (!ps.length && /HTTP (498|403)/.test(lastError) && recaptures >= MAX_RECAPTURES)) {
      console.error("❌ Axtarış dayandı — indiyə qədər tapılanlar yüklənir. Qalanlar üçün sonra botda "
                    + "/rival_script yeni yazın.");
      break;
    }
    const uniq = new Map();
    ps.forEach((p) => p && p.id && !uniq.has(p.id) && uniq.set(p.id, slim(p)));
    out[it.nm] = [...uniq.values()].slice(0, PER_QUERY * 2);
    if (!uniq.size) empty++;
    console.log(`${i + 1}/${ITEMS.length} ${it.nm}: ${uniq.size} namizəd${uniq.size ? "" : " (" + lastError + ")"}`);
    if (i === 2 && empty === 3) {
      restore();
      console.error(`❌ İlk 3 məhsul üçün heç nə tapılmadı (${lastError}). Bu ekranın şəklini göndərin.`);
      return;
    }
    await sleep(1200 + Math.random() * 1200);  // sayt bizi robot saymasın deyə yavaş gedirik
  }
  restore();

  const blob = new Blob([JSON.stringify({ v: 1, items: out })], { type: "application/json" });
  const a = document.createElement("a");
  a.href = URL.createObjectURL(blob);
  a.download = "wb_rivals.json";
  document.body.appendChild(a);
  a.click();
  const found = Object.values(out).filter((v) => v.length).length;
  console.log(`%c✅ Hazırdır: wb_rivals.json yükləndi (${found}/${ITEMS.length} məhsul). `
              + "Faylı Telegram-da bota göndərin.", "color:green;font-weight:bold");
})();
