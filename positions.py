"""
Позиции моих товаров в поиске WB по самым частым запросам (без «Джема»).

Запросы — из файла «Поисковые запросы на WB», загруженного боту (/queries), по предметам моих карточек.
Поиск WB отвечает только настоящему браузеру (защита wbaas: 403 с сервера, с прокси и даже из curl на домашнем IP),
поэтому проверка идёт в браузере продавца, как /rival_script:

/positions [N] [слова] — скрипт на N запросов (по умолчанию 30): по каждому предмету моих карточек
                  (больше там, где больше карточек) или только со словами, например /positions сапоги.
/positions <артикул> — только этот товар: запросы его предмета без запросов для другого пола и детей. Скрипт открывают
                  на www.wildberries.ru в Console; он смотрит первые POSITIONS_PAGES страниц (по 100 товаров)
                  и скачивает wb_positions.json.
/positions_auto — ссылка на скрипт Tampermonkey: кнопка «🔎 Позиции» на wildberries.ru сама берёт план с сервера
                  панели и отправляет результат (ключ в ссылке; /positions_auto new — новый ключ). Каждый запуск —
                  POSITIONS_CORE главных запросов + следующие запросы по кругу до POSITIONS_BATCH (все — за несколько запусков).
wb_positions.json → боту: позиция, изменение с прошлой проверки, частые запросы, где моих товаров
                  нет в первых 300 (+ CSV). История — в positions.db.
Автопроверка ещё берёт из того же поиска: цену у покупателя (→ СПП к цене продавца), топ-10 рынка по главному
                  запросу товара (цена, рейтинг, отзывы) и рекламные показы моих товаров (место с рекламой и без).
"""
from __future__ import annotations

import asyncio
import csv
import hmac
import io
import json
import logging
import os
import re
import secrets
import sqlite3
import statistics
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from aiohttp import web
from telegram import InputFile, Update
from telegram.ext import (Application, ApplicationHandlerStop, CommandHandler, ContextTypes, MessageHandler,
                          filters)

import funnel_daily
import photo_audit
import profit
import search_queries
import wb_stats
from storage import DATA_DIR

log = logging.getLogger(__name__)

TZ = ZoneInfo("Asia/Yekaterinburg")
DB_PATH = os.path.join(DATA_DIR, "positions.db")
SCRIPT_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "wb_browser_positions.js")
PAGES = int(os.getenv("POSITIONS_PAGES", "3") or 3)
DEFAULT_N = int(os.getenv("POSITIONS_QUERIES", "80") or 80)
# Главные предметы магазина: их запросы проверяются первыми и забирают все места, пока запросы не кончатся.
FOCUS = [w.strip().lower() for w in os.getenv("POSITIONS_FOCUS", "сапоги,галоши,носки,сабо").split(",") if w.strip()]
# Автопроверка по очереди: каждый запуск — CORE главных запросов (PAGES страниц) + следующая порция остальных
# (1 страница, топ-100), пока не пройдём все; полный круг — за несколько запусков, чтобы WB не принял за робота.
CORE = int(os.getenv("POSITIONS_CORE", "40") or 40)
BATCH = int(os.getenv("POSITIONS_BATCH", "500") or 500)
# Сколько запросов проверять по словам предмета: самые частые N у каждого, другие предметы не проверяются
# (носков на WB слишком много — наши там не видны и съедали 60% проверки). Сумма ≤ POSITIONS_BATCH —
# каждый запуск проверяет одни и те же запросы. Пусто («POSITIONS_LIMITS=») — по FOCUS и заказам, как раньше.
LIMITS = {w.strip().lower(): int(n) for w, _, n in (x.partition(":") for x in
          os.getenv("POSITIONS_LIMITS", "галоши:200,сапоги:295,носки:5").split(","))
          if w.strip() and n.strip().isdigit()}
