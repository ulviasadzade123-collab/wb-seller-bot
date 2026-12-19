"""
Риски: штрафы и удержания WB, возвраты, отмены заказов.

Мгновенно (если включено, /risks on | off):
  • каждая новая отмена заказа — списком, как выкупы (проверка каждые RISK_POLL_MINUTES, по умолчанию 30);
  • каждый новый штраф / удержание из отчёта реализации WB — каждый день в 10:00, подробно: товар, артикул,
    размер, причина, сумма, даты заказа и продажи, склад, сборочное задание, стикер, № отчёта и что делать.
    Берутся и еженедельные, и ежедневные отчёты WB; один и тот же штраф из обоих приходит один раз.
  Возвраты уже приходят в уведомлениях о выкупах (sales_notify).
Каждый день в 10:00 (Екатеринбург) и по /risks [дней, до 45] — отчёт за 30 дней с прошлым периодом:
  % отмен, % возвратов, штрафы по причинам и «рискованные» артикулы.
При первом запуске старые отмены и штрафы не присылаются — только новые.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import sqlite3
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from telegram import Update
from telegram.ext import Application, CommandHandler, ContextTypes

import voice
import wb_stats
from finance import WBFinanceClient
from storage import DATA_DIR

log = logging.getLogger(__name__)

TZ = ZoneInfo("Asia/Yekaterinburg")
MSK = ZoneInfo("Europe/Moscow")
DB_PATH = os.path.join(DATA_DIR, "risks.db")
OFF_FLAG = os.path.join(DATA_DIR, "risks_off")
POLL_MINUTES = max(15, int(os.getenv("RISK_POLL_MINUTES", "30") or 30))
REPORT_HOUR = 10
OVERLAP = timedelta(hours=2)
PENALTY_DAYS = 35                 # отчёты реализации приходят раз в неделю — смотрим с запасом
DAILY_DAYS = 7                    # ежедневные отчёты — за последнюю неделю
RETURN_ALERT = 0.10               # артикул рискованный: возвратов ≥ 10% от выкупов
CANCEL_ALERT = 0.20               # или отмен ≥ 20% от заказов
MIN_COUNT = 3                     # и хотя бы 3 случая
# Удержания за рекламу и подписки — плановые расходы, не риск: их не показываем.
PLANNED_DEDUCTIONS = ("продвижен", "реклам", "джем", "подписк", "аналитик")


def _admin_id() -> int:
    try:
        return int(os.getenv("TELEGRAM_ADMIN_ID", "0") or 0)
    except ValueError:
        return 0


def enabled() -> bool:
    return not os.path.exists(OFF_FLAG)


# ---------------------------------------------------------------- база
def _db() -> sqlite3.Connection:
    c = sqlite3.connect(DB_PATH)
    c.execute("""CREATE TABLE IF NOT EXISTS seen_cancels(
        srid TEXT PRIMARY KEY, day TEXT, article TEXT, price REAL, created_at TEXT)""")
    c.execute("""CREATE TABLE IF NOT EXISTS penalties(
        key TEXT PRIMARY KEY, day TEXT, article TEXT, kind TEXT, reason TEXT, amount REAL, created_at TEXT)""")
    c.execute("CREATE TABLE IF NOT EXISTS state(key TEXT PRIMARY KEY, value TEXT)")
    if "details" not in {r[1] for r in c.execute("PRAGMA table_info(penalties)")}:
        c.execute("ALTER TABLE penalties ADD COLUMN details TEXT")
    return c


def _get_state(key: str) -> str | None:
    with _db() as c:
        row = c.execute("SELECT value FROM state WHERE key=?", (key,)).fetchone()
    return row[0] if row else None


def _set_state(key: str, value: str) -> None:
    with _db() as c:
        c.execute("INSERT INTO state VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))


# ---------------------------------------------------------------- помощники
def _num(value) -> float:
    try:
        return float(str(value or 0).replace(",", "."))
    except (TypeError, ValueError):
        return 0.0


def _rub(value: float) -> str:
    return f"{value:,.0f} ₽".replace(",", " ")


def _pct(part: float, whole: float) -> str:
    return f"{part / whole * 100:.1f}%" if whole else "—"


def _day(value) -> date | None:
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


def _local(value) -> datetime | None:
    t = wb_stats.parse_time(value)
    return t.astimezone(TZ) if t else None


def _article(item: dict) -> str:
    art = str(item.get("supplierArticle") or item.get("saName") or item.get("vendorCode") or "").strip()
    size = str(item.get("techSize") or item.get("tsName") or "").strip()
    art = art or str(item.get("nmId") or "—")
    return art + (f" р.{size}" if size and size != "0" else "")


def _latest(rows: list[dict], *keys: str) -> list[dict]:
    """Статистика WB (flag=0) присылает запись заново при каждом изменении — берём последнюю версию."""
    out: dict[str, dict] = {}
    for row in rows:
        key = "|".join(str(row.get(k) or "") for k in keys)
        old = out.get(key)
        if old is None or str(row.get("lastChangeDate") or "") >= str(old.get("lastChangeDate") or ""):
            out[key] = row
    return list(out.values())


def _is_cancel(order: dict) -> bool:
    return order.get("isCancel") in (True, 1, "true", "True")


async def _orders(since: datetime) -> list[dict]:
    return _latest(await wb_stats.get("orders", since, flag=0), "srid", "gNumber")


async def _sales(since: datetime) -> list[dict]:
    return _latest(await wb_stats.get("sales", since, flag=0), "saleID", "srid")


async def _send(bot, text: str) -> None:
    for i in range(0, len(text), 3900):
        await bot.send_message(_admin_id(), text[i:i + 3900])


# ---------------------------------------------------------------- отмены
async def poll_cancels(bot) -> int:
    now = datetime.now(TZ)
    checkpoint = _get_state("cancels_since")
    first = checkpoint is None
    since = (datetime.fromisoformat(checkpoint) if checkpoint else now - timedelta(days=2)) - OVERLAP
    fresh = []
    with _db() as c:
        for order in await _orders(since):
            srid = str(order.get("srid") or order.get("gNumber") or "")
            if not srid or not _is_cancel(order):
                continue
            if c.execute("SELECT 1 FROM seen_cancels WHERE srid=?", (srid,)).fetchone():
                continue
            when = _local(order.get("cancelDate")) or _local(order.get("lastChangeDate")) or now
            price = _num(order.get("priceWithDisc") or order.get("finishedPrice"))
            c.execute("INSERT OR IGNORE INTO seen_cancels VALUES(?,?,?,?,?)",
                      (srid, when.date().isoformat(), _article(order), price, now.isoformat()))
            fresh.append((order, when, price))
    _set_state("cancels_since", now.isoformat())
    if first or not fresh or not enabled():   # первый запуск — только запоминаем
        return len(fresh)
    fresh.sort(key=lambda x: x[1])
    today = now.date().isoformat()
    with _db() as c:
        n_today = c.execute("SELECT COUNT(*) FROM seen_cancels WHERE day=?", (today,)).fetchone()[0]
    lines = [f"❌ Отмены заказов: {len(fresh)}", ""]
    for order, when, price in fresh:
        ordered = _local(order.get("date"))
        lines.append(f"• {_article(order)} — {_rub(price)} — заказ "
                     f"{ordered.strftime('%d.%m %H:%M') if ordered else '—'}, отмена {when.strftime('%d.%m %H:%M')}")
    lines += ["", f"📊 Сегодня отмен: {n_today}"]
    await _send(bot, "\n".join(lines))
    return len(fresh)


# ---------------------------------------------------------------- штрафы и удержания
async def _finance_rows(start: date, end: date, period: str | None = None) -> list[dict]:
    errors = []
    for name in ("WB_FINANCE_TOKEN", "WB_API_TOKEN_ALL"):
        token = os.getenv(name, "").strip()
        if not token:
            continue
        try:
            return await WBFinanceClient(token).get_sales_report(start, end, period=period)
        except Exception as exc:
            if "слишком много запросов" in str(exc):
                raise
            errors.append(f"{name}: {str(exc)[:100]}")
    raise RuntimeError("нет доступа к отчёту реализации WB (" + "; ".join(errors or ["токен не задан"]) + ")")


def _pick(row: dict, *names):
    """Поле отчёта по любому из имён (регистр и «_» не важны)."""
    low = {k.lower().replace("_", ""): v for k, v in row.items()}
    for n in names:
        v = low.get(n.lower().replace("_", ""))
        if v not in (None, "", 0, "0"):
            return v
    return None


# что делать — по словам в причине штрафа
ADVICE = (
    (("габарит",), "Замерьте упаковку с товаром (Д×Ш×В по самым выступающим точкам, пакет — не сжимая) "
                   "и исправьте «Габариты упаковки» в карточке. Не согласны — оспорьте в поддержке с фото замера."),
    (("маркиров", "киз", "честн"), "Проверьте коды маркировки (КИЗ) в сборочных заданиях и на товаре."),
    (("подмен", "несоответств"), "Сверьте товар на складе с карточкой (артикул, размер, цвет, баркод)."),
    (("баркод", "шк ", "этикет", "стикер"), "Проверьте баркоды/стикеры на товаре и коробах перед отгрузкой."),
    (("просроч", "опоздан", "невыполн", "отмен", "сборк"), "Собирайте и отгружайте FBS-заказы в срок."),
)


def advice(reason: str) -> str:
    low = reason.lower()
    return next((text for words, text in ADVICE if any(w in low for w in words)), "")


def _penalty_items(rows: list[dict]) -> list[tuple]:
    """Строки отчёта со штрафом или удержанием: (ключ, день, артикул, вид, причина, сумма, подробности, старый ключ)."""
    out = []
    for row in rows:
        reason = str(row.get("bonusTypeName") or row.get("sellerOperName") or row.get("supplierOperName") or "")
        day = _day(row.get("rrDt") or row.get("saleDt") or row.get("createDate")) or date.today()
        row_id = next((str(v) for k, v in row.items()
                       if k.lower().replace("_", "") in ("rrdid", "rrid") and v), "")
        for kind, field in (("Штраф", "penalty"), ("Удержание", "deduction")):
            amount = _num(row.get(field))
            if abs(amount) < 0.01:
                continue
            if kind == "Удержание" and any(w in reason.lower() for w in PLANNED_DEDUCTIONS):
                continue
            details = {
                "subject": _pick(row, "subjectName"),
                "name": _pick(row, "productName", "name"),
                "nm": _pick(row, "nmId"),
                "article": _pick(row, "saName", "supplierArticle", "vendorCode"),
                "size": _pick(row, "tsName", "techSize"),
                "order_date": str(_pick(row, "orderDt") or "")[:10],
                "sale_date": str(_pick(row, "saleDt") or "")[:10],
                "warehouse": _pick(row, "officeName", "warehouseName"),
                "assembly": _pick(row, "assemblyId"),
                "sticker": _pick(row, "stickerId"),
                "srid": _pick(row, "srid"),
                "report": _pick(row, "realizationreportId", "reportId"),
            }
            details = {k: str(v) for k, v in details.items() if v not in (None, "")}
            old_key = f"{kind}:{row_id}" if row_id else ""
            # Ключ по содержанию: один штраф из ежедневного и еженедельного отчёта (разные rrd_id) — один раз.
            ident = details.get("srid") or row_id
            key = "|".join(str(x) for x in ("v2", kind, ident, details.get("nm", ""), details.get("size", ""),
                                            f"{amount:.2f}", reason)) if ident else "|".join(
                str(x) for x in (kind, row.get("srid"), day, amount, reason, row.get("nmId")))
            out.append((key, day.isoformat(), _article(row), kind, reason or kind, amount, details, old_key))
    return out


def _fmt_day(value: str) -> str:
    try:
        return date.fromisoformat(value[:10]).strftime("%d.%m.%Y")
    except ValueError:
        return value


def _rub2(value: float) -> str:
    """Сумма с копейками: 1 059,20 ₽."""
    return f"{value:,.2f} ₽".replace(",", " ").replace(".", ",")


def penalty_message(items: list[tuple]) -> str:
    """Подробное сообщение о новых штрафах: по товарам, с причинами, датами, номерами и советом."""
    total = sum(i[5] for i in items)
    lines = [f"⚠️ Новые штрафы и удержания WB: {len(items)} на {_rub2(total)}"]
    groups: dict[str, list[tuple]] = {}
    for item in items:
        d = item[6]
        groups.setdefault(d.get("nm") or d.get("article") or item[2], []).append(item)
    for _, group in sorted(groups.items(), key=lambda g: -sum(i[5] for i in g[1])):
        d = group[0][6]
        subject, name = d.get("subject", ""), d.get("name", "")
        title = (name if subject and name.lower().startswith(subject.lower()) else
                 " — ".join(x for x in (subject, name) if x)) or "Без товара (общее удержание)"
        art = d.get("article") or group[0][2]
        nm = f" · nmId {d['nm']}" if d.get("nm") else ""
        lines += ["", f"📦 {title}", f"Артикул: {art}{nm} — {len(group)} шт. на {_rub2(sum(i[5] for i in group))}"]
        for _, day, _, kind, reason, amount, det, _ in sorted(group, key=lambda i: (i[1], i[6].get("size", ""))):
            size = f"р. {det['size']} — " if det.get("size") else ""
            lines.append(f"• {size}{kind.lower()} {_rub2(amount)}: {reason}")
            meta = []
            if det.get("order_date"):
                meta.append(f"заказ {_fmt_day(det['order_date'])}")
            meta.append(f"в отчёте {_fmt_day(day)}")
            if det.get("warehouse"):
                meta.append(det["warehouse"])
            lines.append("   " + ", ".join(meta))
            ids = [f"задание {det['assembly']}" if det.get("assembly") else "",
                   f"стикер {det['sticker']}" if det.get("sticker") else "",
                   f"отчёт №{det['report']}" if det.get("report") else ""]
            if any(ids):
                lines.append("   " + ", ".join(x for x in ids if x))
        tips = []
        for reason in dict.fromkeys(i[4] for i in group):
            tip = advice(reason)
            if tip and tip not in tips:
                tips.append(tip)
        lines += [f"💡 {t}" for t in tips]
    return "\n".join(lines)


async def _penalty_rows(today: date, days: int) -> list[dict]:
    """Еженедельные отчёты за days дней + ежедневные за неделю (если WB их отдаёт)."""
    rows = await _finance_rows(today - timedelta(days=days), today)
    try:
        rows += await _finance_rows(today - timedelta(days=DAILY_DAYS), today, period="daily")
    except Exception as exc:
        if "слишком много запросов" in str(exc):
            raise
        log.warning("Daily realization reports unavailable: %s", exc)
    return rows


async def check_penalties(bot) -> int:
    """Новые штрафы — в чат. Первый раз (bot=None или нет базы) — только загружает 65 дней, без уведомлений."""
    today = datetime.now(MSK).date()
    first = _get_state("penalties_init") is None
    days = 65 if first else PENALTY_DAYS   # первый раз — и прошлый период для сравнения
    items = _penalty_items(await _penalty_rows(today, days))
    fresh, seen = [], set()
    with _db() as c:
        for item in items:
            key, old_key = item[0], item[7]
            if key in seen or c.execute("SELECT 1 FROM penalties WHERE key=?", (key,)).fetchone():
                continue
            seen.add(key)
            known = bool(old_key) and c.execute("SELECT 1 FROM penalties WHERE key=?", (old_key,)).fetchone()
            c.execute("INSERT INTO penalties(key, day, article, kind, reason, amount, created_at, details) "
                      "VALUES(?,?,?,?,?,?,?,?)",
                      item[:6] + (datetime.now(TZ).isoformat(), json.dumps(item[6], ensure_ascii=False)))
            if known:
                # уже присылали (старый ключ по rrd_id) — старую запись убираем, чтобы не считать дважды
                c.execute("DELETE FROM penalties WHERE key=?", (old_key,))
                continue
            fresh.append(item)
    _set_state("penalties_init", "1")
    _set_state("penalties_checked", datetime.now(MSK).isoformat(timespec="minutes"))
    if first or bot is None or not fresh or not enabled():
        return len(fresh)
    await _send(bot, penalty_message(fresh))
    return len(fresh)


def penalties_overview(today: date | None = None, days: int = 90) -> dict:
    """Штрафы из базы для панели: итоги за 30 дней, по причинам и товарам, список с подробностями."""
    today = today or datetime.now(MSK).date()
    since = (today - timedelta(days=days - 1)).isoformat()
    with _db() as c:
        rows = c.execute("SELECT day, article, kind, reason, amount, details FROM penalties WHERE day >= ? "
                         "ORDER BY day DESC", (since,)).fetchall()
    d30, d60 = (today - timedelta(days=29)).isoformat(), (today - timedelta(days=59)).isoformat()
    items, by_reason, by_article = [], {}, {}
    total30 = prev30 = 0.0
    count30 = 0
    for day, article, kind, reason, amount, details in rows:
        try:
            det = json.loads(details) if details else {}
        except ValueError:
            det = {}
        art = det.get("article") or article.split(" р.")[0]
        items.append({"day": day, "kind": kind, "reason": reason, "amount": round(amount, 2), "article": art,
                      "size": det.get("size") or (article.split(" р.")[1] if " р." in article else ""),
                      "nm": det.get("nm", ""), "title": det.get("name") or det.get("subject") or "",
                      "order_date": det.get("order_date", ""), "warehouse": det.get("warehouse", ""),
                      "assembly": det.get("assembly", ""), "sticker": det.get("sticker", ""),
                      "report": det.get("report", ""), "advice": advice(reason)})
        if day >= d30:
            total30 += amount
            count30 += 1
            by_reason[reason] = by_reason.get(reason, 0.0) + amount
            a = by_article.setdefault(art, {"article": art, "nm": det.get("nm", ""), "amount": 0.0, "count": 0})
            a["amount"] += amount
            a["count"] += 1
        elif day >= d60:
            prev30 += amount
    week = (today - timedelta(days=6)).isoformat()
    return {
        "total30": round(total30, 2), "prev30": round(prev30, 2), "count30": count30,
        "week_total": round(sum(i["amount"] for i in items if i["day"] >= week), 2),
        "week_count": sum(1 for i in items if i["day"] >= week),
        "by_reason": sorted(({"reason": k, "amount": round(v, 2)} for k, v in by_reason.items()),
                            key=lambda r: -r["amount"]),
        "by_article": sorted(({**v, "amount": round(v["amount"], 2)} for v in by_article.values()),
                             key=lambda r: -r["amount"]),
        "items": items, "checked": _get_state("penalties_checked") or "",
        "initialized": _get_state("penalties_init") is not None, "enabled": enabled(),
    }


# ---------------------------------------------------------------- отчёт
def _period_stats(orders: list[dict], sales: list[dict], start: date, end: date) -> dict:
    per: dict[str, dict] = {}

    def art(item: dict) -> dict:
        name = str(item.get("supplierArticle") or item.get("nmId") or "—")
        return per.setdefault(name, {"orders": 0, "cancels": 0, "buyouts": 0, "returns": 0, "ret_sum": 0.0,
                                     "cancel_sum": 0.0})

    for o in orders:
        t = _local(o.get("date"))
        if not t or not start <= t.date() <= end:
            continue
        a = art(o)
        a["orders"] += 1
        if _is_cancel(o):
            a["cancels"] += 1
            a["cancel_sum"] += _num(o.get("priceWithDisc"))
    for s in sales:
        sid = str(s.get("saleID") or "")
        t = _local(s.get("date"))
        if sid[:1] not in ("S", "R") or not t or not start <= t.date() <= end:
            continue
        a = art(s)
        if sid[:1] == "S":
            a["buyouts"] += 1
        else:
            a["returns"] += 1
            a["ret_sum"] += abs(_num(s.get("priceWithDisc")))
    total = {k: sum(a[k] for a in per.values()) for k in ("orders", "cancels", "buyouts", "returns",
                                                          "ret_sum", "cancel_sum")}
    return {"per": per, "total": total}


def _trend(now_rate: float, old_rate: float, days: int) -> str:
    if not old_rate and not now_rate:
        return ""
    diff = (now_rate - old_rate) * 100
    return f" ({'▲' if diff > 0 else '▼' if diff < 0 else '='}{abs(diff):.1f} п.п. к прошлым {days} дн.)"


def build_report(cur: dict, prev: dict, penalties: list[tuple], prev_pen: float, days: int,
                 penalty_error: str = "") -> str:
    t, p = cur["total"], prev["total"]
    c_rate = t["cancels"] / t["orders"] if t["orders"] else 0
    r_rate = t["returns"] / t["buyouts"] if t["buyouts"] else 0
    pc = p["cancels"] / p["orders"] if p["orders"] else 0
    pr = p["returns"] / p["buyouts"] if p["buyouts"] else 0
    lines = [f"🛡 Риски за {days} дн.", ""]
    lines.append(f"❌ Отмены: {t['cancels']} из {t['orders']} заказов — {_pct(t['cancels'], t['orders'])}"
                 + _trend(c_rate, pc, days) + f", на {_rub(t['cancel_sum'])}")
    lines.append(f"↩️ Возвраты: {t['returns']} на {t['buyouts']} выкупов — {_pct(t['returns'], t['buyouts'])}"
                 + _trend(r_rate, pr, days) + f", на {_rub(t['ret_sum'])}")
    pen_total = sum(i[5] for i in penalties)
    if penalty_error:
        lines.append(f"⚠️ Штрафы: нет данных ({penalty_error[:80]})")
    else:
        change = ""
        if prev_pen or pen_total:
            change = f" (прошлые {days} дн.: {_rub(prev_pen)})"
        lines.append(f"⚠️ Штрафы и удержания: {_rub(pen_total)}{change}")
        reasons: dict[str, list] = {}
        for _, _, _, kind, reason, amount in penalties:
            r = reasons.setdefault(f"{kind}: {reason}", [0, 0.0])
            r[0] += 1
            r[1] += amount
        for reason, (n, amount) in sorted(reasons.items(), key=lambda x: -abs(x[1][1]))[:6]:
            lines.append(f"   • {reason} — {n} шт., {_rub(amount)}")

    risky = []
    for name, a in cur["per"].items():
        ret = a["returns"] >= MIN_COUNT and a["buyouts"] and a["returns"] / a["buyouts"] >= RETURN_ALERT
        can = a["cancels"] >= MIN_COUNT and a["orders"] and a["cancels"] / a["orders"] >= CANCEL_ALERT
        if ret or can:
            risky.append((a["ret_sum"] + a["cancel_sum"], name, a))
    lines += ["", "🔴 Рискованные артикулы:" if risky else "🟢 Рискованных артикулов нет "
              f"(порог: возвраты ≥ {RETURN_ALERT:.0%} или отмены ≥ {CANCEL_ALERT:.0%})."]
    for _, name, a in sorted(risky, reverse=True)[:10]:
        lines.append(f"• {name}: возвраты {a['returns']}/{a['buyouts']} ({_pct(a['returns'], a['buyouts'])}), "
                     f"отмены {a['cancels']}/{a['orders']} ({_pct(a['cancels'], a['orders'])})")
    if risky:
        lines += ["", "💡 Проверьте у них размерную сетку, фото и описание, отзывы с жалобами."]
    return "\n".join(lines)


async def make_report(days: int = 30) -> str:
    now = datetime.now(TZ)
    end = now.date()
    start = end - timedelta(days=days - 1)
    prev_end, prev_start = start - timedelta(days=1), start - timedelta(days=days)
    since = datetime.combine(prev_start, datetime.min.time(), TZ)
    orders = await _orders(since)
    sales = await _sales(since)
    penalty_error = ""
    if _get_state("penalties_init") is None:   # штрафы ещё не загружались — грузим сейчас (без уведомлений)
        try:
            await check_penalties(None)
        except Exception as exc:
            log.exception("Penalty load failed")
            penalty_error = str(exc)
    with _db() as c:
        penalties = c.execute("SELECT key, day, article, kind, reason, amount FROM penalties WHERE day BETWEEN ? AND ?",
                              (start.isoformat(), end.isoformat())).fetchall()
        prev_pen = c.execute("SELECT COALESCE(SUM(amount),0) FROM penalties WHERE day BETWEEN ? AND ?",
                             (prev_start.isoformat(), prev_end.isoformat())).fetchone()[0]
    return build_report(_period_stats(orders, sales, start, end), _period_stats(orders, sales, prev_start, prev_end),
                        [tuple(r) for r in penalties], prev_pen, days, penalty_error)


# ---------------------------------------------------------------- циклы и команды
async def poll_loop(app: Application) -> None:
    await asyncio.sleep(150)   # после старта статистику уже запрашивают выкупы и воронка
    while True:
        try:
            await poll_cancels(app.bot)
        except Exception:
            log.exception("Cancel poll failed")
        await asyncio.sleep(POLL_MINUTES * 60)


async def daily_loop(app: Application) -> None:
    await asyncio.sleep(300)
    if _get_state("penalties_init") is None:   # первая загрузка штрафов — без уведомлений
        try:
            await check_penalties(app.bot)
        except Exception:
            log.exception("Initial penalty load failed")
    while True:
        now = datetime.now(TZ)
        target = now.replace(hour=REPORT_HOUR, minute=0, second=0, microsecond=0)
        if target <= now:
            target += timedelta(days=1)
        await asyncio.sleep((target - now).total_seconds())
        head = ""
        try:
            if await check_penalties(app.bot) == 0:
                head = "✅ Новых штрафов и удержаний в отчётах WB нет.\n\n"
        except Exception as exc:
            log.exception("Penalty check failed")
            try:
                await app.bot.send_message(_admin_id(), f"⚠️ Проверка штрафов WB: {exc}")
            except Exception:
                pass
        try:
            text = head + await make_report(30)
            await _send(app.bot, text)
            voice.schedule(app.bot, _admin_id(), text)
        except Exception:
            log.exception("Risk report failed")
        await asyncio.sleep(60)


def start(app: Application) -> None:
    app.create_task(poll_loop(app))
    app.create_task(daily_loop(app))


async def _report_task(bot, chat_id: int, days: int) -> None:
    msg = await bot.send_message(chat_id, f"🛡 Собираю риски за {days} дн. (статистика WB, до 2–3 мин)...")
    try:
        text = await asyncio.wait_for(make_report(days), 900)
        await msg.delete()
        for i in range(0, len(text), 3900):
            await bot.send_message(chat_id, text[i:i + 3900])
    except Exception as exc:
        log.exception("Risk report failed")
        await msg.edit_text(f"❌ Риски: {exc if not isinstance(exc, asyncio.TimeoutError) else 'WB долго не отвечает'}")


async def cmd_risks(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.effective_user or update.effective_user.id != _admin_id():
        return
    arg = context.args[0].lower() if context.args else ""
    if arg in ("on", "вкл"):
        if os.path.exists(OFF_FLAG):
            os.remove(OFF_FLAG)
        await update.message.reply_text("🛡 Мгновенные уведомления об отменах и штрафах включены.")
        return
    if arg in ("off", "выкл"):
        open(OFF_FLAG, "w").close()
        await update.message.reply_text("🛡 Мгновенные уведомления об отменах и штрафах выключены.\n"
                                        "Ежедневный отчёт в 10:00 остаётся. /risks on — включить.")
        return
    days = int(arg) if arg.isdigit() and 1 <= int(arg) <= 45 else 30   # статистика WB хранит ~90 дней
    context.application.create_task(_report_task(context.bot, update.effective_chat.id, days))


def register(app: Application) -> None:
    _db().close()
    app.add_handler(CommandHandler("risks", cmd_risks))
