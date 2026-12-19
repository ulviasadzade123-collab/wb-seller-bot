"""Лист поставки в Excel: что и сколько отправить на WB, по размерам, с баркодами.

/supply_list — берёт тот же расчёт, что /stock (остатки WB + свой склад FBS, заказы за 28 дней),
оставляет только размеры, которые нужно пополнить, и присылает .xlsx:
артикул, размер, баркод, остатки, продажи в день, на сколько дней хватит, сколько отправить,
сколько можно взять со своего склада и сколько нужно дозаказать. Срочные строки — красные.
"""
from __future__ import annotations

import io
import logging
import math
from datetime import datetime

from telegram import InputFile, Update
from telegram.ext import Application, CommandHandler, ContextTypes

import funnel_daily
import stock_plan

log = logging.getLogger(__name__)

HEADERS = ["Артикул", "nmID", "Размер", "Баркод", "Остаток WB", "Свой склад (FBS)", "Продаж в день",
           "Хватит дней", "Отправить", "Взять со своего склада", "Дозаказать", "Срочно"]
_busy = False


def barcodes(cards: list[dict]) -> dict[tuple[str, str], str]:
    """(nmID, размер) → баркоды размера; первым — GTIN (не «2…»), если он есть."""
    out = {}
    for card in cards or []:
        for size in card.get("sizes") or []:
            skus = [str(x) for x in size.get("skus") or []]
            skus.sort(key=lambda s: s.startswith("2"))
            key = (str(card.get("nmID")), str(size.get("techSize") or "0"))
            if skus:
                out[key] = ", ".join(skus)
    return out


def rows(plan: list[dict], codes: dict[tuple[str, str], str]) -> list[dict]:
    out = []
    for r in plan:
        if r["need"] <= 0:
            continue
        take = min(r["need"], r["fbs"])
        out.append({"article": r["article"], "nm": r["nm"], "size": r["size"],
                    "barcode": codes.get((str(r["nm"]), str(r["size"])), ""),
                    "wb": r["wb"], "fbs": r["fbs"], "rate": round(r["rate"], 2),
                    "days": None if r["days"] == math.inf else round(r["days"]),
                    "need": r["need"], "take": take, "order": r["need"] - take,
                    "urgent": r["rate"] > 0 and r["days"] <= stock_plan.LEAD_DAYS})
    out.sort(key=lambda x: (not x["urgent"], x["article"], _size_key(x["size"])))
    return out


def _size_key(size: str):
    try:
        return (0, float(str(size).split("-")[0].replace(",", ".")), str(size))
    except ValueError:
        return (1, 0.0, str(size))


def build_xlsx(items: list[dict], now: datetime) -> bytes:
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill

    wb = Workbook()
    ws = wb.active
    ws.title = "Поставка"
    ws.append([f"Лист поставки на WB · {now:%d.%m.%Y} · поставка {stock_plan.LEAD_DAYS} дн. + запас "
               f"{stock_plan.COVER_DAYS} дн."])
    ws["A1"].font = Font(bold=True, size=13)
    ws.append(HEADERS)
    for cell in ws[2]:
        cell.font = Font(bold=True)
        cell.fill = PatternFill("solid", fgColor="DDEBF7")
        cell.alignment = Alignment(wrap_text=True, vertical="center")
    red = PatternFill("solid", fgColor="FDE2E1")
    for it in items:
        ws.append([it["article"], int(it["nm"]) if str(it["nm"]).isdigit() else it["nm"], it["size"],
                   it["barcode"], it["wb"], it["fbs"], it["rate"], it["days"] if it["days"] is not None else "∞",
                   it["need"], it["take"], it["order"], "да" if it["urgent"] else ""])
        if it["urgent"]:
            for cell in ws[ws.max_row]:
                cell.fill = red
        ws.cell(ws.max_row, 4).number_format = "@"
    if items:
        last = ws.max_row
        ws.append(["Итого", None, None, None, None, None, None, None,
                   f"=SUM(I3:I{last})", f"=SUM(J3:J{last})", f"=SUM(K3:K{last})", None])
        for cell in ws[ws.max_row]:
            cell.font = Font(bold=True)
    for col, width in zip("ABCDEFGHIJKL", (18, 12, 8, 34, 11, 13, 11, 11, 11, 14, 12, 8)):
        ws.column_dimensions[col].width = width
    ws.freeze_panes = "A3"
    ws.auto_filter.ref = f"A2:L{max(ws.max_row, 2)}"
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def summary(items: list[dict]) -> str:
    if not items:
        return "✅ Пополнять сейчас ничего не нужно — запаса хватает."
    urgent = [i for i in items if i["urgent"]]
    arts = {i["article"] for i in items}
    text = (f"📦 Лист поставки: {sum(i['need'] for i in items)} шт. по {len(arts)} товарам "
            f"({len(items)} размеров).\n"
            f"Со своего склада можно взять {sum(i['take'] for i in items)} шт., "
            f"дозаказать {sum(i['order'] for i in items)} шт.")
    if urgent:
        text += f"\n🚨 Срочно (закончится раньше, чем дойдёт поставка): {len(urgent)} размеров — в файле красным."
    return text


async def make(now: datetime) -> tuple[str, bytes]:
    plan = stock_plan.build_plan(*await stock_plan.load(now), now)
    try:
        cards = await stock_plan.photo_audit._wb.get_all_cards()
    except Exception:
        log.exception("Supply list: cards for barcodes failed")
        cards = []
    items = rows(plan, barcodes(cards))
    return summary(items), build_xlsx(items, now)


async def cmd_supply_list(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not funnel_daily._is_admin(update):
        return
    if _busy:
        await update.message.reply_text("⏳ Уже собираю лист поставки, дождитесь")
        return
    chat_id = update.effective_chat.id
    await update.message.reply_text("⏳ Собираю лист поставки (остатки, заказы, баркоды — до 2–3 минут)…")

    async def job():
        global _busy
        _busy = True
        try:
            now = datetime.now(stock_plan.MSK)
            text, data = await make(now)
            await context.bot.send_document(chat_id, InputFile(io.BytesIO(data), f"postavka_{now:%Y-%m-%d}.xlsx"),
                                            caption=text[:1000])
        except Exception as exc:
            log.exception("Supply list failed")
            await context.bot.send_message(chat_id, f"❌ Лист поставки: {str(exc)[:300]}")
        finally:
            _busy = False

    context.application.create_task(job())


def register(app: Application) -> None:
    app.add_handler(CommandHandler("supply_list", cmd_supply_list))