SHOW = 25
# Чужие бренды и другой тип товара — в таких запросах наши карточки не покажутся. Дополнить: POSITIONS_EXCLUDE.
EXCLUDE = ["nordman", "нордман", "hunter", "хантер", "kari", "torvi", "торви", "demar", "дюна", "duna", "болот",
           # чужие бренды и модели — в этих запросах покупатель ищет конкретный бренд
           "nike", "найк", "adidas", "адидас", "omsa", "омса", "turkan", "conte", "minimi", "birkenstock", "биркен",
           "биркин", "uniqlo", "h&m", "abricot", "miu miu", "монро", "запорожец", "новомосковск", "оригинал",
           "маквин", "gloria jeans", "befree", "puma", "пума", "fila", "lacoste", "demix", "waikiki", "tendance",
           "happy baby", "mascotte", "momotari", "sela", "mark formelle", "kappa", "vorsh", "холти", "пушин",
           "брестск", "рик и морти", "человек паук", "человеком пауком", "миньон", "шрек", "хэллоуин",
           "татарские", "doom", "flipper", "крысы", "каталог 1000", "1000 каталог", "дешовыевещи",
           "o'stin", "asics", "reebok", "henderson", "incanto", "tommy hilfiger", "new balance", "котофей",
           "leon medikal", "леон медицин", "тачки", "джек рассел", "гамбол", "тренеру подарок", "новогодний подарок",
           "смешные штуки", "allo", "dayasha", "nicenonice", "махси", "спанч боб", "гарри поттер", "hello kitty"] + [
    w.strip().lower() for w in os.getenv("POSITIONS_EXCLUDE", "").split(",") if w.strip()]


def init_db() -> None:
    with sqlite3.connect(DB_PATH) as c:
        c.execute("""CREATE TABLE IF NOT EXISTS positions(
            day TEXT NOT NULL, query TEXT NOT NULL, nm TEXT NOT NULL, pos INTEGER,
            PRIMARY KEY(day, query, nm))""")


def _save(day: str, rows: list[tuple[str, str, int]], checked: set[str], own: set[str]) -> None:
    """Заменяет за день только проверенные пары запрос × товар — другие проверки этого дня остаются."""
    with sqlite3.connect(DB_PATH) as c:
        for q in checked:
            c.execute("DELETE FROM positions WHERE day=? AND query=? AND nm=''", (day, q))
            c.executemany("DELETE FROM positions WHERE day=? AND query=? AND nm=?", [(day, q, nm) for nm in own])
        c.executemany("INSERT OR REPLACE INTO positions VALUES(?,?,?,?)", [(day, q, nm, p) for q, nm, p in rows])


def _previous(day: str) -> dict[tuple[str, str], int]:
    """Прошлая проверка каждого запроса (у запросов «по кругу» она могла быть неделю назад)."""
    with sqlite3.connect(DB_PATH) as c:
        return {(q, nm): p for q, nm, p in c.execute(
            """SELECT p.query, p.nm, p.pos FROM positions p
               JOIN (SELECT query, MAX(day) d FROM positions WHERE day<? GROUP BY query) m
                 ON p.query=m.query AND p.day=m.d""", (day,))}


_sales_cache: dict = {}
_sales_task: dict = {}


async def _load_sales(days: int) -> dict[str, int]:
    rows = await wb_stats.get("orders", datetime.now(TZ) - timedelta(days=days), flag=0)
    latest: dict[str, dict] = {}
    for row in rows:   # flag=0 отдаёт заказ при каждом изменении — берём последнюю версию
        key = str(row.get("srid") or row.get("gNumber") or id(row))
        if key not in latest or str(row.get("lastChangeDate")) >= str(latest[key].get("lastChangeDate")):
            latest[key] = row
    out: dict[str, int] = {}
    for row in latest.values():
        if not row.get("isCancel") and row.get("subject"):
            out[row["subject"]] = out.get(row["subject"], 0) + 1
    _sales_cache[days] = (time.time(), out)
    return out


async def subject_sales(days: int = 28, wait: float = 40) -> dict[str, int]:
    """Заказы по предметам за N дней (без отмен) — чтобы проверять то, что реально продаётся. Кеш 6 часов.
    Статистика WB бывает медленной: ждём не дольше wait секунд (дальше — прошлый кеш или пусто: тогда главные
    предметы всё равно идут первыми), а загрузка продолжается в фоне для следующего раза."""
    cached = _sales_cache.get(days)
    if cached and time.time() - cached[0] < 6 * 3600:
        return cached[1]
    task = _sales_task.get(days)
    if task is None or task.done():
        task = _sales_task[days] = asyncio.get_running_loop().create_task(_load_sales(days))
    try:
        return await asyncio.wait_for(asyncio.shield(task), wait)
    except asyncio.TimeoutError:
        log.warning("Orders for positions plan are slow — using cached/no sales")
    except Exception:
        log.exception("Orders for positions plan failed")
    return cached[1] if cached else {}


