from datetime import date

import weekly


def _r(nm, profit, units=1, retail=1000.0, article=None):
    return {"nm": nm, "profit": profit, "units": units, "retail": retail, "article": article or nm}


def test_weeks():
    assert weekly.weeks(date(2026, 12, 21)) == (date(2026, 12, 14), date(2026, 12, 20),
                                                 date(2026, 12, 7), date(2026, 12, 13))
    assert weekly.weeks(date(2026, 12, 18))[1] == date(2026, 12, 13)


def test_split():
    rows = [{"saleDt": "2026-12-15T10:00:00"}, {"rrDt": "2026-12-10"}, {"saleDt": "2026-12-14"}]
    cur, prev = weekly.split(rows, date(2026, 12, 14))
    assert len(cur) == 2 and len(prev) == 1


def test_build():
    cur = [_r("1", 5000, 5, article="1001"), _r("2", -800, 1, article="3030"), _r("3", None, 2)]
    prev = [_r("1", 2000, 2, article="1001"), _r("2", 300, 1, article="3030")]
    text = weekly.build(date(2026, 12, 14), date(2026, 12, 20), cur, prev,
                        {"orders": (40, 32), "penalties": (1200.0, 2), "ads_spend": 0.0, "articles": {}})
    assert "Неделя 14.12–20.12" in text
    assert "(+83%)" in text          # 4200 vs 2300
    assert "Заказов: 40 (+25%)" in text
    assert "🔻 В минусе:\n• 3030" in text
    assert "📈 Выросли:\n• 1001" in text and "📉 Упали:\n• 3030" in text
    assert "нет себестоимости" in text and "/dims_guard" in text
