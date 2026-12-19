"""
Габариты упаковки и логистика: где переплачиваем.

WB считает логистику по объёму упаковки из карточки (Д × Ш × В / 1000 = литры) и коэффициенту склада.
Завышенные габариты → дороже каждая доставка; заниженные → штраф WB после обмера. Поэтому сверяем, а не уменьшаем.

/dims [дней]  — по каждому товару за N дней (по умолчанию 30): литры из карточки, стоимость одной доставки
                к покупателю, выкуп (доля доставок, которые купили). Отмечает:
                📦 объём заметно больше, чем у товаров того же предмета — проверьте коробку рулеткой;
                ↩️ низкий выкуп — логистику на пару раздувают невыкупы, а не габариты;
                ⚠️ WB пометил габариты как неверные (isValid=false) или они не заполнены.

/dims_set <артикул>[,артикул…] <Д> <Ш> <В> [вес кг] — меняет габариты упаковки в карточке
                (см, вес с упаковкой). Сначала показывает «было → стало» и спрашивает подтверждение.
                Карточка уходит на повторную проверку WB: если товар маркируется в Честном знаке, а в карточке
                только баркоды WB (20…), её могут заблокировать — бот об этом предупреждает.
"""
from __future__ import annotations

import csv
import io
import logging
import statistics
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, InputFile, Update
from telegram.ext import Application, CallbackQueryHandler, CommandHandler, ContextTypes

import card_boost
import funnel_daily
import photo_audit
import profit
import usn
from finance import WBFinanceClient

log = logging.getLogger(__name__)

MSK = ZoneInfo("Europe/Moscow")
BIG_VS_SUBJECT = 1.4      # во сколько раз объём больше медианы предмета, чтобы отметить
LOW_BUYOUT = 0.6
SHOW = 25
_busy = False


def liters(card: dict) -> float | None:
    d = card.get("dimensions") or {}
    l, w, h = (usn._num(d.get(k)) for k in ("length", "width", "height"))
    return l * w * h / 1000 if l and w and h else None


def deliveries(rows: list[dict]) -> dict[str, dict]:
    """По nmId: доставок к покупателю, их стоимость, обратная логистика, продано − возвраты."""
    out: dict[str, dict] = {}
    for row in rows:
        nm = str(row.get("nmId") or "").strip()
        if not nm or nm == "0":
            continue
        it = out.setdefault(nm, {"to": 0.0, "to_cost": 0.0, "back_cost": 0.0, "sold": 0.0})
        op = str(row.get("sellerOperName") or "")
        if op == "Доставка":
            bonus = str(row.get("bonusTypeName") or "")
            if "От клиента" in bonus or "К продавцу" in bonus:
                it["back_cost"] += usn._num(row.get("deliveryService"))
            else:
                it["to"] += usn._num(row.get("deliveryAmount")) or 1
                it["to_cost"] += usn._num(row.get("deliveryService"))
        elif op == "Продажа":
            it["sold"] += usn._num(row.get("quantity"))
        elif op == "Возврат":
            it["sold"] -= usn._num(row.get("quantity"))
    return out


def analyse(cards: list[dict], rows: list[dict]) -> list[dict]:
    by_nm = deliveries(rows)
    vols: dict[str, list[float]] = {}
    for c in cards:
        v = liters(c)
        if v:
            vols.setdefault(c.get("subjectName") or "", []).append(v)
    median = {s: statistics.median(v) for s, v in vols.items()}
    out = []
    for c in cards:
        nm = str(c.get("nmID"))
        d = by_nm.get(nm)
        if not d or not d["to"]:
            continue
        v = liters(c)
        subj = c.get("subjectName") or ""
        dim = c.get("dimensions") or {}
        it = {"article": c.get("vendorCode") or nm, "nm": nm, "subject": subj, "liters": v,
              "dims": f"{dim.get('length')}×{dim.get('width')}×{dim.get('height')}" if v else "",
              "subject_median": median.get(subj), "deliveries": d["to"],
              "per_delivery": d["to_cost"] / d["to"], "back_cost": d["back_cost"],
              "buyout": max(d["sold"], 0) / d["to"],
              "per_sold": (d["to_cost"] + d["back_cost"]) / d["sold"] if d["sold"] > 0 else None,
              "flags": []}
        if not v or dim.get("isValid") is False:
            it["flags"].append("⚠️ габариты не заполнены или WB считает их неверными")
        elif median.get(subj) and len(vols.get(subj, [])) > 1 and v > BIG_VS_SUBJECT * median[subj]:
            it["flags"].append(f"📦 {v:.1f} л — в {v / median[subj]:.1f} раза больше, чем обычно у «{subj}»")
        if it["buyout"] < LOW_BUYOUT:
            it["flags"].append(f"↩️ выкуп {it['buyout']:.0%}")
        out.append(it)
    out.sort(key=lambda x: -x["per_delivery"])
    return out