def pick_queries(rows: list[dict], cards: list[dict], n: int, words: list[str],
                 sales: dict[str, int] | None = None) -> list[dict]:
    """Слова в команде — только запросы с ними. С LIMITS — только предметы с этими словами, по лимиту на слово.
    Иначе сначала главные предметы (FOCUS: сапоги, галоши, носки, сабо),
    между ними — по заказам за 28 дней; оставшиеся места — другим предметам с заказами (без заказов — по карточкам)."""
    if words:
        return [r for r in rows if all(w in r["text"].lower() for w in words)][:n]
    per_subject: dict[str, int] = {k: v for k, v in (sales or {}).items() if v > 0}
    if not per_subject:
        for c in cards:
            if c.get("subjectName"):
                per_subject[c["subjectName"]] = per_subject.get(c["subjectName"], 0) + 1
    by_subject: dict[str, list[dict]] = {}
    for r in rows:   # rows уже по убыванию частоты
        by_subject.setdefault(r["subject"], []).append(r)
    if LIMITS:   # по каждому слову — самые частые запросы его предметов, вместе не больше лимита
        picked = []
        for word, limit in LIMITS.items():
            subjects = [x for x in by_subject if any(part.startswith(word) for part in x.lower().split())]
            picked += sorted((r for x in subjects for r in by_subject[x]), key=lambda r: -r["count"])[:limit]
        mine: dict[str, list[dict]] = {}
        for r in {id(r): r for r in picked}.values():
            mine.setdefault(r["subject"], []).append(r)
        return _share(list(mine), mine, {x: len(v) for x, v in mine.items()}, n)   # меньше n — поровну по долям
    # по словам предмета: «носки» — это «Носки», а не «Переноски»
    focus = [x for x in by_subject if any(part.startswith(w) for part in x.lower().split() for w in FOCUS)]
    others = sorted((x for x in per_subject if x in by_subject and x not in focus), key=lambda x: -per_subject[x])
    picked = _share(focus, by_subject, {x: per_subject.get(x, 0) + 1 for x in focus}, n)
    if len(picked) < n:
        picked += _share(others, by_subject, per_subject, n - len(picked))
    return picked[:n]


def _share(subjects: list[str], by_subject: dict[str, list[dict]], weight: dict[str, int], n: int) -> list[dict]:
    """n запросов по предметам пропорционально весу (минимум 1), остаток — самые частые; частые первыми."""
    if not subjects or n <= 0:
        return []
    total = sum(weight.get(x, 0) for x in subjects) or 1
    picked = []
    for x in subjects:
        picked += by_subject[x][:max(1, round(n * weight.get(x, 0) / total))]
    seen = {id(r) for r in picked}
    rest = sorted((r for x in subjects for r in by_subject[x] if id(r) not in seen), key=lambda r: -r["count"])
    picked += rest[:max(0, n - len(picked))]
    return sorted(picked, key=lambda r: -r["count"])[:n]

_OTHER_GENDER = {"Мужской": ("женск", "детск", "девоч", "мальчик", "для дев"),
                 "Женский": ("мужск", "детск", "девоч", "мальчик"),
                 "Детский": ("мужск", "женск")}


def card_gender(card: dict) -> str:
    for ch in card.get("characteristics") or []:
        if ch.get("name") == "Пол":
            v = ch.get("value")
            return (v[0] if isinstance(v, list) and v else v) or ""
    return ""


def queries_for_card(rows: list[dict], card: dict, n: int, words: list[str]) -> list[dict]:
    """Запросы предмета карточки без запросов для другого пола/детей."""
    skip = _OTHER_GENDER.get(card_gender(card), ())
    return [r for r in rows if r["subject"] == card.get("subjectName")
            and not any(s in r["text"].lower() for s in skip)
            and all(w in r["text"].lower() for w in words)][:n]


KIDS = re.compile(r"детск|девоч|мальчик|малыш|подрост|школ|\d+\s*(лет|года|год)\b")


def segments(cards: list[dict]) -> dict[str, set[str]]:
    """Для кого мои товары по предметам: {"Носки": {"муж"}, …} — из характеристики «Пол»."""
    out: dict[str, set[str]] = {}
    for c in cards:
        g = card_gender(c).lower()
        seg = out.setdefault(c.get("subjectName") or "", set())
        if "муж" in g or "мальчик" in g:
            seg.add("муж" if "муж" in g else "дет")
        if "жен" in g or "девоч" in g:
            seg.add("жен" if "жен" in g else "дет")
        if "дет" in g:
            seg.add("дет")
        if "унисекс" in g:
            seg.update({"муж", "жен"})
    return out


