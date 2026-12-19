from __future__ import annotations

# .env əvvəl yüklənməlidir: storage və competitors modulları env-i import zamanı oxuyur.
from dotenv import load_dotenv
load_dotenv()

import asyncio
import base64
import html
import io
import json
import logging
import os
import re
import sqlite3
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from telegram import (BotCommand, BotCommandScopeChat, InlineKeyboardButton,
                      InlineKeyboardMarkup, InputFile, Update)
from telegram.ext import (Application, CallbackQueryHandler, CommandHandler,
                          ContextTypes, MessageHandler, filters)

from reply_templates import make_review_reply, make_question_reply
import question_ai
import storage
import voice
from storage import (init_db, exists, save, get, update_draft, set_status,
                     get_fbs_supply, save_fbs_supply,
                     save_fbs_order_times, get_fbs_order_times)
from wb_api import WBClient
from finance import WBFinanceClient

BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
WB_TOKEN = os.getenv("WB_API_TOKEN", "").strip()
WB_FBS_TOKEN = os.getenv("WB_FBS_API_TOKEN", "").strip()
WB_SEO_API_TOKEN = os.getenv("WB_SEO_API_TOKEN", "").strip()
WB_CONTENT_TOKEN = os.getenv("WB_CONTENT_API_TOKEN", "").strip()
ADMIN_ID = int(os.getenv("TELEGRAM_ADMIN_ID", "0") or 0)
POLL_INTERVAL = max(60, int(os.getenv("POLL_INTERVAL", "300")))
WB_TAKE = max(1, min(100, int(os.getenv("WB_TAKE", "50"))))
FBS_STICKERS_PER_FILE = max(1, min(100, int(os.getenv("FBS_STICKERS_PER_FILE", "100"))))

wb = WBClient(WB_TOKEN, marketplace_token=WB_FBS_TOKEN, content_token=WB_CONTENT_TOKEN)
logging.basicConfig(level=logging.INFO)

# Maliyyə cədvəlləri eyni bot.db faylındadır (BOT_DATA_DIR / /data).
COST_DB = storage.DB
MOSCOW = ZoneInfo("Europe/Moscow")


def is_admin(uid):
    return uid == ADMIN_ID


# ============================================================ maliyyə bazası
def init_cost_db():
    with sqlite3.connect(COST_DB) as c:
        c.execute("""CREATE TABLE IF NOT EXISTS product_costs(
            nm_id TEXT PRIMARY KEY,
            cost REAL NOT NULL,
            updated_at TEXT NOT NULL
        )""")
        c.execute("""CREATE TABLE IF NOT EXISTS tax_payments(
            year INTEGER NOT NULL,
            period_type TEXT NOT NULL,
            period_no INTEGER NOT NULL DEFAULT 0,
            amount REAL NOT NULL,
            updated_at TEXT NOT NULL,
            PRIMARY KEY(year, period_type, period_no)
        )""")
        c.execute("""CREATE TABLE IF NOT EXISTS extra_expenses(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            expense_date TEXT NOT NULL,
            name TEXT NOT NULL,
            amount REAL NOT NULL,
            created_at TEXT NOT NULL
        )""")


def set_product_cost(nm_id, cost):
    with sqlite3.connect(COST_DB) as c:
        c.execute("""INSERT INTO product_costs(nm_id,cost,updated_at) VALUES(?,?,?)
                     ON CONFLICT(nm_id) DO UPDATE SET
                     cost=excluded.cost, updated_at=excluded.updated_at""",
                  (str(nm_id), float(cost), datetime.now(timezone.utc).isoformat()))


def get_product_costs():
    with sqlite3.connect(COST_DB) as c:
        return {str(row[0]): float(row[1])
                for row in c.execute("SELECT nm_id,cost FROM product_costs").fetchall()}


_COST_NM = re.compile(r"(\d{5,})")
_COST_PRICE = re.compile(r"(\d[\d ]*(?:[.,]\d+)?)\s*$")
_COST_LINK = re.compile(r"catalog/(\d{5,})")


def _parse_price(raw):
    for junk in ("₽", "руб.", "руб", "р."):
        raw = raw.replace(junk, " ")
    m = _COST_PRICE.search(raw.strip())
    try:
        value = float(m.group(1).replace(" ", "").replace(",", ".")) if m else None
    except ValueError:
        return None
    return value if value is not None and value >= 0 else None


def _resolve_cost_key(key, vendor_map):
    """Артикул продавца, nmId или ссылка WB → nmId (или None)."""
    key = key.strip().strip(";,")
    if key.casefold() in vendor_map:
        return vendor_map[key.casefold()]
    link = _COST_LINK.search(key)
    if link:
        return link.group(1)
    return key if key.isdigit() and len(key) >= 5 else None


def parse_cost_lines(text, vendor_map=None):
    """
    По строке на товар: 'АРТИКУЛ = цена', 'nmId цена', ссылка WB, ';' или таб.
    Всё после '#' — комментарий; 'АРТИКУЛ =' без цены пропускается.
    Возвращает ({nmId: цена}, [нераспознанные строки]).
    """
    vendor_map = vendor_map or {}
    costs, errors = {}, []
    for raw in (text or "").splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        if "=" in line:
            key, value_raw = line.split("=", 1)
            if not value_raw.strip():
                continue  # цена ещё не вписана
            nm, value = _resolve_cost_key(key, vendor_map), _parse_price(value_raw)
        elif len(cols := [c.strip() for c in re.split(r"[;\t]", line)]) >= 3:
            # CSV из /cost_export: артикул продавца;nmId;цена
            if not re.search(r"\d", cols[-1]):
                continue  # заголовок
            nm = cols[1] if cols[1].isdigit() else _resolve_cost_key(cols[0], vendor_map)
            value = _parse_price(cols[-1])
        else:
            if not re.search(r"\d", line):
                continue  # заголовок CSV и т.п.
            parts = re.split(r"[\s;\t]+", line, maxsplit=1)
            nm = _resolve_cost_key(parts[0], vendor_map)
            value = _parse_price(parts[1]) if len(parts) > 1 else None
        if nm is None or value is None:
            errors.append(line[:60])
            continue
        costs[nm] = value
    return costs, errors


async def vendor_code_map():
    """{артикул продавца (casefold): nmId} из карточек WB; при ошибке — пусто."""
    try:
        cards = await wb.get_all_cards()
    except Exception:
        logging.exception("Cards for vendorCode map failed")
        return {}
    return {str(c.get("vendorCode")).strip().casefold(): str(c.get("nmID"))
            for c in cards if c.get("vendorCode") and c.get("nmID")}


async def import_costs_text(text):
    vendor_map = await vendor_code_map() if re.search(r"[^\d\s;,.=₽#]", text or "") else {}
    costs, errors = parse_cost_lines(text, vendor_map)
    for nm, value in costs.items():
        set_product_cost(nm, value)
    msg = f"✅ Сохранено себестоимостей: {len(costs)}"
    if errors:
        msg += (f"\n⚠️ Не распознано строк: {len(errors)} (неизвестный артикул или нет цены)\n"
                + "\n".join(errors[:10]))
    return msg


def costs_csv_bytes(articles=None):
    """Артикул продавца;nmId;цена — по артикулу (Excel откроет с колонками). Импорт принимает обратно."""
    articles = articles or {}
    items = sorted(get_product_costs().items(), key=lambda kv: ((articles.get(kv[0]) or "~" + kv[0]).casefold()))
    rows = ["Артикул продавца;nmId;Себестоимость"] + [
        f"{articles.get(nm, '')};{nm};{value:g}".replace(".", ",") for nm, value in items]
    return ("\n".join(rows) + "\n").encode("utf-8-sig")


def set_tax_payment(year, period_type, period_no, amount):
    with sqlite3.connect(COST_DB) as c:
        c.execute("""INSERT INTO tax_payments(year,period_type,period_no,amount,updated_at)
                     VALUES(?,?,?,?,?)
                     ON CONFLICT(year,period_type,period_no) DO UPDATE SET
                     amount=excluded.amount, updated_at=excluded.updated_at""",
                  (int(year), str(period_type), int(period_no), float(amount),
                   datetime.now(timezone.utc).isoformat()))


def get_tax_payments(year):
    with sqlite3.connect(COST_DB) as c:
        rows = c.execute("SELECT period_type,period_no,amount FROM tax_payments WHERE year=?",
                         (int(year),)).fetchall()
    return {(str(t), int(n)): float(a) for t, n, a in rows}


def add_extra_expense(expense_date, name, amount):
    with sqlite3.connect(COST_DB) as c:
        c.execute("""INSERT INTO extra_expenses(expense_date,name,amount,created_at)
                     VALUES(?,?,?,?)""",
                  (expense_date.isoformat(), str(name).strip(), float(amount),
                   datetime.now(timezone.utc).isoformat()))


def get_extra_expenses(start_date, end_date):
    with sqlite3.connect(COST_DB) as c:
        return c.execute("""SELECT id,expense_date,name,amount FROM extra_expenses
                            WHERE expense_date BETWEEN ? AND ?
                            ORDER BY expense_date DESC,id DESC""",
                         (start_date.isoformat(), end_date.isoformat())).fetchall()


def delete_extra_expense(expense_id):
    with sqlite3.connect(COST_DB) as c:
        c.execute("DELETE FROM extra_expenses WHERE id=?", (int(expense_id),))


def money_fmt(value: float) -> str:
    return f"{value:,.2f}".replace(",", " ").replace(".", ",") + " ₽"


# ============================================================ klaviaturalar
def extra_expenses_keyboard():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("➕ Добавить расход", callback_data="expense:add")],
        [InlineKeyboardButton("📋 Расходы этого месяца", callback_data="expense:list")],
    ])


def tax_year_keyboard():
    year = datetime.now(MOSCOW).year
    return InlineKeyboardMarkup([
        [InlineKeyboardButton(f"📅 {year}", callback_data=f"taxyear:{year}")],
        [InlineKeyboardButton(f"📅 {year - 1}", callback_data=f"taxyear:{year - 1}")],
    ])


def tax_menu_keyboard(year):
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("🧮 Расчёт УСН по кварталам", callback_data=f"taxusn:{year}")],
        [InlineKeyboardButton("🔎 Сверка дохода по неделям", callback_data=f"taxusncheck:{year}")],
        [InlineKeyboardButton("📅 По месяцам", callback_data=f"taxmonths:{year}")],
        [InlineKeyboardButton("1️⃣ 1 квартал", callback_data=f"taxq:{year}:1"),
         InlineKeyboardButton("2️⃣ 2 квартал", callback_data=f"taxq:{year}:2")],
        [InlineKeyboardButton("3️⃣ 3 квартал", callback_data=f"taxq:{year}:3"),
         InlineKeyboardButton("4️⃣ 4 квартал", callback_data=f"taxq:{year}:4")],
        [InlineKeyboardButton("➕ Годовой 1%", callback_data=f"tax1:{year}")],
        [InlineKeyboardButton("👤 Пенсионный фонд", callback_data=f"pension:{year}")],
        [InlineKeyboardButton("📊 Итог за год", callback_data=f"taxtotal:{year}")],
    ])


def tax_months_keyboard(year):
    months = ["Январь", "Февраль", "Март", "Апрель", "Май", "Июнь",
              "Июль", "Август", "Сентябрь", "Октябрь", "Ноябрь", "Декабрь"]
    buttons = []
    for i in range(0, 12, 2):
        buttons.append([
            InlineKeyboardButton(months[i], callback_data=f"taxmonth:{year}:{i + 1}"),
            InlineKeyboardButton(months[i + 1], callback_data=f"taxmonth:{year}:{i + 2}"),
        ])
    buttons.append([InlineKeyboardButton("⬅️ Назад", callback_data=f"taxyear:{year}")])
    return InlineKeyboardMarkup(buttons)


def cost_menu_keyboard():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("➕ Добавить / изменить", callback_data="cost:add")],
        [InlineKeyboardButton("📋 Мои себестоимости", callback_data="cost:list")],
        [InlineKeyboardButton("⚠️ Без себестоимости", callback_data="cost:missing")],
        [InlineKeyboardButton("✍️ По одному (артикул продавца)", callback_data="cost:ask")],
        [InlineKeyboardButton("📋 Список по артикулу продавца", callback_data="cost:template")],
        [InlineKeyboardButton("📥 Импорт списком", callback_data="cost:import"),
         InlineKeyboardButton("📤 Экспорт CSV", callback_data="cost:export")],
    ])


def keyboard(key):
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("✅ Отправить", callback_data=f"send:{key}"),
         InlineKeyboardButton("✏️ Изменить", callback_data=f"edit:{key}")],
        [InlineKeyboardButton("⏭ Пропустить", callback_data=f"skip:{key}")],
    ])


def fbs_approval_keyboard():
    return InlineKeyboardMarkup([[
        InlineKeyboardButton("✅ Все заказы на сборку", callback_data="fbs_confirm_all"),
    ]])


def kiz_menu_keyboard():
    return InlineKeyboardMarkup([[
        InlineKeyboardButton("✂️ КИЗ: коды для исправления", callback_data="fix_kiz"),
    ]])


def seo_menu_keyboard():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("🔎 Позиции товаров", callback_data="seo:positions")],
        [InlineKeyboardButton("🔑 Ключевые запросы", callback_data="seo:keywords")],
        [InlineKeyboardButton("📈 Рост / падение позиций", callback_data="seo:changes")],
        [InlineKeyboardButton("👁 Пришли в карточку", callback_data="seo:card_views")],
        [InlineKeyboardButton("🛒 Добавили в корзину", callback_data="seo:add_to_cart")],
        [InlineKeyboardButton("📦 Заказали", callback_data="seo:orders")],
        [InlineKeyboardButton("📊 Воронка: карточка → корзина → заказ", callback_data="seo:funnel")],
    ])


