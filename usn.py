"""
УСН «Доходы» 6% для ИП: расчёт авансов по кварталам и напоминания о сроках.

Доход (база) — по отчёту реализации WB (finance-api): «Продажа» минус «Возврат», поле retailAmount
(«Вайлдберриз реализовал Товар (Пр)» — цена со скидкой продавца, до скидки WB за свой счёт; позиция
Минфина для агентской схемы). Не «к перечислению» (forPay): в нём уже вычтены комиссия WB, а скидка WB
и продажи за рубеж искажают сумму. Дни, которых ещё нет в отчёте, добираются из статистики продаж
(/supplier/sales, priceWithDisc) и помечаются как оценка.

Налог считается нарастающим итогом (1 кв., полугодие, 9 мес., год):
  налог = доход × ставка − взносы ИП (фиксированные + 1% с дохода свыше 300 000 ₽),
  аванс за квартал = налог нарастающим итогом − авансы предыдущих кварталов.
Взносы, введённые вручную в /tax («👤 Пенсионный фонд», «➕ Годовой 1%»), заменяют расчётные.

Настройки (Railway Variables, необязательно):
  USN_RATE=6               ставка, %
  USN_FIXED_CONTRIB=57390  фиксированные взносы ИП за год
  USN_EMPLOYEES=0          1 — есть работники (взносы уменьшают налог не более чем на 50%)
  USN_VAT_LIMIT=20000000   порог дохода для НДС (предупреждение)

Команды: /usn [год]; /usn_check [год] — сверка дохода по неделям: отчёты реализации vs статистика продаж. Напоминания: за 5 дней и за 1 день до сроков уведомления и уплаты.
"""
from __future__ import annotations

import asyncio
import logging
import os
import sqlite3
import time
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from telegram import Update
from telegram.ext import Application, CommandHandler, ContextTypes

import storage
import wb_stats
from finance import WBFinanceClient

log = logging.getLogger(__name__)

TZ = ZoneInfo("Asia/Yekaterinburg")
MSK = ZoneInfo("Europe/Moscow")
DB_PATH = storage.DB
REMIND_HOUR = 10   # по Екатеринбургу

FIXED_BY_YEAR = {2024: 49_500, 2025: 53_658, 2026: 57_390}     # фиксированные взносы ИП
ONE_PCT_CAP_BY_YEAR = {2024: 277_571, 2025: 300_888, 2026: 321_818}   # максимум взноса 1%
ONE_PCT_FREE = 300_000
QUARTER_NAMES = {1: "1 квартал", 2: "Полугодие", 3: "9 месяцев", 4: "Год"}
_cache: dict[int, tuple[float, dict]] = {}
CACHE_SECONDS = 3600
REPORT_LAG = timedelta(days=21)
AUTO_CHECK_KEY = "autocheck|v1"   # сверка и расчёт один раз после установки обновления


def _admin_id() -> int:
    try:
        return int(os.getenv("TELEGRAM_ADMIN_ID", "0") or 0)
    except ValueError:
        return 0


def _env_float(name: str, default: float) -> float:
    try:
        return float(str(os.getenv(name, "")).replace(",", ".").strip() or default)
    except ValueError:
        return default


def rate() -> float:
    return _env_float("USN_RATE", 6) / 100


def _rub(value: float) -> str:
    return f"{value:,.0f} ₽".replace(",", " ")


def _num(value) -> float:
    try:
        return float(str(value or 0).replace(",", "."))
    except (TypeError, ValueError):
        return 0.0


def _day(value) -> date | None:
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


# ---------------------------------------------------------------- сроки
def deadlines(year: int) -> list[tuple[date, str, int | None]]:
    """(дата, что сделать, квартал или None) — без переноса с выходных."""
    out = []
    for q, month in ((1, 4), (2, 7), (3, 10)):
        out.append((date(year, month, 25), f"Уведомление об авансе УСН за {q} кв.", None))
        out.append((date(year, month, 28), f"Уплата аванса УСН за {q} кв.", q))
    out.append((date(year, 12, 28), f"Фиксированные взносы ИП за {year} год", None))
    out.append((date(year + 1, 4, 25), f"Декларация УСН за {year} год", None))
    out.append((date(year + 1, 4, 28), f"Уплата налога УСН за {year} год", 4))
    out.append((date(year + 1, 7, 1), f"Взнос 1% с дохода свыше 300 000 ₽ за {year} год", None))
    return out


