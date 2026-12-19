"""
Клиент статистики WB (statistics-api): заказы, продажи/выкупы.

Нужен токен с категорией «Статистика». Бот сам перебирает заданные токены и запоминает рабочий:
WB_API_TOKEN_ALL → WB_STATS_API_TOKEN → остальные уже настроенные.
Лимит методов /supplier/*: 1 запрос в минуту — на 429 ждём и повторяем.
"""
from __future__ import annotations

import asyncio
import os
from datetime import datetime
from zoneinfo import ZoneInfo

import httpx

BASE = "https://statistics-api.wildberries.ru/api/v1/supplier"
MSK = ZoneInfo("Europe/Moscow")   # время в статистике WB
TOKEN_VARS = ("WB_API_TOKEN_ALL", "WB_STATS_API_TOKEN", "WB_SEO_API_TOKEN", "WB_FINANCE_TOKEN",
              "WB_API_TOKEN", "WB_FBS_API_TOKEN", "WB_CONTENT_API_TOKEN")
_token_var: str | None = None
_lock = asyncio.Lock()   # один запрос за раз — лимит общий на токен


async def get(method: str, since: datetime, flag: int = 0) -> list[dict]:
    """GET /supplier/<method>?dateFrom=since&flag=… с подбором токена."""
    global _token_var
    names = ([_token_var] if _token_var else []) + [n for n in TOKEN_VARS if n != _token_var]
    params = {"dateFrom": since.astimezone(MSK).strftime("%Y-%m-%dT%H:%M:%S"), "flag": flag}
    errors = []
    async with _lock, httpx.AsyncClient(timeout=90) as client:
        for name in names:
            token = os.getenv(name, "").strip()
            if not token:
                continue
            for _ in range(3):
                r = await client.get(f"{BASE}/{method}", params=params, headers={"Authorization": token})
                if r.status_code != 429:
                    break
                await asyncio.sleep(61)
            if r.status_code == 200:
                _token_var = name
                return r.json() or []
            errors.append(f"{name}: HTTP {r.status_code}")
    raise RuntimeError("нет токена с доступом «Статистика» (" + ", ".join(errors) + ")")


def parse_time(value) -> datetime | None:
    """'2026-10-16T18:05:12' (МСК) → aware datetime."""
    try:
        return datetime.fromisoformat(str(value)[:19]).replace(tzinfo=MSK)
    except ValueError:
        return None
