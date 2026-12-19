"""
Ежедневная воронка по артикулам продавца (WB sales-funnel v3).

Каждый день в FUNNEL_REPORT_HOUR:FUNNEL_REPORT_MINUTE (по умолчанию 23:30, Asia/Yekaterinburg)
бот сохраняет по каждому артикулу: перешли в карточку, добавили в корзину, заказали —
и присылает сравнение с вчера и со средним за 7 дней, рост/падение и тренды 3 дня подряд.
Недостающие дни за последнюю неделю догружаются автоматически (лимит WB ~3 запроса/мин).

Команды:
  /funnel                 — отчёт сейчас (за сегодня)
  /funnel_art <артикул>   — история артикула за 8 дней (артикул продавца или nmId)
"""
from __future__ import annotations

import asyncio
import logging
import os
import sqlite3
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import httpx
from telegram import Update
from telegram.ext import Application, CommandHandler, ContextTypes

import voice
import wb_stats
from storage import DATA_DIR

log = logging.getLogger(__name__)

URL = "https://seller-analytics-api.wildberries.ru/api/analytics/v3/sales-funnel/products"
TZ = ZoneInfo("Asia/Yekaterinburg")
MSK = ZoneInfo("Europe/Moscow")   # время в статистике WB
DB_PATH = os.path.join(DATA_DIR, "funnel.db")
REPORT_HOUR = int(os.getenv("FUNNEL_REPORT_HOUR", "23"))
REPORT_MINUTE = int(os.getenv("FUNNEL_REPORT_MINUTE", "30"))
HISTORY_DAYS = 8          # сегодня + 7 предыдущих
REQUEST_GAP = 21          # сек. между запросами (лимит WB ~3/мин)
TOP_N = 5
MAX_MSG = 3900


def _admin_id() -> int:
    try:
        return int(os.getenv("TELEGRAM_ADMIN_ID", "0") or 0)
    except ValueError:
        return 0


# ---------------------------------------------------------------- база
def init_db() -> None:
    with sqlite3.connect(DB_PATH) as c:
        c.execute("""CREATE TABLE IF NOT EXISTS funnel_daily(
            day TEXT NOT NULL, nm_id TEXT NOT NULL,
            article TEXT, title TEXT,
            opens INTEGER, carts INTEGER, orders INTEGER,
            fetched_at TEXT,
            PRIMARY KEY(day, nm_id))""")


def save_day(day: str, rows: list[dict]) -> None:
    now = datetime.now(TZ).isoformat()
    with sqlite3.connect(DB_PATH) as c:
        c.execute("DELETE FROM funnel_daily WHERE day=?", (day,))
        c.executemany(
            "INSERT INTO funnel_daily VALUES(?,?,?,?,?,?,?,?)",
            [(day, r["nm"], r["article"], r["title"], r["opens"], r["carts"], r["orders"], now)
             for r in rows])


def saved_days() -> set[str]:
    with sqlite3.connect(DB_PATH) as c:
        return {row[0] for row in c.execute("SELECT DISTINCT day FROM funnel_daily")}


def load_history(days: list[str]) -> dict[str, dict[str, dict]]:
    """{nm: {day: row}} за указанные дни."""
    marks = ",".join("?" * len(days))
    out: dict[str, dict[str, dict]] = {}
    with sqlite3.connect(DB_PATH) as c:
        for day, nm, article, title, opens, carts, orders in c.execute(
                f"SELECT day,nm_id,article,title,opens,carts,orders FROM funnel_daily "
                f"WHERE day IN ({marks})", days):
            out.setdefault(nm, {})[day] = {"article": article, "title": title, "opens": opens or 0,
                                           "carts": carts or 0, "orders": orders or 0}
    return out


# ---------------------------------------------------------------- WB
def _int(value) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _first(d: dict, *keys):
    for k in keys:
        if d.get(k) is not None:
            return d.get(k)
    return None


def parse_rows(js: dict) -> list[dict]:
    """Поддерживает обе формы ответа v3: {product, statistic.selected} и плоскую {statistics.selectedPeriod}."""
    data = (js or {}).get("data") or {}
    rows = []
    for card in data.get("products") or data.get("cards") or []:
        prod = card.get("product") or card
        stat = card.get("statistic") or card.get("statistics") or {}
        sel = stat.get("selected") or stat.get("selectedPeriod") or {}
        nm = _first(prod, "nmId", "nmID") or _first(card, "nmId", "nmID")
        if not nm:
            continue
        rows.append({
            "nm": str(nm),
            "article": str(_first(prod, "vendorCode", "supplierArticle") or "—"),
            "title": str(_first(prod, "title", "imtName", "productName") or ""),
            "opens": _int(_first(sel, "openCount", "openCardCount")),
            "carts": _int(_first(sel, "cartCount", "addToCartCount")),
            "orders": _int(_first(sel, "orderCount", "ordersCount")),
        })
    return rows


