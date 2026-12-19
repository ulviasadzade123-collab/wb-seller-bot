"""
Остатки и план отгрузки на WB по каждому товару и размеру.

/stock               — что закончится (WB + свой склад FBS), сколько пополнить, где лишний товар (+ CSV)
/stock <артикул>     — по размерам одного товара (артикул продавца или nmId)
/stock_value         — сколько денег в остатках: FBS, FBW, поставки FBW за STOCK_SUPPLY_DAYS дней (ещё не в продаже),
                       в пути к покупателю и возвраты × себестоимость из /cost (+ CSV)
Срочное входит в утренний брифинг (/brief); если BRIEF=off — в 9:30 (Екатеринбург) бот присылает срочное: что закончится
раньше, чем дойдёт поставка (STOCK_DAILY=off — выключить).

Скорость продаж: заказы без отмен за 7 и 28 дней (statistics-api /supplier/orders),
0,6 × скорость за 7 дней + 0,4 × за 28 дней — так видно начало и конец сезона.
Остаток: свои склады FBS (marketplace API) + /supplier/stocks или (если WB его отключил) отчёт «Остатки на складах» — на складах WB + едет от покупателя.
Нужно пополнить = скорость × (STOCK_LEAD_DAYS дней в пути + STOCK_COVER_DAYS дней запаса) − остаток.
"""
from __future__ import annotations

import asyncio
import csv
import io
import logging
import math
import os
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import httpx
from telegram import InputFile, Update
from telegram.ext import Application, CommandHandler, ContextTypes

import funnel_daily
import photo_audit
import wb_stats
from wb_api import MARKETPLACE_BASE_URL

log = logging.getLogger(__name__)

TZ = ZoneInfo("Asia/Yekaterinburg")
MSK = ZoneInfo("Europe/Moscow")
LEAD_DAYS = int(os.getenv("STOCK_LEAD_DAYS", "10") or 10)      # сколько идёт поставка до продажи на WB
COVER_DAYS = int(os.getenv("STOCK_COVER_DAYS", "30") or 30)    # на сколько дней продаж держать запас
OVERSTOCK_DAYS = int(os.getenv("STOCK_OVERSTOCK_DAYS", "120") or 120)
DAILY_HOUR, DAILY_MINUTE = 9, 30
SHOW = 20
MAX_MSG = 3900
_busy = False


def _int(value) -> int:
    try:
        return int(float(value or 0))
    except (TypeError, ValueError):
        return 0


# ---------------------------------------------------------------- данные
REMAINS_URL = "https://seller-analytics-api.wildberries.ru/api/v1/warehouse_remains"
# строки-итоги в отчёте об остатках, а не склады
_NOT_WAREHOUSE = ("в пути", "всего", "итого")


_remains_cache: dict = {}
_remains_lock = asyncio.Lock()
REMAINS_CACHE_MINUTES = 10


async def _get_429(client, url: str, **kwargs):
    """GET с ожиданием при 429: WB даёт отчёт об остатках 1 раз в минуту, скачивание — тоже."""
    for _ in range(4):
        r = await client.get(url, **kwargs)
        if r.status_code != 429:
            return r
        wait = _int(r.headers.get("X-RateLimit-Retry")) or 61
        await asyncio.sleep(min(max(wait, 5), 120))
    return r


async def warehouse_remains() -> list[dict]:
    """Отчёт об остатках с кешем на REMAINS_CACHE_MINUTES: /stock, /stock_value, брифинг и панель
    не упираются в лимит WB, одновременные запросы ждут один отчёт.

    Отдаёт копию: команды дописывают в список остатки FBS (stocks += fbs_stocks()), и без копии они
    оседали в кеше — следующая команда за 10 минут считала FBS дважды."""
    async with _remains_lock:
        cached = _remains_cache.get("rows")
        if cached is not None and time.time() - _remains_cache["at"] < REMAINS_CACHE_MINUTES * 60:
            return list(cached)
        rows = await _warehouse_remains()
        _remains_cache.update(rows=rows, at=time.time())
        return list(rows)


