from datetime import date

import pytest

import usn


def test_closed_quarters():
    assert usn.closed_quarters(2026, date(2026, 3, 31)) == 0
    assert usn.closed_quarters(2026, date(2026, 4, 1)) == 1
    assert usn.closed_quarters(2026, date(2026, 10, 18)) == 3
    assert usn.closed_quarters(2025, date(2026, 1, 2)) == 4


def test_deadlines_contain_advances():
    d = {when: q for when, _, q in usn.deadlines(2026)}
    assert d[date(2026, 4, 28)] == 1
    assert d[date(2026, 7, 28)] == 2
    assert d[date(2026, 10, 28)] == 3
    assert d[date(2027, 4, 28)] == 4


def test_calculate_small_income_fully_covered_by_contributions():
    res = usn.calculate(2026, {1: 100_000})
    q1 = res["rows"][0]
    assert q1["tax"] == pytest.approx(6_000)
    assert q1["reduce"] == pytest.approx(6_000)   # взносы больше налога
    assert q1["advance"] == 0


def test_calculate_cumulative_advances():
    res = usn.calculate(2026, {1: 1_000_000, 2: 1_000_000, 3: 1_000_000, 4: 1_000_000})
    rows = res["rows"]
    fixed = 57_390
    for i, r in enumerate(rows, 1):
        cum = 1_000_000 * i
        assert r["cum_income"] == cum
        assert r["one_pct"] == pytest.approx((cum - 300_000) * 0.01)
        assert r["due_cum"] == pytest.approx(max(0.0, cum * 0.06 - (fixed + r["one_pct"])))
    # авансы в сумме = налог за год к уплате
    assert sum(r["advance"] for r in rows) == pytest.approx(rows[-1]["due_cum"])


def test_calculate_one_pct_capped():
    res = usn.calculate(2026, {1: 100_000_000})
    assert res["rows"][0]["one_pct"] == usn.ONE_PCT_CAP_BY_YEAR[2026]


def test_calculate_employees_halves_reduction(monkeypatch):
    monkeypatch.setenv("USN_EMPLOYEES", "1")
    q1 = usn.calculate(2026, {1: 1_000_000})["rows"][0]
    assert q1["reduce"] == pytest.approx(30_000)   # не больше 50% налога


def test_calculate_manual_payments_override(monkeypatch):
    res = usn.calculate(2026, {1: 1_000_000}, {("pension", 0): 10_000, ("quarter", 1): 5_000.0})
    q1 = res["rows"][0]
    assert res["fixed"] == 10_000
    assert q1["paid"] == 5_000


def test_rate_from_env(monkeypatch):
    monkeypatch.setenv("USN_RATE", "4,5")
    assert usn.rate() == pytest.approx(0.045)
    monkeypatch.setenv("USN_RATE", "abc")
    assert usn.rate() == pytest.approx(0.06)


@pytest.mark.parametrize("value, expected", [("12,5", 12.5), (None, 0.0), ("", 0.0), ("x", 0.0), (7, 7.0)])
def test_num(value, expected):
    assert usn._num(value) == expected


def test_unique_sales_keeps_latest_version():
    sales = [{"saleID": "S1", "srid": "a", "lastChangeDate": "2026-11-01", "v": 1},
             {"saleID": "S1", "srid": "a", "lastChangeDate": "2026-11-03", "v": 2},
             {"saleID": "S2", "srid": "b", "lastChangeDate": "2026-11-02", "v": 3}]
    assert sorted(s["v"] for s in usn._unique_sales(sales)) == [2, 3]


def test_months_split():
    m = usn._months(date(2026, 1, 15), date(2026, 3, 2))
    assert m == [(date(2026, 1, 1), date(2026, 1, 31)), (date(2026, 2, 1), date(2026, 2, 28)),
                 (date(2026, 3, 1), date(2026, 3, 31))]
