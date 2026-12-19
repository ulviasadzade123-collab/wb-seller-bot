"""
Товарные стикеры 58×40 мм: штрихкод, My Shop, название, артикул продавца, цвет, размер.

Пользователь отправляет баркод, остальное (название, артикул, цвет, размер)
берётся из карточки товара WB. Стикеры собираются в многостраничный PDF —
одна страница = один стикер, как у FBS-стикеров.
"""
from __future__ import annotations

import io
from pathlib import Path

import barcode
from PIL import Image, ImageDraw, ImageFont

STORE_NAME = "My Shop"
DOTS_PER_MM = 8  # 203 dpi — стандарт термопринтеров этикеток
FONTS_DIR = Path(__file__).resolve().parent / "fonts"


def _font(size: int, bold: bool = False) -> ImageFont.FreeTypeFont:
    name = "DejaVuSans-Bold.ttf" if bold else "DejaVuSans.ttf"
    return ImageFont.truetype(str(FONTS_DIR / name), size)


def _fit_font(draw: ImageDraw.ImageDraw, text: str, max_width: int, size: int,
              bold: bool = False, min_size: int = 14) -> ImageFont.FreeTypeFont:
    """Уменьшает шрифт, пока текст не влезет по ширине."""
    while size > min_size:
        font = _font(size, bold)
        if draw.textlength(text, font=font) <= max_width:
            return font
        size -= 1
    return _font(min_size, bold)


def _shorten(draw, text: str, font, max_width: int) -> str:
    if draw.textlength(text, font=font) <= max_width:
        return text
    while text and draw.textlength(text + "…", font=font) > max_width:
        text = text[:-1]
    return text + "…"


def _wrap(draw, text: str, font, max_width: int, max_lines: int) -> list[str]:
    """Перенос по словам; последняя строка обрезается многоточием."""
    lines, current = [], ""
    for word in text.split():
        candidate = f"{current} {word}".strip()
        if draw.textlength(candidate, font=font) <= max_width or not current:
            current = candidate
        else:
            lines.append(current)
            current = word
    if current:
        lines.append(current)
    if len(lines) > max_lines:
        lines = lines[:max_lines]
        lines[-1] = _shorten(draw, lines[-1] + " …", font, max_width).replace(" …", "…")
    return [_shorten(draw, line, font, max_width) for line in lines]


def _draw_barcode(img: Image.Image, code: str, top: int, height: int) -> int:
    """Рисует Code 128 по центру; возвращает нижнюю границу."""
    modules = barcode.get("code128", code).build()[0]
    quiet = 10  # тихая зона по 10 модулей с каждой стороны
    module_px = max(1, (img.width - 2 * DOTS_PER_MM) // (len(modules) + 2 * quiet))
    left = (img.width - len(modules) * module_px) // 2
    draw = ImageDraw.Draw(img)
    for i, bit in enumerate(modules):
        if bit == "1":
            x = left + i * module_px
            draw.rectangle([x, top, x + module_px - 1, top + height - 1], fill=0)
    return top + height


def render_sticker(barcode_value: str, name: str, article: str, color: str, size: str,
                   width_mm: int = 58, height_mm: int = 40) -> Image.Image:
    w, h = width_mm * DOTS_PER_MM, height_mm * DOTS_PER_MM
    img = Image.new("L", (w, h), 255)
    draw = ImageDraw.Draw(img)
    pad = 2 * DOTS_PER_MM
    max_w = w - 2 * pad

    y = pad
    code = str(barcode_value or "").strip()
    if code:
        y = _draw_barcode(img, code, y, 9 * DOTS_PER_MM)
        digits_font = _fit_font(draw, code, max_w, 32, bold=True, min_size=22)
        draw.text((w // 2, y + 2), code, font=digits_font, fill=0, anchor="mt")
        y += 38
    else:
        draw.text((w // 2, y), "НЕТ БАРКОДА", font=_font(26, True), fill=0, anchor="mt")
        y += 9 * DOTS_PER_MM + 38

    store_font = _font(26, bold=True)
    draw.text((w // 2, y + 2), STORE_NAME, font=store_font, fill=0, anchor="mt")
    y += 34

    # Название — до двух строк, по центру.
    name_font = _font(19, bold=True)
    for line in _wrap(draw, str(name or "").strip() or "—", name_font, max_w, 2):
        draw.text((w // 2, y), line, font=name_font, fill=0, anchor="mt")
        y += 22
    y += 4

    rows = [("Артикул", article), ("Цвет", color), ("Размер", size)]
    row_h = (h - pad // 2 - y) // len(rows)
    for label, value in rows:
        text = f"{label}: {value or '—'}"
        font = _fit_font(draw, text, max_w, 20)
        draw.text((pad, y), _shorten(draw, text, font, max_w), font=font, fill=0)
        y += row_h
    return img


def stickers_pdf(items: list[dict], width_mm: int = 58, height_mm: int = 40) -> io.BytesIO:
    """items: [{barcode, name, article, color, size}] — порядок списка = порядок печати."""
    pages = [render_sticker(i.get("barcode", ""), i.get("name", ""), i.get("article", ""),
                            i.get("color", ""), i.get("size", ""), width_mm, height_mm).convert("RGB")
             for i in items]
    if not pages:
        raise RuntimeError("Нет данных для стикеров")
    result = io.BytesIO()
    pages[0].save(result, format="PDF", save_all=True, append_images=pages[1:],
                  resolution=DOTS_PER_MM * 25.4)
    result.seek(0)
    return result


# ------------------------------------------------------------------ данные из WB

def _card_color(card: dict) -> str:
    for ch in card.get("characteristics") or []:
        if str(ch.get("name") or "").strip().lower() in ("цвет", "основной цвет"):
            value = ch.get("value")
            if isinstance(value, list):
                return ", ".join(str(v) for v in value if v)
            return str(value or "")
    return ""


def _size_label(size: dict) -> str:
    tech = str(size.get("techSize") or "").strip()
    wb_size = str(size.get("wbSize") or "").strip()
    if tech in ("", "0"):
        return wb_size or "Без размера"
    return tech


def find_item_by_barcode(cards: list[dict], code: str) -> dict | None:
    """Ищет размер карточки с этим баркодом; возвращает данные для стикера."""
    code = str(code).strip()
    for card in cards:
        for size in card.get("sizes") or []:
            if code in [str(s).strip() for s in size.get("skus") or []]:
                return {
                    "barcode": code,
                    "name": str(card.get("title") or card.get("subjectName") or ""),
                    "article": str(card.get("vendorCode") or ""),
                    "color": _card_color(card),
                    "size": _size_label(size),
                }
    return None
