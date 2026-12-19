"""
Панель магазина — Telegram Mini App (открывается кнопкой «📊 Панель» в боте).

Сервер aiohttp внутри того же процесса, что и бот, на порту PORT (Railway задаёт сам).
Доступ — только админу: Telegram подписывает данные запуска (initData) токеном бота, сервер проверяет подпись.

Вкладки: Сегодня (что сделать — по деньгам, заказы за 28 дней), Прибыль (месяц или прошлый месяц после рекламы
и доп. расходов из /expenses, прогноз и цель), Товары (поиск, сортировка, карточка товара: разбор прибыли,
остатки по размерам, выкуп, габариты, позиция, штрафы), Остатки (на сколько дней хватит),
Штрафы (из отчётов реализации: за 30 дней, по причинам и товарам, каждый штраф с подробностями и советом).
Данные WB считаются в фоне и кешируются на CACHE_MINUTES: отчёт WB — 1 запрос в минуту.

Переменные: WEBAPP_URL — публичный адрес сервиса (Railway → Settings → Networking → Generate Domain),
PROFIT_GOAL — цель чистой прибыли в месяц (по умолчанию 300 000).
/app — кнопка открытия панели.
"""
from __future__ import annotations

import asyncio
import calendar
import hashlib
import hmac
import json
import logging
import math
import os
import re
import sqlite3
import time
from datetime import datetime, timedelta
from urllib.parse import parse_qsl
from zoneinfo import ZoneInfo

from aiohttp import web
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, MenuButtonWebApp, Update, WebAppInfo
from telegram.ext import Application, CommandHandler, ContextTypes

import ads
import dims
import funnel_daily
import photo_audit
import positions
import profit
import risks
import stock_plan
import storage
import usn
import wb_stats
from finance import WBFinanceClient

log = logging.getLogger(__name__)

MSK = ZoneInfo("Europe/Moscow")   # данные WB (дни отчётов и заказов) — по Москве
EKB = ZoneInfo("Asia/Yekaterinburg")   # время в панели — как у отчётов бота (10:00 ЕКБ)


def _clean_url(raw: str) -> str:
    """«https://https://host/ », «host» → https://host."""
    host = raw.strip().rstrip("/")
    while host.lower().startswith(("https://", "http://")):
        host = host.split("://", 1)[1]
    return f"https://{host}" if host else ""


URL = _clean_url(os.getenv("WEBAPP_URL", ""))
GOAL = float(os.getenv("PROFIT_GOAL", "300000") or 300000)
CACHE_MINUTES = 30
INIT_MAX_AGE = 24 * 3600
PAGE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "webapp.html")

_cache: dict[str, dict] = {}       # имя → {"at": time, "data": ..., "error": ...}
_running: dict[str, asyncio.Task] = {}


# ---------------------------------------------------------------- доступ
def check_init_data(init_data: str, token: str, admin_id: int, now: float | None = None) -> bool:
    """Подпись Telegram WebApp: HMAC-SHA256(secret=HMAC("WebAppData", token)), только админ, не старше суток."""
    try:
        pairs = dict(parse_qsl(init_data, strict_parsing=True))
    except ValueError:
        return False
    received = pairs.pop("hash", "")
    check = "\n".join(f"{k}={v}" for k, v in sorted(pairs.items()))
    secret = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()
    if not hmac.compare_digest(hmac.new(secret, check.encode(), hashlib.sha256).hexdigest(), received):
        return False
    try:
        user = json.loads(pairs.get("user") or "{}")
        fresh = (now or time.time()) - int(pairs.get("auth_date") or 0) < INIT_MAX_AGE
    except ValueError:
        return False
    return fresh and bool(admin_id) and user.get("id") == admin_id


# ---------------------------------------------------------------- данные
async def _cards() -> list[dict]:
    try:
        return await photo_audit._wb.get_all_cards()
    except Exception:
        log.exception("Cards for webapp failed")
        return []


async def _ad_spend(start, end) -> tuple[float | None, str | None]:
    """Расход на рекламу за период (кампании, которые идут или на паузе) — с баланса, в отчёте WB его нет."""
    try:
        camps = await ads.campaigns()
        if not camps:
            return 0.0, None
        rows = await ads.stats([c["id"] for c in camps], start, end)
        return sum(usn._num(c.get("sum")) for c in rows), None
    except Exception as exc:
        log.exception("Ad spend for webapp failed")
        return None, str(exc)[:200]