def finance_menu_keyboard():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("📅 Сегодня", callback_data="finance:today"),
         InlineKeyboardButton("📆 Неделя", callback_data="finance:week")],
        [InlineKeyboardButton("🗓 Месяц", callback_data="finance:month"),
         InlineKeyboardButton("📊 Год", callback_data="finance:year")],
        [InlineKeyboardButton("🧾 Налоги и взносы", callback_data="tax:menu")],
        [InlineKeyboardButton("🧾 Доп. расходы", callback_data="expense:menu")],
    ])


# ============================================================ расходы / налоги
async def expenses_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        return
    await update.message.reply_text(
        "🧾 Доп. расходы\n\nДобавляйте расходы вне Wildberries: реклама, аренда, зарплата, упаковка и т.д.",
        reply_markup=extra_expenses_keyboard(),
    )


async def tax_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        return
    await update.message.reply_text("🧾 Налоги и взносы\n\nВыберите год:", reply_markup=tax_year_keyboard())


async def cost_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        return
    await update.message.reply_text(
        "📦 Себестоимость\n\nЗдесь можно задать цену закупки для каждого nmId.",
        reply_markup=cost_menu_keyboard(),
    )


COST_IMPORT_HELP = ("📥 Отправьте список себестоимостей одним сообщением — по строке на товар:\n"
                    "артикул продавца = цена  или  nmId цена\n\nНапример:\nSAP-01 = 850\n255602238 920,50\n\n"
                    "Готовый список артикулов продавца: /cost_template. Можно также CSV-файл из /cost_export.")


async def cost_template_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        return
    only_missing = bool(context.args) and context.args[0].lower() in ("yeni", "new", "missing", "без")
    await send_cost_template(context.bot, only_missing)


async def send_cost_template(bot, only_missing=False):
    """Список 'АРТИКУЛ = цена  # название' для заполнения и отправки обратно."""
    cards = await wb.get_all_cards()
    costs = get_product_costs()
    rows = []
    for c in sorted(cards, key=lambda c: str(c.get("vendorCode") or "").casefold()):
        nm, vc = str(c.get("nmID")), str(c.get("vendorCode") or "").strip()
        if not vc or (only_missing and nm in costs):
            continue
        price = f"{costs[nm]:g}" if nm in costs else ""
        title = str(c.get("title") or c.get("subjectName") or "")[:35]
        rows.append(f"{vc} = {price}  # {title}")
    if not rows:
        await bot.send_message(ADMIN_ID, "✅ У всех товаров уже есть себестоимость.")
        return
    await bot.send_message(
        ADMIN_ID,
        f"📋 Товаров: {len(rows)}. Слева — артикул продавца. Скопируйте следующее сообщение целиком, "
        "впишите себестоимость после «=» "
        "и отправьте боту. Строки без цены пропускаются, текст после # не важен.")
    chunk = ["/cost_import"]
    for row in rows:
        if sum(len(x) + 1 for x in chunk) + len(row) > 3800:
            await bot.send_message(ADMIN_ID, "\n".join(chunk))
            chunk = ["/cost_import"]
        chunk.append(row)
    await bot.send_message(ADMIN_ID, "\n".join(chunk))


async def cost_import_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        return
    text = re.sub(r"^/\S+", "", update.message.text or "", count=1)  # список прямо после команды
    if text.strip():
        await update.message.reply_text(await import_costs_text(text), reply_markup=cost_menu_keyboard())
        return
    context.user_data["cost_import"] = True
    await update.message.reply_text(COST_IMPORT_HELP)


async def cost_export_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        return
    await send_costs_csv(context.bot)


async def send_costs_csv(bot):
    count = len(get_product_costs())
    if not count:
        await bot.send_message(ADMIN_ID, "Себестоимость пока не указана.")
        return
    stamp = datetime.now(MOSCOW).strftime("%Y-%m-%d")
    try:
        articles = {str(c.get("nmID")): str(c.get("vendorCode") or "").strip() for c in await wb.get_all_cards()}
    except Exception:
        logging.exception("Cards for cost export failed")
        articles = {}
    await bot.send_document(
        ADMIN_ID, InputFile(io.BytesIO(costs_csv_bytes(articles)), filename=f"costs_{stamp}.csv"),
        caption=f"📤 Себестоимость: {count} товаров. Сохраните файл — его можно отправить "
                "обратно боту для восстановления.")


