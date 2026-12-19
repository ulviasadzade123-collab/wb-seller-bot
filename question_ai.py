"""
Ответы на вопросы покупателей WB: ИИ пишет ответ по сути вопроса.

Каждый ответ приходит владельцу на «✅ Отправить / ✏️ Изменить / ⏭ Пропустить» (bot.QUESTIONS_AUTO=off).
С QUESTIONS_AUTO=on сами уходят только простые вопросы (размер, материал, уход, наличие); жалоба, брак, возврат,
деньги, конкретный заказ — всегда к владельцу. Без ИИ (нет ANTHROPIC_API_KEY или ошибка) — шаблон из reply_templates; общий шаблон «уточните»
тоже не отправляется сам.
"""
from __future__ import annotations

import json
import logging

import product_match
from reply_templates import make_question_reply

log = logging.getLogger(__name__)

PROMPT = """Ты отвечаешь от имени продавца на вопрос покупателя в карточке товара на Wildberries.

Товар: {product}
Вопрос покупателя: {question}

Правила ответа:
- Русский язык, вежливо, коротко (2–5 предложений), начни с «Здравствуйте!». Без смайлов.
- Отвечай по сути вопроса. Можно давать общие практические советы по уходу и использованию типа товара.
- Не выдумывай характеристики, которых не знаешь (размеры в см, температуру, состав) — тогда предложи посмотреть
  характеристики и таблицу размеров в карточке.
- Не обещай денег, компенсаций, обмена или возврата от продавца; про возврат — только «через личный кабинет
  Wildberries по правилам площадки».
- Не упоминай другие магазины и ссылки.

needs_owner = true, если это жалоба, брак, недовольство, спор о возврате/деньгах, вопрос про конкретный заказ,
или ты не уверен в ответе. Иначе false."""

SCHEMA = {
    "type": "object",
    "properties": {"answer": {"type": "string"}, "needs_owner": {"type": "boolean"}},
    "required": ["answer", "needs_owner"],
    "additionalProperties": False,
}


async def draft(question: str, product: str) -> tuple[str, bool]:
    """(текст ответа, можно ли отправить без владельца)."""
    template = make_question_reply(question, product)
    generic = template == make_question_reply("", product)   # шаблон не понял вопрос
    if not product_match.enabled():
        return template, not generic
    try:
        response = await product_match._create(
            [{"role": "user", "content": PROMPT.format(product=product or "—", question=question)}],
            {"effort": "low", "format": {"type": "json_schema", "schema": SCHEMA}}, max_tokens=2000)
        data = json.loads(next((b.text for b in response.content if b.type == "text"), "{}"))
        answer = str(data.get("answer") or "").strip()
        if response.stop_reason == "refusal" or not answer:
            raise ValueError("пустой ответ ИИ")
        return answer[:1000], not bool(data.get("needs_owner", True))
    except Exception:
        log.exception("AI question answer failed — template")
        return template, False
