"""
Карточка «как у лучшего конкурента»: характеристики и все фото.

/card_boost <артикул> [nmId конкурента …]          — характеристики + фото
/card_boost <артикул> харак [nmId …]              — только характеристики
/card_boost <артикул> фото [nmId …]               — только фото
/card_boost <артикул> фото без 4 5                — фото №4 и №5 не трогать (остаются как есть)

Конкуренты: указанные nmId, иначе найденные /find_rivals (тот же товар) и отчёт «Индекс цен».
Лучший — у кого больше отзывов.

Характеристики: незаполненные поля предмета (WB content API) Claude заполняет по данным
моей карточки, моим фото и характеристикам конкурентов (тот же товар). Уже заполненные
поля не меняются — расхождения с конкурентами только показываются.
Фото: Claude смотрит слайды лучшего конкурента и мои фото и для каждого моего фото пишет
заголовок и преимущества в стиле конкурента (цвета плашек как у него); фото улучшаются
как в /photo_fix. Чужие фото не копируются.

Ничего не меняется на WB без кнопки «✅».
"""
from __future__ import annotations

import asyncio
import io
import json
import logging
import os
import secrets

import httpx
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, InputFile, InputMediaPhoto, Update
from telegram.ext import Application, CallbackQueryHandler, CommandHandler, ContextTypes

import competitors as comp
import funnel_daily
import photo_audit
import photo_edit
import product_match
import rival_finder
from wb_api import CONTENT_BASE_URL

log = logging.getLogger(__name__)

MAX_RIVALS = 3          # сколько конкурентов читаем
RIVAL_SLIDES = 8        # сколько слайдов лучшего конкурента показываем ИИ
MAX_PHOTOS = 10         # сколько своих фото обрабатываем
PRICE_INDEX_FILE = comp.PRICE_INDEX_FILE   # data/price_index_links.json
_pending: dict[str, dict] = {}
_busy = False


# ---------------------------------------------------------------- WB content API
async def subject_charcs(subject_id: int) -> list[dict]:
    """Все характеристики предмета: charcID, name, required, unitName, maxCount, charcType."""
    data = await photo_audit._wb._request(
        "GET", f"/content/v2/object/charcs/{subject_id}", base_url=CONTENT_BASE_URL,
        params={"locale": "ru"})
    return (data or {}).get("data") or []


async def update_card(card: dict, new_chars: list[dict]) -> None:
    """Дописывает характеристики. WB заменяет карточку целиком — шлём все её поля."""
    chars = [{"id": c["id"], "value": c["value"]} for c in card.get("characteristics") or []]
    chars += [{"id": c["id"], "value": c["value"]} for c in new_chars]
    body = {k: card[k] for k in ("nmID", "vendorCode", "brand", "title", "description", "dimensions")
            if k in card}
    body["characteristics"] = chars
    body["sizes"] = [{k: s[k] for k in ("chrtID", "techSize", "wbSize", "price", "skus") if k in s}
                     for s in card.get("sizes") or []]
    data = await photo_audit._wb._request("POST", "/content/v2/cards/update",
                                          base_url=CONTENT_BASE_URL, json=[body])
    if isinstance(data, dict) and data.get("error"):
        raise RuntimeError(data.get("errorText") or "WB не принял карточку")


# ---------------------------------------------------------------- конкуренты
def _price_index_rivals(nm: str) -> list[str]:
    try:
        data = json.loads(PRICE_INDEX_FILE.read_text(encoding="utf-8"))
    except Exception:
        return []
    return [str(i["rival_nm_id"]) for i in data.get("items") or []
            if str(i.get("nm_id")) == nm and i.get("rival_nm_id")]


def rival_ids(nm: str, given: list[str]) -> list[str]:
    if given:
        ids = given
    else:
        ids = [r[1] for r in rival_finder.load_results(nm) if (r[2] or 0) > 1]   # score > 1 — тот же товар
        ids += _price_index_rivals(nm)
    out = []
    for i in ids:
        if i not in out and i != nm:
            out.append(i)
    return out[:MAX_RIVALS * 2]


