"""
Утренний брифинг: бот сам смотрит все данные и присылает главные действия на сегодня.

Каждый день в BRIEF_HOUR:BRIEF_MINUTE (9:45, Екатеринбург; BRIEF=off — выключить) и по команде /brief:
  • вчерашние заказы и выручка, сравнение со средним за 7 дней;
  • что закончится раньше поставки (/stock);
  • прибыль за 14 дней, убыточные товары (/profit) и советы по ценам (/prices);
  • по понедельникам — логистика и возвраты за неделю (/logistics, /returns).
Claude сводит это в 5–7 конкретных действий с командами. Без ключа ИИ — те же факты списком.
Сам бот ничего не меняет: цены, карточки и реклама — только кнопками в соответствующих командах.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from telegram import Update
from telegram.ext import Application, CommandHandler, ContextTypes

import funnel_daily
import logistics
import pricing
import product_match
import profit
import returns_size
import stock_plan
import usn
import wb_stats
from finance import WBFinanceClient

log = logging.getLogger(__name__)

TZ = ZoneInfo("Asia/Yekaterinburg")
MSK = ZoneInfo("Europe/Moscow")
HOUR = int(os.getenv("BRIEF_HOUR", "9") or 9)
MINUTE = int(os.getenv("BRIEF_MINUTE", "45") or 45)
_busy = False

PROMPT = """Ты управляющий магазином на Wildberries (обувь, ~90 товаров). Ниже факты на сегодня в JSON.
Составь утренний брифинг для владельца на русском, коротко и конкретно:
1) одна строка — как прошёл вчерашний день (заказы, выручка, к среднему);
2) 5–7 главных действий на сегодня по убыванию денег: что сделать, по какому товару, сколько, почему,
   и какой командой бота (/stock, /prices, /profit <артикул>, /logistics, /returns, /seo_card <артикул>, /ads).
Не выдумывай чисел, которых нет в фактах. Без вступлений и общих советов. Telegram, без markdown-таблиц.

