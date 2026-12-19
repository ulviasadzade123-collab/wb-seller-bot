"""Память планёрки: решения сохраняются и проверяются на следующей планёрке.

«Завершить» на странице /meet → ИИ выписывает из разговора решения (кто, что, к какому сроку) →
они сохраняются и приходят в Telegram с кнопкой «✅ Сделано». Открытые решения попадают в факты
следующей планёрки — сотрудники спросят, сделано ли. /decisions — список открытых решений.
"""
from __future__ import annotations

import json
import logging
import os
import sqlite3
import time
from datetime import datetime
from zoneinfo import ZoneInfo

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import Application, CallbackQueryHandler, CommandHandler, ContextTypes

import funnel_daily
import storage

log = logging.getLogger(__name__)

EKB = ZoneInfo("Asia/Yekaterinburg")
MAX_NEW = 8

SCHEMA = {
    "type": "object",
    "properties": {"decisions": {"type": "array", "items": {
        "type": "object",
        "properties": {"role": {"type": "string"}, "text": {"type": "string"}, "due": {"type": "string"}},
        "required": ["role", "text", "due"], "additionalProperties": False}}},
    "required": ["decisions"], "additionalProperties": False,
}

PROMPT = """Ниже стенограмма планёрки интернет-магазина обуви на Wildberries (руководитель и ИИ-сотрудники).
Выпиши только принятые решения и поручения: что конкретно сделать (артикул, количество, сумма — если звучали),
кто отвечает (id сотрудника из списка: {roles}; если делает сам руководитель — "boss") и срок
(«сегодня», «до пятницы»… или пустая строка). Не выдумывай: просто обсуждения и советы, с которыми руководитель
не согласился, — не решения. Если решений нет — пустой список. Пиши по-русски, коротко, одно решение — одно
предложение. Уже открытые решения (не повторяй их): {open}

Стенограмма:
{transcript}"""


# ---------------------------------------------------------------- БД
def _db() -> sqlite3.Connection:
    conn = sqlite3.connect(os.path.join(storage.DATA_DIR, "decisions.db"))
    conn.execute("CREATE TABLE IF NOT EXISTS decisions (id INTEGER PRIMARY KEY AUTOINCREMENT, created REAL, "
                 "role TEXT, text TEXT, due TEXT, done REAL)")
    return conn


def add(items: list[dict], now: float | None = None) -> list[dict]:
    now = now or time.time()
    out = []
    with _db() as conn:
        for it in items:
            cur = conn.execute("INSERT INTO decisions (created, role, text, due, done) VALUES (?,?,?,?,NULL)",
                               (now, it["role"], it["text"], it.get("due") or ""))
            out.append(dict(it, id=cur.lastrowid, created=now))
    return out


def open_items() -> list[dict]:
    with _db() as conn:
        rows = conn.execute("SELECT id, created, role, text, due FROM decisions WHERE done IS NULL "
                            "ORDER BY id").fetchall()
    return [{"id": r[0], "created": r[1], "role": r[2], "text": r[3], "due": r[4]} for r in rows]


def mark_done(did: int) -> bool:
    with _db() as conn:
        return conn.execute("UPDATE decisions SET done=? WHERE id=? AND done IS NULL",
                            (time.time(), did)).rowcount > 0


def for_facts() -> list[dict]:
    """Открытые решения для фактов планёрки."""
    out = []
    for d in open_items()[-20:]:
        out.append({"id": d["id"], "кто": _who(d["role"]), "что": d["text"], "срок": d["due"],
                    "решено": datetime.fromtimestamp(d["created"], EKB).strftime("%d.%m")})
    return out


# ---------------------------------------------------------------- ИИ
def _who(role: str) -> str:
    import meeting
    if role == "boss":
        return "Руководитель"
    return (meeting.ROLES.get(role) or {}).get("name") or role


def transcript(history: list[dict]) -> str:
    import meeting
    lines = []
    for h in history or []:
        who, text = str(h.get("role") or ""), str(h.get("text") or "").strip()[:1500]
        if not text or who == "all":
            continue
        name = "Руководитель" if who == "user" else (meeting.ROLES.get(who) or {}).get("name")
        if name:
            lines.append(f"{name}: {text}")
    return "\n".join(lines[-80:])


def parse(raw: str) -> list[dict]:
    import meeting
    try:
        data = json.loads(raw)
    except ValueError:
        return []
    out = []
    for d in data.get("decisions") or []:
        text = str(d.get("text") or "").strip()
        role = str(d.get("role") or "").strip()
        if not text:
            continue
        out.append({"role": role if role in meeting.ROLES or role == "boss" else "boss",
                    "text": text[:300], "due": str(d.get("due") or "").strip()[:40]})
    return out[:MAX_NEW]


async def extract(history: list[dict]) -> list[dict]:
    import meeting
    import product_match
    text = transcript(history)
    if not any(h.get("role") == "user" for h in history or []) or not text:
        return []
    roles = ", ".join(f"{k} ({r['name']})" for k, r in meeting.ROLES.items())
    opened = "; ".join(d["text"] for d in open_items()[-20:]) or "нет"
    response = await product_match._create(
        [{"role": "user", "content": PROMPT.format(roles=roles, open=opened, transcript=text)}],
        {"effort": "low", "format": {"type": "json_schema", "schema": SCHEMA}}, 3000)
    if response.stop_reason == "refusal":
        return []
    return parse(next((b.text for b in response.content if b.type == "text"), ""))


# ---------------------------------------------------------------- Telegram
def _line(d: dict) -> str:
    due = f" — {d['due']}" if d.get("due") else ""
    return f"• {_who(d['role'])}: {d['text']}{due}"


def keyboard(items: list[dict]) -> InlineKeyboardMarkup | None:
    if not items:
        return None
    return InlineKeyboardMarkup([[InlineKeyboardButton(f"✅ {d['text'][:40]}", callback_data=f"dec:{d['id']}")]
                                 for d in items[:20]])


def list_text(items: list[dict], title: str) -> str:
    if not items:
        return "Открытых решений нет ✅"
    return title + "\n" + "\n".join(_line(d) for d in items) + "\n\nНажмите на решение, когда оно сделано."


async def finish(bot, history: list[dict]) -> list[dict]:
    """Выписать решения из разговора, сохранить и прислать в Telegram."""
    new = add(await extract(history))
    if new:
        await bot.send_message(funnel_daily._admin_id(), list_text(new, "📝 Решения планёрки:"),
                               reply_markup=keyboard(new))
    return new


async def cmd_decisions(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not funnel_daily._is_admin(update):
        return
    items = open_items()
    await update.message.reply_text(list_text(items, "📝 Открытые решения планёрок:"), reply_markup=keyboard(items))


async def on_button(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    if not funnel_daily._is_admin(update):
        await q.answer()
        return
    try:
        did = int(q.data.split(":", 1)[1])
    except ValueError:
        await q.answer()
        return
    await q.answer("Отмечено ✅" if mark_done(did) else "Уже отмечено")
    items = open_items()
    try:
        await q.edit_message_text(list_text(items, "📝 Открытые решения:"), reply_markup=keyboard(items))
    except Exception:
        pass


def register(app: Application) -> None:
    app.add_handler(CommandHandler("decisions", cmd_decisions))
    app.add_handler(CallbackQueryHandler(on_button, pattern=r"^dec:\d+$"))
