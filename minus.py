"""Минус-фразы: поисковые кластеры, на которые реклама тратит деньги без заказов.

/minus [дней] (по умолчанию 14) — статистика поисковых кластеров по всем кампаниям (идущим и на паузе):
кластеры, где потрачено ≥ MINUS_MIN_SPEND ₽ (по умолчанию 150) и нет ни одного заказа, — кандидаты в минус.
Кластеры с корзинами показываются отдельно («осторожно») и в минус не предлагаются.
Кнопка «➖ В минус» по товару в кампании — бот добавляет фразы к уже существующим минус-фразам
(WB заменяет список целиком, поэтому старые сохраняются). Ничего не меняется без нажатия кнопки.
По вторникам в 11:05 (ЕКБ) — автоматически, если впустую ушло ≥ MINUS_ALERT ₽ (300). MINUS=off — выключить.
"""
from __future__ import annotations

import asyncio
import logging
import os
import secrets
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import Application, CallbackQueryHandler, CommandHandler, ContextTypes

import ads
import funnel_daily
import usn

log = logging.getLogger(__name__)

EKB = ZoneInfo("Asia/Yekaterinburg")
MSK = ZoneInfo("Europe/Moscow")
MIN_SPEND = float(os.getenv("MINUS_MIN_SPEND", "150") or 150)
ALERT = float(os.getenv("MINUS_ALERT", "300") or 300)
STATS_BATCH = 100
SHOW = 12
TTL = 3 * 24 * 3600
_pending: dict[str, dict] = {}
_busy = False


def _rub(v: float) -> str:
    return f"{v:,.0f} ₽".replace(",", " ")


# ---------------------------------------------------------------- WB
async def pairs() -> list[dict]:
    """[{advert, nm, name}] — товары в кампаниях (идут и на паузе)."""
    camps = await ads.campaigns()
    ids = [c["id"] for c in camps if c.get("id")]
    out = []
    for i in range(0, len(ids), 50):
        js = await ads._request("GET", "/api/advert/v2/adverts", params={"ids": ",".join(map(str, ids[i:i + 50]))})
        for a in (js or {}).get("adverts") or []:
            name = ((a.get("settings") or {}).get("name") or "")
            for s in a.get("nm_settings") or []:
                if s.get("nm_id"):
                    out.append({"advert": int(a["id"]), "nm": int(s["nm_id"]), "name": name})
    return out


async def cluster_stats(items: list[dict], start, end) -> list[dict]:
    out = []
    for i in range(0, len(items), STATS_BATCH):
        part = items[i:i + STATS_BATCH]
        js = await ads._request("POST", "/adv/v0/normquery/stats", json={
            "from": start.isoformat(), "to": end.isoformat(),
            "items": [{"advert_id": p["advert"], "nm_id": p["nm"]} for p in part]})
        for row in (js or {}).get("stats") or []:
            for st in row.get("stats") or []:
                out.append({"advert": int(row.get("advert_id") or 0), "nm": int(row.get("nm_id") or 0),
                            "query": str(st.get("norm_query") or ""), "spend": usn._num(st.get("spend")),
                            "clicks": usn._num(st.get("clicks")), "views": usn._num(st.get("views")),
                            "atbs": usn._num(st.get("atbs")), "orders": usn._num(st.get("orders"))})
        if i + STATS_BATCH < len(items):
            await asyncio.sleep(7)
    return out


async def current_minus(advert: int, nm: int) -> list[str]:
    js = await ads._request("POST", "/adv/v0/normquery/get-minus",
                            json={"items": [{"advert_id": advert, "nm_id": nm}]})
    for it in (js or {}).get("items") or []:
        if int(it.get("advert_id") or 0) == advert and int(it.get("nm_id") or 0) == nm:
            return [str(q) for q in it.get("norm_queries") or []]
    return []


async def add_minus(advert: int, nm: int, phrases: list[str]) -> int:
    """Добавить фразы к существующим; вернуть, сколько новых."""
    old = await current_minus(advert, nm)
    have = {q.lower() for q in old}
    new = [q for q in phrases if q.lower() not in have]
    if not new:
        return 0
    merged = old + new
    if len(merged) > 1000:
        raise RuntimeError("у WB лимит 1000 минус-фраз на товар в кампании")
    await ads._request("POST", "/adv/v0/normquery/set-minus",
                       json={"advert_id": advert, "nm_id": nm, "norm_queries": merged})
    return len(new)


# ---------------------------------------------------------------- анализ
def analyze(stats: list[dict], min_spend: float = MIN_SPEND) -> dict:
    waste, careful = {}, []
    for s in stats:
        if not s["query"] or s["spend"] < min_spend or s["orders"] > 0:
            continue
        if s["atbs"] > 0:
            careful.append(s)
            continue
        waste.setdefault((s["advert"], s["nm"]), []).append(s)
    groups = [{"advert": a, "nm": n, "rows": sorted(rows, key=lambda r: -r["spend"]),
               "spend": sum(r["spend"] for r in rows)} for (a, n), rows in waste.items()]
    groups.sort(key=lambda g: -g["spend"])
    careful.sort(key=lambda r: -r["spend"])
    total = sum(s["spend"] for s in stats)
    return {"groups": groups, "careful": careful, "total": total,
            "waste": sum(g["spend"] for g in groups)}


