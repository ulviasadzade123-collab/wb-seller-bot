"""
Чистая прибыль по каждому товару (отчёт WB о реализации + себестоимость + УСН).

/profit                 — этот месяц: итог, самые прибыльные, убыточные, без себестоимости + CSV по всем
/profit prev            — прошлый месяц;  /profit сентябрь | 2026-08 | 08.2026 — любой месяц
/profit q | q3          — этот / 3-й квартал;  /profit год — с 1 января, с разбивкой по месяцам
/profit 30              — последние 30 дней
/profit <артикул> [период] — подробный расчёт по одному товару (артикул продавца или nmId)
/top [период]           — топ товаров: больше всего продаж (шт) и больше всего чистой прибыли;
                          по умолчанию последние 30 дней, период — как у /profit (prev, сентябрь, q3…).
                          1-го числа в 10:10 (ЕКБ) бот сам присылает топ за прошлый месяц (TOP_MONTHLY=off — выключить).

Расчёт на товар:
  реализация (оплатили покупатели) + скидка WB (СПП, её платит WB) − комиссия WB по тарифу − эквайринг
  = к перечислению (forPay)
  − логистика − обратная логистика − хранение − приёмка − перемещение − штрафы − удержания + доплаты
  − себестоимость (продано − возвраты) − УСН (USN_RATE % от реализации) = чистая прибыль.
Расходы WB без nmId (общее хранение, удержания) делятся между товарами пропорционально реализации.
"""
from __future__ import annotations

import asyncio
import csv
import io
import logging
import os
import sqlite3
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from telegram import InputFile, Update
from telegram.ext import Application, CommandHandler, ContextTypes

import funnel_daily
import photo_audit
import storage
import usn
from finance import WBFinanceClient

log = logging.getLogger(__name__)

MSK = ZoneInfo("Europe/Moscow")
EKB = ZoneInfo("Asia/Yekaterinburg")
TOP = 10
MAX_MSG = 3900
_busy = False

# поле отчёта → статья расходов (с минусом в прибыли)
COST_FIELDS = {"storage": "paidStorage", "acceptance": "paidAcceptance", "rebill": "rebillLogisticCost",
               "penalty": "penalty", "deduction": "deduction"}
SHARED_KEYS = ("logistics", "rev_logistics", *COST_FIELDS, "additional")
_num = usn._num


def _rub(value: float) -> str:
    return usn._rub(value).replace("-", "−")


# ---------------------------------------------------------------- период
MONTHS = ("январ", "феврал", "март", "апрел", "ма", "июн", "июл", "август", "сентябр", "октябр", "ноябр", "декабр")
MONTH_NAMES = ("Январь", "Февраль", "Март", "Апрель", "Май", "Июнь", "Июль", "Август", "Сентябрь", "Октябрь",
               "Ноябрь", "Декабрь")


