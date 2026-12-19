"""
Голосовые версии отчётов (русский язык).

Текст отчёта превращается в разговорный (без эмодзи, ссылок, HTML и длинных nmId; ▲/▼ → рост/падение,
даты → «16 октября», ₽ → рублей), озвучивается бесплатным синтезом Microsoft Edge (пакет edge-tts)
и приходит в Telegram голосовым сообщением после текстового отчёта.

Настройки (env): VOICE_NAME (по умолчанию ru-RU-SvetlanaNeural; мужской — ru-RU-DmitryNeural),
VOICE_RATE (например +10%), VOICE_GREETING — обращение в начале (по умолчанию «Докладываю генеральному директору.»). Команда /voice on|off включает/выключает голос.
Если синтез недоступен, текстовые отчёты приходят как обычно — ошибка только пишется в лог.
"""
from __future__ import annotations

import asyncio
import io
import logging
import os
import re

from telegram import InputFile, Update
from telegram.ext import Application, CommandHandler, ContextTypes

from storage import DATA_DIR

log = logging.getLogger(__name__)

VOICE_NAME = os.getenv("VOICE_NAME", "ru-RU-SvetlanaNeural").strip()
VOICE_RATE = os.getenv("VOICE_RATE", "+5%").strip()
# Обращение в начале каждого голосового сообщения (пусто — без обращения).
VOICE_GREETING = os.getenv("VOICE_GREETING", "Докладываю генеральному директору.").strip()
MAX_CHARS = 2500            # ~3 минуты речи
OFF_FLAG = os.path.join(DATA_DIR, "voice_off")

_MONTHS = ["января", "февраля", "марта", "апреля", "мая", "июня", "июля", "августа",
           "сентября", "октября", "ноября", "декабря"]
_EMOJI = re.compile("[\U0001F000-\U0001FAFF☀-➿⬀-⯿️‍←-⇿⌀-⏿]")


def enabled() -> bool:
    return not os.path.exists(OFF_FLAG)


def set_enabled(on: bool) -> None:
    if on and os.path.exists(OFF_FLAG):
        os.remove(OFF_FLAG)
    elif not on:
        open(OFF_FLAG, "w").close()


def _date(day: str, month: str) -> str:
    return f"{int(day)} {_MONTHS[int(month) - 1]}"


def _stars(n: int) -> str:
    return "звезда" if n == 1 else "звезды" if n in (2, 3, 4) else "звёзд"


# Подписи отчёта о конкурентах (он на азербайджанском) — для русского голоса.
_AZ_RU = [("Rəqib yoxlaması", "Проверка конкурентов"), ("Dəyişiklik yoxdur", "Изменений нет"),
          ("ilk snapshot", "первая проверка"), ("Rəy sayı", "Отзывов"), ("Qiymət", "Цена"),
          ("Reytinq", "Рейтинг"), ("Satıcı", "Продавец"), ("Stok", "Наличие"),
          ("kart tapılmadı və ya cavab tanınmadı", "карточка не найдена"), (" rəy ", " отзывов ")]


