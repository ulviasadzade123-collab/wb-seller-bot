"""
Цены: какую цену поставить, чтобы товар зарабатывал — по реальной юнит-экономике из отчёта WB.

/prices [дней]  — по умолчанию 30 дней отчёта WB о реализации (как /profit) + текущие цены WB +
                  «Индекс цен» (data/price_index_links.json):
  • 🔴 убыточные / с маржой ниже PRICE_MIN_MARGIN — цена, при которой маржа станет нормальной;
  • 🟠 «Дорого» в «Индексе цен», но маржа большая — можно снизить до цены конкурента и продавать больше;
  • под каждым советом кнопка «✅ Поставить N ₽» — цена меняется на WB только после нажатия.

Модель на 1 пару (из отчёта за период): при цене продавца P
  к перечислению ≈ k·P, реализация ≈ r·P (k, r — фактические доли: комиссия, СПП, эквайринг),
  прибыль(P) = k·P − логистика/хранение на пару − себестоимость − УСН·r·P.
Новая цена ставится в «price» с той же скидкой продавца.
"""
from __future__ import annotations

import json
import logging
import math
import os
import secrets
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import httpx
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import Application, CallbackQueryHandler, CommandHandler, ContextTypes

import competitors as comp
import funnel_daily
import profit
import usn
from finance import WBFinanceClient

log = logging.getLogger(__name__)

MSK = ZoneInfo("Europe/Moscow")
BASE = "https://discounts-prices-api.wildberries.ru/api/v2"
TOKEN_VARS = ("WB_PRICES_API_TOKEN", "WB_API_TOKEN_ALL", "WB_API_TOKEN", "WB_CONTENT_API_TOKEN",
              "WB_SEO_API_TOKEN", "WB_FBS_API_TOKEN")
MIN_MARGIN = float(os.getenv("PRICE_MIN_MARGIN", "15") or 15) / 100   # от реализации
MAX_STEP = 0.30          # не поднимать/снижать больше чем на 30% за раз
MIN_UNITS = 3
SHOW = 12
_pending: dict[str, dict] = {}
_busy = False


# ---------------------------------------------------------------- WB цены
async def _request(method: str, path: str, **kwargs) -> dict:
    errors = []
    async with httpx.AsyncClient(timeout=60) as client:
        for name in TOKEN_VARS:
            token = os.getenv(name, "").strip()
            if not token:
                continue
            r = await client.request(method, BASE + path, headers={"Authorization": token}, **kwargs)
            if r.status_code in (401, 403):
                errors.append(f"{name}: HTTP {r.status_code}")
                continue
            if r.status_code not in (200, 208):
                raise RuntimeError(f"WB цены HTTP {r.status_code}: {r.text[:300]}")
            return r.json() if r.content else {}
    raise RuntimeError("нет токена с доступом «Цены и скидки» (" + ", ".join(errors) + ")")


async def current_prices() -> dict[str, dict]:
    """{nmId: {price, discount, final}} — final: цена продавца со скидкой."""
    out, offset = {}, 0
    while True:
        js = await _request("GET", "/list/goods/filter", params={"limit": 1000, "offset": offset})
        goods = (js.get("data") or {}).get("listGoods") or []
        for g in goods:
            sizes = g.get("sizes") or [{}]
            price = usn._num(sizes[0].get("price"))
            final = usn._num(sizes[0].get("discountedPrice")) or price
            out[str(g.get("nmID"))] = {"price": price, "discount": int(usn._num(g.get("discount"))),
                                       "final": final, "article": g.get("vendorCode") or ""}
        if len(goods) < 1000:
            return out
        offset += 1000


async def set_price(nm: str, price: int, discount: int) -> None:
    js = await _request("POST", "/upload/task", json={"data": [{"nmID": int(nm), "price": int(price),
                                                                 "discount": int(discount)}]})
    if js.get("error"):
        raise RuntimeError(js.get("errorText") or "WB не принял цену")