# ---------------------------------------------------------------- доход: отчёты WB помесячно в базе
# Отчёт за весь год — десятки тысяч строк (хранение по дням), WB не успевает его отдать.
# Поэтому грузим по месяцам (1 запрос в минуту) и храним строки продаж/возвратов в базе:
# закрытые месяцы больше не запрашиваются, обновляются только последние.
FINAL_AFTER = timedelta(days=12)    # все еженедельные отчёты за месяц приходят в течение ~12 дней
REFRESH_SECONDS = 1800              # незакрытый месяц не перезапрашиваем чаще раза в 30 мин
_sync_lock = asyncio.Lock()


def _db() -> sqlite3.Connection:
    c = sqlite3.connect(DB_PATH)
    c.execute("CREATE TABLE IF NOT EXISTS usn_chunks(chunk TEXT PRIMARY KEY, fetched_at REAL, final INTEGER)")
    c.execute("""CREATE TABLE IF NOT EXISTS usn_rows(row_key TEXT PRIMARY KEY, chunk TEXT, day TEXT,
                 op TEXT, amount REAL, qty REAL, report TEXT)""")
    return c


async def _finance_rows(start: date, end: date) -> list[dict]:
    errors = []
    for name in ("WB_FINANCE_TOKEN", "WB_API_TOKEN_ALL"):
        token = os.getenv(name, "").strip()
        if not token:
            continue
        try:
            return await WBFinanceClient(token).get_sales_report(start, end)
        except Exception as exc:
            if "слишком много запросов" in str(exc):   # лимит общий для всех токенов продавца
                raise RuntimeError("WB ограничивает отчёт: 1 запрос в минуту. Повторите через пару минут.")
            errors.append(f"{name}: {str(exc)[:120]}")
    raise RuntimeError("нет доступа к отчёту реализации WB (" + "; ".join(errors or ["токен не задан"]) + ")")


def _report_id(row: dict) -> str:
    for key, value in row.items():
        if key.lower().replace("_", "") in ("realizationreportid", "reportid") and value:
            return str(value)
    return ""


def _row_key(row: dict, op: str, day: date, amount: float) -> str:
    """Уникальный ключ строки отчёта — одна строка не посчитается дважды, если попала в два месяца."""
    for key, value in row.items():
        if key.lower().replace("_", "") in ("rrdid", "rrid") and value:
            return f"rrd:{value}"
    return "|".join(str(x) for x in (_report_id(row), row.get("srid") or row.get("saleId") or row.get("nmId"),
                                     op, day.isoformat(), amount, row.get("barcode") or ""))


def _months(first: date, last: date) -> list[tuple[date, date]]:
    out, cur = [], first.replace(day=1)
    while cur <= last:
        nxt = (cur.replace(day=28) + timedelta(days=4)).replace(day=1)
        out.append((cur, nxt - timedelta(days=1)))
        cur = nxt
    return out


async def sync(year: int, progress=None) -> None:
    """Догружает в базу месяцы отчёта реализации, нужные для года (включая январь следующего)."""
    today = datetime.now(MSK).date()
    fetch_end = min(date(year, 12, 31) + REPORT_LAG, today)   # продажи конца декабря — в январских отчётах
    async with _sync_lock:
        with _db() as c:
            known = {k: (t, f) for k, t, f in c.execute("SELECT chunk, fetched_at, final FROM usn_chunks")}
        todo = []
        for first, last in _months(date(year, 1, 1), fetch_end):
            fetched_at, final = known.get(first.strftime("%Y-%m"), (0, 0))
            if not final and time.time() - (fetched_at or 0) > REFRESH_SECONDS:
                todo.append((first, last))
        for i, (first, last) in enumerate(todo, 1):
            if progress:
                await progress(i, len(todo), first)
            rows = await _finance_rows(first, min(last, today))
            chunk = first.strftime("%Y-%m")
            items = []
            for row in rows:
                op = str(row.get("sellerOperName") or row.get("supplierOperName") or row.get("docTypeName") or "")
                if op not in ("Продажа", "Возврат"):
                    continue
                day = _day(row.get("saleDt") or row.get("rrDt") or row.get("createDate"))
                if not day:
                    continue
                amount = abs(_num(row.get("retailAmount")))
                qty = abs(_num(row.get("quantity"))) or 1
                items.append((_row_key(row, op, day, amount), chunk, day.isoformat(), op, amount, qty,
                              _report_id(row)))
            with _db() as c:
                c.execute("DELETE FROM usn_rows WHERE chunk=?", (chunk,))
                c.executemany("INSERT OR REPLACE INTO usn_rows VALUES(?,?,?,?,?,?,?)", items)
                c.execute("INSERT INTO usn_chunks VALUES(?,?,?) ON CONFLICT(chunk) DO UPDATE SET "
                          "fetched_at=excluded.fetched_at, final=excluded.final",
                          (chunk, time.time(), int(today >= last + FINAL_AFTER)))


