"""Отзывы конкурентов: на что жалуются покупатели и что это значит для ваших карточек.

/rival_reviews <nmID или ссылка> [ещё…] — бот берёт публичные отзывы товара на WB (до 300 последних
на товар), Claude выписывает: главные жалобы (с долей и цитатами), за что хвалят, как садится по размеру,
что написать в своей карточке и что попросить у фабрики. Без аргументов — по конкурентам из /rival_list
(до 5). Можно добавить свой артикул WB — тогда будет сравнение «мы против них».
"""
from __future__ import annotations

import json
import logging

from telegram import Update
from telegram.ext import Application, CommandHandler, ContextTypes

import competitors
import funnel_daily

log = logging.getLogger(__name__)

PER_NM = 300
MAX_NMS = 5
MAX_CHARS = 90000
FEEDBACK_HOSTS = ("feedbacks1.wb.ru", "feedbacks2.wb.ru")
_busy = False

SCHEMA = {
    "type": "object",
    "properties": {
        "summary": {"type": "string"},
        "complaints": {"type": "array", "items": {
            "type": "object",
            "properties": {"topic": {"type": "string"}, "share_pct": {"type": "integer"},
                           "quote": {"type": "string"}},
            "required": ["topic", "share_pct", "quote"], "additionalProperties": False}},
        "praises": {"type": "array", "items": {"type": "string"}},
        "size_fit": {"type": "string"},
        "card_ideas": {"type": "array", "items": {"type": "string"}},
        "factory_ideas": {"type": "array", "items": {"type": "string"}},
        "vs_us": {"type": "string"},
    },
    "required": ["summary", "complaints", "praises", "size_fit", "card_ideas", "factory_ideas", "vs_us"],
    "additionalProperties": False,
}

PROMPT = """Ты аналитик магазина обуви на Wildberries. Ниже отзывы покупателей на товары конкурентов{own}.
Найди, что покупателям не нравится и что нравится, чтобы мы сделали свои карточки и товар лучше.

- complaints: 3–8 главных жалоб, от частых к редким; share_pct — примерная доля отзывов с этой жалобой;
  quote — короткая реальная цитата из отзывов (не выдумывай).
- praises: 3–5 вещей, за которые хвалят.
- size_fit: как садится по размеру (маломерит / большемерит / в размер), с цифрами из статистики размеров.
- card_ideas: 3–6 конкретных фраз и пунктов для НАШЕГО названия, описания, инфографики, которые снимают эти
  страхи (только то, что правда для нашего товара; если не знаешь — сформулируй как «если у нас …, напишите …»).
- factory_ideas: 2–4 что улучшить в самом товаре / упаковке.
- vs_us: если есть наши отзывы (помечены «НАШ») — чем мы лучше и хуже; иначе пустая строка.
- summary: 2 предложения — главный вывод.
Пиши по-русски, коротко.

{reviews}"""


# ---------------------------------------------------------------- загрузка
def parse_feedbacks(js: dict | None) -> list[dict]:
    out = []
    for f in (js or {}).get("feedbacks") or []:
        text = " ".join(str(f.get(k) or "").strip() for k in ("text",)).strip()
        pros, cons = str(f.get("pros") or "").strip(), str(f.get("cons") or "").strip()
        if not (text or pros or cons):
            continue
        out.append({"stars": int(f.get("productValuation") or 0), "text": text, "pros": pros, "cons": cons,
                    "size": str(f.get("matchingSize") or ""), "date": str(f.get("createdDate") or "")[:10]})
    out.sort(key=lambda f: f["date"], reverse=True)
    return out[:PER_NM]


async def fetch(nm: str) -> tuple[str, list[dict]]:
    """(название, отзывы) по публичным данным WB."""
    async with competitors.public_client(timeout=30, headers=competitors.GLOBAL_HEADERS) as client:
        _, card = await competitors._find_basket(client, int(nm))
        imt = card.get("imt_id")
        title = card.get("imt_name") or nm
        if not imt:
            return title, []
        for path in ("v2", "v1"):
            for host in FEEDBACK_HOSTS:
                js = await competitors._get_json(client, f"https://{host}/feedbacks/{path}/{imt}")
                items = parse_feedbacks(js)
                if items:
                    return title, items
    return title, []


def size_stats(items: list[dict]) -> str:
    counts = {"ok": 0, "smaller": 0, "bigger": 0}
    for f in items:
        if f["size"] in counts:
            counts[f["size"]] += 1
    total = sum(counts.values())
    if not total:
        return "нет данных"
    return (f"в размер {counts['ok'] * 100 // total}%, маломерит {counts['smaller'] * 100 // total}%, "
            f"большемерит {counts['bigger'] * 100 // total}% (из {total})")


