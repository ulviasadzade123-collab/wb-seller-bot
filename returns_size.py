"""
Возвраты по размерам и «маломерит / большемерит» из отзывов.

/returns [дней]  — по умолчанию 90 дней:
  • доля возвратов по товару и по каждому размеру (statistics-api /supplier/sales, saleID на «R» — возврат);
  • голоса в отзывах о размере (поле WB matchingSize + слова «маломерит», «большемерит», «мал», «велик»);
  • вывод по товару: «маломерит — добавьте в карточку "берите на размер больше"» и размеры с частыми возвратами.
Обратная логистика стоит денег на каждом возврате — это прямая экономия.
"""
from __future__ import annotations

import logging
import re
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from telegram import Update
from telegram.ext import Application, CommandHandler, ContextTypes

import funnel_daily
import photo_audit
import profit
import wb_stats

log = logging.getLogger(__name__)

MSK = ZoneInfo("Europe/Moscow")
MIN_SALES = 8          # меньше продаж — долю возвратов не оцениваем
HIGH_RETURN = 0.15     # доля возвратов, начиная с которой размер «проблемный»
SHOW = 20
_busy = False

# «берите на размер больше» — значит маломерит, и наоборот
SMALL = re.compile(r"маломер|мало?вата?|тесн|жм[уё]т|не налез|на размер больше", re.I)
BIG = re.compile(r"большемер|великова?т|велик[аи]?\b|болта|спадает|на размер меньше", re.I)


def size_votes(feedback: dict) -> str:
    """'small' | 'big' | 'ok' | ''."""
    matching = str(feedback.get("matchingSize") or "").lower()
    if matching in ("smaller", "small"):
        return "small"
    if matching in ("bigger", "big"):
        return "big"
    text = " ".join(str(feedback.get(k) or "") for k in ("text", "pros", "cons"))
    small, big = bool(SMALL.search(text)), bool(BIG.search(text))
    if small != big:
        return "small" if small else "big"
    return "ok" if matching == "ok" else ""


def analyze(sales: list[dict], feedbacks: list[dict]) -> list[dict]:
    items: dict[str, dict] = {}

    def item(nm: str, article: str) -> dict:
        return items.setdefault(nm, {"nm": nm, "article": article, "sold": 0, "returned": 0, "sizes": {},
                                     "small": 0, "big": 0, "ok": 0})

    seen = set()
    for row in sales:
        sid = str(row.get("saleID") or "")
        if sid in seen:
            continue
        seen.add(sid)
        it = item(str(row.get("nmId") or ""), row.get("supplierArticle") or "")
        size = str(row.get("techSize") or "0")
        s = it["sizes"].setdefault(size, {"sold": 0, "returned": 0})
        if sid.startswith("R"):
            it["returned"] += 1
            s["returned"] += 1
        else:
            it["sold"] += 1
            s["sold"] += 1
    for fb in feedbacks:
        details = fb.get("productDetails") or {}
        nm = str(details.get("nmId") or fb.get("nmId") or "")
        if not nm:
            continue
        vote = size_votes(fb)
        if vote:
            item(nm, details.get("supplierArticle") or "")[vote] += 1
    out = []
    for it in items.values():
        it["rate"] = it["returned"] / it["sold"] if it["sold"] else 0
        it["bad_sizes"] = sorted(
            ((size, s["returned"] / s["sold"]) for size, s in it["sizes"].items()
             if s["sold"] >= MIN_SALES // 2 and s["returned"] / s["sold"] >= HIGH_RETURN),
            key=lambda x: -x[1])
        votes = it["small"] + it["big"] + it["ok"]
        it["verdict"] = ""
        if votes >= 3:
            if it["small"] / votes >= 0.3 and it["small"] > it["big"]:
                it["verdict"] = "маломерит — в карточку и размерную сетку: «берите на размер больше»"
            elif it["big"] / votes >= 0.3 and it["big"] > it["small"]:
                it["verdict"] = "большемерит — в карточку: «берите на размер меньше»"
        out.append(it)
    return out


def report_text(items: list[dict], days: int) -> str:
    sold = sum(i["sold"] for i in items)
    returned = sum(i["returned"] for i in items)
    lines = [f"↩️ Возвраты и размеры за {days} дн.", "",
             f"Продаж: {sold}, возвратов: {returned}" + (f" ({returned / sold:.0%})" if sold else "")]
    problem = sorted((i for i in items if (i["sold"] >= MIN_SALES and i["rate"] >= HIGH_RETURN) or i["verdict"]),
                     key=lambda i: -(i["returned"]))
    if problem:
        lines += ["", "🔴 Что исправить:"]
        for i in problem[:SHOW]:
            line = f"• {i['article'] or i['nm']}: возвраты {i['rate']:.0%} ({i['returned']} из {i['sold']})"
            if i["bad_sizes"]:
                line += "; размеры " + ", ".join(f"{s} — {r:.0%}" for s, r in i["bad_sizes"][:4])
            if i["small"] or i["big"]:
                line += f"; отзывы: мал {i['small']}, велик {i['big']}, ок {i['ok']}"
            lines.append(line)
            if i["verdict"]:
                lines.append(f"   → {i['verdict']}")
    else:
        lines += ["", "✅ Товаров с частыми возвратами нет"]
    lines += ["", f"Проблемный размер — возвратов от {HIGH_RETURN:.0%}. Каждый возврат — это обратная логистика "
              "и место в выдаче."]
    return "\n".join(lines)


async def cmd_returns(update: Update, context: ContextTypes.DEFAULT_TYPE):
    global _busy
    if not funnel_daily._is_admin(update):
        return
    if _busy:
        await update.message.reply_text("⏳ Уже считаю возвраты, дождитесь результата")
        return
    days = next((min(int(a), 180) for a in (context.args or []) if a.isdigit()), 90)
    chat_id = update.effective_chat.id
    await update.message.reply_text(f"⏳ Считаю возвраты по размерам и отзывы за {days} дн.…")

    async def job():
        global _busy
        _busy = True
        try:
            now = datetime.now(MSK)
            sales = await wb_stats.get("sales", now - timedelta(days=days), flag=0)
            try:
                feedbacks = await photo_audit._wb.get_reviews_between(
                    int((now - timedelta(days=days)).timestamp()), int(now.timestamp()))
            except Exception:
                log.exception("Feedbacks for returns failed")
                feedbacks = []
            for part in profit._chunks(report_text(analyze(sales, feedbacks), days)):
                await context.bot.send_message(chat_id, part)
        except Exception as exc:
            log.exception("Returns report failed")
            await context.bot.send_message(chat_id, f"❌ Возвраты: {str(exc)[:300]}")
        finally:
            _busy = False

    context.application.create_task(job())


def register(app: Application) -> None:
    app.add_handler(CommandHandler("returns", cmd_returns))
