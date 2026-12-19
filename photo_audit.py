"""
Каким товарам нужны новые фото.

/photos             — проверка всех карточек: мало фото, нет видео, главное фото не 3:4 или маленькое,
                      низкая конверсия «перешли в карточку → корзина» (по /funnel за последние дни).
                      Список: сначала товары, которым фото нужнее всего.
/photos <артикул>   — ИИ (Claude) смотрит все фото карточки и пишет, что исправить: главное фото,
                      каких слайдов не хватает, задание дизайнеру. Артикул продавца или nmId.
"""
from __future__ import annotations

import asyncio
import io
import json
import logging
import os
import sqlite3
import statistics

import httpx
from PIL import Image
from telegram import Update
from telegram.ext import Application, CommandHandler, ContextTypes

import funnel_daily
import product_match
from wb_api import WBClient

log = logging.getLogger(__name__)

MIN_PHOTOS = 5            # меньше — точно мало
GOOD_PHOTOS = 8           # столько слайдов стоит иметь
MIN_W, MIN_H = 700, 900   # минимум WB
FUNNEL_DAYS = 14
MIN_OPENS = 30            # с меньшим числом переходов конверсию не оцениваем
LOW_CONV = 0.6            # конверсия ниже 60% от медианы магазина — плохо
SHOW = 25
AI_PHOTOS = 10
MAX_MSG = 3900

_wb = WBClient(
    os.getenv("WB_API_TOKEN", "").strip(),
    marketplace_token=os.getenv("WB_FBS_API_TOKEN", "").strip(),
    content_token=os.getenv("WB_CONTENT_API_TOKEN", "").strip(),
)
_busy = False


def _photo_url(ph: dict, *sizes: str) -> str | None:
    for size in sizes:
        if ph.get(size):
            return ph[size]
    return None


# ---------------------------------------------------------------- воронка
def funnel_stats() -> tuple[dict[str, dict], int]:
    """{nm: {opens, carts, orders}} за последние FUNNEL_DAYS сохранённых дней и сколько дней есть."""
    try:
        days = sorted(funnel_daily.saved_days())[-FUNNEL_DAYS:]
    except sqlite3.Error:
        return {}, 0
    if not days:
        return {}, 0
    out: dict[str, dict] = {}
    for nm, by_day in funnel_daily.load_history(days).items():
        out[nm] = {k: sum(r[k] for r in by_day.values()) for k in ("opens", "carts", "orders")}
    return out, len(days)


# ---------------------------------------------------------------- проверка
async def _main_photo_size(client: httpx.AsyncClient, url: str | None) -> tuple[int, int] | None:
    if not url:
        return None
    try:
        r = await client.get(url)
        if r.status_code != 200:
            return None
        return Image.open(io.BytesIO(r.content)).size
    except Exception:
        return None


async def audit(cards: list[dict]) -> tuple[list[dict], int, float | None]:
    funnel, days = funnel_stats()
    convs = [f["carts"] / f["opens"] for f in funnel.values() if f["opens"] >= MIN_OPENS]
    median = statistics.median(convs) if len(convs) >= 5 else None

    sem = asyncio.Semaphore(8)
    async with httpx.AsyncClient(timeout=30, follow_redirects=True) as client:
        async def size(card):
            photos = card.get("photos") or []
            async with sem:
                return await _main_photo_size(client, _photo_url(photos[0], "big") if photos else None)
        sizes = await asyncio.gather(*(size(c) for c in cards))

    rows = []
    for card, wh in zip(cards, sizes):
        nm = str(card.get("nmID"))
        photos = card.get("photos") or []
        problems, points = [], 0
        if not photos:
            problems.append("нет фото")
            points += 10
        elif len(photos) < MIN_PHOTOS:
            problems.append(f"мало фото ({len(photos)})")
            points += 4
        elif len(photos) < GOOD_PHOTOS:
            problems.append(f"{len(photos)} фото, лучше {GOOD_PHOTOS}+")
            points += 1
        if not card.get("video"):
            problems.append("нет видео")
            points += 1
        if wh:
            w, h = wh
            if w < MIN_W or h < MIN_H:
                problems.append(f"главное фото маленькое {w}×{h}")
                points += 3
            if abs(w / h - 0.75) > 0.03:
                problems.append(f"главное фото не 3:4 ({w}×{h})")
                points += 2
        f = funnel.get(nm)
        conv = None
        if f and f["opens"] >= MIN_OPENS:
            conv = f["carts"] / f["opens"]
            if median and conv < median * LOW_CONV:
                problems.append(f"в корзину {conv:.0%} при среднем {median:.0%}")
                points += 4
        rows.append({"nm": nm, "article": card.get("vendorCode") or "—", "title": card.get("title") or "",
                     "photos": len(photos), "problems": problems, "points": points, "conv": conv,
                     "opens": (f or {}).get("opens", 0)})
    # сначала самые проблемные; при равенстве — где больше переходов (больше теряем)
    rows.sort(key=lambda r: (-r["points"], -r["opens"]))
    return rows, days, median


