"""
Rəqib izləmə modulu (WB Seller Bot üçün).

- Rəqib nmId-lərini saxlayır və hər gün yoxlayır (qiymət, reytinq, rəy sayı, satıcı, stok).
- Əvvəlki snapshot ilə müqayisə edib dəyişiklikləri admin-ə göndərir.
- Öz məhsulunun şəkli ilə rəqib şəkillərini average-hash ilə müqayisə edir.

Əlavə paket tələb etmir: httpx, Pillow və python-telegram-bot artıq requirements-dədir.

ƏHƏMİYYƏTLİ: CARD_URL_TEMPLATE və parse_card() WB-nin ictimai kart cavabına
əsaslanır və real cavabla yoxlanmalıdır. /rival_test əmri bunu asanlaşdırır.
"""
from __future__ import annotations

import asyncio
import io
import json
import logging
import os
import re
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
from PIL import Image
from telegram import Update
from telegram.ext import Application, CommandHandler, ContextTypes, MessageHandler, filters

log = logging.getLogger(__name__)

# ---------------------------------------------------------------- konfiqurasiya
import voice
from storage import DATA_DIR  # eyni qovluq: /data (BOT_DATA_DIR)
DB_PATH = os.path.join(DATA_DIR, "competitors.db")
TZ = ZoneInfo("Asia/Yekaterinburg")
CHECK_HOUR = int(os.getenv("COMPETITOR_CHECK_HOUR", "9"))  # gündəlik yoxlama saatı (Yekaterinburg)
# Məcburi deyil: boş olsa DEFAULT_CARD_URLS və basket CDN istifadə olunur.
CARD_URL_TEMPLATE = os.getenv("COMPETITOR_CARD_URL_TEMPLATE", "").strip()
ADMIN_ID = int(os.getenv("TELEGRAM_ADMIN_ID", "0") or 0)
HASH_THRESHOLD = int(os.getenv("COMPETITOR_HASH_THRESHOLD", "10"))  # 64 bitdən neçə fərq qəbul olunur

_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
       "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36")


def _site_headers(site: str) -> dict:
    return {
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "ru-RU,ru;q=0.9,en;q=0.8",
        "Origin": site,
        "Referer": site + "/",
        "User-Agent": _UA,
    }


# WB ictimai xidmətləri (kart, axtarış). Axtarış serverdən gələn sorğuları bloklayır (403/498) —
# onun üçün brauzer skriptləri var (/rival_script, /positions). Basket CDN birbaşa işləyir.
def public_client(direct: bool = False, **kwargs) -> httpx.AsyncClient:
    """WB ictimai sorğuları üçün klient (direct — köhnə çağırışlarla uyğunluq üçün, təsiri yoxdur)."""
    kwargs.setdefault("follow_redirects", True)
    return httpx.AsyncClient(**kwargs)


HEADERS = _site_headers("https://www.wildberries.ru")
GLOBAL_HEADERS = _site_headers("https://global.wildberries.ru")

# Template verilməsə, bu kart API variantları növbə ilə yoxlanır (www və global sayt).
# Hamısı bloklansa, WB-nin statik CDN-i (basket) istifadə olunur.
DEFAULT_CARD_URLS = [
    ("https://www.wildberries.ru/__internal/card/cards/v4/detail?appType=1&curr=rub&dest=-1257786&spp=30&nm={nm}", HEADERS),
    ("https://global.wildberries.ru/__internal/card/cards/v4/detail?appType=1&curr=rub&dest=-1257786&spp=30&nm={nm}", GLOBAL_HEADERS),
    ("https://card.wb.ru/cards/v4/detail?appType=1&curr=rub&dest=-1257786&spp=30&nm={nm}", HEADERS),
    ("https://card.wb.ru/cards/v4/detail?appType=128&curr=rub&lang=ru&dest=-1257786&nm={nm}", GLOBAL_HEADERS),
    ("https://card.wb.ru/cards/v2/detail?appType=1&curr=rub&dest=-1257786&nm={nm}", HEADERS),
]


