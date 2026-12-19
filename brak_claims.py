"""
Брак и подмена в возврате: обращение в поддержку WB за минуту.

/brak [номер заказа] — фото товара (сколько угодно) + сообщением что не так («брак: треснула подошва»,
                       «подмена: пришли чужие сапоги») и номер заказа с упаковки возврата → «✅ Готово».
Бот находит заказ в отчёте реализации и статистике WB (артикул, размер, даты, цена), пишет текст обращения
и возвращает его вместе с фото альбомом: в ЛК → «Поддержка» вставить текст и приложить фото.
/brak_list — обращения за 60 дней; /brak_close <№> — отметить решённым.

У WB нет API для обращений в поддержку — отправку делает продавец (бот в ЛК ничего не нажимает).
По оферте (п. 11.2.1) возражения на акт возврата — в течение 3 рабочих дней с его появления в ЛК.
"""
from __future__ import annotations

import html
import logging
import os
import re
import sqlite3
import time
from datetime import date, datetime, timedelta

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, InputMediaPhoto, Update
from telegram.ext import (Application, ApplicationHandlerStop, CallbackQueryHandler, CommandHandler, ContextTypes,
                          MessageHandler, filters)

import funnel_daily
import risks
import storage
import wb_stats

log = logging.getLogger(__name__)

WAIT_SECONDS = 30 * 60
SELLER = os.getenv("SELLER_NAME", "ИП ...")
_ORDER_KEYS = {"srid", "assemblyid", "shkid", "stickerid", "gnumber", "odid", "rid", "orderid"}
_SWAP_WORDS = ("подмен", "не наш", "чуж", "другой товар", "не тот", "пересорт", "другие")


def _db():
    c = sqlite3.connect(storage.DB)
    c.execute("""CREATE TABLE IF NOT EXISTS brak_claims(
        id INTEGER PRIMARY KEY AUTOINCREMENT, created TEXT, order_no TEXT, article TEXT, nm TEXT,
        kind TEXT, problem TEXT, amount REAL, status TEXT DEFAULT 'open')""")
    return c


# ---------------------------------------------------------------- поиск заказа
def _match(row: dict, number: str) -> bool:
    return any(k.lower().replace("_", "") in _ORDER_KEYS and str(v).strip() == number
               for k, v in row.items() if v not in (None, ""))


def _pick(row: dict, *names):
    low = {k.lower().replace("_", ""): v for k, v in row.items()}
    for n in names:
        v = low.get(n.lower())
        if v not in (None, "", 0):
            return v
    return None


async def find_order(number: str) -> dict | None:
    """Заказ по номеру из отчёта реализации (60 дней) или статистики заказов (90 дней)."""
    info: dict = {}
    try:
        rows = await risks._finance_rows(date.today() - timedelta(days=60), date.today())
        for row in rows:
            if not _match(row, number):
                continue
            info.setdefault("nm", _pick(row, "nmId"))
            info.setdefault("article", _pick(row, "saName", "supplierArticle"))
            info.setdefault("size", _pick(row, "tsName", "techSize"))
            info.setdefault("subject", _pick(row, "subjectName"))
            info.setdefault("order_date", str(_pick(row, "orderDt") or "")[:10])
            oper = str(_pick(row, "supplierOperName", "docTypeName") or "").lower()
            if "возврат" in oper:
                info["return_date"] = str(_pick(row, "saleDt", "rrDt") or "")[:10]
            if "продаж" in oper:
                info.setdefault("price", _pick(row, "retailAmount", "retailPriceWithdiscRub", "retailPrice"))
                info.setdefault("sale_date", str(_pick(row, "saleDt") or "")[:10])
            info.setdefault("srid", _pick(row, "srid"))
            info.setdefault("shk", _pick(row, "shkId"))
            info.setdefault("sticker", _pick(row, "stickerId"))
    except Exception:
        log.exception("Finance report for brak lookup failed")
    if info.get("nm"):
        return info
    try:
        for row in await wb_stats.get("orders", datetime.now() - timedelta(days=90), flag=0):
            if _match(row, number):
                return {"nm": _pick(row, "nmId"), "article": _pick(row, "supplierArticle"),
                        "size": _pick(row, "techSize"), "subject": _pick(row, "subject"),
                        "order_date": str(_pick(row, "date") or "")[:10], "srid": _pick(row, "srid"),
                        "price": _pick(row, "priceWithDisc", "finishedPrice", "totalPrice")}
    except Exception:
        log.exception("Orders for brak lookup failed")
    return None


