"""
Avtomatik rəqib axtarışı (WB Seller Bot üçün).

Hər öz məhsulu üçün WB-də namizədlər tapılır və bu ardıcıllıqla qiymətləndirilir:
  1) şəkil oxşarlığı — öz kart şəkilləri + müştəri rəylərindəki şəkillər (feedbacks-api)
     rəqibin ilk şəkilləri ilə müqayisə olunur (aHash + dHash);
  2) ad oxşarlığı — sözlərin kökləri üzrə;
  3) parametrlər — eyni predmet (subject) və xarakteristikaların üst-üstə düşməsi.

Namizəd mənbələri növbə ilə yoxlanır (bəziləri serverdən bloklana bilər, /rival_probe
hansının işlədiyini göstərir): WB "похожие" (vizual), sayt axtarışı (www/global
__internal proxy-ləri, u-search, search.wb.ru).

Əmrlər:
  /find_rivals              — bütün öz məhsullar üçün (fonda işləyir)
  /find_rivals <nmId|link>  — bir məhsul üçün
  /rivals_of <nmId>         — saxlanmış nəticələr
  /rivals_track             — tapılan ilk N rəqibi gündəlik izləməyə əlavə et
  /rival_probe              — WB mənbələrinin serverdən əlçatanlığı
"""
from __future__ import annotations

import asyncio
import io
import json
import math
import logging
import os
import re
import sqlite3
from datetime import datetime
from urllib.parse import quote

import httpx
from PIL import Image
from telegram import InputFile, Update
from telegram.ext import Application, CommandHandler, ContextTypes, MessageHandler, filters

import competitors as comp
import product_match
from wb_api import WBClient

log = logging.getLogger(__name__)

ADMIN_ID = comp.ADMIN_ID
DB_PATH = comp.DB_PATH
LAST_FILE = os.path.join(os.path.dirname(DB_PATH), "wb_rivals_last.json")   # для /rivals_recheck
RIVALS_PER_PRODUCT = int(os.getenv("RIVALS_PER_PRODUCT", "5"))
CANDIDATES_TO_SCORE = int(os.getenv("RIVAL_CANDIDATES_TO_SCORE", "40"))
# «Тот же товар» (100%): главное фото совпадает почти точно (pHash ≤ EXACT_MAX из 64 бит)
# или минимум 2 разных фото продавца совпадают (каждое ≤ SAME_MAX). Похожие товары не показываются.
EXACT_MAX = int(os.getenv("RIVAL_EXACT_MAX_DIST", "4"))
SAME_MAX = int(os.getenv("RIVAL_SAME_MAX_DIST", "6"))
CLOSE_MAX = int(os.getenv("RIVAL_CLOSE_MAX_DIST", "14"))   # для кого подгружать имя продавца
RIVAL_PHOTOS = 5
AI_CANDIDATES = int(os.getenv("RIVAL_AI_CANDIDATES", "16"))   # сколько лучших кандидатов проверяет ИИ
REVIEW_PHOTOS = int(os.getenv("RIVAL_REVIEW_PHOTOS", "6"))
MIN_SCORE = float(os.getenv("RIVAL_MIN_SCORE", "0.3"))  # bundan aşağı oxşarlıq rəqib sayılmır
W_IMG, W_NAME, W_PARAMS = 0.5, 0.3, 0.2

_wb = WBClient(
    os.getenv("WB_API_TOKEN", "").strip(),
    marketplace_token=os.getenv("WB_FBS_API_TOKEN", "").strip(),
    content_token=os.getenv("WB_CONTENT_API_TOKEN", "").strip(),
)

_DEST = "-1257786"
_SEARCH_QS = (f"ab_testing=false&appType=1&curr=rub&dest={_DEST}&lang=ru&page=1"
              f"&query={{q}}&resultset=catalog&sort=popular&spp=30&suppressSpellcheck=false")