def _unique_sales(sales: list[dict]) -> list[dict]:
    """Статистика WB (flag=0) отдаёт продажу заново при каждом её изменении — оставляем последнюю версию."""
    latest: dict[str, dict] = {}
    for sale in sales:
        key = str(sale.get("saleID") or "") + "|" + str(sale.get("srid") or "")
        old = latest.get(key)
        if old is None or str(sale.get("lastChangeDate") or "") >= str(old.get("lastChangeDate") or ""):
            latest[key] = sale
    return list(latest.values())


def closed_quarters(year: int, today: date | None = None) -> int:
    """Сколько кварталов года уже завершено — незавершённый квартал не считаем."""
    today = today or datetime.now(MSK).date()
    ends = (date(year, 3, 31), date(year, 6, 30), date(year, 9, 30), date(year, 12, 31))
    return sum(1 for end in ends if end < today)


def quarter_end(year: int, q: int) -> date:
    return (date(year, 3, 31), date(year, 6, 30), date(year, 9, 30), date(year, 12, 31))[q - 1]


def report_rows(year: int) -> list[tuple[date, str, float, float, str]]:
    """Продажи/возвраты года из базы: (день продажи, операция, сумма, кол-во, № отчёта)."""
    with _db() as c:
        rows = c.execute("SELECT day, op, amount, qty, report FROM usn_rows WHERE day BETWEEN ? AND ?",
                         (f"{year}-01-01", f"{year}-12-31")).fetchall()
    return [(date.fromisoformat(d), op, a, q, r) for d, op, a, q, r in rows]


async def income_by_day(year: int, progress=None) -> tuple[dict[date, float], dict[date, float], date | None]:
    """Доход по дням завершённых кварталов: (по отчёту реализации, оценка по продажам, последний день отчёта)."""
    closed = closed_quarters(year)
    if not closed:
        return {}, {}, None
    await sync(year, progress)
    start, end = date(year, 1, 1), quarter_end(year, closed)
    report: dict[date, float] = {}
    covered: date | None = None
    for day, op, amount, _, _ in report_rows(year):
        if day > end:
            continue
        report[day] = report.get(day, 0.0) + (amount if op == "Продажа" else -amount)
        covered = max(covered, day) if covered else day

    estimate: dict[date, float] = {}
    gap_from = (covered + timedelta(days=1)) if covered else start
    if gap_from <= end and (end - gap_from).days <= 60:
        since = datetime.combine(gap_from, datetime.min.time(), MSK)
        for sale in _unique_sales(await wb_stats.get("sales", since, flag=0)):
            sid = str(sale.get("saleID") or "")
            day = _day(sale.get("date"))
            if sid[:1] not in ("S", "R") or not day or day < gap_from or day > end:
                continue
            amount = abs(_num(sale.get("priceWithDisc")))
            estimate[day] = estimate.get(day, 0.0) + (amount if sid[:1] == "S" else -amount)
    return report, estimate, covered


# ---------------------------------------------------------------- сверка
CHECK_WEEKS = 12      # статистика продаж WB хранит ~90 дней