def fits(query: str, seg: set[str]) -> bool:
    """Запрос для покупателя, которому я продаю? Пол не указан ни в одной карточке предмета — не фильтруем."""
    if not seg:
        return True
    q = query.lower()
    if KIDS.search(q) and "дет" not in seg:
        return False
    if "женск" in q and "жен" not in seg:
        return False
    if "мужск" in q and "муж" not in seg:
        return False
    return True


def select(wb_rows: list[dict], cards: list[dict], args: list[str],
           sales: dict[str, int] | None = None, limit: int | None = None) -> tuple[list[dict], list[str], str]:
    """Запросы и мои nmId для проверки: [артикул] [N] [слова] — как в /positions."""
    by_code = {str(c.get("vendorCode") or "").lower(): c for c in cards if c.get("vendorCode")}
    card = next((by_code[a.lower()] for a in args if a.lower() in by_code), None)
    rest = [a for a in args if card is None or a.lower() != str(card.get("vendorCode")).lower()]
    n = next((min(int(a), 200) for a in rest if a.isdigit()), limit or DEFAULT_N)
    words = [a.lower() for a in rest if not a.isdigit()]
    # Слово, которое продавец сам написал (например /positions nordman), не исключаем.
    skip = [x for x in EXCLUDE if not any(x in w for w in words)]
    wb_rows = [r for r in wb_rows if not any(x in r["text"].lower() for x in skip)]
    if card:
        return (queries_for_card(wb_rows, card, n, words), [str(card.get("nmID"))],
                f"для {card.get('vendorCode')} ({card.get('subjectName')}, {card_gender(card) or 'пол не указан'})")
    if not words:   # детские / женские / мужские запросы — только если у меня есть такие товары в предмете
        seg = segments(cards)
        wb_rows = [r for r in wb_rows if fits(r["text"], seg.get(r["subject"], set()))]
    return (pick_queries(wb_rows, cards, n, words, sales), [str(c.get("nmID")) for c in cards],
            f"со словами «{' '.join(words)}»" if words else "по предметам, которые продаются (заказы за 28 дн.)")


def build_script(queries: list[dict], own: list[str]) -> str:
    items = [{"q": q["text"], "count": q["count"], "subject": q.get("subject", "")} for q in queries]
    with open(SCRIPT_PATH, encoding="utf-8") as f:
        template = f.read()
    return (template.replace("__ITEMS__", json.dumps(items, ensure_ascii=False))
            .replace("__OWN__", json.dumps(own)).replace("__PAGES__", str(PAGES)))


def report(queries: list[dict], rows: list[tuple[str, str, int]], prev: dict, articles: dict[str, str],
           missing: int) -> str:
    by_q: dict[str, list[tuple[str, int]]] = {}
    for q, nm, pos in rows:
        if nm:
            by_q.setdefault(q, []).append((nm, pos))
    lines = [f"🔎 Позиции в поиске WB: {len(queries)} запросов по вашим предметам (главные — первые {PAGES * 100} мест, "
             "остальные — первые 100)"]
    if missing:
        lines.append(f"⚠️ {missing} запросов скрипт не успел проверить — их можно повторить позже")
    lines.append("")
    gaps = []
    for q in queries:
        mine = sorted(by_q.get(q["text"], []), key=lambda x: x[1])
        if not mine:
            gaps.append(q)
            continue
        parts = []
        for nm, pos in mine[:3]:
            before = prev.get((q["text"], nm))
            delta = "" if before is None else f" ({'↑' if pos < before else '↓' if pos > before else '='}{abs(before - pos) or ''})"
            parts.append(f"{articles.get(nm, nm)} — {pos}{delta}")
        lines.append(f"• {q['text']} ({search_queries._num(q['count'])}): " + ", ".join(parts))
    if gaps:
        lines += ["", "🔴 Частые запросы, где ваших товаров нет:"]
        lines += [f"• {q['text']} — {search_queries._num(q['count'])} ({q.get('subject', '')}), нет в топ-{q.get('pages', PAGES) * 100}"
                  for q in gaps[:SHOW]]
    lines += ["", "Чтобы подняться: /seo_card <артикул> (название и описание под запрос), фото — /card_boost."]
    return "\n".join(lines)


