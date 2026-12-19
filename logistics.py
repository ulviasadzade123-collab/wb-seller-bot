"""
Логистика WB: сколько стоит доставка каждого товара и как её снизить.

/logistics [дней]  — по отчёту WB о реализации (по умолчанию 30 дней) и заказам за 28 дней:
  • логистика и обратная логистика на 1 проданную пару, доля от реализации, средний коэффициент склада;
  • товары, где логистика съедает больше LOGISTICS_WARN_PCT % цены;
  • индекс локализации: доля заказов, отгруженных со склада в том же округе, что и покупатель
    (чем ниже, тем дороже логистика у WB);
  • где покупатели и где лежит товар — в какие склады отправлять.
"""
from __future__ import annotations

import io
import csv
import logging
import os
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from telegram import InputFile, Update
from telegram.ext import Application, CommandHandler, ContextTypes

import funnel_daily
import profit
import stock_plan
import usn
from finance import WBFinanceClient

log = logging.getLogger(__name__)

MSK = ZoneInfo("Europe/Moscow")
WARN_PCT = float(os.getenv("LOGISTICS_WARN_PCT", "25") or 25)
SHOW = 15
_busy = False

# склад WB → федеральный округ (по названию; неизвестные — «?»)
WAREHOUSE_OKRUG = (
    (("коледино", "подольск", "электросталь", "тула", "белые столбы", "чехов", "обухово", "вёшки", "вешки",
      "радумля", "софьино", "истра", "внуково", "domodedovo", "домодедово", "щербинка", "москва", "владимир",
      "рязань", "воронеж", "ярославль", "тверь", "котовск", "брянск", "белгород", "курск", "липецк", "иваново",
      "калуга", "кострома", "смоленск", "орел", "орёл", "тамбов"), "Центральный"),
    (("санкт-петербург", "спб", "шушары", "уткина заводь", "колпино", "мурманск", "архангельск", "вологда",
      "калининград", "псков", "новгород", "сыктывкар", "петрозаводск"), "Северо-Западный"),
    (("казань", "самара", "нижний новгород", "уфа", "пермь", "оренбург", "саратов", "пенза", "ижевск",
      "чебоксары", "ульяновск", "киров", "саранск", "тольятти", "сарапул"), "Приволжский"),
    (("краснодар", "ростов", "волгоград", "астрахань", "крым", "симферополь", "севастополь", "адыгея",
      "майкоп"), "Южный"),
    (("невинномысск", "пятигорск", "ставрополь", "махачкала", "грозный", "нальчик", "владикавказ"),
     "Северо-Кавказский"),
    (("екатеринбург", "нижний тагил", "челябинск", "тюмень", "сургут", "курган", "магнитогорск",
      "нижневартовск"), "Уральский"),
    (("новосибирск", "омск", "красноярск", "барнаул", "кемерово", "новокузнецк", "томск", "иркутск",
      "абакан", "чита", "улан-удэ"), "Сибирский"),
    (("хабаровск", "владивосток", "якутск", "благовещенск", "южно-сахалинск", "петропавловск"),
     "Дальневосточный"),
    (("актобе", "астана", "алматы", "атакент", "караганд", "шымкент", "ереван", "минск", "великий камень",
      "бишкек", "ташкент", "казахстан", "армения", "беларус"), "СНГ"),
)


def warehouse_okrug(name: str) -> str:
    low = str(name or "").lower()
    for words, okrug in WAREHOUSE_OKRUG:
        if any(w in low for w in words):
            return okrug
    return "?"


def _okrug(value: str) -> str:
    """«Приволжский федеральный округ» → «Приволжский»."""
    return str(value or "").replace("федеральный округ", "").strip() or "?"


