"""
Товары с камеры: «Запомнить товар» (кадры с камеры ноутбука → папка бота) и «Что это?» (Claude сравнивает кадр
с запомненными товарами и фото карточек WB и называет артикул). Используется на странице планёрки (/meet).

Кадры: {BOT_DATA_DIR}/product_shots/<nmID>/<время>.jpg, не больше SHOTS_PER_ITEM на товар (старые удаляются).
"""
from __future__ import annotations

import asyncio
import base64
import io
import json
import logging
import os
import re
import time

import httpx
from PIL import Image

import product_match
from storage import DATA_DIR

log = logging.getLogger(__name__)

SHOTS_DIR = os.path.join(DATA_DIR, "product_shots")
SHOTS_PER_ITEM = 8
SHOT_SIDE = 800          # хранение
REF_SIDE = 320           # эталоны в запросе — маленькие, чтобы было дёшево
MAX_REFS = 40            # картинок-эталонов в одном запросе
MAX_IMAGE_BYTES = 4 * 1024 * 1024

ID_SCHEMA = {
    "type": "object",
    "properties": {
        "found": {"type": "boolean"},
        "nm": {"type": "string"},
        "article": {"type": "string"},
        "confidence": {"type": "string", "enum": ["high", "medium", "low"]},
        "alternatives": {"type": "array", "items": {"type": "string"}},
        "note": {"type": "string"},
    },
    "required": ["found", "nm", "article", "confidence", "alternatives", "note"],
    "additionalProperties": False,
}
SAME_SCHEMA = {
    "type": "object",
    "properties": {"same": {"type": "boolean"}, "comment": {"type": "string"}},
    "required": ["same", "comment"], "additionalProperties": False,
}


# ---------------------------------------------------------------- картинки
def decode_image(data_url: str) -> bytes:
    """data:image/jpeg;base64,… (или голый base64) → JPEG ≤ SHOT_SIDE. ValueError, если это не картинка."""
    raw = re.sub(r"^data:image/[a-z+]+;base64,", "", str(data_url or "").strip())
    try:
        data = base64.b64decode(raw, validate=True)
    except ValueError:
        raise ValueError("кадр не прочитался")
    if not data or len(data) > MAX_IMAGE_BYTES:
        raise ValueError("пустой или слишком большой кадр")
    return to_jpeg(data, SHOT_SIDE)


def to_jpeg(data: bytes, side: int) -> bytes:
    try:
        im = Image.open(io.BytesIO(data)).convert("RGB")
    except Exception:
        raise ValueError("это не картинка")
    im.thumbnail((side, side))
    out = io.BytesIO()
    im.save(out, "JPEG", quality=85)
    return out.getvalue()


def _block(jpeg: bytes) -> dict:
    return {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg",
                                        "data": base64.standard_b64encode(jpeg).decode()}}


# ---------------------------------------------------------------- хранилище
def _dir(nm) -> str:
    return os.path.join(SHOTS_DIR, re.sub(r"\D", "", str(nm)) or "0")


def save_shots(nm, shots: list[bytes], now: float | None = None) -> int:
    d = _dir(nm)
    os.makedirs(d, exist_ok=True)
    stamp = int((now or time.time()) * 1000)
    for i, jpeg in enumerate(shots):
        with open(os.path.join(d, f"{stamp + i}.jpg"), "wb") as f:
            f.write(jpeg)
    files = sorted(os.listdir(d))
    for old in files[:-SHOTS_PER_ITEM]:
        os.remove(os.path.join(d, old))
    return min(len(files), SHOTS_PER_ITEM)


def remembered() -> dict[str, list[str]]:
    """{nmID: [пути к кадрам, новые последними]}"""
    out = {}
    if not os.path.isdir(SHOTS_DIR):
        return out
    for nm in os.listdir(SHOTS_DIR):
        d = os.path.join(SHOTS_DIR, nm)
        files = sorted(f for f in os.listdir(d) if f.endswith(".jpg")) if os.path.isdir(d) else []
        if files:
            out[nm] = [os.path.join(d, f) for f in files]
    return out


def forget(nm) -> None:
    d = _dir(nm)
    if os.path.isdir(d):
        for f in os.listdir(d):
            os.remove(os.path.join(d, f))
        os.rmdir(d)


# ---------------------------------------------------------------- WB
async def _cards() -> list[dict]:
    import photo_audit
    return await photo_audit._wb.get_all_cards()


def _thumb_url(card: dict) -> str | None:
    import photo_audit
    photos = card.get("photos") or []
    return photo_audit._photo_url(photos[0], "c246x328", "tm", "big") if photos else None


async def _download(urls: list[str]) -> list[bytes | None]:
    sem = asyncio.Semaphore(8)

    async def one(client, url):
        if not url:
            return None
        async with sem:
            try:
                r = await client.get(url)
                return to_jpeg(r.content, REF_SIDE) if r.status_code == 200 else None
            except Exception:
                return None
    async with httpx.AsyncClient(timeout=20, follow_redirects=True) as client:
        return await asyncio.gather(*(one(client, u) for u in urls))