async def cost_csv_upload(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """CSV-файл себестоимостей (из /cost_export) — импорт."""
    if not is_admin(update.effective_user.id):
        return
    tg_file = await context.bot.get_file(update.message.document.file_id)
    raw = bytes(await tg_file.download_as_bytearray())
    text = raw.decode("utf-8-sig", errors="replace")
    await update.message.reply_text(await import_costs_text(text), reply_markup=cost_menu_keyboard())


async def load_missing_cost_queue():
    now = datetime.now(MOSCOW)
    date_to = now.date()
    date_from = date_to.replace(day=1)
    finance = WBFinanceClient()
    rows = await finance.get_sales_report(date_from, date_to)

    products = {}
    for row in rows:
        op = str(row.get("sellerOperName") or "")
        if op not in ("Продажа", "Возврат"):
            continue
        nm = str(row.get("nmId") or "").strip()
        if not nm:
            continue
        try:
            qty = float(str(row.get("quantity", 0) or 0).replace(",", "."))
        except (TypeError, ValueError):
            qty = 0.0
        sign = 1 if op == "Продажа" else -1
        item = products.setdefault(nm, {"units": 0.0, "article": "", "subject": ""})
        item["units"] += sign * qty
        item["article"] = str(row.get("supplierArticle") or row.get("vendorCode") or item["article"] or "")
        item["subject"] = str(row.get("subjectName") or row.get("productName") or item["subject"] or "")

    costs = get_product_costs()
    queue = [{"nm": nm, **data} for nm, data in products.items()
             if data["units"] > 0 and nm not in costs]
    queue.sort(key=lambda x: (-x["units"], x["nm"]))
    return queue


async def load_cards_cost_queue():
    """Все карточки без себестоимости (по артикулу продавца)."""
    cards = await wb.get_all_cards()
    costs = get_product_costs()
    queue = [{"nm": str(c.get("nmID")), "article": str(c.get("vendorCode") or ""),
              "subject": str(c.get("title") or c.get("subjectName") or ""), "units": None}
             for c in cards if c.get("nmID") and str(c.get("nmID")) not in costs]
    queue.sort(key=lambda x: x["article"].casefold())
    return queue


async def cost_ask_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        return
    await start_cards_cost_queue(update.message, context)


async def start_cards_cost_queue(message, context):
    try:
        context.user_data["missing_cost_queue"] = await load_cards_cost_queue()
    except Exception as e:
        logging.exception("Cards cost queue error")
        await message.reply_text(f"❌ WB Content API:\n{e}")
        return
    await ask_next_missing_cost(message, context)


def end_cost_queue(context):
    for k in ("missing_cost_mode", "cost_nm_id", "cost_step", "missing_cost_queue"):
        context.user_data.pop(k, None)


async def ask_next_missing_cost(message, context):
    queue = context.user_data.get("missing_cost_queue") or []
    costs = get_product_costs()
    queue = [item for item in queue if item["nm"] not in costs]
    context.user_data["missing_cost_queue"] = queue

    if not queue:
        end_cost_queue(context)
        await message.reply_text(
            "✅ Для всех товаров из этой очереди себестоимость указана.",
            reply_markup=cost_menu_keyboard(),
        )
        return

    item = queue[0]
    context.user_data["missing_cost_mode"] = True
    context.user_data["cost_nm_id"] = item["nm"]
    context.user_data["cost_step"] = "price"
    units = item.get("units")
    await message.reply_text(
        f"⚠️ Осталось без себестоимости: {len(queue)}\n\n"
        f"🏷 Артикул продавца: {item.get('article') or '—'}\n"
        f"📝 Товар: {item.get('subject') or '—'}\n"
        f"📦 nmId: {item['nm']}\n"
        + (f"🛍 Выкуп минус возвраты: {units:g} шт.\n" if units is not None else "")
        + "\nОтправьте себестоимость 1 шт. в рублях.\n"
        "«-» — пропустить товар, «стоп» — закончить."
    )


# ============================================================ FBS и рейтинг
def created_at_key(order):
    """Стабильная сортировка заказов от новых к старым."""
    value = str(order.get("createdAt") or "").strip()
    parsed = datetime.min.replace(tzinfo=timezone.utc)
    if value:
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            else:
                parsed = parsed.astimezone(timezone.utc)
        except ValueError:
            logging.warning("Unknown WB createdAt value: %r", value)
    raw_id = str(order.get("id") or "")
    try:
        order_id_key = (1, int(raw_id))
    except (TypeError, ValueError):
        order_id_key = (0, raw_id)
    return parsed, order_id_key


def stickers_pdf(stickers, width_mm=58):
    """Многостраничный PDF; порядок входного списка = порядок печати."""
    from PIL import Image

    pages = []
    for sticker in stickers:
        encoded = sticker.get("file")
        if not encoded:
            continue
        pages.append(Image.open(io.BytesIO(base64.b64decode(encoded))).convert("RGB"))

    if not pages:
        raise RuntimeError("Wildberries не вернул файлы стикеров")

    resolution = pages[0].width * 25.4 / width_mm
    result = io.BytesIO()
    pages[0].save(result, format="PDF", save_all=True,
                  append_images=pages[1:], resolution=resolution)
    result.seek(0)
    return result


def fbs_group_key(order):
    """Один supply может содержать только совместимые заказы сборки."""
    return ":".join(str(order.get(field) or 0) for field in ("warehouseId", "cargoType", "crossBorderType"))


async def check_new_fbs(app, force=False):
    orders = await wb.get_new_fbs_orders()
    orders.sort(key=created_at_key, reverse=True)
    order_ids = tuple(str(order.get("id")) for order in orders if order.get("id") is not None)
    fingerprint = "|".join(order_ids)
    previous = app.bot_data.get("fbs_new_fingerprint")
    app.bot_data["fbs_new_fingerprint"] = fingerprint

    if not order_ids:
        return 0
    if not force and fingerprint == previous:
        return len(order_ids)

    lines = []
    for order in orders[:10]:
        article = order.get("article") or order.get("nmId") or "—"
        created = str(order.get("createdAt") or "—").replace("T", " ")[:16]
        lines.append(f"• {html.escape(str(article))} — {html.escape(created)}")
    more = f"\n…и ещё {len(orders) - 10}" if len(orders) > 10 else ""
    await app.bot.send_message(
        ADMIN_ID,
        f"<b>📦 Новые FBS-заказы: {len(orders)}</b>\n\n" + "\n".join(lines) + more
        + "\n\nЗаказы останутся новыми, пока вы не нажмёте кнопку.",
        parse_mode="HTML",
        reply_markup=fbs_approval_keyboard(),
    )
    return len(order_ids)


async def confirm_all_new_fbs(message, app):
    progress = await message.reply_text("Перевожу новые FBS-заказы на сборку…")
    try:
        orders = await wb.get_new_fbs_orders()
        if not orders:
            await progress.edit_text("Новых FBS-заказов уже нет.")
            app.bot_data["fbs_new_fingerprint"] = ""
            return

        # Сохраняем реальное время прихода до того, как WB уберёт заказы из /orders/new.
        save_fbs_order_times(orders)

        groups = {}
        for order in orders:
            if order.get("id") is not None:
                groups.setdefault(fbs_group_key(order), []).append(order)

        confirmed = 0
        used_supplies = []
        for group_key, group_orders in groups.items():
            order_ids = [order["id"] for order in group_orders]
            supply_id = get_fbs_supply(group_key)
            if supply_id:
                try:
                    await wb.add_orders_to_supply(supply_id, order_ids)
                except Exception:
                    logging.warning("Stored FBS supply is unavailable; creating a new one")
                    supply_id = None
            if not supply_id:
                name = "Telegram сборка " + datetime.now(MOSCOW).strftime("%d.%m %H:%M")
                supply_id = await wb.create_fbs_supply(name)
                await wb.add_orders_to_supply(supply_id, order_ids)
                save_fbs_supply(group_key, supply_id)
            confirmed += len(order_ids)
            used_supplies.append(supply_id)

        app.bot_data["fbs_new_fingerprint"] = "|".join(
            str(order.get("id")) for order in orders if order.get("id") is not None)
        await progress.edit_text(
            f"✅ На сборку переведено заказов: {confirmed}.\n"
            f"Технических поставок: {len(set(used_supplies))}.")
    except Exception as e:
        logging.exception("FBS confirmation error")
        await progress.edit_text(f"❌ Не удалось перевести заказы на сборку: {e}")


async def fbs_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        return
    m = await update.message.reply_text("Проверяю новые FBS-заказы…")
    try:
        count = await check_new_fbs(context.application, force=True)
        await m.edit_text(f"✅ Новых FBS-заказов: {count}." if count
                          else "Новых FBS-заказов сейчас нет.")
    except Exception as e:
        logging.exception("FBS check error")
        await m.edit_text(f"❌ Ошибка FBS: {e}")


async def fbs_stickers_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        return
    m = await update.message.reply_text("Получаю список активных FBS-поставок…")
    try:
        supplies = await wb.get_fbs_supplies()
        supplies.sort(key=created_at_key, reverse=True)
        if not supplies:
            await m.edit_text("Активных FBS-поставок сейчас нет.")
            return
        if len(supplies) == 1:
            await m.edit_text("Поставка найдена. Готовлю стикеры…")
            await send_supply_stickers(update.message, supplies[0]["id"])
            return
        buttons = []
        for supply in supplies[:20]:
            title = str(supply.get("name") or supply.get("id") or "Поставка")[:35]
            supply_id = str(supply.get("id") or "")
            if supply_id:
                buttons.append([InlineKeyboardButton(title, callback_data=f"fbs:{supply_id}")])
        await m.edit_text("Выберите FBS-поставку, для которой нужны стикеры:",
                          reply_markup=InlineKeyboardMarkup(buttons))
    except Exception as e:
        logging.exception("FBS supplies error")
        await m.edit_text(f"❌ Ошибка FBS: {e}")


async def send_supply_stickers(message, supply_id: str):
    progress = await message.reply_text("Получаю заказы поставки и сортирую их от новых к старым…")
    try:
        supply_order_ids = await wb.get_supply_order_ids(supply_id)
        if not supply_order_ids:
            await progress.edit_text("В этой поставке нет заказов.")
            return

        order_times = get_fbs_order_times(supply_order_ids)
        missing_time_ids = [oid for oid in supply_order_ids if str(oid) not in order_times]
        if missing_time_ids:
            # Совместимость с заказами, подтверждёнными до обновления.
            details = await wb.get_recent_fbs_orders(days=30)
            save_fbs_order_times(details)
            order_times.update(get_fbs_order_times(missing_time_ids))

        orders = [{"id": oid, "createdAt": order_times.get(str(oid), "")} for oid in supply_order_ids]
        orders.sort(key=created_at_key, reverse=True)
        order_ids = [order.get("id") for order in orders if order.get("id") is not None]

        sticker_rows = await wb.get_fbs_stickers(order_ids)
        sticker_by_order = {str(s.get("orderId")): s for s in sticker_rows if s.get("orderId") is not None}
        ordered_stickers = [sticker_by_order[str(oid)] for oid in order_ids if str(oid) in sticker_by_order]

        missing = len(order_ids) - len(ordered_stickers)
        if not ordered_stickers:
            raise RuntimeError("Wildberries не вернул стикеры для заказов поставки")

        total_files = (len(ordered_stickers) + FBS_STICKERS_PER_FILE - 1) // FBS_STICKERS_PER_FILE
        for start in range(0, len(ordered_stickers), FBS_STICKERS_PER_FILE):
            batch = ordered_stickers[start:start + FBS_STICKERS_PER_FILE]
            file_no = start // FBS_STICKERS_PER_FILE + 1
            pdf = stickers_pdf(batch)
            filename = f"FBS_newest_first_{file_no:02d}_of_{total_files:02d}.pdf"
            await message.reply_document(
                document=pdf,
                filename=filename,
                caption=(f"FBS-стикеры {start + 1}–{start + len(batch)} из {len(ordered_stickers)}.\n"
                         "Порядок: от самого нового заказа к самому старому."),
            )

        note = f" Не получено стикеров: {missing}." if missing else ""
        await progress.edit_text(f"✅ Готово. Стикеров: {len(ordered_stickers)}.{note}")
    except Exception as e:
        logging.exception("FBS stickers error")
        await progress.edit_text(f"❌ Ошибка FBS: {e}")


def trim_kiz_before_91(code):
    """
    Удаляет 91 и всё после него, остальное оставляет как есть (при любой длине серийного номера).
    Режем по 91, с которого начинается криптохвост: перед ним разделитель GS, или после него
    4 символа ключа и дальше 92 (или конец кода). Так «91» внутри серийного номера не трогаем.
    Кодов без хвоста 91 (носки, колготы с 93 и т.д.) это не касается — они возвращаются без изменений.
    """
    value = str(code or "").strip()
    if not value:
        return value
    # Сканер/1С часто ставят разделитель GS перед 91 — символом \x1d или текстом «\x1d», «<GS>».
    norm = value
    for gs in ("\\x1d", "\\u001d", "\\u001D", "<GS>", "␝"):
        norm = norm.replace(gs, "\x1d")
    # 91 не может стоять в «01 + GTIN + 21» — ищем после него
    start = 18 if norm.startswith("01") and norm[2:16].isdigit() and norm[16:18] == "21" else 1
    found = re.compile(r"\x1d91|91[^\x1d]{4}(?:\x1d?92|$)").search(norm, start)
    if not found:
        return value
    return norm[:found.start()].rstrip("\x1d")


def normalize_full_kiz(code):
    """
    Полный код с криптохвостом и правильными разделителями GS (как просит WB: 01…21…␝91XXXX␝92…).
    Сканер часто теряет GS — без них WB не может проверить код. Без хвоста 91 — код без изменений.
    """
    value = str(code or "").strip()
    norm = value
    for gs in ("\\x1d", "\\u001d", "\\u001D", "<GS>", "␝"):
        norm = norm.replace(gs, "\x1d")
    short = trim_kiz_before_91(norm)
    if short == norm:
        return value
    tail = norm[len(short):].lstrip("\x1d")        # 91 + ключ (4) + [GS] + 92 + криптохвост
    key, rest = tail[2:6], tail[6:].lstrip("\x1d")
    return short + "\x1d91" + key + ("\x1d" + rest if rest else "")


def show_kiz(code):
    """Код для показа в Telegram: GS виден как ␝."""
    return str(code).replace("\x1d", "␝")


def extract_sgtins(meta_row):
    """SGTIN из текущего metaDetails и старого формата meta."""
    values = []
    for detail in meta_row.get("metaDetails") or []:
        if str(detail.get("key") or "").lower() != "sgtin":
            continue
        value = detail.get("value")
        if isinstance(value, list):
            values.extend(str(item) for item in value if item)
        elif value:
            values.append(str(value))

    legacy = meta_row.get("meta") or {}
    legacy_sgtin = legacy.get("sgtin") or {}
    legacy_value = legacy_sgtin.get("value") if isinstance(legacy_sgtin, dict) else legacy_sgtin
    if isinstance(legacy_value, list):
        values.extend(str(item) for item in legacy_value if item)
    elif legacy_value:
        values.append(str(legacy_value))

    direct = meta_row.get("sgtin")
    if isinstance(direct, list):
        values.extend(str(item) for item in direct if item)
    elif direct:
        values.append(str(direct))

    return list(dict.fromkeys(values))


KIZ_LIST_CHUNK = 15   # заказов в одном сообщении списка


async def send_kiz_list(message, progress, items):
    """Список для ручного исправления: короткий код в <code> — нажать, и он скопируется."""
    articles = {}
    try:
        for order in await wb.get_recent_fbs_orders(days=30):
            if order.get("id") is not None:
                articles[int(order["id"])] = order.get("article") or ""
    except Exception:
        logging.exception("Failed to load FBS order articles for KIZ list")
    await progress.edit_text(
        f"✂️ КИЗ с хвостом 91 — нужно исправить вручную: {len(items)} заказ(ов).\n\n"
        "В кабинете WB: открыть заказ → удалить КИЗ → вставить код ниже (нажмите на код — он скопируется) "
        "→ «Сохранить». Так WB проверит код, и при отказе товар вернётся на склад WB.")
    blocks = []
    for order_id, new_values in items:
        article = articles.get(order_id)
        lines = [f"📦 Заказ {order_id}" + (f" — {html.escape(article)}" if article else "")]
        lines += [f"<code>{html.escape(value)}</code>" for value in new_values]
        blocks.append("\n".join(lines))
    for start in range(0, len(blocks), KIZ_LIST_CHUNK):
        await message.reply_text("\n\n".join(blocks[start:start + KIZ_LIST_CHUNK]), parse_mode="HTML")


async def kiz_order_ids():
    """Сборочные задания в открытых поставках."""
    order_ids = []
    for supply in await wb.get_fbs_supplies():
        if supply.get("id"):
            order_ids.extend(await wb.get_supply_order_ids(str(supply["id"])))
    return list(dict.fromkeys(int(oid) for oid in order_ids))


async def fix_kiz_in_assembly(message, write=False, full=False, only=None):
    """
    По умолчанию только список: код, исправленный ботом через API, WB помечает «Проверьте сами»,
    и при отказе покупателя товар едет продавцу, а не на склад WB. write=True (/kiz_fix auto) — записать.
    full=True (/kiz_fix full) — записать полный код с криптохвостом и GS (WB может его проверить).
    only — номер одного сборочного задания.
    """
    progress = await message.reply_text("🔎 Проверяю КИЗ в FBS-заказах на сборке…")
    try:
        order_ids = await kiz_order_ids()
        if only is not None:
            if int(only) not in order_ids:
                await progress.edit_text(f"ℹ️ Задания {only} нет среди заказов на сборке в открытых поставках.")
                return
            order_ids = [int(only)]
        if not order_ids:
            await progress.edit_text("ℹ️ Активных FBS-заказов на сборке нет.")
            return

        meta_rows = await wb.get_fbs_order_meta(order_ids)
        by_id = {}
        for row in meta_rows:
            order_id = row.get("id") or row.get("orderId")
            if order_id is not None:
                by_id[int(order_id)] = row

        changed = already_ok = no_kiz = recreated = 0
        errors, to_fix = [], []

        for order_id in order_ids:
            row = by_id.get(order_id) or {}
            old_values = extract_sgtins(row)
            if not old_values:
                no_kiz += 1
                continue

            new_values = [(normalize_full_kiz if full else trim_kiz_before_91)(value) for value in old_values]
            if new_values == old_values:
                already_ok += 1
                continue
            if any(not value for value in new_values):
                errors.append(f"{order_id}: empty KIZ after trim")
                continue
            if not write:
                to_fix.append((order_id, new_values))
                continue

            try:
                # Как «Сохранить» в кабинете: перезаписываем код поверх старого. Тогда WB сохраняет
                # проверку, пройденную полным кодом со сканера; после удаления новый код без
                # криптохвоста WB проверить не может и пишет «Проверьте сами».
                try:
                    await wb.set_fbs_sgtins(order_id, new_values)
                except Exception:
                    # WB не дал перезаписать — старый способ: удалить и записать заново.
                    await wb.delete_fbs_order_meta(order_id, "sgtin")
                    try:
                        await wb.set_fbs_sgtins(order_id, new_values)
                    except Exception:
                        try:
                            await wb.set_fbs_sgtins(order_id, old_values)  # откат
                        except Exception:
                            logging.exception("Failed to restore original SGTIN for order %s", order_id)
                        raise
                    recreated += 1
                changed += 1
            except Exception as exc:
                logging.exception("KIZ correction failed for order %s", order_id)
                errors.append(f"{order_id}: {exc}")

        if not write:
            if to_fix:
                await send_kiz_list(message, progress, to_fix)
                if errors:
                    await message.reply_text("❌ Ошибки:\n" + "\n".join(errors[:10]))
            else:
                await progress.edit_text(f"✅ КИЗ с хвостом 91 нет. Без 91: {already_ok}, без КИЗ: {no_kiz}"
                                         + (f"\n❌ Ошибок: {len(errors)}\n" + "\n".join(errors[:10]) if errors else ""))
            return

        text = ("✅ Проверка КИЗ завершена" + (" (полный код с GS)" if full else "") + ".\n\n"
                f"✂️ Исправлено: {changed}\n"
                + (f"✅ Уже в правильном формате: {already_ok}\n" if full else f"✅ Уже были без 91: {already_ok}\n")
                + f"➖ Без КИЗ: {no_kiz}\n"
                f"❌ Ошибок: {len(errors)}")
        if recreated:
            text += (f"\n\n⚠️ {recreated} из исправленных WB не дал перезаписать — код удалён и записан заново, "
                     "у них WB может показать «Проверьте сами»")
        if errors:
            text += "\n\n" + "\n".join(errors[:10])
            if len(errors) > 10:
                text += f"\n… ещё {len(errors) - 10}"
        await progress.edit_text(text)
    except Exception as exc:
        logging.exception("KIZ batch correction error")
        await progress.edit_text(f"❌ Ошибка при исправлении КИЗ: {exc}")


async def kiz_fix_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        return
    args = [a.lower() for a in (context.args or [])]
    only = next((a for a in args if a.isdigit()), None)
    if "curl" in args:
        await kiz_curl(update.message, only)
        return
    await fix_kiz_in_assembly(update.message, write="auto" in args or "full" in args, full="full" in args,
                              only=only)


KIZ_WATCH_MINUTES = max(5, int(os.getenv("KIZ_WATCH_MINUTES", "15") or 15))


def _kiz_seen(order_id, code):
    with sqlite3.connect(COST_DB) as c:
        c.execute("CREATE TABLE IF NOT EXISTS kiz_notified(order_id INTEGER, code TEXT, PRIMARY KEY(order_id, code))")
        if c.execute("SELECT 1 FROM kiz_notified WHERE order_id=? AND code=?", (order_id, code)).fetchone():
            return True
        c.execute("INSERT INTO kiz_notified VALUES(?,?)", (order_id, code))
        return False


async def kiz_watch_once(bot):
    """Новые КИЗ с хвостом 91 → сразу присылаем короткий код для ручного «Сохранить» (API WB не проверяет код)."""
    order_ids = await kiz_order_ids()
    if not order_ids:
        return
    items = []
    for row in await wb.get_fbs_order_meta(order_ids):
        order_id = row.get("id") or row.get("orderId")
        if order_id is None:
            continue
        old_values = extract_sgtins(row)
        new_values = [trim_kiz_before_91(v) for v in old_values]
        if new_values != old_values and all(new_values) \
                and not all([_kiz_seen(int(order_id), v) for v in old_values]):   # список: отметить все коды
            items.append((int(order_id), new_values))
    if not items:
        return
    articles = {}
    try:
        for order in await wb.get_recent_fbs_orders(days=30):
            if order.get("id") is not None:
                articles[int(order["id"])] = order.get("article") or ""
    except Exception:
        logging.exception("Failed to load FBS order articles for KIZ watch")
    blocks = []
    for order_id, new_values in items:
        article = articles.get(order_id)
        blocks.append("\n".join([f"📦 Заказ {order_id}" + (f" — {html.escape(article)}" if article else "")]
                                + [f"<code>{html.escape(v)}</code>" for v in new_values]))
    head = (f"✂️ Новые КИЗ с хвостом 91: {len(items)}. В кабинете: заказ → удалить КИЗ → вставить код "
            "(нажмите — скопируется) → «Сохранить».\n\n")
    for start in range(0, len(blocks), KIZ_LIST_CHUNK):
        await bot.send_message(ADMIN_ID, (head if not start else "") + "\n\n".join(blocks[start:start + KIZ_LIST_CHUNK]),
                               parse_mode="HTML")


async def kiz_watch_loop(app):
    if os.getenv("KIZ_WATCH", "on").strip().lower() in ("off", "0", "false", "no"):
        return
    await asyncio.sleep(60)
    while True:
        try:
            await kiz_watch_once(app.bot)
        except Exception as exc:
            logging.exception("KIZ watch error")
            await report_error(app.bot, exc, where="проверка КИЗ", gap=3 * 3600)
        await asyncio.sleep(KIZ_WATCH_MINUTES * 60)


async def kiz_curl(message, order_id):
    """Запрос в формате cURL для поддержки WB (токен не показываем) + текущий код задания."""
    if not order_id:
        await message.reply_text("Использование: /kiz_fix curl <номер сборочного задания>")
        return
    try:
        rows = await wb.get_fbs_order_meta([int(order_id)])
        codes = extract_sgtins(rows[0]) if rows else []
    except Exception as exc:
        await message.reply_text(f"❌ WB: {exc}")
        return
    if not codes:
        await message.reply_text(f"У задания {order_id} нет КИЗ.")
        return
    body = json.dumps({"sgtins": [trim_kiz_before_91(c) for c in codes]})   # GS → \u001d
    curl = (f"curl -X PUT 'https://marketplace-api.wildberries.ru/api/v3/orders/{order_id}/meta/sgtin' \\\n"
            f"  -H 'Authorization: <ТОКЕН>' -H 'Content-Type: application/json' \\\n"
            f"  -d '{body}'")
    await message.reply_text(
        f"📦 Задание {order_id}\nСейчас в WB (␝ = GS):\n"
        + "\n".join(f"<code>{html.escape(show_kiz(c))}</code>" for c in codes)
        + "\n\nЗапрос, которым бот записывает короткий код (токен скрыт):\n"
        f"<pre>{html.escape(curl)}</pre>\nОтвет WB: HTTP 204 (пустой ответ — код принят).",
        parse_mode="HTML")


# ============================================================ отзывы и вопросы
async def push_review(app, r):
    rid = str(r.get("id") or "")
    key = "r_" + rid
    if not rid:
        return 0

    text = str(r.get("text") or "(без текста)")
    rating = int(r.get("productValuation") or r.get("valuation") or 0)
    draft = make_review_reply(
        rating, text, product_name(r),
        pros=str(r.get("pros") or ""),
        cons=str(r.get("cons") or ""),
        user_name=str(r.get("userName") or ""),
    )

    if exists(key):
        row = get(key)
        if row:
            typ, wb_id, old_draft, status = row
            if status in ("answered", "pending_approval", "skipped"):
                return 0
            draft = old_draft or draft

    save(key, "review", rid, draft)
    msg = (
        f"<b>⭐ Новый отзыв</b>\n\n"
        f"<b>Товар:</b> {html.escape(product_name(r))}\n"
        f"<b>Артикул:</b> <code>{html.escape(nm_id(r))}</code>\n"
        f"<b>Оценка:</b> {'⭐' * rating if rating else '—'}\n\n"
        f"<b>Отзыв:</b>\n{html.escape(text)}\n\n"
        f"<b>Ответ на русском:</b>\n{html.escape(draft)}"
    )

    if rating <= 3:  # 1–3★ отправляются только после подтверждения
        set_status(key, "pending_approval")
        await app.bot.send_message(
            ADMIN_ID,
            msg + "\n\n<b>⚠️ Нужна ваша проверка перед отправкой.</b>",
            parse_mode="HTML",
            reply_markup=keyboard(key),
        )
        return 1

    try:
        await wb.answer_review(rid, draft)
        set_status(key, "answered")
        await app.bot.send_message(
            ADMIN_ID,
            msg + "\n\n<b>✅ Ответ отправлен автоматически.</b>",
            parse_mode="HTML",
        )
    except Exception as e:
        set_status(key, "send_error")
        logging.exception("Auto review answer failed")
        await app.bot.send_message(
            ADMIN_ID,
            msg + f"\n\n<b>❌ Автоотправка не удалась:</b> {html.escape(str(e))}",
            parse_mode="HTML",
            reply_markup=keyboard(key),
        )
    return 1


# Ответы на вопросы без подтверждения: QUESTIONS_AUTO=on (тогда сами уходят только простые вопросы).
QUESTIONS_AUTO = os.getenv("QUESTIONS_AUTO", "off").strip().lower() in ("on", "1", "true", "yes")


async def push_question(app, q):
    qid = str(q.get("id") or "")
    key = "q_" + qid
    if not qid:
        return 0

    text = str(q.get("text") or "(без текста)")
    row = get(key) if exists(key) else None
    # «answered» из старой версии: ответ уходил в неверном формате, WB его не сохранил и вопрос всё ещё без ответа —
    # пишем ответ заново (дальше статус «answered2» / «waiting»). Остальные статусы уже решены.
    if row and row[3] != "answered":
        return 0
    draft, auto = await question_ai.draft(text, product_name(q))
    auto = auto and QUESTIONS_AUTO   # по умолчанию каждый ответ — только после «✅ Отправить» владельца

    save(key, "question", qid, draft)
    msg = (
        f"<b>❓ Новый вопрос</b>\n\n"
        f"<b>Товар:</b> {html.escape(product_name(q))}\n"
        f"<b>Артикул:</b> <code>{html.escape(nm_id(q))}</code>\n\n"
        f"<b>Вопрос:</b>\n{html.escape(text)}\n\n"
        f"<b>Ответ на русском:</b>\n{html.escape(draft)}"
    )

    if not auto:   # решает владелец
        set_status(key, "waiting")
        await app.bot.send_message(
            ADMIN_ID, msg + "\n\n<b>✋ Ответ ждёт вашего решения:</b> «Отправить», «Изменить» или «Пропустить».",
            parse_mode="HTML", reply_markup=keyboard(key))
        return 1

    try:
        await wb.answer_question(qid, draft)
        set_status(key, "answered2")
        await app.bot.send_message(
            ADMIN_ID,
            msg + "\n\n<b>✅ Ответ на вопрос отправлен автоматически.</b>",
            parse_mode="HTML",
        )
    except Exception as e:
        set_status(key, "send_error")
        logging.exception("Auto question answer failed")
        await app.bot.send_message(
            ADMIN_ID,
            msg + f"\n\n<b>❌ Автоотправка не удалась:</b> {html.escape(str(e))}",
            parse_mode="HTML",
            reply_markup=keyboard(key),
        )
    return 1


def product_name(item):
    p = item.get("productDetails") or {}
    return str(p.get("productName") or p.get("imtName") or "—")


def nm_id(item):
    p = item.get("productDetails") or {}
    return str(p.get("nmId") or item.get("nmId") or "—")


async def check_all(app):
    count = 0
    for r in reversed(await wb.get_unanswered_reviews(WB_TAKE)):
        count += await push_review(app, r)
    for q in reversed(await wb.get_unanswered_questions(WB_TAKE)):
        count += await push_question(app, q)
    return count


async def check_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        return
    m = await update.message.reply_text("Проверяю вопросы и отзывы Wildberries…")
    try:
        n = await check_all(context.application)
        await m.edit_text(f"✅ Готово. Новых вопросов/отзывов: {n}")
    except Exception as e:
        logging.exception("WB check error")
        await m.edit_text(f"❌ Ошибка: {e}")


# ============================================================ ежедневный отчёт по отзывам
EKB = ZoneInfo("Asia/Yekaterinburg")
REVIEW_REPORT_HOUR = 23
REVIEW_REPORT_MINUTE = 30


async def reviews_day_report_text() -> str:
    now = datetime.now(EKB)
    day_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    reviews = await wb.get_reviews_between(day_start.timestamp(), now.timestamp())
    seen = set()
    stars = {i: 0 for i in range(1, 6)}
    for r in reviews:
        rid = r.get("id")
        if rid in seen:
            continue
        seen.add(rid)
        rating = int(r.get("productValuation") or r.get("valuation") or 0)
        if rating in stars:
            stars[rating] += 1
    total = sum(stars.values())
    lines = [
        f"📊 Отзывы за {now:%d.%m.%Y} (00:00–{now:%H:%M} ЕКБ)",
        "",
        f"Всего отзывов: {total}",
        "",
    ]
    lines += [f"{'⭐' * i} — {stars[i]}" for i in range(5, 0, -1)]
    return "\n".join(lines)


async def reviews_today_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        return
    m = await update.message.reply_text("Считаю отзывы за сегодня…")
    try:
        text = await reviews_day_report_text()
        await m.edit_text(text)
        voice.schedule(context.bot, ADMIN_ID, text)
    except Exception as e:
        logging.exception("Reviews report error")
        await m.edit_text(f"❌ Ошибка: {e}")


async def reviews_report_loop(app):
    while True:
        now = datetime.now(EKB)
        target = now.replace(hour=REVIEW_REPORT_HOUR, minute=REVIEW_REPORT_MINUTE,
                             second=0, microsecond=0)
        if target <= now:
            target += timedelta(days=1)
        await asyncio.sleep((target - now).total_seconds())
        try:
            text = await reviews_day_report_text()
            await app.bot.send_message(ADMIN_ID, text)
            voice.schedule(app.bot, ADMIN_ID, text)
        except Exception as exc:
            logging.exception("Daily reviews report failed")
            await report_error(app.bot, exc, where="вечерний отчёт по отзывам")
        await asyncio.sleep(60)


# ============================================================ товарные стикеры
MAX_STICKER_COPIES = 500


async def product_stickers_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        return
    await ask_sticker_barcode(update.message, context)


async def ask_sticker_barcode(message, context):
    context.user_data["sticker_step"] = "barcode"
    context.user_data.pop("sticker_item", None)
    await message.reply_text("🏷 Отправьте баркод товара.\nНапример: 2041234567890")


async def handle_sticker_input(message, context, step: str, text: str):
    """Шаг 1: баркод → ищем карточку. Шаг 2: количество → PDF."""
    from product_stickers import find_item_by_barcode, stickers_pdf as product_pdf

    if step == "barcode":
        code = "".join(text.split())
        if not code.isalnum():
            context.user_data["sticker_step"] = "barcode"
            await message.reply_text("❗ Баркод должен содержать только цифры/буквы. Отправьте ещё раз.")
            return
        progress = await message.reply_text("🔎 Ищу товар в карточках WB…")
        try:
            item = find_item_by_barcode(await wb.get_cards_by_text(code), code)
            if item is None:
                # textSearch находит не всегда — проверяем весь каталог.
                item = find_item_by_barcode(await wb.get_all_cards(), code)
        except Exception as e:
            logging.exception("Sticker card lookup error")
            await progress.edit_text(
                "❌ Нет доступа к карточкам товаров WB. Добавьте в Railway переменную "
                "WB_CONTENT_API_TOKEN с токеном категории «Контент».\n"
                f"Ответ WB: {e}")
            return
        if item is None:
            context.user_data["sticker_step"] = "barcode"
            await progress.edit_text(f"❌ Товар с баркодом {code} не найден. Проверьте и отправьте ещё раз.")
            return
        context.user_data["sticker_item"] = item
        context.user_data["sticker_step"] = "qty"
        await progress.edit_text(
            "✅ Товар найден:\n\n"
            f"<b>Название:</b> {html.escape(item['name'] or '—')}\n"
            f"<b>Артикул:</b> {html.escape(item['article'] or '—')}\n"
            f"<b>Цвет:</b> {html.escape(item['color'] or '—')}\n"
            f"<b>Размер:</b> {html.escape(item['size'] or '—')}\n\n"
            "🔢 Сколько стикеров напечатать?",
            parse_mode="HTML",
        )
        return

    if step == "qty":
        item = context.user_data.get("sticker_item")
        try:
            qty = int(text.strip())
        except ValueError:
            qty = 0
        if not item or not 1 <= qty <= MAX_STICKER_COPIES:
            context.user_data["sticker_step"] = "qty"
            await message.reply_text(f"❗ Введите число от 1 до {MAX_STICKER_COPIES}.")
            return
        context.user_data.pop("sticker_item", None)
        await message.reply_document(
            document=product_pdf([item] * qty),
            filename=f"Sticker_{item['barcode']}_x{qty}.pdf",
            caption=f"🏷 {item['article'] or item['barcode']} — {qty} шт. (58×40 мм)",
            reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton("🏷 Ещё стикер", callback_data="sticker:new")]]),
        )


