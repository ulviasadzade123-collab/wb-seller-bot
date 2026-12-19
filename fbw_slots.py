"""
Слоты приёмки FBW: когда на складе/СЦ есть место — без создания поставки-«пустышки».

/slots [склад] [тип]               — коэффициенты приёмки на 14 дней (по умолчанию «Коледино»,
                                     короба и монопаллеты); тип: «короб», «паллет», «супер», «qr»
/slots_watch <склад> [макс. коэф.|бесплатно] — следить: бот напишет, когда появится дата с приёмкой
                                     (по умолчанию любая, и платная; «бесплатно» — только 0)
/slots_watch off                   — выключить слежение
Каждый день в 11:00 (Екатеринбург) бот сам присылает /slots (SLOTS_DAILY_HOUR, off — выключить).

Данные — WB API «Тарифы»: GET common-api …/api/tariffs/v1/acceptance/coefficients (без warehouseIDs —
сразу все склады). Коэффициент: -1 — приёмка недоступна, 0 — бесплатно, 1, 2, … — платно.
Лимит WB: базовый токен — 1 запрос в час, персональный/сервисный — 6 в минуту. Поэтому один запрос
по всем складам кешируется на CACHE_MINUTES, а слежение проверяет раз в SLOTS_WATCH_MINUTES (60).
Токены: WB_SUPPLY_TOKEN, WB_SUPPLIES_API_TOKEN, WB_API_TOKEN — пробуются по очереди.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import httpx
from telegram import Update
from telegram.ext import Application, CommandHandler, ContextTypes

import funnel_daily
from storage import DATA_DIR

log = logging.getLogger(__name__)

# WB перенёс метод коэффициентов в «Тарифы» (common-api); старый адрес — запасной на случай 404.
COEF_URLS = ("https://common-api.wildberries.ru/api/tariffs/v1/acceptance/coefficients",
             "https://supplies-api.wildberries.ru/api/v1/acceptance/coefficients")
DEFAULT_WAREHOUSE = "Коледино"
CACHE_MINUTES = 55
WATCH_MINUTES = max(5, int(os.getenv("SLOTS_WATCH_MINUTES", "60") or 60))
# Ежедневный отчёт по DEFAULT_WAREHOUSE (Короба + Монопаллеты); SLOTS_DAILY_HOUR=off — выключить.
DAILY = os.getenv("SLOTS_DAILY_HOUR", "11").strip().lower()
WATCH_FILE = os.path.join(DATA_DIR, "slots_watch.json")
CACHE_FILE = os.path.join(DATA_DIR, "slots_cache.json")
TZ = ZoneInfo("Asia/Yekaterinburg")
WEEKDAYS = ("пн", "вт", "ср", "чт", "пт", "сб", "вс")


def _tokens() -> list[str]:
    out = []
    for name in ("WB_SUPPLY_TOKEN", "WB_SUPPLIES_API_TOKEN", "WB_API_TOKEN"):
        t = os.getenv(name, "").strip()
        if t and t not in out:
            out.append(t)
    return out


def _fmt_errors(errors) -> str:
    return "; ".join(f"{host}: HTTP {code} {text}" for host, code, text in errors)[:600]


async def _fetch_all() -> list[dict]:
    """Один запрос — коэффициенты по всем складам. Перебор токенов при 401/403/429, адресов при 404."""
    errors = []
    async with httpx.AsyncClient(timeout=90) as client:
        for url in COEF_URLS:
            for token in _tokens() or [""]:
                r = await client.get(url, headers={"Authorization": token})
                if r.status_code == 200:
                    return r.json() or []
                errors.append((url.split("/")[2], r.status_code, r.text[:200]))
                if r.status_code not in (401, 403, 429):
                    break          # 404 и др. — для любого токена будет то же
            if r.status_code != 404:
                break              # не «метод не найден» — запасной адрес не поможет
    codes = {code for _, code, _ in errors}
    if 429 in codes and codes <= {429, 404}:
        raise RuntimeError("WB ограничил частоту запросов: для базового токена — 1 запрос в час. "
                           "Попробуйте позже (у персонального токена лимит 6 запросов в минуту).")
    if codes and codes <= {401, 403}:
        raise RuntimeError("нет доступа к методу WB с вашими токенами. " + _fmt_errors(errors))
    raise RuntimeError(_fmt_errors(errors))


def _load_json(path: str) -> dict:
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def _save_json(path: str, data: dict) -> None:
    os.makedirs(DATA_DIR, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False)


async def all_rows(force: bool = False) -> tuple[list[dict], float]:
    """Коэффициенты по всем складам + время получения. Кеш CACHE_MINUTES; при ошибке WB — старый кеш."""
    cache = _load_json(CACHE_FILE)
    fresh = cache.get("at", 0) > time.time() - CACHE_MINUTES * 60
    if cache.get("rows") and fresh and not force:
        return cache["rows"], cache["at"]
    try:
        rows = await _fetch_all()
    except RuntimeError:
        if cache.get("rows"):
            log.warning("slots: WB error, using cache", exc_info=True)
            return cache["rows"], cache["at"]
        raise
    now = time.time()
    _save_json(CACHE_FILE, {"at": now, "rows": rows})
    return rows, now


# Типы поставки: слово в запросе → часть названия boxTypeName у WB.
BOX_WORDS = {"короб": "короб", "коробк": "короб", "паллет": "монопаллет", "монопаллет": "монопаллет",
             "супер": "суперсейф", "суперсейф": "суперсейф", "qr": "qr"}
DEFAULT_BOXES = ("короб", "монопаллет")   # по умолчанию: Короба и Монопаллеты


def _norm(text: str) -> str:
    return text.lower().replace("ё", "е")


def _words(query: str) -> list[str]:
    return [w for w in _norm(query).replace(",", " ").split() if w and w not in ("и", "+")]


def _parse(query: str) -> tuple[list[str], tuple[str, ...]]:
    """«коледино коробка и монопаллета» → (слова склада, типы поставки)."""
    wh, boxes = [], []
    for w in _words(query):
        box = next((v for k, v in BOX_WORDS.items() if w.startswith(k)), None)
        if box:
            boxes.append(box)
        else:
            wh.append(w)
    return wh, tuple(dict.fromkeys(boxes)) or DEFAULT_BOXES


def filter_rows(rows: list[dict], query: str) -> list[dict]:
    """Склад — все слова в названии; тип поставки — любой из указанных (по умолчанию короба и монопаллеты)."""
    wh_words, boxes = _parse(query)
    return [r for r in rows if wh_words
            and all(w in _norm(str(r.get("warehouseName") or "")) for w in wh_words)
            and any(_norm(str(r.get("boxTypeName") or "")).startswith(b) for b in boxes)]   # «QR-поставка с коробами» ≠ «Короба»


def _available(row: dict, max_coef: float | None = None) -> bool:
    coef = row.get("coefficient")
    if coef is None or coef < 0 or row.get("allowUnload") is False:
        return False
    return max_coef is None or coef <= max_coef


def _day(iso: str) -> str:
    try:
        dt = datetime.fromisoformat(iso.replace("Z", "+00:00"))
        return f"{dt:%d.%m} {WEEKDAYS[dt.weekday()]}"
    except ValueError:
        return iso[:10]


def _coef_text(row: dict) -> str:
    coef = row["coefficient"]
    return "бесплатно" if coef == 0 else f"×{coef:g}"


def report(rows: list[dict], at: float) -> str:
    """По складам и типам поставки: даты с приёмкой."""
    by_wh: dict[str, dict[str, list[dict]]] = {}
    for r in rows:
        by_wh.setdefault(r.get("warehouseName") or str(r.get("warehouseID")), {}) \
             .setdefault(r.get("boxTypeName") or "—", []).append(r)
    lines = []
    for wh, types in by_wh.items():
        lines.append(f"🏬 {wh}")
        for box, items in types.items():
            items.sort(key=lambda r: r.get("date") or "")
            free = [r for r in items if _available(r)]
            lines.append(f"\n📦 {box}:")
            lines += [f"  {_day(r['date'])} — {_coef_text(r)}" for r in free] or ["  мест нет на 14 дней"]
        lines.append("")
    lines.append("Коэффициент: бесплатно = 0, ×N — платная приёмка (N × базовая стоимость).")
    lines.append(f"Данные WB на {datetime.fromtimestamp(at, TZ):%d.%m %H:%M} (обновляются не чаще раза в час).")
    return "\n".join(lines).strip()


# ---------------------------------------------------------------- слежение
def _key(r: dict) -> str:
    return f"{r.get('warehouseID')}|{r.get('boxTypeName')}|{r.get('date')}"


async def watch_loop(app: Application) -> None:
    while True:
        await asyncio.sleep(WATCH_MINUTES * 60)
        watch = _load_json(WATCH_FILE)
        if not watch.get("query"):
            continue
        try:
            rows, _ = await all_rows(force=True)
        except Exception:
            log.warning("slots watch failed", exc_info=True)
            continue
        good = {_key(r): r for r in filter_rows(rows, watch["query"]) if _available(r, watch.get("max_coef"))}
        seen = set(watch.get("seen") or [])
        new = sorted((r for k, r in good.items() if k not in seen), key=lambda r: r.get("date") or "")
        if new:
            text = "🔔 Появились слоты приёмки!\n\n" + "\n".join(
                f"{r.get('warehouseName')} · {r.get('boxTypeName')} · {_day(r['date'])} — {_coef_text(r)}"
                for r in new)
            try:
                await app.bot.send_message(funnel_daily._admin_id(), text[:4000])
            except Exception:
                log.exception("slots notify failed")
        watch["seen"] = list(good)   # исчезнувшие слоты при повторном появлении снова придут
        _save_json(WATCH_FILE, watch)


async def daily_loop(app: Application) -> None:
    """Каждый день в DAILY:00 (Екатеринбург) — слоты по DEFAULT_WAREHOUSE."""
    hour = int(DAILY)
    while True:
        now = datetime.now(TZ)
        run = now.replace(hour=hour, minute=0, second=0, microsecond=0)
        if run <= now:
            run += timedelta(days=1)
        await asyncio.sleep((run - now).total_seconds())
        try:
            rows, at = await all_rows(force=True)
            mine = filter_rows(rows, DEFAULT_WAREHOUSE)
            text = ("📅 Слоты приёмки на сегодня\n\n" + report(mine, at)) if mine else \
                f"📅 Слоты: склад «{DEFAULT_WAREHOUSE}» не найден в ответе WB"
        except Exception as exc:
            log.warning("slots daily failed", exc_info=True)
            text = f"📅 Слоты: не удалось получить данные WB — {exc}"
        try:
            await app.bot.send_message(funnel_daily._admin_id(), text[:4000])
        except Exception:
            log.exception("slots daily send failed")


def start(app: Application) -> None:
    app.create_task(watch_loop(app))
    if DAILY.isdigit() and 0 <= int(DAILY) <= 23:
        app.create_task(daily_loop(app))


# ---------------------------------------------------------------- команды
async def cmd_slots(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not funnel_daily._is_admin(update):
        return
    query = " ".join(context.args or []) or DEFAULT_WAREHOUSE
    try:
        rows, at = await all_rows()
    except Exception as exc:
        log.exception("slots failed")
        await update.message.reply_text(f"❌ Слоты: {exc}")
        return
    mine = filter_rows(rows, query)
    if not mine:
        names = sorted({str(r.get("warehouseName")) for r in rows if r.get("warehouseName")})
        hint = ", ".join(n for n in names if any(w[:4] in _norm(n) for w in _parse(query)[0]))[:500]
        await update.message.reply_text(f"Склад «{query}» не найден среди {len(names)} складов WB."
                                        + (f"\nПохожие: {hint}" if hint else "\nПопробуйте короче: /slots коледино"))
        return
    await update.message.reply_text(report(mine, at)[:4000])


async def cmd_slots_watch(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not funnel_daily._is_admin(update):
        return
    args = list(context.args or [])
    if args and args[0].lower() in ("off", "стоп", "выкл"):
        _save_json(WATCH_FILE, {})
        await update.message.reply_text("🔕 Слежение за слотами выключено")
        return
    max_coef = None                       # по умолчанию — любая приёмка, и платная тоже
    if args and args[-1].lower() in ("бесплатно", "free", "0"):
        args.pop()
        max_coef = 0.0
    elif args and args[-1].replace(".", "", 1).isdigit():
        max_coef = float(args.pop())
    query = " ".join(args) or DEFAULT_WAREHOUSE
    try:
        rows, _ = await all_rows()
    except Exception as exc:
        await update.message.reply_text(f"❌ Слоты: {exc}")
        return
    mine = filter_rows(rows, query)
    if not mine:
        await update.message.reply_text(f"Склад «{query}» не найден. Попробуйте короче: /slots_watch коледино")
        return
    names = sorted({str(r.get("warehouseName")) for r in mine})
    seen = [_key(r) for r in mine if _available(r, max_coef)]
    _save_json(WATCH_FILE, {"query": query, "max_coef": max_coef, "seen": seen})
    limit = ("любая приёмка, и платная" if max_coef is None else
             "только бесплатная приёмка" if max_coef == 0 else f"коэффициент до ×{max_coef:g}")
    await update.message.reply_text(
        f"👀 Слежу за: {', '.join(names)} ({limit}).\n"
        f"Проверка раз в {WATCH_MINUTES} мин (лимит WB для базового токена — 1 запрос в час) — "
        f"напишу, как только появится новая дата.\n"
        f"Сейчас подходящих дат: {len(seen)}. Выключить: /slots_watch off")


def register(app: Application) -> None:
    app.add_handler(CommandHandler("slots", cmd_slots))
    app.add_handler(CommandHandler("slots_watch", cmd_slots_watch))
