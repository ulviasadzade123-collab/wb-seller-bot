"""
Поисковые запросы: WB (вся площадка) против ваших товаров.

1) Файл «Поисковые запросы на WB» (xlsx или zip из кабинета: Аналитика поиска → Скачать) отправьте боту —
   он сохранит запросы по предметам ваших карточек (сапоги, сабо, галоши…) и сразу покажет тренды.
2) /queries [дней] — бот сам берёт из WB API запросы по вашим товарам (нужна подписка «Джем» и
   WB_SEO_API_TOKEN) и сравнивает с запросами площадки:
     🔴 популярные на WB запросы, по которым ваших товаров нет;
     🟡 запросы, где вы ниже 30-й позиции;
     💸 запросы с переходами, но без корзин;
     🟢 запросы, которые приносят заказы.
   Полная таблица — в CSV.
/queries_test — диагностика ответа WB API.
"""
from __future__ import annotations

import asyncio
import csv
import io
import json
import logging
import os
import sqlite3
import statistics
import zipfile
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import httpx
from telegram import InputFile, Update
from telegram.ext import Application, CommandHandler, ContextTypes, MessageHandler, filters

import funnel_daily
import photo_audit
from storage import DATA_DIR

log = logging.getLogger(__name__)

URL = "https://seller-analytics-api.wildberries.ru/api/v2/search-report/product/search-texts"
DB_PATH = os.path.join(DATA_DIR, "search_queries.db")
MSK = ZoneInfo("Europe/Moscow")
NM_BATCH = 50            # товаров в одном запросе WB
TEXTS_PER_NM = 30        # запросов на товар (максимум WB)
REQUEST_GAP = 21         # лимит WB ~3 запроса/мин
WEAK_POS = 30
MIN_OPENS = 30
SHOW = 15
MAX_MSG = 3900
_busy = False


# ---------------------------------------------------------------- база
def init_db() -> None:
    with sqlite3.connect(DB_PATH) as c:
        c.execute("""CREATE TABLE IF NOT EXISTS wb_queries(
            text TEXT PRIMARY KEY, count INTEGER, prev INTEGER, subject TEXT)""")
        c.execute("CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT)")


def _set_meta(key: str, value: str) -> None:
    with sqlite3.connect(DB_PATH) as c:
        c.execute("INSERT OR REPLACE INTO meta VALUES(?,?)", (key, value))


def _get_meta(key: str) -> str:
    with sqlite3.connect(DB_PATH) as c:
        row = c.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return row[0] if row else ""


def wb_queries() -> list[dict]:
    with sqlite3.connect(DB_PATH) as c:
        return [{"text": t, "count": n or 0, "prev": p or 0, "subject": s or ""}
                for t, n, p, s in c.execute("SELECT text,count,prev,subject FROM wb_queries ORDER BY count DESC")]


# ---------------------------------------------------------------- файл «Поисковые запросы на WB»
def _xlsx_bytes(data: bytes, name: str) -> bytes:
    if name.lower().endswith(".zip"):
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            inner = next((n for n in z.namelist() if n.lower().endswith(".xlsx")), None)
            if not inner:
                raise RuntimeError("в архиве нет .xlsx")
            return z.read(inner)
    return data


def parse_wb_file(data: bytes, subjects: set[str]) -> tuple[list[dict], str]:
    """Строки листа «Детальная информация» по нужным предметам и период отчёта."""
    import openpyxl
    wb = openpyxl.load_workbook(io.BytesIO(data), read_only=True)
    period = ""
    if "Общая информация" in wb.sheetnames:
        info = wb["Общая информация"]
        info.reset_dimensions()
        for row in info.iter_rows(values_only=True):
            if row and row[0] == "Выбранный период":
                period = str(row[1] or "").strip()
    if "Детальная информация" not in wb.sheetnames:
        raise RuntimeError("это не файл «Поисковые запросы на WB» (нет листа «Детальная информация»)")
    ws = wb["Детальная информация"]
    ws.reset_dimensions()
    wanted = {s.lower() for s in subjects}
    rows = []
    for r in ws.iter_rows(min_row=3, values_only=True):
        text, count, prev, _, _, subject = (list(r) + [None] * 6)[:6]
        if not text or not isinstance(count, (int, float)):
            continue
        if wanted and str(subject or "").lower() not in wanted:
            continue
        rows.append({"text": str(text).strip().lower(), "count": int(count),
                     "prev": int(prev) if isinstance(prev, (int, float)) else 0, "subject": str(subject or "")})
    wb.close()
    return rows, period