async def _warehouse_remains() -> list[dict]:
    """
    Остатки через отчёт «Остатки на складах» (seller-analytics-api, токен «Аналитика»):
    создать задание → дождаться → скачать. Ответ приводится к строкам как у /supplier/stocks
    (nmId, techSize, supplierArticle, subject, warehouseName, quantity, inWayToClient, inWayFromClient).
    """
    token = os.getenv("WB_SEO_API_TOKEN", "").strip() or os.getenv("WB_API_TOKEN_ALL", "").strip()
    if not token:
        raise RuntimeError("нет WB_SEO_API_TOKEN (доступ «Аналитика») для отчёта об остатках")
    headers = {"Authorization": token}
    params = {"locale": "ru", "groupBySa": "true", "groupByNm": "true", "groupByBarcode": "true",
              "groupBySize": "true"}
    async with httpx.AsyncClient(timeout=120) as client:
        r = await _get_429(client, REMAINS_URL, params=params, headers=headers)
        if r.status_code != 200:
            raise RuntimeError(f"отчёт об остатках WB: HTTP {r.status_code} {r.text[:200]}")
        task = ((r.json() or {}).get("data") or {}).get("taskId")
        if not task:
            raise RuntimeError(f"WB не дал задание на отчёт об остатках: {r.text[:200]}")
        for _ in range(60):
            await asyncio.sleep(6)   # статус — не чаще раза в 5 секунд
            st = await _get_429(client, f"{REMAINS_URL}/tasks/{task}/status", headers=headers)
            status = ((st.json() or {}).get("data") or {}).get("status") if st.status_code == 200 else ""
            if status == "done":
                break
            if status in ("canceled", "purged"):
                raise RuntimeError(f"отчёт об остатках WB: {status}")
        else:
            raise RuntimeError("отчёт об остатках WB не готов за 5 минут")
        dl = await _get_429(client, f"{REMAINS_URL}/tasks/{task}/download", headers=headers)
        if dl.status_code != 200:
            raise RuntimeError(f"отчёт об остатках WB: HTTP {dl.status_code} {dl.text[:200]}")
        items = dl.json() or []
    rows = []
    for it in items:
        # «В пути» отчёт отдаёт строками-«складами»: «В пути до получателей», «В пути возвраты на склад WB»
        way = {"to": 0, "from": 0}
        for wh in it.get("warehouses") or []:
            name = str(wh.get("warehouseName") or "").lower()
            if "в пути" in name:
                way["from" if "возврат" in name else "to"] += _int(wh.get("quantity"))
        base = {"nmId": it.get("nmId"), "techSize": it.get("techSize"), "supplierArticle": it.get("vendorCode"),
                "subject": it.get("subjectName"),
                "inWayToClient": max(_int(it.get("inWayToClient")), way["to"]),
                "inWayFromClient": max(_int(it.get("inWayFromClient")), way["from"]),
                "quantity": 0, "warehouseName": ""}
        first = True
        for wh in it.get("warehouses") or []:
            name = str(wh.get("warehouseName") or "")
            if any(w in name.lower() for w in _NOT_WAREHOUSE):
                continue
            row = dict(base, warehouseName=name, quantity=wh.get("quantity"))
            if not first:   # «в пути» — один раз на товар/размер
                row.update(inWayToClient=0, inWayFromClient=0)
            rows.append(row)
            first = False
        if first:
            rows.append(base)
    return rows


async def load_stocks() -> list[dict]:
    """Старый /supplier/stocks, если WB его ещё отдаёт; иначе — отчёт об остатках (аналитика)."""
    try:
        return await wb_stats.get("stocks", datetime(2019, 6, 20, tzinfo=MSK))
    except RuntimeError as exc:
        log.info("supplier/stocks unavailable (%s), using warehouse_remains", exc)
        return await warehouse_remains()