# ============================================================ SEO / воронка
SEO_ANALYTICS_URL = "https://seller-analytics-api.wildberries.ru/api/analytics/v3/sales-funnel/products"


def _wb_seo_post(url: str, payload: dict) -> dict:
    if not WB_SEO_API_TOKEN:
        raise RuntimeError("В Railway/сервере не задан WB_SEO_API_TOKEN")
    req = urllib.request.Request(
        url,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Authorization": WB_SEO_API_TOKEN, "Content-Type": "application/json",
                 "Accept": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", errors="replace")[:500]
        if e.code == 401:
            raise RuntimeError("WB отклонил токен (401). Проверьте WB_SEO_API_TOKEN.")
        if e.code == 403:
            raise RuntimeError("Нет доступа к аналитике WB (403). Проверьте права токена.")
        if e.code == 402:
            raise RuntimeError("WB Analytics требует платный доступ/подписку для этого метода (402).")
        if e.code == 400:
            raise RuntimeError(f"WB Analytics отклонил параметры запроса (400): {body}")
        if e.code == 429:
            raise RuntimeError("Лимит запросов WB. Попробуйте через 20 секунд.")
        raise RuntimeError(f"Ошибка WB API {e.code}: {body}")


def _seo_period(days: int = 30):
    today = datetime.now(MOSCOW).date()
    begin = today - timedelta(days=max(1, days) - 1)
    return begin.isoformat(), today.isoformat()


async def get_wb_funnel(days: int = 30):
    begin, end = _seo_period(days)
    payload = {
        "selectedPeriod": {"start": begin, "end": end},
        "nmIds": [], "brandNames": [], "subjectIds": [], "tagIds": [],
        "skipDeletedNm": True, "limit": 1000, "offset": 0,
    }
    result = await asyncio.to_thread(_wb_seo_post, SEO_ANALYTICS_URL, payload)
    data = (result or {}).get("data") or {}
    cards = data.get("products") or data.get("cards") or []
    rows = []
    for card in cards:
        selected = ((card.get("statistics") or {}).get("selectedPeriod") or {})
        views = selected.get("openCount")
        if views is None:
            views = selected.get("openCardCount")
        cart = selected.get("cartCount")
        if cart is None:
            cart = selected.get("addToCartCount")
        orders = selected.get("orderCount")
        if orders is None:
            orders = selected.get("ordersCount")
        rows.append({
            "nmID": card.get("nmID") or card.get("nmId"),
            "vendorCode": card.get("vendorCode") or card.get("supplierArticle") or "—",
            "name": card.get("imtName") or card.get("productName") or "Товар",
            "views": int(views or 0),
            "cart": int(cart or 0),
            "orders": int(orders or 0),
        })
    return begin, end, rows


def _seo_report_text(kind: str, begin: str, end: str, rows: list[dict]) -> str:
    views = sum(x["views"] for x in rows)
    cart = sum(x["cart"] for x in rows)
    orders = sum(x["orders"] for x in rows)
    if kind == "card_views":
        title, key = "👁 Пришли в карточку", "views"
    elif kind == "add_to_cart":
        title, key = "🛒 Добавили в корзину", "cart"
    elif kind == "orders":
        title, key = "📦 Заказали", "orders"
    else:
        c1 = (cart / views * 100) if views else 0
        c2 = (orders / cart * 100) if cart else 0
        return (f"📊 Воронка продаж\n📅 {begin} — {end}\n\n"
                f"👁 Пришли в карточку: {views:,}\n"
                f"🛒 Добавили в корзину: {cart:,} ({c1:.1f}%)\n"
                f"📦 Заказали: {orders:,} ({c2:.1f}%)").replace(",", " ")
    total = {"views": views, "cart": cart, "orders": orders}[key]
    top = sorted(rows, key=lambda x: x[key], reverse=True)[:10]
    lines = [title, f"📅 {begin} — {end}", "", f"Всего: {total:,}", "", "Топ товаров:"]
    for x in top:
        lines.append(f"• {x.get('vendorCode') or '—'} · {str(x.get('name') or 'Товар')[:35]}: {x[key]:,}")
    return "\n".join(lines).replace(",", " ")


async def seo_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        return
    await update.message.reply_text("🔍 SEO / Позиции\n\nВыберите показатель:", reply_markup=seo_menu_keyboard())


async def send_seo_metric(message, kind: str, seller_article: str | None = None):
    wait = await message.reply_text("⏳ Загружаю аналитику WB…")
    try:
        begin, end, rows = await get_wb_funnel(30)
        if seller_article:
            wanted = seller_article.strip().casefold()
            rows = [r for r in rows if str(r.get("vendorCode") or "").strip().casefold() == wanted]
        if not rows:
            suffix = f" для артикула продавца {seller_article}" if seller_article else ""
            await wait.edit_text(f"На выбранный период WB не вернул данные{suffix}.")
            return
        text = _seo_report_text(kind, begin, end, rows)
        if seller_article:
            text = f"🏷 Артикул продавца: {seller_article}\n\n" + text
        await wait.edit_text(text)
    except Exception as exc:
        logging.exception("WB SEO analytics error")
        await wait.edit_text(f"❌ {exc}")


# ============================================================ финансы
def finance_period(period):
    today = datetime.now(MOSCOW).date()
    if period == "today":
        return today, today, "Сегодня"
    if period == "week":
        return today - timedelta(days=today.weekday()), today, "Эта неделя"
    if period == "month":
        return today.replace(day=1), today, "Этот месяц"
    if period == "year":
        return today.replace(month=1, day=1), today, "Этот год"
    raise ValueError("Неизвестный период")


async def finance_test_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        return
    message = await update.message.reply_text("💰 Проверяю подключение к WB Finance API...")
    try:
        finance = WBFinanceClient()
        await finance.test_connection()
        await message.edit_text("✅ WB Finance API работает.\nТокен WB_FINANCE_TOKEN подключён.")
    except Exception as e:
        logging.exception("Finance API test error")
        await message.edit_text(f"❌ Ошибка WB Finance API:\n{e}")


async def finance_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        return
    await update.message.reply_text("💰 Финансы\n\nВыберите период:", reply_markup=finance_menu_keyboard())


async def finance_period_report(message, period):
    start_date, end_date, title = finance_period(period)
    progress = await message.reply_text(f"💰 {title}\nПолучаю данные WB...")
    try:
        finance = WBFinanceClient()
        rows = await finance.get_sales_report(start_date, end_date)
        if not rows:
            await progress.edit_text(f"💰 {title}\n\nЗа этот период данных нет.")
            return

        def num(row, key):
            try:
                return float(str(row.get(key, 0) or 0).replace(",", "."))
            except (TypeError, ValueError):
                return 0.0

        sales_qty = returns_qty = 0.0
        sales_retail = returns_retail = 0.0
        sales_for_pay = returns_for_pay = 0.0
        sales_corr_pay = returns_corr_pay = 0.0
        acquiring = commission = base_commission = 0.0
        logistics = reverse_logistics = 0.0
        storage_sum = acceptance = penalties = deductions = 0.0
        rebill = additional = 0.0
        net_units_by_nm = {}

        for row in rows:
            op = str(row.get("sellerOperName") or "")
            bonus = str(row.get("bonusTypeName") or "")

            if op == "Продажа":
                sales_qty += num(row, "quantity")
                sales_retail += num(row, "retailAmount")
                sales_for_pay += num(row, "forPay")
                acquiring += num(row, "acquiringFee")
                commission += num(row, "ppvzSalesCommission")
                # комиссия по тарифу: от цены со скидкой продавца (до скидки WB/СПП)
                base_commission += (num(row, "retailPriceWithDisc") * (num(row, "quantity") or 1)
                                    * num(row, "commissionPercent") / 100)
                nm = str(row.get("nmId") or "")
                if nm:
                    net_units_by_nm[nm] = net_units_by_nm.get(nm, 0.0) + num(row, "quantity")

            elif op == "Возврат":
                returns_qty += num(row, "quantity")
                returns_retail += num(row, "retailAmount")
                returns_for_pay += num(row, "forPay")
                acquiring -= num(row, "acquiringFee")
                commission -= num(row, "ppvzSalesCommission")
                base_commission -= (num(row, "retailPriceWithDisc") * (num(row, "quantity") or 1)
                                    * num(row, "commissionPercent") / 100)
                nm = str(row.get("nmId") or "")
                if nm:
                    net_units_by_nm[nm] = net_units_by_nm.get(nm, 0.0) - num(row, "quantity")

            elif op == "Коррекция продаж":
                # Денежная корректировка — не новая физическая продажа.
                sales_corr_pay += num(row, "forPay")
                commission += num(row, "ppvzSalesCommission")

            elif op == "Коррекция возвратов":
                returns_corr_pay += num(row, "forPay")
                commission -= num(row, "ppvzSalesCommission")

            elif op == "Доставка":
                value = num(row, "deliveryService")
                if "От клиента" in bonus or "К продавцу" in bonus:
                    reverse_logistics += value
                else:
                    logistics += value

            elif op == "Хранение":
                storage_sum += num(row, "paidStorage")

            elif op == "Обработка товара":
                acceptance += num(row, "paidAcceptance")

            rebill += num(row, "rebillLogisticCost")
            penalties += num(row, "penalty")
            deductions += num(row, "deduction")
            additional += num(row, "additionalPayment")

        net_sales_retail = sales_retail - returns_retail
        net_for_pay = sales_for_pay - returns_for_pay + sales_corr_pay - returns_corr_pay
        # Сколько WB удержал из реализации (комиссия + эквайринг) и сколько вернул скидкой СПП:
        # в отчёте «комиссия» уже уменьшена на скидку WB покупателю, поэтому бывает около нуля или минус.
        wb_kept = net_sales_retail - net_for_pay
        spp_compensation = base_commission + acquiring - wb_kept

        # Намеренно НЕ называется чистой прибылью: forPay уже учитывает расчёты WB,
        # поэтому отдельные статьи показываются без двойного вычитания.
        wb_expenses_visible = logistics + reverse_logistics + storage_sum + acceptance + rebill + penalties + deductions

        product_costs = get_product_costs()
        cogs = 0.0
        missing_costs = []
        for nm, units in net_units_by_nm.items():
            if units <= 0:
                continue
            if nm in product_costs:
                cogs += units * product_costs[nm]
            else:
                missing_costs.append((nm, units))

        # Налоги и взносы, введённые вручную.
        tax_payments = get_tax_payments(start_date.year)
        taxes_for_period = 0.0
        if period == "month":
            taxes_for_period = tax_payments.get(("month", start_date.month), 0.0)
        elif period == "year":
            taxes_for_period = sum(tax_payments.get(("quarter", q), 0.0) for q in range(1, 5))
            taxes_for_period += tax_payments.get(("annual_1", 0), 0.0)
            taxes_for_period += tax_payments.get(("pension", 0), 0.0)

        extra_expense_rows = get_extra_expenses(start_date, end_date)
        extra_expenses_total = sum(float(row[3]) for row in extra_expense_rows)

        wb_payout_net = net_for_pay - wb_expenses_visible + additional
        net_profit = wb_payout_net - cogs - taxes_for_period - extra_expenses_total
        profit_is_complete = not missing_costs

        text = (
            f"💰 <b>{html.escape(title)}</b>\n"
            f"📅 {start_date.isoformat()} — {end_date.isoformat()}\n\n"
            f"🛍 <b>Продажи:</b> {sales_qty:g} шт. / {money_fmt(sales_retail)}\n"
            f"↩️ <b>Возвраты:</b> {returns_qty:g} шт. / {money_fmt(returns_retail)}\n"
            f"💵 <b>Продажи минус возвраты:</b> {money_fmt(net_sales_retail)}\n\n"
            f"🏦 <b>WB forPay:</b> {money_fmt(net_for_pay)}\n"
            f"📊 Комиссия WB по тарифу: {money_fmt(base_commission)}\n"
            f"🎁 Скидка WB покупателям (СПП) за счёт комиссии: −{money_fmt(spp_compensation)}\n"
            f"📊 Комиссия WB в отчёте (тариф − СПП): {money_fmt(commission)}\n"
            f"💳 Эквайринг: {money_fmt(acquiring)}\n"
            f"🧾 <b>WB удержал из реализации:</b> {money_fmt(wb_kept)}"
            + (f" ({wb_kept / net_sales_retail * 100:.1f}%)" if net_sales_retail else "") + "\n\n"
            f"🚚 Логистика: {money_fmt(logistics)}\n"
            f"🔄 Обратная логистика: {money_fmt(reverse_logistics)}\n"
            f"📦 Размещение/перемещение: {money_fmt(rebill)}\n"
            f"🏬 Хранение: {money_fmt(storage_sum)}\n"
            f"📥 Приёмка/обработка: {money_fmt(acceptance)}\n"
            f"⚠️ Штрафы: {money_fmt(penalties)}\n"
            f"➖ Удержания: {money_fmt(deductions)}\n"
            f"➕ Доп. выплаты: {money_fmt(additional)}\n\n"
            f"🧾 <b>Отдельные WB-расходы:</b> {money_fmt(wb_expenses_visible)}\n\n"
            f"📦 <b>Себестоимость:</b> {money_fmt(cogs)}\n"
            f"🧾 <b>Налоги и взносы:</b> {money_fmt(taxes_for_period)}\n"
            f"🧾 <b>Доп. расходы:</b> {money_fmt(extra_expenses_total)}\n"
            f"⚠️ Без себестоимости: {len(missing_costs)} nmId\n\n"
            + (f"💰 <b>Чистая прибыль:</b> {money_fmt(net_profit)}\n\n" if profit_is_complete
               else "💰 <b>Чистая прибыль:</b> не рассчитана\n\n")
            + "ℹ️ Формула: к перепислению после WB-расходов − себестоимость − налоги/взносы − доп. расходы. "
              "Выведенные деньги не считаются расходом."
            + ("\n⚠️ Прибыль предварительная: есть товары без себестоимости." if missing_costs else "")
        )
        await progress.edit_text(text, parse_mode="HTML")
        voice.schedule(message.get_bot(), ADMIN_ID, text)
    except Exception as e:
        logging.exception("Finance period report error")
        await progress.edit_text(f"❌ WB Finance API:\n{e}")


async def finance_operations_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        return
    message = await update.message.reply_text("📊 Анализирую операции WB за этот месяц...")
    try:
        now = datetime.now(MOSCOW)
        date_to = now.date()
        date_from = date_to.replace(day=1)

        finance = WBFinanceClient()
        rows = await finance.get_sales_report(date_from, date_to)
        if not rows:
            await message.edit_text("За этот месяц данных нет.")
            return

        # Группируем по реальным меткам операций, не угадывая логику WB.
        label_keys = ("sellerOperName", "supplierOperName", "operationName", "docTypeName", "bonusTypeName")
        groups = {}
        for row in rows:
            labels = [f"{key}={row.get(key)}" for key in label_keys if row.get(key) not in (None, "")]
            label = " | ".join(labels) if labels else "Без названия операции"
            item = groups.setdefault(label, {
                "rows": 0, "quantity": 0.0, "retailAmount": 0.0, "forPay": 0.0,
                "deliveryService": 0.0, "rebillLogisticCost": 0.0, "paidStorage": 0.0,
                "paidAcceptance": 0.0, "penalty": 0.0, "deduction": 0.0,
                "acquiringFee": 0.0, "ppvzSalesCommission": 0.0,
            })
            item["rows"] += 1
            for key in tuple(item.keys()):
                if key == "rows":
                    continue
                try:
                    item[key] += float(str(row.get(key, 0) or 0).replace(",", "."))
                except (TypeError, ValueError):
                    pass

        lines = [
            "📊 WB Finance — операции",
            f"Период: {date_from.isoformat()} — {date_to.isoformat()}",
            f"Строк: {len(rows)}",
            f"Типов операций: {len(groups)}",
            "",
        ]
        for idx, (label, values) in enumerate(
                sorted(groups.items(), key=lambda x: (-x[1]["rows"], x[0])), 1):
            lines.append(f"{idx}. {label}")
            lines.append(f"   rows={values['rows']}; quantity={values['quantity']:g}")
            money_parts = []
            for key in ("retailAmount", "forPay", "deliveryService", "rebillLogisticCost",
                        "paidStorage", "paidAcceptance", "penalty", "deduction",
                        "acquiringFee", "ppvzSalesCommission"):
                value = values[key]
                if abs(value) > 0.000001:
                    money_parts.append(f"{key}={value:.2f}")
            if money_parts:
                lines.append("   " + "; ".join(money_parts))
            lines.append("")

        chunks = []
        current = ""
        for line in "\n".join(lines).splitlines(True):
            if len(current) + len(line) > 3800:
                chunks.append(current.rstrip())
                current = ""
            current += line
        if current.strip():
            chunks.append(current.rstrip())

        await message.edit_text(chunks[0])
        for chunk in chunks[1:]:
            await update.message.reply_text(chunk)
    except Exception as e:
        logging.exception("Finance operations error")
        await message.edit_text(f"❌ WB Finance API:\n{e}")


async def finance_sample_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        return
    message = await update.message.reply_text("🔎 Получаю 1 пример из WB Finance...")
    try:
        now = datetime.now(MOSCOW)
        date_to = now.date()
        date_from = date_to.replace(day=1)

        finance = WBFinanceClient()
        rows = await finance.get_sales_report(date_from, date_to)
        if not rows:
            await message.edit_text("За этот месяц данных нет.")
            return

        # Строка продажи показывает поля комиссии/СПП; если её нет — первая строка.
        row = next((r for r in rows if r.get("sellerOperName") == "Продажа"), rows[0])
        # Только бизнес-поля отчёта; токены и переменные окружения никогда не включаются.
        preferred = [
            "nmId", "supplierArticle", "barcode", "subjectName",
            "operationName", "supplierOperName", "docTypeName",
            "quantity", "retailPrice", "retailAmount", "retailAmountWithdiscRub",
            "retailAmountForSupplier", "ppvzForPay", "commissionPercent",
            "deliveryAmount", "deliveryRub", "rebillLogisticCost",
            "storageFee", "acceptance", "acceptanceFee", "penalty", "deduction",
            "additionalPayment", "acquiringFee", "acquiringPercent",
            "cashbackAmount", "returnAmount", "saleId", "orderDt", "saleDt", "createDate",
        ]
        sample = {key: row.get(key) for key in preferred if key in row}
        finance_words = ("amount", "price", "pay", "commission", "delivery", "logistic",
                         "storage", "accept", "penalty", "deduction", "acquiring",
                         "return", "sale", "quantity", "fee", "rub", "oper", "doc", "ppvz", "spp", "kvw", "percent")
        for key, value in row.items():
            low = key.lower()
            if key not in sample and any(word in low for word in finance_words):
                sample[key] = value

        lines = ["🔎 WB Finance — пример 1 строки", f"Период: {date_from.isoformat()} — {date_to.isoformat()}", ""]
        for key in sorted(sample):
            value = sample[key]
            rendered = json.dumps(value, ensure_ascii=False) if isinstance(value, (dict, list)) else str(value)
            lines.append(f"{key}: {rendered}")

        payload = "\n".join(lines)
        chunks = [payload[i:i + 3800] for i in range(0, len(payload), 3800)]
        await message.edit_text(chunks[0])
        for chunk in chunks[1:]:
            await update.message.reply_text(chunk)
    except Exception as e:
        logging.exception("Finance sample error")
        await message.edit_text(f"❌ WB Finance API:\n{e}")


# ============================================================ callback и текст
async def callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    if not q or not is_admin(q.from_user.id):
        return
    await q.answer()
    data = q.data or ""
    if not data.startswith("sticker:"):
        # Другая кнопка — выходим из ввода баркода, чтобы не перехватить чужой текст.
        context.user_data.pop("sticker_step", None)

    if data == "fix_kiz":
        await fix_kiz_in_assembly(q.message)
        return
    if data == "sticker:new":
        await ask_sticker_barcode(q.message, context)
        return
    if data == "fbs_confirm_all":
        await q.edit_message_reply_markup(reply_markup=None)
        await confirm_all_new_fbs(q.message, context.application)
        return
    if data == "cost:add":
        context.user_data["cost_step"] = "nm_id"
        await q.message.reply_text("🔢 Отправьте nmId товара.\nНапример: 444444444")
        return
    if data == "cost:missing":
        try:
            await q.message.reply_text("🔎 Загружаю список одним запросом WB...")
            context.user_data["missing_cost_queue"] = await load_missing_cost_queue()
            await ask_next_missing_cost(q.message, context)
        except Exception as e:
            logging.exception("Missing costs error")
            await q.message.reply_text(f"❌ WB Finance API:\n{e}")
        return
    if data == "cost:ask":
        await start_cards_cost_queue(q.message, context)
        return
    if data == "cost:template":
        try:
            await send_cost_template(context.bot)
        except Exception as e:
            logging.exception("Cost template error")
            await q.message.reply_text(f"❌ WB Content API:\n{e}")
        return
    if data == "cost:import":
        context.user_data["cost_import"] = True
        await q.message.reply_text(COST_IMPORT_HELP)
        return
    if data == "cost:export":
        await send_costs_csv(context.bot)
        return
    if data == "cost:list":
        costs = get_product_costs()
        if not costs:
            await q.message.reply_text("Себестоимость пока не указана.")
            return
        try:
            articles = {str(c.get("nmID")): str(c.get("vendorCode") or "").strip() for c in await wb.get_all_cards()}
        except Exception:
            logging.exception("Cards for cost list failed")
            articles = {}
        rows = sorted(costs.items(), key=lambda kv: ((articles.get(kv[0]) or "~" + kv[0]).casefold()))
        lines = ["📋 Себестоимость (артикул продавца — nmId):"]
        for nm, value in rows:
            article = articles.get(nm)
            name = f"{article} ({nm})" if article else f"{nm} — карточки нет в WB"
            lines.append(f"{name}: {value:,.2f} ₽".replace(",", " "))
        for start in range(0, len(lines), 80):   # лимит сообщения Telegram
            await q.message.reply_text("\n".join(lines[start:start + 80]))
        return

    if data == "expense:menu":
        await q.message.reply_text("🧾 Доп. расходы", reply_markup=extra_expenses_keyboard())
        return
    if data == "expense:add":
        context.user_data["expense_input"] = {"step": "name"}
        await q.message.reply_text("✏️ Введите название расхода.\nНапример: Реклама")
        return
    if data == "expense:list":
        today = datetime.now(MOSCOW).date()
        rows = get_extra_expenses(today.replace(day=1), today)
        if not rows:
            await q.message.reply_text("📋 В этом месяце доп. расходов пока нет.",
                                       reply_markup=extra_expenses_keyboard())
            return
        total = sum(float(r[3]) for r in rows)
        lines = ["📋 Доп. расходы этого месяца:", ""]
        buttons = []
        for expense_id, expense_date, name, amount in rows[:20]:
            money = f"{amount:,.2f}".replace(",", " ").replace(".", ",")
            lines.append(f"{expense_date} — {name}: {money} ₽")
            buttons.append([InlineKeyboardButton(f"🗑 {name[:25]} — {money} ₽",
                                                 callback_data=f"expense:del:{expense_id}")])
        lines += ["", f"💰 Всего: {total:,.2f} ₽".replace(",", " ")]
        buttons.append([InlineKeyboardButton("➕ Добавить расход", callback_data="expense:add")])
        await q.message.reply_text("\n".join(lines), reply_markup=InlineKeyboardMarkup(buttons))
        return
    if data.startswith("expense:del:"):
        delete_extra_expense(int(data.rsplit(":", 1)[1]))
        await q.message.reply_text("✅ Расход удалён.", reply_markup=extra_expenses_keyboard())
        return

    if data == "tax:menu":
        await q.message.reply_text("🧾 Налоги и взносы\n\nВыберите год:", reply_markup=tax_year_keyboard())
        return
    if data.startswith("taxyear:"):
        year = int(data.split(":")[1])
        await q.message.reply_text(f"🧾 Налоги и взносы — {year}", reply_markup=tax_menu_keyboard(year))
        return
    if data.startswith("taxusncheck:"):
        import usn
        context.application.create_task(usn.send_check(q.get_bot(), q.message.chat_id, int(data.split(":")[1])))
        return
    if data.startswith("taxusn:"):
        import usn
        context.application.create_task(usn.send_report(q.get_bot(), q.message.chat_id, int(data.split(":")[1])))
        return
    if data.startswith("taxmonths:"):
        year = int(data.split(":")[1])
        await q.message.reply_text(f"📅 По месяцам — {year}", reply_markup=tax_months_keyboard(year))
        return
    if data.startswith("taxmonth:"):
        _, year, month = data.split(":")
        context.user_data["tax_input"] = {"year": int(year), "type": "month", "no": int(month)}
        await q.message.reply_text("💰 Введите фактически уплаченную сумму за этот месяц:")
        return
    if data.startswith("taxq:"):
        _, year, quarter = data.split(":")
        context.user_data["tax_input"] = {"year": int(year), "type": "quarter", "no": int(quarter)}
        await q.message.reply_text(f"💰 Введите уплаченную сумму налога (аванса) за {quarter} квартал:")
        return
    if data.startswith("tax1:"):
        year = int(data.split(":")[1])
        context.user_data["tax_input"] = {"year": year, "type": "annual_1", "no": 0}
        await q.message.reply_text(f"➕ Введите сумму годового 1% за {year} год:")
        return
    if data.startswith("pension:"):
        year = int(data.split(":")[1])
        context.user_data["tax_input"] = {"year": year, "type": "pension", "no": 0}
        await q.message.reply_text(f"👤 Введите сумму взносов в пенсионный фонд за {year} год:")
        return
    if data.startswith("taxtotal:"):
        year = int(data.split(":")[1])
        p = get_tax_payments(year)
        quarters = [p.get(("quarter", i), 0.0) for i in range(1, 5)]
        annual_1 = p.get(("annual_1", 0), 0.0)
        pension = p.get(("pension", 0), 0.0)
        total = sum(quarters) + annual_1 + pension
        await q.message.reply_text(
            f"📊 Налоги и взносы — {year}\n\n"
            f"1️⃣ 1 квартал: {money_fmt(quarters[0])}\n"
            f"2️⃣ 2 квартал: {money_fmt(quarters[1])}\n"
            f"3️⃣ 3 квартал: {money_fmt(quarters[2])}\n"
            f"4️⃣ 4 квартал: {money_fmt(quarters[3])}\n\n"
            f"➕ Годовой 1%: {money_fmt(annual_1)}\n"
            f"👤 Пенсионный фонд: {money_fmt(pension)}\n\n"
            f"💰 Всего: {money_fmt(total)}",
            reply_markup=tax_menu_keyboard(year))
        return

    if data == "seo:menu":
        await q.message.reply_text("🔍 SEO / Позиции\n\nВыберите показатель:", reply_markup=seo_menu_keyboard())
        return
    if data.startswith("seo:"):
        kind = data.split(":", 1)[1]
        if kind in {"card_views", "add_to_cart", "orders", "funnel"}:
            context.user_data["seo_metric_kind"] = kind
            await q.message.reply_text(
                "🏷 Отправьте артикул продавца.\n"
                "Например: 12345-A\n\n"
                "Чтобы показать данные по всем товарам, отправьте: ВСЕ")
            return
        labels = {
            "positions": "🔎 Позиции товаров",
            "keywords": "🔑 Ключевые запросы",
            "changes": "📈 Рост / падение позиций",
        }
        await q.message.reply_text(
            f"{labels.get(kind, 'SEO')}\n\n"
            "ℹ️ Search Report API WB требует «Джем». Без него позиции по частым запросам "
            "показывает /positions (скрипт для браузера).")
        return

    if data.startswith("finance:"):
        await finance_period_report(q.message, data.split(":", 1)[1])
        return

    action, _, key = data.partition(":")
    if action == "fbs":
        await q.edit_message_reply_markup(reply_markup=None)
        await send_supply_stickers(q.message, key)
        return

    row = get(key)
    if not row:
        await q.message.reply_text("❌ Данные не найдены.")
        return
    typ, wb_id, draft, status = row

    if action == "send":
        try:
            if typ == "review":
                await wb.answer_review(wb_id, draft)
            else:
                await wb.answer_question(wb_id, draft)
            set_status(key, "answered" if typ == "review" else "answered2")
            await q.edit_message_reply_markup(reply_markup=None)
            await q.message.reply_text("✅ Ответ отправлен в Wildberries.")
        except Exception as e:
            await q.message.reply_text(f"❌ Ошибка Wildberries: {e}")
    elif action == "edit":
        context.user_data["editing_key"] = key
        await q.message.reply_text(
            "✏️ Отправьте новый текст ответа следующим сообщением.\n\n"
            f"Текущий ответ:\n{draft}")
    elif action == "skip":
        set_status(key, "skipped")
        await q.edit_message_reply_markup(reply_markup=None)
        await q.message.reply_text("⏭ Пропущено. Ответ не отправлен.")


async def text_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        return

    sticker_step = context.user_data.pop("sticker_step", None)
    if sticker_step:
        await handle_sticker_input(update.message, context, sticker_step, update.message.text or "")
        return

    seo_kind = context.user_data.pop("seo_metric_kind", None)
    if seo_kind:
        article = (update.message.text or "").strip()
        if not article:
            context.user_data["seo_metric_kind"] = seo_kind
            await update.message.reply_text("❗ Отправьте артикул продавца или слово ВСЕ.")
            return
        seller_article = None if article.casefold() in {"все", "all"} else article
        await send_seo_metric(update.message, seo_kind, seller_article)
        return

    expense_input = context.user_data.get("expense_input")
    if expense_input:
        text = (update.message.text or "").strip()
        step = expense_input.get("step")
        if step == "name":
            if not text:
                await update.message.reply_text("❌ Введите название расхода.")
                return
            expense_input["name"] = text[:100]
            expense_input["step"] = "amount"
            await update.message.reply_text("💰 Введите сумму расхода в рублях.\nНапример: 15000")
            return
        if step == "amount":
            raw = text.replace(" ", "").replace(",", ".")
            try:
                amount = float(raw)
                if amount <= 0:
                    raise ValueError
            except ValueError:
                await update.message.reply_text("❌ Введите сумму числом. Например: 15000")
                return
            expense_input["amount"] = amount
            expense_input["step"] = "date"
            await update.message.reply_text(
                "📅 Введите дату расхода в формате ДД.ММ.ГГГГ.\n"
                "Например: 15.09.2026\nИли отправьте: сегодня")
            return
        if step == "date":
            if text.lower() in {"сегодня", "today"}:
                expense_date = datetime.now(MOSCOW).date()
            else:
                try:
                    expense_date = datetime.strptime(text, "%d.%m.%Y").date()
                except ValueError:
                    await update.message.reply_text("❌ Неверная дата. Введите, например: 15.09.2026")
                    return
            add_extra_expense(expense_date, expense_input["name"], expense_input["amount"])
            name = expense_input["name"]
            amount = expense_input["amount"]
            context.user_data.pop("expense_input", None)
            await update.message.reply_text(
                f"✅ Расход сохранён.\n{name}: {money_fmt(amount)}\n📅 {expense_date.strftime('%d.%m.%Y')}",
                reply_markup=extra_expenses_keyboard())
            return

    tax_input = context.user_data.get("tax_input")
    if tax_input:
        raw = (update.message.text or "").strip().replace(" ", "").replace(",", ".")
        try:
            amount = float(raw)
            if amount < 0:
                raise ValueError
        except ValueError:
            await update.message.reply_text("❌ Введите сумму числом. Например: 25000")
            return
        set_tax_payment(tax_input["year"], tax_input["type"], tax_input["no"], amount)
        year = tax_input["year"]
        context.user_data.pop("tax_input", None)
        await update.message.reply_text(f"✅ Сохранено: {money_fmt(amount)}",
                                        reply_markup=tax_menu_keyboard(year))
        return

    if context.user_data.pop("cost_import", None):
        await update.message.reply_text(await import_costs_text(update.message.text or ""),
                                        reply_markup=cost_menu_keyboard())
        return

    cost_step = context.user_data.get("cost_step")
    if cost_step == "nm_id":
        value = (update.message.text or "").strip()
        if not value.isdigit():
            await update.message.reply_text("❌ nmId должен состоять из цифр. Отправьте nmId ещё раз.")
            return
        context.user_data["cost_nm_id"] = value
        context.user_data["cost_step"] = "price"
        await update.message.reply_text(
            f"📦 nmId: {value}\n"
            "Теперь отправьте себестоимость за 1 шт. в рублях.\nНапример: 850")
        return

    if cost_step == "price" and context.user_data.get("missing_cost_mode"):
        word = (update.message.text or "").strip().casefold()
        if word in ("стоп", "stop", "dayan", "/stop"):
            end_cost_queue(context)
            await update.message.reply_text("⏹ Остановлено. Продолжить: /cost_ask",
                                            reply_markup=cost_menu_keyboard())
            return
        if word in ("-", "—", "пропустить", "skip", "keç"):
            nm = context.user_data.get("cost_nm_id")
            queue = context.user_data.get("missing_cost_queue") or []
            context.user_data["missing_cost_queue"] = [i for i in queue if i.get("nm") != nm]
            await ask_next_missing_cost(update.message, context)
            return

    if cost_step == "price":
        raw = (update.message.text or "").strip().replace(" ", "").replace(",", ".")
        try:
            price = float(raw)
            if price < 0:
                raise ValueError
        except ValueError:
            await update.message.reply_text("❌ Введите цену числом. Например: 850")
            return
        nm = context.user_data.pop("cost_nm_id", None)
        context.user_data.pop("cost_step", None)
        if not nm:
            await update.message.reply_text("❌ Начните заново: /cost")
            return
        set_product_cost(nm, price)
        missing_mode = bool(context.user_data.get("missing_cost_mode"))
        await update.message.reply_text(
            f"✅ Сохранено.\nnmId: {nm}\nСебестоимость: {price:,.2f} ₽".replace(",", " "))
        if missing_mode:
            try:
                queue = context.user_data.get("missing_cost_queue") or []
                context.user_data["missing_cost_queue"] = [i for i in queue if i.get("nm") != nm]
                await ask_next_missing_cost(update.message, context)
            except Exception as e:
                logging.exception("Next missing cost error")
                context.user_data.pop("missing_cost_mode", None)
                await update.message.reply_text(f"❌ WB Finance API:\n{e}")
        else:
            await update.message.reply_text("📦 Себестоимость", reply_markup=cost_menu_keyboard())
        return

    key = context.user_data.pop("editing_key", None)
    if not key:
        return
    text = (update.message.text or "").strip()
    if not text:
        await update.message.reply_text("Ответ не может быть пустым.")
        return
    update_draft(key, text)
    await update.message.reply_text(f"✅ Новый ответ сохранён:\n\n{text}", reply_markup=keyboard(key))


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        return
    await update.message.reply_text(
        "🟢 WB Seller Bot работает.\n\n"
        "✅ Отзывы 4–5★ — отвечаю автоматически.\n"
        "⚠️ Отзывы 1–3★ — сначала спрашиваю ваше разрешение.\n"
        "✅ Вопросы — отвечаю автоматически.\n\n"
        "/check — проверить отзывы и вопросы\n"
        "/reviews_today — отзывы за сегодня по звёздам\n"
        "/fbs — проверить новые FBS-заказы\n"
        "/fbs_stickers — получить FBS-стикеры\n"
        "/product_stickers — товарный стикер по баркоду\n"
        "/kiz — этикетки КИЗ «Честного знака» 58×40 (DataMatrix)\n"
        "/kiz_fix — КИЗ с хвостом 91: коды для ручного исправления\n"
        "/seo — SEO, позиции и воронка карточки\n"
        "/rival_list — список рейтингов конкурентов",
        reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("✂️ КИЗ: коды для исправления", callback_data="fix_kiz")]]),
    )