def _cash_expenses(start, end) -> float:
    """Доп. расходы, записанные в боте (/expenses)."""
    with sqlite3.connect(storage.DB) as c:
        try:
            row = c.execute("SELECT SUM(amount) FROM extra_expenses WHERE expense_date BETWEEN ? AND ?",
                            (start.isoformat(), end.isoformat())).fetchone()
        except sqlite3.OperationalError:
            return 0.0
    return float(row[0] or 0)


def _best_positions() -> dict[str, dict]:
    """Последняя проверка /positions: лучшее место товара и запрос."""
    try:
        with sqlite3.connect(positions.DB_PATH) as c:
            rows = c.execute("""SELECT p.nm, p.query, p.pos, p.day FROM positions p
                                JOIN (SELECT nm, MAX(day) d FROM positions WHERE nm<>'' GROUP BY nm) m
                                  ON p.nm=m.nm AND p.day=m.d""").fetchall()
    except sqlite3.Error:
        return {}
    best: dict[str, dict] = {}
    for nm, query, pos, day in rows:
        if pos and (nm not in best or pos < best[nm]["pos"]):
            best[nm] = {"pos": pos, "query": query, "day": day}
    return best


def _period(period: str, today) -> tuple:
    if period == "prev":
        end = today.replace(day=1) - timedelta(days=1)
        return end.replace(day=1), end, True
    return today.replace(day=1), today, False


async def load_profit(period: str = "month") -> dict:
    now = datetime.now(MSK)
    start, end, closed = _period(period, now.date())
    rows = await WBFinanceClient().get_sales_report(start, end)
    res = profit.compute(*profit.aggregate(rows), profit.product_costs())
    cards = await _cards()
    by_nm = {str(c.get("nmID")): c for c in cards}
    logistic = {x["nm"]: x for x in dims.analyse(cards, rows)}
    places = _best_positions()
    items = []
    for r in res:
        card, lg = by_nm.get(r["nm"]) or {}, logistic.get(r["nm"]) or {}
        other = sum(r[k] for k in profit.COST_FIELDS) - r["additional"] + r["shared"]
        items.append({
            "article": card.get("vendorCode") or r["nm"], "nm": r["nm"], "subject": card.get("subjectName") or "",
            "units": r["units"], "sold": r["sold"], "returned": r["returned"],
            "retail": round(r["retail"]), "spp": round(r["spp"]), "commission": round(r["base_comm"]),
            "acquiring": round(r["acquiring"]), "for_pay": round(r["for_pay"]),
            "logistics": round(r["logistics"] + r["rev_logistics"]), "fwd_logistics": round(r["logistics"]),
            "rev_logistics": round(r["rev_logistics"]), "other": round(other), "tax": round(r["tax"]),
            "cost": r["cost"], "cogs": None if r["cogs"] is None else round(r["cogs"]),
            "profit": None if r["profit"] is None else round(r["profit"]),
            "per_unit": round(r["profit"] / r["units"]) if r["profit"] is not None and r["units"] > 0 else None,
            "margin": round(100 * r["profit"] / r["retail"]) if r["profit"] is not None and r["retail"] > 0 else None,
            "deliveries": round(lg.get("deliveries") or 0), "buyout": lg.get("buyout"),
            "per_delivery": round(lg["per_delivery"]) if lg.get("per_delivery") else None,
            "liters": round(lg["liters"], 1) if lg.get("liters") else None, "dims": lg.get("dims") or "",
            "subject_liters": round(lg["subject_median"], 1) if lg.get("subject_median") else None,
            "dims_flags": [f for f in lg.get("flags") or [] if not f.startswith("↩️")],
            "position": places.get(r["nm"]),
        })
    items.sort(key=lambda x: -(x["profit"] if x["profit"] is not None else -1e12))
    known = [x for x in items if x["profit"] is not None]
    total = sum(x["profit"] for x in known)
    days_in_month = calendar.monthrange(start.year, start.month)[1]
    # отчёт WB закрывается по неделям — прогноз по последнему дню, который есть в отчёте
    last = max((str(r.get("createDate") or r.get("rrDt") or r.get("saleDt") or "")[:10] for r in rows), default="")
    covered = days_in_month if closed else (
        int(last[8:10]) if len(last) == 10 and last[:7] == f"{start:%Y-%m}" else now.day)
    ad_spend, ads_error = await _ad_spend(start, end)
    cash = _cash_expenses(start, end)
    # дни после отчёта WB (он закрывается раз в неделю): оценка по продажам статистики × прибыль на штуку
    estimate = None
    if not closed and len(last) == 10 and last < now.date().isoformat():
        try:
            estimate = await _estimate_after(last, end, items)
        except Exception:
            log.exception("Profit estimate after report failed")
    est = estimate["profit"] if estimate else 0
    final = total + est - (ad_spend or 0) - cash
    # прогноз: прибыль (отчёт + оценка) и реклама — темпом месяца; наличные — как уже записаны
    ad_days = days_in_month if closed else now.day
    if estimate:
        covered = now.day
    forecast = ((total + est) / max(covered, 1) - (ad_spend or 0) / ad_days) * days_in_month - cash
    return {
        "period": f"{start:%d.%m} — {end:%d.%m.%Y}", "closed": closed, "report_to": last, "goal": GOAL,
        "month_factor": days_in_month / max(covered, 1),
        "report_profit": round(total), "estimate": estimate,
        "ads": None if ad_spend is None else round(ad_spend),
        "ads_error": ads_error, "cash": round(cash), "profit": round(final), "forecast": round(forecast),
        "units": round(sum(x["units"] for x in items)), "retail": round(sum(x["retail"] for x in items)),
        "logistics": round(sum(x["logistics"] for x in items)),
        "rev_logistics": round(sum(x["rev_logistics"] for x in items)),
        "losing": round(sum(x["profit"] for x in known if x["profit"] < 0)),
        "no_cost": [x["article"] for x in items if x["profit"] is None and x["units"] > 0],
        "items": items,
    }