async def fetch_day(day: date) -> list[dict]:
    token = os.getenv("WB_SEO_API_TOKEN", "").strip()
    if not token:
        raise RuntimeError("WB_SEO_API_TOKEN не задан в Railway")
    headers = {"Authorization": token, "Content-Type": "application/json", "Accept": "application/json"}
    rows, offset = [], 0
    while True:
        payload = {"selectedPeriod": {"start": day.isoformat(), "end": day.isoformat()},
                   "nmIds": [], "brandNames": [], "subjectIds": [], "tagIds": [],
                   "skipDeletedNm": True, "limit": 1000, "offset": offset}
        for attempt in range(4):
            async with httpx.AsyncClient(timeout=60) as client:
                r = await client.post(URL, json=payload, headers=headers)
            if r.status_code != 429:
                break
            await asyncio.sleep(REQUEST_GAP * (attempt + 1))  # лимит WB
        if r.status_code != 200:
            raise RuntimeError(f"WB аналитика HTTP {r.status_code}: {r.text[:300]}")
        batch = parse_rows(r.json())
        rows.extend(batch)
        if len(batch) < 1000:
            return rows
        offset += 1000
        await asyncio.sleep(REQUEST_GAP)


async def refresh(today: date) -> None:
    """Сегодня — всегда заново; недостающие дни недели — догружаем."""
    have = saved_days()
    days = [today] + [today - timedelta(days=i) for i in range(1, HISTORY_DAYS)
                      if (today - timedelta(days=i)).isoformat() not in have]
    for i, day in enumerate(days):
        if i:
            await asyncio.sleep(REQUEST_GAP)
        save_day(day.isoformat(), await fetch_day(day))


# ---------------------------------------------------------------- заказы (статистика WB)
async def fetch_orders(since: datetime) -> list[dict]:
    """Все заказы, изменённые после since (flag=0)."""
    return await wb_stats.get("orders", since)


def _order_time(order: dict) -> datetime | None:
    try:
        return datetime.fromisoformat(str(order.get("date"))[:19]).replace(tzinfo=MSK).astimezone(TZ)
    except ValueError:
        return None


def orders_same_time(orders: list[dict], now: datetime, days: list[str]) -> tuple[dict, dict]:
    """
    Для каждого дня — заказы по nmId с 00:00 до того же времени суток, что сейчас (Екатеринбург).
    Возвращает ({день: {nm: кол-во}}, {nm: артикул продавца}).
    """
    elapsed = now - now.replace(hour=0, minute=0, second=0, microsecond=0)
    windows = {}
    for d in days:
        start = datetime.combine(date.fromisoformat(d), datetime.min.time(), tzinfo=TZ)
        windows[d] = (start, start + elapsed)
    counts = {d: {} for d in days}
    articles = {}
    seen = set()
    for o in orders:
        key = o.get("srid") or o.get("gNumber") or id(o)
        if key in seen:
            continue
        seen.add(key)
        t = _order_time(o)
        if t is None:
            continue
        nm = str(o.get("nmId") or "")
        if not nm:
            continue
        articles.setdefault(nm, str(o.get("supplierArticle") or nm))
        for d, (start, end) in windows.items():
            if start <= t <= end:
                counts[d][nm] = counts[d].get(nm, 0) + 1
                break
    return counts, articles


# ---------------------------------------------------------------- анализ
def _pct(new: float, old: float) -> str:
    if not old:
        return "новое" if new else "—"
    change = (new - old) / old * 100
    arrow = "▲" if change > 0 else "▼" if change < 0 else "="
    return f"{arrow}{abs(change):.0f}%"


def _avg(values: list[int]) -> float:
    return sum(values) / len(values) if values else 0.0


def _streak(series: list[int]) -> int:
    """+1: растёт 3 дня подряд, -1: падает 3 дня подряд (последние 4 значения), иначе 0."""
    if len(series) < 4:
        return 0
    a, b, c, d = series[-4:]
    if a > b > c > d:
        return -1
    if a < b < c < d:
        return 1
    return 0