async def load_rival(nm: str) -> dict | None:
    """card.json (характеристики), отзывы, ссылки на слайды."""
    try:
        data, raw = await comp.fetch_card_basket(nm)
    except Exception:
        log.warning("Rival %s not loaded", nm, exc_info=True)
        return None
    card = raw.get("card") or {}
    base = data["image"].rsplit("/images/", 1)[0]
    photos = int((card.get("media") or {}).get("photo_count") or RIVAL_SLIDES)
    return {
        "nm": nm, "title": data.get("title") or "", "seller": data.get("seller") or "",
        "feedbacks": data.get("feedbacks") or 0, "rating": data.get("rating"),
        "options": [(o.get("name"), o.get("value")) for o in card.get("options") or [] if o.get("name")],
        "description": card.get("description") or "",
        "slides": [f"{base}/images/c516x688/{i}.webp" for i in range(1, min(photos, RIVAL_SLIDES) + 1)],
    }


async def best_rivals(nm: str, given: list[str]) -> list[dict]:
    ids = rival_ids(nm, given)
    rivals = [r for r in await asyncio.gather(*(load_rival(i) for i in ids)) if r]
    rivals.sort(key=lambda r: r["feedbacks"], reverse=True)
    return rivals[:MAX_RIVALS]


async def _download_many(urls: list[str]) -> list[bytes | None]:
    async with comp.public_client(timeout=30, headers=comp.GLOBAL_HEADERS) as client:
        async def one(url):
            try:
                r = await client.get(url)
                return r.content if r.status_code == 200 else None
            except Exception:
                return None
        return list(await asyncio.gather(*(one(u) for u in urls)))


def _own_chars_text(card: dict) -> str:
    return photo_edit._card_chars(card)


def _rivals_text(rivals: list[dict]) -> str:
    parts = []
    for r in rivals:
        opts = "\n".join(f"  - {n}: {v}" for n, v in r["options"][:60]) or "  —"
        parts.append(f"Конкурент {r['nm']} «{r['title']}» (отзывов {r['feedbacks']}):\n{opts}")
    return "\n\n".join(parts) or "—"


# ---------------------------------------------------------------- характеристики
CHARS_PROMPT = """Ты заполняешь характеристики моей карточки товара на Wildberries.
Выше — фото моего товара. Конкуренты ниже продают ТОТ ЖЕ товар (та же модель), но цвет, размеры,
комплектация и материал у них могут отличаться.

Заполни ТОЛЬКО поля из списка «Незаполненные поля». Значение ставь, только если оно:
- следует из моей карточки (название, описание, уже заполненные поля) или явно видно на моих фото; или
- одинаково у конкурентов и не противоречит моей карточке и фото (общие свойства модели).
Цвет, размер, состав/материал, страну, бренд, комплектацию бери только из МОЕЙ карточки/фото.
Если не уверен — не заполняй. Для числовых полей (тип number) — только число в указанных единицах.
Для остальных — список строк (не больше maxCount), короткими словами как на WB.

Отдельно в conflicts укажи уже заполненные мои поля, где значение отличается от конкурентов
(например, у меня «мех», у конкурентов «байка») — я проверю сам.

Моя карточка:
Название: {title}
Предмет: {subject}
Описание: {description}
Заполненные поля:
{own}

Незаполненные поля (id | название | тип | единицы | maxCount):
{missing}

{rivals}"""