# ============================================================ фоновые задачи
async def poller(app):
    await asyncio.sleep(5)
    while True:
        try:
            await check_all(app)
        except Exception as exc:
            logging.exception("Polling error")
            await report_error(app.bot, exc, where="проверка отзывов и вопросов", gap=3 * 3600)
        try:
            await check_new_fbs(app)
        except Exception as exc:
            logging.exception("FBS polling error")
            await report_error(app.bot, exc, where="проверка заказов FBS", gap=3 * 3600)
        await asyncio.sleep(POLL_INTERVAL)


# Telegram-da "Menu" düyməsində görünən əmrlər siyahısı.
BOT_COMMANDS = [
    ("start", "Главное меню и список команд"),
    ("check", "Проверить отзывы и вопросы"),
    ("reviews_today", "Отзывы за сегодня по звёздам"),
    ("fbs", "Проверить новые FBS-заказы"),
    ("fbs_stickers", "Получить FBS-стикеры"),
    ("product_stickers", "Товарный стикер по баркоду"),
    ("kiz", "Этикетки КИЗ 58×40 для термопринтера"),
    ("stock_value", "Остатки FBS и FBW по себестоимости"),
    ("brak", "Брак/подмена в возврате: обращение в поддержку"),
    ("cost_batch", "Новая партия по другой цене: средняя себестоимость"),
    ("kiz_fix", "КИЗ: список; full [задание] — полный код с GS; curl <задание>"),
    ("finance", "Финансы за период"),
    ("finance_operations", "Операции WB за этот месяц"),
    ("profit", "Чистая прибыль по товарам: prev / q / дней / <артикул>"),
    ("top", "Топ товаров: больше всего продаж и прибыли (30 дн. / prev / месяц)"),
    ("queries", "Поисковые запросы: WB vs ваши товары (файл WB — отправить боту)"),
    ("stock", "Остатки и план отгрузки по размерам: <артикул> — один товар"),
    ("logistics", "Логистика: на пару, % цены, индекс локализации, куда отправлять"),
    ("returns", "Возвраты по размерам и «маломерит/большемерит» из отзывов"),
    ("prices", "Цены по юнит-экономике: поднять убыточные / снизить «Дорого» (кнопка ✅)"),
    ("ads", "Реклама: окупается ли кампания с учётом прибыли на пару (⏸ остановить)"),
    ("seo_card", "SEO: новое название и описание под запросы WB (<артикул>, ✅ применить)"),
    ("brief", "Утренний брифинг: главные действия на сегодня (каждый день в 9:45)"),
    ("cost", "Себестоимость товаров"),
    ("cost_ask", "Себестоимость по одному: артикул продавца → цена"),
    ("cost_template", "Артикулы продавца для себестоимости (yeni — без цены)"),
    ("cost_import", "Себестоимость списком: артикул продавца = цена"),
    ("cost_export", "Скачать себестоимость (CSV)"),
    ("expenses", "Доп. расходы вне WB"),
    ("tax", "Налоги и взносы"),
    ("usn", "УСН 6%: налог по кварталам и сроки"),
    ("usn_check", "Сверка дохода УСН: отчёты WB по неделям"),
    ("seo", "SEO, позиции и воронка карточки"),
    ("funnel", "Воронка по артикулам: сегодня vs вчера/неделя"),
    ("voice", "Голосовые отчёты: on / off / test"),
    ("buyouts", "Уведомления о выкупах: on / off, итог за сегодня"),
    ("risks", "Риски: штрафы, возвраты, отмены (on / off, дней)"),
    ("funnel_art", "История артикула: <артикул продавца>"),
    ("photos", "Каким товарам нужны новые фото; <артикул> — разбор ИИ"),
    ("slots", "Слоты приёмки FBW на 14 дней: [склад], по умолчанию Коледино"),
    ("slots_watch", "Следить за слотами: <склад> [макс. коэф.] | off"),
    ("photo_fix", "Бот улучшит фото: <артикул> [№] [фон …] [инфо …] или top"),
    ("card_boost", "Карточка как у лучшего конкурента: <артикул> [харак|фото] [nmId]"),
    ("positions", "Позиции в поиске WB: [артикул] [N] [слова] — скрипт для браузера"),
    ("app", "📊 Панель магазина: прибыль, товары, остатки"),
    ("dims", "Габариты и логистика: где переплачиваем за доставку [дней]"),
    ("dims_set", "Изменить габариты упаковки: <артикул> <Д> <Ш> <В> [вес кг]"),
    ("barcodes", "Размеры и баркоды карточки: <артикул>"),
    ("barcode_add", "Добавить баркод = GTIN (Честный знак) [+ габариты]"),
    ("meet", "Голосовая планёрка с ИИ-сотрудниками (ноутбук)"),
    ("mcp", "Коннектор магазина для Claude (claude.ai)"),
    ("dims_guard", "Штрафы за габариты и риск штрафа: как исправить"),
    ("supply_list", "Лист поставки на WB в Excel"),
    ("decisions", "Решения планёрок: что ещё не сделано"),
    ("week", "Отчёт за прошлую неделю против позапрошлой"),
    ("trends", "Резко растущие поисковые запросы WB"),
    ("rival_reviews", "Отзывы конкурентов: жалобы и идеи для карточки"),
    ("compensation", "Недостачи в поставках и удержания: что вернуть с WB"),
    ("minus", "Минус-фразы: реклама без заказов"),
    ("positions_auto", "Позиции одной кнопкой на wildberries.ru (Tampermonkey)"),
    ("positions_titles", "Место каждого товара по его собственному названию"),
    ("demand", "Спрос на товары"),
    ("rival_list", "Список рейтингов конкурентов"),
    ("rival_check", "Проверить конкурентов сейчас"),
    ("rival_add", "Добавить конкурентов: <nmId или ссылка WB> [имя] — можно несколько"),
    ("rival_remove", "Удалить конкурента: <nmId>"),
    ("rival_match", "Сравнить: <свой nmId> <nmId конкурента>"),
    ("setown", "Ответом на фото: <свой nmId>"),
    ("rival_test", "Диагностика карточки конкурента"),
    ("rival_script", "Скрипт поиска конкурентов (yeni — только без результатов)"),
    ("find_rivals", "Найти конкурентов: все товары или <nmId>"),
    ("rivals_of", "Найденные конкуренты товара: <nmId>"),
    ("rivals_track", "Добавить найденных конкурентов в слежение"),
    ("rivals_recheck", "Перепроверить последний wb_rivals.json (<nmId> — один товар)"),
    ("ai_test", "Проверить ключ ИИ (Anthropic)"),
    ("rival_probe", "Проверить доступ к поиску WB"),
    ("finance_test", "Проверить подключение WB Finance"),
    ("finance_sample", "Пример записи WB Finance"),
    ("demand_raw", "Диагностика ответа спроса WB"),
]