async def _fbs_batch(wb, warehouse_id, field: str, keys: list) -> list[dict]:
    out = []
    for i in range(0, len(keys), 1000):
        data = await wb._request("POST", f"/api/v3/stocks/{warehouse_id}", base_url=MARKETPLACE_BASE_URL,
                                 json={field: keys[i:i + 1000]})
        out.extend((data or {}).get("stocks") or [])
    return out


async def fbs_stocks() -> list[dict]:
    """Остатки на своих складах (FBS): marketplace API /api/v3/warehouses + /api/v3/stocks/{id} по баркодам."""
    wb = photo_audit._wb
    warehouses = await wb._request("GET", "/api/v3/warehouses", base_url=MARKETPLACE_BASE_URL) or []
    if not warehouses:
        return []
    by_sku: dict[str, dict] = {}
    by_chrt: dict[str, dict] = {}
    for card in await wb.get_all_cards():
        for size in card.get("sizes") or []:
            info = {"nmId": card.get("nmID"), "techSize": size.get("techSize") or "0",
                    "supplierArticle": card.get("vendorCode") or "", "subject": card.get("subjectName") or ""}
            for sku in size.get("skus") or []:
                by_sku[str(sku)] = info
            if size.get("chrtID"):
                by_chrt[str(size["chrtID"])] = info
    rows = []
    seen_wh = set()
    for wh in warehouses:
        if wh.get("id") in seen_wh:
            continue
        seen_wh.add(wh.get("id"))
        # WB переводит остатки FBS с баркодов на chrtId — пробуем баркоды, при ошибке chrtId
        try:
            field, mapping = "skus", by_sku
            stocks = await _fbs_batch(wb, wh["id"], field, list(by_sku))
        except Exception:
            field, mapping = "chrtIds", by_chrt
            stocks = await _fbs_batch(wb, wh["id"], field, [int(k) for k in by_chrt])
        rows += fbs_rows(stocks, mapping, f"FBS: {wh.get('name') or wh['id']}")
    return rows


def fbs_rows(stocks: list[dict], mapping: dict[str, dict], warehouse: str) -> list[dict]:
    """Остаток размера на складе — один, сколько бы баркодов у размера ни было.

    Остатки FBS у WB теперь на chrtId: запрос по каждому баркоду размера (старый 20… и GTIN) возвращает
    один и тот же остаток — суммировать их нельзя, иначе остаток удваивается."""
    per_size: dict[tuple, dict] = {}
    for st in stocks:
        info = mapping.get(str(st.get("sku") or st.get("chrtId")))
        amount = _int(st.get("amount"))
        if not info or not amount:
            continue
        key = (str(info.get("nmId")), str(info.get("techSize")))
        row = per_size.get(key)
        if row is None or amount > row["quantity"]:
            per_size[key] = dict(info, warehouseName=warehouse, quantity=amount, fbs=True)
    return list(per_size.values())


async def load(now: datetime) -> tuple[list[dict], list[dict]]:
    stocks = await load_stocks()
    try:
        stocks += await fbs_stocks()
    except Exception:
        log.exception("FBS stocks failed")
    orders = await wb_stats.get("orders", now - timedelta(days=28), flag=0)
    return stocks, orders


