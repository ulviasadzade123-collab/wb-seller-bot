"""
Этикетки КИЗ «Честного знака» 58×40 мм для термопринтера: GS1 DataMatrix + артикул, размер, GTIN, серийный номер.

/kiz <коды> — коды в том же сообщении (по одному в строке);
/kiz подписью к файлу или ответом на файл (txt / csv / xlsx из «Честного знака») — коды из файла.
Бот только готовит PDF для печати (страница = этикетка): ничего не отправляет в WB и «Честный знак».

Скопированный код часто теряет разделители GS — без них сканер и «Честный знак» код не принимают.
normalize() восстанавливает их: 01 + GTIN(14) + 21 + серийный номер ␝ 91 + ключ(4) ␝ 92 + криптохвост
(или ␝ 93 + 4 символа — короткий хвост, носки/колготы).
"""
from __future__ import annotations

import csv
import io
import logging
import re
import time

import ppf.datamatrix.codec_ascii as _dm_ascii
from openpyxl import load_workbook
from PIL import Image, ImageDraw
from ppf.datamatrix import DataMatrix
from telegram import InputFile, Update
from telegram.ext import (Application, ApplicationHandlerStop, CommandHandler, ContextTypes, MessageHandler,
                          filters)

import funnel_daily
import photo_audit
from product_stickers import DOTS_PER_MM, _fit_font, _font, _shorten, find_item_by_barcode

log = logging.getLogger(__name__)

GS = "\x1d"
MAX_CODES = 500
WAIT_SECONDS = 600
_FNC1 = "\x01"   # маркер начала GS1: в ASCII-кодировке DataMatrix это кодовое слово 232
_CODE = re.compile(r"01\d{14}21\S+")


# ---------------------------------------------------------------- DataMatrix GS1
# ppf.datamatrix не умеет FNC1 — добавляем: маркер → кодовое слово 232, остальное кодирует сама библиотека.
_ascii_encode = _dm_ascii.encode_to_ascii


def _encode_gs1(msg):
    out = bytearray()
    for i, part in enumerate(msg.split(_FNC1)):
        if i:
            out.append(232)
        if part:
            out += _ascii_encode(part)[0]
    return bytes(out), len(msg)


_dm_ascii.encode_to_ascii = _encode_gs1   # кодек библиотеки берёт функцию из модуля при каждом поиске


def datamatrix(code: str) -> list[list[int]]:
    """Матрица GS1 DataMatrix (FNC1 в начале, GS между частями)."""
    return DataMatrix(_FNC1 + code, codecs=["ascii"]).matrix


# ---------------------------------------------------------------- коды
def normalize(raw: str) -> str:
    """Код с разделителями GS. Уже размеченный код (GS, «\\x1d», <GS>) — только чистим."""
    value = str(raw or "").strip().strip("'")
    for gs in ("\\x1d", "\\u001d", "\\u001D", "<GS>", "␝", "{GS}"):
        value = value.replace(gs, GS)
    value = value.lstrip(GS)
    if GS in value or not _CODE.match(value):
        return value
    # Серийный номер: 13 символов у обуви и лёгкой промышленности, у других товаров бывает короче/длиннее.
    for size in [13] + [n for n in range(6, 21) if n != 13]:
        head, tail = value[:18 + size], value[18 + size:]
        if tail.startswith("91") and tail[6:8] == "92" and len(tail) > 8:
            return head + GS + tail[:6] + GS + tail[6:]
        if tail.startswith("93") and len(tail) == 6:
            return head + GS + tail
    return value


def parts(code: str) -> tuple[str, str]:
    """(GTIN, серийный номер)."""
    gtin = code[2:16]
    serial = code[18:].split(GS)[0]
    return gtin, serial


