"""
Баркоды карточек и GTIN из Честного знака.

Маркируемые товары (обувь, носки…) WB блокирует, если в карточке нет баркода = GTIN из Честного знака
(«Код GTIN не заполнен или не найден»). GTIN — 14 цифр с ведущим 0, баркод в WB — те же цифры без этого 0.
Любое изменение карточки отправляет её на проверку, поэтому GTIN и габариты лучше менять одним сохранением.

/barcodes <артикул>  — размеры и баркоды карточки; ⚠️ у размеров, где только баркоды WB (20…).
/barcode_add <артикул> <размер>=<GTIN> [<размер>=<GTIN> …] [габ <Д> <Ш> <В> [вес кг]]
                     — добавляет баркод = GTIN к размерам (старые баркоды остаются: на складе товар с ними),
                       по желанию в том же сохранении меняет габариты. Сначала «было → стало» и подтверждение.
"""
from __future__ import annotations

import logging

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import Application, CallbackQueryHandler, CommandHandler, ContextTypes

import card_boost
import dims
import funnel_daily
import photo_audit

log = logging.getLogger(__name__)

USAGE = ("Использование:\n"
         "/barcode_add <артикул> <размер>=<GTIN> [<размер>=<GTIN> …] [габ <Д> <Ш> <В> [вес кг]]\n"
         "Пример: /barcode_add Вега-2 23=04601234567890 25=04601234567891\n"
         "С габаритами: /barcode_add 4321 41=0460… 42=0460… габ 33 22 12 0.9\n"
         "Размеры и баркоды карточки: /barcodes <артикул>")
DIMS_WORDS = {"габ", "габариты", "dims"}


def gs1_ok(code: str) -> bool:
    """Контрольная цифра GTIN/EAN (GS1, mod 10)."""
    digits = [int(c) for c in code]
    total = sum(d * (3 if i % 2 == 0 else 1) for i, d in enumerate(reversed(digits[:-1])))
    return (10 - total % 10) % 10 == digits[-1]


def gtin_to_barcode(text: str) -> str:
    """GTIN из Честного знака → баркод для WB (13 цифр). ValueError с понятным текстом."""
    code = "".join(ch for ch in text if ch.isdigit())
    if text.strip().startswith("01") and len(code) == 16:      # «01» + GTIN из кода маркировки
        code = code[2:]
    if len(code) == 14:
        if code[0] != "0":
            raise ValueError(f"{text}: GTIN из 14 цифр должен начинаться с 0")
        code = code[1:]
    if len(code) != 13:
        raise ValueError(f"{text}: GTIN — 14 цифр (с 0 впереди) или 13 цифр без него")
    if code.startswith("2"):
        raise ValueError(f"{text}: это внутренний баркод (2…), а не GTIN из Честного знака")
    if not gs1_ok(code):
        raise ValueError(f"{text}: не сходится контрольная цифра — проверьте GTIN")
    return code


def parse_args(args: list[str]) -> tuple[str, list[tuple[str, str]], dict | None]:
    """→ (артикул, [(размер, баркод)], габариты или None)."""
    args = list(args)
    dims_part = None
    lowered = [a.lower() for a in args]
    for word in DIMS_WORDS:
        if word in lowered:
            i = lowered.index(word)
            dims_part, args = args[i + 1:], args[:i]
            break
    pairs, article = [], []
    for a in args:
        if "=" in a:
            size, gtin = a.split("=", 1)
            if not size.strip() or not gtin.strip():
                raise ValueError(USAGE)
            pairs.append((size.strip(), gtin_to_barcode(gtin)))
        elif pairs:
            raise ValueError(f"«{a}»: после артикула пишите размер=GTIN\n\n{USAGE}")
        else:
            article.append(a)
    if not article or not pairs:
        raise ValueError(USAGE)
    codes = [code for _, code in pairs]
    if len(set(codes)) != len(codes):
        raise ValueError("Один GTIN указан для двух размеров — у каждого размера свой GTIN")
    new_dims = None
    if dims_part is not None:
        _, new_dims = dims.parse_set_args(["x"] + dims_part)
    return " ".join(article), pairs, new_dims