async def weekly_check(year: int, progress=None) -> list[dict]:
    """По неделям (пн–вс, дата продажи): отчёт реализации vs статистика продаж WB."""
    closed = closed_quarters(year)
    if not closed:
        return []
    await sync(year, progress)
    today = datetime.now(MSK).date()
    start, end = date(year, 1, 1), quarter_end(year, closed)
    weeks: dict[date, dict] = {}

    def week(day: date) -> dict:
        monday = day - timedelta(days=day.weekday())
        return weeks.setdefault(monday, {"monday": monday, "sale": 0.0, "ret": 0.0, "n_sale": 0, "n_ret": 0,
                                         "reports": set(), "stats": None, "by_q": {},
                                         "st_sale": 0, "st_ret": 0})

    for day, op, amount, qty, report in report_rows(year):
        if day > end:
            continue
        w = week(day)
        q = (day.month - 1) // 3 + 1
        w["by_q"][q] = w["by_q"].get(q, 0.0) + (amount if op == "Продажа" else -amount)
        if op == "Продажа":
            w["sale"] += amount
            w["n_sale"] += qty
        else:
            w["ret"] += amount
            w["n_ret"] += qty
        if report:
            w["reports"].add(report)

    window = max(start, today - timedelta(days=today.weekday() + 7 * (CHECK_WEEKS - 1)))
    try:
        sales = _unique_sales(await wb_stats.get("sales", datetime.combine(window, datetime.min.time(), MSK), flag=0))
    except Exception as exc:
        log.warning("USN check: statistics unavailable: %s", exc)
        sales = []
    for sale in sales:
        sid = str(sale.get("saleID") or "")
        day = _day(sale.get("date"))
        if sid[:1] not in ("S", "R") or not day or day < window or day > end:
            continue
        w = week(day)
        amount = abs(_num(sale.get("priceWithDisc")))
        w["stats"] = (w["stats"] or 0.0) + (amount if sid[:1] == "S" else -amount)
        w["st_sale" if sid[:1] == "S" else "st_ret"] += 1
    return [weeks[k] for k in sorted(weeks)]


def build_check(year: int, weeks: list[dict]) -> str:
    closed = closed_quarters(year)
    if not closed:
        return f"🔎 Сверка дохода УСН — {year}\n\n⏳ 1 квартал ещё не завершён — сверять пока нечего."
    lines = [f"🔎 Сверка дохода УСН — {year}",
             f"Завершённые кварталы (1–{closed}, по {quarter_end(year, closed).strftime('%d.%m')}), "
             "отчёты реализации WB по неделям (дата продажи):", ""]
    quarters: dict[int, float] = {}
    bad = 0
    for w in weeks:
        net = w["sale"] - w["ret"]
        for q, amount in w["by_q"].items():   # квартал — по дню продажи, неделя может быть на стыке
            quarters[q] = quarters.get(q, 0.0) + amount
        sunday = w["monday"] + timedelta(days=6)
        head = f"{w['monday'].strftime('%d.%m')}–{sunday.strftime('%d.%m')}"
        if w["reports"]:
            head += " · отчёт №" + ", ".join(sorted(w["reports"]))
        line = f"<b>{head}</b>"
        if w["sale"] or w["ret"]:
            line += (f"\n   Продажа {_rub(w['sale'])} ({w['n_sale']:g} шт.) − возврат {_rub(w['ret'])} "
                     f"({w['n_ret']:g} шт.) = <b>{_rub(net)}</b>")
        if w["stats"] is not None:
            diff = net - w["stats"]
            ok = abs(diff) <= max(500.0, abs(w["stats"]) * 0.02)
            if not w["sale"] and not w["ret"]:
                line += f"\n   ⏳ В отчёт ещё не вошло, по статистике {_rub(w['stats'])}"
            else:
                line += (f"\n   {'✅' if ok else '⚠️'} Статистика продаж: {_rub(w['stats'])} "
                         f"({w['st_sale']} шт. − {w['st_ret']} шт.)")
                if not ok:
                    bad += 1
                    line += f" (разница {_rub(diff)})"
        lines += [line, ""]
    lines.append("Итого по отчётам (продажа − возврат):")
    for q in sorted(quarters):
        lines.append(f"   {q} квартал: {_rub(quarters[q])}")
    total_label = "Год" if closed == 4 else f"Итого за 1–{closed} кв."
    lines.append(f"   {total_label}: <b>{_rub(sum(quarters.values()))}</b>")
    checked = sum(1 for w in weeks if w["stats"] is not None and (w["sale"] or w["ret"]))
    if not checked:
        lines += ["", "ℹ️ Статистика продаж для сравнения недоступна — сверьте суммы с кабинетом: "
                  "Финансы → Еженедельные отчёты → «Продажа»."]
        return "\n".join(lines)
    lines += ["", f"✅ Совпадают со статистикой продаж: {checked} нед. (статистика есть за последние {CHECK_WEEKS} нед.)." if not bad else
              f"⚠️ Расхождений: {bad}. Обычно это продажи на стыке недель или корректировки WB — "
              "сравните эти недели с кабинетом: Финансы → Еженедельные отчёты → «Продажа»."]
    return "\n".join(lines)


