"""
WB-магазин как коннектор для Claude (MCP-сервер): Claude читает данные магазина и предлагает изменения.

Адрес: {WEBAPP_URL}/mcp/<секрет> — команда /mcp присылает его админу. В claude.ai: Settings → Connectors →
Add custom connector → вставить адрес. Секрет: переменная MCP_SECRET (если не задана — выводится из токена бота;
сменить токен или MCP_SECRET = отозвать старую ссылку).

Чтение — сразу. Любое изменение в WB (цены, реклама, ставки, карточки, баркоды, габариты, остатки FBS,
ответы на отзывы и вопросы) Claude только ПРЕДЛАГАЕТ: бот присылает в Telegram «✅ Применить / ✖️ Отмена»,
и только после нажатия изменение уходит в WB. Удаления карточек нет.

Протокол: MCP Streamable HTTP (JSON-RPC 2.0, ответы application/json, без сессий).
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import os
import secrets
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from aiohttp import web
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import Application, CallbackQueryHandler, CommandHandler, ContextTypes

import funnel_daily

log = logging.getLogger(__name__)

EKB = ZoneInfo("Asia/Yekaterinburg")
MSK = ZoneInfo("Europe/Moscow")
PROTOCOLS = ("2025-06-18", "2025-03-26", "2024-11-05")
SERVER_INFO = {"name": "wb-shop", "version": "1.0.0"}
ACTION_TTL = 2 * 3600                       # предложение ждёт подтверждения 2 часа
MAX_PRICE_CHANGE = float(os.getenv("MCP_MAX_PRICE_CHANGE", "30") or 30)   # %, за одно изменение
MAX_BID = int(os.getenv("MCP_MAX_BID", "300") or 300)                     # ₽, потолок ставки
MAX_FBS_STOCK = 10000

INSTRUCTIONS = (
    "Магазин обуви на Wildberries. Инструменты get_* только читают. Инструменты propose_* ничего не меняют сразу: "
    "они отправляют владельцу в Telegram кнопку подтверждения, и изменение уходит в WB только после его нажатия. "
    "Перед предложением изменения покажи пользователю, что было и что станет. Результат — action_status.")


def secret() -> str:
    own = os.getenv("MCP_SECRET", "").strip()
    if own:
        return own
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    return hashlib.sha256(b"mcp:" + token.encode()).hexdigest()[:32] if token else ""


class ToolError(Exception):
    pass


# ---------------------------------------------------------------- помощники WB
def _wb():
    import photo_audit
    return photo_audit._wb


async def _cards() -> list[dict]:
    return await _wb().get_all_cards()


async def _card(key: str, cards: list[dict] | None = None) -> dict:
    import dims
    cards = cards if cards is not None else await _cards()
    found, _ = dims.match_cards(cards, [str(key).strip()])
    if len(found) != 1:
        raise ToolError(f"карточка «{key}» не найдена (нужен артикул продавца или nmID)" if not found
                        else f"по «{key}» найдено несколько карточек — уточните артикул")
    return found[0]


def _size(card: dict, size: str) -> dict:
    want = str(size).strip().lower()
    for s in card.get("sizes") or []:
        if want in (str(s.get("techSize") or "").lower(), str(s.get("wbSize") or "").lower()):
            return s
    sizes = ", ".join(str(s.get("techSize")) for s in card.get("sizes") or [])
    raise ToolError(f"у {card.get('vendorCode')} нет размера {size} (есть: {sizes})")


def _card_view(card: dict) -> dict:
    return {"nmID": card.get("nmID"), "article": card.get("vendorCode"), "title": card.get("title"),
            "brand": card.get("brand"), "subject": card.get("subjectName"),
            "description": str(card.get("description") or "")[:3000], "dimensions": card.get("dimensions"),
            "sizes": [{"size": s.get("techSize"), "wbSize": s.get("wbSize"), "chrtID": s.get("chrtID"),
                       "barcodes": s.get("skus")} for s in card.get("sizes") or []],
            "characteristics": [{"id": c.get("id"), "name": c.get("name"), "value": c.get("value")}
                                for c in card.get("characteristics") or []]}


# ---------------------------------------------------------------- чтение
async def get_shop_overview(refresh: bool = False) -> dict:
    import meeting
    return await meeting.gather_facts(bool(refresh))


async def find_product(query: str) -> dict:
    import dims
    import pricing
    cards = await _cards()
    found, _ = dims.match_cards(cards, [str(query).strip()])
    if not found:
        q = str(query).lower()
        found = [c for c in cards if q in str(c.get("title") or "").lower()][:10]
    if not found:
        raise ToolError(f"ничего не найдено по «{query}»")
    try:
        prices = await pricing.current_prices()
    except Exception as exc:
        prices, err = {}, str(exc)[:150]
    else:
        err = None
    out = []
    for c in found[:10]:
        view = _card_view(c)
        view["price"] = prices.get(str(c.get("nmID")))
        out.append(view)
    return {"cards": out, **({"price_error": err} if err else {})}


async def get_stock(article: str = "") -> dict:
    import stock_plan
    now = datetime.now(EKB)
    stocks, orders = await stock_plan.load(now)
    plan = stock_plan.build_plan(stocks, orders, now)
    key = str(article).strip().lower()
    rows = [r for r in plan if not key or key in (str(r["article"]).lower(), str(r["nm"]))]
    rows.sort(key=lambda r: (r["days"], r["article"]))
    return {"lead_days": stock_plan.LEAD_DAYS, "rows": [
        {"article": r["article"], "nm": r["nm"], "size": r["size"], "stock": r["stock"],
         "in_transit_from_client": r.get("from_client", 0), "orders_per_day": round(r["rate"], 2),
         "days_left": None if r["days"] == float("inf") else round(r["days"], 1), "send_to_wb": r["need"]}
        for r in rows[:300]]}


async def get_profit(days: int = 30) -> dict:
    import profit
    days = max(1, min(int(days or 30), 90))
    end = datetime.now(MSK).date() - timedelta(days=1)
    start = end - timedelta(days=days - 1)
    _, res, _ = await profit.compute_period(start, end)
    known = [r for r in res if r["profit"] is not None]
    return {"period": f"{start:%d.%m.%Y}–{end:%d.%m.%Y}", "total_profit": round(sum(r["profit"] for r in known)),
            "no_cost_price": [r["article"] for r in res if r["profit"] is None and r["units"]],
            "products": [{"article": r["article"], "nm": r["nm"], "units": r["units"], "returned": r["returned"],
                          "revenue": round(r["retail"]), "to_pay": round(r["for_pay"]),
                          "wb_costs": round(r["wb_costs"]), "cost_price": r["cost"],
                          "profit": round(r["profit"]) if r["profit"] is not None else None}
                         for r in sorted(res, key=lambda r: -(r["profit"] or 0))]}


async def get_ads(days: int = 7) -> dict:
    import meeting
    return await meeting._ads(datetime.now(EKB), max(1, min(int(days or 7), 30)))


async def get_penalties() -> dict:
    import meeting
    return await meeting._penalties()


async def get_reviews_questions() -> dict:
    wb = _wb()
    reviews = await wb.get_unanswered_reviews(50)
    questions = await wb.get_unanswered_questions(50)

    def prod(r):
        p = r.get("productDetails") or {}
        return {"article": p.get("supplierArticle"), "nm": p.get("nmId"), "name": p.get("productName")}
    return {"unanswered_reviews": [dict(prod(r), id=r.get("id"), stars=r.get("productValuation"),
                                        text=r.get("text"), pros=r.get("pros"), cons=r.get("cons"),
                                        date=r.get("createdDate")) for r in reviews],
            "unanswered_questions": [dict(prod(q), id=q.get("id"), text=q.get("text"), date=q.get("createdDate"))
                                     for q in questions]}


async def get_search_queries() -> dict:
    import meeting
    return await meeting._queries()


async def get_fbs_warehouses() -> dict:
    from wb_api import MARKETPLACE_BASE_URL
    rows = await _wb()._request("GET", "/api/v3/warehouses", base_url=MARKETPLACE_BASE_URL) or []
    return {"warehouses": [{"id": w.get("id"), "name": w.get("name")} for w in rows]}


# ---------------------------------------------------------------- предложения изменений
_actions: dict[str, dict] = {}


def _bot():
    import webapp
    return webapp._app.bot if webapp._app else None


async def _propose(title: str, preview: str, run) -> dict:
    """Сохраняет действие и шлёт админу кнопки. run — async () -> str (итог для Telegram и Claude)."""
    bot, admin = _bot(), funnel_daily._admin_id()
    if not bot or not admin:
        raise ToolError("бот не запущен или не задан TELEGRAM_ADMIN_ID")
    now = time.time()
    for k in [k for k, a in _actions.items() if now - a["created"] > 24 * 3600]:
        _actions.pop(k, None)
    aid = secrets.token_hex(4)
    _actions[aid] = {"id": aid, "title": title, "preview": preview, "run": run, "created": now, "status": "ждёт"}
    await bot.send_message(admin, f"🤖 Claude предлагает: {title}\n\n{preview}\n\nПрименить в WB?",
                           reply_markup=InlineKeyboardMarkup([[
                               InlineKeyboardButton("✅ Применить", callback_data=f"mcp:ok:{aid}"),
                               InlineKeyboardButton("✖️ Отмена", callback_data=f"mcp:no:{aid}")]]))
    return {"action_id": aid, "status": "ждёт подтверждения в Telegram", "preview": preview,
            "note": "В WB ничего не изменилось. Владелец должен нажать «Применить» в Telegram (действует 2 часа)."}


def price_change_ok(old_final: float, new_final: float, limit: float = MAX_PRICE_CHANGE) -> bool:
    return bool(old_final) and abs(new_final - old_final) / old_final * 100 <= limit


async def propose_price(article: str, final_price: float | None = None, price: int | None = None,
                        discount: int | None = None) -> dict:
    import pricing
    card = await _card(article)
    nm = str(card["nmID"])
    cur = (await pricing.current_prices()).get(nm)
    if not cur:
        raise ToolError("WB не вернул текущую цену товара")
    disc = int(cur["discount"] if discount is None else discount)
    if not 0 <= disc <= 95:
        raise ToolError("скидка должна быть от 0 до 95%")
    if final_price is not None:
        new_price = int(round(float(final_price) / (1 - disc / 100)))
    elif price is not None:
        new_price = int(price)
    else:
        new_price = int(cur["price"])
    if new_price <= 0:
        raise ToolError("цена должна быть больше нуля")
    new_final = round(new_price * (1 - disc / 100))
    if not price_change_ok(cur["final"], new_final):
        raise ToolError(f"изменение больше {MAX_PRICE_CHANGE:.0f}% за раз ({cur['final']:.0f} → {new_final} ₽) — "
                        "меняйте в несколько шагов или в кабинете WB")
    preview = (f"{card.get('vendorCode')} (nm {nm})\nЦена: {cur['price']:.0f} → {new_price} ₽\n"
               f"Скидка: {cur['discount']} → {disc}%\nДля покупателя до СПП: {cur['final']:.0f} → {new_final} ₽")

    async def run():
        await pricing.set_price(nm, new_price, disc)
        return f"Цена {card.get('vendorCode')}: {new_price} ₽, скидка {disc}% (→ {new_final} ₽). Обновится за несколько минут."
    return await _propose("изменить цену", preview, run)


async def propose_ads_state(campaign_id: int, action: str) -> dict:
    import ads
    if action not in ("pause", "start"):
        raise ToolError("action: pause или start")
    cid = int(campaign_id)
    known = {c["id"]: c for c in await ads.campaigns()}
    if cid not in known:
        raise ToolError(f"кампания {cid} не найдена среди идущих и на паузе")
    word = "Остановить" if action == "pause" else "Запустить"

    async def run():
        await ads._request("GET", f"/adv/v0/{action}", params={"id": cid})
        return f"Кампания {cid}: {'на паузе' if action == 'pause' else 'запущена'}"
    return await _propose(f"{word.lower()} рекламу", f"{word} кампанию {cid}", run)


async def propose_ads_bid(campaign_id: int, article: str, bid_rub: int) -> dict:
    import ads
    cid, bid = int(campaign_id), int(bid_rub)
    if not 1 <= bid <= MAX_BID:
        raise ToolError(f"ставка от 1 до {MAX_BID} ₽ (потолок — переменная MCP_MAX_BID)")
    if cid not in {c["id"] for c in await ads.campaigns()}:
        raise ToolError(f"кампания {cid} не найдена среди идущих и на паузе")
    card = await _card(article)
    nm = int(card["nmID"])

    async def run():
        await ads._request("PATCH", "/adv/v0/bids",
                           json={"bids": [{"advert_id": cid, "nm_bids": [{"nm": nm, "bid": bid}]}]})
        return f"Ставка {card.get('vendorCode')} в кампании {cid}: {bid} ₽"
    return await _propose("изменить ставку", f"Кампания {cid}, {card.get('vendorCode')} (nm {nm})\n"
                                              f"Новая ставка: {bid} ₽", run)


async def _save_card(nm: int, change) -> str:
    """Свежая карточка → change(card) → отправка в WB целиком."""
    import card_boost
    card = next((c for c in await _cards() if c.get("nmID") == nm), None)
    if not card:
        raise RuntimeError("карточка не найдена")
    await card_boost.update_card(change(card), [])
    return (f"{card.get('vendorCode')}: отправлено в WB, карточка на проверке — статус в кабинете через "
            "несколько минут")


async def propose_card_text(article: str, title: str | None = None, description: str | None = None,
                            characteristics: list[dict] | None = None) -> dict:
    card = await _card(article)
    if title is None and description is None and not characteristics:
        raise ToolError("нечего менять: title, description или characteristics")
    if title is not None and not 1 <= len(title) <= 60:
        raise ToolError("название — до 60 символов")
    if description is not None and not 1 <= len(description) <= 5000:
        raise ToolError("описание — до 5000 символов")
    chars = {}
    for ch in characteristics or []:
        try:
            chars[int(ch["id"])] = ch["value"]
        except (KeyError, TypeError, ValueError):
            raise ToolError("characteristics: [{id, value}] — id из find_product")
    names = {c.get("id"): c.get("name") for c in card.get("characteristics") or []}
    lines = [f"{card.get('vendorCode')} (nm {card['nmID']})"]
    if title is not None:
        lines.append(f"Название: «{card.get('title')}» → «{title}»")
    if description is not None:
        lines.append(f"Описание: {len(str(card.get('description') or ''))} → {len(description)} символов\n"
                     f"Новое: {description[:600]}{'…' if len(description) > 600 else ''}")
    for cid, value in chars.items():
        lines.append(f"{names.get(cid) or cid}: → {value}")

    def change(c: dict) -> dict:
        c = dict(c)
        if title is not None:
            c["title"] = title
        if description is not None:
            c["description"] = description
        if chars:
            old = [x for x in c.get("characteristics") or [] if x.get("id") not in chars]
            c["characteristics"] = old + [{"id": k, "value": v} for k, v in chars.items()]
        return c
    return await _propose("изменить карточку", "\n".join(lines), lambda: _save_card(card["nmID"], change))


async def propose_dimensions(articles: list[str], length: float, width: float, height: float,
                             weight_kg: float | None = None) -> dict:
    import dims
    try:
        _, d = dims.parse_set_args(["x", str(length), str(width), str(height)]
                                   + ([str(weight_kg)] if weight_kg is not None else []))
    except ValueError as exc:
        raise ToolError(str(exc))
    cards = await _cards()
    found, missing = dims.match_cards(cards, [str(a) for a in articles])
    if not found:
        raise ToolError("карточки не найдены: " + ", ".join(missing))
    preview = dims.preview_text(found, d, missing)
    nms = [c["nmID"] for c in found]

    async def run():
        out = []
        for nm in nms:
            try:
                out.append(await _save_card(nm, lambda c: dict(c, dimensions=dims.new_dims(c, d))))
            except Exception as exc:
                out.append(f"nm {nm}: ошибка — {str(exc)[:200]}")
        return "\n".join(out)
    return await _propose("изменить габариты", preview, run)


async def propose_barcodes(article: str, barcodes: dict) -> dict:
    import barcodes as bc
    cards = await _cards()
    card = await _card(article, cards)
    pairs = []
    for size, code in (barcodes or {}).items():
        try:
            pairs.append((str(size), bc.gtin_to_barcode(str(code))))
        except ValueError as exc:
            raise ToolError(f"{size}: {exc}")
    if len({c for _, c in pairs}) != len(pairs):
        raise ToolError("один GTIN указан для двух размеров")
    add, errors = bc.plan_changes(card, pairs, cards)
    if not add:
        raise ToolError("нечего добавлять: " + ("; ".join(errors) if errors else "баркоды уже есть"))
    preview = bc.preview_text(card, add, None, errors)

    async def run():
        fresh = await _cards()
        c = next((x for x in fresh if x.get("nmID") == card["nmID"]), None)
        if not c:
            raise RuntimeError("карточка не найдена")
        new_add, _ = bc.plan_changes(c, pairs, fresh)
        import card_boost
        await card_boost.update_card(bc.apply_changes(c, new_add, None), [])
        return f"{c.get('vendorCode')}: баркоды отправлены в WB, карточка на проверке"
    return await _propose("добавить баркоды", preview, run)


async def propose_fbs_stock(article: str, size: str, amount: int, warehouse_id: int | None = None) -> dict:
    from wb_api import MARKETPLACE_BASE_URL, WBAPIError
    amount = int(amount)
    if not 0 <= amount <= MAX_FBS_STOCK:
        raise ToolError(f"остаток от 0 до {MAX_FBS_STOCK}")
    card = await _card(article)
    s = _size(card, size)
    whs = (await get_fbs_warehouses())["warehouses"]
    if warehouse_id is None:
        if len(whs) != 1:
            raise ToolError("укажите warehouse_id: " + ", ".join(f"{w['id']} — {w['name']}" for w in whs))
        warehouse_id = whs[0]["id"]
    wh = next((w for w in whs if str(w["id"]) == str(warehouse_id)), None)
    if not wh:
        raise ToolError(f"склад {warehouse_id} не найден")
    chrt, skus = s.get("chrtID"), [str(x) for x in s.get("skus") or []]
    preview = (f"{card.get('vendorCode')} размер {s.get('techSize')}\nСклад FBS: {wh['name']} ({wh['id']})\n"
               f"Новый остаток: {amount} шт.")

    async def run():
        wb = _wb()
        path = f"/api/v3/stocks/{wh['id']}"
        try:
            await wb._request("PUT", path, base_url=MARKETPLACE_BASE_URL,
                              json={"stocks": [{"chrtId": int(chrt), "amount": amount}]})
        except (WBAPIError, TypeError, ValueError):
            if not skus:
                raise
            await wb._request("PUT", path, base_url=MARKETPLACE_BASE_URL,
                              json={"stocks": [{"sku": skus[0], "amount": amount}]})
        return f"Остаток {card.get('vendorCode')} {s.get('techSize')} на {wh['name']}: {amount} шт."
    return await _propose("изменить остаток FBS", preview, run)


async def propose_answer(kind: str, item_id: str, text: str) -> dict:
    if kind not in ("review", "question"):
        raise ToolError("kind: review или question")
    text = str(text or "").strip()
    if not 2 <= len(text) <= 5000:
        raise ToolError("пустой или слишком длинный ответ")
    wb = _wb()
    items = await (wb.get_unanswered_reviews(200) if kind == "review" else wb.get_unanswered_questions(200))
    item = next((i for i in items if str(i.get("id")) == str(item_id)), None)
    if not item:
        raise ToolError("не найден среди неотвеченных (get_reviews_questions)")
    p = item.get("productDetails") or {}
    who = "Отзыв" if kind == "review" else "Вопрос"
    stars = f" {'⭐' * int(item.get('productValuation') or 0)}" if kind == "review" else ""
    preview = (f"{who}{stars} — {p.get('supplierArticle') or p.get('nmId')}\n«{str(item.get('text') or '')[:500]}»\n\n"
               f"Ответ:\n{text}")

    async def run():
        if kind == "review":
            await wb.answer_review(str(item_id), text)
        else:
            await wb.answer_question(str(item_id), text)
        return f"{who}: ответ опубликован"
    return await _propose(f"ответить на {'отзыв' if kind == 'review' else 'вопрос'}", preview, run)


async def action_status(action_id: str = "") -> dict:
    rows = [a for a in _actions.values() if not action_id or a["id"] == action_id]
    return {"actions": [{"id": a["id"], "title": a["title"], "status": a["status"], "result": a.get("result"),
                         "created": datetime.fromtimestamp(a["created"], EKB).strftime("%d.%m %H:%M")}
                        for a in sorted(rows, key=lambda a: -a["created"])[:30]]}


# ---------------------------------------------------------------- описание инструментов
def _obj(props: dict, required: list[str] | None = None) -> dict:
    return {"type": "object", "properties": props, "required": required or [], "additionalProperties": False}


STR, INT, NUM, BOOL = {"type": "string"}, {"type": "integer"}, {"type": "number"}, {"type": "boolean"}
READ = {"readOnlyHint": True, "openWorldHint": True}
WRITE = {"readOnlyHint": False, "destructiveHint": False, "openWorldHint": True}

TOOLS = {
    "get_shop_overview": (get_shop_overview, READ, "Сводка магазина: вчерашние заказы, что заканчивается, неликвид, "
                          "прибыль 14 дней, убыточные товары, советы по ценам, штрафы, реклама 7 дней, отзывы 7 дней, "
                          "поисковые запросы. Кеш 15 минут; refresh=true — пересчитать (до 3 минут).",
                          _obj({"refresh": BOOL})),
    "find_product": (find_product, READ, "Карточка товара по артикулу продавца, nmID, баркоду или слову из названия: "
                     "название, описание, характеристики (id для изменения), размеры с chrtID и баркодами, габариты, "
                     "цена и скидка.", _obj({"query": STR}, ["query"])),
    "get_stock": (get_stock, READ, "Остатки по размерам (FBW + FBS), продажи в день, на сколько дней хватит и сколько "
                  "отправить. Без article — все товары, самые срочные первыми.", _obj({"article": STR})),
    "get_profit": (get_profit, READ, "Чистая прибыль по товарам за N дней (до 90) из отчётов реализации WB: выручка, "
                   "к перечислению, расходы WB, себестоимость.", _obj({"days": INT})),
    "get_ads": (get_ads, READ, "Рекламные кампании (id, статус) и окупаемость за N дней (до 30): расход, клики, "
                "заказы, ДРР, прибыль после рекламы.", _obj({"days": INT})),
    "get_penalties": (get_penalties, READ, "Штрафы WB за 30 дней: сумма, по причинам и товарам.", _obj({})),
    "get_reviews_questions": (get_reviews_questions, READ, "Неотвеченные отзывы и вопросы покупателей с id для ответа.",
                              _obj({})),
    "get_search_queries": (get_search_queries, READ, "Поисковые запросы покупателей WB (из файла /queries): топ и "
                           "растущие.", _obj({})),
    "get_fbs_warehouses": (get_fbs_warehouses, READ, "Свои склады FBS (id и название).", _obj({})),
    "action_status": (action_status, READ, "Статус предложенных изменений: ждёт / применено / отменено / ошибка.",
                      _obj({"action_id": STR})),
    "propose_price": (propose_price, WRITE, "Предложить новую цену (подтверждение в Telegram). final_price — цена для "
                      "покупателя до СПП (со скидкой продавца), либо price (до скидки) и/или discount (%). Не больше "
                      f"{MAX_PRICE_CHANGE:.0f}% изменения за раз.",
                      _obj({"article": STR, "final_price": NUM, "price": INT, "discount": INT}, ["article"])),
    "propose_ads_state": (propose_ads_state, WRITE, "Предложить остановить (pause) или запустить (start) рекламную "
                          "кампанию (подтверждение в Telegram).",
                          _obj({"campaign_id": INT, "action": {"type": "string", "enum": ["pause", "start"]}},
                               ["campaign_id", "action"])),
    "propose_ads_bid": (propose_ads_bid, WRITE, f"Предложить ставку (₽, до {MAX_BID}) для товара в кампании "
                        "(подтверждение в Telegram).", _obj({"campaign_id": INT, "article": STR, "bid_rub": INT},
                                                            ["campaign_id", "article", "bid_rub"])),
    "propose_card_text": (propose_card_text, WRITE, "Предложить изменить название (до 60 символов), описание и/или "
                          "характеристики карточки [{id, value}] (подтверждение в Telegram). Карточка уйдёт на "
                          "модерацию WB.", _obj({"article": STR, "title": STR, "description": STR, "characteristics": {
                              "type": "array", "items": {"type": "object", "properties": {"id": INT, "value": {}},
                                                         "required": ["id", "value"]}}}, ["article"])),
    "propose_dimensions": (propose_dimensions, WRITE, "Предложить габариты упаковки в см и вес брутто в кг для одной "
                           "или нескольких карточек (подтверждение в Telegram).",
                           _obj({"articles": {"type": "array", "items": STR}, "length": NUM, "width": NUM,
                                 "height": NUM, "weight_kg": NUM}, ["articles", "length", "width", "height"])),
    "propose_barcodes": (propose_barcodes, WRITE, "Предложить добавить баркоды (GTIN из Честного знака) по размерам: "
                         "{\"40\": \"04601234567890\"}. Старые баркоды остаются (подтверждение в Telegram).",
                         _obj({"article": STR, "barcodes": {"type": "object", "additionalProperties": STR}},
                              ["article", "barcodes"])),
    "propose_fbs_stock": (propose_fbs_stock, WRITE, "Предложить остаток размера на своём складе FBS (подтверждение в "
                          "Telegram). warehouse_id — из get_fbs_warehouses, если складов несколько.",
                          _obj({"article": STR, "size": STR, "amount": INT, "warehouse_id": INT},
                               ["article", "size", "amount"])),
    "propose_answer": (propose_answer, WRITE, "Предложить ответ на отзыв (kind=review) или вопрос (kind=question) по "
                       "id из get_reviews_questions (подтверждение в Telegram).",
                       _obj({"kind": {"type": "string", "enum": ["review", "question"]}, "item_id": STR, "text": STR},
                            ["kind", "item_id", "text"])),
}


def tools_list() -> list[dict]:
    return [{"name": name, "description": desc, "inputSchema": schema, "annotations": ann}
            for name, (_, ann, desc, schema) in TOOLS.items()]


async def call_tool(name: str, args: dict) -> dict:
    if name not in TOOLS:
        return {"content": [{"type": "text", "text": f"Нет инструмента {name}"}], "isError": True}
    func, _, _, schema = TOOLS[name]
    allowed = set(schema["properties"])
    try:
        result = await asyncio.wait_for(func(**{k: v for k, v in (args or {}).items() if k in allowed}), 280)
    except ToolError as exc:
        return {"content": [{"type": "text", "text": f"Ошибка: {exc}"}], "isError": True}
    except TypeError as exc:
        return {"content": [{"type": "text", "text": f"Неверные параметры: {exc}"}], "isError": True}
    except Exception as exc:
        log.exception("MCP tool %s failed", name)
        return {"content": [{"type": "text", "text": f"Ошибка WB/бота: {str(exc)[:400]}"}], "isError": True}
    return {"content": [{"type": "text", "text": json.dumps(result, ensure_ascii=False, default=str)}],
            "isError": False}


# ---------------------------------------------------------------- JSON-RPC
async def handle_rpc(msg: dict) -> dict | None:
    if not isinstance(msg, dict):
        return {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid Request"}}
    mid, method, params = msg.get("id"), msg.get("method"), msg.get("params") or {}
    if mid is None:          # уведомление (notifications/initialized и т.п.) — без ответа
        return None
    if method == "initialize":
        want = params.get("protocolVersion")
        result = {"protocolVersion": want if want in PROTOCOLS else PROTOCOLS[0],
                  "capabilities": {"tools": {"listChanged": False}}, "serverInfo": SERVER_INFO,
                  "instructions": INSTRUCTIONS}
    elif method == "ping":
        result = {}
    elif method == "tools/list":
        result = {"tools": tools_list()}
    elif method == "tools/call":
        result = await call_tool(str(params.get("name") or ""), params.get("arguments") or {})
    else:
        return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"Method not found: {method}"}}
    return {"jsonrpc": "2.0", "id": mid, "result": result}


def _authorized(request: web.Request) -> bool:
    want = secret()
    return bool(want) and hmac.compare_digest(request.match_info.get("secret", ""), want)


async def endpoint(request: web.Request) -> web.StreamResponse:
    if not _authorized(request):
        raise web.HTTPNotFound()
    if request.method != "POST":
        return web.Response(status=405, headers={"Allow": "POST"})
    try:
        body = await request.json()
    except ValueError:
        return web.json_response({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}},
                                 status=400)
    if isinstance(body, list):
        out = [r for r in [await handle_rpc(m) for m in body] if r is not None]
        return web.json_response(out) if out else web.Response(status=202)
    out = await handle_rpc(body)
    return web.json_response(out) if out is not None else web.Response(status=202)


def web_routes(server: web.Application) -> None:
    server.router.add_route("*", "/mcp/{secret}", endpoint)


# ---------------------------------------------------------------- бот
async def on_button(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    if not funnel_daily._is_admin(update):
        return
    _, verb, aid = query.data.split(":", 2)
    a = _actions.get(aid)
    await query.edit_message_reply_markup(None)
    if not a or a["status"] != "ждёт":
        await query.message.reply_text("Уже обработано или устарело (бот перезапускался?) — попросите Claude заново")
        return
    if time.time() - a["created"] > ACTION_TTL:
        a["status"] = "устарело"
        await query.message.reply_text("Прошло больше 2 часов — попросите Claude предложить заново")
        return
    if verb != "ok":
        a["status"] = "отменено"
        await query.message.reply_text(f"✖️ Отменено: {a['title']}")
        return
    a["status"] = "применяется"
    try:
        result = await a["run"]()
    except Exception as exc:
        log.exception("MCP action %s failed", aid)
        a.update(status="ошибка", result=str(exc)[:400])
        await query.message.reply_text(f"❌ {a['title']}: WB не принял — {str(exc)[:400]}")
        return
    a.update(status="применено", result=result)
    await query.message.reply_text(f"✅ {result}")


async def cmd_mcp(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not funnel_daily._is_admin(update):
        return
    import webapp
    if not webapp.URL.startswith("https://") or not secret():
        await update.message.reply_text("Не задан WEBAPP_URL (как для /app) — без него коннектор не работает.")
        return
    await update.message.reply_text(
        "🔌 Коннектор магазина для Claude\n\nclaude.ai → Settings → Connectors → Add custom connector → "
        f"имя «WB магазин», адрес:\n\n{webapp.URL.rstrip('/')}/mcp/{secret()}\n\n"
        "Ссылка = доступ к магазину: никому не пересылайте. Отозвать: задать в Railway новую переменную MCP_SECRET.\n"
        "Claude читает данные сразу, а любые изменения в WB присылает сюда кнопкой «✅ Применить».",
        disable_web_page_preview=True)


def register(app: Application) -> None:
    app.add_handler(CommandHandler("mcp", cmd_mcp))
    app.add_handler(CallbackQueryHandler(on_button, pattern=r"^mcp:(ok|no):"))
