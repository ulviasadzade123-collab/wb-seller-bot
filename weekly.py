"""Недельный отчёт: прошлая неделя против позапрошлой.

Каждый понедельник в 11:15 (ЕКБ) и по команде /week: прибыль, выручка, продано штук, заказы,
лучшие и худшие товары, штрафы и расходы на рекламу за неделю, плюс что заметно изменилось.
Один запрос отчёта WB за 14 дней (лимит отчёта — 1 запрос в минуту), делится по датам на две недели.
Выключить автоотчёт: WEEKLY=off.
"""
from __future__ import annotations

import asyncio
import logging
import os
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from telegram import Update
from telegram.ext import Application, CommandHandler, ContextTypes

import funnel_daily
import profit
import usn

log = logging.getLogger(__name__)

EKB = ZoneInfo("Asia/Yekaterinburg")
MSK = ZoneInfo("Europe/Moscow")
HOUR, MINUTE = 11, 15
_busy = False


def weeks(today: date) -> tuple[date, date, date, date]:
    """(начало, конец) прошлой полной недели пн–вс и позапрошлой."""
    end = today - timedelta(days=today.weekday() + 1)        # прошлое воскресенье
    start = end - timedelta(days=6)
    return start, end, start - timedelta(days=7), start - timedelta(days=1)


def _day(row: dict) -> str:
    return str(row.get("saleDt") or row.get("rrDt") or row.get("createDate") or "")[:10]


def split(rows: list[dict], start: date) -> tuple[list[dict], list[dict]]:
    cur, prev = [], []
    for row in rows:
        (cur if _day(row) >= start.isoformat() else prev).append(row)
    return cur, prev


def totals(res: list[dict]) -> dict:
    known = [r for r in res if r["profit"] is not None]
    return {"profit": sum(r["profit"] for r in known), "revenue": sum(r["retail"] for r in res),
            "units": sum(r["units"] for r in res), "no_cost": sum(1 for r in res if r["profit"] is None and r["units"])}


def by_product(res: list[dict]) -> dict[str, dict]:
    return {r["nm"]: r for r in res}


def _pct(cur: float, prev: float) -> str:
    if not prev:
        return ""
    ch = (cur - prev) / abs(prev) * 100
    return f" ({'+' if ch >= 0 else '−'}{abs(ch):.0f}%)"


def _rub(v: float) -> str:
    return usn._rub(v).replace("-", "−")


def movers(cur: list[dict], prev: list[dict], articles: dict[str, str], n: int = 3) -> tuple[list[str], list[str]]:
    """Товары с самым большим ростом и падением прибыли неделя к неделе."""
    a, b = by_product(cur), by_product(prev)
    diffs = []
    for nm in set(a) | set(b):
        pc = (a.get(nm) or {}).get("profit")
        pp = (b.get(nm) or {}).get("profit")
        if pc is None and pp is None:
            continue
        diffs.append(((pc or 0) - (pp or 0), nm, pc or 0, pp or 0))
    diffs.sort()
    name = lambda nm: articles.get(nm) or (a.get(nm) or b.get(nm) or {}).get("article") or nm   # noqa: E731
    up = [f"• {name(nm)}: {_rub(pp)} → {_rub(pc)}" for d, nm, pc, pp in reversed(diffs[-n:]) if d > 0]
    down = [f"• {name(nm)}: {_rub(pp)} → {_rub(pc)}" for d, nm, pc, pp in diffs[:n] if d < 0]
    return up, down


def build(start: date, end: date, cur: list[dict], prev: list[dict], extra: dict) -> str:
    t, p = totals(cur), totals(prev)
    lines = [f"🗓 Неделя {start:%d.%m}–{end:%d.%m}", "",
             f"💰 Прибыль: {_rub(t['profit'])}{_pct(t['profit'], p['profit'])} · неделей раньше {_rub(p['profit'])}",
             f"Выручка: {_rub(t['revenue'])}{_pct(t['revenue'], p['revenue'])} · продано {t['units']:.0f} шт."
             f"{_pct(t['units'], p['units'])}"]
    if "orders" in extra:
        o, po = extra["orders"]
        lines.append(f"🛒 Заказов: {o}{_pct(o, po)} (неделей раньше {po})")
    if t["no_cost"]:
        lines.append(f"⚠️ У {t['no_cost']} товаров нет себестоимости — прибыль без них (/cost)")
    known = sorted([r for r in cur if r["profit"] is not None and r["units"]], key=lambda r: -r["profit"])
    if known:
        lines += ["", "🏆 Лучшие:"] + [f"• {r['article']}: {_rub(r['profit'])} ({r['units']:.0f} шт.)"
                                      for r in known[:5]]
        worst = [r for r in known[::-1][:3] if r["profit"] < 0]
        if worst:
            lines += ["", "🔻 В минусе:"] + [f"• {r['article']}: {_rub(r['profit'])}" for r in worst]
    up, down = movers(cur, prev, extra.get("articles") or {})
    if up:
        lines += ["", "📈 Выросли:"] + up
    if down:
        lines += ["", "📉 Упали:"] + down
    tail = []
    if "penalties" in extra:
        amount, count = extra["penalties"]
        tail.append(f"⚖️ Штрафы за 7 дней: {_rub(amount)} ({count} шт.)" + (" — /dims_guard" if amount else ""))
    if "ads_spend" in extra:
        tail.append(f"📣 Реклама за неделю: {_rub(extra['ads_spend'])}")
    if tail:
        lines += [""] + tail
    lines += ["", "Подробно: /profit, /top, /stock"]
    return "\n".join(lines)


