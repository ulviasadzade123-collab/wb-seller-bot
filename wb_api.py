from __future__ import annotations
import asyncio
import time
import httpx

FEEDBACKS_BASE_URL = "https://feedbacks-api.wildberries.ru"
MARKETPLACE_BASE_URL = "https://marketplace-api.wildberries.ru"
CONTENT_BASE_URL = "https://content-api.wildberries.ru"

class WBAPIError(RuntimeError):
    pass

class WBClient:
    def __init__(self, token: str, marketplace_token: str = "", content_token: str = ""):
        self.feedback_headers = {"Authorization": token}
        self.marketplace_headers = {"Authorization": marketplace_token or token}
        self.content_headers = {"Authorization": content_token or marketplace_token or token}

    async def _request(self, method: str, path: str, *, base_url=FEEDBACKS_BASE_URL, **kwargs):
        headers = {
            MARKETPLACE_BASE_URL: self.marketplace_headers,
            CONTENT_BASE_URL: self.content_headers,
        }.get(base_url, self.feedback_headers)
        for attempt in range(2):
            try:
                async with httpx.AsyncClient(timeout=90) as client:
                    r = await client.request(method, base_url + path, headers=headers, **kwargs)
                break
            except (httpx.TimeoutException, httpx.NetworkError):
                if attempt:
                    raise
                await asyncio.sleep(1)
        if r.status_code not in (200, 201, 204):
            raise WBAPIError(f"WB API HTTP {r.status_code}: {r.text[:500]}")
        return None if r.status_code == 204 else r.json()

    async def get_unanswered_reviews(self, take=50, skip=0):
        data = await self._request("GET", "/api/v1/feedbacks", params={
            "isAnswered": "false", "take": take, "skip": skip, "order": "dateDesc"
        })
        return ((data or {}).get("data") or {}).get("feedbacks") or []

    async def get_unanswered_questions(self, take=50, skip=0):
        data = await self._request("GET", "/api/v1/questions", params={
            "isAnswered": "false", "take": take, "skip": skip, "order": "dateDesc"
        })
        return ((data or {}).get("data") or {}).get("questions") or []

    async def get_reviews_between(self, date_from: int, date_to: int):
        """Return all reviews (answered and unanswered) created in [date_from, date_to] (unix seconds)."""
        reviews = []
        for answered in ("false", "true"):
            skip = 0
            while True:
                data = await self._request("GET", "/api/v1/feedbacks", params={
                    "isAnswered": answered, "take": 5000, "skip": skip, "order": "dateDesc",
                    "dateFrom": int(date_from), "dateTo": int(date_to),
                })
                batch = ((data or {}).get("data") or {}).get("feedbacks") or []
                reviews.extend(batch)
                if len(batch) < 5000:
                    break
                skip += 5000
        return reviews

    async def answer_review(self, item_id: str, text: str):
        await self._request("POST", "/api/v1/feedbacks/answer", json={
            "id": item_id, "text": text
        })

    async def answer_question(self, item_id: str, text: str):
        # WB ждёт текст в answer.text; с полем text на верхнем уровне ответ не сохранялся
        await self._request("PATCH", "/api/v1/questions", json={
            "id": item_id, "answer": {"text": text}, "state": "wbRu"
        })

    async def get_new_fbs_orders(self):
        """Return all new FBS assembly orders."""
        data = await self._request(
            "GET",
            "/api/v3/orders/new",
            base_url=MARKETPLACE_BASE_URL,
        )
        return (data or {}).get("orders") or []

    async def get_fbs_supplies(self, include_closed=False):
        """Return FBS supplies, following WB's `next` pagination token."""
        supplies = []
        next_value = 0
        while True:
            data = await self._request(
                "GET",
                "/api/v3/supplies",
                base_url=MARKETPLACE_BASE_URL,
                params={"limit": 1000, "next": next_value},
            )
            batch = (data or {}).get("supplies") or []
            supplies.extend(batch)
            new_next = (data or {}).get("next") or 0
            if not batch or not new_next or new_next == next_value:
                break
            next_value = new_next
        if not include_closed:
            supplies = [supply for supply in supplies if not supply.get("done")]
        return supplies

    async def get_supply_order_ids(self, supply_id: str):
        data = await self._request(
            "GET",
            f"/api/marketplace/v3/supplies/{supply_id}/order-ids",
            base_url=MARKETPLACE_BASE_URL,
        )
        return (data or {}).get("orderIds") or []

    async def create_fbs_supply(self, name: str):
        data = await self._request(
            "POST",
            "/api/v3/supplies",
            base_url=MARKETPLACE_BASE_URL,
            json={"name": name},
        )
        supply_id = (data or {}).get("id")
        if not supply_id:
            raise WBAPIError("WB API \u043d\u0435 \u0432\u0435\u0440\u043d\u0443\u043b ID \u043d\u043e\u0432\u043e\u0439 \u043f\u043e\u0441\u0442\u0430\u0432\u043a\u0438")
        return str(supply_id)

    async def add_orders_to_supply(self, supply_id: str, order_ids):
        """Add up to 100 orders per request; WB moves them to `confirm`."""
        ids = [int(order_id) for order_id in order_ids]
        for start in range(0, len(ids), 100):
            await self._request(
                "PATCH",
                f"/api/marketplace/v3/supplies/{supply_id}/orders",
                base_url=MARKETPLACE_BASE_URL,
                json={"orders": ids[start:start + 100]},
            )

    async def get_recent_fbs_orders(self, days=30):
        """Return FBS order details for a recent period, including createdAt."""
        now = int(time.time())
        params_base = {"limit": 1000, "dateFrom": now - days * 86400, "dateTo": now}
        orders = []
        next_value = 0
        while True:
            data = await self._request(
                "GET",
                "/api/v3/orders",
                base_url=MARKETPLACE_BASE_URL,
                params={**params_base, "next": next_value},
            )
            batch = (data or {}).get("orders") or []
            orders.extend(batch)
            new_next = (data or {}).get("next") or 0
            if not batch or not new_next or new_next == next_value:
                break
            next_value = new_next
        return orders

    async def get_fbs_order_meta(self, order_ids):
        """Return current FBS label identifiers/metadata for assembly orders."""
        ids = [int(order_id) for order_id in order_ids]
        rows = []
        for start in range(0, len(ids), 1000):
            data = await self._request(
                "POST",
                "/api/marketplace/v3/orders/meta",
                base_url=MARKETPLACE_BASE_URL,
                json={"orders": ids[start:start + 1000]},
            )
            # Current WB response uses `orders`; keep compatibility with older `meta`.
            rows.extend((data or {}).get("orders") or (data or {}).get("meta") or [])
        return rows

    async def delete_fbs_order_meta(self, order_id, key):
        """Delete one metadata type from an FBS assembly order."""
        await self._request(
            "DELETE",
            f"/api/v3/orders/{int(order_id)}/meta",
            base_url=MARKETPLACE_BASE_URL,
            params={"key": key},
        )

    async def set_fbs_sgtins(self, order_id, sgtins):
        """Set Chestny ZNAK Data Matrix codes for one FBS assembly order."""
        await self._request(
            "PUT",
            f"/api/v3/orders/{int(order_id)}/meta/sgtin",
            base_url=MARKETPLACE_BASE_URL,
            json={"sgtins": [str(value) for value in sgtins]},
        )

    async def get_fbs_stickers(self, order_ids, sticker_type="png", width=58, height=40):
        """Return stickers for FBS orders, requesting at most 100 per WB call."""
        ids = [int(order_id) for order_id in order_ids]
        stickers = []
        for start in range(0, len(ids), 100):
            data = await self._request(
                "POST",
                "/api/v3/orders/stickers",
                base_url=MARKETPLACE_BASE_URL,
                params={"type": sticker_type, "width": width, "height": height},
                json={"orders": ids[start:start + 100]},
            )
            stickers.extend((data or {}).get("stickers") or [])
        return stickers

    async def get_cards_by_text(self, text: str):
        """Search cards by seller article, WB article or barcode (WB textSearch)."""
        data = await self._request(
            "POST",
            "/content/v2/get/cards/list",
            base_url=CONTENT_BASE_URL,
            json={"settings": {"cursor": {"limit": 100},
                               "filter": {"textSearch": str(text), "withPhoto": -1}}},
        )
        return (data or {}).get("cards") or []

    async def get_all_cards(self):
        """Return all product cards (vendorCode, characteristics, sizes with chrtID/skus)."""
        cards = []
        cursor = {"limit": 100}
        while True:
            data = await self._request(
                "POST",
                "/content/v2/get/cards/list",
                base_url=CONTENT_BASE_URL,
                json={"settings": {"cursor": cursor, "filter": {"withPhoto": -1}}},
            )
            batch = (data or {}).get("cards") or []
            cards.extend(batch)
            resp_cursor = (data or {}).get("cursor") or {}
            if len(batch) < cursor["limit"] or not resp_cursor.get("nmID"):
                break
            cursor = {"limit": 100, "updatedAt": resp_cursor.get("updatedAt"),
                      "nmID": resp_cursor.get("nmID")}
        return cards