TASK_TIMEOUT = 1800      # первая загрузка года — ~1 мин на месяц (лимит WB), но не дольше 30 минут
_running: set[str] = set()


def _busy(key: str) -> bool:
    if key in _running:
        return True
    _running.add(key)
    return False


def _error_text(exc: Exception) -> str:
    if isinstance(exc, asyncio.TimeoutError):
        return ("WB не ответил за 30 минут (лимит отчётов — 1 запрос в минуту). "
                "Загруженные месяцы сохранены — повторите, продолжу с места остановки.")
    return str(exc)


def _progress(msg, title: str):
    """Показывает в сообщении, какой месяц отчёта сейчас загружается."""
    async def show(i: int, n: int, month: date) -> None:
        try:
            await msg.edit_text(f"{title}\n📥 Загружаю отчёт WB за {month.strftime('%m.%Y')} ({i} из {n}). "
                                "WB даёт 1 запрос в минуту — первый раз долго, дальше быстро. Бот пока работает.")
        except Exception:
            pass
    return show


async def send_check(bot, chat_id: int, year: int) -> bool:
    if _busy(f"check{year}"):
        await bot.send_message(chat_id, "⏳ Сверка уже идёт — результат придёт сюда.")
        return False
    try:
        return await _send_check(bot, chat_id, year)
    finally:
        _running.discard(f"check{year}")


async def _send_check(bot, chat_id: int, year: int) -> bool:
    title = f"🔎 Сверяю доход за {year}: отчёты WB vs статистика..."
    msg = await bot.send_message(chat_id, title + " (бот пока работает)")
    try:
        weeks = await asyncio.wait_for(weekly_check(year, _progress(msg, title)), TASK_TIMEOUT)
        text = build_check(year, weeks)
        await msg.delete()
        chunk = ""
        for block in text.split("\n\n"):   # не разрываем неделю между сообщениями
            if chunk and len(chunk) + len(block) > 3800:
                await bot.send_message(chat_id, chunk, parse_mode="HTML")
                chunk = ""
            chunk += ("\n\n" if chunk else "") + block
        if chunk:
            await bot.send_message(chat_id, chunk, parse_mode="HTML")
        return True
    except Exception as exc:
        log.exception("USN check failed")
        await msg.edit_text(f"❌ Сверка УСН: {_error_text(exc)}")
        return False


# ---------------------------------------------------------------- расчёт
def manual_payments(year: int) -> dict[tuple[str, int], float]:
    try:
        with sqlite3.connect(DB_PATH) as c:
            rows = c.execute("SELECT period_type, period_no, amount FROM tax_payments WHERE year=?",
                             (int(year),)).fetchall()
    except sqlite3.Error:
        return {}
    return {(str(t), int(n)): float(a) for t, n, a in rows}


def calculate(year: int, by_quarter: dict[int, float], manual: dict | None = None) -> dict:
    """Нарастающий итог по кварталам. by_quarter — доход каждого квартала (не накопленный)."""
    manual = manual or {}
    r = rate()
    fixed = manual.get(("pension", 0)) or _env_float("USN_FIXED_CONTRIB", FIXED_BY_YEAR.get(year, 57_390))
    cap = ONE_PCT_CAP_BY_YEAR.get(year, max(ONE_PCT_CAP_BY_YEAR.values()))
    employees = os.getenv("USN_EMPLOYEES", "0").strip() in ("1", "true", "yes", "да")
    rows, cum_income, paid_before = [], 0.0, 0.0
    for q in range(1, 5):
        cum_income += by_quarter.get(q, 0.0)
        tax = max(0.0, cum_income) * r
        one_pct = manual.get(("annual_1", 0)) or min(cap, max(0.0, cum_income - ONE_PCT_FREE) * 0.01)
        contrib = fixed + one_pct
        reduce = min(contrib, tax * 0.5) if employees else min(contrib, tax)
        due_cum = tax - reduce
        advance = max(0.0, due_cum - paid_before)
        rows.append({"q": q, "income": by_quarter.get(q, 0.0), "cum_income": cum_income, "tax": tax,
                     "contrib": contrib, "one_pct": one_pct, "reduce": reduce, "due_cum": due_cum,
                     "advance": advance, "paid": manual.get(("quarter", q), 0.0)})
        paid_before += advance
    return {"year": year, "rate": r, "fixed": fixed, "rows": rows, "employees": employees}