def codes_from_text(text: str) -> list[str]:
    out = []
    for line in str(text or "").split("\n"):   # не splitlines(): он режет код по символу GS
        for cell in re.split(r"[\t;,]", line) if not line.lstrip().startswith("01") else [line]:
            cell = cell.strip().strip('"')
            if _CODE.match(cell.replace("\\x1d", "").replace("<GS>", "")):
                out.append(cell)
    return out


def codes_from_file(data: bytes, name: str) -> list[str]:
    name = name.lower()
    if name.endswith((".xlsx", ".xlsm")):
        wb = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
        return [str(v).strip() for ws in wb.worksheets for row in ws.iter_rows(values_only=True)
                for v in row if v is not None and _CODE.match(str(v).strip())]
    for enc in ("utf-8-sig", "cp1251"):
        try:
            text = data.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    else:
        raise ValueError("файл не прочитан — нужен txt, csv или xlsx")
    if name.endswith(".csv"):
        dialect = csv.Sniffer().sniff(text[:4096], delimiters=";,\t") if text.strip() else csv.excel
        return [cell.strip() for row in csv.reader(io.StringIO(text), dialect) for cell in row
                if _CODE.match(cell.strip())]
    return codes_from_text(text)


# ---------------------------------------------------------------- этикетка
def render_label(code: str, item: dict | None, width_mm: int = 58, height_mm: int = 40) -> Image.Image:
    w, h = width_mm * DOTS_PER_MM, height_mm * DOTS_PER_MM
    img = Image.new("L", (w, h), 255)
    draw = ImageDraw.Draw(img)
    pad = 2 * DOTS_PER_MM

    matrix = datamatrix(code)
    n = len(matrix)
    module = (h - 2 * pad) // n                     # целое число точек на модуль — чёткая печать
    side = module * n
    left, top = pad, (h - side) // 2
    for y, row in enumerate(matrix):
        for x, bit in enumerate(row):
            if bit:
                draw.rectangle([left + x * module, top + y * module,
                                left + (x + 1) * module - 1, top + (y + 1) * module - 1], fill=0)

    tx = left + side + 2 * DOTS_PER_MM
    max_w = w - tx - DOTS_PER_MM
    gtin, serial = parts(code)
    lines = [("Честный знак", 20, True)]
    if item:
        lines.append((item.get("subject") or item.get("article") or "", 22, True))
        if item.get("size"):
            lines.append((f"Размер: {item['size']}", 18, False))
        if item.get("subject") and item.get("article"):
            lines.append((f"Арт. {item['article']}", 16, False))
        if item.get("color"):
            lines.append((item["color"], 16, False))
    lines += [("(01) " + gtin, 15, False), ("(21) " + serial, 15, False)]
    y = top
    for text, size, bold in lines:
        if not text:
            continue
        font = _fit_font(draw, text, max_w, size, bold=bold, min_size=12)
        draw.text((tx, y), _shorten(draw, text, font, max_w), font=font, fill=0)
        y += font.size + 8
    return img


def labels_pdf(codes: list[str], items: dict[str, dict]) -> io.BytesIO:
    pages = [render_label(c, items.get(parts(c)[0])).convert("RGB") for c in codes]
    out = io.BytesIO()
    pages[0].save(out, format="PDF", save_all=True, append_images=pages[1:], resolution=DOTS_PER_MM * 25.4)
    out.seek(0)
    return out


async def _items(gtins: set[str]) -> dict[str, dict]:
    """GTIN → предмет («Сапоги»), артикул, размер, цвет из карточек WB (баркод EAN-13 = GTIN без ведущего нуля)."""
    try:
        cards = await photo_audit._wb.get_all_cards()
    except Exception:
        log.exception("Cards for KIZ labels failed")
        return {}
    out = {}
    for gtin in gtins:
        for code in (gtin.lstrip("0"), gtin):
            card = next((c for c in cards if find_item_by_barcode([c], code)), None)
            if card:
                out[gtin] = dict(find_item_by_barcode([card], code), subject=card.get("subjectName") or "")
                break
    return out