# ---------------------------------------------------------------- текст обращения
def is_swap(problem: str) -> bool:
    return any(w in problem.lower() for w in _SWAP_WORDS)


FORM_LIMIT = 1000   # поле «Опишите ситуацию» в поддержке WB — не больше 1000 символов


def appeal_text(number: str, problem: str, info: dict | None, photos: int) -> str:
    """Текст для поля поддержки: при длинном описании сначала убираются второстепенные строки
    (тема, srid, стикер, дата заказа), потом сокращается описание — всегда ≤ FORM_LIMIT."""
    info = dict(info or {}) or None
    for drop in (None, "theme", "srid", "sticker", "order_date"):
        if drop not in (None, "theme") and info:
            info.pop(drop, None)
        text = _appeal(number, problem, info, photos, theme=drop is None)
        if len(text) <= FORM_LIMIT:
            return text
    keep = len(problem)
    while len(text) > FORM_LIMIT and keep > 20:   # остаток места — под описание
        keep -= len(text) - FORM_LIMIT
        text = _appeal(number, problem[:keep].rstrip() + "…", info, photos, theme=False)
    return text[:FORM_LIMIT]


def _appeal(number: str, problem: str, info: dict | None, photos: int, theme: bool = True) -> str:
    swap = is_swap(problem)
    title = ("Подмена товара в возврате" if swap else "Возврат товара с браком / повреждениями")
    shk = f", ШК {info['shk']}" if info and info.get("shk") else ""
    lines = ([f"Тема: {title}, заказ № {number}{shk}", ""] if theme else []) + ["Здравствуйте!", ""]
    lines.append(f"Мне поступил возврат по заказу № {number} (получен в ПВЗ). При приёмке возврата обнаружено: "
                 f"{re.sub(r'^(брак|подмена)\s*[:—-]\s*', '', problem.strip(), flags=re.I).rstrip('.')}.")
    if info:
        lines += ["", "Данные заказа:"]
        if info.get("nm"):
            lines.append(f"— артикул WB: {info['nm']}" + (f", артикул продавца: {info['article']}" if info.get("article") else ""))
        if info.get("subject") or info.get("size"):
            lines.append("— товар: " + ", ".join(str(x) for x in (info.get("subject"),
                                                                    info.get("size") and f"размер {info['size']}") if x))
        if info.get("shk"):
            lines.append(f"— ШК: {info['shk']}")
        if info.get("sticker"):
            lines.append(f"— стикер: {info['sticker']}")
        if info.get("srid"):
            lines.append(f"— srid: {info['srid']}")
        if info.get("order_date"):
            lines.append(f"— дата заказа: {info['order_date']}")
        if info.get("return_date"):
            lines.append(f"— дата возврата: {info['return_date']}")
        if info.get("price"):
            lines.append(f"— цена продажи: {float(info['price']):.0f} ₽")
    lines.append("")
    if swap:
        lines.append("Вернули не мой товар: он не соответствует артикулу, размеру и маркировке отправленного "
                     "покупателю. Мой товар был передан новым, в оригинальной упаковке, с биркой и маркировкой.")
    else:
        lines.append("Товар был передан новым, без дефектов, в оригинальной упаковке, с биркой и маркировкой. "
                     "Повреждения возникли после передачи товара покупателю, товар в таком виде не может быть "
                     "продан повторно.")
    lines += ["", f"Фото возврата прилагаю ({photos} шт.).", "",
              "Прошу провести проверку и компенсировать стоимость товара"
              + (" и вернуть мой товар" if swap else "") + ", а также скорректировать акт возврата.", "",
              "С уважением,", SELLER]
    return "\n".join(lines)