# ---------------------------------------------------------------- verilənlər bazası
def init_db() -> None:
    with sqlite3.connect(DB_PATH) as c:
        c.execute("""CREATE TABLE IF NOT EXISTS rivals(
            nm_id TEXT PRIMARY KEY,
            label TEXT NOT NULL DEFAULT '',
            added_at TEXT NOT NULL
        )""")
        c.execute("""CREATE TABLE IF NOT EXISTS snapshots(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            nm_id TEXT NOT NULL,
            checked_at TEXT NOT NULL,
            title TEXT, seller TEXT,
            price REAL, rating REAL, feedbacks INTEGER, in_stock INTEGER
        )""")
        c.execute("""CREATE TABLE IF NOT EXISTS own_products(
            key TEXT PRIMARY KEY,
            img_hash INTEGER NOT NULL
        )""")
        c.execute("""CREATE TABLE IF NOT EXISTS meta(
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        )""")


def add_rival(nm_id: str, label: str = "") -> None:
    with sqlite3.connect(DB_PATH) as c:
        c.execute("INSERT OR IGNORE INTO rivals(nm_id,label,added_at) VALUES(?,?,?)",
                  (str(nm_id), label, datetime.now(TZ).isoformat()))


PRICE_INDEX_FILE = Path(__file__).resolve().parent / "data" / "price_index_links.json"


def seed_price_index_rivals() -> int:
    """
    «Индекс цен» hesabatındakı «Дорого» məhsulların WB rəqiblərini izləməyə əlavə edir.
    Hər hesabat (report_date) üçün bir dəfə — /rival_remove ilə silinən rəqib geri qayıtmır.
    """
    if not PRICE_INDEX_FILE.exists():
        return 0
    data = json.loads(PRICE_INDEX_FILE.read_text(encoding="utf-8"))
    marker = f"price_index_seeded:{data.get('report_date', '')}"
    with sqlite3.connect(DB_PATH) as c:
        if c.execute("SELECT 1 FROM meta WHERE key=?", (marker,)).fetchone():
            return 0
    rivals = {}
    for item in data.get("items") or []:
        if item.get("index") == "Дорого" and item.get("rival_nm_id"):
            rivals.setdefault(str(item["rival_nm_id"]), f"{item.get('vendor_code', '')} (индекс цен)")
    for nm_id, label in rivals.items():
        add_rival(nm_id, label)
    with sqlite3.connect(DB_PATH) as c:
        c.execute("INSERT OR REPLACE INTO meta(key,value) VALUES(?,?)",
                  (marker, datetime.now(TZ).isoformat()))
    return len(rivals)


def remove_rival(nm_id: str) -> bool:
    with sqlite3.connect(DB_PATH) as c:
        return c.execute("DELETE FROM rivals WHERE nm_id=?", (str(nm_id),)).rowcount > 0


def list_rivals() -> list[tuple[str, str]]:
    with sqlite3.connect(DB_PATH) as c:
        return c.execute("SELECT nm_id,label FROM rivals ORDER BY added_at").fetchall()


def last_snapshot(nm_id: str) -> dict | None:
    with sqlite3.connect(DB_PATH) as c:
        row = c.execute(
            """SELECT title,seller,price,rating,feedbacks,in_stock FROM snapshots
               WHERE nm_id=? ORDER BY id DESC LIMIT 1""", (str(nm_id),)).fetchone()
    if not row:
        return None
    keys = ("title", "seller", "price", "rating", "feedbacks", "in_stock")
    return dict(zip(keys, row))


def save_snapshot(nm_id: str, data: dict) -> None:
    with sqlite3.connect(DB_PATH) as c:
        c.execute("""INSERT INTO snapshots(nm_id,checked_at,title,seller,price,rating,feedbacks,in_stock)
                     VALUES(?,?,?,?,?,?,?,?)""",
                  (str(nm_id), datetime.now(TZ).isoformat(), data.get("title"), data.get("seller"),
                   data.get("price"), data.get("rating"), data.get("feedbacks"),
                   None if data.get("in_stock") is None else (1 if data["in_stock"] else 0)))


def save_own_hash(key: str, img_hash: int) -> None:
    with sqlite3.connect(DB_PATH) as c:
        c.execute("""INSERT INTO own_products(key,img_hash) VALUES(?,?)
                     ON CONFLICT(key) DO UPDATE SET img_hash=excluded.img_hash""",
                  (key, img_hash))