async def year_data(year: int, fresh: bool = False, progress=None) -> dict:
    hit = _cache.get(year)
    if hit and not fresh and time.time() - hit[0] < CACHE_SECONDS:
        return hit[1]
    report, estimate, covered = await income_by_day(year, progress)
    by_quarter: dict[int, float] = {}
    for day, amount in list(report.items()) + list(estimate.items()):
        q = (day.month - 1) // 3 + 1
        by_quarter[q] = by_quarter.get(q, 0.0) + amount
    data = calculate(year, by_quarter, manual_payments(year))
    data.update(covered=covered, estimate=sum(estimate.values()), estimate_from=min(estimate) if estimate else None,
                closed=closed_quarters(year))
    _cache[year] = (time.time(), data)
    return data


def build_report(data: dict, today: date | None = None) -> str:
    today = today or datetime.now(TZ).date()
    year = data["year"]
    pct = f"{data['rate'] * 100:g}%"
    lines = [f"🧾 УСН «Доходы» {pct} — {year}", ""]
    due_dates = {q: d for d, _, q in deadlines(year) if q}
    closed = data.get("closed", 4)
    for row in data["rows"]:
        q = row["q"]
        if q > closed:
            break
        head = f"{q}️⃣ {q} квартал"
        lines += [
            f"<b>{head}</b>",
            f"   Доход: {_rub(row['income'])} · с начала года {_rub(row['cum_income'])}",
            f"   Налог {pct} ({QUARTER_NAMES[q].lower()}): {_rub(row['tax'])} − взносы {_rub(row['reduce'])}",
        ]
        label = "К уплате за год" if q == 4 else "Аванс к уплате"
        status = ""
        if row["paid"]:
            status = " ✅ оплачено" if row["paid"] + 1 >= row["advance"] else f" (внесено {_rub(row['paid'])})"
        lines.append(f"   💰 {label}: <b>{_rub(row['advance'])}</b> до {due_dates[q].strftime('%d.%m.%Y')}{status}")
        lines.append("")
    if closed < 4:
        lines += [f"⏳ {closed + 1} квартал ещё не завершён — посчитаю после "
                  f"{quarter_end(year, closed + 1).strftime('%d.%m.%Y')}.", ""]
    if not closed:
        return "\n".join(lines)
    last = data["rows"][closed - 1]
    lines += [
        f"👤 Взносы ИП: фиксированные {_rub(data['fixed'])} (до 28.12), "
        f"1% {_rub(last['one_pct'])} (до 01.07.{year + 1})",
    ]
    vat_limit = _env_float("USN_VAT_LIMIT", 20_000_000)
    if last["cum_income"] >= vat_limit * 0.8:
        lines.append(f"⚠️ Доход {_rub(last['cum_income'])} — близко к порогу НДС {_rub(vat_limit)}. "
                     "Проверьте с бухгалтером.")
    upcoming = [(d, what) for d, what, _ in deadlines(year) + deadlines(year - 1) if 0 <= (d - today).days <= 45]
    if upcoming:
        lines += ["", "📅 Ближайшие сроки:"]
        lines += [f"   {d.strftime('%d.%m.%Y')} — {what}" for d, what in sorted(upcoming)]
    notes = ["", "ℹ️ Доход: продажи − возвраты по отчёту реализации WB"]
    if data.get("covered"):
        notes[-1] += f" (по {data['covered'].strftime('%d.%m')})"
    if data.get("estimate"):
        notes.append(f"   + оценка по продажам с {data['estimate_from'].strftime('%d.%m')}: {_rub(data['estimate'])}")
    notes.append("   Если срок выпадает на выходной — переносится на следующий рабочий день.")
    notes.append("   Оплаченное отметьте в /tax → квартал. Расчёт ориентировочный — сверяйте с бухгалтером.")
    return "\n".join(lines + notes)