def build(res: dict, days: int, articles: dict[str, str], names: dict[int, str]) -> tuple[str, InlineKeyboardMarkup | None]:
    if not res["groups"] and not res["careful"]:
        return (f"✅ За {days} дн. нет поисковых кластеров, которые съели ≥ {_rub(MIN_SPEND)} без заказов "
                f"(всего на кластеры: {_rub(res['total'])})."), None
    lines = [f"➖ Минус-фразы за {days} дн.: впустую {_rub(res['waste'])} из {_rub(res['total'])}",
             f"(кластеры с расходом ≥ {_rub(MIN_SPEND)} и 0 заказов)", ""]
    buttons = []
    now = time.time()
    for k in [k for k, v in _pending.items() if now - v["at"] > TTL]:
        _pending.pop(k, None)
    for g in res["groups"][:SHOW]:
        art = articles.get(str(g["nm"])) or str(g["nm"])
        camp = names.get(g["advert"]) or f"кампания {g['advert']}"
        lines.append(f"• {art} — {camp}: {_rub(g['spend'])}")
        lines += [f"   «{r['query']}» — {_rub(r['spend'])}, {r['clicks']:.0f} кликов" for r in g["rows"][:6]]
        if len(g["rows"]) > 6:
            lines.append(f"   … ещё {len(g['rows']) - 6}")
        token = secrets.token_hex(4)
        _pending[token] = {"advert": g["advert"], "nm": g["nm"], "phrases": [r["query"] for r in g["rows"]],
                           "label": art, "spend": g["spend"], "at": now}
        buttons.append([InlineKeyboardButton(f"➖ {art}: {len(g['rows'])} фраз в минус ({_rub(g['spend'])})",
                                             callback_data=f"mn:{token}")])
    if res["careful"]:
        lines += ["", "⚠️ Без заказов, но с корзинами — пока не минусуем, посмотрите ещё неделю:"]
        lines += [f"• {articles.get(str(r['nm'])) or r['nm']}: «{r['query']}» — {_rub(r['spend'])}, "
                  f"корзин {r['atbs']:.0f}" for r in res["careful"][:6]]
    lines += ["", "Кнопка добавит фразы к уже существующим минус-фразам товара в этой кампании."]
    return "\n".join(lines), InlineKeyboardMarkup(buttons) if buttons else None


async def run(days: int) -> tuple[str, InlineKeyboardMarkup | None, dict]:
    import photo_audit
    end = datetime.now(MSK).date() - timedelta(days=1)
    start = end - timedelta(days=days - 1)
    items = await pairs()
    if not items:
        return "Рекламных кампаний (идущих или на паузе) нет.", None, {"waste": 0}
    res = analyze(await cluster_stats(items, start, end))
    try:
        articles = {str(c.get("nmID")): c.get("vendorCode") or "" for c in await photo_audit._wb.get_all_cards()}
    except Exception:
        articles = {}
    names = {p["advert"]: p["name"] for p in items}
    text, kb = build(res, days, articles, names)
    return text, kb, res


# ---------------------------------------------------------------- Telegram
async def cmd_minus(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not funnel_daily._is_admin(update):
        return
    if _busy:
        await update.message.reply_text("⏳ Уже считаю, дождитесь")
        return
    days = 14
    if context.args and context.args[0].isdigit():
        days = max(3, min(int(context.args[0]), 30))
    chat_id = update.effective_chat.id
    await update.message.reply_text(f"⏳ Беру статистику поисковых кластеров за {days} дн. (1–2 минуты)…")

    async def job():
        global _busy
        _busy = True
        try:
            text, kb, _ = await run(days)
            await context.bot.send_message(chat_id, text[:4000], reply_markup=kb)
        except Exception as exc:
            log.exception("Minus phrases failed")
            await context.bot.send_message(chat_id, f"❌ Минус-фразы: {str(exc)[:300]}")
        finally:
            _busy = False

    context.application.create_task(job())


async def on_button(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    if not funnel_daily._is_admin(update):
        await q.answer()
        return
    item = _pending.pop(q.data.split(":", 1)[1], None)
    if not item:
        await q.answer("Устарело — пришлите /minus заново", show_alert=True)
        return
    await q.answer("Добавляю…")
    try:
        added = await add_minus(item["advert"], item["nm"], item["phrases"])
        text = (f"✅ {item['label']}: добавлено {added} минус-фраз" if added
                else f"ℹ️ {item['label']}: эти фразы уже в минусе")
    except Exception as exc:
        log.exception("Set minus failed")
        _pending[q.data.split(":", 1)[1]] = item     # можно нажать ещё раз
        text = f"❌ {item['label']}: {str(exc)[:300]}"
    await context.bot.send_message(q.message.chat_id, text)


async def weekly_loop(app: Application) -> None:
    while True:
        now = datetime.now(EKB)
        target = now.replace(hour=11, minute=5, second=0, microsecond=0) + timedelta(days=(1 - now.weekday()) % 7)
        if target <= now:
            target += timedelta(days=7)
        await asyncio.sleep((target - now).total_seconds())
        try:
            text, kb, res = await run(14)
            if res.get("waste", 0) >= ALERT:
                await app.bot.send_message(funnel_daily._admin_id(), text[:4000], reply_markup=kb)
        except Exception:
            log.exception("Weekly minus check failed")
        await asyncio.sleep(60)


def start(app: Application) -> None:
    if os.getenv("MINUS", "on").strip().lower() not in ("off", "0", "false", "no"):
        app.create_task(weekly_loop(app))


def register(app: Application) -> None:
    app.add_handler(CommandHandler("minus", cmd_minus))
    app.add_handler(CallbackQueryHandler(on_button, pattern=r"^mn:[0-9a-f]+$"))