SEARCH_SOURCES = [
    ("www __internal v18", f"https://www.wildberries.ru/__internal/u-search/exactmatch/ru/common/v18/search?{_SEARCH_QS}", comp.HEADERS),
    ("global __internal v18", f"https://global.wildberries.ru/__internal/u-search/exactmatch/ru/common/v18/search?{_SEARCH_QS}", comp.GLOBAL_HEADERS),
    ("u-search v18", f"https://u-search.wb.ru/exactmatch/ru/common/v18/search?{_SEARCH_QS}", comp.HEADERS),
    ("search v9", f"https://search.wb.ru/exactmatch/ru/common/v9/search?{_SEARCH_QS}", comp.HEADERS),
    ("search v5 global", f"https://search.wb.ru/exactmatch/ru/common/v5/search?{_SEARCH_QS}", comp.GLOBAL_HEADERS),
]
_VISUAL_QS = f"ab_testing=false&appType=1&curr=rub&dest={_DEST}&lang=ru&query={{q}}&resultset=catalog&spp=30"
VISUAL_SOURCES = [
    ("www __internal visual", f"https://www.wildberries.ru/__internal/recom/visual/ru/common/v5/search?{_VISUAL_QS}", comp.HEADERS),
    ("recom visual", f"https://recom.wb.ru/visual/ru/common/v5/search?{_VISUAL_QS}", comp.HEADERS),
    ("recom visual global", f"https://recom.wb.ru/visual/ru/common/v5/search?{_VISUAL_QS}", comp.GLOBAL_HEADERS),
]
_working: dict[str, tuple] = {}  # "search"/"visual" → işləyən mənbə (yadda saxlanır)
_running = False


# ---------------------------------------------------------------- DB
def init_db() -> None:
    with sqlite3.connect(DB_PATH) as c:
        c.execute("""CREATE TABLE IF NOT EXISTS auto_rivals(
            own_nm TEXT NOT NULL, rival_nm TEXT NOT NULL,
            score REAL, img REAL, name REAL, params REAL,
            title TEXT, seller TEXT, found_at TEXT,
            PRIMARY KEY(own_nm, rival_nm))""")


def save_results(own_nm: str, rows: list[dict]) -> None:
    now = datetime.now(comp.TZ).isoformat()
    with sqlite3.connect(DB_PATH) as c:
        c.execute("DELETE FROM auto_rivals WHERE own_nm=?", (own_nm,))
        c.executemany(
            "INSERT INTO auto_rivals VALUES(?,?,?,?,?,?,?,?,?)",
            [(own_nm, r["nm"], r["score"], r["img"], r["name"], r["params"],
              r.get("title", ""), r.get("seller", ""), now) for r in rows])


def load_results(own_nm: str | None = None) -> list[tuple]:
    q = "SELECT own_nm,rival_nm,score,img,name,params,title,seller FROM auto_rivals"
    args: tuple = ()
    if own_nm:
        q += " WHERE own_nm=?"
        args = (own_nm,)
    with sqlite3.connect(DB_PATH) as c:
        return c.execute(q + " ORDER BY own_nm, score DESC", args).fetchall()


# ---------------------------------------------------------------- mətn oxşarlığı
_WORD = re.compile(r"[a-zа-я0-9]+")


def _tokens(text: str) -> set[str]:
    text = (text or "").lower().replace("ё", "е")
    return {w[:5] for w in _WORD.findall(text) if len(w) >= 3}


def _jaccard(a: set, b: set) -> float:
    return len(a & b) / len(a | b) if a and b else 0.0


# ---------------------------------------------------------------- şəkil oxşarlığı
_DCT = [[math.cos(math.pi * (2 * x + 1) * u / 64) for x in range(32)] for u in range(8)]


