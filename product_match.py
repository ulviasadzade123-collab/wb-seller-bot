"""
Тот же ли это товар — по самому товару на фото, а не по пикселям фото.

Claude (зрение) смотрит на фото своего товара и фото кандидатов (фон, ракурс, модель, надписи
могут отличаться) и решает, тот же ли это товар: та же модель, форма, детали, принт, цвет.
Нужен ANTHROPIC_API_KEY в Railway Variables; без него rival_finder сравнивает по pHash.

Настройки (необязательно):
  RIVAL_AI_MODEL=claude-opus-5-5   модель
  RIVAL_AI_MIN_CONF=85             с какой уверенности (0–100) считать «тот же товар»
"""
from __future__ import annotations

import asyncio
import base64
import io
import json
import logging
import os
import re

from PIL import Image

log = logging.getLogger(__name__)

MODEL = os.getenv("RIVAL_AI_MODEL", "claude-opus-5-5").strip() or "claude-opus-5-5"
MIN_CONF = int(os.getenv("RIVAL_AI_MIN_CONF", "85") or 85)
BATCH = 8                # кандидатов в одном запросе
MAX_SIDE = 640           # фото уменьшаем — товар видно, токенов меньше
_sem = asyncio.Semaphore(3)
_client = None

PROMPT = """Ты проверяешь товары на Wildberries. Первые фото (OWN) — мой товар. Дальше — кандидаты, каждый со своим id.

Для каждого кандидата реши: это ТОЧНО ТОТ ЖЕ товар, что мой (та же модель с фабрики), или нет.
Считай одинаковым, только если совпадает сам товар: форма и крой, все детали (застёжки, швы, подошва, \
фурнитура, карманы, логотипы на изделии), принт/рисунок, материал и цвет.
Не обращай внимания на отличия фото: фон, ракурс, свет, модель/манекен, обрезка, надписи и плашки поверх фото, \
инфографика, водяные знаки.
Если товар просто похож (тот же тип, но другие детали, другой цвет или другой принт) — это НЕ тот же товар.
Если по фото нельзя уверенно сказать — same=false.

Для каждого кандидата верни: id, same (true/false), confidence 0–100 (уверенность в своём ответе), \
reason — 3–8 слов по-русски (что совпало или чем отличается)."""

SCHEMA = {
    "type": "object",
    "properties": {
        "results": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "id": {"type": "string"},
                    "same": {"type": "boolean"},
                    "confidence": {"type": "integer"},
                    "reason": {"type": "string"},
                },
                "required": ["id", "same", "confidence", "reason"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["results"],
    "additionalProperties": False,
}


_KEY_RE = re.compile(r"sk-ant-[A-Za-z0-9_\-]+")


def api_key() -> str:
    """Ключ из ANTHROPIC_API_KEY; если туда вставили целую команду curl — берём из неё только sk-ant-…"""
    raw = os.getenv("ANTHROPIC_API_KEY", "").strip()
    found = _KEY_RE.search(raw)
    return found.group(0) if found else raw


def key_problem() -> str:
    """Что не так со значением ANTHROPIC_API_KEY (пусто — всё в порядке)."""
    raw = os.getenv("ANTHROPIC_API_KEY", "").strip()
    if raw and not raw.startswith("sk-ant-"):
        return ("в ANTHROPIC_API_KEY лишний текст — должно быть только sk-ant-… "
                "(бот взял ключ из текста, но исправьте значение в Railway)" if _KEY_RE.search(raw)
                else "ANTHROPIC_API_KEY должен начинаться с sk-ant-")
    return ""


def _redact(text: str) -> str:
    return _KEY_RE.sub("sk-ant-***", text)


def enabled() -> bool:
    return bool(api_key())


def _get_client():
    global _client
    if _client is None:
        import anthropic   # только когда ИИ включён
        # trust_env=False: прокси из переменных окружения (HTTP(S)_PROXY/ALL_PROXY — например, для WB)
        # не должны ломать связь с api.anthropic.com
        _client = anthropic.AsyncAnthropic(
            api_key=api_key(), max_retries=3, timeout=180, http_client=anthropic.DefaultAsyncHttpxClient(trust_env=False))
    return _client


def _image_block(data: bytes) -> dict | None:
    """Любое фото (webp/jpg/png) → JPEG ≤ MAX_SIDE в base64."""
    try:
        im = Image.open(io.BytesIO(data)).convert("RGB")
    except Exception:
        return None
    im.thumbnail((MAX_SIDE, MAX_SIDE))
    out = io.BytesIO()
    im.save(out, "JPEG", quality=85)
    return {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg",
                                        "data": base64.standard_b64encode(out.getvalue()).decode()}}


_fallbacks_ok = True   # если у аккаунта нет беты server-side fallback — шлём без неё


async def _create(messages: list[dict], output_config: dict, max_tokens: int = 16000, system: str | None = None):
    global _fallbacks_ok
    import anthropic
    client = _get_client()
    extra = {"system": system} if system else {}
    if _fallbacks_ok:
        try:
            return await client.beta.messages.create(
                model=MODEL, max_tokens=max_tokens, messages=messages, output_config=output_config,
                betas=["server-side-fallback-2026-07-01"], fallbacks="default", **extra)
        except anthropic.BadRequestError as exc:
            if "fallback" not in str(exc).lower() and "beta" not in str(exc).lower():
                raise
            log.warning("Server-side fallback unavailable, sending without it: %s", exc)
            _fallbacks_ok = False
    return await client.messages.create(model=MODEL, max_tokens=max_tokens, messages=messages,
                                        output_config=output_config, **extra)


