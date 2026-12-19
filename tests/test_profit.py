from datetime import date

import pytest

import profit

TODAY = date(2026, 12, 5)


# ---------------------------------------------------------------- период
@pytest.mark.parametrize("args, start, end, title", [
    ([], date(2026, 12, 1), TODAY, "Этот месяц"),
    (["prev"], date(2026, 11, 1), date(2026, 11, 30), "Ноябрь 2026"),
    (["сентябрь"], date(2026, 9, 1), date(2026, 9, 30), "Сентябрь 2026"),
    (["2026-08"], date(2026, 8, 1), date(2026, 8, 31), "Август 2026"),
    (["02.2024"], date(2024, 2, 1), date(2024, 2, 29), "Февраль 2024"),
    (["май"], date(2026, 5, 1), date(2026, 5, 31), "Май 2026"),
    (["мар"], date(2026, 3, 1), date(2026, 3, 31), "Март 2026"),
    (["q"], date(2026, 10, 1), TODAY, "4 квартал"),
    (["q3"], date(2026, 7, 1), date(2026, 9, 30), "3 квартал 2026"),
    (["год"], date(2026, 1, 1), TODAY, "2026 год"),
    (["30"], date(2026, 11, 6), TODAY, "Последние 30 дн."),
])
def test_parse_period(args, start, end, title):
    s, e, t, rest = profit.parse_period(args, TODAY)
    assert (s, e, t, rest) == (start, end, title, [])


def test_parse_period_future_month_is_last_year():
    # в марте «декабрь» — прошлогодний
    s, e, t, _ = profit.parse_period(["декабрь"], date(2026, 3, 10))
    assert (s, e) == (date(2025, 12, 1), date(2025, 12, 31))


def test_parse_period_current_month_capped_by_today():
    s, e, _, _ = profit.parse_period(["декабрь"], TODAY)
    assert (s, e) == (date(2026, 12, 1), TODAY)


def test_parse_period_q4_future_is_last_year():
    s, e, t, _ = profit.parse_period(["q4"], date(2026, 5, 1))
    assert (s, e, t) == (date(2025, 10, 1), date(2025, 12, 31), "4 квартал 2025")


def test_parse_period_keeps_unknown_args():
    *_, rest = profit.parse_period(["prev", "ABC-123"], TODAY)
    assert rest == ["ABC-123"]


# ---------------------------------------------------------------- расчёт
def sale(nm, op="Продажа", qty=1, retail=1000, for_pay=700, price=1000, comm=20, acq=10, day="2026-11-10"):
    return {"sellerOperName": op, "nmId": nm, "quantity": qty, "retailAmount": retail, "forPay": for_pay,
            "retailPriceWithDisc": price, "commissionPercent": comm, "acquiringFee": acq, "saleDt": day}


def test_aggregate_sales_returns_and_logistics():
    rows = [
        sale(1), sale(1),
        sale(1, op="Возврат"),
        {"sellerOperName": "Доставка", "nmId": 1, "deliveryService": 80, "bonusTypeName": "К клиенту"},
        {"sellerOperName": "Доставка", "nmId": 1, "deliveryService": 50, "bonusTypeName": "От клиента"},
        {"sellerOperName": "Хранение", "nmId": 0, "paidStorage": 300},
    ]
    items, shared = profit.aggregate(rows)
    i = items["1"]
    assert (i["sold"], i["returned"]) == (2, 1)
    assert i["retail"] == 1000 and i["for_pay"] == 700 and i["acquiring"] == 10
    assert i["base_comm"] == pytest.approx(200)
    assert (i["logistics"], i["rev_logistics"]) == (80, 50)
    assert shared["storage"] == 300
    assert "0" not in items


def test_aggregate_corrections():
    rows = [{"sellerOperName": "Коррекция продаж", "nmId": 5, "forPay": 40},
            {"sellerOperName": "Коррекция возвратов", "nmId": 5, "forPay": 15}]
    items, _ = profit.aggregate(rows)
    assert items["5"]["for_pay"] == 25


def test_compute_profit_formula():
    items, shared = profit.aggregate([
        sale(1, retail=1000, for_pay=700),
        {"sellerOperName": "Доставка", "nmId": 1, "deliveryService": 100, "bonusTypeName": "К клиенту"},
    ])
    [r] = profit.compute(items, shared, profit.Costs({"1": 300.0}))
    tax = 1000 * 0.06
    assert r["units"] == 1
    assert r["tax"] == pytest.approx(tax)
    assert r["cogs"] == 300
    # к выплате − расходы WB − налог − себестоимость
    assert r["profit"] == pytest.approx(700 - 100 - tax - 300)


def test_compute_without_cost_has_no_profit():
    items, shared = profit.aggregate([sale(1)])
    [r] = profit.compute(items, shared, profit.Costs())
    assert r["cogs"] is None and r["profit"] is None


def test_compute_shared_costs_split_by_retail():
    items, shared = profit.aggregate([
        sale(1, retail=3000, for_pay=2000, price=3000),
        sale(2, retail=1000, for_pay=700),
        {"sellerOperName": "Хранение", "nmId": 0, "paidStorage": 400},
    ])
    res = {r["nm"]: r for r in profit.compute(items, shared, profit.Costs({"1": 0.0, "2": 0.0}))}
    assert res["1"]["shared"] == pytest.approx(300)
    assert res["2"]["shared"] == pytest.approx(100)