def build_report(rows: list[dict], days: int, median: float | None) -> str:
    bad = [r for r in rows if r["points"] >= 2]
    lines = [f"📸 Фото карточек: {len(rows)} товаров, нужно улучшить — {len(bad)}"]
    if days:
        lines.append(f"Конверсия в корзину за {days} дн.; среднее по магазину: "
                     + (f"{median:.0%}" if median is not None else "мало данных"))
    else:
        lines.append("Конверсия не учтена — нет данных воронки, запустите /funnel")
    lines.append("")
    for i, r in enumerate(bad[:SHOW], 1):
        lines.append(f"{i}. {r['article']} ({r['nm']}) — {r['title'][:40]}")
        lines.append("   " + "; ".join(r["problems"]))
    if len(bad) > SHOW:
        lines.append(f"… и ещё {len(bad) - SHOW}")
    if not bad:
        lines.append("✅ Явных проблем с фото не найдено")
    lines.append("")
    lines.append("🤖 Разбор фото ИИ: /photos <артикул продавца или nmId>"
                 if product_match.enabled() else "ИИ выключен — нужен ANTHROPIC_API_KEY в Railway")
    return "\n".join(lines)


# ---------------------------------------------------------------- ИИ
PROMPT = """Ты эксперт по продающим фото на Wildberries. Выше — все фото одной карточки по порядку \
(№1 — главное, его видят в поиске маленьким, рядом с конкурентами).

Товар: {title}. Категория: {subject}.
{funnel}

Оцени фото глазами покупателя в ленте поиска и в карточке:
- главное фото: виден ли товар крупно и сразу понятно, что это; контраст с фоном; не перегружено ли текстом; \
читается ли надпись на маленькой картинке; выделяется ли среди конкурентов;
- остальные слайды: качество (резкость, свет, цвет), есть ли повторы и бесполезные слайды;
- каких слайдов не хватает (размеры/габариты, детали и материал крупно, товар в использовании или на модели, \
комплектация, преимущества, сравнение, уход, упаковка) — только то, что нужно именно этому товару.
Пиши конкретно и коротко, по-русски. todo — готовое задание дизайнеру по порядку важности."""