async def _json_call(content: list[dict], schema: dict) -> dict:
    response = await product_match._create(
        [{"role": "user", "content": content}],
        {"effort": "low", "format": {"type": "json_schema", "schema": schema}}, 3000)
    if response.stop_reason == "refusal":
        raise RuntimeError("Claude отказался разбирать кадр")
    raw = next((b.text for b in response.content if b.type == "text"), "")
    return json.loads(raw)


# ---------------------------------------------------------------- запомнить
async def remember(article: str, images: list[str]) -> dict:
    import dims
    if not images:
        raise ValueError("нет кадров с камеры")
    shots = [decode_image(i) for i in images[:6]]
    cards = await _cards()
    found, _ = dims.match_cards(cards, [str(article).strip()])
    if len(found) != 1:
        raise ValueError(f"карточка «{article}» не найдена — назовите артикул продавца или nmID" if not found
                         else f"по «{article}» несколько карточек — уточните артикул")
    card = found[0]
    check = None
    url = _thumb_url(card)
    if url and product_match.enabled():
        ref = (await _download([url]))[0]
        if ref:
            try:
                check = await _json_call([
                    {"type": "text", "text": "Фото товара из карточки Wildberries:"}, _block(ref),
                    {"type": "text", "text": "Кадр с камеры продавца:"}, _block(to_jpeg(shots[0], REF_SIDE * 2)),
                    {"type": "text", "text": "Это одна и та же модель товара (цвет тоже)? Ответь по-русски, коротко."}],
                    SAME_SCHEMA)
            except Exception as exc:
                log.warning("Remember check failed: %r", exc)
    count = save_shots(card["nmID"], shots)
    return {"nm": str(card["nmID"]), "article": card.get("vendorCode"), "title": card.get("title"),
            "saved": len(shots), "total": count, "check": check}


# ---------------------------------------------------------------- узнать
def choose_refs(cards: list[dict], known: dict[str, list[str]], limit: int = MAX_REFS) -> list[tuple[dict, str]]:
    """Эталоны: сначала запомненные товары (последний кадр, у самых свежих — два), потом фото карточек."""
    by_nm = {str(c.get("nmID")): c for c in cards}
    refs: list[tuple[dict, str]] = []
    order = sorted(known, key=lambda nm: os.path.basename(known[nm][-1]), reverse=True)
    for nm in order:
        if nm in by_nm:
            refs.append((by_nm[nm], "camera:" + known[nm][-1]))
    for nm in order[:max(0, limit - len(refs)) // 3]:
        if nm in by_nm and len(known[nm]) > 1:
            refs.append((by_nm[nm], "camera:" + known[nm][0]))
    for c in cards:
        if len(refs) >= limit:
            break
        url = _thumb_url(c)
        if url and str(c.get("nmID")) not in known:
            refs.append((c, "wb:" + url))
    return refs[:limit]


async def identify(image: str) -> dict:
    if not product_match.enabled():
        raise RuntimeError("ИИ выключен: нет ANTHROPIC_API_KEY")
    shot = decode_image(image)
    cards = await _cards()
    refs = choose_refs(cards, remembered())
    wb = await _download([src[3:] for _, src in refs if src.startswith("wb:")])
    wb_iter = iter(wb)
    content: list[dict] = [{"type": "text", "text": "Кадр с камеры продавца — какой это товар магазина?"},
                           _block(shot)]
    n = 0
    for card, src in refs:
        if src.startswith("camera:"):
            try:
                with open(src[7:], "rb") as f:
                    jpeg = to_jpeg(f.read(), REF_SIDE)
            except (OSError, ValueError):
                continue
            kind = "запомненный кадр с камеры"
        else:
            jpeg = next(wb_iter)
            if not jpeg:
                continue
            kind = "фото из карточки WB"
        n += 1
        content += [{"type": "text", "text": f"Эталон {n}: артикул {card.get('vendorCode')}, nm {card.get('nmID')}, "
                                             f"«{card.get('title') or ''}» ({kind})"}, _block(jpeg)]
    listed = "; ".join(f"{c.get('vendorCode')} (nm {c.get('nmID')}): {c.get('title') or ''}" for c in cards)[:12000]
    content.append({"type": "text", "text": (
        "Найди эталон, на котором та же модель и тот же цвет. Если уверенного совпадения нет — found=false. "
        "Похожие карточки (тот же товар, другая карточка или распродажа) перечисли в alternatives как артикулы. "
        "note — одно короткое предложение по-русски. Все артикулы магазина: " + listed)})
    res = await _json_call(content, ID_SCHEMA)
    by_nm = {str(c.get("nmID")): c for c in cards}
    card = by_nm.get(str(res.get("nm") or "").strip())
    if not card:
        card = next((c for c in cards if str(c.get("vendorCode") or "").casefold()
                     == str(res.get("article") or "").strip().casefold()), None)
    found = bool(res.get("found")) and card is not None
    return {"found": found, "nm": str(card["nmID"]) if found else "",
            "article": card.get("vendorCode") if found else "", "title": card.get("title") if found else "",
            "confidence": res.get("confidence"), "alternatives": res.get("alternatives") or [],
            "note": res.get("note") or "", "references": n}
