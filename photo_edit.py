"""
Бот сам редактирует фото карточки и после подтверждения заменяет его на WB.

/photo_fix <артикул> [№]              — фото №N (по умолчанию главное) → 3:4, 1200×1600, свет, контраст, резкость.
                                        С PHOTOROOM_API_KEY: ещё вырезает товар на белый фон, ИИ-свет и тень.
/photo_fix <артикул> [№] фон <описание> — ИИ-фон по описанию (Photoroom), например «фон светлая ванная».
/photo_fix top [N]                    — главные фото N товаров из /photos, которым фото нужнее всего (до 10).
/photo_fix <артикул> [№] инфо          — инфографика: заголовок и 3–4 преимущества поверх фото.
                                        Текст пишет Claude по данным карточки (нужен ANTHROPIC_API_KEY).
/photo_fix <артикул> [№] инфо Заголовок; плюс 1; плюс 2 — свой текст (первая часть — заголовок).

Каждый результат приходит «до / после» с кнопками: «✅ Заменить на WB» и «❌ Отмена».
Оригинал сохраняется — после замены есть кнопка «↩️ Вернуть оригинал».
Claude проверяет, что на новом фото тот же товар (ничего не дорисовано и не изменено).
"""
from __future__ import annotations

import asyncio
import io
import json
import logging
import os
import secrets

import httpx
from PIL import Image, ImageDraw, ImageEnhance, ImageFilter, ImageFont, ImageOps, ImageStat
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, InputFile, Update
from telegram.ext import Application, CallbackQueryHandler, CommandHandler, ContextTypes

import funnel_daily
import photo_audit
import product_match
from storage import DATA_DIR
from wb_api import CONTENT_BASE_URL

log = logging.getLogger(__name__)

OUT_W, OUT_H = 1200, 1600        # 3:4, больше минимума WB 900×1200
PHOTOROOM_URL = "https://image-api.photoroom.com/v2/edit"
EDIT_DIR = os.path.join(DATA_DIR, "photo_edits")
TOP_MAX = 10
UPLOAD_TRIES = 6             # повторы загрузки на WB при 429
UPLOAD_GAP = float(os.getenv("PHOTO_UPLOAD_GAP", "12") or 12)   # сек. между загрузками фото (лимит WB)
_upload_lock = asyncio.Lock()   # все загрузки фото — по одной, с паузой: и /photo_fix, и /card_boost
_last_upload = 0.0
_pending: dict[str, dict] = {}   # token → {nm, n, article, new, orig}
_busy = False
_FONT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fonts", "DejaVuSans-Bold.ttf")
_FONT_REGULAR = os.path.join(os.path.dirname(_FONT), "DejaVuSans.ttf")
INFO_WORDS = ("инфо", "info", "текст")


def photoroom_key() -> str:
    return os.getenv("PHOTOROOM_API_KEY", "").strip()


# ---------------------------------------------------------------- редактирование
def _to_jpeg(im: Image.Image, quality: int = 95) -> bytes:
    out = io.BytesIO()
    im.convert("RGB").save(out, "JPEG", quality=quality, optimize=True)
    return out.getvalue()