async def _estimate_after(last: str, end, items: list[dict]) -> dict | None:
    """Продажи и возвраты из статистики WB после последнего дня отчёта × прибыль на штуку по отчёту
    (товар без своей — средняя по всем). Когда придёт отчёт WB, оценку заменят точные цифры."""
    since = datetime.fromisoformat(last).replace(tzinfo=MSK) + timedelta(days=1)
    rows = await wb_stats.get("sales", since, flag=0)
    per = {x["nm"]: x["profit"] / x["units"] for x in items if x["profit"] is not None and x["units"] > 0}
    units_all = sum(x["units"] for x in items if x["profit"] is not None and x["units"] > 0)
    avg = sum(x["profit"] for x in items if x["profit"] is not None and x["units"] > 0) / units_all if units_all else 0
    seen, sold, returned, profit_sum = set(), 0, 0, 0.0
    end_day = end.isoformat() if hasattr(end, "isoformat") else str(end)[:10]
    for r in rows:
        day = str(r.get("date") or "")[:10]
        sale_id = str(r.get("saleID") or "")
        if not (last < day <= end_day) or not sale_id or sale_id in seen:
            continue
        seen.add(sale_id)
        sign = -1 if sale_id.startswith("R") else 1 if sale_id.startswith("S") else 0
        if not sign:
            continue
        if sign > 0:
            sold += 1
        else:
            returned += 1
        profit_sum += sign * per.get(str(r.get("nmId")), avg)
    if not seen:
        return None
    first = (since.date()).strftime("%d.%m")
    return {"from": first, "to": datetime.now(MSK).strftime("%d.%m"), "sold": sold, "returned": returned,
            "profit": round(profit_sum)}


async def load_stock() -> dict:
    now = datetime.now(MSK)
    stocks = await stock_plan.load_stocks()
    fbs_error = None
    try:   # свой склад (FBS) отдельно — чтобы показать причину, если его остатки не пришли
        stocks += await stock_plan.fbs_stocks()
    except Exception as exc:
        log.exception("FBS stocks for webapp failed")
        fbs_error = str(exc)[:200]
    orders = await wb_stats.get("orders", now - timedelta(days=28), flag=0)
    plan = stock_plan.build_plan(stocks, orders, now)
    by_article: dict[str, dict] = {}
    for p in plan:
        a = by_article.setdefault(p["article"] or p["nm"], {"article": p["article"] or p["nm"], "nm": p["nm"],
                                                            "stock": 0, "wb": 0, "fbs": 0, "rate": 0.0, "need": 0,
                                                            "sizes": []})
        for k in ("stock", "wb", "fbs", "need"):
            a[k] += p[k]
        a["rate"] += p["rate"]
        if p["rate"] > 0 or p["stock"]:
            a["sizes"].append({"size": p["size"], "stock": p["stock"], "rate": round(p["rate"], 2),
                               "days": None if math.isinf(p["days"]) else round(p["days"]), "need": p["need"]})
    items = []
    for a in by_article.values():
        if not a["stock"] and not a["rate"]:
            continue
        a["days"] = round(a["stock"] / a["rate"]) if a["rate"] else None
        a["rate"] = round(a["rate"], 1)
        a["sizes"].sort(key=lambda s: s["days"] if s["days"] is not None else 10 ** 6)
        items.append(a)
    items.sort(key=lambda a: a["days"] if a["days"] is not None else 10 ** 6)
    return {"lead_days": stock_plan.LEAD_DAYS, "items": items, "fbs_error": fbs_error,
            "fbs_total": sum(a["fbs"] for a in items)}