def build_text(products: list[dict]) -> str:
    parts, budget = [], MAX_CHARS
    for p in products:
        stars = [f["stars"] for f in p["items"] if f["stars"]]
        avg = sum(stars) / len(stars) if stars else 0
        head = (f"### {'НАШ' if p['own'] else 'Конкурент'} {p['nm']} — {p['title']} "
                f"(отзывов: {len(p['items'])}, средняя {avg:.1f}; размер: {size_stats(p['items'])})")
        lines = [head]
        share = budget // max(1, len(products))
        used = len(head)
        # сначала плохие отзывы — в них жалобы
        for f in sorted(p["items"], key=lambda f: f["stars"] or 5):
            line = f"★{f['stars']} " + " | ".join(x for x in (
                f["text"], f"Плюсы: {f['pros']}" if f["pros"] else "", f"Минусы: {f['cons']}" if f["cons"] else "")
                if x)
            line = line[:600]
            if used + len(line) > share:
                break
            lines.append(line)
            used += len(line)
        parts.append("\n".join(lines))
    return "\n\n".join(parts)


async def analyze(products: list[dict]) -> dict:
    import product_match
    own = any(p["own"] for p in products)
    response = await product_match._create(
        [{"role": "user", "content": PROMPT.format(own=" и на наши товары (помечены «НАШ»)" if own else "",
                                                   reviews=build_text(products))}],
        {"effort": "medium", "format": {"type": "json_schema", "schema": SCHEMA}}, 6000)
    if response.stop_reason == "refusal":
        raise RuntimeError("модель отказалась анализировать отзывы")
    return json.loads(next((b.text for b in response.content if b.type == "text"), "{}"))


def report(products: list[dict], res: dict) -> str:
    names = ", ".join(f"{p['nm']}{' (наш)' if p['own'] else ''}" for p in products)
    total = sum(len(p["items"]) for p in products)
    lines = [f"🔍 Отзывы конкурентов: {total} отзывов по {names}", "", res.get("summary", "")]
    if res.get("complaints"):
        lines += ["", "😠 На что жалуются:"]
        lines += [f"• {c['topic']} — ~{c['share_pct']}%\n   «{c['quote']}»" for c in res["complaints"]]
    if res.get("praises"):
        lines += ["", "👍 За что хвалят:"] + [f"• {x}" for x in res["praises"]]
    if res.get("size_fit"):
        lines += ["", f"📏 Размер: {res['size_fit']}"]
    if res.get("card_ideas"):
        lines += ["", "✍️ Что написать в нашей карточке:"] + [f"• {x}" for x in res["card_ideas"]]
    if res.get("factory_ideas"):
        lines += ["", "🏭 Что улучшить в товаре:"] + [f"• {x}" for x in res["factory_ideas"]]
    if res.get("vs_us"):
        lines += ["", f"⚖️ Мы против них: {res['vs_us']}"]
    lines += ["", "Применить в карточке: /seo_card <артикул>"]
    return "\n".join(lines)


async def own_nms() -> set[str]:
    import photo_audit
    try:
        return {str(c.get("nmID")) for c in await photo_audit._wb.get_all_cards()}
    except Exception:
        log.exception("Rival reviews: own cards failed")
        return set()


async def run(nms: list[str]) -> str:
    own = await own_nms()
    products = []
    for nm in nms[:MAX_NMS + 1]:
        try:
            title, items = await fetch(nm)
        except Exception as exc:
            log.warning("Rival reviews %s failed: %r", nm, exc)
            continue
        if items:
            products.append({"nm": nm, "title": title, "items": items, "own": nm in own})
    if not any(not p["own"] for p in products):
        return "❌ Не удалось получить отзывы конкурентов (нет отзывов или WB не отдал данные). Проверьте nmID."
    return report(products, await analyze(products))


async def cmd_rival_reviews(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not funnel_daily._is_admin(update):
        return
    import product_match
    if not product_match.enabled():
        await update.message.reply_text("ИИ выключен: нет ANTHROPIC_API_KEY (/ai_test)")
        return
    nms = [nm for nm in (competitors.extract_nm_id(a) for a in context.args or []) if nm]
    if not nms:
        nms = [nm for nm, _ in competitors.list_rivals()][:MAX_NMS]
    if not nms:
        await update.message.reply_text("Пришлите nmID или ссылку конкурента: /rival_reviews 123456789 "
                                        "(или добавьте конкурентов через /rival_add). Свой nmID можно добавить "
                                        "для сравнения.")
        return
    if _busy:
        await update.message.reply_text("⏳ Уже разбираю отзывы, дождитесь")
        return
    chat_id = update.effective_chat.id
    await update.message.reply_text(f"⏳ Читаю отзывы ({len(nms)} товаров) и разбираю с ИИ — около минуты…")

    async def job():
        global _busy
        _busy = True
        try:
            text = await run(nms)
            for i in range(0, len(text), 3900):
                await context.bot.send_message(chat_id, text[i:i + 3900])
        except Exception as exc:
            log.exception("Rival reviews failed")
            await context.bot.send_message(chat_id, f"❌ Отзывы конкурентов: {str(exc)[:300]}")
        finally:
            _busy = False

    context.application.create_task(job())


def register(app: Application) -> None:
    app.add_handler(CommandHandler("rival_reviews", cmd_rival_reviews))