def build_plan(stocks: list[dict], orders: list[dict], now: datetime) -> list[dict]:
    """Строка на (nmId, размер): остаток, скорость, дней хватит, сколько отправить."""
    items: dict[tuple[str, str], dict] = {}

    def item(row) -> dict:
        key = (str(row.get("nmId") or ""), str(row.get("techSize") or "0"))
        return items.setdefault(key, {"nm": key[0], "size": key[1], "article": row.get("supplierArticle") or "",
                                      "subject": row.get("subject") or "", "stock": 0, "wb": 0, "fbs": 0,
                                      "to_client": 0, "from_client": 0, "o7": 0, "o28": 0, "o28_fbs": 0,
                                      "warehouses": {}})

    for row in stocks:
        it = item(row)
        qty = _int(row.get("quantity"))
        it["stock"] += qty
        it["fbs" if row.get("fbs") else "wb"] += qty
        it["to_client"] += _int(row.get("inWayToClient"))
        it["from_client"] += _int(row.get("inWayFromClient"))
        if qty:
            wh = row.get("warehouseName") or "?"
            it["warehouses"][wh] = it["warehouses"].get(wh, 0) + qty

    # flag=0 отдаёт заказ при каждом изменении — берём последнюю версию по srid
    latest: dict[str, dict] = {}
    for row in orders:
        key = str(row.get("srid") or row.get("gNumber") or id(row))
        if key not in latest or str(row.get("lastChangeDate")) >= str(latest[key].get("lastChangeDate")):
            latest[key] = row
    week_ago = now - timedelta(days=7)
    for row in latest.values():
        if row.get("isCancel"):
            continue
        it = item(row)
        it["o28"] += 1
        if "продавц" in str(row.get("warehouseType") or "").lower():
            it["o28_fbs"] += 1
        when = wb_stats.parse_time(row.get("date"))
        if when and when >= week_ago:
            it["o7"] += 1

    plan = []
    for it in items.values():
        rate = 0.6 * it["o7"] / 7 + 0.4 * it["o28"] / 28
        have = it["stock"] + it["from_client"]
        it["rate"] = rate
        it["days"] = have / rate if rate else math.inf
        it["need"] = max(0, math.ceil(rate * (LEAD_DAYS + COVER_DAYS) - have))
        it["trend"] = (it["o7"] / 7) / (it["o28"] / 28) if it["o28"] else 0
        plan.append(it)
    return plan


# ---------------------------------------------------------------- текст
def _days(d: float) -> str:
    return "∞" if d == math.inf else f"{d:.0f} дн."


def _by_article(rows: list[dict]) -> dict[str, list[dict]]:
    out: dict[str, list[dict]] = {}
    for r in rows:
        out.setdefault(r["article"] or r["nm"], []).append(r)
    return out


def _sizes(rows: list[dict], key: str) -> str:
    return ", ".join(f"{r['size']}×{r[key]}" for r in sorted(rows, key=lambda r: r["size"]))


def urgent_text(plan: list[dict]) -> str:
    urgent = [r for r in plan if r["rate"] > 0 and r["days"] <= LEAD_DAYS]
    if not urgent:
        return ""
    lines = [f"🚨 Закончится раньше, чем дойдёт поставка ({LEAD_DAYS} дн.), WB + свой склад:"]
    for article, rows in sorted(_by_article(urgent).items(), key=lambda kv: -sum(r["rate"] for r in kv[1])):
        lost = sum(r["rate"] for r in rows if r["stock"] == 0)
        lines.append(f"• {article}: пополнить {_sizes(rows, 'need')}"
                     + (f" — уже нет в наличии, теряется ~{lost:.1f} заказа/день" if lost else ""))
    return "\n".join(lines)


