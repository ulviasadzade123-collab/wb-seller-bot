"""
SEO карточки: название и описание под реальные поисковые запросы WB.

/seo_card <артикул>  — Claude берёт карточку (название, описание, характеристики, фото) и запросы WB
                       по её предмету (файл «Поисковые запросы на WB», загруженный боту — см. /queries),
                       выбирает запросы, которые точно подходят товару, и пишет новое название и описание.
                       Свойств, которых у товара нет, не добавляет. «✅ Применить» — карточка обновится на WB.
"""
from __future__ import annotations

import html
import json
import logging
import secrets

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import Application, CallbackQueryHandler, CommandHandler, ContextTypes

import card_boost
import funnel_daily
import photo_audit
import product_match
import search_queries

log = logging.getLogger(__name__)

TITLE_MAX = 60
QUERIES = 60
_pending: dict[str, dict] = {}

PROMPT = """Ты SEO-специалист Wildberries. Улучши название и описание карточки под поисковые запросы покупателей.

Карточка:
Предмет: {subject}
Название сейчас: {title}
Описание сейчас: {description}
Характеристики: {chars}
Размеры в карточке: {sizes}

Запросы покупателей WB по этому предмету (запрос — сколько раз искали за период — изменение к прошлому периоду):
{queries}

Правила:
- Используй только запросы, которые ТОЧНО описывают этот товар (по фото, характеристикам и описанию).
  Не добавляй свойств, которых у товара нет (например «утепленные», «натуральная кожа», «детские»).
- Название: до {title_max} символов, без бренда, без повторов и CAPS: тип товара + главные признаки
  (для кого, сезон, материал, особенность) — самые частотные подходящие слова в начале.
- Описание: 1000–1800 символов, живой текст для покупателя, без списков ключевых слов; подходящие запросы
  вписаны естественно; преимущества, материал, посадка/размер, уход, для каких случаев.
- Факты — только из характеристик, описания и фото. Не придумывай температуру носки («до −20»),
  сроки службы, проценты, сертификаты и советы по размеру («берите на размер больше») — их нет в данных.
- Размеры пиши так, как они в карточке. Запросы с размером («… 43-44») используй, только если в карточке
  именно такой размер; если размеры одиночные (41, 42, 43), такие запросы — в skipped.
- В used — запросы, которые использованы; в skipped — частотные запросы, которые не подходят, с причиной."""

SCHEMA = {
    "type": "object",
    "properties": {
        "title": {"type": "string"},
        "description": {"type": "string"},
        "used": {"type": "array", "items": {"type": "string"}},
        "skipped": {"type": "array", "items": {
            "type": "object", "properties": {"query": {"type": "string"}, "reason": {"type": "string"}},
            "required": ["query", "reason"], "additionalProperties": False}},
    },
    "required": ["title", "description", "used", "skipped"],
    "additionalProperties": False,
}


def _queries_for(subject: str) -> list[dict]:
    rows = [q for q in search_queries.wb_queries() if q["subject"].lower() == subject.lower()]
    return rows[:QUERIES]


async def suggest(card: dict) -> dict:
    queries = _queries_for(card.get("subjectName") or "")
    if not queries:
        raise RuntimeError(f"нет запросов WB по предмету «{card.get('subjectName')}» — отправьте боту файл "
                           "«Поисковые запросы на WB» (xlsx/zip)")
    chars = "; ".join(f"{c.get('name')}: {c.get('value')}" for c in card.get("characteristics") or [])
    sizes = ", ".join(str(z.get("techSize") or z.get("wbSize")) for z in card.get("sizes") or []
                      if z.get("techSize") or z.get("wbSize")) or "не указаны"
    text = PROMPT.format(subject=card.get("subjectName") or "", title=card.get("title") or "",
                         description=(card.get("description") or "")[:3000], chars=chars[:2000], sizes=sizes,
                         queries="\n".join(f"{q['text']} — {q['count']} — {search_queries._change(q['count'], q['prev'])}"
                                           for q in queries), title_max=TITLE_MAX)
    photos = [photo_audit._photo_url(p, "c516x688", "big") for p in (card.get("photos") or [])[:3]]
    images = await card_boost._download_many([u for u in photos if u])
    content = [b for b in (product_match._image_block(x) for x in images if x) if b]
    content.append({"type": "text", "text": text})
    response = await product_match._create([{"role": "user", "content": content}],
                                           {"effort": "medium", "format": {"type": "json_schema", "schema": SCHEMA}})
    if response.stop_reason == "refusal":
        raise RuntimeError("ИИ отказался")
    data = json.loads(next((b.text for b in response.content if b.type == "text"), "{}"))
    data["title"] = data["title"].strip()[:TITLE_MAX]
    return data


