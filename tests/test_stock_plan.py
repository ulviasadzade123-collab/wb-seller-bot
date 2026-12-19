import stock_plan

INFO = {"nmId": 111111111, "techSize": "41", "supplierArticle": "4321", "subject": "Галоши"}
INFO42 = dict(INFO, techSize="42")


def test_fbs_rows_two_barcodes_one_stock():
    mapping = {"2040000000001": INFO, "4601234567893": INFO, "2040000000002": INFO42}
    stocks = [{"sku": "2040000000001", "amount": 9}, {"sku": "4601234567893", "amount": 9},   # один размер, 2 баркода
              {"sku": "2040000000002", "amount": 5}, {"sku": "unknown", "amount": 3}, {"sku": "2040000000002", "amount": 0}]
    rows = stock_plan.fbs_rows(stocks, mapping, "FBS: Коледино")
    assert sorted((r["techSize"], r["quantity"]) for r in rows) == [("41", 9), ("42", 5)]
    assert all(r["fbs"] and r["warehouseName"] == "FBS: Коледино" for r in rows)


def test_fbs_rows_by_chrt():
    rows = stock_plan.fbs_rows([{"chrtId": 11, "amount": 4}], {"11": INFO}, "FBS: X")
    assert [(r["techSize"], r["quantity"]) for r in rows] == [("41", 4)]


def test_remains_cache_not_mutated_by_callers(monkeypatch):
    import asyncio
    calls = []

    async def fake_remains():
        calls.append(1)
        return [{"nmId": 1, "techSize": "41", "quantity": 2}]

    monkeypatch.setattr(stock_plan, "_warehouse_remains", fake_remains)
    stock_plan._remains_cache.clear()

    async def run():
        for _ in range(3):      # /stock, потом /stock_value, потом панель — в пределах 10 минут
            stocks = await stock_plan.warehouse_remains()
            stocks += [{"nmId": 1, "techSize": "41", "quantity": 146, "fbs": True}]
            assert sum(s["quantity"] for s in stocks if s.get("fbs")) == 146
    asyncio.run(run())
    assert len(calls) == 1      # кеш работает
    stock_plan._remains_cache.clear()
