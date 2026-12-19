"""Что WB должен вернуть: недостачи при приёмке FBW, удержания за подмену, уже полученные компенсации.

/compensation [дней] (по умолчанию 90); /compensation <№ поставки> — подробно по одной поставке:
  📦 Недостача в поставках FBW — заявлено больше, чем принято (API «Поставки»: товары поставки и расхождения
     с видео приёмки). Оценка — по себестоимости из /cost.
  🔁 Удержания за подмены и неверные вложения (отчёт WB с фото) — проверьте и оспорьте несогласные.
  💰 Компенсации, которые WB уже выплатил за период (отчёт реализации) — чтобы не требовать дважды.
Для каждой недостачи и удержания бот пишет готовый текст обращения: ЛК → «Поддержка» → вставить.
У WB нет API для обращений — отправляете вы. По оферте на возражения обычно мало дней — не откладывайте.
"""
from __future__ import annotations

import asyncio
import logging
import os
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import httpx
from telegram import Update
from telegram.ext import Application, CommandHandler, ContextTypes

import funnel_daily

log = logging.getLogger(__name__)

MSK = ZoneInfo("Europe/Moscow")
SUPPLIES = "https://supplies-api.wildberries.ru"
ANALYTICS = "https://seller-analytics-api.wildberries.ru"
ANALYTICS_TOKENS = ("WB_ANALYTICS_TOKEN", "WB_SEO_API_TOKEN", "WB_API_TOKEN_ALL", "WB_API_TOKEN", "WB_FINANCE_TOKEN")
PAID_WORDS = ("компенсац", "возмещение ущерба", "возмещение за", "доплат")
PAID_SKIP = ("издерж", "перевоз", "логистик")
_busy = False


def _int(v) -> int:
    try:
        return int(float(v or 0))
    except (TypeError, ValueError):
        return 0


def _rub(v: float) -> str:
    return f"{v:,.0f} ₽".replace(",", " ")


# ---------------------------------------------------------------- недостачи в поставках FBW
DONE_STATUSES = [5, 6]        # 5 — принято, 6 — отгружено на воротах


def shortfalls(goods: list[dict]) -> list[dict]:
    """Строки, где принято меньше, чем заявлено (товары по акту корректировки — отдельно, не как принятые)."""
    out = []
    for g in goods:
        if g.get("acceptedQuantity") is None:
            continue
        qty, got = _int(g.get("quantity")), _int(g.get("acceptedQuantity"))
        if qty > got:
            out.append({"nm": str(g.get("nmID") or ""), "article": g.get("vendorCode") or "",
                        "size": g.get("techSize") or "", "barcode": g.get("barcode") or "",
                        "declared": qty, "accepted": got, "missing": qty - got,
                        "corrected": _int(g.get("correctedQuantity"))})
    return out


def supply_entry(sid, details: dict, goods: list[dict], video: str = "") -> dict | None:
    """Поставка с недостачей: по итогам поставки (как в ЛК) и по строкам товаров."""
    rows = shortfalls(goods or [])
    qty, got = _int(details.get("quantity")), details.get("acceptedQuantity")
    total = qty - _int(got) if got is not None and qty else sum(r["missing"] for r in rows)
    if total <= 0 and not rows:
        return None
    return {"supply": sid, "date": str(details.get("factDate") or details.get("supplyDate") or "")[:10],
            "warehouse": details.get("actualWarehouseName") or details.get("warehouseName") or "",
            "declared": qty, "accepted": _int(got), "missing": max(total, 0),
            "corrected": _int(details.get("correctedQuantity")),
            "depersonalized": _int(details.get("depersonalizedQuantity")),
            "discrepancies": _int(details.get("discrepancies")), "rows": rows, "video": video}


async def _supply(client: httpx.AsyncClient, headers: dict, sid) -> tuple[dict, list[dict], str]:
    details = await _get(client, f"{SUPPLIES}/api/v1/supplies/{sid}", headers, {"isPreorderID": "false"}) or {}
    if not details:          # нет такой поставки — не тратим лимит на остальные запросы
        return {}, [], ""
    goods = await _get(client, f"{SUPPLIES}/api/v1/supplies/{sid}/goods", headers,
                       {"limit": 1000, "isPreorderID": "false"}) or []
    video = ""
    # расхождения (видео приёмки) — только если они есть: ошибка 4xx у WB стоит как 10 запросов
    if _int(details.get("discrepancies")) or _int(details.get("quantity")) > _int(details.get("acceptedQuantity")):
        try:
            disc = await _get(client, f"{SUPPLIES}/api/supplies/v1/discrepancies/{sid}", headers, {})
            video = next((p.get("videoUrl") for p in disc or [] if p.get("videoUrl")), "")
        except Exception as exc:
            log.warning("Discrepancies %s: %r", sid, exc)
    return details, goods, video