def storage_warning():
    """Предупреждение, если данные не на постоянном диске (Railway Volume)."""
    data_dir = os.path.abspath(storage.DATA_DIR)
    on_railway = any(os.getenv(k) for k in ("RAILWAY_ENVIRONMENT_NAME", "RAILWAY_ENVIRONMENT",
                                            "RAILWAY_PROJECT_ID", "RAILWAY_SERVICE_ID"))
    mount = os.getenv("RAILWAY_VOLUME_MOUNT_PATH", "").strip()
    if on_railway and not mount:
        reason = "к сервису на Railway не подключён Volume"
    elif mount and not (data_dir + os.sep).startswith(os.path.abspath(mount).rstrip(os.sep) + os.sep):
        reason = f"данные лежат в {data_dir}, а Volume подключён к {mount}"
    elif not on_railway and data_dir != "/data" and not os.getenv("BOT_DATA_DIR"):
        reason = f"папка /data недоступна, данные лежат в папке кода ({data_dir})"
    else:
        return None
    return ("⚠️ Внимание: " + reason + ".\n"
            "Себестоимость, налоги, расходы и конкуренты будут стёрты при следующем деплое.\n"
            "Railway → New Volume → подключить к боту, Mount path: /data.\n"
            "Резервная копия себестоимости: /cost_export")