def test_compute_cost_by_batch_date():
    items, shared = profit.aggregate([
        sale(1, day="2026-10-05"),           # старая партия — 200
        sale(1, day="2026-11-20"),           # новая партия (текущая цена) — 260
    ])
    costs = profit.Costs({"1": 260.0})
    costs.history = {"1": [("0000-01-01", 200.0), ("2026-11-01", 250.0)]}
    [r] = profit.compute(items, shared, costs)
    assert r["cogs"] == pytest.approx(200 + 260)
    assert r["cost"] == pytest.approx(230)


@pytest.mark.parametrize("day, expected", [
    ("", 99.0),
    ("2026-01-01", 10.0),
    ("2026-06-15", 20.0),
    ("2026-09-01", 99.0),   # последняя партия → текущая цена
])
def test_cost_at(day, expected):
    history = [("0000-01-01", 10.0), ("2026-06-01", 20.0), ("2026-09-01", 30.0)]
    assert profit.cost_at(history, 99.0, day) == expected


def test_build_csv_is_utf8_text():
    items, shared = profit.aggregate([sale(1)])
    res = profit.compute(items, shared, profit.Costs({"1": 100.0}))
    for r in res:
        r["article"] = "ART-1"     # cmd_profit добавляет артикул продавца перед выгрузкой
    data = profit.build_csv(res)
    text = data.decode("utf-8-sig")
    assert text.startswith("Артикул;nmId;") and "ART-1" in text


# ---------------------------------------------------------------- топ товаров
def _top_res():
    rows = [sale(1, retail=1500, for_pay=1300, price=1500) for _ in range(5)]      # 5 шт, прибыльный
    rows += [sale(2, retail=1000, for_pay=600) for _ in range(8)]                   # 8 шт, почти без прибыли
    rows += [sale(3, retail=3000, for_pay=2700, price=3000) for _ in range(2)]      # 2 шт, самый прибыльный
    rows += [sale(4) for _ in range(3)]                                             # без себестоимости
    items, shared = profit.aggregate(rows)
    res = profit.compute(items, shared, profit.Costs({"1": 300.0, "2": 600.0, "3": 500.0}))
    for r in res:
        r["article"] = f"ART-{r['nm']}"
    return res


def test_build_top_rankings():
    text = profit.build_top(_top_res(), "Последние 30 дн.", date(2026, 11, 10), date(2026, 12, 9))
    sales = text.split("🛒")[1].split("💰")[0]
    assert sales.index("ART-2") < sales.index("ART-1") < sales.index("ART-4")    # по штукам
    assert "1. ART-2 — 8 шт" in sales
    money = text.split("💰")[1]
    assert money.index("ART-1") < money.index("ART-3")      # 5×(1300−300−90)=4550 > 2×(2700−500−180)=4040
    assert "ART-2" not in money.split("🏅")[0]              # прибыль ≤ 0 — не в топе прибыли
    assert "🏅" in text and "ART-1" in text.split("🏅")[1]
    assert "Продаются много, но без прибыли: ART-2" in text
    assert "Без себестоимости (1)" in text


def test_build_top_empty():
    text = profit.build_top([], "Ноябрь 2026", date(2026, 11, 1), date(2026, 11, 30))
    assert "Продаж за период" in text


def _plan_row(nm, size, stock, o28=0, rate=0.0, need=0, from_client=0):
    return {"nm": nm, "size": size, "stock": stock, "from_client": from_client, "o28": o28,
            "rate": rate, "need": need}


def test_stock_gaps_out_low_sizes():
    res = _top_res()     # прибыльные: 1 (910 ₽/шт), 3 (2020 ₽/шт); 2 — убыточный, 4 — без себестоимости
    plan = [_plan_row("1", "40", 0, o28=3), _plan_row("1", "41", 0, o28=2),            # ART-1 кончился
            _plan_row("3", "39", 1, rate=0.5, need=9), _plan_row("3", "40", 0, o28=1),  # ART-3 на ~2 дня
            _plan_row("2", "40", 0, o28=5)]                                             # убыточный — не нужен
    gaps = profit.stock_gaps(res, plan, days=30, lead_days=10)
    kinds = {g["article"]: g for g in gaps}
    assert set(kinds) == {"ART-1", "ART-3"}
    assert kinds["ART-1"]["kind"] == "out" and round(kinds["ART-1"]["lost"]) == 4550    # 5 шт/мес × 910
    low = kinds["ART-3"]
    assert low["kind"] == "low" and round(low["days_left"]) == 2 and low["need"] == 9
    text = profit.build_top(res, "Последние 30 дн.", date(2026, 11, 10), date(2026, 12, 9), gaps=gaps)
    assert "🚫 Нет в наличии" in text and "1. ART-1 — ≈ 4 550 ₽/мес" in text
    assert "⏳ Скоро закончатся" in text and "ART-3 — осталось 1 шт" in text and "привезти 9 шт" in text


def test_stock_gaps_sizes_and_all_ok():
    res = _top_res()
    plan = [_plan_row("1", "40", 50, rate=0.2), _plan_row("1", "42", 0, o28=2), _plan_row("1", "39", 0, o28=1),
            _plan_row("3", "40", 30, rate=0.1)]
    gaps = profit.stock_gaps(res, plan, days=30)
    assert [(g["article"], g["kind"], g["sizes_out"]) for g in gaps] == [("ART-1", "sizes", ["39", "42"])]
    assert "нет 39, 42" in "\n".join(profit.build_gaps(gaps))
    ok = profit.stock_gaps(res, [_plan_row("1", "40", 50), _plan_row("3", "40", 30)], days=30)
    assert ok == [] and "в наличии ✅" in "\n".join(profit.build_gaps(ok))
    assert "Остатки не загрузились" in "\n".join(profit.build_gaps(None))