def report_text(plan: list[dict]) -> str:
    to_send = [r for r in plan if r["need"] > 0]
    soon = [r for r in to_send if LEAD_DAYS < r["days"] <= LEAD_DAYS + 14]
    over = [r for r in plan if r["days"] != math.inf and r["days"] > OVERSTOCK_DAYS and r["stock"] >= 10]
    dead = [r for r in plan if r["rate"] == 0 and r["stock"] >= 5]
    orders28, fbs28 = sum(r["o28"] for r in plan), sum(r["o28_fbs"] for r in plan)
    lines = [f"📦 Остатки и пополнение (поставка {LEAD_DAYS} дн. + запас {COVER_DAYS} дн.)", "",
             f"На складах WB: {sum(r['wb'] for r in plan)} шт. · на своём складе (FBS): {sum(r['fbs'] for r in plan)} шт.",
             f"Заказов за 28 дн.: {orders28}" + (f" (FBS {fbs28 / orders28:.0%})" if orders28 else ""),
             f"📤 Нужно пополнить: {sum(r['need'] for r in to_send)} шт. по {len(_by_article(to_send))} товарам "
             "(дозаказать/привезти на свой склад или отправить на WB)"]
    urgent = urgent_text(plan)
    if urgent:
        lines += ["", urgent]
    if soon:
        lines += ["", "🟡 Закончится в ближайшие 2 недели:"]
        for article, rows in list(_by_article(soon).items())[:SHOW]:
            lines.append(f"• {article}: хватит на {_days(min(r['days'] for r in rows))}, "
                         f"пополнить {_sizes(rows, 'need')}")
    growing = sorted((r for r in plan if r["o28"] >= 8 and r["trend"] >= 1.5), key=lambda r: -r["trend"])
    if growing:
        lines += ["", "📈 Спрос растёт (за 7 дней быстрее, чем в среднем за 28):"]
        for article, rows in list(_by_article(growing).items())[:10]:
            lines.append(f"• {article}: ×{max(r['trend'] for r in rows):.1f}")
    if over:
        lines += ["", f"🟠 Лишний товар (хватит больше чем на {OVERSTOCK_DAYS} дн.) — не отправлять, думать об акции:"]
        for article, rows in list(_by_article(over).items())[:SHOW]:
            lines.append(f"• {article}: {sum(r['stock'] for r in rows)} шт.")
    if dead:
        lines += ["", "⚫ Лежит без заказов 28 дней:"]
        for article, rows in list(_by_article(dead).items())[:SHOW]:
            wb_qty = sum(r["wb"] for r in rows)
            lines.append(f"• {article}: {sum(r['stock'] for r in rows)} шт."
                         + (f" (на WB {wb_qty} — платим за хранение)" if wb_qty else " (свой склад)"))
    lines += ["", "По размерам: /stock <артикул>. Весь план — в CSV ниже."]
    return "\n".join(lines)


def article_text(plan: list[dict], key: str) -> str:
    low = key.lower()
    rows = [r for r in plan if r["nm"] == key or r["article"].lower() == low]
    if not rows:
        return f"Товар «{key}» не найден в остатках и заказах WB"
    lines = [f"📦 {rows[0]['article']} ({rows[0]['nm']}) — по размерам", "",
             "Размер | WB | FBS | заказов 7/28 дн. | хватит | пополнить"]
    for r in sorted(rows, key=lambda r: r["size"]):
        lines.append(f"{r['size']} | {r['wb']} | {r['fbs']} | {r['o7']}/{r['o28']} | {_days(r['days'])} | {r['need']}")
    warehouses: dict[str, int] = {}
    for r in rows:
        for wh, q in r["warehouses"].items():
            warehouses[wh] = warehouses.get(wh, 0) + q
    if warehouses:
        lines += ["", "Склады: " + ", ".join(f"{wh} {q}" for wh, q in sorted(warehouses.items(), key=lambda x: -x[1]))]
    return "\n".join(lines)


def build_csv(plan: list[dict]) -> bytes:
    out = io.StringIO()
    w = csv.writer(out, delimiter=";")
    w.writerow(["Артикул", "nmId", "Размер", "Предмет", "Остаток WB", "Свой склад FBS", "Едет от покупателя",
                "Заказов 7 дн.", "Заказов 28 дн.", "Из них FBS", "В день", "Хватит дней", "Пополнить", "Склады"])
    for r in sorted(plan, key=lambda r: (-r["need"], r["article"], r["size"])):
        w.writerow([r["article"], r["nm"], r["size"], r["subject"], r["wb"], r["fbs"], r["from_client"], r["o7"],
                    r["o28"], r["o28_fbs"],
                    f"{r['rate']:.2f}".replace(".", ","), "" if r["days"] == math.inf else f"{r['days']:.0f}",
                    r["need"], ", ".join(f"{wh} {q}" for wh, q in r["warehouses"].items())])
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