def _rub(v: float | None) -> str:
    return "—" if v is None else profit._rub(v)


def report_text(items: list[dict], days: int) -> str:
    lines = [f"📐 Габариты и логистика за {days} дн.: стоимость одной доставки к покупателю, объём из карточки, выкуп",
             "Логистика WB считается по литрам упаковки. Габариты не занижайте — WB перемеряет и штрафует.", ""]
    flagged = [x for x in items if x["flags"]]
    if flagged:
        lines.append("🔎 Проверьте:")
        for x in flagged[:SHOW]:
            lines.append(f"• {x['article']} ({x['subject']}): доставка {_rub(x['per_delivery'])}, "
                         f"{x['liters']:.1f} л ({x['dims']} см)" if x["liters"] else
                         f"• {x['article']} ({x['subject']}): доставка {_rub(x['per_delivery'])}")
            lines += [f"   {f}" for f in x["flags"]]
        lines.append("")
    lines.append("💸 Самая дорогая доставка:")
    for x in items[:10]:
        vol = f"{x['liters']:.1f} л" if x["liters"] else "нет габаритов"
        lines.append(f"• {x['article']}: {_rub(x['per_delivery'])} за доставку · {vol} · выкуп {x['buyout']:.0%} · "
                     f"на проданную пару {_rub(x['per_sold'])}")
    lines += ["", "Что делать: 📦 — измерьте коробку и исправьте «Габариты упаковки» в карточке; "
                  "↩️ — причина в невыкупах: /returns (размер), фото и описание."]
    return "\n".join(lines)


def build_csv(items: list[dict]) -> bytes:
    out = io.StringIO()
    w = csv.writer(out, delimiter=";")
    w.writerow(["Артикул", "nmId", "Предмет", "Габариты, см", "Литры", "Медиана предмета, л", "Доставок",
                "Доставка, ₽", "Обратная логистика, ₽", "Выкуп", "Логистика на проданную, ₽", "Замечания"])
    for x in items:
        w.writerow([x["article"], x["nm"], x["subject"], x["dims"],
                    f"{x['liters']:.2f}".replace(".", ",") if x["liters"] else "",
                    f"{x['subject_median']:.2f}".replace(".", ",") if x["subject_median"] else "",
                    round(x["deliveries"]), round(x["per_delivery"]), round(x["back_cost"]),
                    f"{x['buyout']:.0%}", "" if x["per_sold"] is None else round(x["per_sold"]),
                    "; ".join(x["flags"])])
    return out.getvalue().encode("utf-8-sig")