# ---------------------------------------------------------------- сбор
async def _orders(start: date, end: date, pstart: date) -> tuple[int, int]:
    import wb_stats
    rows = await wb_stats.get("orders", datetime.combine(pstart, datetime.min.time(), MSK), flag=0)
    latest: dict[str, dict] = {}
    for row in rows:
        key = str(row.get("srid") or row.get("gNumber") or id(row))
        if key not in latest or str(row.get("lastChangeDate")) >= str(latest[key].get("lastChangeDate")):
            latest[key] = row
    cur = prev = 0
    for row in latest.values():
        if row.get("isCancel"):
            continue
        day = str(row.get("date") or "")[:10]
        if start.isoformat() <= day <= end.isoformat():
            cur += 1
        elif pstart.isoformat() <= day < start.isoformat():
            prev += 1
    return cur, prev


async def _ads_spend(start: date, end: date) -> float:
    import ads
    camps = await ads.campaigns()
    if not camps:
        return 0.0
    rows = await ads.stats([c["id"] for c in camps][:50], start, end)
    return sum(usn._num(r.get("sum")) for r in rows)


def _penalties() -> tuple[float, int]:
    import risks
    p = risks.penalties_overview()
    return p["week_total"], p["week_count"]


async def collect(today: date) -> str:
    from finance import WBFinanceClient
    import photo_audit
    start, end, pstart, pend = weeks(today)
    rows = await WBFinanceClient().get_sales_report(pstart, end) or []
    costs = profit.product_costs()
    cur_rows, prev_rows = split(rows, start)
    cur = profit.compute(*profit.aggregate(cur_rows), costs)
    prev = profit.compute(*profit.aggregate(prev_rows), costs)
    extra: dict = {}
    try:
        extra["articles"] = {str(c.get("nmID")): c.get("vendorCode") or ""
                             for c in await photo_audit._wb.get_all_cards()}
    except Exception:
        log.exception("Weekly: cards failed")
        extra["articles"] = {}
    for r in cur + prev:
        r["article"] = extra["articles"].get(r["nm"]) or r["nm"]
    for name, coro, timeout in (("orders", _orders(start, end, pstart), 180),
                                ("ads_spend", _ads_spend(start, end), 240),
                                ("penalties", asyncio.to_thread(_penalties), 30)):
        try:
            extra[name] = await asyncio.wait_for(coro, timeout)
        except Exception as exc:
            log.warning("Weekly %s failed: %r", name, exc)
    return build(start, end, cur, prev, extra)


async def send(bot, chat_id: int) -> None:
    global _busy
    _busy = True
    try:
        text = await collect(datetime.now(MSK).date())
        for part in profit._chunks(text):
            await bot.send_message(chat_id, part)
    finally:
        _busy = False


async def cmd_week(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not funnel_daily._is_admin(update):
        return
    if _busy:
        await update.message.reply_text("⏳ Уже считаю неделю, дождитесь")
        return
    chat_id = update.effective_chat.id
    await update.message.reply_text("⏳ Считаю прошлую неделю (отчёт WB, заказы, реклама — до 3–5 минут)…")

    async def job():
        try:
            await send(context.bot, chat_id)
        except Exception as exc:
            log.exception("Weekly report failed")
            await context.bot.send_message(chat_id, f"❌ Неделя: {str(exc)[:300]}")

    context.application.create_task(job())


async def weekly_loop(app: Application) -> None:
    while True:
        now = datetime.now(EKB)
        target = now.replace(hour=HOUR, minute=MINUTE, second=0, microsecond=0) \
            + timedelta(days=(7 - now.weekday()) % 7)
        if target <= now:
            target += timedelta(days=7)
        await asyncio.sleep((target - now).total_seconds())
        try:
            await send(app.bot, funnel_daily._admin_id())
        except Exception as exc:
            log.exception("Weekly report failed")
            try:
                await app.bot.send_message(funnel_daily._admin_id(), f"❌ Недельный отчёт: {str(exc)[:300]}")
            except Exception:
                pass
        await asyncio.sleep(60)


def start(app: Application) -> None:
    if os.getenv("WEEKLY", "on").strip().lower() not in ("off", "0", "false", "no"):
        app.create_task(weekly_loop(app))


def register(app: Application) -> None:
    app.add_handler(CommandHandler("week", cmd_week))