def price_index() -> dict[str, dict]:
    try:
        data = json.loads(comp.PRICE_INDEX_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {}
    return {str(i["nm_id"]): i for i in data.get("items") or [] if i.get("nm_id")}


# ---------------------------------------------------------------- модель
def _round(p: float) -> int:
    return int(math.ceil(p / 10) * 10)


def advise(res: list[dict], prices: dict[str, dict], index: dict[str, dict]) -> list[dict]:
    tax = usn.rate()
    out = []
    for r in res:
        cur = prices.get(r["nm"])
        if not cur or not cur["final"] or r["units"] < MIN_UNITS or r["cost"] is None:
            continue
        p0, n = cur["final"], r["units"]
        k, rr = r["for_pay"] / n / p0, r["retail"] / n / p0
        fixed = r["wb_costs"] / n + r.get("cost_now", r["cost"])   # новая цена — от себестоимости текущей партии

        def unit_profit(p: float) -> float:
            return k * p - fixed - tax * rr * p

        margin = unit_profit(p0) / (rr * p0) if rr > 0 else 0
        denom = k - tax * rr - MIN_MARGIN * rr
        target = fixed / denom if denom > 0 else None
        idx = index.get(r["nm"]) or {}
        rival = usn._num(idx.get("rival_price"))
        item = {"nm": r["nm"], "article": r.get("article") or cur["article"], "price": cur["price"],
                "discount": cur["discount"], "final": p0, "margin": margin, "unit_profit": unit_profit(p0),
                "units": n, "index": idx.get("index") or "", "rival": rival}
        item["target"] = target
        if margin < MIN_MARGIN and not target:
            out.append(dict(item, kind="hopeless", new=0, new_profit=0, new_margin=0))
        elif margin < MIN_MARGIN and target:
            new = _round(min(target, p0 * (1 + MAX_STEP)))
            if new > p0:
                out.append(dict(item, kind="raise", new=new, new_profit=unit_profit(new),
                                new_margin=unit_profit(new) / (rr * new)))
        elif item["index"] == "Дорого" and rival and rival < p0 and margin > MIN_MARGIN + 0.10:
            new = _round(max(rival, target or 0, p0 * (1 - MAX_STEP)))
            if new < p0:
                out.append(dict(item, kind="lower", new=new, new_profit=unit_profit(new),
                                new_margin=unit_profit(new) / (rr * new)))
    return sorted(out, key=lambda a: (a["kind"] != "raise", a["unit_profit"]))


def _rub(v: float) -> str:
    return usn._rub(v).replace("-", "−")


def advice_text(a: dict) -> str:
    if a["kind"] == "hopeless":
        return (f"⚫ {a['article']} ({a['nm']}): {_rub(a['unit_profit'])}/пара при {_rub(a['final'])} — "
                "комиссия, СПП и логистика съедают выручку при любой цене. Нужно снижать себестоимость/"
                "логистику или выводить товар.")
    head = "🔴" if a["kind"] == "raise" else "🟠"
    text = (f"{head} {a['article']} ({a['nm']}) — {a['units']:g} шт. за период\n"
            f"Сейчас {_rub(a['final'])}: {_rub(a['unit_profit'])}/пара, маржа {a['margin']:.0%}\n"
            f"Предлагаю {_rub(a['new'])}: {_rub(a['new_profit'])}/пара, маржа {a['new_margin']:.0%}")
    if a["kind"] == "raise" and a.get("target") and a["new"] < _round(a["target"]):
        text += f"\nДо маржи {MIN_MARGIN:.0%} нужно {_rub(_round(a['target']))} — поднимаем по шагам (≤30% за раз)"
    if a["index"]:
        text += f"\nИндекс цен: {a['index']}" + (f", цена конкурента {_rub(a['rival'])}" if a["rival"] else "")
    if a["kind"] == "raise" and a["rival"] and a["new"] > a["rival"]:
        text += "\n⚠️ Будет дороже конкурента — продажи могут упасть; лучше снижать себестоимость/логистику"
    return text


# ---------------------------------------------------------------- Telegram
async def cmd_prices(update: Update, context: ContextTypes.DEFAULT_TYPE):
    global _busy
    if not funnel_daily._is_admin(update):
        return
    if _busy:
        await update.message.reply_text("⏳ Уже считаю цены, дождитесь результата")
        return
    days = next((min(int(a), 90) for a in (context.args or []) if a.isdigit()), 30)
    chat_id = update.effective_chat.id
    await update.message.reply_text(f"⏳ Считаю юнит-экономику за {days} дн. и цены WB (до 5 минут)…")

    async def job():
        global _busy
        _busy = True
        try:
            end = datetime.now(MSK).date()
            rows = await WBFinanceClient().get_sales_report(end - timedelta(days=days - 1), end)
            items, shared = profit.aggregate(rows or [])
            res = profit.compute(items, shared, profit.product_costs())
            prices = await current_prices()
            for r in res:
                r["article"] = (prices.get(r["nm"]) or {}).get("article") or r["nm"]
            advice = advise(res, prices, price_index())
            raise_n = sum(1 for a in advice if a["kind"] == "raise")
            lower_n = sum(1 for a in advice if a["kind"] == "lower")
            await context.bot.send_message(
                chat_id, f"💰 Цены по юнит-экономике за {days} дн. (цель — маржа от {MIN_MARGIN:.0%})\n\n"
                f"🔴 Поднять цену: {raise_n}\n🟠 Можно снизить до цены конкурента: {lower_n}\n"
                f"⚫ Убыточны при любой цене: {len(advice) - raise_n - lower_n}\n"
                + ("" if advice else "\n✅ Советов нет — цены в порядке")
                + "\n\nЦена меняется на WB только после кнопки «✅».")
            for a in advice[:SHOW]:
                if a["kind"] == "hopeless":
                    await context.bot.send_message(chat_id, advice_text(a))
                    continue
                token = secrets.token_hex(4)
                _pending[token] = a
                await context.bot.send_message(chat_id, advice_text(a), reply_markup=InlineKeyboardMarkup([[
                    InlineKeyboardButton(f"✅ Поставить {a['new']} ₽", callback_data=f"price:ok:{token}"),
                    InlineKeyboardButton("❌", callback_data=f"price:no:{token}")]]))
        except Exception as exc:
            log.exception("Prices advice failed")
            await context.bot.send_message(chat_id, f"❌ Цены: {str(exc)[:300]}")
        finally:
            _busy = False

    context.application.create_task(job())


async def on_button(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not query.from_user or query.from_user.id != funnel_daily._admin_id():
        await query.answer()
        return
    _, action, token = query.data.split(":", 2)
    a = _pending.pop(token, None)
    await query.answer()
    await query.edit_message_reply_markup(None)
    if not a:
        await query.message.reply_text("Совет устарел — запустите /prices заново")
        return
    if action == "no":
        await query.message.reply_text(f"❌ {a['article']}: цена не менялась")
        return
    # цена продавца со скидкой = price × (1 − discount%) → ставим price с той же скидкой
    new_price = int(round(a["new"] / (1 - a["discount"] / 100))) if a["discount"] < 100 else a["new"]
    try:
        await set_price(a["nm"], new_price, a["discount"])
    except Exception as exc:
        log.exception("Set price failed")
        await query.message.reply_text(f"❌ {a['article']}: WB не принял цену — {str(exc)[:300]}")
        return
    await query.message.reply_text(f"✅ {a['article']}: цена {new_price} ₽, скидка {a['discount']}% → "
                                   f"{_rub(a['new'])} для покупателя до СПП. На WB обновится за несколько минут.")


def register(app: Application) -> None:
    app.add_handler(CommandHandler("prices", cmd_prices))
    app.add_handler(CallbackQueryHandler(on_button, pattern=r"^price:"))