async def load_orders() -> dict:
    """Заказы по дням за 28 дней (без отмен) и сегодняшние по артикулам."""
    now = datetime.now(MSK)
    rows = await wb_stats.get("orders", now - timedelta(days=28), flag=0)
    latest: dict[str, dict] = {}
    for row in rows:   # flag=0 отдаёт заказ при каждом изменении — берём последнюю версию
        key = str(row.get("srid") or row.get("gNumber") or id(row))
        if key not in latest or str(row.get("lastChangeDate")) >= str(latest[key].get("lastChangeDate")):
            latest[key] = row
    days: dict[str, dict] = {}
    today: dict[str, int] = {}
    for row in latest.values():
        when = wb_stats.parse_time(row.get("date"))
        if not when or row.get("isCancel"):
            continue
        d = days.setdefault(when.date().isoformat(), {"orders": 0, "sum": 0.0})
        d["orders"] += 1
        d["sum"] += usn._num(row.get("priceWithDisc") or row.get("finishedPrice"))
        if when.date() == now.date():
            art = row.get("supplierArticle") or str(row.get("nmId"))
            today[art] = today.get(art, 0) + 1
    series = []
    for i in range(27, -1, -1):
        day = (now - timedelta(days=i)).date().isoformat()
        d = days.get(day, {"orders": 0, "sum": 0.0})
        series.append({"day": day, "orders": d["orders"], "sum": round(d["sum"])})
    week = sum(x["orders"] for x in series[-7:])
    week_before = sum(x["orders"] for x in series[-14:-7])
    return {"series": series, "today": series[-1]["orders"], "yesterday": series[-2]["orders"],
            "week": week, "week_before": week_before,
            "today_top": sorted(today.items(), key=lambda kv: -kv[1])[:8]}


def build_actions(p: dict | None, s: dict | None, f: dict | None = None) -> list[dict]:
    """Что сделать — по деньгам в месяц, самое дорогое сверху."""
    out: list[dict] = []
    if f and f.get("week_count"):
        top = (f.get("by_reason") or [{}])[0].get("reason", "")
        out.append({"kind": "fine", "article": "", "money": round(f["week_total"]),
                    "title": f"Штрафы WB за 7 дней: {f['week_count']}",
                    "text": (f"Чаще всего: {top}. " if top else "") + "Подробности — вкладка «Штрафы»"})
    factor = (p or {}).get("month_factor") or 1
    unit_profit = {x["article"]: x["per_unit"] for x in (p or {}).get("items") or [] if x["per_unit"]}
    if s:
        lead = s["lead_days"]
        for a in s["items"]:
            if a["days"] is not None and a["days"] <= lead + 3 and a["rate"] > 0:
                money = a["rate"] * 30 * max(unit_profit.get(a["article"], 0), 0)
                out.append({"kind": "stock", "article": a["article"], "money": round(money),
                            "title": f"Закажите {a['need']} шт на фабрике",
                            "text": f"Хватит на {a['days']} дн., поставка {lead} дн., продаётся {a['rate']}/день"})
    for x in (p or {}).get("items") or []:
        if x["profit"] is not None and x["profit"] < 0 and x["units"] > 0:
            out.append({"kind": "loss", "article": x["article"], "money": round(-x["profit"] * factor),
                        "title": "Продаётся в убыток",
                        "text": f"{x['units']:.0f} шт, {x['per_unit']} ₽ с пары: поднимите цену, снизьте логистику "
                                "или снимите с продажи"})
        if x["deliveries"] >= 10 and x["buyout"] is not None and x["buyout"] < 0.5:
            lost = x["rev_logistics"] + (x["deliveries"] - max(x["units"], 0)) * (x["per_delivery"] or 0)
            out.append({"kind": "buyout", "article": x["article"], "money": round(lost * factor),
                        "title": f"Выкуп {x['buyout']:.0%}",
                        "text": "Невыкупы оплачиваются логистикой в обе стороны. Размерная сетка с длиной стельки, "
                                "«маломерит» на фото, проверьте /returns"})
        if x["dims_flags"] and x["deliveries"] and x["liters"] and x["subject_liters"]:
            extra = x["deliveries"] * (x["per_delivery"] or 0) * (1 - x["subject_liters"] / x["liters"]) / 2
            out.append({"kind": "dims", "article": x["article"], "money": round(max(extra, 0) * factor),
                        "title": f"Проверьте габариты: {x['liters']} л",
                        "text": f"У похожих товаров ~{x['subject_liters']} л. Измерьте коробку; не занижайте — штраф"})
        if x["profit"] is None and x["units"] > 0:
            out.append({"kind": "cost", "article": x["article"], "money": 0, "title": "Нет себестоимости",
                        "text": "Прибыль не считается: добавьте в боте /cost"})
    if p and p.get("ads_error"):
        out.append({"kind": "ads", "article": "", "money": 0, "title": "Реклама не получена",
                    "text": "В токене WB нет доступа «Продвижение» — расход рекламы не вычитается"})
    out.sort(key=lambda a: -a["money"])
    return out


