"""
Новая партия по другой закупочной цене — средняя себестоимость без пересчёта прошлых месяцев.

/cost_batch <артикул> <штук> <цена> — остаток товара берётся из WB (FBS + склады WB + в пути и возвраты),
    средняя = (остаток × старая цена + партия × новая цена) / (остаток + партия) → «✅ Применить».
    Прибыль считает каждую продажу по цене партии на её дату (profit.cost_at): прошлые месяцы не меняются.
/cost_history <артикул> — смены цены по партиям.
/cost по-прежнему правит текущую цену (исправление ошибки) — она относится к последней партии.
"""
from __future__ import annotations

import logging
import sqlite3
from datetime import date, datetime, timezone

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import Application, CallbackQueryHandler, CommandHandler, ContextTypes

import funnel_daily
import photo_audit
import profit
import stock_plan
import storage

log = logging.getLogger(__name__)
FIRST = "0000-01-01"   # цена до первой партии из /cost_batch


def _db():
    c = sqlite3.connect(storage.DB)
    c.execute("""CREATE TABLE IF NOT EXISTS cost_history(
        nm_id TEXT NOT NULL, valid_from TEXT NOT NULL, cost REAL NOT NULL, note TEXT,
        PRIMARY KEY(nm_id, valid_from))""")
    return c


def average(stock: int, old: float | None, qty: int, new: float) -> float:
    if old is None or stock <= 0:
        return round(new, 2)
    return round((stock * old + qty * new) / (stock + qty), 2)


def apply(nm: str, old: float | None, avg: float, note: str, day: str | None = None) -> None:
    """Запись партии: первая партия сохраняет прежнюю цену как цену «до», текущая цена = средняя."""
    day = day or date.today().isoformat()
    with _db() as c:
        if old is not None and not c.execute("SELECT 1 FROM cost_history WHERE nm_id=?", (nm,)).fetchone():
            c.execute("INSERT INTO cost_history VALUES(?,?,?,?)", (nm, FIRST, old, "цена до партий"))
        c.execute("INSERT OR REPLACE INTO cost_history VALUES(?,?,?,?)", (nm, day, avg, note))
        c.execute("""INSERT INTO product_costs(nm_id,cost,updated_at) VALUES(?,?,?)
                     ON CONFLICT(nm_id) DO UPDATE SET cost=excluded.cost, updated_at=excluded.updated_at""",
                  (nm, avg, datetime.now(timezone.utc).isoformat()))


async def _card(key: str) -> dict | None:
    key = key.strip().lower()
    for card in await photo_audit._wb.get_all_cards():
        if key in (str(card.get("vendorCode") or "").lower(), str(card.get("nmID"))):
            return card
    return None


async def _stock(nm: str) -> int:
    stocks = await stock_plan.load_stocks()
    try:
        stocks += await stock_plan.fbs_stocks()
    except Exception:
        log.exception("FBS stocks for cost batch failed")
    return sum(stock_plan._int(s.get("quantity")) + stock_plan._int(s.get("inWayToClient"))
               + stock_plan._int(s.get("inWayFromClient")) for s in stocks if str(s.get("nmId")) == nm)


def _num(text: str) -> float | None:
    try:
        return float(text.replace(",", ".").replace("₽", ""))
    except ValueError:
        return None


async def cmd_cost_batch(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not funnel_daily._is_admin(update):
        return
    args = context.args or []
    qty, price = (_num(args[1]), _num(args[2])) if len(args) >= 3 else (None, None)
    if not qty or not price or qty <= 0 or price <= 0:
        await update.message.reply_text("Использование: /cost_batch <артикул> <штук> <цена>\n"
                                        "Например: /cost_batch 1001 300 420")
        return
    progress = await update.message.reply_text("⏳ Беру остаток товара в WB (до 1–2 минут)…")
    try:
        card = await _card(args[0])
        if not card:
            await progress.edit_text(f"❌ Товар «{args[0]}» не найден в карточках WB")
            return
        nm = str(card["nmID"])
        stock = await _stock(nm)
    except Exception as exc:
        log.exception("Cost batch failed")
        await progress.edit_text(f"❌ {str(exc)[:300]}")
        return
    old = profit.product_costs().get(nm)
    avg = average(stock, old, int(qty), price)
    context.user_data["cost_batch"] = {"nm": nm, "old": old, "avg": avg,
                                       "note": f"партия {int(qty)} × {price:g} ₽, остаток {stock}"}
    art = card.get("vendorCode") or nm
    lines = [f"📦 {art}: новая партия {int(qty)} шт × {price:g} ₽"]
    if old is None:
        lines.append(f"Себестоимости ещё не было — станет {avg:g} ₽")
    else:
        lines += [f"Остаток сейчас (FBS + склады WB + в пути): {stock} шт × {old:g} ₽",
                  f"Средняя себестоимость: ({stock} × {old:g} + {int(qty)} × {price:g}) / {stock + int(qty)} "
                  f"= <b>{avg:g} ₽</b>",
                  "Продажи до сегодня остаются по старой цене, с сегодняшнего дня — по средней."]
    await progress.edit_text("\n".join(lines), parse_mode="HTML", reply_markup=InlineKeyboardMarkup(
        [[InlineKeyboardButton("✅ Применить", callback_data="costb:ok"),
          InlineKeyboardButton("✖️ Отмена", callback_data="costb:no")]]))


async def on_button(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    if not funnel_daily._is_admin(update):
        return
    pending = context.user_data.pop("cost_batch", None)
    if query.data != "costb:ok" or not pending:
        await query.edit_message_reply_markup(None)
        await query.message.reply_text("Отменено." if pending else "Устарело — повторите /cost_batch")
        return
    apply(pending["nm"], pending["old"], pending["avg"], pending["note"])
    await query.edit_message_reply_markup(None)
    await query.message.reply_text(f"✅ Себестоимость с сегодняшнего дня: {pending['avg']:g} ₽. "
                                   "История: /cost_history " + pending["nm"])


async def cmd_cost_history(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not funnel_daily._is_admin(update):
        return
    if not context.args:
        await update.message.reply_text("Использование: /cost_history <артикул>")
        return
    card = await _card(context.args[0])
    nm = str(card["nmID"]) if card else context.args[0]
    with _db() as c:
        rows = c.execute("SELECT valid_from, cost, note FROM cost_history WHERE nm_id=? ORDER BY valid_from",
                         (nm,)).fetchall()
    current = profit.product_costs().get(nm)
    if not rows:
        await update.message.reply_text(f"Партий нет. Текущая себестоимость: "
                                        f"{'—' if current is None else f'{current:g} ₽'}. Новая партия: /cost_batch")
        return
    lines = [f"📒 {(card or {}).get('vendorCode') or nm}: себестоимость по партиям"]
    for i, (since, cost, note) in enumerate(rows):
        shown = current if i == len(rows) - 1 and current is not None else cost
        lines.append(f"• {'до первой партии' if since == FIRST else 'с ' + since}: {shown:g} ₽"
                     + (f" ({note})" if note and since != FIRST else ""))
    await update.message.reply_text("\n".join(lines))


def register(app: Application) -> None:
    _db().close()
    app.add_handler(CommandHandler("cost_batch", cmd_cost_batch))
    app.add_handler(CommandHandler("cost_history", cmd_cost_history))
    app.add_handler(CallbackQueryHandler(on_button, pattern=r"^costb:"))