def _size_names(size: dict) -> list[str]:
    return [str(size.get(k)).casefold() for k in ("techSize", "wbSize") if size.get(k) not in (None, "")]


def _label(size: dict) -> str:
    tech, wb = size.get("techSize") or "", size.get("wbSize") or ""
    return f"{tech} ({wb})" if wb and wb != tech else str(tech or wb or "0")


def plan_changes(card: dict, pairs: list[tuple[str, str]], all_cards: list[dict]) -> tuple[dict, list[str]]:
    """→ ({chrtID: [новые баркоды]}, ошибки). Баркод уже в карточке — пропуск; в другой карточке — ошибка."""
    taken = {str(sku): c for c in all_cards if c.get("nmID") != card.get("nmID")
             for s in c.get("sizes") or [] for sku in s.get("skus") or []}
    add: dict = {}
    errors = []
    sizes = card.get("sizes") or []
    for name, code in pairs:
        hit = [s for s in sizes if name.casefold() in _size_names(s)]
        if not hit:
            errors.append(f"размера «{name}» нет (есть: {', '.join(_label(s) for s in sizes)})")
            continue
        if len(hit) > 1:
            errors.append(f"размер «{name}» неоднозначен — укажите размер продавца")
            continue
        size = hit[0]
        if code in [str(x) for x in size.get("skus") or []]:
            continue
        if code in taken:
            errors.append(f"{code} уже в другой карточке: {taken[code].get('vendorCode') or taken[code].get('nmID')}")
            continue
        add.setdefault(size.get("chrtID"), []).append(code)
    return add, errors


def apply_changes(card: dict, add: dict, new_dims: dict | None) -> dict:
    out = dict(card)
    out["sizes"] = [dict(s, skus=list(s.get("skus") or []) + add.get(s.get("chrtID"), []))
                    for s in card.get("sizes") or []]
    if new_dims:
        out["dimensions"] = dims.new_dims(card, new_dims)
    return out


def _has_gtin(size: dict) -> bool:
    return any(not str(sku).startswith("2") for sku in size.get("skus") or [])


def sizes_text(card: dict) -> str:
    lines = [f"🏷 {card.get('vendorCode')} ({card.get('nmID')}) — размеры и баркоды:"]
    missing = 0
    for s in card.get("sizes") or []:
        skus = ", ".join(str(x) for x in s.get("skus") or []) or "нет"
        mark = "" if _has_gtin(s) else "  ⚠️ только баркоды WB"
        missing += not _has_gtin(s)
        lines.append(f"• {_label(s)}: {skus}{mark}")
    if missing:
        lines += ["", "⚠️ — для маркируемого товара WB нужен баркод = GTIN из Честного знака (без ведущего 0).",
                  f"Добавить: /barcode_add {card.get('vendorCode')} <размер>=<GTIN> …"]
    return "\n".join(lines)


def preview_text(card: dict, add: dict, new_dims: dict | None, errors: list[str]) -> str:
    lines = [f"🏷 {card.get('vendorCode')} ({card.get('nmID')}) — одним сохранением:"]
    for s in card.get("sizes") or []:
        new = add.get(s.get("chrtID"))
        if new:
            old = ", ".join(str(x) for x in s.get("skus") or []) or "нет"
            lines.append(f"• {_label(s)}: {old} + {', '.join(new)}")
    if new_dims:
        lines.append(f"📐 Габариты: {dims._dims_text(card.get('dimensions') or {})} → "
                     f"{dims._dims_text(dims.new_dims(card, new_dims))}")
    if errors:
        lines += ["", "❌ Не добавлю:"] + [f"• {e}" for e in errors]
    after = apply_changes(card, add, None)
    left = [_label(s) for s in after["sizes"] if not _has_gtin(s)]
    lines += ["", "Старые баркоды остаются — товар на складах WB с ними. Карточка уйдёт на проверку WB."]
    if left:
        lines.append(f"⚠️ Без GTIN останутся размеры: {', '.join(left)} — если товар маркируемый, "
                     "WB может заблокировать карточку. Лучше добавить GTIN всем размерам сразу.")
    return "\n".join(lines)


