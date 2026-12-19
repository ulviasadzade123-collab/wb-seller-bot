"""
Защита от штрафов за габариты (/dims_guard, и каждый день в 10:20 ЕКБ, если появились новые такие штрафы).

1) Штрафы «Занижение фактических габаритов упаковки» из отчётов реализации (база /risks) — по товарам за 30 дней.
2) Товары, у которых объём в карточке заметно меньше, чем у похожих карточек того же предмета, — риск будущего штрафа.

Для каждого — образец: та же модель другого цвета (артикул до «-») или похожий товар того же предмета без штрафов
и с бо́льшим объёмом. Кнопка «📐 Как у …» показывает «было → стало» и сохраняет габариты после подтверждения
(тот же путь, что /dims_set). Измерьте коробку рулеткой — образец только подсказка.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import secrets
import statistics
from datetime import datetime, timedelta

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import Application, CallbackQueryHandler, CommandHandler, ContextTypes

import dims
import funnel_daily
import photo_audit
import risks

log = logging.getLogger(__name__)

HOUR, MINUTE = 10, 20
DAYS = 30
LOW_VS_SUBJECT = 0.6        # объём меньше 60% медианы предмета — риск
MIN_SUBJECT_CARDS = 3
_pending: dict[str, dict] = {}


def is_dims_reason(reason: str) -> bool:
    r = str(reason or "").lower()
    return "габарит" in r and ("заниж" in r or "фактическ" in r)


def penalized(days: int = DAYS, today=None) -> dict[str, dict]:
    """{nm: {article, amount, count, last, keys}} — штрафы за габариты за N дней."""
    today = today or datetime.now(risks.MSK).date()
    since = (today - timedelta(days=days - 1)).isoformat()
    with risks._db() as c:
        rows = c.execute("SELECT key, day, article, reason, amount, details FROM penalties WHERE day >= ?",
                         (since,)).fetchall()
    out: dict[str, dict] = {}
    for key, day, article, reason, amount, details in rows:
        if not is_dims_reason(reason):
            continue
        try:
            det = json.loads(details) if details else {}
        except ValueError:
            det = {}
        nm = str(det.get("nm") or "")
        art = det.get("article") or str(article).split(" р.")[0]
        it = out.setdefault(nm or art, {"nm": nm, "article": art, "amount": 0.0, "count": 0, "last": "", "keys": []})
        it["amount"] += amount
        it["count"] += 1
        it["last"] = max(it["last"], day)
        it["keys"].append(key)
    return out


def _family(card: dict) -> str:
    return str(card.get("vendorCode") or "").split("-")[0].strip().casefold()


def find_peer(card: dict, cards: list[dict], bad: set[str]) -> dict | None:
    """Образец: та же модель (артикул до «-») или тот же предмет; без штрафов; объём больше, чем у card."""
    own = dims.liters(card) or 0
    subj = card.get("subjectName")
    pool = [c for c in cards if c.get("nmID") != card.get("nmID") and str(c.get("nmID")) not in bad
            and (dims.liters(c) or 0) > own * 1.15 and (c.get("dimensions") or {}).get("isValid") is not False]
    family = [c for c in pool if _family(c) and _family(c) == _family(card)]
    if family:
        return max(family, key=lambda c: dims.liters(c))
    same = [c for c in pool if c.get("subjectName") == subj]
    if not same:
        return None
    med = statistics.median(dims.liters(c) for c in same)
    return min(same, key=lambda c: abs(dims.liters(c) - med))


def undersized(cards: list[dict]) -> list[tuple[dict, float]]:
    """Карточки с объёмом < LOW_VS_SUBJECT × медианы своего предмета: [(карточка, медиана)]."""
    vols: dict[str, list[float]] = {}
    for c in cards:
        v = dims.liters(c)
        if v:
            vols.setdefault(c.get("subjectName") or "", []).append(v)
    out = []
    for c in cards:
        v, subj = dims.liters(c), c.get("subjectName") or ""
        if v and len(vols.get(subj, [])) >= MIN_SUBJECT_CARDS:
            med = statistics.median(vols[subj])
            if v < LOW_VS_SUBJECT * med:
                out.append((c, med))
    return sorted(out, key=lambda x: dims.liters(x[0]) / x[1])


def _peer_dims(peer: dict) -> dict:
    d = peer.get("dimensions") or {}
    return {k: d[k] for k in ("length", "width", "height") if d.get(k)}


def build(cards: list[dict], pen: dict[str, dict]) -> tuple[str, list[tuple[str, str]]]:
    """→ (текст, [(подпись кнопки, token)])."""
    by_nm = {str(c.get("nmID")): c for c in cards}
    bad = {nm for nm in pen if nm}
    lines, buttons = [], []

    def suggest(card: dict) -> str:
        peer = find_peer(card, cards, bad)
        if not peer:
            return "   образца нет — измерьте коробку и /dims_set"
        token = secrets.token_hex(4)
        _pending[token] = {"nms": [card["nmID"]], "dims": _peer_dims(peer)}
        buttons.append((f"📐 {card.get('vendorCode')} как у {peer.get('vendorCode')}", token))
        return f"   образец: {peer.get('vendorCode')} — {dims._dims_text(peer.get('dimensions') or {})}"

    if pen:
        total = sum(p["amount"] for p in pen.values())
        lines.append(f"📐 Штрафы за заниженные габариты за {DAYS} дн.: {total:,.0f} ₽".replace(",", " "))
        for p in sorted(pen.values(), key=lambda p: -p["amount"]):
            card = by_nm.get(p["nm"])
            lines.append(f"• {card.get('vendorCode') if card else p['article']}: {p['amount']:,.0f} ₽ "
                         f"({p['count']} шт., последний {p['last']})".replace(",", " "))
            if card:
                lines.append(f"   в карточке: {dims._dims_text(card.get('dimensions') or {})}")
                lines.append(suggest(card))
    risky = [(c, med) for c, med in undersized(cards) if str(c.get("nmID")) not in bad]
    if risky:
        lines += ["", "⚠️ Риск штрафа — объём заметно меньше, чем у похожих товаров:"]
        for c, med in risky[:10]:
            lines.append(f"• {c.get('vendorCode')}: {dims.liters(c):.1f} л, обычно у «{c.get('subjectName')}» "
                         f"{med:.1f} л")
            lines.append(suggest(c))
    if not lines:
        return "✅ Штрафов за габариты нет, подозрительно маленьких коробок не нашёл.", []
    lines += ["", "Образец — подсказка: лучше измерить коробку рулеткой (Д×Ш×В в см, вес с упаковкой)."]
    return "\n".join(lines), buttons[:10]


async def report(bot, chat_id: int) -> None:
    cards = await photo_audit._wb.get_all_cards()
    text, buttons = build(cards, await asyncio.to_thread(penalized))
    markup = InlineKeyboardMarkup([[InlineKeyboardButton(label[:60], callback_data=f"dg:{t}")]
                                   for label, t in buttons]) if buttons else None
    await bot.send_message(chat_id, text[:4000], reply_markup=markup)


async def cmd_dims_guard(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not funnel_daily._is_admin(update):
        return
    await update.message.reply_text("⏳ Проверяю габариты и штрафы…")
    try:
        await report(context.bot, update.effective_chat.id)
    except Exception as exc:
        log.exception("Dims guard failed")
        await update.message.reply_text(f"❌ {str(exc)[:300]}")


async def on_button(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """«Как у …» → то же подтверждение, что у /dims_set (кнопки dimset:ok/no обрабатывает dims.py)."""
    query = update.callback_query
    await query.answer()
    if not funnel_daily._is_admin(update):
        return
    pending = _pending.get(query.data.split(":", 1)[1])
    if not pending:
        await query.message.reply_text("Устарело — пришлите /dims_guard заново")
        return
    cards = await photo_audit._wb.get_all_cards()
    found = [c for c in cards if c.get("nmID") in pending["nms"]]
    if not found:
        await query.message.reply_text("Карточка не найдена")
        return
    context.user_data["dims_set"] = dict(pending)
    await query.message.reply_text(dims.preview_text(found, pending["dims"], []), reply_markup=InlineKeyboardMarkup(
        [[InlineKeyboardButton("✅ Сохранить в WB", callback_data="dimset:ok"),
          InlineKeyboardButton("✖️ Отмена", callback_data="dimset:no")]]))


async def daily_loop(app: Application) -> None:
    while True:
        now = datetime.now(risks.TZ)
        target = now.replace(hour=HOUR, minute=MINUTE, second=0, microsecond=0)
        if target <= now:
            target += timedelta(days=1)
        await asyncio.sleep((target - now).total_seconds())
        try:
            pen = await asyncio.to_thread(penalized)
            keys = sorted(k for p in pen.values() for k in p["keys"])
            seen = set(json.loads(risks._get_state("dims_guard_seen") or "[]"))
            new = [k for k in keys if k not in seen]
            if new or datetime.now(risks.TZ).weekday() == 0:      # новые штрафы — сразу; риски — по понедельникам
                await report(app.bot, funnel_daily._admin_id())
            risks._set_state("dims_guard_seen", json.dumps(keys))
        except Exception:
            log.exception("Dims guard daily failed")
        await asyncio.sleep(60)


def start(app: Application) -> None:
    if os.getenv("DIMS_GUARD", "on").strip().lower() not in ("off", "0", "false", "no"):
        app.create_task(daily_loop(app))


def register(app: Application) -> None:
    app.add_handler(CommandHandler("dims_guard", cmd_dims_guard))
    app.add_handler(CallbackQueryHandler(on_button, pattern=r"^dg:"))