CHARS_SCHEMA = {
    "type": "object",
    "properties": {
        "fill": {"type": "array", "items": {
            "type": "object",
            "properties": {"id": {"type": "integer"}, "values": {"type": "array", "items": {"type": "string"}},
                           "source": {"type": "string"}},
            "required": ["id", "values", "source"], "additionalProperties": False}},
        "conflicts": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["fill", "conflicts"],
    "additionalProperties": False,
}


def _value(charc: dict, values: list[str]):
    """Значение в формате WB: число для числовых полей, иначе список строк."""
    values = [v.strip() for v in values if v and v.strip()]
    if not values:
        return None
    if charc.get("charcType") == 4:
        try:
            num = float(values[0].replace(",", ".").split()[0])
        except (ValueError, IndexError):
            return None
        return int(num) if num.is_integer() else num
    limit = charc.get("maxCount") or 0
    return values[:limit] if limit else values


async def plan_chars(card: dict, rivals: list[dict], own_photos: list[bytes]) -> tuple[list[dict], list[str]]:
    charcs = await subject_charcs(card["subjectID"])
    filled = {c.get("id") for c in card.get("characteristics") or []}
    missing = {c["charcID"]: c for c in charcs if c["charcID"] not in filled}
    if not missing:
        return [], []
    lines = "\n".join(
        f"{c['charcID']} | {c['name']} | {'number' if c.get('charcType') == 4 else 'string'} | "
        f"{c.get('unitName') or '—'} | {c.get('maxCount') or '—'}" for c in missing.values())
    content = [b for b in (product_match._image_block(p) for p in own_photos[:3] if p) if b]
    content.append({"type": "text", "text": CHARS_PROMPT.format(
        title=card.get("title") or "—", subject=card.get("subjectName") or "—",
        description=(card.get("description") or "—")[:2000], own=_own_chars_text(card),
        missing=lines, rivals=_rivals_text(rivals))})
    response = await product_match._create(
        [{"role": "user", "content": content}],
        {"effort": "medium", "format": {"type": "json_schema", "schema": CHARS_SCHEMA}})
    if response.stop_reason == "refusal":
        raise RuntimeError("ИИ отказался заполнять характеристики")
    data = json.loads(next((b.text for b in response.content if b.type == "text"), "{}"))
    fill = []
    for f in data.get("fill") or []:
        charc = missing.get(f.get("id"))
        value = _value(charc, f.get("values") or []) if charc else None
        if value is not None:
            fill.append({"id": charc["charcID"], "name": charc["name"], "value": value,
                         "unit": charc.get("unitName") or "", "source": f.get("source") or ""})
    return fill, data.get("conflicts") or []


def _chars_report(card: dict, fill: list[dict], conflicts: list[str], rivals: list[dict]) -> str:
    def show(v):
        return ", ".join(map(str, v)) if isinstance(v, list) else str(v)
    lines = [f"📋 {card.get('vendorCode')} ({card.get('nmID')}): характеристики",
             "Конкуренты: " + (", ".join(f"{r['nm']} ({r['feedbacks']} отз.)" for r in rivals) or "нет"), ""]
    if fill:
        lines.append(f"➕ Предлагаю заполнить ({len(fill)}):")
        lines += [f"• {f['name']}: {show(f['value'])}{' ' + f['unit'] if f['unit'] else ''} — {f['source']}"
                  for f in fill]
    else:
        lines.append("Заполнить нечего: все поля уже заполнены или данных нет.")
    if conflicts:
        lines += ["", "⚠️ Проверьте сами (у вас не так, как у конкурентов):"] + [f"• {c}" for c in conflicts]
    return "\n".join(lines)


# ---------------------------------------------------------------- фото
PHOTOS_PROMPT = """Ты дизайнер карточек Wildberries. Первые фото (RIVAL) — слайды лучшего конкурента,
он продаёт тот же товар. Дальше (MY №N) — мои фото.

1. Разбери стиль инфографики конкурента: что на каком слайде (главное, преимущества, материал,
   размеры, применение), цвет плашки заголовка и акцентный цвет (#RRGGBB).
2. Для КАЖДОГО моего фото напиши заголовок (до 28 символов) и 0–4 преимущества (до 24 символов),
   как у конкурента на слайде с той же ролью.
   ВАЖНО: если на моём фото уже есть любые надписи, плашки, инфографика или это таблица размеров —
   headline и bullets ОБЯЗАТЕЛЬНО пустые (фото только улучшим), иначе текст ляжет поверх старого.
3. В missing перечисли слайды, которые есть у конкурента, а у меня нет (их надо снять/сделать).

Факты — только из моей карточки ниже. У конкурента бери стиль и структуру, не его факты.
Без цен, скидок, «хит», «лучший», «№1», контактов, чужих брендов и медицинских обещаний.

Моя карточка:
Название: {title}
Предмет: {subject}
Характеристики:
{chars}
Описание: {description}"""

PHOTOS_SCHEMA = {
    "type": "object",
    "properties": {
        "plate": {"type": "string"},
        "accent": {"type": "string"},
        "style": {"type": "string"},
        "slides": {"type": "array", "items": {
            "type": "object",
            "properties": {"n": {"type": "integer"}, "role": {"type": "string"},
                           "headline": {"type": "string"},
                           "bullets": {"type": "array", "items": {"type": "string"}}},
            "required": ["n", "role", "headline", "bullets"], "additionalProperties": False}},
        "missing": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["plate", "accent", "style", "slides", "missing"],
    "additionalProperties": False,
}


async def plan_photos(card: dict, rival: dict | None, own: list[bytes]) -> dict:
    content: list[dict] = []
    if rival:
        for data in await _download_many(rival["slides"]):
            block = product_match._image_block(data) if data else None
            if block:
                content += [{"type": "text", "text": "RIVAL:"}, block]
    for n, data in enumerate(own, 1):
        block = product_match._image_block(data) if data else None
        if block:
            content += [{"type": "text", "text": f"MY №{n}:"}, block]
    content.append({"type": "text", "text": PHOTOS_PROMPT.format(
        title=card.get("title") or "—", subject=card.get("subjectName") or "—",
        chars=_own_chars_text(card), description=(card.get("description") or "—")[:1500])})
    response = await product_match._create(
        [{"role": "user", "content": content}],
        {"effort": "medium", "format": {"type": "json_schema", "schema": PHOTOS_SCHEMA}})
    if response.stop_reason == "refusal":
        raise RuntimeError("ИИ отказался разбирать фото")
    return json.loads(next((b.text for b in response.content if b.type == "text"), "{}"))


async def make_photo(before: bytes, slide: dict | None, plate: str, accent: str) -> bytes:
    after = await photo_edit.photoroom_edit(before) if photo_edit.photoroom_key() else photo_edit.local_enhance(before)
    if slide and (slide.get("headline") or slide.get("bullets")):
        after = photo_edit.render_info(after, slide.get("headline", "").strip(),
                                       [b.strip() for b in slide.get("bullets") or [] if b.strip()][:4],
                                       plate, accent)
    return after


# ---------------------------------------------------------------- Telegram
def _kb(kind: str, token: str, label: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton(label, callback_data=f"cboost:{kind}:{token}"),
                                  InlineKeyboardButton("❌ Отмена", callback_data=f"cboost:no:{token}")]])