async def cmd_stock(update: Update, context: ContextTypes.DEFAULT_TYPE):
    global _busy
    if not funnel_daily._is_admin(update):
        return
    if _busy:
        await update.message.reply_text("⏳ Уже считаю остатки, дождитесь результата")
        return
    key = " ".join(context.args or []).strip()
    chat_id = update.effective_chat.id
    await update.message.reply_text("⏳ Беру остатки и заказы WB (лимит WB — 1 запрос в минуту, до 2–3 минут)…")

    async def job():
        global _busy
        _busy = True
        try:
            now = datetime.now(MSK)
            plan = build_plan(*await load(now), now)
            if key:
                await context.bot.send_message(chat_id, article_text(plan, key))
                return
            for part in _chunks(report_text(plan)):
                await context.bot.send_message(chat_id, part)
            await context.bot.send_document(chat_id, InputFile(io.BytesIO(build_csv(plan)),
                                                               f"stock_plan_{now:%Y-%m-%d}.csv"),
                                            caption="План отгрузки по размерам (CSV, открывается в Excel)")
        except Exception as exc:
            log.exception("Stock plan failed")
            await context.bot.send_message(chat_id, f"❌ Остатки: {str(exc)[:300]}")
        finally:
            _busy = False

    context.application.create_task(job())


# ---------------------------------------------------------------- поставки FBW, ещё не на складе
SUPPLIES_URL = "https://supplies-api.wildberries.ru/api/v1/supplies"
SUPPLY_DAYS = int(os.getenv("STOCK_SUPPLY_DAYS", "14") or 14)
SUPPLY_STATUS = {2: "запланирована", 3: "отгрузка разрешена", 4: "идёт приёмка", 5: "принята",
                 6: "отгружена на воротах"}


async def fbw_supplies(days: int = SUPPLY_DAYS) -> list[dict]:
    """Товары из поставок FBW за days дней, которых ещё нет в продаже на складе WB (API «Поставки»):
    количество в поставке − готово к продаже (до начала приёмки — всё количество)."""
    import fbw_slots   # токены с доступом «Поставки»
    now = datetime.now(MSK)
    body = {"dates": [{"from": (now - timedelta(days=days)).strftime("%Y-%m-%d"),
                       "till": now.strftime("%Y-%m-%d"), "type": "createDate"}],
            "statusIDs": list(SUPPLY_STATUS)}
    errors = []
    async with httpx.AsyncClient(timeout=60) as client:
        for token in fbw_slots._tokens() or [""]:
            headers = {"Authorization": token}
            r = await client.post(SUPPLIES_URL, params={"limit": 1000}, json=body, headers=headers)
            if r.status_code in (401, 403):
                errors.append(f"HTTP {r.status_code}")
                continue
            if r.status_code != 200:
                raise RuntimeError(f"поставки WB: HTTP {r.status_code} {r.text[:200]}")
            rows = []
            for sup in r.json() or []:
                status = _int(sup.get("statusID"))
                sid = sup.get("supplyID") or sup.get("preorderID")
                if not sid:
                    continue
                g = await client.get(f"{SUPPLIES_URL}/{sid}/goods", headers=headers,
                                     params={"limit": 1000, "isPreorderID": str(not sup.get("supplyID")).lower()})
                if g.status_code == 429:
                    await asyncio.sleep(3)
                    g = await client.get(f"{SUPPLIES_URL}/{sid}/goods", headers=headers,
                                         params={"limit": 1000,
                                                 "isPreorderID": str(not sup.get("supplyID")).lower()})
                if g.status_code != 200:
                    raise RuntimeError(f"товары поставки {sid}: HTTP {g.status_code} {g.text[:150]}")
                for it in g.json() or []:
                    qty = _int(it.get("quantity"))
                    if "readyForSaleQuantity" in it:
                        pending = qty - _int(it.get("readyForSaleQuantity"))
                    else:   # без поля: принятая поставка уже в остатках, иначе — всё ещё в пути
                        pending = 0 if status == 5 else qty - _int(it.get("acceptedQuantity"))
                    if pending > 0:
                        rows.append({"nmId": it.get("nmID"), "supplierArticle": it.get("vendorCode") or "",
                                     "techSize": it.get("techSize") or "0", "quantity": pending, "supply": sid,
                                     "status": SUPPLY_STATUS.get(status, str(status))})
            return rows
    raise RuntimeError("нет токена с доступом «Поставки» (" + ", ".join(errors) + ")")


