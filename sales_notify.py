"""
Уведомления о каждом выкупе (и возврате) — как о заказах.

Каждые SALES_POLL_MINUTES (по умолчанию 10) бот берёт новые записи из статистики WB
(/supplier/sales, flag=0 по lastChangeDate) и присылает, как FBS-заказы, одно сообщение со списком
новых выкупов (saleID «S…», «Выкуп №N» — номер за день) и возвратов («R…»). При первом запуске старые продажи не присылаются — только новые.
Каждая продажа присылается один раз (saleID хранится в базе).

Команда: /buyouts — статус и итог за сегодня, /buyouts on | off — включить/выключить.
"""
from __future__ import annotations

import asyncio
import logging
import os
import sqlite3
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from telegram import Update
from telegram.ext import Application, CommandHandler, ContextTypes

import wb_stats
from storage import DATA_DIR

log = logging.getLogger(__name__)

TZ = ZoneInfo("Asia/Yekaterinburg")
DB_PATH = os.path.join(DATA_DIR, "sales.db")
OFF_FLAG = os.path.join(DATA_DIR, "buyouts_off")
POLL_MINUTES = max(5, int(os.getenv("SALES_POLL_MINUTES", "10") or 10))
OVERLAP = timedelta(minutes=30)   # WB дописывает записи с опозданием — берём с запасом


def _admin_id() -> int:
    try:
        return int(os.getenv("TELEGRAM_ADMIN_ID", "0") or 0)
    except ValueError:
        return 0


def enabled() -> bool:
    return not os.path.exists(OFF_FLAG)


# ---------------------------------------------------------------- база
def init_db() -> None:
    with sqlite3.connect(DB_PATH) as c:
        c.execute("""CREATE TABLE IF NOT EXISTS seen_sales(
            sale_id TEXT PRIMARY KEY, day TEXT, kind TEXT, nm_id TEXT, article TEXT,
            price REAL, for_pay REAL, created_at TEXT)""")
        c.execute("CREATE TABLE IF NOT EXISTS state(key TEXT PRIMARY KEY, value TEXT)")


def _get_state(key: str) -> str | None:
    with sqlite3.connect(DB_PATH) as c:
        row = c.execute("SELECT value FROM state WHERE key=?", (key,)).fetchone()
    return row[0] if row else None


