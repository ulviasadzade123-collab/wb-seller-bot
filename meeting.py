"""
Планёрка с ИИ-сотрудниками — живой голосовой разговор в браузере ноутбука (Chrome / Яндекс Браузер).

/meet — бот присылает ссылку (действует 12 часов). На странице: «Начать планёрку» — каждый сотрудник
голосом докладывает свою часть по свежим данным магазина; потом говорите в микрофон по-русски
(распознаёт сам браузер, бесплатно), отвечает тот, к кому обратились, или тот, чья это тема.

Сотрудники: Аналитик (продажи, прибыль), Логист (остатки, поставки, штрафы), Маркетолог (реклама),
Клиентский менеджер (отзывы), Трендовик (поисковые запросы). Они только советуют — ничего в WB не меняют.

Нужно: WEBAPP_URL (как для /app) и рабочий ANTHROPIC_API_KEY (/ai_test). Голоса — Microsoft Edge (бесплатно).
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import os
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from aiohttp import web
from telegram import Update
from telegram.ext import Application, CommandHandler, ContextTypes

import funnel_daily
import product_match

log = logging.getLogger(__name__)

EKB = ZoneInfo("Asia/Yekaterinburg")
MSK = ZoneInfo("Europe/Moscow")
PAGE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "meet.html")
LINK_HOURS = 12
FACTS_MINUTES = 15
MAX_HISTORY = 30

ROLES = {
    "analyst": {"name": "Аналитик", "emoji": "📊", "voice": "ru-RU-DmitryNeural", "pitch": "+0Hz", "rate": "+5%",
                "focus": "продажи, выручка, прибыль, убыточные товары, цены"},
    "logist": {"name": "Логист", "emoji": "📦", "voice": "ru-RU-SvetlanaNeural", "pitch": "+0Hz", "rate": "+5%",
               "focus": "остатки, что закончится, что отправить на склад WB, неликвид, штрафы"},
    "marketer": {"name": "Маркетолог", "emoji": "📣", "voice": "ru-RU-DmitryNeural", "pitch": "-8Hz", "rate": "+10%",
                 "focus": "реклама WB: какие кампании окупаются, какие съедают прибыль, ставки"},
    "client": {"name": "Клиентский менеджер", "emoji": "💬", "voice": "ru-RU-DariyaNeural", "pitch": "+0Hz",
               "rate": "+5%", "focus": "отзывы и оценки, жалобы покупателей, возвраты"},
    "trends": {"name": "Трендовик", "emoji": "🔎", "voice": "ru-RU-SvetlanaNeural", "pitch": "+12Hz", "rate": "+10%",
               "focus": "поисковые запросы покупателей, что растёт, сезон, идеи новых товаров"},
}

SYSTEM = """Ты играешь команду сотрудников интернет-магазина обуви на Wildberries на утренней планёрке.
Руководитель — генеральный директор. Говорит по-русски голосом, его речь распознаётся автоматически,
поэтому в ней бывают ошибки распознавания — понимай по смыслу.

Сотрудники (id: имя — зона ответственности):
{roles}

Правила:
- Отвечай только по фактам из JSON ниже. Нет данных — честно скажи, чего не хватает и какой командой бота это посмотреть.
- Это устная речь: 1–3 коротких предложения на сотрудника, без списков, markdown, эмодзи и ссылок.
  Числа округляй («около сорока тысяч рублей»), артикулы называй как есть.
- Сотрудники говорят, только когда руководитель даёт слово. Отвечает ровно один — хозяин темы вопроса по зонам выше
  (реклама — маркетолог, остатки и штрафы — логист, отзывы — клиентский менеджер и т.д.). Обратились по имени
  и вопрос из его зоны — отвечает он. Обратились по имени, но вопрос из чужой зоны — он одной фразой передаёт слово
  хозяину темы, и отвечает хозяин темы. Не отвечай за чужую зону.
- Несколько сотрудников — только если руководитель явно просит всех или нескольких («все», «каждый», «по очереди»,
  «докладывайте»): тогда каждый говорит только о своей зоне.
- Никто не перебивает и не добавляет сам. Если другому сотруднику по его зоне есть что-то важное к ответу —
  положи это в raised (не больше двух, без повторов ответа): он «поднимает руку», и его текст прозвучит,
  только если руководитель даст ему слово.