Факты:
{facts}"""


async def collect(now: datetime) -> dict:
    facts: dict = {"date": now.strftime("%d.%m.%Y")}
    stocks, orders = await stock_plan.load(now)
    latest: dict[str, dict] = {}
    for row in orders:
        key = str(row.get("srid") or id(row))
        if key not in latest or str(row.get("lastChangeDate")) >= str(latest[key].get("lastChangeDate")):
            latest[key] = row
    yday = (now - timedelta(days=1)).date()
    by_day: dict = {}
    for row in latest.values():
        when = wb_stats.parse_time(row.get("date"))
        if not when or row.get("isCancel"):
            continue
        d = by_day.setdefault(when.date(), [0, 0.0])
        d[0] += 1
        d[1] += usn._num(row.get("priceWithDisc"))
    week = [by_day.get(yday - timedelta(days=i), [0, 0.0]) for i in range(1, 8)]
    facts["yesterday"] = {"orders": by_day.get(yday, [0, 0])[0], "revenue": round(by_day.get(yday, [0, 0])[1]),
                          "avg7_orders": round(sum(w[0] for w in week) / 7, 1),
                          "avg7_revenue": round(sum(w[1] for w in week) / 7)}
    plan = stock_plan.build_plan(stocks, orders, now)
    facts["stock_urgent"] = [{"article": r["article"], "size": r["size"], "days_left": round(r["days"], 1),
                              "send": r["need"], "out_of_stock": r["stock"] == 0}
                             for r in plan if r["rate"] > 0 and r["days"] <= stock_plan.LEAD_DAYS][:25]
    facts["stock_dead"] = [{"article": r["article"], "size": r["size"], "stock": r["stock"]}
                           for r in plan if r["rate"] == 0 and r["stock"] >= 5][:15]

    try:
        end = now.date()
        rows = await WBFinanceClient().get_sales_report(end - timedelta(days=13), end)
        items, shared = profit.aggregate(rows or [])
        res = profit.compute(items, shared, profit.product_costs())
        articles = {r["nm"]: r["article"] for r in plan}
        for r in res:
            r["article"] = articles.get(r["nm"]) or r["nm"]
        known = [r for r in res if r["profit"] is not None]
        facts["profit_14d"] = round(sum(r["profit"] for r in known))
        facts["loss_products"] = [{"article": r["article"], "profit": round(r["profit"]), "units": r["units"]}
                                  for r in sorted(known, key=lambda r: r["profit"]) if r["profit"] < 0][:10]
        facts["no_cost"] = [r["article"] for r in res if r["profit"] is None and r["units"]][:10]
        try:
            advice = pricing.advise(res, await pricing.current_prices(), pricing.price_index())
            facts["price_advice"] = [{"article": a["article"], "kind": a["kind"], "now": a["final"],
                                      "suggest": a["new"], "margin_now": round(a["margin"] * 100)}
                                     for a in advice[:10]]
        except Exception as exc:
            facts["price_advice_error"] = str(exc)[:120]
        if now.weekday() == 0:
            loc = logistics.localization(orders, stocks)
            facts["localization_index_fbw"] = round(loc["index"]) if loc["index"] is not None else None
            facts["fbs_share"] = round(loc["fbs_share"] * 100)
            facts["delivery_cost_per_unit"] = {k: round(v["per"]) for k, v in
                                               logistics.delivery_methods(rows or []).items() if v["count"]}
            heavy = [i for i in logistics.finance_part(rows or []) if i["pct"] >= logistics.WARN_PCT and i["sold"] > 0]
            facts["heavy_logistics"] = [{"article": articles.get(i["nm"], i["nm"]), "pct": round(i["pct"])}
                                        for i in sorted(heavy, key=lambda i: -i["pct"])[:8]]
    except Exception as exc:
        log.exception("Brief finance part failed")
        facts["finance_error"] = str(exc)[:120]

    if now.weekday() == 0:
        try:
            sales = await wb_stats.get("sales", now - timedelta(days=60), flag=0)
            bad = [i for i in returns_size.analyze(sales, []) if i["sold"] >= returns_size.MIN_SALES
                   and i["rate"] >= returns_size.HIGH_RETURN]
            facts["high_returns"] = [{"article": i["article"], "rate": round(i["rate"] * 100),
                                      "sizes": [s for s, _ in i["bad_sizes"][:3]]}
                                     for i in sorted(bad, key=lambda i: -i["returned"])[:8]]
        except Exception as exc:
            facts["returns_error"] = str(exc)[:120]
    return facts


def plain_text(f: dict) -> str:
    y = f["yesterday"]
    lines = [f"☀️ Брифинг {f['date']}",
             f"Вчера: {y['orders']} заказов на {usn._rub(y['revenue'])} (в среднем {y['avg7_orders']} / "
             f"{usn._rub(y['avg7_revenue'])})"]
    if f.get("stock_urgent"):
        lines.append("🚨 Закончится: " + ", ".join(f"{s['article']} {s['size']} (отправить {s['send']})"
                                                  for s in f["stock_urgent"][:8]) + " → /stock")
    if f.get("loss_products"):
        lines.append("🔴 Убыточные: " + ", ".join(p["article"] for p in f["loss_products"][:6]) + " → /prices")
    if f.get("price_advice"):
        lines.append(f"💰 Советов по ценам: {len(f['price_advice'])} → /prices")
    if f.get("high_returns"):
        lines.append("↩️ Много возвратов: " + ", ".join(h["article"] for h in f["high_returns"][:6]) + " → /returns")
    return "\n".join(lines)


async def make_brief(now: datetime) -> str:
    facts = await collect(now)
    if not product_match.enabled():
        return plain_text(facts)
    try:
        response = await product_match._create(
            [{"role": "user", "content": PROMPT.format(facts=json.dumps(facts, ensure_ascii=False, default=str))}],
            {"effort": "medium"}, 4000)
        text = next((b.text for b in response.content if b.type == "text"), "").strip()
        return f"☀️ Брифинг {facts['date']}\n\n{text}" if text else plain_text(facts)
    except Exception:
        log.exception("Brief AI failed")
        return plain_text(facts)


async def cmd_brief(update: Update, context: ContextTypes.DEFAULT_TYPE):
    global _busy
    if not funnel_daily._is_admin(update):
        return
    if _busy:
        await update.message.reply_text("⏳ Брифинг уже готовится")
        return
    chat_id = update.effective_chat.id
    await update.message.reply_text("⏳ Собираю данные для брифинга (до 5 минут)…")

    async def job():
        global _busy
        _busy = True
        try:
            for part in profit._chunks(await make_brief(datetime.now(MSK))):
                await context.bot.send_message(chat_id, part)
        except Exception as exc:
            log.exception("Brief failed")
            await context.bot.send_message(chat_id, f"❌ Брифинг: {str(exc)[:300]}")
        finally:
            _busy = False

    context.application.create_task(job())


async def daily_loop(app: Application) -> None:
    while True:
        now = datetime.now(TZ)
        target = now.replace(hour=HOUR, minute=MINUTE, second=0, microsecond=0)
        if target <= now:
            target += timedelta(days=1)
        await asyncio.sleep((target - now).total_seconds())
        try:
            for part in profit._chunks(await make_brief(datetime.now(MSK))):
                await app.bot.send_message(funnel_daily._admin_id(), part)
        except Exception:
            log.exception("Daily brief failed")
        await asyncio.sleep(60)


def start(app: Application) -> None:
    if os.getenv("BRIEF", "on").strip().lower() not in ("off", "0", "false", "no"):
        app.create_task(daily_loop(app))


def register(app: Application) -> None:
    app.add_handler(CommandHandler("brief", cmd_brief))