# ---------------------------------------------------------------- команды и напоминания
async def send_report(bot, chat_id: int, year: int) -> bool:
    if _busy(f"usn{year}"):
        await bot.send_message(chat_id, "⏳ Расчёт УСН уже идёт — результат придёт сюда.")
        return False
    try:
        return await _send_report(bot, chat_id, year)
    finally:
        _running.discard(f"usn{year}")


async def _send_report(bot, chat_id: int, year: int) -> bool:
    title = f"🧾 Считаю УСН за {year}..."
    msg = await bot.send_message(chat_id, title + " (бот пока работает)")
    try:
        data = await asyncio.wait_for(year_data(year, fresh=True, progress=_progress(msg, title)), TASK_TIMEOUT)
        await msg.edit_text(build_report(data), parse_mode="HTML")
        return True
    except Exception as exc:
        log.exception("USN report failed")
        await msg.edit_text(f"❌ УСН: {_error_text(exc)}")
        return False


async def cmd_usn(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.effective_user or update.effective_user.id != _admin_id():
        return
    year = datetime.now(TZ).year
    if context.args and context.args[0].isdigit():
        year = int(context.args[0])
    # в фоне: пока WB отвечает, бот принимает другие команды
    context.application.create_task(send_report(context.bot, update.effective_chat.id, year))


async def cmd_usn_check(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.effective_user or update.effective_user.id != _admin_id():
        return
    year = datetime.now(TZ).year
    if context.args and context.args[0].isdigit():
        year = int(context.args[0])
    context.application.create_task(send_check(context.bot, update.effective_chat.id, year))


def _sent(key: str) -> bool:
    with sqlite3.connect(DB_PATH) as c:
        c.execute("CREATE TABLE IF NOT EXISTS usn_reminders(key TEXT PRIMARY KEY, sent_at TEXT)")
        return c.execute("SELECT 1 FROM usn_reminders WHERE key=?", (key,)).fetchone() is not None


def _mark(key: str) -> None:
    with sqlite3.connect(DB_PATH) as c:
        c.execute("INSERT OR IGNORE INTO usn_reminders VALUES(?,?)", (key, datetime.now(TZ).isoformat()))


async def remind(bot, today: date) -> None:
    for d, what, q in deadlines(today.year) + deadlines(today.year - 1):
        left = (d - today).days
        if left not in (5, 1):
            continue
        key = f"{d.isoformat()}|{what}|{left}"
        if _sent(key):
            continue
        text = f"⏰ Через {left} {'день' if left == 1 else 'дней'}, {d.strftime('%d.%m.%Y')}: {what.rstrip('.')}."
        if q:
            try:
                data = await year_data(d.year if q < 4 else d.year - 1)
                row = data["rows"][q - 1]
                text += f"\n💰 Сумма: {_rub(row['advance'])}"
                if row["paid"] + 1 >= row["advance"] > 0:
                    text += " — уже отмечено как оплачено ✅"
            except Exception as exc:
                text += f"\n(сумму не удалось рассчитать: {str(exc)[:100]})"
        await bot.send_message(_admin_id(), text + "\nПодробно: /usn")
        _mark(key)


async def remind_loop(app: Application) -> None:
    while True:
        now = datetime.now(TZ)
        target = now.replace(hour=REMIND_HOUR, minute=0, second=0, microsecond=0)
        if target <= now:
            target += timedelta(days=1)
        await asyncio.sleep((target - now).total_seconds())
        try:
            await remind(app.bot, datetime.now(TZ).date())
        except Exception:
            log.exception("USN reminder failed")


async def auto_check(app: Application) -> None:
    """Один раз после обновления: сама присылает сверку и расчёт за текущий год."""
    await asyncio.sleep(240)   # после старта статистику уже запрашивают выкупы и воронка
    if _sent(AUTO_CHECK_KEY):
        return
    year = datetime.now(TZ).year
    try:
        ok = await send_check(app.bot, _admin_id(), year)
        ok = await send_report(app.bot, _admin_id(), year) and ok
    except Exception:
        log.exception("USN auto check failed")
        return
    if ok:   # при ошибке повторим после следующего запуска
        _mark(AUTO_CHECK_KEY)


def start(app: Application) -> None:
    app.create_task(remind_loop(app))
    app.create_task(auto_check(app))


def register(app: Application) -> None:
    app.add_handler(CommandHandler("usn", cmd_usn))
    app.add_handler(CommandHandler("usn_check", cmd_usn_check))