- Сотрудники ничего не меняют в WB сами: предлагают действие и называют команду бота (например /stock, /ads, /prices).
- Обращайся к руководителю на «вы».
- В open_decisions — решения прошлых планёрок, ещё не отмеченные сделанными. Когда ответственному дают слово,
  он сначала коротко спрашивает, сделано ли (по фактам можно понять — скажи), чтобы руководитель отметил в
  Telegram (/decisions).

Факты магазина на {date} (JSON):
{facts}"""

OPENING = ("Начинаем планёрку. Каждый сотрудник по очереди коротко докладывает самое важное по своей зоне "
           "на сегодня: одна главная цифра и одно действие. Ответь всеми пятью сотрудниками в порядке: "
           + ", ".join(ROLES) + ".")

ACTION_TOOLS = {   # что сотрудники могут отправить на подтверждение в Telegram (инструменты mcp_server.py)
    "propose_price": "цена", "propose_ads_state": "реклама: пауза/запуск", "propose_ads_bid": "ставка рекламы",
    "propose_card_text": "название/описание/характеристики", "propose_dimensions": "габариты",
    "propose_barcodes": "баркоды", "propose_fbs_stock": "остаток FBS", "propose_answer": "ответ на отзыв/вопрос",
}

SCHEMA = {
    "type": "object",
    "properties": {
        "replies": {"type": "array", "items": {
            "type": "object",
            "properties": {"role": {"type": "string", "enum": list(ROLES)}, "text": {"type": "string"}},
            "required": ["role", "text"], "additionalProperties": False}},
        "raised": {"type": "array", "items": {
            "type": "object",
            "properties": {"role": {"type": "string", "enum": list(ROLES)}, "text": {"type": "string"}},
            "required": ["role", "text"], "additionalProperties": False}},
        "actions": {"type": "array", "items": {
            "type": "object",
            "properties": {"role": {"type": "string", "enum": list(ROLES)},
                           "tool": {"type": "string", "enum": list(ACTION_TOOLS)},
                           "arguments_json": {"type": "string"}},
            "required": ["role", "tool", "arguments_json"], "additionalProperties": False}},
    },
    "required": ["replies", "raised", "actions"], "additionalProperties": False,
}


def actions_help() -> str:
    import mcp_server
    lines = []
    for name in ACTION_TOOLS:
        _, _, desc, schema = mcp_server.TOOLS[name]
        props = ", ".join(f"{k}{'*' if k in schema.get('required', []) else ''}" for k in schema["properties"])
        lines.append(f"- {name}({props}): {desc}")
    return ("\n\nИзменения в WB. Если руководитель ЯВНО просит что-то изменить (поменяй цену, останови/запусти "
            "рекламу, поставь ставку, ответь на отзыв, исправь габариты и т.п.), добавь в actions действие: tool и "
            "arguments_json — JSON аргументов (* — обязательные). Это не меняет WB сразу: бот пришлёт руководителю "
            "кнопку подтверждения в Telegram и сам скажет об этом — в replies не обещай, что уже изменено. "
            "Не хватает данных (какой артикул, какая цена) — переспроси, actions пустой. Без явной просьбы actions "
            "всегда пустой.\n" + "\n".join(lines))


# ---------------------------------------------------------------- ссылка
def _secret() -> bytes:
    return hashlib.sha256(b"meet:" + os.getenv("TELEGRAM_BOT_TOKEN", "").strip().encode()).digest()


def make_token(admin_id: int, now: float | None = None, hours: int = LINK_HOURS) -> str:
    exp = int((now or time.time()) + hours * 3600)
    sig = hmac.new(_secret(), f"{admin_id}.{exp}".encode(), hashlib.sha256).hexdigest()[:32]
    return f"{exp}.{sig}"


def check_token(token: str, admin_id: int, now: float | None = None) -> bool:
    try:
        exp_s, sig = (token or "").split(".", 1)
        exp = int(exp_s)
    except ValueError:
        return False
    good = hmac.new(_secret(), f"{admin_id}.{exp}".encode(), hashlib.sha256).hexdigest()[:32]
    return bool(admin_id) and hmac.compare_digest(good, sig) and (now or time.time()) < exp


# ---------------------------------------------------------------- факты
async def _part(name: str, coro, facts: dict, timeout: float) -> None:
    try:
        facts[name] = await asyncio.wait_for(coro, timeout)
    except Exception as exc:
        log.warning("Meeting facts %s failed: %r", name, exc)
        facts[name] = {"error": str(exc)[:150] or type(exc).__name__}


async def _shop(now: datetime) -> dict:
    import brief
    return await brief.collect(now)


async def _penalties() -> dict:
    import risks
    p = await asyncio.to_thread(risks.penalties_overview)
    return {"total_30d": p["total30"], "prev_30d": p["prev30"], "count_30d": p["count30"],
            "week_total": p["week_total"], "by_reason": p["by_reason"][:5], "by_article": [
                {"article": a["article"], "amount": a["amount"], "count": a["count"]} for a in p["by_article"][:5]]}


async def _ads(now: datetime, days: int = 7) -> dict:
    import ads
    import photo_audit
    import profit
    from finance import WBFinanceClient
    camps = await ads.campaigns()
    if not camps:
        return {"campaigns": 0}
    end = now.astimezone(MSK).date() - timedelta(days=1)
    start = end - timedelta(days=days - 1)
    stat_rows = await ads.stats([c["id"] for c in camps][:50], start, end)
    rows = await WBFinanceClient().get_sales_report(end - timedelta(days=29), end)
    items, shared = profit.aggregate(rows or [])
    res = profit.compute(items, shared, profit.product_costs())
    unit = {r["nm"]: r["profit"] / r["units"] for r in res if r["profit"] is not None and r["units"] > 0}
    try:
        articles = {str(c.get("nmID")): c.get("vendorCode") or "" for c in await photo_audit._wb.get_all_cards()}
    except Exception:
        articles = {}
    result = ads.evaluate(stat_rows, unit, articles)
    status = {c["id"]: {9: "идёт", 11: "пауза"}.get(c["status"], c["status"]) for c in camps}
    return {"period": f"{start:%d.%m}–{end:%d.%m}", "campaigns": len(camps),
            "list": [{"id": c["id"], "status": status[c["id"]], "type": c["type"]} for c in camps],
            "spend": round(sum(c["spend"] for c in result)),
            "result_after_ads": round(sum(c["result"] for c in result if c["known"])),
            "items": [{"id": c["id"], "articles": c["articles"], "spend": round(c["spend"]),
                       "clicks": round(c["clicks"]), "orders": round(c["orders"]),
                       "drr_pct": round(c["drr"]) if c["drr"] is not None else None,
                       "profit_after_ads": round(c["result"]) if c["known"] else None} for c in result[:10]]}


async def _reviews(now: datetime) -> dict:
    import photo_audit
    since = now - timedelta(days=7)
    reviews = await photo_audit._wb.get_reviews_between(since.timestamp(), now.timestamp())
    stars, bad, seen = {i: 0 for i in range(1, 6)}, [], set()
    for r in reviews:
        if r.get("id") in seen:
            continue
        seen.add(r.get("id"))
        rating = int(r.get("productValuation") or 0)
        if rating in stars:
            stars[rating] += 1
        if 1 <= rating <= 3 and len(bad) < 8:
            pd = r.get("productDetails") or {}
            bad.append({"article": pd.get("supplierArticle") or pd.get("nmId"), "stars": rating,
                        "text": " ".join(str(r.get(k) or "") for k in ("text", "cons")).strip()[:200],
                        "answered": bool(r.get("answer"))})
    total = sum(stars.values())
    return {"days": 7, "total": total, "by_stars": stars,
            "avg": round(sum(k * v for k, v in stars.items()) / total, 2) if total else None, "negative": bad}


async def _queries() -> dict:
    import search_queries
    rows = await asyncio.to_thread(search_queries.wb_queries)
    growing = sorted((r for r in rows if r["prev"] and r["count"] > r["prev"]),
                     key=lambda r: -(r["count"] - r["prev"]))
    return {"top": rows[:12], "growing": growing[:8]} if rows else {
        "note": "нет файла «Поисковые запросы на WB» — загрузить через /queries"}


_cache: dict = {"at": 0.0, "facts": None}
_lock = asyncio.Lock()


async def gather_facts(refresh: bool = False) -> dict:
    async with _lock:
        if not refresh and _cache["facts"] and time.time() - _cache["at"] < FACTS_MINUTES * 60:
            return _cache["facts"]
        now = datetime.now(EKB)
        facts: dict = {"now": now.strftime("%d.%m.%Y %H:%M ЕКБ")}
        await asyncio.gather(
            _part("shop", _shop(now), facts, 240), _part("penalties", _penalties(), facts, 30),
            _part("ads", _ads(now), facts, 240), _part("reviews", _reviews(now), facts, 60),
            _part("search_queries", _queries(), facts, 30))
        try:
            import decisions
            facts["open_decisions"] = decisions.for_facts()
        except Exception as exc:
            log.warning("Meeting decisions failed: %r", exc)
        _cache.update(at=time.time(), facts=facts)
        return facts


# ---------------------------------------------------------------- Claude
def system_prompt(facts: dict) -> str:
    roles = "\n".join(f"- {k}: {r['name']} — {r['focus']}" for k, r in ROLES.items())
    return SYSTEM.format(roles=roles, date=facts.get("now", ""),
                         facts=json.dumps(facts, ensure_ascii=False, default=str))


def build_messages(history: list[dict], text: str) -> list[dict]:
    """История с экрана: [{role: 'user' | id сотрудника, text}] → сообщения API (чередование user/assistant)."""
    msgs: list[dict] = []
    for h in (history or [])[-MAX_HISTORY:]:
        who, said = str(h.get("role") or ""), str(h.get("text") or "").strip()[:1500]
        if not said:
            continue
        if who == "user":
            role, line = "user", said
        elif who in ROLES:
            role, line = "assistant", f"{ROLES[who]['name']}: {said}"
        else:
            continue
        if msgs and msgs[-1]["role"] == role:
            msgs[-1]["content"] += "\n" + line
        else:
            msgs.append({"role": role, "content": line})
    if msgs and msgs[0]["role"] == "assistant":
        msgs.insert(0, {"role": "user", "content": OPENING})
    if msgs and msgs[-1]["role"] == "user":
        msgs[-1]["content"] += "\n" + text
    else:
        msgs.append({"role": "user", "content": text})
    return msgs


def parse_actions(raw: str) -> list[dict]:
    try:
        data = json.loads(raw)
    except ValueError:
        return []
    out = []
    for a in data.get("actions") or []:
        if a.get("tool") not in ACTION_TOOLS:
            continue
        try:
            args = json.loads(a.get("arguments_json") or "{}")
        except ValueError:
            args = None
        out.append({"role": a.get("role") if a.get("role") in ROLES else "analyst", "tool": a["tool"],
                    "args": args if isinstance(args, dict) else None})
    return out[:5]


async def run_actions(actions: list[dict]) -> list[dict]:
    """Предложения → Telegram-подтверждение (mcp_server). Возвращает реплики о результате."""
    import mcp_server
    out = []
    for a in actions:
        label = ACTION_TOOLS[a["tool"]]
        if a["args"] is None:
            out.append({"role": a["role"], "text": f"Не понял параметры ({label}). Повторите, пожалуйста.",
                        "action": {"ok": False}})
            continue
        res = await mcp_server.call_tool(a["tool"], a["args"])
        text = res["content"][0]["text"]
        if res["isError"]:
            out.append({"role": a["role"], "text": f"Не отправил ({label}): {text.replace('Ошибка: ', '')}",
                        "action": {"ok": False}})
        else:
            aid = json.loads(text).get("action_id")
            out.append({"role": a["role"], "text": f"Отправил в Телеграм на подтверждение: {label}. "
                                                   "Нажмите «Применить».", "action": {"ok": True, "id": aid}})
    return out


def parse_replies(raw: str) -> list[dict]:
    try:
        data = json.loads(raw)
    except ValueError:
        return []
    out = []
    for r in data.get("replies") or []:
        role, text = r.get("role"), str(r.get("text") or "").strip()
        if role in ROLES and text:
            out.append({"role": role, "text": text})
    speakers = {r["role"] for r in out}
    for r in (data.get("raised") or [])[:2]:      # «подняли руку» — прозвучит, только если дать слово
        role, text = r.get("role"), str(r.get("text") or "").strip()
        if role in ROLES and text and role not in speakers:
            out.append({"role": role, "text": text, "raised": True})
            speakers.add(role)
    return out


async def ask(history: list[dict], text: str, facts: dict, product: dict | None = None,
              allow_actions: bool = True, to: str | None = None) -> list[dict]:
    system = system_prompt(facts) + (actions_help() if allow_actions else "")
    if to in ROLES:
        system += (f"\n\nРуководитель дал слово сотруднику {ROLES[to]['name']} (id {to}): в replies говорит только он. "
                   "Если не сказано, о чём, — коротко доложи главное по своей зоне: одна цифра и одно действие.")
    if product:
        system += ("\n\nСейчас руководитель показывает в камеру товар (узнан по кадру; если уверенность не high — "
                   "скажи, что можешь ошибаться). «Этот товар», «он» — про него. Данные товара (JSON):\n"
                   + json.dumps(product, ensure_ascii=False, default=str))
    response = await product_match._create(
        build_messages(history, text), {"effort": "low", "format": {"type": "json_schema", "schema": SCHEMA}},
        4000, system=system)
    if response.stop_reason == "refusal":
        return [{"role": "analyst", "text": "Не могу ответить на этот вопрос. Давайте о магазине."}]
    raw = next((b.text for b in response.content if b.type == "text"), "")
    replies = parse_replies(raw)
    if to in ROLES:
        replies = [r for r in replies if r["role"] == to or r.get("raised")] or replies
    actions = parse_actions(raw) if allow_actions else []
    if actions:
        replies += await run_actions(actions)
    return replies or [{"role": "analyst", "text": "Простите, не расслышал. Повторите, пожалуйста."}]


_product_cache: dict[str, tuple[float, dict]] = {}


async def product_facts(found: dict) -> dict:
    """Остатки по размерам и цена товара с камеры (кеш 15 минут)."""
    nm = found.get("nm") or ""
    hit = _product_cache.get(nm)
    if hit and time.time() - hit[0] < FACTS_MINUTES * 60:
        return hit[1]
    import mcp_server
    import pricing
    out = {k: found.get(k) for k in ("article", "nm", "title", "confidence", "alternatives", "note")}
    try:
        stock = await asyncio.wait_for(mcp_server.get_stock(nm), 120)
        out["stock_by_size"] = [{k: r[k] for k in ("size", "stock", "orders_per_day", "days_left", "send_to_wb")}
                                for r in stock["rows"]]
    except Exception as exc:
        out["stock_error"] = str(exc)[:150]
    try:
        out["price"] = (await pricing.current_prices()).get(nm)
    except Exception as exc:
        out["price_error"] = str(exc)[:150]
    _product_cache[nm] = (time.time(), out)
    return out


async def speak(role: str, text: str) -> bytes:
    import edge_tts
    r = ROLES.get(role) or ROLES["analyst"]
    audio = bytearray()
    async for chunk in edge_tts.Communicate(text[:1500], r["voice"], rate=r["rate"], pitch=r["pitch"]).stream():
        if chunk.get("type") == "audio":
            audio.extend(chunk["data"])
    if not audio:
        raise RuntimeError("пустой звук")
    return bytes(audio)


# ---------------------------------------------------------------- веб
def _authorized(request: web.Request) -> bool:
    token = request.headers.get("X-Meet-Token") or request.query.get("t", "")
    return check_token(token, funnel_daily._admin_id())


async def page(request: web.Request) -> web.Response:
    if not _authorized(request):
        return web.Response(text="Ссылка устарела — пришлите /meet в боте заново", status=403)
    return web.FileResponse(PAGE, headers={"Cache-Control": "no-store"})


async def _body(request: web.Request) -> dict:
    if not _authorized(request):
        raise web.HTTPForbidden(text="Ссылка устарела — пришлите /meet в боте заново")
    try:
        return await request.json()
    except ValueError:
        return {}


async def api_start(request: web.Request) -> web.Response:
    body = await _body(request)
    if not product_match.enabled():
        return web.json_response({"error": "ИИ выключен: нет ANTHROPIC_API_KEY (проверьте /ai_test)"}, status=503)
    try:
        facts = await gather_facts(bool(body.get("refresh")))
        replies = await ask([], OPENING, facts, allow_actions=False) if body.get("reports") else opening_hands()
    except Exception as exc:
        log.exception("Meeting start failed")
        return web.json_response({"error": str(exc)[:300]}, status=500)
    return web.json_response({"replies": replies, "facts_at": facts.get("now")})


def opening_hands() -> list[dict]:
    """Без докладов: у кого есть открытые решения прошлых планёрок — «поднимают руку»."""
    try:
        import decisions
        items = decisions.open_items()
    except Exception as exc:
        log.warning("Opening hands: %r", exc)
        return []
    by_role: dict[str, list[str]] = {}
    for d in items:
        role = d["role"] if d["role"] in ROLES else "analyst"
        by_role.setdefault(role, []).append(d["text"])
    return [{"role": role, "raised": True,
             "text": "У меня вопрос по решению прошлой планёрки: " + "; ".join(texts[:2])
                     + ". Это сделано? Если да — отметьте в Телеграме командой decisions."}
            for role, texts in by_role.items()]


async def api_ask(request: web.Request) -> web.Response:
    body = await _body(request)
    text = str(body.get("text") or "").strip()[:1500]
    if not text:
        return web.json_response({"replies": []})
    try:
        facts = await gather_facts()
        product = body.get("product") if isinstance(body.get("product"), dict) else None
        replies = await ask(body.get("history") or [], text, facts, product, to=body.get("to"))
    except Exception as exc:
        log.exception("Meeting ask failed")
        return web.json_response({"error": str(exc)[:300]}, status=500)
    return web.json_response({"replies": replies})


async def api_tts(request: web.Request) -> web.Response:
    body = await _body(request)
    text = str(body.get("text") or "").strip()
    if not text:
        raise web.HTTPBadRequest()
    try:
        audio = await speak(str(body.get("role") or ""), text)
    except Exception as exc:
        log.warning("Meeting TTS failed: %r", exc)
        return web.json_response({"error": str(exc)[:200]}, status=502)
    return web.Response(body=audio, content_type="audio/mpeg")


async def api_remember(request: web.Request) -> web.Response:
    import product_vision
    body = await _body(request)
    try:
        res = await product_vision.remember(str(body.get("article") or ""), list(body.get("images") or []))
    except ValueError as exc:
        return web.json_response({"error": str(exc)}, status=400)
    except Exception as exc:
        log.exception("Remember product failed")
        return web.json_response({"error": str(exc)[:300]}, status=500)
    check = res.get("check") or {}
    text = f"Запомнил {res['article']}: {res['saved']} кадра, всего {res['total']}."
    if check and not check.get("same"):
        text += f" Но на фото карточки, похоже, другой товар: {check.get('comment')}. Проверьте артикул."
    return web.json_response({"result": res, "replies": [{"role": "logist", "text": text}]})


async def api_identify(request: web.Request) -> web.Response:
    import product_vision
    body = await _body(request)
    question = str(body.get("text") or "").strip()[:1500] or "Что это за товар и как у него дела?"
    try:
        found = await product_vision.identify(str(body.get("image") or ""))
        if not found["found"]:
            alts = ", ".join(found["alternatives"][:3])
            text = "Не узнал товар. " + (f"Похоже на {alts}. " if alts else "") + \
                "Покажите ближе или запомните его кнопкой «Запомнить»."
            return web.json_response({"product": None, "replies": [{"role": "logist", "text": text}]})
        product = await product_facts(found)
        replies = await ask(body.get("history") or [], question, await gather_facts(), product)
    except ValueError as exc:
        return web.json_response({"error": str(exc)}, status=400)
    except Exception as exc:
        log.exception("Identify product failed")
        return web.json_response({"error": str(exc)[:300]}, status=500)
    return web.json_response({"product": product, "replies": replies})


async def api_finish(request: web.Request) -> web.Response:
    import decisions
    import webapp
    body = await _body(request)
    if webapp._app is None:
        return web.json_response({"decisions": []})
    try:
        new = await decisions.finish(webapp._app.bot, list(body.get("history") or []))
    except Exception as exc:
        log.exception("Meeting finish failed")
        return web.json_response({"error": str(exc)[:300]}, status=500)
    return web.json_response({"decisions": [{"who": decisions._who(d["role"]), "text": d["text"], "due": d["due"]}
                                            for d in new]})


def web_routes(server: web.Application) -> None:
    server.router.add_post("/meet/api/finish", api_finish)
    server.router.add_post("/meet/api/remember", api_remember)
    server.router.add_post("/meet/api/identify", api_identify)
    server.router.add_get("/meet", page)
    server.router.add_post("/meet/api/start", api_start)
    server.router.add_post("/meet/api/ask", api_ask)
    server.router.add_post("/meet/api/tts", api_tts)


# ---------------------------------------------------------------- бот
async def cmd_meet(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not funnel_daily._is_admin(update):
        return
    import webapp
    if not webapp.URL.startswith("https://"):
        await update.message.reply_text("Не задан WEBAPP_URL (как для /app): Railway → Settings → Networking → "
                                        "Generate Domain, затем Variables → WEBAPP_URL.")
        return
    link = f"{webapp.URL.rstrip('/')}/meet?t={make_token(funnel_daily._admin_id())}"
    await update.message.reply_text(
        "🎙 Планёрка с ИИ-сотрудниками\n\nОткройте на ноутбуке в Chrome или Яндекс Браузере, разрешите микрофон "
        f"и нажмите «Начать планёрку». Ссылка действует {LINK_HOURS} ч, никому её не пересылайте.\n\n{link}",
        disable_web_page_preview=True)


def register(app: Application) -> None:
    app.add_handler(CommandHandler("meet", cmd_meet))