def save_wb_queries(rows: list[dict], period: str) -> None:
    with sqlite3.connect(DB_PATH) as c:
        c.execute("DELETE FROM wb_queries")
        c.executemany("INSERT OR REPLACE INTO wb_queries VALUES(?,?,?,?)",
                      [(r["text"], r["count"], r["prev"], r["subject"]) for r in rows])
    _set_meta("wb_period", period)
    _set_meta("wb_loaded", datetime.now(MSK).strftime("%d.%m.%Y"))


def _change(n: int, prev: int) -> str:
    return f"{(n / prev - 1) * 100:+.0f}%" if prev else "новый"


def trends_text(rows: list[dict], period: str) -> str:
    by_subject: dict[str, list[dict]] = {}
    for r in rows:
        by_subject.setdefault(r["subject"], []).append(r)
    lines = [f"🔎 Запросы WB по вашим предметам: {len(rows):,}".replace(",", " "),
             f"Период: {period}" if period else "", ""]
    for subject, items in sorted(by_subject.items(), key=lambda kv: -sum(r["count"] for r in kv[1])):
        total, prev = sum(r["count"] for r in items), sum(r["prev"] for r in items)
        arrow = "📈" if prev and total > prev * 1.1 else "📉" if prev and total < prev * 0.9 else "➖"
        lines.append(f"{arrow} {subject}: {total:,} запросов ({_change(total, prev)})".replace(",", " "))
        for r in items[:3]:
            lines.append(f"   • {r['text']} — {r['count']:,} ({_change(r['count'], r['prev'])})".replace(",", " "))
    lines += ["", "Сравнение с вашими товарами: /queries"]
    return "\n".join(x for x in lines if x is not None)


# ---------------------------------------------------------------- WB API: запросы по вашим товарам
def _cur(value):
    """Поле WB бывает числом или {"current": …, "dynamics": …}."""
    if isinstance(value, dict):
        return value.get("current")
    return value


def _f(value) -> float:
    try:
        return float(_cur(value) or 0)
    except (TypeError, ValueError):
        return 0.0


async def _post(payload: dict) -> dict:
    token = os.getenv("WB_SEO_API_TOKEN", "").strip()
    if not token:
        raise RuntimeError("WB_SEO_API_TOKEN не задан в Railway")
    headers = {"Authorization": token, "Content-Type": "application/json"}
    for attempt in range(4):
        async with httpx.AsyncClient(timeout=60) as client:
            r = await client.post(URL, json=payload, headers=headers)
        if r.status_code != 429:
            break
        await asyncio.sleep(REQUEST_GAP * (attempt + 1))
    if r.status_code in (402, 403):
        raise RuntimeError(f"WB не даёт поисковые запросы через API (HTTP {r.status_code}) — нужна подписка "
                           "«Джем» и доступ «Аналитика» у токена WB_SEO_API_TOKEN")
    if r.status_code != 200:
        raise RuntimeError(f"WB HTTP {r.status_code}: {r.text[:300]}")
    return r.json()


def _payload(nm_ids: list[int], start, end) -> dict:
    days = (end - start).days + 1
    past_end = start - timedelta(days=1)
    return {"currentPeriod": {"start": start.isoformat(), "end": end.isoformat()},
            "pastPeriod": {"start": (past_end - timedelta(days=days - 1)).isoformat(), "end": past_end.isoformat()},
            "nmIds": nm_ids, "topOrderBy": "openCard", "includeSubstitutedSKUs": True,
            "includeSearchTexts": True, "orderBy": {"field": "openCard", "mode": "desc"},
            "limit": TEXTS_PER_NM}


async def fetch_my(nm_ids: list[int], start, end) -> list[dict]:
    rows = []
    for i in range(0, len(nm_ids), NM_BATCH):
        if i:
            await asyncio.sleep(REQUEST_GAP)
        js = await _post(_payload(nm_ids[i:i + NM_BATCH], start, end))
        for item in ((js.get("data") or {}).get("items") or []):
            text = str(item.get("text") or "").strip().lower()
            if not text:
                continue
            rows.append({
                "text": text, "nm": str(item.get("nmId") or ""), "article": str(item.get("vendorCode") or ""),
                "frequency": _f(item.get("frequency")), "position": _f(item.get("avgPosition"))
                or _f(item.get("medianPosition")),
                "opens": _f(item.get("openCard")), "carts": _f(item.get("addToCart")),
                "orders": _f(item.get("orders")),
            })
    return rows