_ERROR_NOTIFY_GAP = 600          # одна и та же ошибка — не чаще раза в 10 минут
_error_last_sent: dict[str, float] = {}


def _error_summary(update, err: BaseException) -> tuple[str, str]:
    """(ключ для антиспама, текст сообщения админу)."""
    import traceback
    where = ""
    if isinstance(update, Update):
        if update.callback_query:
            where = f"кнопка «{(update.callback_query.data or '')[:60]}»"
        elif update.effective_message and update.effective_message.text:
            where = f"сообщение «{update.effective_message.text[:60]}»"
        elif update.effective_message and update.effective_message.document:
            where = f"файл «{update.effective_message.document.file_name or ''}»"
    frames = traceback.extract_tb(err.__traceback__)
    place = f"{os.path.basename(frames[-1].filename)}:{frames[-1].lineno}" if frames else "?"
    key = f"{type(err).__name__}@{place}"
    text = (f"⚠️ Ошибка в боте: <b>{html.escape(type(err).__name__)}</b>\n"
            f"<code>{html.escape(str(err)[:500])}</code>\n"
            f"Где: <code>{html.escape(place)}</code>"
            + (f"\nПри обработке: {html.escape(where)}" if where else "")
            + "\nПодробности — в логах сервера.")
    return key, text