def to_speech(text: str) -> str:
    """Текст отчёта → текст для озвучки."""
    t = re.sub(r"<[^>]+>", "", text or "")                       # HTML
    for az, ru in _AZ_RU:
        t = t.replace(az, ru)
    t = re.sub(r"\b(var|yox)\b", lambda m: "есть" if m.group(1) == "var" else "нет", t)
    t = re.sub(r"(\d{4}-\d{2}-\d{2})\s*[—–-]\s*(\d{4}-\d{2}-\d{2})", r"с \1 по \2", t)
    t = re.sub(r"https?://\S+", "", t)                            # ссылки
    lines = []
    for line in t.splitlines():
        line = line.strip()
        if not line or re.search(r"(^|\s)/[a-z_]+", line):       # подсказки с командами
            continue
        line = re.sub(r"(⭐+)\s*[—-]\s*(\d+)",
                      lambda m: f"{len(m.group(1))} {_stars(len(m.group(1)))}: {m.group(2)}", line)
        line = re.sub(r"(?<=\d) (?=\d{3}\b)", "", line)            # 1 295 → 1295
        line = re.sub(r"(\d)[.,]0+\b", r"\1", line)                # 250000,00 → 250000
        line = re.sub(r"\b(\d{4})-(\d{2})-(\d{2})\b", lambda m: _date(m.group(3), m.group(2)), line)
        line = re.sub(r"\b([0-3]?\d)\.(0[1-9]|1[0-2])(?:\.(\d{4}))?\b(?![.,]\d)",
                      lambda m: _date(m.group(1), m.group(2)), line)
        line = re.sub(r"▲\s*(\d+(?:[.,]\d+)?)%", r" рост на \1 процентов", line)
        line = re.sub(r"▼\s*(\d+(?:[.,]\d+)?)%", r" падение на \1 процентов", line)
        line = re.sub(r"=\s*0%", " без изменений", line)
        line = re.sub(r"👁\s*(?=\d)", "просмотры ", line)
        line = re.sub(r"🛒\s*(?=\d)", "в корзине ", line)
        line = re.sub(r"📦\s*(?=\d)", "заказы ", line)
        line = re.sub(r"\(?\bnmId\s*\d+\)?", "", line, flags=re.I)
        line = re.sub(r"\(\d{6,}\)|\b\d{7,}\b", "", line)          # длинные nmId
        line = re.sub(r"\bnmId\b", "товаров", line, flags=re.I)
        line = line.replace(" / ", ", ")
        if line.count("→") == 1:                                   # было → стало
            line = re.sub(r"\s*([^:,\s][^:,]*?)\s*→\s*(.+)$", r" было \1, стало \2", line)
        line = line.replace("→", ", ").replace("·", ",").replace("|", ",").replace("—", ",")
        line = line.replace("%", " процентов").replace("₽", " рублей")
        line = re.sub(r"\bср\.", "в среднем", line)
        line = re.sub(r"\bшт\.", "штук", line)
        line = re.sub(r"\bдн\.", "дней", line)
        line = re.sub(r"(\d)\.(\d)", r"\1,\2", line)              # 15.3 → 15,3
        line = _EMOJI.sub(" ", line).replace("•", "").replace("★", "")
        line = re.sub(r"\s+", " ", line).strip(" ,:;-")
        if line:
            lines.append(line if line[-1] in ".!?:" else line + ".")
    speech = " ".join(lines)
    if len(speech) > MAX_CHARS:
        cut = speech.rfind(". ", 0, MAX_CHARS)
        speech = speech[:cut + 1 if cut > 0 else MAX_CHARS] + " Подробности — в текстовом отчёте."
    return speech


YANDEX_TTS_KEY = os.getenv("YANDEX_TTS_API_KEY", "").strip()
YANDEX_FOLDER_ID = os.getenv("YANDEX_FOLDER_ID", "").strip()
YANDEX_VOICE = os.getenv("YANDEX_TTS_VOICE", "alena").strip()


async def _yandex(speech: str) -> bytes:
    """Yandex SpeechKit (самый естественный русский голос). Нужен YANDEX_TTS_API_KEY."""
    if not YANDEX_TTS_KEY:
        raise RuntimeError("YANDEX_TTS_API_KEY не задан")
    import httpx
    audio = bytearray()
    async with httpx.AsyncClient(timeout=60) as client:
        for part in _chunks(speech, 4500):           # лимит запроса — 5000 символов
            data = {"text": part, "lang": "ru-RU", "voice": YANDEX_VOICE, "format": "oggopus"}
            if YANDEX_VOICE in ("alena", "jane", "filipp", "ermil", "madirus", "omazh", "zahar"):
                data["emotion"] = "good" if YANDEX_VOICE in ("alena", "jane", "ermil") else "neutral"
            if YANDEX_FOLDER_ID:
                data["folderId"] = YANDEX_FOLDER_ID
            r = await client.post("https://tts.api.cloud.yandex.net/speech/v1/tts:synthesize",
                                  headers={"Authorization": f"Api-Key {YANDEX_TTS_KEY}"}, data=data)
            if r.status_code != 200:
                raise RuntimeError(f"HTTP {r.status_code}: {r.text[:200]}")
            audio.extend(r.content)
    return bytes(audio)


def _chunks(text: str, size: int) -> list[str]:
    parts, cur = [], ""
    for sentence in re.split(r"(?<=[.!?])\s+", text):
        if cur and len(cur) + len(sentence) + 1 > size:
            parts.append(cur)
            cur = ""
        cur = f"{cur} {sentence}".strip()
    return parts + ([cur] if cur else [])