def _month(year: int, month: int, today: date) -> tuple[date, date, str]:
    start = date(year, month, 1)
    end = (date(year + month // 12, month % 12 + 1, 1) - timedelta(days=1))
    return start, min(end, today), f"{MONTH_NAMES[month - 1]} {year}"


def _month_arg(low: str, today: date) -> tuple[int, int] | None:
    """2026-09, 09.2026, 9 месяц словом («сентябрь», «сен»)."""
    for sep, order in (("-", (0, 1)), (".", (1, 0))):
        parts = low.split(sep)
        if len(parts) == 2 and all(p.isdigit() for p in parts):
            y, m = int(parts[order[0]]), int(parts[order[1]])
            if 2000 <= y <= 2100 and 1 <= m <= 12:
                return y, m
    for i, stem in enumerate(MONTHS, 1):
        if len(low) >= 3 and (low.startswith(stem) if len(stem) > 2 else low in ("май", "мая")) \
                or (len(low) == 3 and stem.startswith(low)):
            return (today.year if i <= today.month else today.year - 1), i
    return None


def parse_period(args: list[str], today: date) -> tuple[date, date, str, list[str]]:
    """Возвращает (с, по, название, оставшиеся аргументы)."""
    rest, start, end, title = [], today.replace(day=1), today, "Этот месяц"
    for a in args:
        low = a.lower()
        month = _month_arg(low, today)
        if low in ("prev", "прошлый", "last"):
            end = today.replace(day=1) - timedelta(days=1)
            start, end, title = _month(end.year, end.month, today)
        elif month:
            start, end, title = _month(*month, today)
        elif low in ("q", "квартал", "quarter"):
            start = date(today.year, 3 * ((today.month - 1) // 3) + 1, 1)
            end, title = today, f"{(today.month - 1) // 3 + 1} квартал"
        elif len(low) == 2 and low[0] in "qк" and low[1] in "1234":
            q = int(low[1])
            year = today.year if q <= (today.month - 1) // 3 + 1 else today.year - 1
            start = date(year, 3 * q - 2, 1)
            end = min(date(year + (q == 4), 1 if q == 4 else 3 * q + 1, 1) - timedelta(days=1), today)
            title = f"{q} квартал {year}"
        elif low in ("год", "year", "months", "месяцы", "помесячно"):
            start, end, title = date(today.year, 1, 1), today, f"{today.year} год"
        elif low.isdigit() and int(low) <= 366:
            start, end, title = today - timedelta(days=int(low) - 1), today, f"Последние {int(low)} дн."
        else:
            rest.append(a)
    return start, end, title, rest


# ---------------------------------------------------------------- расчёт
def _empty() -> dict:
    return {k: 0.0 for k in ("sold", "returned", "retail", "for_pay", "base_comm", "acquiring",
                             *SHARED_KEYS)}


def aggregate(rows: list[dict]) -> tuple[dict[str, dict], dict]:
    """{nmId: статьи} и общие расходы без nmId."""
    items: dict[str, dict] = {}
    shared = _empty()
    for row in rows:
        op = str(row.get("sellerOperName") or "")
        nm = str(row.get("nmId") or "").strip()
        nm = "" if nm in ("0", "None") else nm
        item = items.setdefault(nm, _empty()) if nm else shared
        qty = _num(row.get("quantity"))
        if op in ("Продажа", "Возврат"):
            sign = 1 if op == "Продажа" else -1
            item["sold" if sign > 0 else "returned"] += qty
            if nm:   # дата продажи — для себестоимости по партиям (история /cost_batch)
                day = str(row.get("saleDt") or row.get("rrDt") or row.get("createDate") or "")[:10]
                item.setdefault("moves", []).append((day, sign * qty))
            item["retail"] += sign * _num(row.get("retailAmount"))
            item["for_pay"] += sign * _num(row.get("forPay"))
            item["acquiring"] += sign * _num(row.get("acquiringFee"))
            # комиссия по тарифу: от цены со скидкой продавца (до скидки WB/СПП)
            item["base_comm"] += (sign * _num(row.get("retailPriceWithDisc")) * (qty or 1)
                                  * _num(row.get("commissionPercent")) / 100)
        elif op == "Коррекция продаж":
            item["for_pay"] += _num(row.get("forPay"))
        elif op == "Коррекция возвратов":
            item["for_pay"] -= _num(row.get("forPay"))
        elif op == "Доставка":
            bonus = str(row.get("bonusTypeName") or "")
            reverse = "От клиента" in bonus or "К продавцу" in bonus
            item["rev_logistics" if reverse else "logistics"] += _num(row.get("deliveryService"))
        for key, field in COST_FIELDS.items():
            item[key] += _num(row.get(field))
        item["additional"] += _num(row.get("additionalPayment"))
    return items, shared


def compute(items: dict[str, dict], shared: dict, costs: dict[str, float]) -> list[dict]:
    """Чистая прибыль по товарам; общие расходы — пропорционально реализации."""
    total_retail = sum(max(i["retail"], 0) for i in items.values())
    tax_rate = usn.rate()
    out = []
    for nm, i in items.items():
        share = max(i["retail"], 0) / total_retail if total_retail else 0
        r = dict(i, nm=nm)
        r["shared"] = sum(shared[k] for k in SHARED_KEYS if k != "additional") * share \
            - shared["additional"] * share
        r["spp"] = r["base_comm"] + r["acquiring"] - (r["retail"] - r["for_pay"])
        r["wb_costs"] = (r["logistics"] + r["rev_logistics"] + sum(r[k] for k in COST_FIELDS)
                         - r["additional"] + r["shared"])
        r["units"] = r["sold"] - r["returned"]
        r["cost"] = r["cost_now"] = costs.get(nm)   # cost_now — текущая цена (для цен и прогнозов)
        r["cogs"] = max(r["units"], 0) * r["cost"] if r["cost"] is not None else None
        history = getattr(costs, "history", {}).get(nm)
        if history and r["cost"] is not None and r["units"] > 0 and i.get("moves"):
            # себестоимость каждой продажи — по партии на её дату (средняя цена из /cost_batch)
            cogs = sum(q * cost_at(history, r["cost"], day) for day, q in i["moves"])
            r["cogs"] = max(cogs, 0)
            r["cost"] = round(r["cogs"] / r["units"], 2)
        r["tax"] = max(r["retail"], 0) * tax_rate
        r["profit"] = (r["for_pay"] - r["wb_costs"] - r["tax"] - r["cogs"]) if r["cogs"] is not None else None
        out.append(r)
    return out


def by_month(rows: list[dict], costs: dict[str, float]) -> list[str]:
    """Итог по месяцам отчёта (дата строки отчёта WB — та же, по которой WB отдаёт период)."""
    groups: dict[str, list[dict]] = {}
    for row in rows:
        key = str(row.get("createDate") or row.get("rrDt") or row.get("saleDt") or "")[:7]
        if key:
            groups.setdefault(key, []).append(row)
    lines = []
    for key in sorted(groups):
        res = compute(*aggregate(groups[key]), costs)
        known = [r for r in res if r["profit"] is not None]
        profit_sum = sum(r["profit"] for r in known)
        retail = sum(r["retail"] for r in known)
        units = sum(r["units"] for r in res)
        missing = sum(1 for r in res if r["profit"] is None and (r["units"] or r["retail"]))
        y, m = int(key[:4]), int(key[5:7])
        lines.append(f"{MONTH_NAMES[m - 1][:3]} {y}: {_rub(profit_sum)}"
                     + (f" · маржа {profit_sum / retail * 100:.0f}%" if retail > 0 else "")
                     + f" · {units:g} шт" + (f" · ❔{missing}" if missing else ""))
    return lines


class Costs(dict):
    """nmId → текущая себестоимость; .history — смены цены по партиям: {nmId: [(с даты, цена), …]}."""
    history: dict[str, list[tuple[str, float]]] = {}


def cost_at(history: list[tuple[str, float]], current: float, day: str) -> float:
    """Цена партии на дату продажи. Последняя партия — текущая цена из /cost (её можно поправить)."""
    if not day:
        return current
    idx = -1
    for i, (since, _) in enumerate(history):
        if since <= day:
            idx = i
    if idx < 0 or idx == len(history) - 1:
        return current
    return history[idx][1]


def product_costs() -> dict[str, float]:
    with sqlite3.connect(storage.DB) as c:
        try:
            costs = Costs((str(nm), float(cost)) for nm, cost in c.execute("SELECT nm_id,cost FROM product_costs"))
        except sqlite3.OperationalError:
            return Costs()
        try:
            hist: dict[str, list[tuple[str, float]]] = {}
            for nm, since, cost in c.execute("SELECT nm_id, valid_from, cost FROM cost_history ORDER BY valid_from"):
                hist.setdefault(str(nm), []).append((since, float(cost)))
            costs.history = hist
        except sqlite3.OperationalError:
            costs.history = {}
    return costs


# ---------------------------------------------------------------- текст
def _line(r: dict) -> str:
    name = f"{r['article']} ({r['nm']})"
    if r["profit"] is None:
        return f"{name} — {r['units']:g} шт · нет себестоимости"
    per = r["profit"] / r["units"] if r["units"] > 0 else 0
    margin = r["profit"] / r["retail"] * 100 if r["retail"] > 0 else 0
    return (f"{name} — {r['units']:g} шт · {_rub(r['profit'])}"
            + (f" ({_rub(per)}/шт, {margin:.0f}%)" if r["units"] > 0 else ""))


def build_summary(res: list[dict], title: str, start: date, end: date, months: list[str] | None = None) -> str:
    known = [r for r in res if r["profit"] is not None]
    unknown = [r for r in res if r["profit"] is None and (r["units"] or r["retail"])]
    total = sum(r["profit"] for r in known)
    retail = sum(r["retail"] for r in known)
    lines = [f"📈 Чистая прибыль по товарам — {title}", f"📅 {start.isoformat()} — {end.isoformat()}", "",
             f"💰 Итого по {len(known)} товарам: {_rub(total)}"
             + (f" (маржа {total / retail * 100:.0f}% от реализации)" if retail > 0 else "")]
    if unknown:
        lines.append(f"⚠️ Без себестоимости: {len(unknown)} товаров — не входят в итог (/cost_ask)")
    if months and len(months) > 1:
        lines += ["", "📅 По месяцам (чистая прибыль):"] + months
    ranked = sorted(known, key=lambda r: r["profit"], reverse=True)
    best = [r for r in ranked if r["profit"] > 0][:TOP]
    worst = [r for r in reversed(ranked) if r["profit"] < 0]
    if best:
        lines += ["", "🏆 Самые прибыльные:"] + [f"{n}. {_line(r)}" for n, r in enumerate(best, 1)]
    if worst:
        lines += ["", f"🔻 Убыточные ({len(worst)}):"] + [f"• {_line(r)}" for r in worst]
    if unknown:
        lines += ["", "❔ Без себестоимости:"] + [f"• {_line(r)}" for r in unknown[:TOP]]
        if len(unknown) > TOP:
            lines.append(f"… и ещё {len(unknown) - TOP}")
    lines += ["", "Подробно по товару: /profit <артикул>. Все товары — в CSV ниже."]
    return "\n".join(lines)


def _size_key(size: str):
    try:
        return (0, float(size.replace(",", ".")))
    except ValueError:
        return (1, size)


def stock_gaps(res: list[dict], plan: list[dict], days: int, lead_days: int = 10) -> list[dict]:
    """Прибыльные товары, которых нет / скоро не будет / нет ходовых размеров.

    Упущенная прибыль в месяц ≈ продажи за период в пересчёте на 30 дней × прибыль с 1 шт
    (по продажам, а не заказам: учтён выкуп; если товар кончился посреди периода — это минимум)."""
    stock: dict[str, dict] = {}
    for p in plan:
        st = stock.setdefault(str(p.get("nm") or ""), {"have": 0, "rate": 0.0, "need": 0, "sizes_out": []})
        have = (p.get("stock") or 0) + (p.get("from_client") or 0)
        st["have"] += have
        st["rate"] += p.get("rate") or 0
        st["need"] += p.get("need") or 0
        if have <= 0 and (p.get("o28") or 0) > 0 and str(p.get("size") or "0") not in ("0", ""):
            st["sizes_out"].append(str(p["size"]))
    gaps = []
    for r in res:
        if r["profit"] is None or r["profit"] <= 0 or r["units"] <= 0:
            continue
        ppu = r["profit"] / r["units"]
        month_units = r["units"] / max(days, 1) * 30
        st = stock.get(str(r["nm"]), {"have": 0, "rate": 0.0, "need": 0, "sizes_out": []})
        g = {"article": r["article"], "nm": r["nm"], "ppu": ppu, "month_units": month_units,
             "month_profit": month_units * ppu, "have": st["have"], "need": st["need"],
             "sizes_out": sorted(set(st["sizes_out"]), key=_size_key)}
        if st["have"] <= 0:
            g["kind"], g["lost"] = "out", g["month_profit"]
        else:
            daily = max(st["rate"], month_units / 30)
            g["days_left"] = st["have"] / daily if daily else float("inf")
            if g["days_left"] < lead_days:
                g["kind"] = "low"
                g["lost"] = (lead_days - g["days_left"]) * month_units / 30 * ppu   # дни без товара до поставки
            elif g["sizes_out"]:
                g["kind"], g["lost"] = "sizes", 0.0
            else:
                continue
        gaps.append(g)
    return sorted(gaps, key=lambda g: (-g["lost"], -g["month_profit"]))


def build_gaps(gaps: list[dict] | None, n: int = TOP) -> list[str]:
    if gaps is None:
        return ["", "📦 Остатки не загрузились — блок «нет в наличии» пропущен (/stock)"]
    out = [g for g in gaps if g["kind"] == "out"][:n]
    low = [g for g in gaps if g["kind"] == "low"][:n]
    sizes = sorted((g for g in gaps if g["kind"] == "sizes"), key=lambda g: -g["month_profit"])[:n]
    lines: list[str] = []
    if out:
        lines += ["", f"🚫 Нет в наличии, а приносили прибыль — упущено ≈ {_rub(sum(g['lost'] for g in out))}/мес:"]
        for i, g in enumerate(out, 1):
            lines.append(f"{i}. {g['article']} — ≈ {_rub(g['lost'])}/мес · {g['month_units']:.0f} шт/мес × "
                         f"{_rub(g['ppu'])}/шт")
    if low:
        lines += ["", f"⏳ Скоро закончатся (поставка не успеет) — потеря ≈ {_rub(sum(g['lost'] for g in low))}:"]
        for g in low:
            need = f" · привезти {g['need']} шт" if g["need"] else ""
            if g["sizes_out"]:
                need += f" · уже нет {', '.join(g['sizes_out'])}"
            lines.append(f"• {g['article']} — осталось {g['have']} шт, на ~{g['days_left']:.0f} дн. · "
                         f"{_rub(g['ppu'])}/шт{need}")
    if sizes:
        lines += ["", "📏 Прибыльные, но закончились ходовые размеры (их заказывали за 28 дн.):"]
        for g in sizes:
            lines.append(f"• {g['article']} — нет {', '.join(g['sizes_out'])} · {_rub(g['ppu'])}/шт")
    if out or low or sizes:
        lines.append("Что и сколько везти по размерам — /stock <артикул>")
    else:
        lines += ["", "📦 Все прибыльные товары в наличии ✅"]
    return lines


def build_top(res: list[dict], title: str, start: date, end: date, n: int = TOP,
              gaps: list[dict] | None | bool = False) -> str:
    """Топ товаров: по продажам (шт) и по чистой прибыли; кто в обоих топах — главные товары.

    gaps — результат stock_gaps (None — остатки не загрузились, False — блок не показывать)."""
    sold = [r for r in res if r["units"] > 0]
    known = [r for r in sold if r["profit"] is not None]
    units_total = sum(r["units"] for r in sold)
    retail_total = sum(r["retail"] for r in sold)
    profit_total = sum(r["profit"] for r in known)
    lines = [f"📊 Топ товаров — {title}", f"📅 {start:%d.%m.%Y} — {end:%d.%m.%Y}", "",
             f"Всего: {units_total:g} шт · реализация {_rub(retail_total)} · чистая прибыль {_rub(profit_total)}"]
    if not sold:
        return "\n".join(lines + ["", "Продаж за период в отчёте WB нет."])
    by_units = sorted(sold, key=lambda r: (-r["units"], -(r["profit"] or 0)))[:n]
    lines += ["", f"🛒 Больше всего продаж (топ-{len(by_units)}):"]
    for i, r in enumerate(by_units, 1):
        share = r["units"] / units_total * 100 if units_total else 0
        profit = "нет себестоимости" if r["profit"] is None else f"прибыль {_rub(r['profit'])}"
        lines.append(f"{i}. {r['article']} — {r['units']:g} шт ({share:.0f}%) · реализация {_rub(r['retail'])} · {profit}")
    by_profit = sorted((r for r in known if r["profit"] > 0), key=lambda r: -r["profit"])[:n]
    if by_profit:
        lines += ["", f"💰 Больше всего чистой прибыли (топ-{len(by_profit)}):"]
        for i, r in enumerate(by_profit, 1):
            share = r["profit"] / profit_total * 100 if profit_total > 0 else 0
            margin = r["profit"] / r["retail"] * 100 if r["retail"] > 0 else 0
            lines.append(f"{i}. {r['article']} — {_rub(r['profit'])} ({share:.0f}% прибыли) · {r['units']:g} шт · "
                         f"{_rub(r['profit'] / r['units'])}/шт · маржа {margin:.0f}%")
    both = [r for r in by_units if r in by_profit]
    if both:
        lines += ["", "🏅 В обоих топах — главные товары, их держите в наличии: "
                  + ", ".join(r["article"] for r in both)]
    busy_loss = [r for r in by_units if r["profit"] is not None and r["profit"] <= 0]
    if busy_loss:
        lines += ["⚠️ Продаются много, но без прибыли: " + ", ".join(r["article"] for r in busy_loss)
                  + " — проверьте цену, логистику и возвраты (/profit <артикул>)"]
    missing = [r for r in by_units if r["profit"] is None]
    if missing:
        lines += [f"❔ Без себестоимости ({len(missing)}) — прибыль не посчитана: /cost_ask"]
    if gaps is not False:
        lines += build_gaps(gaps, n)
    lines += ["", "Все товары, расчёт и CSV — /profit с тем же периодом; один товар — /profit <артикул>"]
    return "\n".join(lines)


def build_detail(r: dict, title: str) -> str:
    def row(label: str, value: float) -> str:
        return f"{label:<30}{_rub(value):>12}"

    lines = [f"📈 {r['article']} ({r['nm']}) — {title}",
             f"Продано {r['sold']:g} − возвраты {r['returned']:g} = {r['units']:g} шт.", "",
             row("Реализация (оплатили покуп.)", r["retail"]),
             row("+ скидка WB (СПП), платит WB", r["spp"]),
             row("− комиссия WB по тарифу", r["base_comm"]),
             row("− эквайринг", r["acquiring"]),
             row("= к перечислению", r["for_pay"]),
             row("− логистика", r["logistics"]),
             row("− обратная логистика", r["rev_logistics"])]
    for label, key in (("− хранение", "storage"), ("− приёмка", "acceptance"), ("− перемещение", "rebill"),
                       ("− штрафы", "penalty"), ("− удержания", "deduction")):
        if r[key]:
            lines.append(row(label, r[key]))
    if r["additional"]:
        lines.append(row("+ доплаты", r["additional"]))
    if r["shared"]:
        lines.append(row("− общие расходы WB (доля)", r["shared"]))
    lines.append(row(f"− УСН {usn.rate() * 100:g}% от реализации", r["tax"]))
    if r["cogs"] is None:
        lines += [f"{'− себестоимость':<30}{'не задана':>12}", "",
                  f"Задайте себестоимость: /cost_ask или /cost_import {r['article']} = цена"]
    else:
        lines += [row(f"− себестоимость {max(r['units'], 0):g} × {_rub(r['cost'])}", r["cogs"]),
                  row("= ЧИСТАЯ ПРИБЫЛЬ", r["profit"])]
        if r["units"] > 0:
            margin = r["profit"] / r["retail"] * 100 if r["retail"] > 0 else 0
            lines.append(f"на 1 шт: {_rub(r['profit'] / r['units'])}, маржа {margin:.0f}% от реализации")
    return "<pre>" + html_escape("\n".join(lines)) + "</pre>"


def build_csv(res: list[dict]) -> bytes:
    out = io.StringIO()
    w = csv.writer(out, delimiter=";")
    cols = [("Артикул", "article"), ("nmId", "nm"), ("Продано", "sold"), ("Возвраты", "returned"),
            ("Итого шт", "units"), ("Реализация", "retail"), ("СПП (платит WB)", "spp"),
            ("Комиссия по тарифу", "base_comm"), ("Эквайринг", "acquiring"), ("К перечислению", "for_pay"),
            ("Логистика", "logistics"), ("Обратная логистика", "rev_logistics"), ("Хранение", "storage"),
            ("Приёмка", "acceptance"), ("Перемещение", "rebill"), ("Штрафы", "penalty"),
            ("Удержания", "deduction"), ("Доплаты", "additional"), ("Общие расходы WB", "shared"),
            ("УСН", "tax"), ("Себестоимость шт", "cost"), ("Себестоимость", "cogs"), ("Чистая прибыль", "profit")]
    w.writerow([c for c, _ in cols])
    for r in sorted(res, key=lambda x: (x["profit"] is None, -(x["profit"] or 0))):
        w.writerow([("" if r[k] is None else (f"{r[k]:.2f}".replace(".", ",") if isinstance(r[k], float) else r[k]))
                    for _, k in cols])
    return out.getvalue().encode("utf-8-sig")


# ---------------------------------------------------------------- Telegram
def _chunks(text: str) -> list[str]:
    parts, cur = [], ""
    for line in text.split("\n"):
        if len(cur) + len(line) + 1 > MAX_MSG:
            parts.append(cur)
            cur = ""
        cur += line + "\n"
    return parts + [cur] if cur.strip() else parts


async def compute_period(start: date, end: date) -> tuple[list[dict], list[dict], dict]:
    """Отчёт WB за период → (строки отчёта, прибыль по товарам с артикулами, себестоимости)."""
    rows = await WBFinanceClient().get_sales_report(start, end)
    if not rows:
        return [], [], {}
    costs = product_costs()
    items, shared = aggregate(rows)
    res = compute(items, shared, costs)
    try:
        cards = await photo_audit._wb.get_all_cards()
    except Exception:
        log.exception("Cards for profit report failed")
        cards = []
    articles = {str(c.get("nmID")): c.get("vendorCode") or "" for c in cards}
    for r in res:
        r["article"] = articles.get(r["nm"]) or r["nm"]
    return rows, res, costs


async def cmd_profit(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not funnel_daily._is_admin(update):
        return
    if _busy:
        await update.message.reply_text("⏳ Расчёт прибыли уже идёт, дождитесь результата")
        return
    start, end, title, rest = parse_period(context.args or [], datetime.now(MSK).date())
    key = " ".join(rest).strip()
    chat_id = update.effective_chat.id
    await update.message.reply_text(f"⏳ Считаю чистую прибыль по товарам ({title.lower()})… "
                                    "Отчёт WB грузится до нескольких минут (лимит 1 запрос/мин).")

    async def job():
        global _busy
        _busy = True
        try:
            rows, res, costs = await compute_period(start, end)
            if not rows:
                await context.bot.send_message(chat_id, f"За период {start} — {end} в отчёте WB данных нет.")
                return
            if key:
                low = key.lower()
                found = next((r for r in res if r["nm"] == key or r["article"].lower() == low), None)
                text = build_detail(found, title) if found else \
                    f"По товару «{html_escape(key)}» за {title.lower()} операций в отчёте WB нет"
                await context.bot.send_message(chat_id, text, parse_mode="HTML")
                return
            for part in _chunks(build_summary(res, title, start, end, by_month(rows, costs))):
                await context.bot.send_message(chat_id, part)
            await context.bot.send_document(
                chat_id, InputFile(io.BytesIO(build_csv(res)), f"profit_{start}_{end}.csv"),
                caption="Чистая прибыль по всем товарам (CSV, открывается в Excel)")
        except Exception as exc:
            log.exception("Profit report failed")
            await context.bot.send_message(chat_id, f"❌ Прибыль по товарам: {str(exc)[:300]}")
        finally:
            _busy = False

    context.application.create_task(job())


async def send_top(bot, chat_id: int, start: date, end: date, title: str) -> None:
    global _busy
    _busy = True
    try:
        rows, res, _ = await compute_period(start, end)
        if not rows:
            await bot.send_message(chat_id, f"За период {start:%d.%m} — {end:%d.%m.%Y} в отчёте WB данных нет.")
            return
        gaps = None
        try:
            import stock_plan
            now = datetime.now(MSK)
            plan = stock_plan.build_plan(*await stock_plan.load(now), now)
            gaps = stock_gaps(res, plan, (end - start).days + 1, stock_plan.LEAD_DAYS)
        except Exception:
            log.exception("Stocks for top report failed")
        for part in _chunks(build_top(res, title, start, end, gaps=gaps)):
            await bot.send_message(chat_id, part)
    finally:
        _busy = False


async def cmd_top(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not funnel_daily._is_admin(update):
        return
    if _busy:
        await update.message.reply_text("⏳ Расчёт прибыли уже идёт, дождитесь результата")
        return
    today = datetime.now(MSK).date()
    args = context.args or ["30"]
    start, end, title, _ = parse_period(args, today)
    if title == "Этот месяц" and not any(a.lower() in ("месяц", "month") for a in args):
        start, end, title = today - timedelta(days=29), today, "Последние 30 дн."   # непонятный аргумент
    chat_id = update.effective_chat.id
    await update.message.reply_text(f"⏳ Считаю топ товаров ({title.lower()})… до нескольких минут (лимит WB).")

    async def job():
        try:
            await send_top(context.bot, chat_id, start, end, title)
        except Exception as exc:
            log.exception("Top report failed")
            await context.bot.send_message(chat_id, f"❌ Топ товаров: {str(exc)[:300]}")

    context.application.create_task(job())


async def monthly_loop(app: Application) -> None:
    """1-го числа в 10:10 (ЕКБ) — топ за прошлый месяц."""
    while True:
        now = datetime.now(EKB)
        target = now.replace(day=1, hour=10, minute=10, second=0, microsecond=0)
        if target <= now:
            target = (target + timedelta(days=32)).replace(day=1)
        await asyncio.sleep((target - now).total_seconds())
        admin = funnel_daily._admin_id()
        for _ in range(30):            # если идёт другой расчёт — подождём
            if not _busy:
                break
            await asyncio.sleep(60)
        try:
            today = datetime.now(MSK).date()
            last = today.replace(day=1) - timedelta(days=1)
            start, end, title = _month(last.year, last.month, today)
            await send_top(app.bot, admin, start, end, title)
        except Exception as exc:
            log.exception("Monthly top failed")
            try:
                await app.bot.send_message(admin, f"❌ Топ товаров за месяц: {str(exc)[:300]}")
            except Exception:
                pass
        await asyncio.sleep(60)


def start(app: Application) -> None:
    if os.getenv("TOP_MONTHLY", "on").strip().lower() not in ("off", "0", "false", "no"):
        app.create_task(monthly_loop(app))


def html_escape(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def register(app: Application) -> None:
    app.add_handler(CommandHandler("profit", cmd_profit))
    app.add_handler(CommandHandler("top", cmd_top))