def get_own_hash(key: str) -> int | None:
    with sqlite3.connect(DB_PATH) as c:
        row = c.execute("SELECT img_hash FROM own_products WHERE key=?", (key,)).fetchone()
    return row[0] if row else None


# ---------------------------------------------------------------- WB kart məlumatı
def parse_card(js: dict, nm_id: str) -> dict | None:
    """
    WB cavabından lazımi sahələri çıxarır. Cavab strukturu dəyişə bilər,
    ona görə /rival_test ilə real cavabı yoxlayın və buranı uyğunlaşdırın.
    Qiymət WB-də tez-tez qəpiklə (kopeyka) verilir, ona görə 100-ə bölünür.
    """
    js = js or {}
    products = js.get("products") or (js.get("data") or {}).get("products") or []
    product = next((p for p in products if str(p.get("id")) == str(nm_id)), None)
    if product is None and products:
        product = products[0]
    if not product:
        return None

    sizes = product.get("sizes") or []

    # v4: qiymət sizes[].price.product-dadır (kopeyka). Köhnə sxem üçün ehtiyat variant.
    price_raw = None
    for size in sizes:
        p = (size.get("price") or {}).get("product")
        if p:
            price_raw = p
            break
    if not price_raw:
        price_raw = product.get("salePriceU") or product.get("priceU")

    # Stok: əvvəl totalQuantity, yoxdursa sizes[].stocks[].qty
    total_qty = product.get("totalQuantity")
    if total_qty is not None:
        in_stock = int(total_qty or 0) > 0
    else:
        in_stock = any(
            int(s.get("qty", 0) or 0) > 0
            for size in sizes for s in (size.get("stocks") or [])
        )

    rating = product.get("reviewRating")
    if rating is None:
        rating = product.get("rating")
    feedbacks = product.get("feedbacks")
    if feedbacks is None:
        feedbacks = product.get("nmFeedbacks")

    return {
        "title": product.get("name") or "",
        "seller": product.get("supplier") or "",
        "price": (price_raw / 100) if price_raw else None,
        "rating": rating,
        "feedbacks": feedbacks,
        "in_stock": in_stock,
    }


def extract_nm_id(text: str) -> str | None:
    """'555555555' və ya https://global.wildberries.ru/catalog/555555555/detail.aspx → '555555555'."""
    text = (text or "").strip()
    if text.isdigit():
        return text
    if not re.search(r"wildberries|wb\.ru", text, re.I):
        return None  # Ozon, Kaspi və s. linklərdəki rəqəm WB nmId deyil
    m = re.search(r"/(\d{5,})(?:[/?#]|$)", text)  # /catalog/<nm>/detail.aspx (yazı səhvi olsa da)
    return m.group(1) if m else None


# ------------------------------------------------ basket CDN (statik kart faylları)
# vol (= nm // 100000) üçün yuxarı sərhəd → basket nömrəsi. WB yeni basket-lər əlavə
# etdikcə cədvəl köhnələ bilər, ona görə tapılmasa bütün host-lar yoxlanır.
_BASKET_RANGES = [
    (143, 1), (287, 2), (431, 3), (719, 4), (1007, 5), (1061, 6), (1115, 7), (1169, 8),
    (1313, 9), (1601, 10), (1655, 11), (1919, 12), (2045, 13), (2189, 14), (2405, 15),
    (2621, 16), (2837, 17), (3053, 18), (3269, 19), (3485, 20), (3701, 21), (3917, 22),
    (4133, 23), (4349, 24), (4565, 25), (4877, 26), (5189, 27), (5501, 28), (5813, 29),
    (6125, 30), (6437, 31), (6749, 32), (7061, 33), (7373, 34), (7685, 35), (7997, 36),
]
_MAX_BASKET = 40
_basket_cache: dict[int, str] = {}  # vol → host


def _guess_basket(vol: int) -> int:
    for upper, num in _BASKET_RANGES:
        if vol <= upper:
            return num
    return _BASKET_RANGES[-1][1] + 1


def _basket_path(nm: int) -> str:
    return f"vol{nm // 100000}/part{nm // 1000}/{nm}"