async def _send_text(bot, chat_id: int, text: str, markup=None) -> None:
    chunks = [text[i:i + 3900] for i in range(0, len(text), 3900)] or [""]
    for i, chunk in enumerate(chunks):
        await bot.send_message(chat_id, chunk, reply_markup=markup if i == len(chunks) - 1 else None)


async def run(bot, chat_id: int, key: str, mode: str, given: list[str], skip: set[int] | None = None) -> None:
    cards = await photo_audit._wb.get_all_cards()
    card = photo_audit.find_card(cards, key)
    if not card:
        await bot.send_message(chat_id, f"Товар «{key}» не найден (артикул продавца или nmId)")
        return
    nm, article = str(card.get("nmID")), card.get("vendorCode") or "—"
    rivals = await best_rivals(nm, given)
    if not rivals:
        await bot.send_message(chat_id, f"{article}: конкуренты не найдены. Укажите nmId: "
                                        f"/card_boost {article} <nmId конкурента>, или сначала /find_rivals {nm}")
        if mode != "photos":
            return
    best = rivals[0] if rivals else None
    if best:
        await bot.send_message(chat_id, f"🏆 Лучший конкурент: {best['nm']} — {best['title'][:60]} "
                                        f"({best['feedbacks']} отзывов, ★{best['rating'] or '—'})\n"
                                        f"https://www.wildberries.ru/catalog/{best['nm']}/detail.aspx")

    photos = (card.get("photos") or [])[:MAX_PHOTOS]
    urls = [photo_audit._photo_url(p, "big", "c516x688") for p in photos]
    own = [b for b in await _download_many([u for u in urls if u]) if b]

    if mode in ("all", "chars") and rivals:
        fill, conflicts = await plan_chars(card, rivals, own)
        token = secrets.token_hex(4)
        markup = None
        if fill:
            _pending[token] = {"kind": "chars", "card": card, "fill": fill, "article": article}
            markup = _kb("chars", token, f"✅ Записать {len(fill)} в карточку")
        await _send_text(bot, chat_id, _chars_report(card, fill, conflicts, rivals), markup)

    if mode in ("all", "photos"):
        if not own:
            await bot.send_message(chat_id, f"{article}: не удалось скачать фото карточки")
            return
        skip = skip or set()
        todo = len([n for n in range(1, len(own) + 1) if n not in skip])
        await bot.send_message(chat_id, f"🖼 Делаю {todo} фото в стиле конкурента…"
                               + (f" (не трогаю №{', '.join(map(str, sorted(skip)))})" if skip else ""))
        plan = await plan_photos(card, best, own)
        by_n = {s["n"]: s for s in plan.get("slides") or []}
        results = []
        for n, before in enumerate(own, 1):
            if n in skip:
                continue   # это фото остаётся как есть
            try:
                results.append((n, before, await make_photo(before, by_n.get(n), plan.get("plate", ""),
                                                            plan.get("accent", ""))))
            except Exception as exc:
                log.exception("card_boost photo %s failed", n)
                await bot.send_message(chat_id, f"❌ Фото №{n}: {str(exc)[:200]}")
        if not results:
            return
        os.makedirs(photo_edit.EDIT_DIR, exist_ok=True)
        token = secrets.token_hex(4)
        items = []
        for n, before, after in results:
            paths = {k: os.path.join(photo_edit.EDIT_DIR, f"{nm}_{n}_{token}_{k}.jpg") for k in ("orig", "new")}
            for k, data in (("orig", before), ("new", after)):
                with open(paths[k], "wb") as f:
                    f.write(data)
            items.append({"n": n, **paths})
        _pending[token] = {"kind": "photos", "nm": nm, "article": article, "items": items}

        media = [InputMediaPhoto(io.BytesIO(photo_edit.compare_image(b, a)), caption=f"№{n}")
                 for n, b, a in results]
        for i in range(0, len(media), 10):
            await bot.send_media_group(chat_id, media[i:i + 10])
        texts = [f"№{s['n']} ({s['role']}): " + " · ".join([s['headline']] + s['bullets'])
                 for s in sorted(by_n.values(), key=lambda s: s["n"]) if s.get("headline") or s.get("bullets")]
        summary = [f"🎨 Стиль конкурента: {plan.get('style') or '—'}"] + texts
        if plan.get("missing"):
            summary += ["", "➕ У конкурента есть, у вас нет (нужно снять/сделать):"] + \
                       [f"• {m}" for m in plan["missing"]]
        summary += ["", "Проверьте каждое фото «до / после». Заменить все на WB?"
                    + (f" Фото №{', '.join(map(str, sorted(skip)))} не меняются." if skip else "")]
        await _send_text(bot, chat_id, "\n".join(summary),
                         _kb("photos", token, f"✅ Заменить {len(results)} фото на WB"))