# ---------------------------------------------------------------- стоимость остатков по себестоимости
def _costs() -> dict[str, float]:
    """nmId → себестоимость из /cost (таблица product_costs в общей базе бота)."""
    import sqlite3
    import storage
    try:
        with sqlite3.connect(storage.DB) as c:
            return {str(nm): float(cost) for nm, cost in c.execute("SELECT nm_id, cost FROM product_costs")}
    except sqlite3.Error:
        return {}


def value_report(stocks: list[dict], costs: dict[str, float],
                 supplies: list[dict] | None = None) -> tuple[str, bytes]:
    """Остатки FBS / FBW / в пути / поставки FBW × себестоимость: текст и CSV по артикулам."""
    rows: dict[str, dict] = {}
    for sup in supplies or []:   # поставки — отдельной колонкой, как остаток с пометкой
        stocks = stocks + [dict(sup, quantity=0, supplyQty=sup["quantity"])]
    for st in stocks:
        nm = str(st.get("nmId") or "")
        r = rows.setdefault(nm, {"nm": nm, "article": st.get("supplierArticle") or "", "fbs": 0, "fbw": 0,
                                 "to_client": 0, "from_client": 0, "supply": 0})
        r["fbs" if st.get("fbs") else "fbw"] += _int(st.get("quantity"))
        r["to_client"] += _int(st.get("inWayToClient"))
        r["from_client"] += _int(st.get("inWayFromClient"))
        r["supply"] += _int(st.get("supplyQty"))
    rows = {nm: r for nm, r in rows.items()
            if r["fbs"] or r["fbw"] or r["to_client"] or r["from_client"] or r["supply"]}
    total = {"fbs": 0.0, "fbw": 0.0, "supply": 0.0, "to": 0.0, "from": 0.0}
    units = {"fbs": 0, "fbw": 0, "supply": 0, "to": 0, "from": 0}
    missing = []
    for r in rows.values():
        cost = costs.get(r["nm"])
        r["cost"] = cost
        way = r["to_client"] + r["from_client"] + r["supply"]
        units["fbs"] += r["fbs"]; units["fbw"] += r["fbw"]; units["supply"] += r["supply"]
        units["to"] += r["to_client"]; units["from"] += r["from_client"]
        if cost is None:
            missing.append(r)
            r["value"] = None
            continue
        total["fbs"] += r["fbs"] * cost
        total["fbw"] += r["fbw"] * cost
        total["supply"] += r["supply"] * cost
        total["to"] += r["to_client"] * cost
        total["from"] += r["from_client"] * cost
        r["value"] = (r["fbs"] + r["fbw"] + way) * cost
    rub = lambda v: f"{v:,.0f} ₽".replace(",", " ")   # noqa: E731
    lines = ["📦 Остатки по себестоимости (закупочной цене из /cost)", "",
             f"🏠 FBS (свой склад): {units['fbs']} шт — {rub(total['fbs'])}",
             f"🏬 FBW (склады WB): {units['fbw']} шт — {rub(total['fbw'])}",
             f"🚛 Поставки на склады WB (ещё не в продаже): {units['supply']} шт — {rub(total['supply'])}",
             f"🚚 Едет к покупателю: {units['to']} шт — {rub(total['to'])}",
             f"↩️ Едет обратно (возвраты): {units['from']} шт — {rub(total['from'])}",
             f"💰 Итого: {sum(units.values())} шт — {rub(sum(total.values()))}"]
    top = sorted((r for r in rows.values() if r["value"]), key=lambda r: -r["value"])[:15]
    if top:
        lines += ["", "Больше всего денег лежит в:"]
        lines += [f"• {r['article'] or r['nm']}: {r['fbs'] + r['fbw'] + r['supply'] + r['to_client'] + r['from_client']} шт × "
                  f"{rub(r['cost'])} = {rub(r['value'])}" for r in top]
    if missing:
        n = sum(r["fbs"] + r["fbw"] + r["supply"] + r["to_client"] + r["from_client"] for r in missing)
        lines += ["", f"⚠️ Нет себестоимости у {len(missing)} товаров ({n} шт) — они не вошли в сумму: "
                      + ", ".join(r["article"] or r["nm"] for r in missing[:15])
                      + ("…" if len(missing) > 15 else "") + ". Добавьте: /cost"]
    out = io.StringIO()
    w = csv.writer(out, delimiter=";")
    w.writerow(["Артикул", "nmId", "FBS шт", "FBW шт", "Поставка FBW шт", "К покупателю шт", "Возвраты шт",
                "Себестоимость", "Сумма"])
    for r in sorted(rows.values(), key=lambda r: -(r["value"] or 0)):
        w.writerow([r["article"], r["nm"], r["fbs"], r["fbw"], r["supply"], r["to_client"], r["from_client"],
                    "" if r["cost"] is None else f"{r['cost']:g}".replace(".", ","),
                    "" if r["value"] is None else f"{r['value']:.0f}"])
    return "\n".join(lines), out.getvalue().encode("utf-8-sig")