async def _find_basket(client: httpx.AsyncClient, nm: int) -> tuple[str, dict]:
    """card.json-u tapır: əvvəl cədvəldən təxmin, sonra bütün basket-lər paralel."""
    vol, path = nm // 100000, _basket_path(nm)

    async def try_host(host: str) -> dict | None:
        try:
            r = await client.get(f"https://{host}/{path}/info/ru/card.json")
        except httpx.HTTPError:
            return None
        if r.status_code == 200:
            try:
                return r.json()
            except ValueError:
                return None
        return None

    first = _basket_cache.get(vol) or f"basket-{_guess_basket(vol):02d}.wbbasket.ru"
    js = await try_host(first)
    if js is not None:
        _basket_cache[vol] = first
        return first, js

    hosts = [f"basket-{i:02d}.wbbasket.ru" for i in range(1, _MAX_BASKET + 1)]
    hosts = [h for h in hosts if h != first]
    results = await asyncio.gather(*(try_host(h) for h in hosts))
    for host, js in zip(hosts, results):
        if js is not None:
            _basket_cache[vol] = host
            return host, js
    raise RuntimeError("Kart heç bir basket CDN-də tapılmadı")


async def _get_json(client: httpx.AsyncClient, url: str):
    try:
        r = await client.get(url)
        if r.status_code == 200:
            return r.json()
    except (httpx.HTTPError, ValueError):
        pass
    return None


async def fetch_card_basket(nm_id: str, direct: bool = False) -> tuple[dict | None, dict]:
    """
    WB-nin statik CDN-indən (basket-XX.wbbasket.ru) məlumat yığır. Bu fayllar həm
    www, həm də global.wildberries.ru saytının özü tərəfindən istifadə olunur.
    Qiymət price-history.json-un son nöqtəsidir (təxmini, həftəlik yenilənir);
    stok bu mənbədə yoxdur.
    """
    nm = int(nm_id)
    async with public_client(direct, timeout=20, headers=GLOBAL_HEADERS) as client:
        host, card = await _find_basket(client, nm)
        base = f"https://{host}/{_basket_path(nm)}"
        imt_id = card.get("imt_id")
        sellers, history, fb1, fb2 = await asyncio.gather(
            _get_json(client, f"{base}/info/sellers.json"),
            _get_json(client, f"{base}/info/price-history.json"),
            _get_json(client, f"https://feedbacks1.wb.ru/feedbacks/v1/{imt_id}") if imt_id else asyncio.sleep(0),
            _get_json(client, f"https://feedbacks2.wb.ru/feedbacks/v1/{imt_id}") if imt_id else asyncio.sleep(0),
        )

    price = None
    if isinstance(history, list) and history:
        rub = ((history[-1] or {}).get("price") or {}).get("RUB")
        if rub:
            price = rub / 100

    feedbacks = fb1 if isinstance(fb1, dict) and fb1.get("feedbackCount") is not None else fb2
    rating = feedbacks_count = None
    if isinstance(feedbacks, dict):
        feedbacks_count = feedbacks.get("feedbackCount")
        try:
            rating = float(feedbacks.get("valuation")) if feedbacks.get("valuation") else None
        except (TypeError, ValueError):
            rating = None

    seller = ""
    if isinstance(sellers, dict):
        seller = sellers.get("supplierName") or sellers.get("trademark") or ""

    data = {
        "title": card.get("imt_name") or "",
        "seller": seller,
        "price": price,
        "rating": rating,
        "feedbacks": feedbacks_count,
        "in_stock": None,  # basket-də stok məlumatı yoxdur
        "image": f"{base}/images/big/1.webp",
        "source": f"basket ({host})",
    }
    raw = {"card": card, "sellers": sellers, "price_history_last": (history or [None])[-1] if isinstance(history, list) else None,
           "feedbacks": feedbacks}
    return data, raw


async def _fetch_card_api(url: str, headers: dict, nm_id: str) -> tuple[dict | None, dict]:
    async with public_client(timeout=30, headers=headers) as client:
        r = await client.get(url.replace("{nm}", str(nm_id)))
    if r.status_code != 200:
        raise RuntimeError(f"HTTP {r.status_code}")
    js = r.json()
    return parse_card(js, nm_id), js