# ---------------------------------------------------------------- расчёт
def finance_part(rows: list[dict]) -> list[dict]:
    """По товарам: продано, реализация, логистика, обратная, средний коэффициент склада."""
    items: dict[str, dict] = {}
    for row in rows:
        nm = str(row.get("nmId") or "").strip()
        if not nm or nm == "0":
            continue
        it = items.setdefault(nm, {"nm": nm, "sold": 0.0, "retail": 0.0, "logistics": 0.0, "rev": 0.0,
                                   "coef_sum": 0.0, "coef_n": 0})
        op = str(row.get("sellerOperName") or "")
        if op == "Продажа":
            it["sold"] += usn._num(row.get("quantity"))
            it["retail"] += usn._num(row.get("retailAmount"))
        elif op == "Возврат":
            it["sold"] -= usn._num(row.get("quantity"))
            it["retail"] -= usn._num(row.get("retailAmount"))
        elif op == "Доставка":
            bonus = str(row.get("bonusTypeName") or "")
            reverse = "От клиента" in bonus or "К продавцу" in bonus
            it["rev" if reverse else "logistics"] += usn._num(row.get("deliveryService"))
            coef = usn._num(row.get("warehouseLogisticsCoeff"))
            if coef and not reverse:
                it["coef_sum"] += coef
                it["coef_n"] += 1
    out = []
    for it in items.values():
        it["coef"] = it["coef_sum"] / it["coef_n"] if it["coef_n"] else 0
        it["per_unit"] = (it["logistics"] + it["rev"]) / it["sold"] if it["sold"] > 0 else 0
        it["pct"] = (it["logistics"] + it["rev"]) / it["retail"] * 100 if it["retail"] > 0 else 0
        out.append(it)
    return out


def is_fbs(order: dict) -> bool:
    return "продавц" in str(order.get("warehouseType") or "").lower()


def delivery_methods(rows: list[dict]) -> dict[str, dict]:
    """Доставка до покупателя по схемам (FBS / FBW / DBS…): стоимость за 1 доставку и средний коэффициент."""
    out: dict[str, dict] = {}
    for row in rows:
        if str(row.get("sellerOperName") or "") != "Доставка":
            continue
        bonus = str(row.get("bonusTypeName") or "")
        if "От клиента" in bonus or "К продавцу" in bonus:
            continue
        method = str(row.get("deliveryMethod") or "").split(",")[0].strip().upper() or "?"
        m = out.setdefault(method, {"cost": 0.0, "count": 0.0, "coef_sum": 0.0, "coef_n": 0})
        m["cost"] += usn._num(row.get("deliveryService"))
        m["count"] += usn._num(row.get("deliveryAmount")) or 1
        coef = usn._num(row.get("warehouseLogisticsCoeff"))
        if coef:
            m["coef_sum"] += coef
            m["coef_n"] += 1
    for m in out.values():
        m["per"] = m["cost"] / m["count"] if m["count"] else 0
        m["coef"] = m["coef_sum"] / m["coef_n"] if m["coef_n"] else 0
    return out


def localization(orders: list[dict], stocks: list[dict]) -> dict:
    """
    FBW: индекс локализации и заказы/остатки WB по округам.
    FBS: доля заказов, округ своего склада, где покупатели, какие товары чаще уходят далеко.
    """
    latest: dict[str, dict] = {}
    for row in orders:
        key = str(row.get("srid") or row.get("gNumber") or id(row))
        if key not in latest or str(row.get("lastChangeDate")) >= str(latest[key].get("lastChangeDate")):
            latest[key] = row
    seller_okrugs = {warehouse_okrug(str(r.get("warehouseName") or "").replace("FBS:", ""))
                     for r in stocks if r.get("fbs")} - {"?"}
    if os.getenv("FBS_OKRUG", "").strip():   # округ своего склада, если по названию склада не понять
        seller_okrugs = {os.getenv("FBS_OKRUG", "").strip()}
    fbw_orders: dict[str, int] = {}
    fbs_orders: dict[str, int] = {}
    fbs_nm: dict[str, dict] = {}
    local = total = 0
    for row in latest.values():
        if row.get("isCancel"):
            continue
        buyer = _okrug(row.get("oblastOkrugName"))
        if is_fbs(row):
            fbs_orders[buyer] = fbs_orders.get(buyer, 0) + 1
            nm = fbs_nm.setdefault(str(row.get("nmId")), {"article": row.get("supplierArticle") or "",
                                                          "total": 0, "far": 0, "okrugs": {}})
            nm["total"] += 1
            if seller_okrugs and buyer not in seller_okrugs:
                nm["far"] += 1
                nm["okrugs"][buyer] = nm["okrugs"].get(buyer, 0) + 1
            continue
        fbw_orders[buyer] = fbw_orders.get(buyer, 0) + 1
        wh = warehouse_okrug(row.get("warehouseName"))
        if buyer != "?" and wh != "?":
            total += 1
            local += wh == buyer
    by_okrug_stock: dict[str, int] = {}
    unknown_wh: set[str] = set()
    for row in stocks:
        qty = stock_plan._int(row.get("quantity"))
        if not qty or row.get("fbs"):   # свой склад — не склад WB
            continue
        okrug = warehouse_okrug(row.get("warehouseName"))
        if okrug == "?":
            unknown_wh.add(str(row.get("warehouseName")))
        by_okrug_stock[okrug] = by_okrug_stock.get(okrug, 0) + qty
    n_fbs, n_fbw = sum(fbs_orders.values()), sum(fbw_orders.values())
    return {"index": local / total * 100 if total else None, "orders": fbw_orders, "fbs_orders": fbs_orders,
            "fbs_share": n_fbs / (n_fbs + n_fbw) if n_fbs + n_fbw else 0, "seller_okrugs": sorted(seller_okrugs),
            "fbs_nm": fbs_nm, "stock": by_okrug_stock, "unknown": sorted(unknown_wh)}


