import compensation


def test_shortfalls():
    goods = [{"nmID": 1, "vendorCode": "1001", "techSize": "45", "barcode": "460", "quantity": 30,
              "acceptedQuantity": 27, "correctedQuantity": 1},
             {"nmID": 2, "quantity": 10, "acceptedQuantity": 10},
             {"nmID": 3, "quantity": 5, "acceptedQuantity": None}]
    rows = compensation.shortfalls(goods)
    assert rows == [{"nm": "1", "article": "1001", "size": "45", "barcode": "460", "declared": 30,
                     "accepted": 27, "missing": 3, "corrected": 1}]


def test_supply_entry_totals_like_cabinet():
    # как поставка 12345601: в ЛК 205 → 195, а по строкам товаров расхождения не видно
    details = {"quantity": 205, "acceptedQuantity": 195, "depersonalizedQuantity": 4, "factDate": "2026-12-12T10:00:00"}
    goods = [{"nmID": 1, "quantity": 100, "acceptedQuantity": 100}, {"nmID": 2, "quantity": 105, "acceptedQuantity": None}]
    e = compensation.supply_entry(12345601, details, goods)
    assert (e["missing"], e["date"], e["rows"], e["depersonalized"]) == (10, "2026-12-12", [], 4)
    text = compensation.supply_appeal(e)
    assert "принято 195" in text and "Итого недостача: 10 шт." in text and "обезличено 4" in text
    assert "заявлено 205, принято 195" in compensation.summary([e], [], {}, {}, 90)
    assert compensation.supply_entry(1, {"quantity": 5, "acceptedQuantity": 5}, []) is None


def test_paid_filters_costs():
    rows = [{"supplierOperName": "Компенсация потерянного товара", "forPay": 1500},
            {"supplierOperName": "Возмещение издержек по перевозке", "forPay": 300},
            {"supplierOperName": "Продажа", "forPay": 2000},
            {"supplierOperName": "Компенсация потерянного товара", "forPay": 500}]
    assert compensation.paid(rows) == {"Компенсация потерянного товара": 2000.0}


def test_summary_and_appeals():
    sup = [{"supply": 123, "date": "2026-12-01", "warehouse": "", "video": "https://v", "declared": 30,
            "accepted": 28, "missing": 2, "corrected": 0, "depersonalized": 0, "discrepancies": 0,
            "rows": [{"nm": "1", "article": "1001", "size": "45", "barcode": "460", "declared": 30,
                      "accepted": 28, "missing": 2}]}]
    ded = [{"date": "2026-12-02", "nm": "1", "type": "Подмена FBW", "amount": 990.0, "old": "1001 45",
            "new": "wh-service-podmena", "shk": 5, "photos": ["https://p"]}]
    text = compensation.summary(sup, ded, "нет токена", {"1": 1200}, 90)
    assert "2 шт. в 1 поставках (≈2 400 ₽" in text and "видео приёмки: https://v" in text
    assert "Подмена FBW: 990 ₽" in text and "не проверил (нет токена)" in text
    assert "№123" in compensation.supply_appeal(sup[0]) and "недостача 2 шт." in compensation.supply_appeal(sup[0])
    assert "990 ₽" in compensation.deduction_appeal(ded[0])
    assert "недостач при приёмке нет" in compensation.summary([], [], {}, {}, 30)


def test_retry_after_and_get(monkeypatch):
    import asyncio
    import httpx
    assert compensation.retry_after({"X-Ratelimit-Retry": "30"}, 0) == 31
    assert compensation.retry_after({}, 1) == 21
    assert compensation.retry_after({"X-Ratelimit-Retry": "500"}, 0) == 70
    calls = []

    def handler(request):
        calls.append(1)
        if len(calls) < 3:
            return httpx.Response(429, headers={"X-Ratelimit-Retry": "1"})
        return httpx.Response(200, json={"quantity": 205, "acceptedQuantity": 195})

    async def nosleep(_):
        return None

    monkeypatch.setattr(compensation.asyncio, "sleep", nosleep)

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
            return await compensation._get(c, "https://x/api/v1/supplies/1", {}, {})

    assert asyncio.run(go()) == {"quantity": 205, "acceptedQuantity": 195} and len(calls) == 3


def test_supply_missing_stops_early(monkeypatch):
    import asyncio
    import httpx
    calls = []

    def handler(request):
        calls.append(request.url.path)
        return httpx.Response(404)

    async def nosleep(_):
        return None

    monkeypatch.setattr(compensation.asyncio, "sleep", nosleep)

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
            return await compensation._supply(c, {}, 12345602)

    assert asyncio.run(go()) == ({}, [], "") and len(calls) == 1
