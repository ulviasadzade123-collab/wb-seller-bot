"""
Свои товары: отчёт по спросу и продажам (WB sales-funnel).

Логика (за выбранный период):
- Самые продаваемые: топ-3 по выкупу (buyoutCount).
- Заканчивается: остаток от 1 до 9 и есть хотя бы 1 выкуп.
- Закончились: остаток 0 и есть выкуп.
Заказы (orderCount) показываются для информации: покупатель может отказаться.

Команды и кнопки:
  /demand      — отчёт за 7 дней с кнопками периодов
  /demand_raw  — диагностика структуры ответа WB (для админа)
Ежедневный отчёт: в DEMAND_CHECK_HOUR (по умолчанию 9) по Asia/Yekaterinburg.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import httpx
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import CallbackQueryHandler, CommandHandler, ContextTypes

import voice

logger = logging.getLogger(__name__)

SEO_ANALYTICS_URL = "https://seller-analytics-api.wildberries.ru/api/analytics/v3/sales-funnel/products"
TZ = ZoneInfo("Asia/Yekaterinburg")
DEFAULT_DAYS = 7
PERIODS = [(1, "1 день"), (7, "Неделя"), (30, "Месяц"), (90, "3 месяца")]
LOW_STOCK_LIMIT = 10   # остаток меньше этого значения = «заканчивается» (10 не входит)
TOP_N = 3
MAX_MSG = 4000


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)) or default)
    except ValueError:
        return default


def _admin_id() -> int:
    return _env_int("TELEGRAM_ADMIN_ID", 0)


def _is_admin(update: Update) -> bool:
    return bool(update.effective_user) and update.effective_user.id == _admin_id()


# ---------------------------------------------------------------- запрос к WB
async def fetch_raw(days: int = DEFAULT_DAYS) -> tuple[str, str, dict]:
    token = os.getenv("WB_SEO_API_TOKEN", "").strip()
    if not token:
        raise RuntimeError("WB_SEO_API_TOKEN не задан в Railway")

    today = datetime.now(TZ).date()
    begin = today - timedelta(days=max(1, days) - 1)
    payload = {
        "selectedPeriod": {"start": begin.isoformat(), "end": today.isoformat()},
        "nmIds": [], "brandNames": [], "subjectIds": [], "tagIds": [],
        "skipDeletedNm": True, "limit": 1000, "offset": 0,
    }
    headers = {"Authorization": token, "Content-Type": "application/json", "Accept": "application/json"}
    async with httpx.AsyncClient(timeout=60) as client:
        r = await client.post(SEO_ANALYTICS_URL, json=payload, headers=headers)
    if r.status_code != 200:
        raise RuntimeError(f"WB аналитика HTTP {r.status_code}: {r.text[:300]}")
    return begin.isoformat(), today.isoformat(), r.json()


def _to_int(value) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _stock_of(prod: dict) -> int:
    """Остаток: stocks.wb + stocks.mp."""
    stocks = prod.get("stocks")
    if isinstance(stocks, dict):
        return _to_int(stocks.get("wb")) + _to_int(stocks.get("mp"))
    return _to_int(prod.get("totalQuantity"))


def parse_products(js: dict) -> list[dict]:
    """Структура WB v3: карточка = {"product": {...}, "statistic": {"selected": {...}}}."""
    data = (js or {}).get("data") or {}
    cards = data.get("products") or data.get("cards") or []
    rows = []
    for card in cards:
        prod = card.get("product") or card
        stat = card.get("statistic") or card.get("statistics") or {}
        selected = stat.get("selected") or stat.get("selectedPeriod") or {}
        rows.append({
            "nmID": prod.get("nmId") or prod.get("nmID"),
            "vendorCode": prod.get("vendorCode") or prod.get("supplierArticle") or "—",
            "name": prod.get("title") or prod.get("imtName") or "Товар",
            "orders": _to_int(selected.get("orderCount")),
            "buyouts": _to_int(selected.get("buyoutCount")),
            "buyout_pct": (selected.get("conversions") or {}).get("buyoutPercent"),
            "stock": _stock_of(prod),
        })
    return rows


# ---------------------------------------------------------------- классификация и текст
def classify(rows: list[dict]) -> dict:
    sold = [r for r in rows if r["buyouts"] > 0]
    top = sorted(sold, key=lambda r: r["buyouts"], reverse=True)[:TOP_N]
    low = sorted([r for r in sold if 0 < r["stock"] < LOW_STOCK_LIMIT], key=lambda r: r["stock"])
    out = [r for r in sold if r["stock"] == 0]
    return {"top": top, "low": low, "out": out}


def _label(r: dict) -> str:
    return f"{r['vendorCode']} ({r['nmID']})"


def _pct(r: dict) -> str:
    p = r.get("buyout_pct")
    return f"{p}%" if p is not None else "—"


def _period_name(days: int) -> str:
    for d, name in PERIODS:
        if d == days:
            return name.lower()
    return f"{days} дн."


def build_report(begin: str, end: str, rows: list[dict], days: int) -> str:
    c = classify(rows)
    lines = [f"📦 Отчёт по товарам — {_period_name(days)} ({begin} — {end})", ""]

    lines.append("🏆 Самые продаваемые (выкуп):")
    if c["top"]:
        for i, r in enumerate(c["top"], 1):
            lines.append(f"{i}. {_label(r)} — выкуп {r['buyouts']}, заказов {r['orders']}, "
                         f"выкуп {_pct(r)}, остаток {r['stock']}")
    else:
        lines.append("— за этот период выкупов нет")
    lines.append("")

    lines.append(f"⚠️ Заканчивается (остаток < {LOW_STOCK_LIMIT}, есть продажи):")
    if c["low"]:
        for r in c["low"]:
            lines.append(f"• {_label(r)} — остаток {r['stock']}, выкуп {r['buyouts']}")
    else:
        lines.append("— нет")
    lines.append("")

    lines.append("🚫 Закончились (остаток 0, были продажи):")
    if c["out"]:
        for r in c["out"]:
            lines.append(f"• {_label(r)} — выкуп {r['buyouts']}, заказов {r['orders']}")
    else:
        lines.append("— нет")

    text = "\n".join(lines)
    return text[:MAX_MSG]


def period_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[
        InlineKeyboardButton(name, callback_data=f"demand:{days}") for days, name in PERIODS
    ]])


async def _build(days: int) -> tuple[str, InlineKeyboardMarkup]:
    begin, end, js = await fetch_raw(days)
    rows = parse_products(js)
    return build_report(begin, end, rows, days), period_keyboard()


async def send_report(bot, chat_id: int, days: int = DEFAULT_DAYS) -> None:
    text, kb = await _build(days)
    await bot.send_message(chat_id, text, reply_markup=kb)
    voice.schedule(bot, chat_id, text)


# ---------------------------------------------------------------- команды и кнопки
async def cmd_demand(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not _is_admin(update):
        return
    try:
        text, kb = await _build(DEFAULT_DAYS)
        await update.message.reply_text(text, reply_markup=kb)
        voice.schedule(context.bot, _admin_id(), text)
    except Exception as e:
        logger.exception("demand report failed")
        await update.message.reply_text(f"❌ Не удалось получить отчёт: {e}")


async def cb_demand(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    if not q or not q.from_user or q.from_user.id != _admin_id():
        if q:
            await q.answer()
        return
    await q.answer()
    try:
        days = int(q.data.split(":", 1)[1])
    except (ValueError, IndexError):
        return
    try:
        text, kb = await _build(days)
        await q.edit_message_text(text, reply_markup=kb)
    except Exception as e:
        logger.exception("demand period switch failed")
        await q.message.reply_text(f"❌ Не удалось получить отчёт: {e}")


async def cmd_demand_raw(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Диагностика: структура ответа WB."""
    if not _is_admin(update):
        return
    try:
        begin, end, js = await fetch_raw(DEFAULT_DAYS)
        data = (js or {}).get("data") or {}
        cards = data.get("products") or data.get("cards") or []
        lines = [f"Период: {begin} — {end}", f"Ключи ответа: {list(js.keys()) if isinstance(js, dict) else []}",
                 f"Ключи data: {list(data.keys())}", f"Карточек: {len(cards)}"]
        if cards:
            first = cards[0]
            prod = first.get("product") or {}
            stat = first.get("statistic") or {}
            selected = stat.get("selected") or {}
            lines.append(f"Ключи product: {list(prod.keys())}")
            lines.append(f"Ключи statistic: {list(stat.keys())}")
            lines.append(f"selected: {json.dumps(selected, ensure_ascii=False)[:1200]}")
            lines.append(f"product.stocks: {json.dumps(prod.get('stocks'), ensure_ascii=False)[:200]}")
        text = "\n".join(lines)
        for i in range(0, len(text), 3900):
            await update.message.reply_text(text[i:i + 3900])
    except Exception as e:
        logger.exception("demand_raw failed")
        await update.message.reply_text(f"❌ Ошибка: {e}")


async def daily_loop(app) -> None:
    hour = _env_int("DEMAND_CHECK_HOUR", 9)
    while True:
        now = datetime.now(TZ)
        target = now.replace(hour=hour, minute=0, second=0, microsecond=0)
        if target <= now:
            target += timedelta(days=1)
        await asyncio.sleep((target - now).total_seconds())
        try:
            await send_report(app.bot, _admin_id(), DEFAULT_DAYS)
        except Exception:
            logger.exception("daily demand report failed")
        await asyncio.sleep(60)


def start_daily(app) -> None:
    app.create_task(daily_loop(app))


def register(app) -> None:
    app.add_handler(CommandHandler("demand", cmd_demand))
    app.add_handler(CommandHandler("demand_raw", cmd_demand_raw))
    app.add_handler(CallbackQueryHandler(cb_demand, pattern=r"^demand:\d+$"))