async def cmd_dims(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not funnel_daily._is_admin(update):
        return
    if _busy:
        await update.message.reply_text("⏳ Уже считаю, дождитесь результата")
        return
    days = next((min(int(a), 90) for a in (context.args or []) if a.isdigit()), 30)
    chat_id = update.effective_chat.id
    await update.message.reply_text(f"⏳ Сверяю габариты карточек с логистикой за {days} дн. (отчёт WB — до 3 минут)…")

    async def job():
        global _busy
        _busy = True
        try:
            end = datetime.now(MSK).date()
            rows = await WBFinanceClient().get_sales_report(end - timedelta(days=days - 1), end)
            items = analyse(await photo_audit._wb.get_all_cards(), rows or [])
            if not items:
                await context.bot.send_message(chat_id, f"За {days} дн. доставок в отчёте WB нет")
                return
            for part in profit._chunks(report_text(items, days)):
                await context.bot.send_message(chat_id, part)
            await context.bot.send_document(chat_id, InputFile(io.BytesIO(build_csv(items)), f"dims_{end}.csv"),
                                            caption="Габариты и логистика по всем товарам (CSV)")
        except Exception as exc:
            log.exception("Dims report failed")
            await context.bot.send_message(chat_id, f"❌ Габариты: {str(exc)[:300]}")
        finally:
            _busy = False

    context.application.create_task(job())


# ---------------------------------------------------------------- изменение габаритов
SET_USAGE = ("Использование: /dims_set <артикул> <Д> <Ш> <В> [вес кг]\n"
             "Габариты упаковки в см, вес с упаковкой в кг. Несколько товаров — через запятую:\n"
             "/dims_set Вега-1,Вега-2 30 20 3 0.35")


def _number(text: str) -> float | None:
    if text.startswith(",") or text.endswith(","):     # «1001,» — часть списка артикулов
        return None
    try:
        return float(text.replace(",", "."))
    except ValueError:
        return None


def parse_set_args(args: list[str]) -> tuple[list[str], dict]:
    """→ (артикулы, {length, width, height[, weightBrutto]}); ValueError с понятным текстом."""
    trailing = 0
    while trailing < len(args) and _number(args[-1 - trailing]) is not None:
        trailing += 1
    take = min(4, trailing, len(args) - 1)        # перед числами должен остаться артикул (он бывает из цифр)
    nums = [_number(a) for a in args[len(args) - take:]] if take > 0 else []
    if take == 4 and nums[0] > 300:               # «1001, 2006 30 20 3»: 2006 — артикул, а не длина
        take, nums = 3, nums[1:]
    rest = args[:len(args) - take]
    keys = [k.strip() for k in " ".join(rest).split(",") if k.strip()]
    if not keys or len(nums) < 3:
        raise ValueError(SET_USAGE)
    length, width, height = nums[:3]
    for v in (length, width, height):
        if v < 1 or v > 300:
            raise ValueError("Длина, ширина и высота — в сантиметрах, от 1 до 300")
    dims = {"length": round(length), "width": round(width), "height": round(height)}
    if len(nums) == 4:
        if not 0 < nums[3] <= 50:
            raise ValueError("Вес указывается в кг (например 0.35), а не в граммах")
        dims["weightBrutto"] = round(nums[3], 3)
    return keys, dims


def match_cards(cards: list[dict], keys: list[str]) -> tuple[list[dict], list[str]]:
    found, missing = [], []
    for key in keys:
        k = key.casefold()
        hit = [c for c in cards if str(c.get("vendorCode") or "").casefold() == k or str(c.get("nmID")) == key]
        if hit:
            found += [c for c in hit if c not in found]
        else:
            missing.append(key)
    return found, missing


def _dims_text(d: dict) -> str:
    if not d or not all(d.get(k) for k in ("length", "width", "height")):
        return "не заполнены"
    text = f"{d['length']:g}×{d['width']:g}×{d['height']:g} см ({d['length'] * d['width'] * d['height'] / 1000:.1f} л)"
    if d.get("weightBrutto"):
        text += f", {d['weightBrutto']:g} кг"
    return text


def only_wb_barcodes(card: dict) -> bool:
    """Все баркоды сгенерированы WB (20…): для Честного знака нужен баркод = GTIN без ведущего 0."""
    skus = [str(sku) for s in card.get("sizes") or [] for sku in s.get("skus") or []]
    return bool(skus) and all(sku.startswith("20") for sku in skus)


def new_dims(card: dict, dims: dict) -> dict:
    old = card.get("dimensions") or {}
    out = {k: old[k] for k in ("length", "width", "height", "weightBrutto") if old.get(k) is not None}
    out.update(dims)
    return out


def preview_text(cards: list[dict], dims: dict, missing: list[str]) -> str:
    lines = ["📐 Новые габариты упаковки:"]
    for c in cards:
        lines.append(f"• {c.get('vendorCode') or c.get('nmID')} ({c.get('nmID')}): "
                     f"{_dims_text(c.get('dimensions') or {})} → {_dims_text(new_dims(c, dims))}")
    if missing:
        lines.append(f"❓ Не нашёл: {', '.join(missing)}")
    risky = [c for c in cards if only_wb_barcodes(c)]
    lines += ["", "ℹ️ После сохранения карточка уйдёт на проверку WB. Габариты не занижайте — WB перемеряет и штрафует."]
    if risky:
        lines += ["⚠️ Только баркоды WB (20…): " + ", ".join(str(c.get("vendorCode")) for c in risky)
                  + ". Если товар маркируется в Честном знаке (носки, обувь…), WB заблокирует карточку, "
                    "пока не добавлен баркод = GTIN без ведущего 0. Добавьте GTIN и габариты одним сохранением: "
                    "/barcode_add <артикул> <размер>=<GTIN> … габ <Д> <Ш> <В> [вес]"]
    return "\n".join(lines)


async def cmd_dims_set(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not funnel_daily._is_admin(update):
        return
    try:
        keys, dims = parse_set_args(context.args or [])
    except ValueError as exc:
        await update.message.reply_text(str(exc))
        return
    progress = await update.message.reply_text("⏳ Ищу карточки…")
    try:
        cards = await photo_audit._wb.get_all_cards()
    except Exception as exc:
        log.exception("Cards for dims_set failed")
        await progress.edit_text(f"❌ Карточки WB не загрузились: {str(exc)[:300]}")
        return
    found, missing = match_cards(cards, keys)
    if not found:
        await progress.edit_text(f"❓ Не нашёл карточки: {', '.join(missing)}. Укажите артикул продавца или nmID.")
        return
    context.user_data["dims_set"] = {"nms": [c["nmID"] for c in found], "dims": dims}
    await progress.edit_text(preview_text(found, dims, missing), reply_markup=InlineKeyboardMarkup(
        [[InlineKeyboardButton("✅ Сохранить в WB", callback_data="dimset:ok"),
          InlineKeyboardButton("✖️ Отмена", callback_data="dimset:no")]]))


async def on_set_button(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    if not funnel_daily._is_admin(update):
        return
    pending = context.user_data.pop("dims_set", None)
    await query.edit_message_reply_markup(None)
    if query.data != "dimset:ok" or not pending:
        await query.message.reply_text("Отменено." if pending else "Устарело — повторите /dims_set")
        return
    try:
        fresh = {c["nmID"]: c for c in await photo_audit._wb.get_all_cards()}   # свежая версия карточки
    except Exception as exc:
        await query.message.reply_text(f"❌ Карточки WB не загрузились: {str(exc)[:300]}")
        return
    done, failed = [], []
    for nm in pending["nms"]:
        card = fresh.get(nm)
        name = str((card or {}).get("vendorCode") or nm)
        if not card:
            failed.append(f"{name}: карточка не найдена")
            continue
        try:
            await card_boost.update_card(dict(card, dimensions=new_dims(card, pending["dims"])), [])
            done.append(name)
        except Exception as exc:
            log.exception("Dims update failed for %s", nm)
            failed.append(f"{name}: {str(exc)[:200]}")
    lines = []
    if done:
        lines.append(f"✅ Габариты отправлены в WB: {', '.join(done)}. Карточки на проверке — статус и ошибки "
                     "видны в кабинете через несколько минут.")
    if failed:
        lines += ["❌ Не сохранено:"] + [f"• {f}" for f in failed]
    await query.message.reply_text("\n".join(lines))


def register(app: Application) -> None:
    app.add_handler(CommandHandler("dims", cmd_dims))
    app.add_handler(CommandHandler("dims_set", cmd_dims_set))
    app.add_handler(CallbackQueryHandler(on_set_button, pattern=r"^dimset:"))