async def report_error(bot, err: BaseException, update: object = None, where: str = "",
                       gap: float = _ERROR_NOTIFY_GAP) -> None:
    """Коротко сообщить админу об ошибке (одинаковые — не чаще раза в gap секунд)."""
    import time
    if not ADMIN_ID:
        return
    key, text = _error_summary(update, err)
    if where:
        key, text = f"{where}|{key}", text.replace("\nПодробности", f"\nЗадача: {html.escape(where)}\nПодробности", 1)
    now = time.monotonic()
    if now - _error_last_sent.get(key, -gap) < gap:
        return
    _error_last_sent[key] = now
    try:
        await bot.send_message(ADMIN_ID, text, parse_mode="HTML")
    except Exception:
        logging.exception("Failed to notify admin about error")


async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Любая необработанная ошибка в командах/кнопках — в лог и коротко админу в Telegram."""
    from telegram.error import NetworkError
    err = context.error
    if err is None:
        return
    logging.error("Unhandled error while processing update", exc_info=err)
    # Сетевые сбои Telegram (TimedOut и т.п.) бывают постоянно и проходят сами — не беспокоим.
    if isinstance(err, NetworkError):
        return
    await report_error(context.bot, err, update)


async def post_init(app):
    try:
        await app.bot.set_my_commands(
            [BotCommand(name, desc) for name, desc in BOT_COMMANDS],
            scope=BotCommandScopeChat(ADMIN_ID),
        )
    except Exception:
        logging.exception("Failed to set bot command menu")
    asyncio.create_task(poller(app))
    asyncio.create_task(reviews_report_loop(app))
    asyncio.create_task(kiz_watch_loop(app))
    warning = storage_warning()
    if warning:
        try:
            await app.bot.send_message(ADMIN_ID, warning)
        except Exception:
            logging.exception("Failed to send storage warning")
    try:
        from webapp import start as start_webapp
        await start_webapp(app)
    except Exception:
        logging.exception("Webapp failed to start")
    try:
        from competitors import start_daily
        start_daily(app)
    except Exception:
        logging.exception("Competitor daily loop failed to start")
    try:
        from sales_notify import start as start_sales
        start_sales(app)
    except Exception:
        logging.exception("Sales notifications failed to start")
    try:
        from funnel_daily import start_daily as start_funnel
        start_funnel(app)
    except Exception:
        logging.exception("Funnel daily loop failed to start")
    try:
        from product_demand import start_daily as start_demand
        start_demand(app)
    except Exception:
        logging.exception("Product demand daily loop failed to start")
    try:
        from risks import start as start_risks
        start_risks(app)
    except Exception:
        logging.exception("Risk monitoring failed to start")
    try:
        from fbw_slots import start as start_slots
        start_slots(app)
    except Exception:
        logging.exception("FBW slots watch failed to start")
    try:
        from brief import start as start_brief
        start_brief(app)
    except Exception:
        logging.exception("Brief daily loop failed to start")
    try:
        from stock_plan import start as start_stock
        start_stock(app)
    except Exception:
        logging.exception("Stock plan daily loop failed to start")
    try:
        from usn import start as start_usn
        start_usn(app)
    except Exception:
        logging.exception("USN reminders failed to start")
    try:
        from profit import start as start_profit
        start_profit(app)
    except Exception:
        logging.exception("Monthly top report failed to start")
    try:
        from dims_guard import start as start_dims_guard
        start_dims_guard(app)
    except Exception:
        logging.exception("Dims guard loop failed to start")
    try:
        from weekly import start as start_weekly
        start_weekly(app)
    except Exception:
        logging.exception("Weekly report loop failed to start")
    try:
        from trends import start as start_trends
        start_trends(app)
    except Exception:
        logging.exception("Trend alerts loop failed to start")
    try:
        from minus import start as start_minus
        start_minus(app)
    except Exception:
        logging.exception("Minus phrases loop failed to start")
    await app.bot.send_message(ADMIN_ID, "🟢 WB Seller Bot запущен.")


def main():
    if not BOT_TOKEN or not WB_TOKEN or not ADMIN_ID:
        raise SystemExit("Заполните TELEGRAM_BOT_TOKEN, WB_API_TOKEN и TELEGRAM_ADMIN_ID в .env")
    init_db()           # storage: миграция старой базы + таблицы
    init_cost_db()      # maliyyə cədvəlləri

    # concurrent_updates: долгие запросы к WB (лимит 1/мин) не останавливают остальные команды
    app = Application.builder().token(BOT_TOKEN).post_init(post_init).concurrent_updates(True).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("check", check_cmd))
    app.add_handler(CommandHandler("reviews_today", reviews_today_cmd))
    app.add_handler(CommandHandler("fbs", fbs_cmd))
    app.add_handler(CommandHandler("fbs_stickers", fbs_stickers_cmd))
    app.add_handler(CommandHandler("product_stickers", product_stickers_cmd))
    app.add_handler(CommandHandler("kiz_fix", kiz_fix_cmd))
    app.add_handler(CommandHandler("finance_test", finance_test_cmd))
    app.add_handler(CommandHandler("finance", finance_cmd))
    app.add_handler(CommandHandler("seo", seo_cmd))
    app.add_handler(CommandHandler("cost", cost_cmd))
    app.add_handler(CommandHandler("cost_import", cost_import_cmd))
    app.add_handler(CommandHandler("cost_template", cost_template_cmd))
    app.add_handler(CommandHandler("cost_ask", cost_ask_cmd))
    app.add_handler(CommandHandler("cost_export", cost_export_cmd))
    app.add_handler(MessageHandler(filters.Document.FileExtension("csv"), cost_csv_upload))
    app.add_handler(CommandHandler("tax", tax_cmd))
    app.add_handler(CommandHandler("expenses", expenses_cmd))
    app.add_handler(CommandHandler("finance_sample", finance_sample_cmd))
    app.add_handler(CommandHandler("finance_operations", finance_operations_cmd))

    # Rəqib izləmə əmrləri (competitors.py). Import burada — env artıq yüklənib.
    from competitors import register as register_rivals
    register_rivals(app)
    from rival_finder import register as register_rival_finder
    register_rival_finder(app)

    # Hər выкуп/возврат üçün bildiriş (sales_notify.py): /buyouts
    from sales_notify import register as register_sales
    register_sales(app)

    # Səsli hesabatlar (voice.py): /voice on|off|test
    voice.register(app)

    # Этикетки КИЗ «Честного знака» 58×40 (kiz_labels.py): /kiz
    from kiz_labels import register as register_kiz
    register_kiz(app)

    # Новая партия по другой цене — средняя себестоимость (cost_batch.py): /cost_batch, /cost_history
    from cost_batch import register as register_cost_batch
    register_cost_batch(app)

    # Брак и подмена в возврате — текст обращения в поддержку + фото (brak_claims.py): /brak
    from brak_claims import register as register_brak
    register_brak(app)

    # Artikullar üzrə gündəlik voronka (funnel_daily.py): /funnel, /funnel_art
    from funnel_daily import register as register_funnel
    register_funnel(app)

    # Утренний брифинг (brief.py): /brief
    from brief import register as register_brief
    register_brief(app)

    # SEO карточки по запросам WB (seo_card.py): /seo_card
    from seo_card import register as register_seo_card
    register_seo_card(app)

    # Реклама (ads.py): /ads, /ads_test
    from ads import register as register_ads
    register_ads(app)

    # Цены по юнит-экономике (pricing.py): /prices
    from pricing import register as register_pricing
    register_pricing(app)

    # Возвраты по размерам (returns_size.py): /returns
    from returns_size import register as register_returns
    register_returns(app)

    # Логистика и локализация (logistics.py): /logistics
    from logistics import register as register_logistics
    register_logistics(app)

    # Остатки и план отгрузки (stock_plan.py): /stock
    from stock_plan import register as register_stock
    register_stock(app)

    # Поисковые запросы WB vs ваши товары (search_queries.py): /queries + файл xlsx/zip
    from search_queries import register as register_queries
    register_queries(app)

    # Чистая прибыль по товарам (profit.py): /profit
    from profit import register as register_profit
    register_profit(app)

    # Фото карточек: что улучшить (photo_audit.py): /photos
    from photo_audit import register as register_photos
    register_photos(app)
    from photo_edit import register as register_photo_edit
    register_photo_edit(app)
    # Слоты приёмки FBW (fbw_slots.py): /slots, /slots_watch
    from fbw_slots import register as register_slots
    register_slots(app)
    # Карточка как у лучшего конкурента (card_boost.py): /card_boost
    from card_boost import register as register_card_boost
    register_card_boost(app)
    # Позиции в поиске WB (positions.py): /positions
    from positions import register as register_positions
    register_positions(app)
    # Панель магазина — Telegram Mini App (webapp.py): /app
    from webapp import register as register_webapp
    register_webapp(app)
    # Габариты упаковки и логистика (dims.py): /dims
    from dims import register as register_dims
    register_dims(app)
    # Баркоды = GTIN из Честного знака (barcodes.py): /barcodes, /barcode_add
    from barcodes import register as register_barcodes
    register_barcodes(app)
    # Голосовая планёрка с ИИ-сотрудниками (meeting.py): /meet
    from meeting import register as register_meeting
    register_meeting(app)
    # Коннектор магазина для Claude — MCP (mcp_server.py): /mcp
    from mcp_server import register as register_mcp
    register_mcp(app)
    # Защита от штрафов за габариты (dims_guard.py): /dims_guard
    from dims_guard import register as register_dims_guard
    register_dims_guard(app)
    # Лист поставки в Excel (supply_list.py): /supply_list
    from supply_list import register as register_supply_list
    register_supply_list(app)
    # Память планёрки (decisions.py): /decisions
    from decisions import register as register_decisions
    register_decisions(app)
    # Недельный отчёт (weekly.py): /week
    from weekly import register as register_weekly
    register_weekly(app)
    # Тренд-алерты по поисковым запросам (trends.py): /trends
    from trends import register as register_trends
    register_trends(app)
    # Отзывы конкурентов, компенсации, минус-фразы
    from rival_reviews import register as register_rival_reviews
    register_rival_reviews(app)
    from compensation import register as register_compensation
    register_compensation(app)
    from minus import register as register_minus
    register_minus(app)

    # Məhsul tələb hesabatı (product_demand.py): /demand
    from product_demand import register as register_demand
    register_demand(app)

    # Риски: штрафы, возвраты, отмены (risks.py): /risks
    from risks import register as register_risks
    register_risks(app)

    # УСН 6%: авансы по кварталам и напоминания о сроках (usn.py): /usn
    from usn import register as register_usn
    register_usn(app)

    app.add_handler(CallbackQueryHandler(callback))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, text_handler))
    app.add_error_handler(error_handler)
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