async def _edge(speech: str) -> bytes:
    import edge_tts  # импорт здесь: без пакета бот всё равно запускается
    audio = bytearray()
    async for chunk in edge_tts.Communicate(speech, VOICE_NAME, rate=VOICE_RATE).stream():
        if chunk.get("type") == "audio":
            audio.extend(chunk["data"])
    if not audio:
        raise RuntimeError("пустой звук")
    return bytes(audio)


async def _google(speech: str) -> bytes:
    from gtts import gTTS

    def run() -> bytes:
        buf = io.BytesIO()
        gTTS(speech, lang="ru").write_to_fp(buf)
        return buf.getvalue()
    audio = await asyncio.to_thread(run)
    if not audio:
        raise RuntimeError("пустой звук")
    return audio


_last_errors: list[str] = []   # почему предыдущие движки не сработали (для /voice test)


async def synthesize(speech: str) -> tuple[bytes, str]:
    """Yandex (если есть ключ) → Microsoft Edge → Google. Возвращает (звук, название движка)."""
    errors = []
    engines = ([("Yandex", _yandex)] if YANDEX_TTS_KEY else []) + [("Microsoft", _edge), ("Google", _google)]
    for name, engine in engines:
        try:
            audio = await engine(speech)
            _last_errors[:] = errors
            return audio, name
        except Exception as exc:
            log.warning("TTS %s failed: %r", name, exc)
            errors.append(f"{name}: {type(exc).__name__}: {str(exc)[:150]}")
    _last_errors[:] = errors
    raise RuntimeError("; ".join(errors))


async def _deliver(bot, chat_id: int, audio: bytes, caption: str | None, filename: str = "report.mp3") -> None:
    """Голосовое сообщение; если Telegram его не принимает — аудиофайл."""
    try:
        await bot.send_voice(chat_id, InputFile(io.BytesIO(audio), filename=filename), caption=caption)
    except Exception as exc:
        log.warning("send_voice failed (%r), sending as audio", exc)
        await bot.send_audio(chat_id, InputFile(io.BytesIO(audio), filename=filename),
                             title="Отчёт", caption=caption)


async def send_voice(bot, chat_id: int, text: str, raise_errors: bool = False, caption: str | None = None) -> None:
    if not chat_id or (not enabled() and not raise_errors):
        return
    try:
        speech = to_speech(text)
        if not speech:
            return
        if VOICE_GREETING:
            speech = f"{VOICE_GREETING} {speech}"
        audio, engine = await synthesize(speech)
        await _deliver(bot, chat_id, audio, caption.format(engine=engine) if caption else None,
                       "report.ogg" if engine == "Yandex" else "report.mp3")
    except Exception:
        log.exception("Voice report failed")
        if raise_errors:
            raise


def schedule(bot, chat_id: int, text: str) -> None:
    """Голос — в фоне, чтобы не задерживать текстовый отчёт."""
    try:
        asyncio.get_running_loop().create_task(send_voice(bot, chat_id, text))
    except RuntimeError:
        pass


def _admin_id() -> int:
    try:
        return int(os.getenv("TELEGRAM_ADMIN_ID", "0") or 0)
    except ValueError:
        return 0


async def cmd_voice(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.effective_user or update.effective_user.id != _admin_id():
        return
    arg = (context.args[0].lower() if context.args else "")
    if arg in ("on", "вкл", "1"):
        set_enabled(True)
    elif arg in ("off", "выкл", "0"):
        set_enabled(False)
    elif arg in ("test", "тест"):
        msg = await update.message.reply_text("⏳ Синтезирую голос...")
        try:
            await send_voice(context.bot, _admin_id(), "🔊 Проверка голоса. Заказали: 15 ▲20% · вчера 12.",
                             raise_errors=True, caption="🔊 Голос: {engine}")
            note = "\n".join(f"• {e}" for e in _last_errors)
            await msg.edit_text("✅ Голос работает." + (f"\nНе сработали раньше:\n{note}" if note else ""))
        except Exception as exc:
            await msg.edit_text(f"❌ Голос не работает:\n{str(exc)[:900]}")
        return
    state = "включены" if enabled() else "выключены"
    await update.message.reply_text(f"🔊 Голосовые отчёты {state}.\n/voice on · /voice off · /voice test")


def register(app: Application) -> None:
    app.add_handler(CommandHandler("voice", cmd_voice))