# ---------------------------------------------------------------- Telegram
async def _send(message, raw_codes: list[str]):
    codes = list(dict.fromkeys(normalize(c) for c in raw_codes if c.strip()))
    bad = [c for c in codes if not _CODE.match(c)]
    codes = [c for c in codes if _CODE.match(c)]
    if not codes:
        await message.reply_text("❌ Не нашёл кодов маркировки (начинаются с 01 + 14 цифр + 21…). "
                                 "Отправьте коды текстом или файлом txt/csv/xlsx.")
        return
    if len(codes) > MAX_CODES:
        await message.reply_text(f"⚠️ Кодов {len(codes)} — печатаю первые {MAX_CODES}, остальные отправьте отдельно.")
        codes = codes[:MAX_CODES]
    progress = await message.reply_text(f"⏳ Готовлю {len(codes)} этикеток КИЗ 58×40…")
    items = await _items({parts(c)[0] for c in codes})
    pdf = labels_pdf(codes, items)
    no_tail = sum(1 for c in codes if GS not in c)
    note = [f"✅ {len(codes)} этикеток КИЗ 58×40 (страница = этикетка)."]
    if no_tail:
        note.append(f"⚠️ У {no_tail} кодов нет криптохвоста (91/92 или 93) — «Честный знак» может их не принять. "
                    "Скопируйте коды полностью из файла «Честного знака».")
    if bad:
        note.append(f"Пропущено строк: {len(bad)}.")
    note.append("Печать: размер этикетки 58×40, масштаб 100% (без «подогнать по размеру»).")
    await progress.delete()
    await message.reply_document(InputFile(pdf, filename=f"KIZ_58x40_{len(codes)}.pdf"), caption="\n".join(note))


async def cmd_kiz(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not funnel_daily._is_admin(update):
        return
    message = update.message
    reply = message.reply_to_message
    if reply and reply.document:
        await _from_document(message, reply.document)
        return
    text = (message.text or "").split(None, 1)
    codes = codes_from_text(text[1]) if len(text) > 1 else []
    if codes:
        await _send(message, codes)
        return
    context.user_data["kiz_wait"] = time.time()
    await message.reply_text(
        "🏷 Этикетки КИЗ «Честного знака» 58×40 для термопринтера.\n\n"
        "Отправьте коды маркировки (каждый с новой строки) или файл txt / csv / xlsx из «Честного знака» — "
        "пришлю PDF, одна страница = одна этикетка.")


async def _from_document(message, doc):
    try:
        data = bytes(await (await doc.get_file()).download_as_bytearray())
        codes = codes_from_file(data, doc.file_name or "")
    except Exception as exc:
        await message.reply_text(f"❌ Файл не прочитан: {exc}")
        return
    await _send(message, codes)


def _waiting(context) -> bool:
    started = context.user_data.get("kiz_wait")
    return bool(started) and time.time() - started < WAIT_SECONDS


async def on_document(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Файл с подписью /kiz или сразу после /kiz; другие файлы идут дальше."""
    message = update.message
    if not (message.caption or "").strip().lower().startswith("/kiz") and not _waiting(context):
        return
    if not funnel_daily._is_admin(update):
        return
    context.user_data.pop("kiz_wait", None)
    await _from_document(message, message.document)
    raise ApplicationHandlerStop


async def on_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Коды текстом сразу после /kiz; другой текст идёт дальше."""
    if not _waiting(context) or not funnel_daily._is_admin(update):
        return
    codes = codes_from_text(update.message.text)
    if not codes:
        return
    context.user_data.pop("kiz_wait", None)
    await _send(update.message, codes)
    raise ApplicationHandlerStop


def register(app: Application) -> None:
    app.add_handler(CommandHandler("kiz", cmd_kiz))
    # Группа -2: раньше остальных обработчиков файлов и текста (как wb_positions.json в positions.py).
    app.add_handler(MessageHandler(filters.Document.ALL, on_document), group=-2)
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text), group=-2)