def build_report(today: date, partial: bool = True, stats: dict | None = None,
                 stats_articles: dict | None = None, cutoff: str = "23:30", stats_error: str = "") -> str:
    """stats: {день: {nm: заказы к тому же времени}} из статистики WB; без него — заказы из воронки."""
    days = [(today - timedelta(days=i)).isoformat() for i in range(HISTORY_DAYS)][::-1]  # старые → сегодня
    t, y, week = days[-1], days[-2], days[:-1]
    hist = load_history(days)
    if not any(t in v for v in hist.values()) and not stats:
        return "Нет данных за сегодня — WB аналитика ничего не вернула."
    stats_articles = stats_articles or {}
    for nm in {nm for d in (stats or {}).values() for nm in d}:
        hist.setdefault(nm, {})

    def val(nm, day, key):
        if key == "orders" and stats is not None:
            return (stats.get(day) or {}).get(nm, 0)
        return (hist[nm].get(day) or {}).get(key, 0)

    def total(day, key):
        return sum(val(nm, day, key) for nm in hist)

    def week_avg(key):
        if key == "orders" and stats is not None:
            present = [d for d in week if d in stats]
        else:
            present = [d for d in week if any(d in v for v in hist.values())]
        return _avg([total(d, key) for d in present])

    lines = [f"📊 Воронка за {today.strftime('%d.%m')}" + (f" (до {cutoff})" if partial else "")
             + " — сравнение с вчера / средним за 7 дн.", ""]
    for key, name in (("opens", "👁 Перешли в карточку"), ("carts", "🛒 Добавили в корзину"),
                      ("orders", "📦 Заказали")):
        now, prev, avg = total(t, key), total(y, key), week_avg(key)
        same = " к этому времени" if key == "orders" and stats is not None else ""
        lines.append(f"{name}: {now:,} · вчера{same} {prev:,} {_pct(now, prev)} · ср. {avg:,.0f} {_pct(now, avg)}"
                     .replace(",", " "))
    o_t, c_t = total(t, "opens"), total(t, "carts")
    o_y, c_y = total(y, "opens"), total(y, "carts")
    # конверсия в заказ — по данным воронки (один источник с корзиной)
    f_ord_t = sum((hist[nm].get(t) or {}).get("orders", 0) for nm in hist)
    f_ord_y = sum((hist[nm].get(y) or {}).get("orders", 0) for nm in hist)
    ord_t, ord_y = f_ord_t, f_ord_y
    conv = lambda a, b: f"{a / b * 100:.1f}%" if b else "—"
    lines.append(f"Конверсия: в корзину {conv(c_t, o_t)} (вчера {conv(c_y, o_y)}), "
                 f"в заказ {conv(ord_t, c_t)} (вчера {conv(ord_y, c_y)})")

    items = []
    for nm, by_day in hist.items():
        info = by_day.get(t) or by_day.get(y) or next(iter(by_day.values()), {})
        series = [val(nm, d, "orders") for d in days]
        items.append({
            "nm": nm, "article": info.get("article") or stats_articles.get(nm) or nm,
            "o": val(nm, t, "opens"), "c": val(nm, t, "carts"), "ord": series[-1],
            "o_y": val(nm, y, "opens"), "ord_y": series[-2],
            "ord_avg": _avg(series[:-1]), "series": series, "streak": _streak(series),
        })

    def row(i):
        return (f"• {i['article']}: 📦 {i['ord']} (вчера {i['ord_y']}, ср. {i['ord_avg']:.1f}) · "
                f"👁 {i['o']} {_pct(i['o'], i['o_y'])} · 🛒 {i['c']}")

    up = sorted([i for i in items if i["ord"] > i["ord_y"]], key=lambda i: i["ord"] - i["ord_y"], reverse=True)
    down = sorted([i for i in items if i["ord"] < i["ord_y"]], key=lambda i: i["ord"] - i["ord_y"])
    if up:
        lines += ["", "📈 Рост заказов (к вчера):"] + [row(i) for i in up[:TOP_N]]
    if down:
        lines += ["", "📉 Падение заказов (к вчера):"] + [row(i) for i in down[:TOP_N]]

    falling = [i for i in items if i["streak"] < 0]
    rising = [i for i in items if i["streak"] > 0]
    if falling:
        lines += ["", "🔻 Заказы падают 3 дня подряд:"] + [
            f"• {i['article']}: {'→'.join(map(str, i['series'][-4:]))}" for i in falling[:TOP_N]]
    if rising:
        lines += ["", "🔺 Заказы растут 3 дня подряд:"] + [
            f"• {i['article']}: {'→'.join(map(str, i['series'][-4:]))}" for i in rising[:TOP_N]]

    idle = sorted([i for i in items if i["ord"] == 0 and i["o"] >= 30], key=lambda i: i["o"], reverse=True)
    if idle:
        lines += ["", "😴 Смотрят, но не заказывают сегодня:"] + [
            f"• {i['article']}: 👁 {i['o']} · 🛒 {i['c']} · 📦 0" for i in idle[:TOP_N]]

    if stats is not None:
        lines += ["", f"ℹ️ Заказы — по статистике WB, сравнение с тем же временем ({cutoff}) прошлых дней. "
                      "Просмотры и корзина — из аналитики WB: она обновляется с задержкой в несколько часов."]
    else:
        lines += ["", "⚠️ Заказы — из аналитики WB (с задержкой), вчера — за весь день"
                      + (f": {stats_error}" if stats_error else "") + ". Нужен токен с категорией «Статистика» "
                      "(WB_STATS_API_TOKEN)."]
    lines += ["История артикула: /funnel_art <артикул продавца>"]
    return "\n".join(lines)