def _phash(im: Image.Image) -> int:
    """pHash: DCT 32×32 → 8×8 низких частот, порог по медиане (64 бита)."""
    px = list(im.resize((32, 32), Image.LANCZOS).getdata())
    rows = [px[i * 32:(i + 1) * 32] for i in range(32)]
    tmp = [[sum(r[x] * _DCT[u][x] for x in range(32)) for u in range(8)] for r in rows]
    coeffs = [tmp_v for v in range(8) for tmp_v in
              [sum(tmp[y][u] * _DCT[v][y] for y in range(32)) for u in range(8)]]
    med = sorted(coeffs[1:])[len(coeffs) // 2]
    bits = 0
    for c in coeffs:
        bits = (bits << 1) | (1 if c > med else 0)
    return bits


def _hashes(img_bytes: bytes) -> tuple[int, int]:
    """(pHash, pHash зеркала) по центру фото без 8% краёв (рамки, плашки, фон)."""
    im = Image.open(io.BytesIO(img_bytes)).convert("L")
    w, h = im.size
    im = im.crop((int(w * .08), int(h * .08), int(w * .92), int(h * .92)))
    return _phash(im), _phash(im.transpose(Image.FLIP_LEFT_RIGHT))


def _pair(o: tuple[int, int], c: tuple[int, int]) -> int:
    return min(comp.hamming(o[0], c[0]), comp.hamming(o[0], c[1]))


def _img_distance(own: list, other: list) -> int:
    """Минимальное расстояние Хэмминга между любыми фото (с учётом зеркала). 64 — нет данных."""
    own, other = [h for h in own if h], [h for h in other if h]
    if not own or not other:
        return 64
    return min(_pair(o, c) for o in own for c in other)


def _is_same(own: list, other: list) -> bool:
    """Тот же товар: совпало главное фото с главным, или ≥ 2 разных фото продавца (общая таблица размеров — не в счёт)."""
    if own and other and own[0] and other[0] and _pair(own[0], other[0]) <= EXACT_MAX:
        return True
    other_ok = [c for c in other if c]
    matched = sum(1 for o in own if o and other_ok and min(_pair(o, c) for c in other_ok) <= SAME_MAX)
    return matched >= 2


def _label(row: dict) -> str:
    ai = row.get("ai")
    if ai:
        verdict = "🟢 тот же товар" if row.get("same") else "⚪ не тот же"
        return f"{verdict} (ИИ {ai.get('confidence', 0)}%: {str(ai.get('reason') or '')[:40]})"
    return "🟢 тот же товар" if row.get("same") else "⚪ не тот же"


async def _download_hashes(client: httpx.AsyncClient, urls: list[str]) -> list[tuple[int, int]]:
    async def one(url):
        try:
            r = await client.get(url)
            if r.status_code == 200:
                return _hashes(r.content)
        except Exception:
            pass
        return None
    return list(await asyncio.gather(*(one(u) for u in urls)))   # None — фото не скачалось (порядок важен)


async def _download_bytes(client: httpx.AsyncClient, urls: list[str]) -> list[bytes]:
    async def one(url):
        try:
            r = await client.get(url)
            return r.content if r.status_code == 200 else None
        except Exception:
            return None
    return [b for b in await asyncio.gather(*(one(u) for u in urls)) if b]


async def _ai_verdicts(client: httpx.AsyncClient, own: dict, cands: list[dict]) -> bool:
    """ИИ смотрит на сам товар на фото. True — проверка прошла (c["same"] выставлен по ИИ)."""
    if not product_match.enabled():
        return False
    picked = cands[:AI_CANDIDATES] + [c for c in cands[AI_CANDIDATES:] if c.get("same")]
    try:
        own_images = await _download_bytes(client, own.get("photos_big") or own["photos"])
        rival_images = await asyncio.gather(*(
            _download_bytes(client, [f"{c['_base']}/images/c516x688/{i}.webp" for i in (1, 2)]) for c in picked))
        verdicts = await product_match.judge(own_images, [(c["nm"], imgs) for c, imgs in zip(picked, rival_images)])
    except Exception as exc:
        log.warning("AI product check failed for %s: %s", own["nm"], exc)
        own["ai_error"] = product_match.describe_error(exc)
        return False
    for c in cands:
        v = verdicts.get(c["nm"])
        c["ai"] = v
        c["same"] = bool(v and v["same"])
    return True


async def _basket_base(client: httpx.AsyncClient, nm: int) -> tuple[str, dict | None]:
    """Basket host + card.json. Uğursuz olsa təxmini host və None."""
    try:
        host, card = await comp._find_basket(client, nm)
        return f"https://{host}/{comp._basket_path(nm)}", card
    except Exception:
        host = f"basket-{comp._guess_basket(nm // 100000):02d}.wbbasket.ru"
        return f"https://{host}/{comp._basket_path(nm)}", None


# ---------------------------------------------------------------- namizəd mənbələri
def _products(js) -> list[dict]:
    if not isinstance(js, dict):
        return []
    return js.get("products") or (js.get("data") or {}).get("products") or []


async def _try_sources(kind: str, sources: list, query: str) -> list[dict]:
    order = [_working[kind]] + [s for s in sources if s != _working[kind]] if kind in _working else sources
    for src in order:
        name, url, headers = src
        try:
            async with comp.public_client(timeout=20, headers=headers) as client:
                r = await client.get(url.replace("{q}", quote(query)))
            if r.status_code != 200:
                continue
            prods = _products(r.json())
        except Exception:
            continue
        if prods:
            _working[kind] = src
            return prods
    return []


def _parse_product(p: dict) -> dict:
    price = None
    for size in p.get("sizes") or []:
        price = (size.get("price") or {}).get("product")
        if price:
            break
    price = price or p.get("salePriceU") or p.get("price")  # "price": brauzer skriptinin qısa formatı
    return {
        "nm": str(p.get("id")),
        "title": p.get("name") or "",
        "brand": p.get("brand") or "",
        "seller": p.get("supplier") or "",
        "supplier_id": p.get("supplierId"),
        "subject_id": p.get("subjectId"),
        "price": price / 100 if price else None,
        "feedbacks": p.get("feedbacks") or 0,
        "visual": bool(p.get("visual")),
        "rank": p.get("rank") if p.get("rank") is not None else 999,
    }


async def find_candidates(own: dict) -> list[dict]:
    """Vizual 'похожие' + ad/predmet üzrə axtarış. Dublikatsız siyahı."""
    found: dict[str, dict] = {}
    for p in await _try_sources("visual", VISUAL_SOURCES, own["nm"]):
        d = _parse_product(p)
        d["visual"] = True
        found.setdefault(d["nm"], d)
    queries = [own["title"]]
    if own.get("subject") and own["subject"].lower() not in own["title"].lower():
        queries.append(f'{own["subject"]} {own["title"]}')
    for q in queries:
        for p in await _try_sources("search", SEARCH_SOURCES, q):
            found.setdefault(str(p.get("id")), _parse_product(p))
    return list(found.values())


# ---------------------------------------------------------------- öz məhsul
def _card_to_own(card: dict) -> dict:
    chars = card.get("characteristics") or []
    values = set()
    for ch in chars:
        v = ch.get("value")
        for item in (v if isinstance(v, list) else [v]):
            values |= _tokens(str(item))
    return {
        "nm": str(card.get("nmID")),
        "title": card.get("title") or "",
        "brand": card.get("brand") or "",
        "subject": card.get("subjectName") or "",
        "subject_id": card.get("subjectID"),
        "param_tokens": values,
        "photos": [ph.get("c246x328") or ph.get("big") for ph in (card.get("photos") or [])[:5]
                   if ph.get("c246x328") or ph.get("big")],
        "photos_big": [ph.get("c516x688") or ph.get("big") for ph in (card.get("photos") or [])[:3]
                       if ph.get("c516x688") or ph.get("big")],
    }


async def _review_photos(nm: str) -> list[str]:
    """Öz məhsulun rəylərindəki müştəri şəkilləri (feedbacks-api photoLinks)."""
    urls: list[str] = []
    for answered in ("true", "false"):
        try:
            data = await _wb._request("GET", "/api/v1/feedbacks", params={
                "isAnswered": answered, "take": 100, "skip": 0, "order": "dateDesc", "nmId": int(nm)})
        except Exception:
            continue
        for fb in ((data or {}).get("data") or {}).get("feedbacks") or []:
            for ph in fb.get("photoLinks") or []:
                u = ph.get("miniSize") or ph.get("fullSize")
                if u:
                    urls.append(u)
        if len(urls) >= REVIEW_PHOTOS:
            break
    return urls[:REVIEW_PHOTOS]


# ---------------------------------------------------------------- qiymətləndirmə
def _params_score(own: dict, cand: dict, card_json: dict | None) -> float:
    subject = 1.0 if own.get("subject_id") and own["subject_id"] == cand.get("subject_id") else 0.0
    opts = set()
    for o in (card_json or {}).get("options") or []:
        opts |= _tokens(str(o.get("value")))
    return 0.5 * subject + 0.5 * _jaccard(own["param_tokens"], opts)


async def score_product(own: dict, own_nm_set: set[str], own_supplier_ids: set,
                        candidates: list[dict] | None = None) -> tuple[list[dict], int]:
    """
    Ищет одинаковые товары: главное — фото (pHash по фото продавца, без отзывов).
    Возвращает (кандидаты по возрастанию расстояния фото, сколько проверено).
    """
    if candidates is None:
        candidates = await find_candidates(own)
    cands = [c for c in candidates
             if c["nm"] not in own_nm_set and c["nm"] != "None"
             and (c.get("supplier_id") is None or c["supplier_id"] not in own_supplier_ids)]
    if not cands:
        return [], 0

    own_tokens = _tokens(own["title"]) - _tokens(own["brand"])
    for c in cands:
        c["name"] = _jaccard(own_tokens, _tokens(c["title"]) - _tokens(c["brand"]))
        same_subject = own.get("subject_id") and own["subject_id"] == c.get("subject_id")
        # порядок WB в «Похожих» — уже визуальный; иначе — по названию и предмету
        c["_pre"] = (2 - c["rank"] / 1000) if c.get("visual") else c["name"] + (0.5 if same_subject else 0)
    cands.sort(key=lambda c: c["_pre"], reverse=True)
    cands = cands[:CANDIDATES_TO_SCORE]

    async with comp.public_client(timeout=20, headers=comp.GLOBAL_HEADERS) as client:
        own_hashes = await _download_hashes(client, own["photos"])
        sem = asyncio.Semaphore(6)

        async def enrich(c):
            async with sem:
                base, card_json = await _basket_base(client, int(c["nm"]))
                c["_base"] = base
                card_json = card_json or {}
                selling = card_json.get("selling") or {}
                c["title"] = c["title"] or card_json.get("imt_name") or ""
                c["brand"] = c["brand"] or selling.get("brand_name") or ""
                if c.get("supplier_id") is None:
                    c["supplier_id"] = selling.get("supplier_id")
                other = await _download_hashes(
                    client, [f"{base}/images/c246x328/{i}.webp" for i in range(1, RIVAL_PHOTOS + 1)])
                c["dist"] = _img_distance(own_hashes, other)
                c["same"] = _is_same(own_hashes, other)
                c["img"] = max(0.0, 1 - c["dist"] / 64)
                if c["dist"] <= CLOSE_MAX and not c.get("seller"):
                    js = await comp._get_json(client, f"{base}/info/sellers.json")
                    if isinstance(js, dict):
                        c["seller"] = js.get("supplierName") or js.get("trademark") or ""
                        c["supplier_id"] = c.get("supplier_id") or js.get("supplierId")
                c["params"] = _params_score(own, c, card_json)

        await asyncio.gather(*(enrich(c) for c in cands))
        own["ai_checked"] = await _ai_verdicts(client, own, cands)   # cands уже в порядке WB/названия
        for c in cands:
            c["score"] = c["img"] + (1.0 if c["same"] else 0.0)   # > 1 — тот же товар (хранится в базе)

    total = len(cands)
    cands = [c for c in cands if c.get("supplier_id") is None or c["supplier_id"] not in own_supplier_ids]
    cands.sort(key=lambda c: (not c.get("same"), -int((c.get("ai") or {}).get("confidence") or 0),
                              c["dist"], c.get("rank", 999)))
    return cands, total


# ---------------------------------------------------------------- iş axını
def _link(nm) -> str:
    return f"https://www.wildberries.ru/catalog/{nm}/detail.aspx"


def _fmt(rows: list[dict]) -> str:
    return "\n".join(
        f"  {i}. {_label(r)} · фото {r['img'] * 100:.0f}% · "
        f"{(r['title'] or '—')[:40]} — {(r['seller'] or '—')[:25]}\n     {_link(r['nm'])}"
        for i, r in enumerate(rows, 1))


async def _send(bot, text: str) -> None:
    for i in range(0, len(text), 3900):
        await bot.send_message(ADMIN_ID, text[i:i + 3900], disable_web_page_preview=True)


async def _own_supplier_ids(cards: list[dict]) -> set:
    """Öz satıcı ID-mizi basket sellers.json-dan götürür (öz məhsulları nəticədən çıxarmaq üçün)."""
    ids = set()
    async with comp.public_client(timeout=20, headers=comp.GLOBAL_HEADERS) as client:
        for card in cards[:3]:
            base, _ = await _basket_base(client, int(card["nmID"]))
            js = await comp._get_json(client, f"{base}/info/sellers.json")
            if isinstance(js, dict) and js.get("supplierId"):
                ids.add(js["supplierId"])
    return ids


async def run(bot, only_nm: str | None = None, provided: dict[str, list[dict]] | None = None) -> None:
    """provided: {öz nmId: [namizəd, ...]} — brauzer skriptindən gələn nəticə (wb_rivals.json)."""
    global _running
    _running = True
    try:
        cards = await _wb.get_all_cards()
        own_nm_set = {str(c.get("nmID")) for c in cards}
        targets = [c for c in cards if (not only_nm or str(c.get("nmID")) == only_nm)
                   and (provided is None or str(c.get("nmID")) in provided)]
        if not targets:
            await _send(bot, f"❌ {only_nm} öz kartlarınız arasında tapılmadı.")
            return
        supplier_ids = await _own_supplier_ids(cards)
        await _send(bot, f"🔎 {len(targets)} məhsul üçün rəqib axtarışı başladı...")

        report, short, failed, same_found = [], 0, 0, 0
        for i, card in enumerate(targets, 1):
            own = _card_to_own(card)
            try:
                cands = None
                if provided is not None:
                    cands = [_parse_product(p) for p in provided.get(own["nm"]) or []]
                rows, total = await score_product(own, own_nm_set, supplier_ids, cands)
            except Exception as exc:
                log.exception("Rival search failed for %s", own["nm"])
                report.append(f"⚠️ {own['title'][:40]} ({own['nm']}): {exc}")
                failed += 1
                continue
            top = rows[:max(RIVALS_PER_PRODUCT * 2, 10)]
            save_results(own["nm"], top)
            same = [r for r in rows if r.get("same")]
            if same:
                same_found += 1
            if len(same) < RIVALS_PER_PRODUCT:
                short += 1
            head = f"📦 {own['title'][:50]} ({own['nm']}) — проверено {total}"
            if product_match.enabled() and not own.get("ai_checked"):
                head += f" ⚠️ ИИ не ответил ({own.get('ai_error') or 'нет фото'}) — сравнение только по фото"
            if same:
                report.append(head + "\n" + _fmt(same[:RIVALS_PER_PRODUCT]))
            else:
                best = f" (ближайшее фото {rows[0]['img'] * 100:.0f}%)" if rows else ""
                report.append(head + f"\n  ❌ Такого же товара не найдено{best}")
            if len(targets) > 1 and i % 10 == 0:
                await _send(bot, f"⏳ {i}/{len(targets)} hazırdır...")
            await asyncio.sleep(1)

        if provided is None and not _working:
            report.insert(0, "❗ Serverdən WB axtarışı bağlıdır. /rival_script ilə brauzerdə axtarın.")
        source = ("brauzer skripti (wb_rivals.json)" if provided is not None else
                  ", ".join(f"{k}={v[0]}" for k, v in _working.items()) or "yoxdur")
        summary = (f"✅ Готово: {len(targets)} товаров, тот же товар найден для {same_found}, "
                   f"меньше {RIVALS_PER_PRODUCT} совпадений: {short}, ошибок: {failed}.\nИсточник: " + source
                   + ("\n🟢 тот же товар = ИИ сравнил сам товар на фото (модель, детали, принт, цвет; фон и ракурс "
                      f"не важны), уверенность ≥ {product_match.MIN_CONF}%. "
                      if product_match.enabled() else
                      "\n🟢 тот же товар = главное фото совпадает с главным или совпали ≥ 2 разных фото продавца "
                      "(ИИ выключен: добавьте ANTHROPIC_API_KEY, чтобы сравнивать сам товар, а не фото). ")
                   + "Просто похожие товары не показываются.\n"
                   "Добавить 🟢 в ежедневное слежение: /rivals_track")
        await _send(bot, "\n\n".join(report + [summary]))
    finally:
        _running = False


# ---------------------------------------------------------------- Telegram əmrləri
def _is_admin(update: Update) -> bool:
    return update.effective_user is not None and update.effective_user.id == ADMIN_ID


async def cmd_find_rivals(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not _is_admin(update):
        return
    if _running:
        await update.message.reply_text("⏳ Axtarış artıq gedir, bitməsini gözləyin.")
        return
    only = comp.extract_nm_id(context.args[0]) if context.args else None
    if context.args and not only:
        await update.message.reply_text("Istifadə: /find_rivals [nmId və ya WB linki]")
        return
    await update.message.reply_text("🔎 Başladım. Nəticəni ayrıca mesajla göndərəcəyəm.")

    async def job():
        try:
            await run(context.bot, only)
        except Exception as exc:
            log.exception("find_rivals crashed")
            await _send(context.bot, f"❌ Rəqib axtarışı dayandı: {exc}")

    context.application.create_task(job())


async def cmd_rivals_of(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not _is_admin(update):
        return
    nm = comp.extract_nm_id(context.args[0]) if context.args else None
    if not nm:
        await update.message.reply_text("Istifadə: /rivals_of <öz nmId və ya link>")
        return
    rows = load_results(nm)
    if not rows:
        await update.message.reply_text("Nəticə yoxdur. Əvvəlcə /find_rivals işə salın.")
        return
    text = "\n".join(f"{i}. {s:.2f} (📷{im:.2f} 🔤{n:.2f} ⚙️{p:.2f}) {t[:40]} — {sel[:25]}\n   {_link(r)}"
                     for i, (_o, r, s, im, n, p, t, sel) in enumerate(rows, 1))
    await _send(context.bot, f"📦 {nm} üçün rəqiblər:\n{text}")


async def cmd_rivals_track(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not _is_admin(update):
        return
    per = int(context.args[0]) if context.args and context.args[0].isdigit() else RIVALS_PER_PRODUCT
    added, seen = 0, {}
    for own_nm, rival_nm, score, img, *_rest, title, _seller in load_results():
        if (score or 0) <= 1:
            continue  # отслеживаем только 🟢 тот же товар
        seen[own_nm] = seen.get(own_nm, 0) + 1
        if seen[own_nm] <= per:
            comp.add_rival(rival_nm, f"{own_nm}: {title[:30]}")
            added += 1
    await update.message.reply_text(
        f"✅ {added} rəqib gündəlik izləməyə əlavə olundu ({len(seen)} məhsul × {per}). /rival_list")


async def cmd_rival_probe(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Hər WB mənbəyinin serverdən cavab kodunu göstərir."""
    if not _is_admin(update):
        return
    nm = comp.extract_nm_id(context.args[0]) if context.args else "555555555"
    checks = [(n, u.replace("{q}", nm), h) for n, u, h in VISUAL_SOURCES]
    checks += [(n, u.replace("{q}", quote("сапоги резиновые")), h) for n, u, h in SEARCH_SOURCES]
    checks += [(f"card {i}", u.replace("{nm}", nm), h) for i, (u, h) in enumerate(comp.DEFAULT_CARD_URLS, 1)]
    lines = []
    for name, url, headers in checks:
        try:
            async with comp.public_client(timeout=15, headers=headers) as client:
                r = await client.get(url)
            count = ""
            if r.status_code == 200:
                try:
                    count = f", məhsul: {len(_products(r.json()))}"
                except ValueError:
                    count = ", JSON deyil"
            lines.append(f"{'✅' if r.status_code == 200 else '❌'} {name}: HTTP {r.status_code}{count}")
        except Exception as exc:
            lines.append(f"❌ {name}: {type(exc).__name__}")
    await update.message.reply_text(
        "🛰 WB mənbələri:\n" + "\n".join(lines))


_HERE = os.path.dirname(os.path.abspath(__file__))
_SCRIPT_TEMPLATES = {"similar": os.path.join(_HERE, "wb_browser_similar.js"),
                     "search": os.path.join(_HERE, "wb_browser_search.js")}


def build_browser_script(cards: list[dict], mode: str = "similar") -> str:
    """Öz məhsulların siyahısı ilə doldurulmuş brauzer skripti."""
    items = [{"nm": str(c.get("nmID")), "q": (c.get("title") or c.get("subjectName") or "").strip(),
              "subject": (c.get("subjectName") or "").strip()} for c in cards]
    items = [i for i in items if i["q"]]
    with open(_SCRIPT_TEMPLATES[mode], encoding="utf-8") as f:
        template = f.read()
    return template.replace("__ITEMS__", json.dumps(items, ensure_ascii=False))


async def cmd_rival_script(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """
    Скрипт для браузера (www.wildberries.ru, Console).
    По умолчанию — «Похожие» WB (одинаковые товары); «search» — старый поиск по названию; «yeni» — только без результатов.
    """
    if not _is_admin(update):
        return
    args = {a.lower() for a in (context.args or [])}
    mode = "search" if args & {"search", "axtarış", "axtaris", "поиск"} else "similar"
    cards = await _wb.get_all_cards()
    if args & {"yeni", "new", "qalan"}:
        done = {row[0] for row in load_results()}
        cards = [c for c in cards if str(c.get("nmID")) not in done]
        if not cards:
            await update.message.reply_text("✅ Bütün məhsulların artıq rəqib nəticəsi var.")
            return
    script = build_browser_script(cards, mode)
    if mode == "similar":
        caption = (f"🧭 {len(cards)} товаров: поиск ОДИНАКОВЫХ через «Похожие» WB.\n\n"
                   "1) Компьютер, Chrome/Яндекс: откройте www.wildberries.ru.\n"
                   "2) Ctrl+Shift+J (Console). Если просит — введите allow pasting и Enter.\n"
                   "3) Откройте этот файл в Блокноте, скопируйте всё, вставьте в Console → Enter.\n"
                   "4) Откройте карточку ЛЮБОГО своего товара и прокрутите вниз до «Похожие товары».\n"
                   "5) Ждите ~10 мин. Если появится фиолетовое 👉 — снова откройте карточку своего товара.\n"
                   "6) В конце скачается wb_rivals.json — отправьте его сюда.")
    else:
        caption = (f"🧭 {len(cards)} товаров: поиск по названию.\n\n"
                   "1) www.wildberries.ru → Ctrl+Shift+J → вставьте скрипт → Enter.\n"
                   "2) Найдите любое слово в поиске сайта (напр. галоши).\n"
                   "3) В конце скачается wb_rivals.json — отправьте его сюда.")
    await context.bot.send_document(
        ADMIN_ID, InputFile(io.BytesIO(script.encode("utf-8")), filename=f"wb_rival_{mode}.js"),
        caption=caption)


async def on_rivals_json(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """wb_rivals.json faylı gələndə namizədləri qiymətləndirir."""
    if not _is_admin(update):
        return
    if _running:
        await update.message.reply_text("⏳ Axtarış artıq gedir, bitməsini gözləyin.")
        return
    tg_file = await context.bot.get_file(update.message.document.file_id)
    try:
        data = json.loads(bytes(await tg_file.download_as_bytearray()).decode("utf-8"))
        # Boş siyahı = axtarış alınmayıb (məs. 498); köhnə nəticəni silməmək üçün atırıq.
        items = data.get("items") or {}
        provided = {str(k): v for k, v in items.items() if isinstance(v, list) and v}
    except (ValueError, AttributeError) as exc:
        await update.message.reply_text(f"❌ Fayl oxunmadı: {exc}")
        return
    if not provided:
        await update.message.reply_text("❌ Faylda namizəd yoxdur. Skripti yenidən işə salın.")
        return
    try:
        with open(LAST_FILE, "w", encoding="utf-8") as f:
            json.dump(provided, f, ensure_ascii=False)
    except OSError:
        log.warning("Could not save %s", LAST_FILE)
    total = sum(len(v) for v in provided.values())
    skipped = len(items) - len(provided)
    await update.message.reply_text(
        f"📥 {len(provided)} məhsul, {total} namizəd alındı. Şəkil/ad/parametr üzrə qiymətləndirirəm..."
        + (f"\n⚠️ {skipped} məhsul üçün axtarış alınmayıb — sonra /rival_script yeni ilə onları axtarın."
           if skipped else ""))

    context.application.create_task(_score_job(context.bot, provided))


def _ai_status() -> str:
    return ("🤖 ИИ включён: сравнивает сам товар на фото." if product_match.enabled() else
            "⚠️ ИИ выключен: бот не видит ANTHROPIC_API_KEY (Railway → Variables → проверьте имя и нажмите Deploy).")


async def _score_job(bot, provided: dict) -> None:
    if product_match.enabled():
        check = await product_match.ping()
        if check != "ok":
            await _send(bot, f"⚠️ ИИ включён, но не отвечает: {check}.\nСравню только по фото. "
                             "Исправьте и запустите /rivals_recheck.")
        else:
            await _send(bot, _ai_status())
    else:
        await _send(bot, _ai_status())
    try:
        await run(bot, provided=provided)
    except Exception as exc:
        log.exception("Rival scoring from file crashed")
        await _send(bot, f"❌ Qiymətləndirmə dayandı: {exc}")


async def cmd_rivals_recheck(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Последний wb_rivals.json заново — без скрипта в браузере (например, после включения ИИ)."""
    if not _is_admin(update):
        return
    if _running:
        await update.message.reply_text("⏳ Axtarış artıq gedir, bitməsini gözləyin.")
        return
    try:
        with open(LAST_FILE, encoding="utf-8") as f:
            provided = json.load(f)
    except (OSError, ValueError):
        await update.message.reply_text("❌ Сохранённого wb_rivals.json нет — запустите /rival_script и пришлите файл.")
        return
    nm = comp.extract_nm_id(context.args[0]) if context.args else None
    if nm:
        provided = {k: v for k, v in provided.items() if k == str(nm)}
        if not provided:
            await update.message.reply_text(f"❌ В последнем файле нет товара {nm}.")
            return
    await update.message.reply_text(f"🔁 Перепроверяю {len(provided)} товаров из последнего wb_rivals.json...")
    context.application.create_task(_score_job(context.bot, provided))


async def cmd_ai_test(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Проверка ключа Anthropic одним коротким запросом."""
    if not _is_admin(update):
        return
    result = await product_match.ping()
    warn = product_match.key_problem()
    await update.message.reply_text(
        f"🤖 ИИ ({product_match.MODEL}): " + ("✅ работает" if result == "ok" else f"❌ {result}")
        + (f"\n⚠️ {warn}" if warn and result == "ok" else "")
        + f"\n🔑 Ключ в боте: {product_match.key_hint()}")


def register(app: Application) -> None:
    init_db()
    app.add_handler(CommandHandler("find_rivals", cmd_find_rivals))
    app.add_handler(CommandHandler("rivals_of", cmd_rivals_of))
    app.add_handler(CommandHandler("rivals_track", cmd_rivals_track))
    app.add_handler(CommandHandler("rival_probe", cmd_rival_probe))
    app.add_handler(CommandHandler("rival_script", cmd_rival_script))
    app.add_handler(CommandHandler("rivals_recheck", cmd_rivals_recheck))
    app.add_handler(CommandHandler("ai_test", cmd_ai_test))
    app.add_handler(MessageHandler(filters.Document.FileExtension("json"), on_rivals_json))
