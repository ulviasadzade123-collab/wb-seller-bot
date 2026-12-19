from __future__ import annotations

import asyncio
import os
import time
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any

import httpx

FINANCE_BASE_URL = "https://finance-api.wildberries.ru"
# WB: 1 запрос в минуту на продавца (общий для всех его токенов) — запросы бота идут по очереди.
MIN_GAP = 61
RATE_LIMIT_RETRIES = 3
_lock = asyncio.Lock()
_last_call = 0.0


class WBFinanceError(RuntimeError):
    pass


def money(value: Any) -> Decimal:
    """Safely convert WB money values to Decimal."""
    if value in (None, ""):
        return Decimal("0")
    try:
        return Decimal(str(value).replace(",", "."))
    except (InvalidOperation, ValueError, TypeError):
        return Decimal("0")


class WBFinanceClient:
    def __init__(self, token: str | None = None):
        self.token = (token or os.getenv("WB_FINANCE_TOKEN", "")).strip()
        if not self.token:
            raise WBFinanceError(
                "WB_FINANCE_TOKEN не указан в Railway Variables"
            )

        self.headers = {
            "Authorization": self.token,
            "Content-Type": "application/json",
        }

    @staticmethod
    def _date_string(value: str | date | datetime) -> str:
        if isinstance(value, datetime):
            return value.isoformat()
        if isinstance(value, date):
            return value.isoformat()
        return str(value)

    async def _post(self, path: str, payload: dict[str, Any]) -> Any:
        async with _lock:
            return await self._post_locked(path, payload)

    async def _post_locked(self, path: str, payload: dict[str, Any]) -> Any:
        global _last_call
        last_error: Exception | None = None
        attempt = limited = 0

        while attempt < 2:
            wait = _last_call + MIN_GAP - time.monotonic()
            if wait > 0:
                await asyncio.sleep(wait)
            try:
                async with httpx.AsyncClient(timeout=180) as client:
                    response = await client.post(
                        FINANCE_BASE_URL + path,
                        headers=self.headers,
                        json=payload,
                    )
                _last_call = time.monotonic()

                if response.status_code == 204:
                    return []

                if response.status_code == 429:
                    limited += 1
                    if limited <= RATE_LIMIT_RETRIES:
                        retry = response.headers.get("X-Ratelimit-Retry") or response.headers.get("Retry-After")
                        try:
                            delay = max(1.0, min(float(retry), 120.0))
                        except (TypeError, ValueError):
                            delay = MIN_GAP
                        _last_call = time.monotonic() - MIN_GAP + delay
                        continue
                    raise WBFinanceError(
                        "WB Finance API: слишком много запросов. "
                        "Повторите позже."
                    )

                if response.status_code != 200:
                    raise WBFinanceError(
                        f"WB Finance API HTTP {response.status_code}: "
                        f"{response.text[:500]}"
                    )

                return response.json()

            except (httpx.TimeoutException, httpx.NetworkError) as exc:
                last_error = exc
                attempt += 1
                if attempt < 2:
                    await asyncio.sleep(2)
                    continue

        raise WBFinanceError(
            f"Ошибка соединения с WB Finance API: {last_error}"
        )

    async def get_sales_report(
        self,
        date_from: str | date | datetime,
        date_to: str | date | datetime,
        page_size: int = 100000,
        period: str | None = None,
    ) -> list[dict[str, Any]]:
        """
        Get detailed WB realization report for a period.

        Pagination uses limit/offset. WB Finance API permits only one
        request per minute, therefore the pause is used only if another
        page is actually required.
        """
        page_size = max(1, min(100000, int(page_size)))
        start = self._date_string(date_from)
        end = self._date_string(date_to)

        result: list[dict[str, Any]] = []
        offset = 0

        while True:
            payload = {
                "dateFrom": start,
                "dateTo": end,
                "limit": page_size,
                "offset": offset,
            }
            if period:   # "daily" — ежедневные отчёты (по умолчанию WB отдаёт еженедельные)
                payload["period"] = period

            data = await self._post(
                "/api/finance/v1/sales-reports/detailed",
                payload,
            )

            if not data:
                break

            if not isinstance(data, list):
                raise WBFinanceError(
                    "WB Finance API вернул неизвестный формат данных"
                )

            rows = [row for row in data if isinstance(row, dict)]
            result.extend(rows)

            if len(rows) < page_size:
                break

            offset += len(rows)   # пауза между страницами — в _post (MIN_GAP)

        return result

    async def test_connection(self) -> bool:
        """
        One-request token/API test.

        IMPORTANT: this deliberately does not call get_sales_report(),
        so /finance_test never enters pagination or a 61-second wait.
        A 200 or 204 response means the finance token was accepted.
        """
        payload = {
            "dateFrom": "2026-01-01",
            "dateTo": "2026-01-01",
            "limit": 1,
            "offset": 0,
        }

        data = await self._post(
            "/api/finance/v1/sales-reports/detailed",
            payload,
        )

        return isinstance(data, list)


def inspect_report(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """
    Show which fields WB actually returns without making financial assumptions.
    """
    if not rows:
        return {
            "rows": 0,
            "fields": [],
            "sample": {},
        }

    first = rows[0]
    return {
        "rows": len(rows),
        "fields": sorted(first.keys()),
        "sample": first,
    }