def preview(card: dict, s: dict) -> str:
    lines = [f"✍️ SEO {card.get('vendorCode')} ({card.get('nmID')})", "",
             f"<b>Название было:</b> {html.escape(card.get('title') or '—')}",
             f"<b>Станет:</b> {html.escape(s['title'])}", "",
             f"<b>Запросы в тексте:</b> {html.escape(', '.join(s['used'][:20]))}"]
    if s["skipped"]:
        lines.append("<b>Не подходят:</b> " + html.escape("; ".join(f"{x['query']} — {x['reason']}"
                                                                   for x in s["skipped"][:8])))
    lines += ["", "<b>Новое описание:</b>", html.escape(s["description"][:2500])]
    return "\n".join(lines)[:4000]


async def cmd_seo_card(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not funnel_daily._is_admin(update):
        return
    key = " ".join(context.args or []).strip()
    if not key:
        await update.message.reply_text("Использование: /seo_card <артикул продавца или nmId>")
        return
    if not product_match.enabled():
        await update.message.reply_text("ИИ выключен — нужен ANTHROPIC_API_KEY в Railway Variables")
        return
    chat_id = update.effective_chat.id
    await update.message.reply_text("⏳ Подбираю запросы и пишу название и описание…")

    async def job():
        try:
            card = photo_audit.find_card(await photo_audit._wb.get_all_cards(), key)
            if not card:
                await context.bot.send_message(chat_id, f"Товар «{key}» не найден")
                return
            s = await suggest(card)
            token = secrets.token_hex(4)
            _pending[token] = {"card": card, "s": s}
            await context.bot.send_message(chat_id, preview(card, s), parse_mode="HTML",
                                           reply_markup=InlineKeyboardMarkup([[
                                               InlineKeyboardButton("✅ Применить", callback_data=f"seocard:ok:{token}"),
                                               InlineKeyboardButton("❌", callback_data=f"seocard:no:{token}")]]))
        except Exception as exc:
            log.exception("SEO card failed")
            await context.bot.send_message(chat_id, f"❌ SEO: {product_match.describe_error(exc)}")

    context.application.create_task(job())


async def on_button(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not query.from_user or query.from_user.id != funnel_daily._admin_id():
        await query.answer()
        return
    _, action, token = query.data.split(":", 2)
    item = _pending.pop(token, None)
    await query.answer()
    await query.edit_message_reply_markup(None)
    if not item:
        await query.message.reply_text("Устарело — запустите /seo_card заново")
        return
    card = item["card"]
    if action == "no":
        await query.message.reply_text(f"❌ {card.get('vendorCode')}: карточка не менялась")
        return
    try:
        await card_boost.update_card(dict(card, title=item["s"]["title"], description=item["s"]["description"]), [])
    except Exception as exc:
        log.exception("SEO apply failed")
        await query.message.reply_text(f"❌ WB не принял карточку: {str(exc)[:300]}")
        return
    await query.message.reply_text(f"✅ {card.get('vendorCode')}: название и описание обновлены на WB "
                                   "(в поиске — в течение нескольких часов)")


def register(app: Application) -> None:
    app.add_handler(CommandHandler("seo_card", cmd_seo_card))
    app.add_handler(CallbackQueryHandler(on_button, pattern=r"^seocard:"))