def build_csv(rows, prev, articles, depth: dict[str, int] | None = None) -> bytes:
    out = io.StringIO()
    w = csv.writer(out, delimiter=";")
    w.writerow(["Запрос", "Артикул", "nmId", "Позиция", "Было"])
    for q, nm, pos in rows:
        before = prev.get((q, nm))
        none = f"нет в топ-{(depth or {}).get(q, PAGES) * 100}"
        w.writerow([q, articles.get(nm, "") if nm else "", nm, pos or none, "" if before is None else before or "нет"])
    return out.getvalue().encode("utf-8-sig")


async def cmd_positions(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not funnel_daily._is_admin(update):
        return
    wb_rows = search_queries.wb_queries()
    if not wb_rows:
        await update.message.reply_text("❌ Нет запросов WB — отправьте боту файл «Поисковые запросы на WB» (xlsx/zip)")
        return
    cards = await photo_audit._wb.get_all_cards()
    queries, own, what = select(wb_rows, cards, context.args or [], await subject_sales())
    if not queries:
        await update.message.reply_text("❌ В файле WB нет подходящих запросов " + what)
        return
    n = len(queries)
    script = build_script(queries, own)
    caption = (f"🔎 Позиции по {n} запросам (первые {PAGES * 100} мест) {what}.\n\n"
               "1) Компьютер, Chrome/Яндекс: откройте www.wildberries.ru.\n"
               "2) Ctrl+Shift+J (Console). Если просит — введите allow pasting и Enter.\n"
               "3) Откройте этот файл в Блокноте, скопируйте всё, вставьте в Console → Enter.\n"
               "4) Поищите на сайте любое слово (например, галоши).\n"
               f"5) Ждите ~{max(1, n * PAGES * 2 // 60)} мин. Если появится фиолетовое 👉 — поищите слово ещё раз.\n"
               "6) В конце скачается wb_positions.json — отправьте его сюда.")
    await update.message.reply_document(
        InputFile(io.BytesIO(script.encode("utf-8")), filename="wb_positions_script.txt"), caption=caption)


async def market_section(data: dict, done: list[dict], rows: list[tuple[str, str, int]],
                         articles: dict[str, str]) -> str:
    """Цена у покупателя и СПП, рынок топ-10 по главному запросу товара, реклама в поиске."""
    try:
        prices = {str(k): int(v) for k, v in (data.get("prices") or {}).items() if v}
        market = {str(q): [(str(x[0]), int(x[1] or 0), float(x[2] or 0), int(x[3] or 0)) for x in items]
                  for q, items in (data.get("market") or {}).items()}
        ads = [(str(q), str(nm), int(pos), int(org)) for q, nm, pos, org in data.get("ads") or []]
    except (TypeError, ValueError, IndexError, AttributeError):
        log.exception("Market data in positions result is broken")
        return ""
    if not prices and not ads:
        return ""   # старая версия скрипта
    try:
        import pricing   # цена продавца со скидкой (до СПП)
        seller = await pricing.current_prices()
    except Exception:
        log.exception("Seller prices for positions report failed")
        seller = {}
    own = set(prices) | {nm for _, nm, _ in rows}
    count = {q["text"]: q["count"] for q in done}
    best: dict[str, str] = {}   # товар → самый частый главный запрос, где он найден
    for q, nm, _ in rows:
        if q in market and count.get(q, 0) > count.get(best.get(nm, ""), -1):
            best[nm] = q
    lines, spp = [], []
    for nm in sorted(prices, key=lambda n: articles.get(n, n)):
        buyer, final = prices[nm], (seller.get(nm) or {}).get("final") or 0
        text = f"• {articles.get(nm, nm)}: {buyer} ₽ у покупателя"
        if final and final >= buyer:
            spp.append(1 - buyer / final)
            text += f" (ваша {int(final)} ₽, СПП {round(100 * (1 - buyer / final))}%)"
        q = best.get(nm)
        rivals = [x for x in market.get(q, []) if x[0] not in own and x[1]][:10] if q else []
        if len(rivals) >= 5:
            mid = statistics.median(x[1] for x in rivals)
            rate = statistics.median(x[2] for x in rivals)
            text += (f"; «{q}» топ-10: {int(mid)} ₽, ★{rate:.1f}, "
                     f"{int(statistics.median(x[3] for x in rivals))} отзывов")
            diff = buyer / mid - 1
            if diff <= -0.1:
                text += f" → дешевле рынка на {round(-100 * diff)}%, можно поднять цену"
            elif diff >= 0.15:
                text += f" → дороже рынка на {round(100 * diff)}%"
        lines.append(text)
    out = ["", "💰 Цена у покупателя и рынок"]
    if spp:
        out.append(f"Средняя СПП по вашим товарам: {round(100 * statistics.mean(spp))}%")
    out += lines[:SHOW]
    out += ["", "📣 Реклама в поиске"]
    if ads:
        seen = set()
        for q, nm, pos, org in sorted(ads, key=lambda a: (-count.get(a[0], 0), a[2])):
            if (q, nm) in seen:
                continue
            seen.add((q, nm))
            out.append(f"• {articles.get(nm, nm)} — «{q}»: реклама #{pos}" + (f", без рекламы #{org}" if org > 0 else ""))
            if len(seen) >= 15:
                break
    else:
        out.append("Ваших рекламных показов в проверенных запросах нет. Если кампания включена — проверьте ставку "
                   "и ключевые фразы (/ads).")
    return "\n".join(out)


def title_items(cards: list[dict]) -> list[dict]:
    """Запрос = название карточки; одинаковые названия (цвета одной модели) — один запрос на все их nmId."""
    by_title: dict[str, dict] = {}
    for c in cards:
        title = " ".join(str(c.get("title") or "").split())
        if title and c.get("nmID"):
            it = by_title.setdefault(title.lower(), {"q": title, "count": 0, "subject": c.get("subjectName") or "",
                                                      "pages": PAGES, "tail": False, "nm": []})
            it["nm"].append(str(c["nmID"]))
    return list(by_title.values())


def title_report(done: list[dict], rows: list[tuple[str, str, int]], prev: dict, articles: dict[str, str],
                 missing: int) -> str:
    pos = {(q, nm): p for q, nm, p in rows}
    found, absent = [], []
    for q in done:
        for nm in q["nm"]:
            p, before = pos.get((q["text"], nm)), prev.get((q["text"], nm))
            if p:
                delta = "" if not before else f" ({'↑' if p < before else '↓' if p > before else '='}{abs(before - p) or ''})"
                found.append((p, f"• {articles.get(nm, nm)} — #{p}{delta}"))
            else:
                absent.append(f"• {articles.get(nm, nm)}: «{q['text']}»")
    total = sum(len(q["nm"]) for q in done)
    lines = [f"🏷 Позиции по своему названию: {total} товаров, поиск WB по названию карточки "
             f"(первые {PAGES * 100} мест). Найдено: {len(found)}."]
    if missing:
        lines.append(f"⚠️ {missing} названий скрипт не успел проверить — запустите /positions_titles ещё раз")
    lines += [""] + [t for _, t in sorted(found)]
    if absent:
        lines += ["", f"🔴 Не найдены по своему названию (нет в топ-{PAGES * 100}) — название слишком общее "
                      "или карточка слабая:"] + absent
    lines += ["", "Ниже #20 по своему названию — покупатель карточку почти не увидит: /seo_card <артикул>."]
    return "\n".join(lines)


async def process_result(data: dict) -> tuple[list[str], bytes]:
    """wb_positions.json (файл или автопроверка) → история и отчёт: (части текста, CSV). ValueError — плохие данные."""
    try:
        if data.get("kind") != "positions":
            raise ValueError("это не файл позиций")
        done = [{"text": str(i["q"]), "count": i.get("count") or 0, "subject": i.get("subject") or "",
                 "pages": int(i.get("pages") or data.get("pages") or PAGES), "nm": [str(x) for x in i.get("nm") or []]}
                for i in data.get("done") or []]
        best: dict[tuple[str, str], int] = {}   # WB может показать карточку дважды (реклама + органика) — берём лучшее место
        for q, nm, pos in data.get("rows") or []:
            key = (str(q), str(nm))
            best[key] = min(int(pos), best.get(key, int(pos)))
        rows = [(q, nm, pos) for (q, nm), pos in best.items()]
    except (TypeError, KeyError, AttributeError) as exc:
        raise ValueError(str(exc)) from exc
    if not done:
        raise ValueError("нет проверенных запросов — запустите проверку ещё раз")
    try:
        cards = await photo_audit._wb.get_all_cards()
        articles = {str(c.get("nmID")): c.get("vendorCode") or "" for c in cards}
    except Exception:
        log.exception("Cards for positions report failed")
        articles = {}
    checked = {q["text"] for q in done}
    stored = rows + [(q, "", 0) for q in checked if q not in {r[0] for r in rows}]
    day = datetime.now(TZ).date().isoformat()
    prev = _previous(day)
    _save(day, stored, checked, {str(x) for x in data.get("own") or []} | {r[1] for r in rows})
    missing = max(0, int(data.get("total") or 0) - len(done))
    if any(q["nm"] for q in done):
        text = title_report(done, rows, prev, articles, missing)
    else:
        text = report(done, rows, prev, articles, missing) + await market_section(data, done, rows, articles)
    return profit._chunks(text), build_csv(stored, prev, articles, {q['text']: q['pages'] for q in done})


async def send_result(bot, chat_id: int, data: dict) -> None:
    try:
        parts, csv_bytes = await process_result(data)
    except ValueError as exc:
        await bot.send_message(chat_id, f"❌ Позиции: {exc}")
        return
    for part in parts:
        await bot.send_message(chat_id, part)
    await bot.send_document(chat_id, InputFile(io.BytesIO(csv_bytes), "positions.csv"),
                            caption="Позиции по всем запросам (CSV)")


async def on_positions_json(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """wb_positions.json из браузера; другие .json идут дальше (rival_finder)."""
    doc = update.message.document
    if not (doc.file_name or "").lower().startswith("wb_positions"):
        return
    if not funnel_daily._is_admin(update):
        raise ApplicationHandlerStop
    try:
        tg_file = await context.bot.get_file(doc.file_id)
        data = json.loads(bytes(await tg_file.download_as_bytearray()).decode("utf-8"))
    except ValueError as exc:
        await update.message.reply_text(f"❌ Файл не прочитан: {exc}")
        raise ApplicationHandlerStop
    await send_result(context.bot, update.effective_chat.id, data)
    raise ApplicationHandlerStop


# ---------------------------------------------------------------- автопроверка (Tampermonkey)
# Скрипт в браузере берёт план с сервера панели и сам отправляет результат — без Console и файлов.
KEY_PATH = os.path.join(DATA_DIR, "positions_key.txt")
USERSCRIPT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "wb_positions.user.js")
_bot_app: Application | None = None


def auto_key(rotate: bool = False) -> str:
    if not rotate:
        try:
            with open(KEY_PATH, encoding="utf-8") as f:
                key = f.read().strip()
            if key:
                return key
        except OSError:
            pass
    key = secrets.token_urlsafe(24)
    with open(KEY_PATH, "w", encoding="utf-8") as f:
        f.write(key)
    return key


def _key_ok(request: web.Request) -> bool:
    return hmac.compare_digest(request.query.get("k", ""), auto_key())


def _meta(key: str, value: str | None = None) -> str | None:
    with sqlite3.connect(DB_PATH) as c:
        c.execute("CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT)")
        if value is not None:
            c.execute("INSERT OR REPLACE INTO meta VALUES(?,?)", (key, value))
            return value
        row = c.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return row[0] if row else None


def auto_items(ranked: list[dict], offset: int) -> tuple[list[dict], int]:
    """CORE главных запросов (PAGES страниц) + порция остальных с offset по кругу (1 страница)."""
    core, tail = ranked[:CORE], ranked[CORE:]
    take = max(0, BATCH - len(core))
    offset = offset % len(tail) if tail else 0
    portion = (tail[offset:] + tail[:offset])[:take] if tail else []
    item = lambda q, pages, extra: {"q": q["text"], "count": q["count"], "subject": q.get("subject", ""),  # noqa: E731
                                    "pages": pages, "tail": extra}
    return [item(q, PAGES, False) for q in core] + [item(q, 1, True) for q in portion], len(tail)


async def auto_plan(request: web.Request) -> web.Response:
    if not _key_ok(request):
        raise web.HTTPForbidden()
    day = datetime.now(TZ).date().isoformat()
    if _meta("mode") == "titles":   # разовая проверка по названиям карточек (/positions_titles)
        _meta("mode", "")
        cards = await photo_audit._wb.get_all_cards()
        return web.json_response({"items": title_items(cards), "own": [str(c.get("nmID")) for c in cards],
                                  "pages": PAGES, "day": day, "done_today": False, "offset": 0, "tail_total": 0})
    wb_rows = search_queries.wb_queries()
    if not wb_rows:
        return web.json_response({"error": "нет запросов WB — отправьте боту файл «Поисковые запросы на WB»"})
    ranked, own, _ = select(wb_rows, await photo_audit._wb.get_all_cards(), [], await subject_sales(), limit=10 ** 6)
    offset = int(_meta("tail_offset") or 0)
    items, tail_total = auto_items(ranked, offset)
    with sqlite3.connect(DB_PATH) as c:
        done_today = bool(c.execute("SELECT 1 FROM positions WHERE day=? LIMIT 1", (day,)).fetchone())
    return web.json_response({"items": items, "own": own, "pages": PAGES, "day": day, "done_today": done_today,
                              "offset": offset % tail_total if tail_total else 0, "tail_total": tail_total})


async def auto_result(request: web.Request) -> web.Response:
    if not _key_ok(request):
        raise web.HTTPForbidden()
    try:
        data = await request.json()
    except ValueError:
        raise web.HTTPBadRequest(text="нужен JSON")
    if _bot_app is None:
        raise web.HTTPServiceUnavailable()
    try:   # следующая порция — с того места, где остановились
        total = int(data.get("tail_total") or 0)
        if total:
            _meta("tail_offset", str((int(data.get("offset") or 0) + int(data.get("tail_done") or 0)) % total))
    except (TypeError, ValueError):
        pass
    asyncio.get_running_loop().create_task(send_result(_bot_app.bot, funnel_daily._admin_id(), data))
    return web.json_response({"ok": True})


async def userscript(request: web.Request) -> web.Response:
    if not _key_ok(request):
        raise web.HTTPForbidden()
    import webapp   # адрес панели
    with open(USERSCRIPT, encoding="utf-8") as f:
        text = f.read()
    host = webapp.URL.split("://", 1)[-1]
    text = text.replace("__SERVER__", webapp.URL).replace("__HOST__", host).replace("__KEY__", auto_key())
    return web.Response(text=text, content_type="text/javascript", headers={"Cache-Control": "no-store"})


def web_routes(server: web.Application) -> None:
    server.router.add_get("/positions/plan", auto_plan)
    server.router.add_post("/positions/result", auto_result)
    server.router.add_get("/positions/rs-positions.user.js", userscript)


async def cmd_positions_auto(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not funnel_daily._is_admin(update):
        return
    import webapp
    if not webapp.URL.startswith("https://"):
        await update.message.reply_text("Сначала настройте панель: WEBAPP_URL (см. /app)")
        return
    rotate = any(a.lower() in ("new", "новый", "yeni") for a in context.args or [])
    link = f"{webapp.URL}/positions/rs-positions.user.js?k={auto_key(rotate)}"
    await update.message.reply_text(
        ("🔑 Ключ заменён — старый скрипт больше не работает, установите заново.\n\n" if rotate else "")
        + "🔎 Автопроверка позиций — без Console и файлов.\n\n"
        "1) Компьютер, Chrome или Яндекс: установите расширение Tampermonkey (chrome.google.com/webstore → Tampermonkey).\n"
        "2) В настройках расширений включите «Режим разработчика» (нужно Tampermonkey в новых Chrome).\n"
        f"3) Откройте ссылку и нажмите «Установить»:\n{link}\n"
        "4) Откройте www.wildberries.ru — справа внизу кнопка «🔎 Позиции». Нажмите — через 2–5 минут отчёт придёт сюда.\n\n"
        "Ссылку никому не отправляйте: в ней ключ. Новый ключ: /positions_auto new", disable_web_page_preview=True)


async def cmd_positions_titles(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not funnel_daily._is_admin(update):
        return
    n = len(title_items(await photo_audit._wb.get_all_cards()))
    _meta("mode", "titles")
    await update.message.reply_text(
        f"🏷 Следующее нажатие «🔎 Позиции» на wildberries.ru проверит {n} названий ваших карточек: "
        f"на каком месте каждый товар, если искать его собственное название (первые {PAGES * 100} мест). "
        f"Займёт ~{max(5, n * PAGES * 4 // 60)} мин. Обычная проверка по запросам — со следующего раза.")


def register(app: Application) -> None:
    init_db()
    global _bot_app
    _bot_app = app
    app.add_handler(CommandHandler("positions", cmd_positions))
    app.add_handler(CommandHandler("positions_auto", cmd_positions_auto))
    app.add_handler(CommandHandler("positions_titles", cmd_positions_titles))
    # Группа -1: раньше обработчика .json из rival_finder; чужие файлы пропускаем дальше.
    app.add_handler(MessageHandler(filters.Document.FileExtension("json"), on_positions_json), group=-1)