def _connection_detail(exc: Exception) -> str:
    """Настоящая причина «Connection error»: первая причина в цепочке исключений + прокси из окружения."""
    cause, seen = exc.__cause__ or exc.__context__, 0
    while cause is not None and (cause.__cause__ or cause.__context__) and seen < 5:
        cause, seen = cause.__cause__ or cause.__context__, seen + 1
    detail = f"{type(cause).__name__}: {_redact(str(cause))[:150]}" if cause else "без подробностей"
    proxies = [n for n in ("HTTPS_PROXY", "HTTP_PROXY", "ALL_PROXY", "https_proxy", "http_proxy", "all_proxy")
               if os.getenv(n)]
    return (f"нет связи с api.anthropic.com ({detail})"
            + (f"; в Railway заданы прокси-переменные: {', '.join(proxies)}" if proxies else ""))


def key_hint() -> str:
    """Какой ключ видит бот — без секрета: начало, последние 4 символа и длина (сверить с console.anthropic.com)."""
    key = api_key()
    if not key:
        return "ключ не задан"
    return f"{key[:12]}…{key[-4:]}, {len(key)} симв."


def _raw(exc: Exception) -> str:
    """Короткий ответ API: «HTTP 401: invalid x-api-key»."""
    status = getattr(exc, "status_code", None)
    body = getattr(exc, "body", None)
    message = ""
    if isinstance(body, dict):
        err = body.get("error") if isinstance(body.get("error"), dict) else body
        message = str(err.get("message") or err.get("type") or "")
    message = _redact(message or str(exc))[:150]
    return f"HTTP {status}: {message}" if status else message


def describe_error(exc: Exception) -> str:
    """Понятная причина ошибки API для сообщения в Telegram (по типу ошибки, а не по словам в тексте)."""
    import anthropic
    if isinstance(exc, anthropic.APIConnectionError):
        return _connection_detail(exc)
    raw = _raw(exc)
    low = raw.lower()
    if "credit balance" in low or "billing" in low:
        return f"на балансе Anthropic нет денег (console → Billing → пополнить) [{raw}]"
    if isinstance(exc, anthropic.AuthenticationError):
        return (f"Anthropic не принял ключ ANTHROPIC_API_KEY [{raw}]. Бот использует ключ {key_hint()} — "
                "сверьте последние 4 символа с console.anthropic.com → API Keys. Если ключ меняли в Railway — "
                "нажмите Deploy, иначе бот работает со старым")
    if isinstance(exc, anthropic.PermissionDeniedError):
        return f"у ключа нет доступа к модели или региону [{raw}]"
    if isinstance(exc, anthropic.NotFoundError):
        return f"модель {MODEL} недоступна для ключа — задайте RIVAL_AI_MODEL [{raw}]"
    if isinstance(exc, anthropic.RateLimitError):
        return f"превышен лимит запросов Anthropic — повторите позже [{raw}]"
    return raw[:200]


async def ping() -> str:
    """Короткая проверка ключа и модели. Возвращает «ok» или причину."""
    if not enabled():
        return "ANTHROPIC_API_KEY не задан"
    problem = key_problem()
    if problem and not _KEY_RE.search(os.getenv("ANTHROPIC_API_KEY", "")):
        return problem
    try:
        r = await _create([{"role": "user", "content": "Ответь одним словом: ok"}], {"effort": "low"}, 1024)
        return "ok" if r.stop_reason != "refusal" else "модель отказалась отвечать"
    except Exception as exc:
        log.exception("AI ping failed")
        return describe_error(exc)


async def _ask(own_blocks: list[dict], batch: list[tuple[str, list[dict]]]) -> dict[str, dict]:
    content: list[dict] = [{"type": "text", "text": "OWN — мой товар:"}, *own_blocks]
    for cid, blocks in batch:
        content += [{"type": "text", "text": f"Кандидат id={cid}:"}, *blocks]
    content.append({"type": "text", "text": PROMPT})
    async with _sem:
        response = await _create([{"role": "user", "content": content}],
                                 {"effort": "medium", "format": {"type": "json_schema", "schema": SCHEMA}})
    if response.stop_reason == "refusal":
        raise RuntimeError("ИИ отказался сравнивать фото")
    text = next((b.text for b in response.content if b.type == "text"), "")
    out = {}
    for item in json.loads(text).get("results") or []:
        out[str(item.get("id"))] = item
    return out


async def judge(own_images: list[bytes], candidates: list[tuple[str, list[bytes]]]) -> dict[str, dict]:
    """
    {id кандидата: {"same": bool, "confidence": int, "reason": str}}.
    same=True только при уверенности ≥ MIN_CONF. Кандидаты без фото пропускаются.
    """
    own_blocks = [b for b in (_image_block(x) for x in own_images[:3]) if b]
    if not own_blocks:
        raise RuntimeError("нет фото своего товара")
    prepared = []
    for cid, images in candidates:
        blocks = [b for b in (_image_block(x) for x in images[:2]) if b]
        if blocks:
            prepared.append((cid, blocks))
    batches = [prepared[i:i + BATCH] for i in range(0, len(prepared), BATCH)]
    results: dict[str, dict] = {}
    for part in await asyncio.gather(*(_ask(own_blocks, b) for b in batches)):
        results.update(part)
    for item in results.values():
        item["same"] = bool(item.get("same")) and int(item.get("confidence") or 0) >= MIN_CONF
    return results