def _parse(args: list[str]) -> tuple[str, str, list[str], set[int]]:
    """артикул, режим (all/chars/photos), nmId конкурентов, номера фото, которые не трогать (без 4 / -4)."""
    key, given, skip = "", [], set()
    chars = photos = skip_next = False
    for a in args:
        low = a.lower().strip(",")
        if not key:
            key = a
        elif low.startswith("харак") or low in ("chars", "char"):
            chars = True
        elif low in ("фото", "photo", "photos"):
            photos = True
        elif low in ("без", "кроме", "skip", "except"):
            skip_next = True
        elif low.lstrip("-№").isdigit() and len(low.lstrip("-№")) <= 2 and (skip_next or low.startswith("-")):
            skip.add(int(low.lstrip("-№")))
        else:
            nm = comp.extract_nm_id(a)
            if nm and nm.isdigit() and len(nm) >= 6:
                given.append(nm)
    mode = "chars" if chars and not photos else "photos" if photos and not chars else "all"
    return key, mode, given, skip


async def cmd_card_boost(update: Update, context: ContextTypes.DEFAULT_TYPE):
    global _busy
    if not funnel_daily._is_admin(update):
        return
    key, mode, given, skip = _parse(context.args or [])
    if not key:
        await update.message.reply_text(
            "Использование:\n/card_boost <артикул> [nmId конкурента …] — характеристики + все фото\n"
            "/card_boost <артикул> харак — только характеристики\n"
            "/card_boost <артикул> фото — только фото\n"
            "/card_boost <артикул> фото без 4 — все фото, кроме №4 (оно останется как есть)\n"
            "Конкуренты по умолчанию — из /find_rivals и отчёта «Индекс цен».")
        return
    if not product_match.enabled():
        await update.message.reply_text("Нужен ANTHROPIC_API_KEY в Railway Variables")
        return
    if _busy:
        await update.message.reply_text("⏳ Уже работаю над карточкой, дождитесь результата")
        return
    chat_id = update.effective_chat.id
    await update.message.reply_text("⏳ Смотрю конкурентов и карточку… (фото — несколько минут)")

    async def job():
        global _busy
        _busy = True
        try:
            await run(context.bot, chat_id, key, mode, given, skip)
        except Exception as exc:
            log.exception("card_boost failed")
            await context.bot.send_message(chat_id, f"❌ card_boost: {str(exc)[:300]}")
        finally:
            _busy = False

    context.application.create_task(job())