LOADERS = {"profit": load_profit, "profit_prev": lambda: load_profit("prev"), "stock": load_stock,
           "orders": load_orders}


async def _refresh(name: str) -> None:
    try:
        _cache[name] = {"at": time.time(), "data": await LOADERS[name](), "error": None}
    except Exception as exc:
        log.exception("Webapp %s failed", name)
        _cache[name] = {"at": time.time(), "data": (_cache.get(name) or {}).get("data"), "error": str(exc)[:300]}
    finally:
        _running.pop(name, None)


def _state(name: str, force: bool) -> dict:
    if name == "actions":
        p, s = _state("profit", force), _state("stock", force)
        f = penalties_state(False)["data"]
        return {"loading": p["loading"] or s["loading"], "data": build_actions(p["data"], s["data"], f),
                "error": p["error"] or s["error"], "updated": p["updated"] or s["updated"]}
    cached = _cache.get(name)
    stale = not cached or force or time.time() - cached["at"] > CACHE_MINUTES * 60
    if stale and name not in _running:
        _running[name] = asyncio.get_running_loop().create_task(_refresh(name))
    return {"loading": name in _running, "data": (cached or {}).get("data"), "error": (cached or {}).get("error"),
            "updated": datetime.fromtimestamp(cached["at"], EKB).strftime("%d.%m %H:%M") if cached else None}


# ---------------------------------------------------------------- штрафы
# Читаются из базы бота (risks.db) — без запросов к WB. «Проверить сейчас» запускает обычную проверку
# отчётов реализации: новые штрафы, как и утром, приходят ещё и в чат.
_penalty_task: asyncio.Task | None = None
_penalty_error: str | None = None


async def _check_penalties() -> None:
    global _penalty_error
    try:
        await risks.check_penalties(_app.bot if _app else None)
        _penalty_error = None
    except Exception as exc:
        log.exception("Panel penalty check failed")
        _penalty_error = str(exc)[:300]


def penalties_state(refresh: bool) -> dict:
    global _penalty_task
    if refresh and _app is not None and (_penalty_task is None or _penalty_task.done()):
        _penalty_task = asyncio.get_running_loop().create_task(_check_penalties())
    try:
        data, error = risks.penalties_overview(), _penalty_error
    except Exception as exc:
        log.exception("Penalties overview failed")
        data, error = None, str(exc)[:300]
    checked = (data or {}).get("checked") or ""
    try:
        updated = datetime.fromisoformat(checked).astimezone(EKB).strftime("%d.%m %H:%M") if checked else None
    except ValueError:
        updated = None
    return {"loading": _penalty_task is not None and not _penalty_task.done(), "data": data, "error": error,
            "updated": updated}


# ---------------------------------------------------------------- действия из панели
# Кнопка панели = команда бота от имени админа: тот же код, результат и кнопки «✅ Применить» приходят в чат.
COMMANDS = {
    "seo": "/seo_card {a}", "chars": "/card_boost {a} харак", "photos": "/card_boost {a} фото",
    "photo_fix": "/photo_fix {a}", "positions": "/positions {a}", "profit": "/profit {a}", "stock": "/stock {a}",
    "returns": "/returns", "prices": "/prices", "ads": "/ads", "dims": "/dims",
}
ARTICLE = re.compile(r"^[\w\-.]{1,60}$")
REPEAT_SECONDS = 15
_app: Application | None = None
_recent: dict[str, float] = {}