# ---------------------------------------------------------------- текст
def _rub(v: float) -> str:
    return usn._rub(v)


def report_text(items: list[dict], loc: dict, articles: dict[str, str], days: int,
                methods: dict | None = None) -> str:
    logistics = sum(i["logistics"] for i in items)
    rev = sum(i["rev"] for i in items)
    retail = sum(i["retail"] for i in items)
    sold = sum(max(i["sold"], 0) for i in items)
    coefs = [i["coef"] for i in items if i["coef"]]
    lines = [f"🚚 Логистика WB за {days} дн.", "",
             f"Логистика: {_rub(logistics)} · обратная: {_rub(rev)}"
             + (f" · {(logistics + rev) / retail * 100:.0f}% от реализации" if retail > 0 else ""),
             f"На 1 проданную пару: {_rub((logistics + rev) / sold) if sold else '—'}"
             + (f" · средний коэффициент склада ×{sum(coefs) / len(coefs):.2f}" if coefs else "")]
    if loc["index"] is not None and loc["orders"]:
        lines.append(f"📍 Индекс локализации FBW: {loc['index']:.0f}% заказов со склада WB в своём округе"
                     + (" — низкий, WB берёт повышенную логистику" if loc["index"] < 60 else ""))
    heavy = sorted((i for i in items if i["pct"] >= WARN_PCT and i["sold"] > 0), key=lambda i: -i["pct"])
    if heavy:
        lines += ["", f"🔴 Логистика больше {WARN_PCT:.0f}% цены:"]
        for i in heavy[:SHOW]:
            lines.append(f"• {articles.get(i['nm'], i['nm'])}: {_rub(i['per_unit'])}/пара, {i['pct']:.0f}% цены"
                         + (f", обратная {_rub(i['rev'])}" if i["rev"] else "")
                         + (f", коэф. ×{i['coef']:.2f}" if i["coef"] else ""))
    methods = {k: v for k, v in (methods or {}).items() if v["count"]}
    if methods:
        lines += ["", "📦 Доставка до покупателя за 1 шт.: " + " · ".join(
            f"{k} {_rub(v['per'])}" + (f" (×{v['coef']:.2f})" if v["coef"] else "")
            for k, v in sorted(methods.items(), key=lambda kv: -kv[1]["count"]))]
    if loc["fbs_orders"]:
        n = sum(loc["fbs_orders"].values())
        home = ", ".join(loc["seller_okrugs"]) or "? (задайте FBS_OKRUG в Railway, например Уральский)"
        far = sum(v for k, v in loc["fbs_orders"].items() if loc["seller_okrugs"] and k not in loc["seller_okrugs"])
        lines += ["", f"🏠 FBS — {loc['fbs_share']:.0%} заказов, ваш склад: {home}"
                  + (f"; {far / n:.0%} покупателей в других округах" if loc["seller_okrugs"] else ""),
                  "Покупатели FBS: " + ", ".join(f"{k} {v / n:.0%}" for k, v in
                                                sorted(loc["fbs_orders"].items(), key=lambda kv: -kv[1])
                                                if k != "?")]
        fbs_cost, fbw_cost = (methods.get("FBS") or {}).get("per"), (methods.get("FBW") or {}).get("per")
        movers = sorted((v for v in loc["fbs_nm"].values() if v["far"] >= 10), key=lambda v: -v["far"])[:8]
        if movers:
            lines += ["", "💡 Хиты, которые часто едут далеко — часть можно держать на складах WB (FBW):"]
            for v in movers:
                top = max(v["okrugs"].items(), key=lambda kv: kv[1])[0] if v["okrugs"] else "?"
                saving = (v["far"] * (fbs_cost - fbw_cost)) if fbs_cost and fbw_cost and fbs_cost > fbw_cost else 0
                lines.append(f"• {v['article']}: {v['far']} из {v['total']} заказов за 28 дн. в другие округа, больше "
                             f"всего — {top}" + (f"; экономия ~{_rub(saving)}/мес." if saving else ""))
            if not (fbs_cost and fbw_cost):
                lines.append("Экономию посчитаю, когда в отчёте будут доставки и FBS, и FBW.")
    if loc["orders"]:
        total_orders = sum(loc["orders"].values()) or 1
        total_stock = sum(loc["stock"].values()) or 1
        lines += ["", "🗺 FBW (склады WB): заказы % / остаток %:"]
        for o in sorted(set(loc["orders"]) | set(loc["stock"]), key=lambda o: -loc["orders"].get(o, 0)):
            if o == "?":
                continue
            op = loc["orders"].get(o, 0) / total_orders * 100
            sp = loc["stock"].get(o, 0) / total_stock * 100
            mark = " ← мало товара" if op >= 5 and sp < op / 2 else \
                " ← товара больше, чем заказов" if sp > op * 2 and sp >= 10 else ""
            lines.append(f"• {o}: {op:.0f}% / {sp:.0f}%{mark}")
        if loc["unknown"]:
            lines.append("Склады без округа: " + ", ".join(loc["unknown"][:8]))
    lines += ["", "Что и сколько пополнить: /stock · возвраты по размерам: /returns"]
    return "\n".join(lines)