SCHEMA = {
    "type": "object",
    "properties": {
        "main_score": {"type": "integer"},
        "overall_score": {"type": "integer"},
        "main_photo": {"type": "array", "items": {"type": "string"}},
        "photo_notes": {"type": "array", "items": {
            "type": "object",
            "properties": {"n": {"type": "integer"}, "note": {"type": "string"}},
            "required": ["n", "note"], "additionalProperties": False}},
        "missing": {"type": "array", "items": {"type": "string"}},
        "todo": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["main_score", "overall_score", "main_photo", "photo_notes", "missing", "todo"],
    "additionalProperties": False,
}


def find_card(cards: list[dict], key: str) -> dict | None:
    key = key.strip().lower()
    for card in cards:
        if str(card.get("nmID")) == key or str(card.get("vendorCode") or "").lower() == key:
            return card
    return None


async def ai_review(card: dict) -> str:
    urls = [u for u in (_photo_url(p, "c516x688", "big") for p in (card.get("photos") or [])[:AI_PHOTOS]) if u]
    if not urls:
        return "У карточки нет фото"
    async with httpx.AsyncClient(timeout=60, follow_redirects=True) as client:
        async def one(url):
            try:
                r = await client.get(url)
                return r.content if r.status_code == 200 else None
            except Exception:
                return None
        images = await asyncio.gather(*(one(u) for u in urls))
    content: list[dict] = []
    for n, data in enumerate(images, 1):
        block = product_match._image_block(data) if data else None
        if block:
            content += [{"type": "text", "text": f"Фото №{n}:"}, block]
    if not content:
        return "Не удалось скачать фото карточки"

    funnel, days = funnel_stats()
    f = funnel.get(str(card.get("nmID")))
    funnel_text = (f"За {days} дн.: перешли в карточку {f['opens']}, в корзину {f['carts']}, заказов {f['orders']}."
                   if f and f["opens"] else "")
    content.append({"type": "text", "text": PROMPT.format(
        title=card.get("title") or "—", subject=card.get("subjectName") or "—", funnel=funnel_text)})
    response = await product_match._create(
        [{"role": "user", "content": content}],
        {"effort": "medium", "format": {"type": "json_schema", "schema": SCHEMA}})
    if response.stop_reason == "refusal":
        return "ИИ отказался разбирать фото"
    data = json.loads(next((b.text for b in response.content if b.type == "text"), "{}"))

    lines = [f"📸 {card.get('vendorCode') or '—'} ({card.get('nmID')}) — {(card.get('title') or '')[:60]}",
             f"Фото: {len(card.get('photos') or [])}, видео: {'есть' if card.get('video') else 'нет'}",
             f"Главное фото: {data['main_score']}/10, все фото: {data['overall_score']}/10", ""]
    if data["main_photo"]:
        lines.append("🎯 Главное фото:")
        lines += [f"• {x}" for x in data["main_photo"]]
        lines.append("")
    if data["photo_notes"]:
        lines.append("🖼 По слайдам:")
        lines += [f"№{x['n']}: {x['note']}" for x in sorted(data["photo_notes"], key=lambda x: x["n"])]
        lines.append("")
    if data["missing"]:
        lines.append("➕ Не хватает слайдов:")
        lines += [f"• {x}" for x in data["missing"]]
        lines.append("")
    if data["todo"]:
        lines.append("✅ Задание дизайнеру:")
        lines += [f"{i}. {x}" for i, x in enumerate(data["todo"], 1)]
    return "\n".join(lines)


# ---------------------------------------------------------------- Telegram
def _chunks(text: str) -> list[str]:
    parts, cur = [], ""
    for line in text.split("\n"):
        if len(cur) + len(line) + 1 > MAX_MSG:
            parts.append(cur)
            cur = ""
        cur += line + "\n"
    return parts + [cur] if cur.strip() else parts


async def cmd_photos(update: Update, context: ContextTypes.DEFAULT_TYPE):
    global _busy
    if not funnel_daily._is_admin(update):
        return
    if _busy:
        await update.message.reply_text("⏳ Проверка фото уже идёт, дождитесь результата")
        return
    key = " ".join(context.args or []).strip()
    if key and not product_match.enabled():
        await update.message.reply_text("ИИ выключен — нужен ANTHROPIC_API_KEY в Railway Variables")
        return
    await update.message.reply_text("⏳ ИИ смотрит фото карточки…" if key else "⏳ Проверяю фото всех карточек…")
    chat_id = update.effective_chat.id

    async def job():
        global _busy
        _busy = True
        try:
            cards = await _wb.get_all_cards()
            if key:
                card = find_card(cards, key)
                text = await ai_review(card) if card else f"Товар «{key}» не найден (нужен артикул продавца или nmId)"
            else:
                text = build_report(*await audit(cards))
            for part in _chunks(text):
                await context.bot.send_message(chat_id, part)
        except Exception as exc:
            log.exception("Photo audit failed")
            reason = product_match.describe_error(exc) if key else str(exc)[:300]
            await context.bot.send_message(chat_id, f"❌ Проверка фото: {reason}")
        finally:
            _busy = False

    context.application.create_task(job())


def register(app: Application) -> None:
    app.add_handler(CommandHandler("photos", cmd_photos))