def _border_color(im: Image.Image) -> tuple[int, int, int]:
    """Цвет фона по краям фото — им дополняем до 3:4, чтобы ничего не обрезать."""
    w, h = im.size
    strips = [im.crop((0, 0, w, 2)), im.crop((0, h - 2, w, h)), im.crop((0, 0, 2, h)), im.crop((w - 2, 0, w, h))]
    meds = [ImageStat.Stat(s).median for s in strips]
    return tuple(sorted(m[i] for m in meds)[len(meds) // 2] for i in range(3))


def local_enhance(data: bytes) -> bytes:
    """Без внешних сервисов: 3:4 без обрезки товара, 1200×1600, автоконтраст, цвет, резкость."""
    im = ImageOps.exif_transpose(Image.open(io.BytesIO(data))).convert("RGB")
    w, h = im.size
    if abs(w / h - OUT_W / OUT_H) > 0.01:
        nw, nh = (w, round(w * OUT_H / OUT_W)) if w / h > OUT_W / OUT_H else (round(h * OUT_W / OUT_H), h)
        canvas = Image.new("RGB", (nw, nh), _border_color(im))
        canvas.paste(im, ((nw - w) // 2, (nh - h) // 2))
        im = canvas
    im = im.resize((OUT_W, OUT_H), Image.LANCZOS)
    im = ImageOps.autocontrast(im, cutoff=0.5, preserve_tone=True)
    im = ImageEnhance.Color(im).enhance(1.06)
    im = im.filter(ImageFilter.UnsharpMask(radius=1.4, percent=60, threshold=3))
    return _to_jpeg(im)


async def photoroom_edit(data: bytes, prompt: str = "") -> bytes:
    """Photoroom: вырезать товар, белый (или ИИ-) фон, ИИ-свет, мягкая тень, 1200×1600."""
    form = {"shadow.mode": "ai.soft", "lighting.mode": "ai.auto", "padding": "0.08",
            "outputSize": f"{OUT_W}x{OUT_H}", "export.format": "jpeg"}
    if prompt:
        form["background.prompt"] = prompt
    else:
        form["background.color"] = "FFFFFF"
    src = _to_jpeg(ImageOps.exif_transpose(Image.open(io.BytesIO(data))))
    async with httpx.AsyncClient(timeout=180, trust_env=False) as client:
        r = await client.post(PHOTOROOM_URL, headers={"x-api-key": photoroom_key()}, data=form,
                              files={"imageFile": ("photo.jpg", src, "image/jpeg")})
    if r.status_code != 200:
        raise RuntimeError(f"Photoroom HTTP {r.status_code}: {r.text[:200]}")
    return _to_jpeg(Image.open(io.BytesIO(r.content)))


# ---------------------------------------------------------------- инфографика
INFO_PROMPT = """Ты делаешь инфографику для фото товара на Wildberries. Фото товара выше, данные карточки ниже.

Напиши по-русски:
- headline — короткий заголовок: что это за товар и его главное свойство (до 28 символов);
- bullets — 3–4 преимущества для покупателя, каждое до 24 символов.

Правила WB и честности:
- только факты из данных карточки или явно видные на фото; ничего не выдумывай;
- без цен, скидок, «акция», «хит», «лучший», «№1», без контактов, ссылок и чужих брендов;
- без медицинских обещаний;
- простые слова, без точки в конце.

Карточка:
Название: {title}
Предмет: {subject}
Характеристики:
{chars}
Описание: {description}"""

INFO_SCHEMA = {
    "type": "object",
    "properties": {
        "headline": {"type": "string"},
        "bullets": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["headline", "bullets"],
    "additionalProperties": False,
}


def _card_chars(card: dict) -> str:
    lines = []
    for ch in card.get("characteristics") or []:
        value = ch.get("value")
        if isinstance(value, list):
            value = ", ".join(str(v) for v in value if v)
        if ch.get("name") and value not in (None, ""):
            lines.append(f"- {ch['name']}: {value}")
    return "\n".join(lines[:30]) or "—"


async def info_text(card: dict, photo: bytes) -> tuple[str, list[str]]:
    """Claude пишет заголовок и преимущества по данным карточки."""
    block = product_match._image_block(photo)
    content = ([block] if block else []) + [{"type": "text", "text": INFO_PROMPT.format(
        title=card.get("title") or "—", subject=card.get("subjectName") or "—",
        chars=_card_chars(card), description=(card.get("description") or "—")[:1500])}]
    response = await product_match._create(
        [{"role": "user", "content": content}],
        {"effort": "low", "format": {"type": "json_schema", "schema": INFO_SCHEMA}}, max_tokens=4000)
    if response.stop_reason == "refusal":
        raise RuntimeError("ИИ отказался писать текст")
    data = json.loads(next((b.text for b in response.content if b.type == "text"), "{}"))
    return data.get("headline", "").strip(), [b.strip() for b in data.get("bullets") or [] if b.strip()][:4]


def parse_info(text: str) -> tuple[str, list[str]]:
    """«Заголовок; плюс 1; плюс 2» → (заголовок, [плюсы])."""
    parts = [p.strip() for p in text.replace("\n", ";").split(";") if p.strip()]
    return (parts[0], parts[1:5]) if parts else ("", [])


def _font(size: int, bold: bool = True) -> ImageFont.FreeTypeFont:
    try:
        return ImageFont.truetype(_FONT if bold else _FONT_REGULAR, size)
    except OSError:
        return ImageFont.load_default()


def _wrap(draw: ImageDraw.ImageDraw, text: str, font, max_w: int) -> list[str]:
    lines, cur = [], ""
    for word in text.split():
        cand = f"{cur} {word}".strip()
        if not cur or draw.textlength(cand, font=font) <= max_w:
            cur = cand
        else:
            lines.append(cur)
            cur = word
    return lines + ([cur] if cur else [])


def _fit(draw, text: str, max_w: int, max_lines: int, size: int, min_size: int) -> tuple:
    """Самый крупный шрифт, при котором текст влезает в max_lines строк."""
    while True:
        font = _font(size)
        lines = _wrap(draw, text, font, max_w)
        if (len(lines) <= max_lines and all(draw.textlength(l, font=font) <= max_w for l in lines)) \
                or size <= min_size:
            return font, lines[:max_lines]
        size -= 2


def _hex(color: str, default: tuple) -> tuple:
    try:
        c = color.strip().lstrip("#")
        return tuple(int(c[i:i + 2], 16) for i in (0, 2, 4))
    except (AttributeError, ValueError):
        return default


def render_info(photo: bytes, headline: str, bullets: list[str],
                plate: str = "", accent: str = "") -> bytes:
    """Заголовок сверху на тёмной плашке, преимущества — светлые плашки с галочкой внизу слева.
    plate/accent — цвета #RRGGBB (например, как в инфографике конкурента)."""
    im = Image.open(io.BytesIO(photo)).convert("RGB").resize((OUT_W, OUT_H), Image.LANCZOS)
    layer = Image.new("RGBA", im.size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(layer)
    margin, pad = 48, 28
    dark = _hex(plate, (30, 30, 36)) + (235,)        # плашка заголовка
    accent = _hex(accent, (124, 58, 237)) + (255,)   # кружок с галочкой
    head_text = "white" if sum(dark[:3]) < 450 else (25, 25, 30)

    if headline:
        font, lines = _fit(draw, headline.upper(), OUT_W - 2 * margin - 2 * pad, 2, 70, 40)
        line_h = font.size + 14
        box_h = pad * 2 + line_h * len(lines) - 14
        draw.rounded_rectangle([margin, margin, OUT_W - margin, margin + box_h], 30, fill=dark)
        y = margin + pad
        for line in lines:
            draw.text((OUT_W // 2, y), line, font=font, fill=head_text, anchor="mt")
            y += line_h

    max_w = int(OUT_W * 0.62)
    y = OUT_H - margin
    for text in reversed(bullets):
        font, lines = _fit(draw, text, max_w - 2 * pad - 70, 2, 44, 30)
        line_h = font.size + 10
        box_h = max(96, pad * 2 + line_h * len(lines) - 10)
        width = int(max(draw.textlength(l, font=font) for l in lines)) + 2 * pad + 70
        top = y - box_h
        draw.rounded_rectangle([margin, top, margin + width, y], 26, fill=(255, 255, 255, 240),
                               outline=(225, 225, 230, 255), width=2)
        cx, cy, r = margin + pad + 22, top + box_h // 2, 22
        draw.ellipse([cx - r, cy - r, cx + r, cy + r], fill=accent)
        draw.line([(cx - 10, cy), (cx - 3, cy + 8), (cx + 11, cy - 8)], fill="white", width=6, joint="curve")
        ty = top + (box_h - (line_h * len(lines) - 10)) // 2
        for line in lines:
            draw.text((margin + pad + 60, ty), line, font=font, fill=(25, 25, 30))
            ty += line_h
        y = top - 18

    im = Image.alpha_composite(im.convert("RGBA"), layer)
    return _to_jpeg(im)


def compare_image(before: bytes, after: bytes) -> bytes:
    """Картинка «до | после» для Telegram."""
    side = []
    for data in (before, after):
        im = Image.open(io.BytesIO(data)).convert("RGB")
        im.thumbnail((600, 800))
        side.append(im)
    gap, top = 16, 50
    w = side[0].width + side[1].width + gap
    h = max(s.height for s in side) + top
    canvas = Image.new("RGB", (w, h), "white")
    draw = ImageDraw.Draw(canvas)
    try:
        font = ImageFont.truetype(_FONT, 28)
    except OSError:
        font = ImageFont.load_default()
    x = 0
    for im, label in zip(side, ("ДО", "ПОСЛЕ")):
        canvas.paste(im, (x, top))
        draw.text((x + 10, 10), label, fill="black", font=font)
        x += im.width + gap
    return _to_jpeg(canvas, 88)


async def same_product(before: bytes, after: bytes) -> str:
    """Проверка ИИ, что товар не изменился. Пусто — проверка не проводилась."""
    if not product_match.enabled():
        return ""
    try:
        res = (await product_match.judge([before], [("edit", [after])])).get("edit") or {}
    except Exception as exc:
        return f"⚠️ ИИ не проверил товар: {product_match.describe_error(exc)}"
    if res.get("same"):
        return f"🤖 ИИ: товар тот же ({res.get('confidence')}%)"
    return f"⚠️ ИИ: товар мог измениться — {res.get('reason') or 'проверьте внимательно'}"


# ---------------------------------------------------------------- WB
async def upload_to_wb(nm: str, number: int, data: bytes) -> None:
    """Заменяет фото №number карточки nm (WB content v3 media/file)."""
    global _last_upload
    headers = dict(photo_audit._wb.content_headers)
    headers.update({"X-Nm-Id": str(nm), "X-Photo-Number": str(number)})
    loop = asyncio.get_running_loop()
    async with _upload_lock, httpx.AsyncClient(timeout=120) as client:
        for attempt in range(UPLOAD_TRIES):
            pause = _last_upload + UPLOAD_GAP - loop.time()
            if pause > 0:
                await asyncio.sleep(pause)
            r = await client.post(CONTENT_BASE_URL + "/content/v3/media/file", headers=headers,
                                  files={"uploadfile": ("photo.jpg", data, "image/jpeg")})
            _last_upload = loop.time()
            if r.status_code != 429 or attempt == UPLOAD_TRIES - 1:
                break
            # WB ограничивает частоту запросов: ждём, сколько он сказал (X-RateLimit-Retry / Retry-After).
            try:
                wait = float(r.headers.get("X-RateLimit-Retry") or r.headers.get("Retry-After") or 0)
            except ValueError:
                wait = 0
            await asyncio.sleep(min(max(wait, 20 * (attempt + 1)), 120))
    if r.status_code == 429:
        raise RuntimeError("WB временно ограничил загрузку фото (слишком много запросов). "
                           "Подождите пару минут и нажмите «✅ Заменить на WB» ещё раз")
    try:
        js = r.json()
    except ValueError:
        js = {}
    if r.status_code != 200 or js.get("error"):
        raise RuntimeError(f"WB HTTP {r.status_code}: {(js.get('errorText') or r.text)[:300]}")


async def _download(url: str) -> bytes:
    async with httpx.AsyncClient(timeout=60, follow_redirects=True) as client:
        r = await client.get(url)
    if r.status_code != 200:
        raise RuntimeError(f"не скачалось фото (HTTP {r.status_code})")
    return r.content


# ---------------------------------------------------------------- Telegram
def _keyboard(token: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton("✅ Заменить на WB", callback_data=f"phfix:up:{token}"),
                                  InlineKeyboardButton("❌ Отмена", callback_data=f"phfix:no:{token}")]])


async def fix_one(bot, chat_id: int, card: dict, number: int, prompt: str = "",
                  info: str | None = None) -> None:
    nm, article = str(card.get("nmID")), card.get("vendorCode") or "—"
    photos = card.get("photos") or []
    if not 1 <= number <= len(photos):
        await bot.send_message(chat_id, f"{article}: у карточки {len(photos)} фото, №{number} нет")
        return
    url = photo_audit._photo_url(photos[number - 1], "big", "c516x688")
    before = await _download(url)
    if photoroom_key():
        after, how = await photoroom_edit(before, prompt), ("ИИ-фон: " + prompt if prompt else "белый фон, ИИ-свет и тень")
    else:
        after, how = local_enhance(before), "3:4, свет, контраст, резкость"
    if info is not None:
        headline, bullets = parse_info(info) if info else await info_text(card, before)
        if not headline and not bullets:
            raise RuntimeError("нет текста для инфографики")
        after = render_info(after, headline, bullets)
        how += "\nТекст: " + " · ".join([headline] + bullets)
    check = await same_product(before, after)

    os.makedirs(EDIT_DIR, exist_ok=True)
    token = secrets.token_hex(4)
    paths = {k: os.path.join(EDIT_DIR, f"{nm}_{number}_{token}_{k}.jpg") for k in ("orig", "new")}
    with open(paths["orig"], "wb") as f:
        f.write(before)
    with open(paths["new"], "wb") as f:
        f.write(after)
    _pending[token] = {"nm": nm, "n": number, "article": article, **paths}

    caption = "\n".join(x for x in (f"📸 {article} ({nm}), фото №{number}", f"Сделано: {how}", check) if x)
    await bot.send_photo(chat_id, InputFile(io.BytesIO(compare_image(before, after)), "compare.jpg"),
                         caption=caption)
    await bot.send_document(chat_id, InputFile(io.BytesIO(after), f"{article}_{number}.jpg"),
                            caption="Новое фото в полном качестве. Заменить его на WB?",
                            reply_markup=_keyboard(token))


def _parse(args: list[str]) -> tuple[str, int, str, str | None]:
    """→ (артикул, № фото, ИИ-фон, текст инфографики: None — без неё, "" — пишет Claude)."""
    key, number, prompt, info = "", 1, "", None
    for i, a in enumerate(args):
        if a.lower() in ("фон", "bg"):
            prompt = " ".join(args[i + 1:])
            break
        if a.lower() in INFO_WORDS:
            info = " ".join(args[i + 1:])
            break
        if not key:
            key = a
        elif a.isdigit():
            number = int(a)
    return key, number, prompt, info


async def cmd_photo_fix(update: Update, context: ContextTypes.DEFAULT_TYPE):
    global _busy
    if not funnel_daily._is_admin(update):
        return
    key, number, prompt, info = _parse(context.args or [])
    if not key:
        await update.message.reply_text(
            "Использование:\n/photo_fix <артикул> [№ фото] — улучшить фото (по умолчанию главное)\n"
            "/photo_fix <артикул> [№] фон <описание> — ИИ-фон\n"
            "/photo_fix <артикул> [№] инфо — надписи и преимущества на фото (текст пишет ИИ)\n"
            "/photo_fix <артикул> [№] инфо Заголовок; плюс 1; плюс 2 — свой текст\n"
            "/photo_fix top [N] — главные фото худших товаров")
        return
    if info == "" and not product_match.enabled():
        await update.message.reply_text("Текст для инфографики пишет ИИ — нужен ANTHROPIC_API_KEY в Railway.\n"
                                        "Или напишите текст сами: /photo_fix <артикул> инфо Заголовок; плюс 1; плюс 2")
        return
    if prompt and not photoroom_key():
        await update.message.reply_text("ИИ-фон требует PHOTOROOM_API_KEY в Railway Variables")
        return
    if _busy:
        await update.message.reply_text("⏳ Уже редактирую фото, дождитесь результата")
        return
    chat_id = update.effective_chat.id
    await update.message.reply_text("⏳ Редактирую фото…" + ("" if photoroom_key() else
                                    " (без PHOTOROOM_API_KEY — только свет/3:4/резкость, фон не меняется)"))

    async def job():
        global _busy
        _busy = True
        try:
            cards = await photo_audit._wb.get_all_cards()
            if key.lower() == "top":
                count = min(number if len(context.args or []) > 1 else 5, TOP_MAX)
                rows, _, _ = await photo_audit.audit(cards)
                by_nm = {str(c.get("nmID")): c for c in cards}
                picked = [by_nm[r["nm"]] for r in rows if r["points"] >= 2 and r["photos"]][:count]
                if not picked:
                    await context.bot.send_message(chat_id, "✅ Товаров с проблемными фото нет")
                for card in picked:
                    try:
                        await fix_one(context.bot, chat_id, card, 1)
                    except Exception as exc:
                        log.exception("Photo fix failed")
                        await context.bot.send_message(chat_id, f"❌ {card.get('vendorCode')}: {exc}")
                return
            card = photo_audit.find_card(cards, key)
            if not card:
                await context.bot.send_message(chat_id, f"Товар «{key}» не найден (артикул продавца или nmId)")
                return
            await fix_one(context.bot, chat_id, card, number, prompt, info)
        except Exception as exc:
            log.exception("Photo fix failed")
            await context.bot.send_message(chat_id, f"❌ Редактирование фото: {str(exc)[:300]}")
        finally:
            _busy = False

    context.application.create_task(job())


def _from_disk(token: str) -> dict | None:
    """После перезапуска бота — восстановить правку по файлам в EDIT_DIR."""
    try:
        names = [n for n in os.listdir(EDIT_DIR) if n.endswith(f"_{token}_new.jpg")]
    except OSError:
        return None
    if not names:
        return None
    nm, number = names[0].split("_")[:2]
    base = os.path.join(EDIT_DIR, f"{nm}_{number}_{token}_")
    return _pending.setdefault(token, {"nm": nm, "n": int(number), "article": nm,
                                       "new": base + "new.jpg", "orig": base + "orig.jpg"})


async def on_button(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not query.from_user or query.from_user.id != funnel_daily._admin_id():
        await query.answer()
        return
    _, action, token = query.data.split(":", 2)
    item = _pending.get(token) or _from_disk(token)
    if not item:
        await query.answer("Файлы правки не найдены. Сделайте /photo_fix заново.", show_alert=True)
        return
    await query.answer()
    label = f"{item['article']} фото №{item['n']}"
    if action == "no":
        _pending.pop(token, None)
        for k in ("new", "orig"):
            try:
                os.remove(item[k])
            except OSError:
                pass
        await query.edit_message_reply_markup(None)
        await query.message.reply_text(f"❌ {label}: отменено, на WB ничего не менялось")
        return
    path = item["new"] if action == "up" else item["orig"]
    try:
        with open(path, "rb") as f:
            await upload_to_wb(item["nm"], item["n"], f.read())
    except Exception as exc:
        log.exception("WB photo upload failed")
        await query.message.reply_text(f"❌ {label}: WB не принял фото — {str(exc)[:300]}")
        return
    if action == "up":
        await query.edit_message_reply_markup(InlineKeyboardMarkup(
            [[InlineKeyboardButton("↩️ Вернуть оригинал", callback_data=f"phfix:undo:{token}")]]))
        await query.message.reply_text(f"✅ {label}: заменено на WB (на сайте обновится в течение ~часа)")
    else:
        _pending.pop(token, None)
        await query.edit_message_reply_markup(None)
        await query.message.reply_text(f"↩️ {label}: оригинал возвращён на WB")


def register(app: Application) -> None:
    app.add_handler(CommandHandler("photo_fix", cmd_photo_fix))
    app.add_handler(CallbackQueryHandler(on_button, pattern=r"^phfix:"))