async def _with_token(work):
    import fbw_slots
    errors = []
    async with httpx.AsyncClient(timeout=60) as client:
        for token in fbw_slots._tokens() or [""]:
            try:
                return await work(client, {"Authorization": token})
            except PermissionError as exc:
                errors.append(str(exc))
    raise RuntimeError("нет токена с доступом «Поставки» (" + ", ".join(errors) + ")")


async def supply_shortfalls(days: int) -> list[dict]:
    now = datetime.now(MSK)
    body = {"dates": [{"from": (now - timedelta(days=days)).strftime("%Y-%m-%d"),
                       "till": now.strftime("%Y-%m-%d"), "type": "createDate"}], "statusIDs": DONE_STATUSES}

    async def work(client, headers):
        for attempt in range(5):
            r = await client.post(f"{SUPPLIES}/api/v1/supplies", params={"limit": 1000}, json=body, headers=headers)
            if r.status_code != 429:
                break
            await asyncio.sleep(retry_after(r.headers, attempt))
        if r.status_code in (401, 403):
            raise PermissionError(f"HTTP {r.status_code}")
        if r.status_code != 200:
            raise RuntimeError(f"поставки WB: HTTP {r.status_code} {r.text[:200]}")
        out = []
        for sup in r.json() or []:
            sid = sup.get("supplyID")
            if not sid:
                continue
            entry = supply_entry(sid, *await _supply(client, headers, sid))
            if entry:
                out.append(entry)
        return out

    return await _with_token(work)


async def supply_check(sid: int) -> str:
    """Подробно по одной поставке — что вернул WB (для проверки)."""
    details, goods, video = await _with_token(lambda client, headers: _supply(client, headers, sid))
    if not details and not goods:
        return (f"Поставка {sid} не найдена в API WB. Проверьте номер (как в ЛК: «Поставка 12345601») — "
                "это номер поставки, не заказа.")
    status = {1: "не запланирована", 2: "запланирована", 3: "отгрузка разрешена", 4: "идёт приёмка",
              5: "принята", 6: "отгружена на воротах"}.get(details.get("statusID"), details.get("statusID"))
    lines = [f"📦 Поставка {sid}: {status}",
             f"Заявлено {details.get('quantity')}, принято {details.get('acceptedQuantity')}, "
             f"в продаже {details.get('readyForSaleQuantity')}, на раскладке {details.get('unloadingQuantity')}",
             f"По акту корректировки: {details.get('correctedQuantity') or 0} · обезличено: "
             f"{details.get('depersonalizedQuantity') or 0} · расхождений: {details.get('discrepancies') or 0}"]
    if video:
        lines.append(f"Видео приёмки: {video}")
    lines += ["", "По товарам (заявлено → принято):"]
    for g in goods[:40]:
        q, a = _int(g.get("quantity")), g.get("acceptedQuantity")
        mark = " ❗" if a is not None and q > _int(a) else ""
        lines.append(f"• {g.get('vendorCode')} {g.get('techSize')} ({g.get('barcode')}): {q} → {a}"
                     + (f", по акту {g.get('correctedQuantity')}" if g.get("correctedQuantity") else "") + mark)
    entry = supply_entry(sid, details, goods, video)
    out = "\n".join(lines)
    if entry:
        out += "\n\n" + supply_appeal(entry)
    return out


def retry_after(headers, attempt: int) -> float:
    """Сколько ждать после 429: X-Ratelimit-Retry от WB, иначе по нарастающей; не больше 70 сек."""
    try:
        wait = float(headers.get("X-Ratelimit-Retry") or 0)
    except (TypeError, ValueError):
        wait = 0
    return min(max(wait, 10 * (attempt + 1)) + 1, 70)


async def _get(client: httpx.AsyncClient, url: str, headers: dict, params: dict):
    await asyncio.sleep(2.1)              # лимит «Поставок»: 30 запросов в минуту, интервал 2 сек
    for attempt in range(5):
        r = await client.get(url, headers=headers, params=params)
        if r.status_code != 429:
            break
        await asyncio.sleep(retry_after(r.headers, attempt))
    if r.status_code == 429:
        raise RuntimeError("WB ограничил частоту запросов к «Поставкам» — попробуйте через 5–10 минут")
    if r.status_code == 404:
        return None
    if r.status_code in (401, 403):
        raise PermissionError(f"HTTP {r.status_code}")
    if r.status_code != 200:
        raise RuntimeError(f"{url.rsplit('/', 2)[-2]}: HTTP {r.status_code} {r.text[:150]}")
    return r.json()


