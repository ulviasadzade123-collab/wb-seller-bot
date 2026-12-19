"""Тренд-алерты: какие поисковые запросы WB по вашим предметам резко растут.

Данные — файл «Поисковые запросы на WB» (Аналитика поиска → Скачать), который вы отправляете боту
(см. /queries). Бот сравнивает «сейчас» с «прошлым периодом» из файла:
  🔥 запрос вырос в TREND_RATIO раз и больше (по умолчанию 1.5) и набрал не меньше TREND_MIN (500) запросов;
  🆕 новый запрос (раньше не было) с большим числом запросов;
  📈 предмет целиком вырос на 30%+ — пора увеличить запас и рекламу.
По понедельникам в 11:40 (ЕКБ) бот присылает алерты по новому файлу, а если файл старше 14 дней —
напоминает загрузить свежий. /trends — алерты сейчас. Выключить: TRENDS=off.
"""
from __future__ import annotations

import asyncio
import logging
import os
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from telegram import Update
from telegram.ext import Application, CommandHandler, ContextTypes

import funnel_daily
import search_queries

log = logging.getLogger(__name__)

EKB = ZoneInfo("Asia/Yekaterinburg")
RATIO = float(os.getenv("TREND_RATIO", "1.5") or 1.5)
MIN_COUNT = int(os.getenv("TREND_MIN", "500") or 500)
SUBJECT_GROWTH = 1.3
STALE_DAYS = 14
SHOW = 10
HOUR, MINUTE = 11, 40


def _n(v: int) -> str:
    return f"{v:,}".replace(",", " ")


def alerts(rows: list[dict], ratio: float = RATIO, min_count: int = MIN_COUNT) -> dict:
    hot, new, subjects = [], [], {}
    for r in rows:
        count, prev = r["count"], r["prev"]
        s = subjects.setdefault(r["subject"] or "?", [0, 0])
        s[0] += count
        s[1] += prev
        if count < min_count:
            continue
        if prev and count >= prev * ratio:
            hot.append(r)
        elif not prev and count >= min_count * 2:
            new.append(r)
    hot.sort(key=lambda r: -(r["count"] - r["prev"]))
    new.sort(key=lambda r: -r["count"])
    growing = sorted(((name, c, p) for name, (c, p) in subjects.items() if p and c >= p * SUBJECT_GROWTH),
                     key=lambda x: -(x[1] / x[2]))
    return {"hot": hot, "new": new, "subjects": growing}


def text(found: dict, period: str = "") -> str:
    if not (found["hot"] or found["new"] or found["subjects"]):
        return ""
    lines = ["🔥 Тренды поиска WB по вашим предметам" + (f" ({period})" if period else "")]
    if found["subjects"]:
        lines += ["", "📈 Растут предметы — увеличьте запас и рекламу:"]
        lines += [f"• {name}: {_n(p)} → {_n(c)} (+{(c / p - 1) * 100:.0f}%)" for name, c, p in found["subjects"][:5]]
    if found["hot"]:
        lines += ["", f"🔥 Запросы выросли в {RATIO:g}+ раза — добавьте их в название/описание карточек:"]
        lines += [f"• «{r['text']}» ({r['subject']}): {_n(r['prev'])} → {_n(r['count'])} "
                  f"(×{r['count'] / r['prev']:.1f})" for r in found["hot"][:SHOW]]
    if found["new"]:
        lines += ["", "🆕 Новые запросы:"]
        lines += [f"• «{r['text']}» ({r['subject']}): {_n(r['count'])}" for r in found["new"][:SHOW]]
    lines += ["", "Есть ли вы по этим запросам: /queries · запас: /stock"]
    return "\n".join(lines)


def current() -> tuple[str, str]:
    """(текст алертов, дата загрузки файла)."""
    search_queries.init_db()
    rows = search_queries.wb_queries()
    return text(alerts(rows), search_queries._get_meta("wb_period")), search_queries._get_meta("wb_loaded")


def _stale(loaded: str, today: datetime) -> bool:
    try:
        day = datetime.strptime(loaded, "%d.%m.%Y").replace(tzinfo=today.tzinfo)
    except ValueError:
        return True
    return today - day > timedelta(days=STALE_DAYS)


REMIND = ("🔎 Файл «Поисковые запросы на WB» устарел{when}. Скачайте свежий в кабинете WB "
          "(Аналитика → Аналитика поиска → Скачать) и отправьте сюда — пришлю растущие запросы.")


async def check(bot, today: datetime | None = None) -> str | None:
    """Что отправить по расписанию: алерты по новому файлу или напоминание. Ничего — None."""
    today = today or datetime.now(EKB)
    body, loaded = await asyncio.to_thread(current)
    seen = search_queries._get_meta("trends_seen")
    if loaded and loaded != seen and not _stale(loaded, today):
        search_queries._set_meta("trends_seen", loaded)
        return body or None
    if _stale(loaded, today):
        reminded = search_queries._get_meta("trends_reminded")
        if not reminded or _stale(reminded, today):
            search_queries._set_meta("trends_reminded", today.strftime("%d.%m.%Y"))
            return REMIND.format(when=f" (загружен {loaded})" if loaded else " или ещё не загружен")
    return None


async def cmd_trends(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not funnel_daily._is_admin(update):
        return
    body, loaded = await asyncio.to_thread(current)
    if not loaded:
        await update.message.reply_text(REMIND.format(when=" или ещё не загружен"))
        return
    note = f"\n\nФайл загружен {loaded}." + (" Он устарел — пришлите свежий." if _stale(loaded, datetime.now(EKB))
                                              else "")
    await update.message.reply_text((body or "Резкого роста запросов нет ➖") + note)


async def weekly_loop(app: Application) -> None:
    while True:
        now = datetime.now(EKB)
        target = now.replace(hour=HOUR, minute=MINUTE, second=0, microsecond=0) \
            + timedelta(days=(7 - now.weekday()) % 7)
        if target <= now:
            target += timedelta(days=7)
        await asyncio.sleep((target - now).total_seconds())
        try:
            msg = await check(app.bot)
            if msg:
                await app.bot.send_message(funnel_daily._admin_id(), msg)
        except Exception:
            log.exception("Trend alerts failed")
        await asyncio.sleep(60)


def start(app: Application) -> None:
    if os.getenv("TRENDS", "on").strip().lower() not in ("off", "0", "false", "no"):
        app.create_task(weekly_loop(app))


def register(app: Application) -> None:
    app.add_handler(CommandHandler("trends", cmd_trends))