async def _find(key: str) -> tuple[dict | None, list[dict]]:
    cards = await photo_audit._wb.get_all_cards()
    found, _ = dims.match_cards(cards, [key])
    return (found[0] if len(found) == 1 else None), cards


async def cmd_barcodes(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not funnel_daily._is_admin(update):
        return
    if not context.args:
        await update.message.reply_text("Использование: /barcodes <артикул>")
        return
    try:
        card, _ = await _find(" ".join(context.args))
    except Exception as exc:
        await update.message.reply_text(f"❌ Карточки WB не загрузились: {str(exc)[:300]}")
        return
    await update.message.reply_text(sizes_text(card) if card else "❓ Карточка не найдена — артикул продавца или nmID")


async def cmd_barcode_add(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not funnel_daily._is_admin(update):
        return
    try:
        key, pairs, new_dims = parse_args(context.args or [])
    except ValueError as exc:
        await update.message.reply_text(str(exc))
        return
    progress = await update.message.reply_text("⏳ Ищу карточку…")
    try:
        card, cards = await _find(key)
    except Exception as exc:
        log.exception("Cards for barcode_add failed")
        await progress.edit_text(f"❌ Карточки WB не загрузились: {str(exc)[:300]}")
        return
    if not card:
        await progress.edit_text(f"❓ Карточка «{key}» не найдена — артикул продавца или nmID")
        return
    add, errors = plan_changes(card, pairs, cards)
    if not add and not new_dims:
        await progress.edit_text("Нечего менять: " + ("; ".join(errors) if errors else "эти баркоды уже в карточке"))
        return
    context.user_data["barcode_add"] = {"nm": card["nmID"], "pairs": pairs, "dims": new_dims}
    await progress.edit_text(preview_text(card, add, new_dims, errors), reply_markup=InlineKeyboardMarkup(
        [[InlineKeyboardButton("✅ Сохранить в WB", callback_data="bcadd:ok"),
          InlineKeyboardButton("✖️ Отмена", callback_data="bcadd:no")]]))


async def on_button(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    if not funnel_daily._is_admin(update):
        return
    pending = context.user_data.pop("barcode_add", None)
    await query.edit_message_reply_markup(None)
    if query.data != "bcadd:ok" or not pending:
        await query.message.reply_text("Отменено." if pending else "Устарело — повторите /barcode_add")
        return
    try:
        cards = await photo_audit._wb.get_all_cards()      # свежая версия карточки
        card = next((c for c in cards if c.get("nmID") == pending["nm"]), None)
        if not card:
            raise RuntimeError("карточка не найдена")
        add, _ = plan_changes(card, pending["pairs"], cards)
        await card_boost.update_card(apply_changes(card, add, pending["dims"]), [])
    except Exception as exc:
        log.exception("Barcode add failed")
        await query.message.reply_text(f"❌ WB не принял изменения: {str(exc)[:300]}")
        return
    await query.message.reply_text(
        f"✅ Отправлено в WB: {card.get('vendorCode')}. Карточка на проверке — через несколько минут проверьте "
        f"статус в кабинете и баркоды: /barcodes {card.get('vendorCode')}")


def register(app: Application) -> None:
    app.add_handler(CommandHandler("barcodes", cmd_barcodes))
    app.add_handler(CommandHandler("barcode_add", cmd_barcode_add))
    app.add_handler(CallbackQueryHandler(on_button, pattern=r"^bcadd:"))