# ---------------------------------------------------------------- удержания за подмены
async def deductions(days: int) -> list[dict]:
    now = datetime.now(MSK)
    params = {"dateFrom": (now - timedelta(days=days)).strftime("%Y-%m-%dT00:00:00Z"),
              "dateTo": now.strftime("%Y-%m-%dT23:59:59Z"), "sort": "dtBonus", "order": "desc", "limit": 1000}
    errors = []
    async with httpx.AsyncClient(timeout=60) as client:
        for name in ANALYTICS_TOKENS:
            token = os.getenv(name, "").strip()
            if not token:
                continue
            r = await client.get(f"{ANALYTICS}/api/analytics/v1/deductions", params=params,
                                 headers={"Authorization": token})
            if r.status_code in (401, 403):
                errors.append(f"{name}: HTTP {r.status_code}")
                continue
            if r.status_code != 200:
                raise RuntimeError(f"удержания WB: HTTP {r.status_code} {r.text[:200]}")
            return [{"date": str(d.get("dtBonus") or "")[:10], "nm": str(d.get("nmId") or ""),
                     "type": d.get("bonusType") or "", "amount": float(d.get("bonusSumm") or 0),
                     "old": f"{d.get('oldVendorCode') or ''} {d.get('oldSize') or ''} {d.get('oldColor') or ''}".strip(),
                     "new": f"{d.get('newVendorCode') or ''} {d.get('newSize') or ''} {d.get('newColor') or ''}".strip(),
                     "shk": d.get("newShkId") or d.get("oldShkId") or "", "photos": d.get("photoUrls") or []}
                    for d in ((r.json() or {}).get("data") or {}).get("reports") or []]
    raise RuntimeError("нет токена с доступом «Аналитика» (" + ", ".join(errors or ["не задан"]) + ")")


# ---------------------------------------------------------------- уже выплачено
def paid(rows: list[dict]) -> dict[str, float]:
    out: dict[str, float] = {}
    for row in rows:
        name = str(row.get("supplierOperName") or row.get("sellerOperName") or row.get("docTypeName") or "")
        low = name.lower()
        if not any(w in low for w in PAID_WORDS) or any(w in low for w in PAID_SKIP):
            continue
        amount = float(row.get("forPay") or row.get("ppvzForPay") or 0) + float(row.get("additionalPayment") or 0)
        if amount:
            out[name] = out.get(name, 0.0) + amount
    return out


# ---------------------------------------------------------------- тексты
def supply_appeal(s: dict) -> str:
    items = "\n".join(f"- {r['article']} (nmID {r['nm']}), размер {r['size']}, баркод {r['barcode']}: "
                      f"заявлено {r['declared']}, принято {r['accepted']}, недостача {r['missing']} шт."
                      for r in s["rows"]) or f"- всего заявлено {s['declared']} шт., принято {s['accepted']} шт."
    items += f"\nИтого недостача: {s['missing']} шт."
    if s.get("depersonalized"):
        items += f" По данным WB обезличено {s['depersonalized']} шт. — прошу идентифицировать их как мой товар."
    return (f"Тема: Расхождение при приёмке поставки №{s['supply']}\n\n"
            f"Здравствуйте! Поставка №{s['supply']}" + (f" на склад {s['warehouse']}" if s["warehouse"] else "")
            + (f", принята {s['date']}" if s["date"] else "") + ". Принято меньше, чем отгружено:\n"
            f"{items}\n\nТовар был отгружен в полном объёме согласно поставке и упаковочному листу. Прошу провести "
            "проверку (видеофиксация приёмки, поиск товара на складе) и принять недостающий товар или "
            "компенсировать его стоимость согласно оферте. Готов предоставить документы и фото упаковки.")


def deduction_appeal(d: dict) -> str:
    return (f"Тема: Оспаривание удержания «{d['type']}» от {d['date']}\n\n"
            f"Здравствуйте! {d['date']} удержано {_rub(d['amount'])} по причине «{d['type']}», nmID {d['nm']}"
            + (f", ШК {d['shk']}" if d["shk"] else "") + ".\n"
            f"Ожидалось: {d['old'] or '—'}; по данным WB: {d['new'] or '—'}.\n"
            "С удержанием не согласен: товар отгружен в соответствии с карточкой. Прошу пересмотреть удержание "
            "и вернуть сумму. Прикладываю фото товара и маркировки.")