# ---------------------------------------------------------------- сравнение
def compare(wb_rows: list[dict], my_rows: list[dict]) -> dict:
    mine: dict[str, dict] = {}
    for r in my_rows:
        best = mine.get(r["text"])
        if not best or (r["position"] and (not best["position"] or r["position"] < best["position"])):
            mine[r["text"]] = dict(r, orders_total=(best or {}).get("orders_total", 0) + r["orders"])
        else:
            best["orders_total"] += r["orders"]
    gaps = [q for q in wb_rows if q["text"] not in mine][:SHOW]
    weak = sorted((r for r in my_rows if r["position"] > WEAK_POS),
                  key=lambda r: -(r["frequency"] or 0))[:SHOW]
    convs = [r["carts"] / r["opens"] for r in my_rows if r["opens"] >= MIN_OPENS]
    med = statistics.median(convs) if len(convs) >= 5 else None
    leaks = sorted((r for r in my_rows if med and r["opens"] >= MIN_OPENS and r["carts"] / r["opens"] < med / 2),
                   key=lambda r: -r["opens"])[:SHOW]
    strong = sorted((r for r in my_rows if r["orders"] > 0), key=lambda r: -r["orders"])[:SHOW]
    return {"gaps": gaps, "weak": weak, "leaks": leaks, "strong": strong, "median": med,
            "covered": len(mine), "wb_total": len(wb_rows)}


def _num(n: float) -> str:
    return f"{n:,.0f}".replace(",", " ")


def report_text(res: dict, title: str) -> str:
    lines = [f"🔎 Поисковые запросы: WB vs ваши товары — {title}", ""]
    if res["wb_total"]:
        lines.append(f"Ваши товары есть в {res['covered']} запросах; запросов WB по вашим предметам: "
                     f"{_num(res['wb_total'])}")
    else:
        lines.append("⚠️ Файл «Поисковые запросы на WB» не загружен — 🔴 пропущенные запросы не посчитаны. "
                     "Отправьте его боту (xlsx или zip).")
    if res["gaps"]:
        lines += ["", "🔴 Популярные на WB, но ваших товаров там нет:"]
        lines += [f"• {q['text']} — {_num(q['count'])} ({_change(q['count'], q['prev'])}, {q['subject']})"
                  for q in res["gaps"]]
    if res["weak"]:
        lines += ["", f"🟡 Вы ниже {WEAK_POS}-й позиции:"]
        lines += [f"• {r['text']} — {r['article']}: позиция {r['position']:.0f}, частота {_num(r['frequency'])}"
                  for r in res["weak"]]
    if res["leaks"]:
        lines += ["", f"💸 Переходы есть, корзин мало (среднее {res['median']:.0%}):"]
        lines += [f"• {r['text']} — {r['article']}: {_num(r['opens'])} переходов → {_num(r['carts'])} в корзину"
                  for r in res["leaks"]]
    if res["strong"]:
        lines += ["", "🟢 Приносят заказы:"]
        lines += [f"• {r['text']} — {r['article']}: {_num(r['orders'])} заказов, позиция {r['position']:.0f}"
                  for r in res["strong"]]
    lines += ["", "Все запросы — в CSV ниже."]
    return "\n".join(lines)


def build_csv(wb_rows: list[dict], my_rows: list[dict]) -> bytes:
    wb_by_text = {q["text"]: q for q in wb_rows}
    out = io.StringIO()
    w = csv.writer(out, delimiter=";")
    w.writerow(["Запрос", "Запросов на WB", "Изменение", "Предмет", "Артикул", "nmId", "Позиция",
                "Частота (ваш отчёт)", "Переходы", "В корзину", "Заказы"])
    seen = set()
    for r in sorted(my_rows, key=lambda r: -r["opens"]):
        q = wb_by_text.get(r["text"], {})
        seen.add(r["text"])
        w.writerow([r["text"], q.get("count", ""), _change(q["count"], q["prev"]) if q else "", q.get("subject", ""),
                    r["article"], r["nm"], f"{r['position']:.0f}" if r["position"] else "", _num(r["frequency"]),
                    _num(r["opens"]), _num(r["carts"]), _num(r["orders"])])
    for q in wb_rows[:2000]:
        if q["text"] not in seen:
            w.writerow([q["text"], q["count"], _change(q["count"], q["prev"]), q["subject"], "", "", "нет", "", "", "", ""])
    return out.getvalue().encode("utf-8-sig")


# ---------------------------------------------------------------- Telegram
def _chunks(text: str) -> list[str]:
    parts, cur = [], ""
    for line in text.split("\n"):
        if len(cur) + len(line) + 1 > MAX_MSG:
            parts.append(cur)
            cur = ""
        cur += line + "\n"
    return parts + [cur] if cur.strip() else parts