async def cmd_stock_value(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not funnel_daily._is_admin(update):
        return
    chat_id = update.effective_chat.id
    await update.message.reply_text("⏳ Считаю остатки FBS и FBW по себестоимости (до 1–2 минут)…")

    async def job():
        try:
            stocks = await load_stocks()
            fbs_error = ""
            try:
                stocks += await fbs_stocks()
            except Exception as exc:
                log.exception("FBS stocks for stock value failed")
                fbs_error = f"\n\n⚠️ Остатки FBS не пришли: {str(exc)[:150]}"
            supplies, supply_error = [], ""
            try:
                supplies = await fbw_supplies()
            except Exception as exc:
                log.exception("FBW supplies for stock value failed")
                supply_error = f"\n\n⚠️ Поставки FBW не пришли: {str(exc)[:150]}"
            text, csv_bytes = value_report(stocks, _costs(), supplies)
            if supplies:
                sids = sorted({(str(s["supply"]), s["status"]) for s in supplies})
                text += "\n\nПоставки FBW за " + f"{SUPPLY_DAYS} дн. (ещё не в продаже): " + ", ".join(
                    f"№{sid} — {st}" for sid, st in sids[:10])
            for part in _chunks(text + fbs_error + supply_error):
                await context.bot.send_message(chat_id, part)
            await context.bot.send_document(chat_id, InputFile(io.BytesIO(csv_bytes),
                                                               f"stock_value_{datetime.now(MSK):%Y-%m-%d}.csv"),
                                            caption="Остатки по себестоимости по артикулам (CSV)")
        except Exception as exc:
            log.exception("Stock value failed")
            await context.bot.send_message(chat_id, f"❌ Стоимость остатков: {str(exc)[:300]}")

    context.application.create_task(job())


async def daily_loop(app: Application) -> None:
    while True:
        now = datetime.now(TZ)
        target = now.replace(hour=DAILY_HOUR, minute=DAILY_MINUTE, second=0, microsecond=0)
        if target <= now:
            target += timedelta(days=1)
        await asyncio.sleep((target - now).total_seconds())
        try:
            msk = datetime.now(MSK)
            text = urgent_text(build_plan(*await load(msk), msk))
            if text:
                await app.bot.send_message(funnel_daily._admin_id(), text + "\n\nВесь план: /stock")
        except Exception:
            log.exception("Daily stock check failed")
        await asyncio.sleep(60)


def start(app: Application) -> None:
    # срочное по остаткам уже входит в утренний брифинг (brief.py) — отдельно шлём, только если он выключен
    brief_on = os.getenv("BRIEF", "on").strip().lower() not in ("off", "0", "false", "no")
    if not brief_on and os.getenv("STOCK_DAILY", "on").strip().lower() not in ("off", "0", "false", "no"):
        app.create_task(daily_loop(app))


def register(app: Application) -> None:
    app.add_handler(CommandHandler("stock", cmd_stock))
    app.add_handler(CommandHandler("stock_value", cmd_stock_value))