async def fetch_card(nm_id: str) -> tuple[dict | None, dict]:
    """
    Qaytarır: (parse edilmiş məlumat və ya None, xam JSON).
    Sıra: COMPETITOR_CARD_URL_TEMPLATE (varsa) → kart API (www/global) → basket CDN.
    """
    attempts = [(CARD_URL_TEMPLATE, HEADERS)] if CARD_URL_TEMPLATE else []
    attempts += DEFAULT_CARD_URLS
    errors: list[str] = []
    for url, headers in attempts:
        try:
            data, js = await _fetch_card_api(url, headers, nm_id)
        except Exception as exc:
            errors.append(f"{url.split('?')[0]} [{headers['Origin']}]: {exc}")
            continue
        if data:
            data["source"] = "card API (" + ("global" if headers is GLOBAL_HEADERS else "www") + ")"
            return data, js
        errors.append(f"{url.split('?')[0]}: məhsul cavabda yoxdur")

    try:
        return await fetch_card_basket(nm_id)
    except Exception as exc:
        errors.append(f"basket: {exc}")
    log.warning("All card sources failed for %s: %s", nm_id, errors)
    raise RuntimeError("Bütün mənbələr uğursuz oldu:\n" + "\n".join(errors))


# ---------------------------------------------------------------- şəkil oxşarlığı (aHash)
def average_hash(img_bytes: bytes) -> int:
    """8x8 boz şəkil üzərində average hash. 64 bitlik tam ədəd qaytarır."""
    im = Image.open(io.BytesIO(img_bytes)).convert("L").resize((8, 8), Image.LANCZOS)
    pixels = list(im.getdata())
    avg = sum(pixels) / len(pixels)
    value = 0
    for p in pixels:
        value = (value << 1) | (1 if p > avg else 0)
    return value


def hamming(a: int, b: int) -> int:
    return bin(a ^ b).count("1")


async def download_image(url: str) -> bytes:
    async with public_client(timeout=30, headers=HEADERS) as client:
        r = await client.get(url)
    r.raise_for_status()
    return r.content


# ---------------------------------------------------------------- gündəlik yoxlama
def _stock_text(v):
    return None if v is None else ("var" if v else "yox")


def _format_change(name: str, old, new) -> str | None:
    if old is None or new is None or old == new:
        return None
    return f"• {name}: {old} → {new}"


async def check_all(app: Application) -> list[str]:
    """Bütün rəqibləri yoxlayır, dəyişiklikləri qaytarır."""
    report: list[str] = []
    for nm_id, label in list_rivals():
        name = label or nm_id
        try:
            data, _raw = await fetch_card(nm_id)
        except Exception as exc:  # şəbəkə və ya parse xətası – digərləri davam etsin
            log.exception("Rival %s check failed", nm_id)
            report.append(f"⚠️ {name} ({nm_id}): {exc}")
            continue

        if not data:
            report.append(f"⚠️ {name} ({nm_id}): kart tapılmadı və ya cavab tanınmadı")
            continue

        prev = last_snapshot(nm_id)
        save_snapshot(nm_id, data)

        if prev is None:
            report.append(f"🆕 {name}: ilk snapshot — {data.get('price')} ₽, "
                          f"★{data.get('rating')}, rəy {data.get('feedbacks')}")
            continue

        changes = [
            _format_change("Qiymət", prev["price"], data["price"]),
            _format_change("Reytinq", prev["rating"], data["rating"]),
            _format_change("Rəy sayı", prev["feedbacks"], data["feedbacks"]),
            _format_change("Satıcı", prev["seller"], data["seller"]),
            _format_change("Stok", _stock_text(prev["in_stock"]), _stock_text(data["in_stock"])),
        ]
        changes = [c for c in changes if c]
        if changes:
            report.append(f"🔔 {name} ({nm_id}):\n" + "\n".join(changes))

    return report


async def _send_report(app: Application, report: list[str]) -> None:
    if not ADMIN_ID:
        return
    text = "📊 Rəqib yoxlaması\n\n" + ("\n\n".join(report) if report else "Dəyişiklik yoxdur.")
    for chunk_start in range(0, len(text), 3900):  # Telegram limiti ~4096
        await app.bot.send_message(ADMIN_ID, text[chunk_start:chunk_start + 3900])
    voice.schedule(app.bot, ADMIN_ID, text)