async def _my_subjects_and_nms() -> tuple[set[str], list[int], dict[str, str]]:
    cards = await photo_audit._wb.get_all_cards()
    subjects = {c.get("subjectName") for c in cards if c.get("subjectName")}
    nms = [int(c["nmID"]) for c in cards if c.get("nmID")]
    return subjects, nms, {str(c.get("nmID")): c.get("vendorCode") or "" for c in cards}


async def on_file(update: Update, context: ContextTypes.DEFAULT_TYPE):
    doc = update.message.document if update.message else None
    if not doc or not funnel_daily._is_admin(update):
        return
    name = doc.file_name or ""
    if not any(k in name.lower() for k in ("запрос", "zapros")):
        return
    chat_id = update.effective_chat.id
    await update.message.reply_text("⏳ Читаю «Поисковые запросы на WB» (большой файл, 1–3 минуты)…")

    async def job():
        try:
            data = bytes(await (await doc.get_file()).download_as_bytearray())
            subjects, _, _ = await _my_subjects_and_nms()
            rows, period = await asyncio.to_thread(parse_wb_file, _xlsx_bytes(data, name), subjects)
            if not rows:
                await context.bot.send_message(chat_id, "В файле нет запросов по предметам ваших карточек: "
                                               + ", ".join(sorted(subjects)))
                return
            rows.sort(key=lambda r: -r["count"])
            save_wb_queries(rows, period)
            for part in _chunks(trends_text(rows, period)):
                await context.bot.send_message(chat_id, part)
            import trends   # резкий рост запросов — отдельным сообщением; в понедельник не повторяем
            hot = trends.text(trends.alerts(rows), period)
            _set_meta("trends_seen", _get_meta("wb_loaded"))
            if hot:
                for part in _chunks(hot):
                    await context.bot.send_message(chat_id, part)
        except Exception as exc:
            log.exception("WB queries file failed")
            await context.bot.send_message(chat_id, f"❌ Файл запросов: {str(exc)[:300]}")

    context.application.create_task(job())


async def cmd_queries(update: Update, context: ContextTypes.DEFAULT_TYPE):
    global _busy
    if not funnel_daily._is_admin(update):
        return
    if _busy:
        await update.message.reply_text("⏳ Уже собираю запросы, дождитесь результата")
        return
    days = next((min(int(a), 90) for a in (context.args or []) if a.isdigit()), 30)
    end = datetime.now(MSK).date() - timedelta(days=1)
    start = end - timedelta(days=days - 1)
    chat_id = update.effective_chat.id
    await update.message.reply_text(f"⏳ Беру из WB запросы по вашим товарам за {days} дн. и сравниваю…")

    async def job():
        global _busy
        _busy = True
        try:
            _, nms, articles = await _my_subjects_and_nms()
            my_rows = await fetch_my(nms, start, end)
            for r in my_rows:
                r["article"] = r["article"] or articles.get(r["nm"], r["nm"])
            wb_rows = wb_queries()
            res = compare(wb_rows, my_rows)
            title = f"{start:%d.%m}–{end:%d.%m}"
            for part in _chunks(report_text(res, title)):
                await context.bot.send_message(chat_id, part)
            await context.bot.send_document(chat_id, InputFile(io.BytesIO(build_csv(wb_rows, my_rows)),
                                                               f"queries_{start}_{end}.csv"),
                                            caption="Запросы WB и ваших товаров (CSV, открывается в Excel)")
        except Exception as exc:
            log.exception("Search queries report failed")
            await context.bot.send_message(chat_id, f"❌ Поисковые запросы: {str(exc)[:300]}")
        finally:
            _busy = False

    context.application.create_task(job())


async def cmd_queries_test(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not funnel_daily._is_admin(update):
        return
    try:
        _, nms, _ = await _my_subjects_and_nms()
        end = datetime.now(MSK).date() - timedelta(days=1)
        js = await _post(_payload(nms[:1], end - timedelta(days=6), end))
        items = (js.get("data") or {}).get("items") or []
        text = (f"✅ WB API отвечает. Запросов по nmId {nms[0]}: {len(items)}\n"
                + (json.dumps(items[0], ensure_ascii=False)[:1500] if items else json.dumps(js, ensure_ascii=False)[:800]))
    except Exception as exc:
        text = f"❌ {exc}"
    await update.message.reply_text(text)


def register(app: Application) -> None:
    init_db()
    app.add_handler(CommandHandler("queries", cmd_queries))
    app.add_handler(CommandHandler("queries_test", cmd_queries_test))
    app.add_handler(MessageHandler(
        filters.Document.FileExtension("xlsx") | filters.Document.FileExtension("zip"), on_file))