# ---------------------------------------------------------------- Telegram
def _state(context) -> dict | None:
    st = context.user_data.get("brak")
    if st and time.time() - st["at"] < WAIT_SECONDS:
        return st
    context.user_data.pop("brak", None)
    return None


_DONE = InlineKeyboardMarkup([[InlineKeyboardButton("✅ Готово — собрать обращение", callback_data="brak:done"),
                               InlineKeyboardButton("✖️ Отмена", callback_data="brak:cancel")]])
_NUMBER = re.compile(r"\b(\d{6,}|[0-9a-f]{20,}(?:\.\d+\.\d+)?|[a-z]{1,3}\.?[0-9a-f]{15,}[\w.]*)\b", re.I)


async def cmd_brak(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not funnel_daily._is_admin(update):
        return
    number = (context.args or [""])[0].strip()
    context.user_data["brak"] = {"at": time.time(), "photos": [], "problem": "", "number": number}
    await update.message.reply_text(
        "📦 Возврат с браком или подменой.\n\n"
        "1) Пришлите фото товара (можно несколько: дефект, бирка, маркировка, упаковка, стикер возврата).\n"
        "2) Одним сообщением: номер заказа, ШК с упаковки возврата и что не так, например:\n"
        "«1234567890 ШК 98765432 брак: треснула подошва» или «1234567890 подмена: пришли чужие сапоги».\n"
        "Если ШК не указать — возьму из отчёта WB.\n"
        "3) Нажмите «✅ Готово».\n\n"
        "⏰ Возражения на акт возврата — в течение 3 рабочих дней с его появления в ЛК.",
        reply_markup=_DONE)


async def on_photo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    st = _state(context)
    if not st or not funnel_daily._is_admin(update):
        return
    st["photos"].append(update.message.photo[-1].file_id)
    st["at"] = time.time()
    if update.message.caption:
        _take_text(st, update.message.caption)
    if len(st["photos"]) == 1 or update.message.caption:
        await update.message.reply_text(f"📷 Фото: {len(st['photos'])}. Добавьте ещё или нажмите «✅ Готово».",
                                        reply_markup=_DONE)
    raise ApplicationHandlerStop


_SHK = re.compile(r"(?:шк|ш/к|shk)\s*[:№#-]?\s*(\d{6,})", re.I)


def _take_text(st: dict, text: str) -> None:
    m = _SHK.search(text)   # «ШК 12345678» — штрихкод (ШК) единицы товара с упаковки возврата
    if m:
        st["shk"] = m.group(1)
        text = (text[:m.start()] + text[m.end():]).strip(" ,.;:—-")
    if not st["number"]:
        m = _NUMBER.search(text)
        if m:
            st["number"] = m.group(1)
            text = (text[:m.start()] + text[m.end():]).strip(" ,.;:—-")
    if not st.get("shk"):   # второй длинный номер в сообщении — ШК
        m = re.search(r"\b(\d{8,})\b", text)
        if m:
            st["shk"] = m.group(1)
            text = (text[:m.start()] + text[m.end():]).strip(" ,.;:—-")
    st["problem"] = (st["problem"] + " " + text).strip()


async def on_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    st = _state(context)
    if not st or not funnel_daily._is_admin(update):
        return
    _take_text(st, update.message.text)
    st["at"] = time.time()
    await update.message.reply_text(
        f"📝 Заказ: {st['number'] or '— (пришлите номер)'}\n"
        f"ШК: {st.get('shk') or '— (если есть на упаковке: «ШК 12345678»; иначе возьму из отчёта WB)'}\n"
        f"Что не так: {st['problem'] or '—'}\n"
        f"Фото: {len(st['photos'])}", reply_markup=_DONE)
    raise ApplicationHandlerStop


async def on_button(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    if not funnel_daily._is_admin(update):
        return
    st = _state(context)
    if query.data == "brak:cancel" or not st:
        context.user_data.pop("brak", None)
        await query.message.reply_text("Отменено." if st else "Обращение устарело — начните заново: /brak")
        return
    if not st["number"] or not st["problem"] or not st["photos"]:
        need = [n for n, ok in (("номер заказа", st["number"]), ("что не так", st["problem"]),
                                ("фото", st["photos"])) if not ok]
        await query.message.reply_text("Не хватает: " + ", ".join(need) + ".")
        return
    context.user_data.pop("brak", None)
    progress = await query.message.reply_text(f"🔎 Ищу заказ {st['number']} в отчётах WB (до 1–2 минут)…")
    info = await find_order(st["number"])
    if st.get("shk"):   # ШК с упаковки возврата важнее найденного в отчёте
        info = dict(info or {}, shk=st["shk"])
    text = appeal_text(st["number"], st["problem"], info, len(st["photos"]))
    price = float(info["price"]) if info and info.get("price") else None
    with _db() as c:
        cur = c.execute("INSERT INTO brak_claims(created, order_no, article, nm, kind, problem, amount) "
                        "VALUES(?,?,?,?,?,?,?)",
                        (date.today().isoformat(), st["number"], (info or {}).get("article") or "",
                         str((info or {}).get("nm") or ""), "подмена" if is_swap(st["problem"]) else "брак",
                         st["problem"], price))
        claim_id = cur.lastrowid
    await progress.edit_text(
        (f"✅ Заказ найден: {info.get('article') or info.get('nm')}" if info else
         "⚠️ Заказ в отчётах WB за 60–90 дней не найден — проверьте номер; обращение составлено без данных заказа.")
        + f"\n\nОбращение №{claim_id}. Как отправить:\n"
        "1) ЛК WB → «Поддержка» → создать обращение (тема про возвраты / брак).\n"
        "2) Скопируйте текст ниже, приложите фото из альбома.\n"
        f"Когда WB ответит — /brak_close {claim_id}.")
    await query.message.reply_text(f"<code>{html.escape(text)}</code>\n\n{len(text)}/{FORM_LIMIT} символов",
                                   parse_mode="HTML")
    for i in range(0, len(st["photos"]), 10):
        await query.message.reply_media_group([InputMediaPhoto(f) for f in st["photos"][i:i + 10]])


async def cmd_brak_list(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not funnel_daily._is_admin(update):
        return
    since = (date.today() - timedelta(days=60)).isoformat()
    with _db() as c:
        rows = c.execute("SELECT id, created, order_no, article, kind, problem, amount, status FROM brak_claims "
                         "WHERE created>=? ORDER BY id DESC", (since,)).fetchall()
    if not rows:
        await update.message.reply_text("Обращений по браку за 60 дней нет. Новое: /brak")
        return
    open_rows = [r for r in rows if r[7] == "open"]
    lines = [f"📦 Брак и подмены за 60 дней: {len(rows)}, открыто {len(open_rows)} "
             f"на {sum(r[6] or 0 for r in open_rows):,.0f} ₽".replace(",", " "), ""]
    for cid, created, num, art, kind, problem, amount, status in rows[:40]:
        lines.append(f"{'🟡' if status == 'open' else '✅'} №{cid} {created} · {art or '—'} · {kind} · заказ {num}"
                     + (f" · {amount:.0f} ₽" if amount else "") + f"\n   {problem[:80]}")
    lines.append("\nЗакрыть: /brak_close <№>")
    await update.message.reply_text("\n".join(lines))


async def cmd_brak_close(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not funnel_daily._is_admin(update):
        return
    ids = [int(a) for a in context.args or [] if a.isdigit()]
    if not ids:
        await update.message.reply_text("Использование: /brak_close <№ обращения> (список: /brak_list)")
        return
    with _db() as c:
        c.executemany("UPDATE brak_claims SET status='closed' WHERE id=?", [(i,) for i in ids])
    await update.message.reply_text("✅ Закрыто: " + ", ".join(f"№{i}" for i in ids))


def register(app: Application) -> None:
    app.add_handler(CommandHandler("brak", cmd_brak))
    app.add_handler(CommandHandler("brak_list", cmd_brak_list))
    app.add_handler(CommandHandler("brak_close", cmd_brak_close))
    app.add_handler(CallbackQueryHandler(on_button, pattern=r"^brak:"))
    # Группа -3: раньше других обработчиков фото и текста, но только пока идёт /brak.
    app.add_handler(MessageHandler(filters.PHOTO, on_photo), group=-3)
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text), group=-3)