def build_csv(items: list[dict], articles: dict[str, str]) -> bytes:
    out = io.StringIO()
    w = csv.writer(out, delimiter=";")
    w.writerow(["Артикул", "nmId", "Продано", "Реализация", "Логистика", "Обратная логистика", "На пару",
                "% от реализации", "Средний коэф. склада"])
    for i in sorted(items, key=lambda i: -(i["logistics"] + i["rev"])):
        w.writerow([articles.get(i["nm"], ""), i["nm"], f"{i['sold']:g}", f"{i['retail']:.0f}",
                    f"{i['logistics']:.0f}", f"{i['rev']:.0f}", f"{i['per_unit']:.0f}", f"{i['pct']:.0f}",
                    f"{i['coef']:.2f}".replace(".", ",")])
    return out.getvalue().encode("utf-8-sig")


# ---------------------------------------------------------------- Telegram
async def cmd_logistics(update: Update, context: ContextTypes.DEFAULT_TYPE):
    global _busy
    if not funnel_daily._is_admin(update):
        return
    if _busy:
        await update.message.reply_text("⏳ Уже считаю логистику, дождитесь результата")
        return
    days = next((min(int(a), 90) for a in (context.args or []) if a.isdigit()), 30)
    chat_id = update.effective_chat.id
    await update.message.reply_text(f"⏳ Считаю логистику за {days} дн. (отчёт WB + заказы, до 5 минут)…")

    async def job():
        global _busy
        _busy = True
        try:
            now = datetime.now(MSK)
            rows = await WBFinanceClient().get_sales_report((now - timedelta(days=days - 1)).date(), now.date())
            stocks, orders = await stock_plan.load(now)
            items = finance_part(rows or [])
            loc = localization(orders, stocks)
            articles = {str(r.get("nmId")): r.get("supplierArticle") or "" for r in stocks + orders}
            for part in profit._chunks(report_text(items, loc, articles, days, delivery_methods(rows or []))):
                await context.bot.send_message(chat_id, part)
            await context.bot.send_document(chat_id, InputFile(io.BytesIO(build_csv(items, articles)),
                                                               f"logistics_{now:%Y-%m-%d}.csv"),
                                            caption="Логистика по товарам (CSV)")
        except Exception as exc:
            log.exception("Logistics report failed")
            await context.bot.send_message(chat_id, f"❌ Логистика: {str(exc)[:300]}")
        finally:
            _busy = False

    context.application.create_task(job())


def register(app: Application) -> None:
    app.add_handler(CommandHandler("logistics", cmd_logistics))