def article_history(key: str, today: date) -> str:
    days = [(today - timedelta(days=i)).isoformat() for i in range(HISTORY_DAYS)][::-1]
    hist = load_history(days)
    key_cf = key.strip().casefold()
    nm = next((n for n, by_day in hist.items()
               if n == key.strip() or any((r.get("article") or "").casefold() == key_cf
                                          for r in by_day.values())), None)
    if not nm:
        return f"Артикул «{key}» не найден в данных за последние {HISTORY_DAYS} дней."
    by_day = hist[nm]
    info = next(iter(by_day.values()))
    lines = [f"📈 {info.get('article')} · {str(info.get('title') or '')[:40]} (nmId {nm})", "",
             "Дата   👁 карточка  🛒 корзина  📦 заказы"]
    for d in days:
        r = by_day.get(d) or {}
        lines.append(f"{d[8:10]}.{d[5:7]}  {r.get('opens', 0):>9}  {r.get('carts', 0):>9}  {r.get('orders', 0):>8}")
    return "\n".join(lines)


# ---------------------------------------------------------------- отправка и расписание
async def _send(bot, text: str) -> None:
    for i in range(0, len(text), MAX_MSG):
        await bot.send_message(_admin_id(), text[i:i + MAX_MSG], disable_web_page_preview=True)


async def run_report(bot, partial: bool = True) -> None:
    now = datetime.now(TZ)
    today = now.date()
    await refresh(today)
    days = [(today - timedelta(days=i)).isoformat() for i in range(HISTORY_DAYS)][::-1]
    stats = articles = None
    error = ""
    try:
        since = datetime.combine(date.fromisoformat(days[0]), datetime.min.time(), tzinfo=TZ)
        stats, articles = orders_same_time(await fetch_orders(since), now, days)
    except Exception as exc:
        log.warning("Orders statistics unavailable: %s", exc)
        error = str(exc)[:200]
    text = build_report(today, partial, stats, articles, now.strftime("%H:%M"), error)
    await _send(bot, text)
    voice.schedule(bot, _admin_id(), text)


async def daily_loop(app: Application) -> None:
    while True:
        now = datetime.now(TZ)
        target = now.replace(hour=REPORT_HOUR, minute=REPORT_MINUTE, second=0, microsecond=0)
        if target <= now:
            target += timedelta(days=1)
        await asyncio.sleep((target - now).total_seconds())
        try:
            await run_report(app.bot)
        except Exception as exc:
            log.exception("Daily funnel report failed")
            try:
                await app.bot.send_message(_admin_id(), f"❌ Воронка по артикулам: {exc}")
            except Exception:
                pass
        await asyncio.sleep(60)


def start_daily(app: Application) -> None:
    app.create_task(daily_loop(app))


def _is_admin(update: Update) -> bool:
    return bool(update.effective_user) and update.effective_user.id == _admin_id()


async def cmd_funnel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not _is_admin(update):
        return
    first = not saved_days()
    await update.message.reply_text(
        "⏳ Собираю воронку по артикулам..."
        + (" Первый запуск: загружаю 8 дней, это займёт ~3 минуты (лимит WB)." if first else ""))

    async def job():
        try:
            await run_report(context.bot)
        except Exception as exc:
            log.exception("Funnel report failed")
            await context.bot.send_message(_admin_id(), f"❌ Воронка по артикулам: {exc}")

    context.application.create_task(job())


async def cmd_funnel_art(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not _is_admin(update):
        return
    if not context.args:
        await update.message.reply_text("Использование: /funnel_art <артикул продавца или nmId>")
        return
    await update.message.reply_text(article_history(" ".join(context.args), datetime.now(TZ).date()))


def register(app: Application) -> None:
    init_db()
    app.add_handler(CommandHandler("funnel", cmd_funnel))
    app.add_handler(CommandHandler("funnel_art", cmd_funnel_art))