def _next_run(now: datetime) -> datetime:
    target = now.replace(hour=CHECK_HOUR, minute=0, second=0, microsecond=0)
    if target <= now:
        target += timedelta(days=1)
    return target


async def daily_loop(app: Application) -> None:
    """Hər gün CHECK_HOUR-da yoxlamanı işə salır."""
    while True:
        now = datetime.now(TZ)
        wait = (_next_run(now) - now).total_seconds()
        await asyncio.sleep(wait)
        try:
            report = await check_all(app)
            await _send_report(app, report)
        except Exception:
            log.exception("Daily competitor check crashed")


# ---------------------------------------------------------------- Telegram əmrləri
def _is_admin(update: Update) -> bool:
    return update.effective_user is not None and update.effective_user.id == ADMIN_ID


async def cmd_rival_add(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/rival_add <nmId|link> [ad]  və ya bir mesajda bir neçə: /rival_add <nmId> <nmId> ..."""
    if not _is_admin(update):
        return
    ids, bad, words = [], [], []
    for i, token in enumerate(context.args):
        nm_id = extract_nm_id(token)
        # İlk sözdən sonra qısa rəqəm (məs. 4322) satıcı artikulu ola bilər — onu ada yazırıq.
        if nm_id and i > 0 and token.isdigit() and len(token) < 6:
            nm_id = None
        if nm_id:
            if nm_id not in ids:
                ids.append(nm_id)
        elif "/" in token or "." in token:
            bad.append(token)
        else:
            words.append(token)
    if not ids:
        note = f"\n\n❗ WB linki deyil: {', '.join(bad)}" if bad else ""
        await update.message.reply_text(
            "Istifadə:\n/rival_add <nmId və ya WB linki> [ad]\n"
            "Bir neçəsi birdən: /rival_add 666666661 666666662 666666663" + note)
        return
    # Ad yalnız bir rəqib əlavə olunanda yazılır.
    label = " ".join(words).strip() if len(ids) == 1 else ""
    existing = {nm for nm, _ in list_rivals()}
    added = [nm for nm in ids if nm not in existing]
    for nm_id in added:
        add_rival(nm_id, label)
    lines = []
    if added:
        lines.append(f"✅ Əlavə olundu ({len(added)}): {', '.join(added)}" + (f" — {label}" if label else ""))
    skipped = [nm for nm in ids if nm in existing]
    if skipped:
        lines.append(f"ℹ️ Artıq siyahıdadır: {', '.join(skipped)}")
    if bad:
        lines.append(f"❗ WB linki deyil, əlavə olunmadı: {', '.join(bad)}")
    await update.message.reply_text("\n".join(lines))


async def cmd_rival_remove(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not _is_admin(update):
        return
    if not context.args:
        await update.message.reply_text("Istifadə: /rival_remove <nmId>")
        return
    ok = remove_rival(extract_nm_id(context.args[0]) or context.args[0])
    await update.message.reply_text("🗑 Silindi." if ok else "Belə rəqib yoxdur.")


async def cmd_rival_list(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not _is_admin(update):
        return
    rivals = list_rivals()
    if not rivals:
        await update.message.reply_text("Hələ rəqib əlavə olunmayıb. /rival_add <nmId> ilə əlavə edin.")
        return
    lines = [f"• {label or '—'} — {nm_id}" for nm_id, label in rivals]
    await update.message.reply_text("📋 Rəqiblər:\n" + "\n".join(lines))


async def cmd_rival_check(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not _is_admin(update):
        return
    await update.message.reply_text("⏳ Yoxlayıram...")
    report = await check_all(context.application)
    await _send_report(context.application, report)


async def cmd_rival_test(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Bir nmId üçün parse nəticəsini və xam cavabın açarlarını göstərir (quraşdırma üçün)."""
    if not _is_admin(update):
        return
    if not context.args:
        await update.message.reply_text("Istifadə: /rival_test <nmId və ya WB linki>")
        return
    nm_id = extract_nm_id(context.args[0])
    if not nm_id:
        await update.message.reply_text("nmId rəqəm və ya WB məhsul linki olmalıdır.")
        return
    try:
        data, raw = await fetch_card(nm_id)
    except Exception as exc:
        await update.message.reply_text(f"❌ {exc}")
        return
    keys = list(raw.keys()) if isinstance(raw, dict) else type(raw).__name__
    await update.message.reply_text(
        f"Parse nəticəsi:\n{data}\n\nXam cavabın yuxarı açarları: {keys}"
    )


async def cmd_setown(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """
    İstifadə: öz məhsulunun şəklinə REPLY edib /setown <öz_nmId> yazın.
    """
    if not _is_admin(update):
        return
    if not context.args:
        await update.message.reply_text("Istifadə: şəkilə reply edib /setown <öz_nmId>")
        return
    reply = update.message.reply_to_message
    if not reply or not reply.photo:
        await update.message.reply_text("Əvvəlcə məhsulun şəklinə reply edin.")
        return
    photo = reply.photo[-1]
    tg_file = await context.bot.get_file(photo.file_id)
    img_bytes = bytes(await tg_file.download_as_bytearray())
    h = average_hash(img_bytes)
    save_own_hash(context.args[0].strip(), h)
    await update.message.reply_text(f"✅ Öz şəkil barmaq izi saxlandı (nmId {context.args[0]}).")


async def cmd_rival_match(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """
    İstifadə: /rival_match <öz_nmId> <rəqib_nmId> [şəkil_url].
    Rəqibin şəkil URL-i verilməzsə, kart cavabındakı 'image' sahəsinə baxılır.
    """
    if not _is_admin(update):
        return
    if len(context.args) < 2:
        await update.message.reply_text("Istifadə: /rival_match <öz_nmId> <rəqib_nmId> [şəkil_url]")
        return
    own_key = extract_nm_id(context.args[0]) or context.args[0]
    rival_nm = extract_nm_id(context.args[1]) or context.args[1]
    own_hash = get_own_hash(own_key)
    if own_hash is None:
        await update.message.reply_text("Öz şəkli saxlanmayıb. Əvvəlcə /setown istifadə edin.")
        return

    img_url = context.args[2] if len(context.args) > 2 else None
    try:
        if not img_url:
            data, _ = await fetch_card(rival_nm)
            img_url = (data or {}).get("image")
        if not img_url:
            await update.message.reply_text(
                "Rəqibin şəkil URL-i tapılmadı. Şəkil linkini əlavə edin: /rival_match <öz> <rəqib> <url>"
            )
            return
        rival_hash = average_hash(await download_image(img_url))
    except Exception as exc:
        await update.message.reply_text(f"❌ Şəkil alınmadı: {exc}")
        return

    dist = hamming(own_hash, rival_hash)
    if dist <= HASH_THRESHOLD:
        verdict = "🟢 Şəkil oxşardır (eyni məhsul ola bilər — sən təsdiq et)"
    else:
        verdict = "🔴 Şəkil fərqlidir"
    await update.message.reply_text(f"Fərq: {dist}/64 — {verdict}")


# ---------------------------------------------------------------- qeydiyyat
def register(app: Application) -> None:
    """Əmrləri botun Application obyektinə qeydiyyatdan keçirir. bot_18.py-də main-də çağırın."""
    init_db()
    try:
        added = seed_price_index_rivals()
        if added:
            log.info("Индекс цен: %s rəqib izləməyə əlavə olundu", added)
    except Exception:
        log.exception("Индекс цен rəqiblərini əlavə etmək alınmadı")
    app.add_handler(CommandHandler("rival_add", cmd_rival_add))
    app.add_handler(CommandHandler("rival_remove", cmd_rival_remove))
    app.add_handler(CommandHandler("rival_list", cmd_rival_list))
    app.add_handler(CommandHandler("rival_check", cmd_rival_check))
    app.add_handler(CommandHandler("rival_test", cmd_rival_test))
    app.add_handler(CommandHandler("setown", cmd_setown))
    app.add_handler(CommandHandler("rival_match", cmd_rival_match))


def start_daily(app: Application) -> None:
    """post_init-də çağırın: gündəlik döngəni fon task kimi işə salır."""
    app.create_task(daily_loop(app))
