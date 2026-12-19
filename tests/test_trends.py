import asyncio
from datetime import datetime

import search_queries
import trends


ROWS = [{"text": "колготки детские", "count": 3000, "prev": 1000, "subject": "Колготки"},
        {"text": "колготки", "count": 900, "prev": 800, "subject": "Колготки"},
        {"text": "сапоги зимние", "count": 5000, "prev": 6000, "subject": "Сапоги"},
        {"text": "дутики", "count": 1500, "prev": 0, "subject": "Сапоги"},
        {"text": "галоши", "count": 100, "prev": 10, "subject": "Галоши"}]


def test_alerts_and_text():
    found = trends.alerts(ROWS)
    assert [r["text"] for r in found["hot"]] == ["колготки детские"]
    assert [r["text"] for r in found["new"]] == ["дутики"]
    assert [s[0] for s in found["subjects"]] == ["Галоши", "Колготки"]
    t = trends.text(found, "1–7 дек")
    assert "«колготки детские» (Колготки): 1 000 → 3 000 (×3.0)" in t and "дутики" in t
    assert trends.text({"hot": [], "new": [], "subjects": []}) == ""


def test_check_new_file_then_reminder():
    search_queries.init_db()
    search_queries.save_wb_queries(ROWS, "1–7 дек")
    loaded = search_queries._get_meta("wb_loaded")
    today = datetime.strptime(loaded, "%d.%m.%Y").replace(tzinfo=trends.EKB)
    first = asyncio.run(trends.check(None, today))
    assert first and "колготки детские" in first
    assert asyncio.run(trends.check(None, today)) is None          # тот же файл — не повторяем
    later = today.replace(year=today.year + 1)
    msg = asyncio.run(trends.check(None, later))
    assert msg and "устарел" in msg
    assert asyncio.run(trends.check(None, later)) is None          # напоминание раз в 14 дней