def _set_state(key: str, value: str) -> None:
    with sqlite3.connect(DB_PATH) as c:
        c.execute("INSERT INTO state(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                  (key, value))


def _is_seen(sale_id: str) -> bool:
    with sqlite3.connect(DB_PATH) as c:
        return c.execute("SELECT 1 FROM seen_sales WHERE sale_id=?", (sale_id,)).fetchone() is not None


def _mark(sale: dict, kind: str, day: str) -> None:
    with sqlite3.connect(DB_PATH) as c:
        c.execute("INSERT OR IGNORE INTO seen_sales VALUES(?,?,?,?,?,?,?,?)",
                  (sale["saleID"], day, kind, str(sale.get("nmId") or ""), str(sale.get("supplierArticle") or ""),
                   _num(sale.get("finishedPrice") or sale.get("priceWithDisc")), _num(sale.get("forPay")),
                   datetime.now(TZ).isoformat()))


def day_totals(day: str) -> dict:
    with sqlite3.connect(DB_PATH) as c:
        rows = c.execute("SELECT kind, COUNT(*), COALESCE(SUM(price),0), COALESCE(SUM(for_pay),0) "
                         "FROM seen_sales WHERE day=? GROUP BY kind", (day,)).fetchall()
    out = {"S": (0, 0.0, 0.0), "R": (0, 0.0, 0.0)}
    for kind, n, price, for_pay in rows:
        out[kind] = (n, price, for_pay)
    return out


# ---------------------------------------------------------------- форматирование
def _num(value) -> float:
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


def _rub(value: float) -> str:
    return f"{value:,.0f} ₽".replace(",", " ")


def _kind(sale: dict) -> str | None:
    sid = str(sale.get("saleID") or "")
    return sid[:1] if sid[:1] in ("S", "R") else None


def totals_line(day: str) -> str:
    t = day_totals(day)
    s_n, s_price, _ = t["S"]
    r_n, _, _ = t["R"]
    line = f"📊 Сегодня: выкупов {s_n} на {_rub(s_price)}"
    return line + (f", возвратов {r_n}" if r_n else "")


# ---------------------------------------------------------------- опрос
async def poll(bot) -> int:
    """Проверяет новые продажи, присылает уведомления. Возвращает число новых."""
    now = datetime.now(TZ)
    checkpoint = _get_state("last_change")
    if checkpoint is None:   # первый запуск: старое не присылаем
        _set_state("last_change", now.isoformat())
        return 0
    since = datetime.fromisoformat(checkpoint) - OVERLAP
    sales = await wb_stats.get("sales", since)

    fresh, newest = [], datetime.fromisoformat(checkpoint)
    for sale in sales:
        kind = _kind(sale)
        changed = wb_stats.parse_time(sale.get("lastChangeDate"))
        if changed and changed > newest:
            newest = changed
        if not kind or _is_seen(sale["saleID"]):
            continue
        when = wb_stats.parse_time(sale.get("date")) or changed
        if when and when < datetime.fromisoformat(checkpoint) - timedelta(days=3):
            continue   # старые записи, изменённые задним числом
        fresh.append((sale, kind, (when or now).astimezone(TZ).date().isoformat()))

    for sale, kind, day in fresh:
        _mark(sale, kind, day)
    _set_state("last_change", newest.isoformat())
    if not fresh or not enabled():
        return len(fresh)

    await _send(bot, build_message(fresh, now.date().isoformat()))
    return len(fresh)


def build_message(fresh: list[tuple[dict, str, str]], today: str) -> str:
    """Как у FBS-заказов: список с номером выкупа за день (Выкуп №1, №2 …)."""
    fresh = sorted(fresh, key=lambda x: str(x[0].get("date") or ""))
    n_s = sum(1 for _, k, _ in fresh if k == "S")
    n_r = len(fresh) - n_s
    # номер выкупа за день = сколько выкупов этого дня уже было до него
    with sqlite3.connect(DB_PATH) as c:
        totals = {d: n for d, n in c.execute(
            "SELECT day, COUNT(*) FROM seen_sales WHERE kind='S' GROUP BY day")}
    before = {d: totals.get(d, 0) - sum(1 for _, k, dd in fresh if k == "S" and dd == d)
              for d in {dd for _, _, dd in fresh}}
    head = []
    if n_s:
        head.append(f"💰 Новые выкупы: {n_s}")
    if n_r:
        head.append(f"↩️ Возвраты: {n_r}")
    lines = [" · ".join(head), ""]
    for sale, kind, day in fresh:
        when = wb_stats.parse_time(sale.get("date"))
        stamp = when.astimezone(TZ).strftime("%Y-%m-%d %H:%M") if when else day
        size = str(sale.get("techSize") or "").strip()
        art = (sale.get("supplierArticle") or "—") + (f" р.{size}" if size and size != "0" else "")
        price = _rub(abs(_num(sale.get("finishedPrice") or sale.get("priceWithDisc"))))
        if kind == "S":
            before[day] += 1
            lines.append(f"• Выкуп №{before[day]} — {art} — {price} — {stamp}")
        else:
            lines.append(f"• Возврат — {art} — {price} — {stamp}")
    lines += ["", totals_line(today)]
    return "\n".join(lines)


async def _send(bot, text: str) -> None:
    for i in range(0, len(text), 3900):
        await bot.send_message(_admin_id(), text[i:i + 3900])


async def poll_loop(app: Application) -> None:
    await asyncio.sleep(90)   # не мешаем старту и другим запросам статистики
    warned = False
    while True:
        try:
            await poll(app.bot)
            warned = False
        except Exception as exc:
            log.exception("Sales poll failed")
            if not warned and "Статистика" in str(exc):
                warned = True
                try:
                    await app.bot.send_message(_admin_id(), f"⚠️ Уведомления о выкупах: {exc}")
                except Exception:
                    pass
        await asyncio.sleep(POLL_MINUTES * 60)


def start(app: Application) -> None:
    app.create_task(poll_loop(app))


async def cmd_buyouts(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.effective_user or update.effective_user.id != _admin_id():
        return
    arg = context.args[0].lower() if context.args else ""
    if arg in ("on", "вкл"):
        if os.path.exists(OFF_FLAG):
            os.remove(OFF_FLAG)
    elif arg in ("off", "выкл"):
        open(OFF_FLAG, "w").close()
    state = "включены" if enabled() else "выключены"
    await update.message.reply_text(
        f"💰 Уведомления о выкупах {state} (проверка каждые {POLL_MINUTES} мин).\n"
        f"{totals_line(datetime.now(TZ).date().isoformat())}\n/buyouts on · /buyouts off")


def register(app: Application) -> None:
    init_db()
    app.add_handler(CommandHandler("buyouts", cmd_buyouts))