def summary(sup: list[dict] | str, ded: list[dict] | str, got: dict | str, costs: dict, days: int) -> str:
    lines = [f"💸 Что WB может быть должен — за {days} дн.", ""]
    if isinstance(sup, str):
        lines.append(f"📦 Поставки FBW: не проверил ({sup})")
    elif not sup:
        lines.append("📦 Поставки FBW: недостач при приёмке нет ✅")
    else:
        miss = sum(s["missing"] for s in sup)
        value = sum(r["missing"] * costs.get(r["nm"], 0) for s in sup for r in s["rows"])
        lines.append(f"📦 Недостача при приёмке: {miss} шт. в {len(sup)} поставках"
                     + (f" (≈{_rub(value)} по себестоимости)" if value else ""))
        for s in sup[:10]:
            lines.append(f"• №{s['supply']} {s['date']}: заявлено {s['declared']}, принято {s['accepted']}"
                         + (" — " + ", ".join(f"{r['article']} {r['size']} −{r['missing']}" for r in s["rows"][:6])
                            if s["rows"] else "")
                         + (f" · обезличено {s['depersonalized']}" if s["depersonalized"] else "")
                + (f" · видео приёмки: {s['video']}" if s["video"] else ""))
    lines.append("")
    if isinstance(ded, str):
        lines.append(f"🔁 Удержания за подмены: не проверил ({ded})")
    elif not ded:
        lines.append("🔁 Удержаний за подмены и неверные вложения нет ✅")
    else:
        lines.append(f"🔁 Удержания за подмены/вложения: {len(ded)} на {_rub(sum(d['amount'] for d in ded))} — "
                     "проверьте фото WB; с чем не согласны — оспорьте:")
        for d in ded[:10]:
            lines.append(f"• {d['date']} {d['type']}: {_rub(d['amount'])}, nmID {d['nm']} — ожидалось «{d['old']}», "
                         f"WB: «{d['new']}»" + (f" · фото: {d['photos'][0]}" if d["photos"] else ""))
    lines.append("")
    if isinstance(got, str):
        lines.append(f"💰 Уже выплачено: не проверил ({got})")
    elif got:
        lines.append(f"💰 WB уже выплатил компенсаций: {_rub(sum(got.values()))}")
        lines += [f"• {k}: {_rub(v)}" for k, v in sorted(got.items(), key=lambda kv: -kv[1])]
    else:
        lines.append("💰 Компенсаций от WB за период не было")
    if (not isinstance(sup, str) and sup) or (not isinstance(ded, str) and ded):
        lines += ["", "Ниже — готовые тексты обращений: ЛК → «Поддержка» → вставьте текст и приложите фото."]
    return "\n".join(lines)


async def collect(days: int) -> list[str]:
    import profit
    import risks

    async def safe(coro):
        try:
            return await coro
        except Exception as exc:
            log.warning("Compensation part failed: %r", exc)
            return str(exc)[:150] or type(exc).__name__

    today = datetime.now(MSK).date()
    sup, ded = await asyncio.gather(safe(supply_shortfalls(days)), safe(deductions(days)))
    rows = await safe(risks._finance_rows(today - timedelta(days=days), today - timedelta(days=1)))
    got = rows if isinstance(rows, str) else paid(rows)
    costs = dict(profit.product_costs())
    out = [summary(sup, ded, got, costs, days)]
    if not isinstance(sup, str):
        out += [supply_appeal(s) for s in sup[:5]]
    if not isinstance(ded, str):
        out += [deduction_appeal(d) for d in ded[:5]]
    return out


async def cmd_compensation(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not funnel_daily._is_admin(update):
        return
    if _busy:
        await update.message.reply_text("⏳ Уже проверяю, дождитесь")
        return
    days = 90
    chat_id = update.effective_chat.id
    if context.args and context.args[0].isdigit() and int(context.args[0]) > 100000:   # номер поставки
        sid = int(context.args[0])
        await update.message.reply_text(f"⏳ Смотрю поставку {sid} (если WB просит подождать — до пары минут)…")

        async def check():
            try:
                text = await supply_check(sid)
            except Exception as exc:
                log.exception("Supply check failed")
                text = f"❌ Поставка {sid}: {str(exc)[:300]}"
            for i in range(0, len(text), 3900):
                await context.bot.send_message(chat_id, text[i:i + 3900], disable_web_page_preview=True)

        context.application.create_task(check())
        return
    if context.args and context.args[0].isdigit():
        days = max(7, min(int(context.args[0]), 365))
    await update.message.reply_text(f"⏳ Проверяю поставки, удержания и отчёт WB за {days} дн. (1–3 минуты)…")

    async def job():
        global _busy
        _busy = True
        try:
            for text in await collect(days):
                for i in range(0, len(text), 3900):
                    await context.bot.send_message(chat_id, text[i:i + 3900], disable_web_page_preview=True)
        except Exception as exc:
            log.exception("Compensation failed")
            await context.bot.send_message(chat_id, f"❌ Компенсации: {str(exc)[:300]}")
        finally:
            _busy = False

    context.application.create_task(job())


def register(app: Application) -> None:
    app.add_handler(CommandHandler("compensation", cmd_compensation))