async def on_button(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not query.from_user or query.from_user.id != funnel_daily._admin_id():
        await query.answer()
        return
    _, action, token = query.data.split(":", 2)
    item = _pending.get(token)
    if not item:
        await query.answer("Данные устарели (бот перезапускался). Запустите /card_boost заново.", show_alert=True)
        return
    await query.answer()
    await query.edit_message_reply_markup(None)
    if action == "no":
        _pending.pop(token, None)
        await query.message.reply_text("❌ Отменено, на WB ничего не менялось")
        return

    if action == "chars":
        _pending.pop(token, None)
        try:
            await update_card(item["card"], item["fill"])
        except Exception as exc:
            log.exception("card update failed")
            await query.message.reply_text(f"❌ {item['article']}: WB не принял характеристики — {str(exc)[:300]}")
            return
        await query.message.reply_text(f"✅ {item['article']}: записано {len(item['fill'])} характеристик "
                                       "(на сайте обновится в течение часа)")
        return

    if action in ("photos", "undo"):
        key = "new" if action == "photos" else "orig"
        flag = "uploaded" if action == "photos" else "restored"
        todo = [it for it in item["items"] if not it.get(flag)]
        await query.message.reply_text(f"⏳ {item['article']}: загружаю {len(todo)} фото по одному "
                                       f"(WB ограничивает частоту, ~{int(photo_edit.UPLOAD_GAP)} сек. на фото)…")
        errors, limited = [], False
        for it in todo:
            if limited:
                errors.append(f"№{it['n']}: не загружено — WB ограничил частоту")
                continue
            try:
                with open(it[key], "rb") as f:
                    await photo_edit.upload_to_wb(item["nm"], it["n"], f.read())
                it[flag] = True
            except Exception as exc:
                log.exception("card_boost upload failed")
                limited = "ограничил" in str(exc)   # после 429 остальные не долбим — их загрузит «Повторить»
                errors.append(f"№{it['n']}: {str(exc)[:150]}")
        done = sum(1 for it in item["items"] if it.get(flag))
        lines = [f"{'✅' if action == 'photos' else '↩️'} {item['article']}: "
                 f"{'заменено' if action == 'photos' else 'возвращено оригиналов'} {done} из {len(item['items'])}"]
        lines += errors
        buttons = []
        if errors:
            buttons.append(InlineKeyboardButton("🔁 Повторить оставшиеся (через 5–10 мин.)",
                                                callback_data=f"cboost:{action}:{token}"))
        if action == "photos" and done:
            buttons.append(InlineKeyboardButton("↩️ Вернуть все оригиналы", callback_data=f"cboost:undo:{token}"))
        if not buttons:
            _pending.pop(token, None)
        await query.message.reply_text("\n".join(lines),
                                       reply_markup=InlineKeyboardMarkup([[b] for b in buttons]) if buttons else None)


def register(app: Application) -> None:
    app.add_handler(CommandHandler("card_boost", cmd_card_boost))
    app.add_handler(CallbackQueryHandler(on_button, pattern=r"^cboost:"))