def command_text(action: str, article: str) -> str | None:
    """Текст команды или None, если действие неизвестно / артикул подозрительный."""
    template = COMMANDS.get(action)
    if not template:
        return None
    if "{a}" in template:
        if not ARTICLE.match(article or ""):
            return None
        return template.format(a=article)
    return template


async def run_command(text: str) -> None:
    admin = funnel_daily._admin_id()
    await _app.bot.send_message(admin, f"▶️ Из панели: {text}")
    command = text.split()[0]
    update = Update.de_json({
        "update_id": 0,
        "message": {"message_id": 0, "date": int(time.time()), "text": text,
                    "chat": {"id": admin, "type": "private"},
                    "from": {"id": admin, "is_bot": False, "first_name": "Панель"},
                    "entities": [{"type": "bot_command", "offset": 0, "length": len(command)}]},
    }, _app.bot)
    await _app.process_update(update)


# ---------------------------------------------------------------- http
async def page(request: web.Request) -> web.Response:
    return web.FileResponse(PAGE, headers={"Cache-Control": "no-store"})


async def api(request: web.Request) -> web.Response:
    name = request.match_info["name"]
    if name not in LOADERS and name not in ("actions", "penalties"):
        raise web.HTTPNotFound()
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    if not check_init_data(request.headers.get("X-Init-Data", ""), token, funnel_daily._admin_id()):
        raise web.HTTPForbidden(text="Откройте панель из бота")
    refresh = request.query.get("refresh") == "1"
    if name == "penalties":
        return web.json_response(penalties_state(refresh))
    return web.json_response(_state(name, refresh))


async def run(request: web.Request) -> web.Response:
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    if not check_init_data(request.headers.get("X-Init-Data", ""), token, funnel_daily._admin_id()):
        raise web.HTTPForbidden(text="Откройте панель из бота")
    try:
        body = await request.json()
    except ValueError:
        raise web.HTTPBadRequest(text="Нужен JSON")
    text = command_text(str(body.get("action") or ""), str(body.get("article") or "").strip())
    if not text or _app is None:
        raise web.HTTPBadRequest(text="Неизвестное действие")
    if time.time() - _recent.get(text, 0) < REPEAT_SECONDS:
        return web.json_response({"ok": True, "command": text, "repeat": True})
    _recent[text] = time.time()
    asyncio.get_running_loop().create_task(_safe_run(text))
    return web.json_response({"ok": True, "command": text})


async def _safe_run(text: str) -> None:
    try:
        await run_command(text)
    except Exception:
        log.exception("Panel command %s failed", text)


async def run_server() -> None:
    server = web.Application(client_max_size=12 * 1024 * 1024)   # кадры с камеры (/meet)
    server.router.add_get("/", page)
    server.router.add_get("/api/{name}", api)
    server.router.add_post("/api/run", run)
    positions.web_routes(server)   # автопроверка позиций из Tampermonkey
    import meeting
    meeting.web_routes(server)     # голосовая планёрка (/meet)
    import mcp_server
    mcp_server.web_routes(server)  # коннектор для Claude (/mcp)
    runner = web.AppRunner(server, access_log=None)
    await runner.setup()
    port = int(os.getenv("PORT", "8080") or 8080)
    await web.TCPSite(runner, "0.0.0.0", port).start()
    log.info("Webapp on port %s", port)


# ---------------------------------------------------------------- бот
async def cmd_app(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not funnel_daily._is_admin(update):
        return
    if not URL.startswith("https://"):
        await update.message.reply_text(
            "Панель не настроена: Railway → сервис → Settings → Networking → Generate Domain, "
            "затем Variables → WEBAPP_URL = https://…up.railway.app и Deploy.")
        return
    await update.message.reply_text(f"📊 Панель магазина\n{URL}", reply_markup=InlineKeyboardMarkup(
        [[InlineKeyboardButton("Открыть панель", web_app=WebAppInfo(url=URL))]]))


async def start(app: Application) -> None:
    """Из post_init: веб-сервер и кнопка меню у админа."""
    global _app
    _app = app
    await run_server()
    if URL.startswith("https://") and funnel_daily._admin_id():
        try:
            await app.bot.set_chat_menu_button(chat_id=funnel_daily._admin_id(),
                                               menu_button=MenuButtonWebApp("📊 Панель", WebAppInfo(url=URL)))
        except Exception:
            log.exception("Webapp menu button failed")


def register(app: Application) -> None:
    app.add_handler(CommandHandler("app", cmd_app))
