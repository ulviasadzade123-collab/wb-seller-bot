"""
Реклама WB: окупается ли каждая кампания с учётом реальной прибыли на пару.

/ads [дней]  — по умолчанию 14 дней (WB API «Продвижение»):
  • по кампании: расход, показы, клики, заказы, выручка, ДРР (расход / выручка);
  • прибыль от рекламы = заказы × прибыль на пару (из отчёта WB, как /profit, без рекламы) − расход;
  • 🔴 реклама в минус — кнопка «⏸ Остановить»; 🟢 окупается с запасом — можно добавить бюджет.
/ads_test   — диагностика ответа WB API.
Кампания останавливается только после кнопки.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import secrets
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import httpx
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import Application, CallbackQueryHandler, CommandHandler, ContextTypes

import funnel_daily
import photo_audit
import profit
import usn
from finance import WBFinanceClient

log = logging.getLogger(__name__)

MSK = ZoneInfo("Europe/Moscow")
BASE = "https://advert-api.wildberries.ru"
TOKEN_VARS = ("WB_ADV_API_TOKEN", "WB_API_TOKEN_ALL", "WB_API_TOKEN", "WB_SEO_API_TOKEN", "WB_CONTENT_API_TOKEN")
ACTIVE = (9, 11)          # 9 — идёт, 11 — на паузе
STATS_BATCH = 50
_pending: dict[str, dict] = {}
_busy = False


async def _request(method: str, path: str, **kwargs):
    errors = []
    async with httpx.AsyncClient(timeout=90) as client:
        for name in TOKEN_VARS:
            token = os.getenv(name, "").strip()
            if not token:
                continue
            for attempt in range(3):
                r = await client.request(method, BASE + path, headers={"Authorization": token}, **kwargs)
                if r.status_code != 429:
                    break
                await asyncio.sleep(20 * (attempt + 1))
            if r.status_code in (401, 403):
                errors.append(f"{name}: HTTP {r.status_code}")
                continue
            if r.status_code == 204:
                return None
            if r.status_code != 200:
                raise RuntimeError(f"WB реклама HTTP {r.status_code}: {r.text[:300]}")
            return r.json() if r.content else None
    raise RuntimeError("нет токена с доступом «Продвижение» (" + ", ".join(errors) + ")")


async def campaigns() -> list[dict]:
    """[{id, status, type}] — идущие и на паузе."""
    js = await _request("GET", "/adv/v1/promotion/count") or {}
    out = []
    for group in js.get("adverts") or []:
        if group.get("status") not in ACTIVE:
            continue
        for a in group.get("advert_list") or []:
            out.append({"id": a.get("advertId"), "status": group.get("status"), "type": group.get("type")})
    return out


async def stats(ids: list[int], start, end) -> list[dict]:
    """Статистика по кампаниям; v3 (GET), при ошибке — v2 (POST)."""
    out = []
    for i in range(0, len(ids), STATS_BATCH):
        part = ids[i:i + STATS_BATCH]
        try:
            js = await _request("GET", "/adv/v3/fullstats", params={
                "ids": ",".join(map(str, part)), "beginDate": start.isoformat(), "endDate": end.isoformat()})
        except RuntimeError as exc:
            if "нет токена" in str(exc):
                raise
            js = await _request("POST", "/adv/v2/fullstats", json=[
                {"id": a, "interval": {"begin": start.isoformat(), "end": end.isoformat()}} for a in part])
        out.extend(js or [])
        if i + STATS_BATCH < len(ids):
            await asyncio.sleep(20)
    return out


def _nm_totals(campaign: dict) -> dict[str, dict]:
    """Заказы/выручка по nmId внутри кампании (days → apps → nm (или nms))."""
    totals: dict[str, dict] = {}
    for day in campaign.get("days") or []:
        for app in day.get("apps") or []:
            for nm in app.get("nm") or app.get("nms") or []:
                t = totals.setdefault(str(nm.get("nmId")), {"orders": 0.0, "sum": 0.0, "revenue": 0.0})
                t["orders"] += usn._num(nm.get("orders"))
                t["sum"] += usn._num(nm.get("sum"))
                t["revenue"] += usn._num(nm.get("sum_price") or nm.get("sumPrice"))
    return totals


def evaluate(stat_rows: list[dict], unit_profit: dict[str, float], articles: dict[str, str]) -> list[dict]:
    out = []
    for c in stat_rows:
        spend = usn._num(c.get("sum"))
        if not spend:
            continue
        nms = _nm_totals(c)
        orders = usn._num(c.get("orders"))
        revenue = usn._num(c.get("sum_price") or c.get("sumPrice"))
        gain, known = 0.0, True
        for nm, t in nms.items():
            if nm not in unit_profit:
                known = False
                continue
            gain += t["orders"] * unit_profit[nm]
        result = gain - spend
        out.append({"id": c.get("advertId"), "spend": spend, "views": usn._num(c.get("views")),
                    "clicks": usn._num(c.get("clicks")), "orders": orders, "revenue": revenue,
                    "drr": spend / revenue * 100 if revenue else None, "gain": gain, "result": result,
                    "known": known and bool(nms),
                    "articles": ", ".join(articles.get(nm, nm) for nm in list(nms)[:4])})
    return sorted(out, key=lambda x: x["result"])


def _rub(v: float) -> str:
    return usn._rub(v).replace("-", "−")


def campaign_text(c: dict) -> str:
    mark = "❔" if not c["known"] else "🔴" if c["result"] < 0 else "🟢" if c["result"] > c["spend"] else "🟡"
    text = (f"{mark} Кампания {c['id']} — {c['articles'] or 'товары'}\n"
            f"Расход {_rub(c['spend'])} · клики {c['clicks']:.0f} · заказы {c['orders']:.0f}"
            + (f" · ДРР {c['drr']:.0f}%" if c["drr"] is not None else ""))
    if c["known"]:
        text += f"\nПрибыль с заказов {_rub(c['gain'])} − реклама = {_rub(c['result'])}"
    else:
        text += "\nНет себестоимости/продаж части товаров в отчёте — итог не посчитан"
    return text


async def cmd_ads(update: Update, context: ContextTypes.DEFAULT_TYPE):
    global _busy
    if not funnel_daily._is_admin(update):
        return
    if _busy:
        await update.message.reply_text("⏳ Уже считаю рекламу, дождитесь результата")
        return
    days = next((min(int(a), 30) for a in (context.args or []) if a.isdigit()), 14)
    chat_id = update.effective_chat.id
    await update.message.reply_text(f"⏳ Считаю рекламу за {days} дн. и прибыль на пару (до 5 минут)…")

    async def job():
        global _busy
        _busy = True
        try:
            end = datetime.now(MSK).date() - timedelta(days=1)
            start = end - timedelta(days=days - 1)
            camps = await campaigns()
            if not camps:
                await context.bot.send_message(chat_id, "Активных рекламных кампаний нет")
                return
            stat_rows = await stats([c["id"] for c in camps], start, end)
            rows = await WBFinanceClient().get_sales_report(end - timedelta(days=29), end)
            items, shared = profit.aggregate(rows or [])
            res = profit.compute(items, shared, profit.product_costs())
            unit = {r["nm"]: r["profit"] / r["units"] for r in res if r["profit"] is not None and r["units"] > 0}
            try:
                articles = {str(c.get("nmID")): c.get("vendorCode") or "" for c in await photo_audit._wb.get_all_cards()}
            except Exception:
                articles = {}
            result = evaluate(stat_rows, unit, articles)
            spend = sum(c["spend"] for c in result)
            total = sum(c["result"] for c in result if c["known"])
            await context.bot.send_message(
                chat_id, f"📣 Реклама {start:%d.%m}–{end:%d.%m}: расход {_rub(spend)}, "
                f"итог после рекламы {_rub(total)}\n🔴 — реклама съедает прибыль, 🟢 — окупается с запасом")
            for c in result:
                markup = None
                if c["known"] and c["result"] < 0:
                    token = secrets.token_hex(4)
                    _pending[token] = c
                    markup = InlineKeyboardMarkup([[InlineKeyboardButton(
                        "⏸ Остановить", callback_data=f"ads:pause:{token}")]])
                await context.bot.send_message(chat_id, campaign_text(c), reply_markup=markup)
        except Exception as exc:
            log.exception("Ads report failed")
            await context.bot.send_message(chat_id, f"❌ Реклама: {str(exc)[:300]}")
        finally:
            _busy = False

    context.application.create_task(job())


async def cmd_ads_test(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not funnel_daily._is_admin(update):
        return
    try:
        camps = await campaigns()
        text = f"✅ Кампаний (идут/пауза): {len(camps)}\n" + json.dumps(camps[:5], ensure_ascii=False)
        if camps:
            end = datetime.now(MSK).date() - timedelta(days=1)
            st = await stats([camps[0]["id"]], end - timedelta(days=6), end)
            text += "\n\n" + json.dumps(st[:1], ensure_ascii=False)[:2500]
    except Exception as exc:
        text = f"❌ {exc}"
    await update.message.reply_text(text[:4000])


async def on_button(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not query.from_user or query.from_user.id != funnel_daily._admin_id():
        await query.answer()
        return
    _, _, token = query.data.split(":", 2)
    c = _pending.pop(token, None)
    await query.answer()
    await query.edit_message_reply_markup(None)
    if not c:
        await query.message.reply_text("Устарело — запустите /ads заново")
        return
    try:
        await _request("GET", "/adv/v0/pause", params={"id": c["id"]})
    except Exception as exc:
        await query.message.reply_text(f"❌ Кампания {c['id']}: WB не остановил — {str(exc)[:300]}")
        return
    await query.message.reply_text(f"⏸ Кампания {c['id']} на паузе. Запустить снова можно в кабинете WB.")


def register(app: Application) -> None:
    app.add_handler(CommandHandler("ads", cmd_ads))
    app.add_handler(CommandHandler("ads_test", cmd_ads_test))
    app.add_handler(CallbackQueryHandler(on_button, pattern=r"^ads:"))
