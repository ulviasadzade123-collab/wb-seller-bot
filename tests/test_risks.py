import asyncio

import pytest

import risks


def fine(rrd, size, srid, nm=222222222, amount=1059.2, reason="Занижение фактических габаритов упаковки товара",
         **extra):
    row = {"rrdId": rrd, "supplierOperName": "Штраф", "bonusTypeName": reason, "penalty": amount,
           "nmId": nm, "saName": "3030м-черный", "tsName": size, "subjectName": "Сабо",
           "productName": "Сабо сланцы кроксы", "orderDt": "2026-12-03", "saleDt": "2026-12-03",
           "rrDt": "2026-12-07", "srid": srid, "officeName": "Склад WB", "realizationreportId": "401"}
    row.update(extra)
    return row


class FakeBot:
    def __init__(self):
        self.sent = []

    async def send_message(self, chat_id, text, **kw):
        self.sent.append(text)


@pytest.fixture(autouse=True)
def clean_db(monkeypatch):
    monkeypatch.setenv("TELEGRAM_ADMIN_ID", "42")
    with risks._db() as c:
        c.execute("DELETE FROM penalties")
        c.execute("DELETE FROM state")
    risks._set_state("penalties_init", "1")


def use_rows(monkeypatch, rows):
    async def fake(today, days):
        return list(rows)
    monkeypatch.setattr(risks, "_penalty_rows", fake)


def test_penalty_items_details():
    [item] = risks._penalty_items([fine(1, "37", "s1", assemblyId=1000000001, stickerId="10000000001")])
    details = item[6]
    assert item[3] == "Штраф" and item[5] == pytest.approx(1059.2)
    assert details["article"] == "3030м-черный" and details["size"] == "37"
    assert details["assembly"] == "1000000001" and details["sticker"] == "10000000001"
    assert item[7] == "Штраф:1"


def test_planned_deductions_skipped():
    row = {"rrdId": 9, "deduction": 500, "bonusTypeName": "Оказание услуг «ВБ.Продвижение»"}
    assert risks._penalty_items([row]) == []


def test_message_has_details_and_advice():
    items = risks._penalty_items([fine(1, "37", "s1", assemblyId=1000000001), fine(2, "40", "s2")])
    text = risks.penalty_message(items)
    assert "2 на 2 118,40 ₽" in text
    assert "📦 Сабо сланцы кроксы" in text and "Сабо Сабо" not in text
    assert "р. 37 — штраф 1 059,20 ₽" in text and "р. 40" in text
    assert "заказ 03.12.2026" in text and "задание 1000000001" in text
    assert "Габариты упаковки" in text      # совет по причине


def test_same_fine_in_daily_and_weekly_sent_once(monkeypatch):
    daily = [fine(1, "37", "s1"), fine(2, "40", "s2")]
    weekly = [fine(101, "37", "s1", realizationreportId="925"), fine(102, "40", "s2", realizationreportId="925")]
    use_rows(monkeypatch, daily + weekly)
    bot = FakeBot()
    assert asyncio.run(risks.check_penalties(bot)) == 2
    assert len(bot.sent) == 1
    assert asyncio.run(risks.check_penalties(bot)) == 0
    with risks._db() as c:
        assert c.execute("SELECT COUNT(*) FROM penalties").fetchone()[0] == 2


def test_already_sent_with_old_key_not_resent(monkeypatch):
    with risks._db() as c:   # запись старой версии бота (ключ по rrd_id)
        c.execute("INSERT INTO penalties(key, day, article, kind, reason, amount, created_at) "
                  "VALUES('Штраф:1', '2026-12-07', '3030м-черный р.37', 'Штраф', 'x', 1059.2, '')")
    use_rows(monkeypatch, [fine(1, "37", "s1")])
    bot = FakeBot()
    assert asyncio.run(risks.check_penalties(bot)) == 0
    assert bot.sent == []
    with risks._db() as c:
        keys = [r[0] for r in c.execute("SELECT key FROM penalties")]
    assert len(keys) == 1 and keys[0].startswith("v2|")


def test_first_run_silent(monkeypatch):
    with risks._db() as c:
        c.execute("DELETE FROM state")
    use_rows(monkeypatch, [fine(1, "37", "s1")])
    bot = FakeBot()
    asyncio.run(risks.check_penalties(bot))
    assert bot.sent == []


def test_daily_reports_failure_does_not_break(monkeypatch):
    calls = []

    async def fake_rows(start, end, period=None):
        calls.append(period)
        if period == "daily":
            raise RuntimeError("WB Finance API HTTP 400: unknown field period")
        return [fine(1, "37", "s1")]
    monkeypatch.setattr(risks, "_finance_rows", fake_rows)
    from datetime import date
    rows = asyncio.run(risks._penalty_rows(date(2026, 12, 8), 35))
    assert calls == [None, "daily"] and len(rows) == 1


def test_penalties_overview(monkeypatch):
    use_rows(monkeypatch, [fine(1, "37", "s1", assemblyId=1000000001, rrDt="2026-12-07"),
                           fine(2, "40", "s2", rrDt="2026-12-07"),
                           fine(3, "41", "s3", nm=1, amount=300, reason="Нарушение маркировки", rrDt="2026-10-25",
                                saName="вега-2")])
    asyncio.run(risks.check_penalties(FakeBot()))
    from datetime import date
    o = risks.penalties_overview(date(2026, 12, 8))
    assert o["count30"] == 2 and o["total30"] == pytest.approx(2118.4)
    assert o["prev30"] == pytest.approx(300)
    assert o["week_count"] == 2
    assert o["by_article"][0]["article"] == "3030м-черный" and o["by_article"][0]["count"] == 2
    assert o["by_reason"][0]["reason"].startswith("Занижение")
    first = o["items"][0]
    assert first["day"] == "2026-12-07" and first["advice"] and first["nm"] == "222222222"
    assert any(i["assembly"] == "1000000001" for i in o["items"])
    assert o["checked"] and o["initialized"]


def test_panel_actions_include_fines():
    import webapp
    f = {"week_count": 2, "week_total": 2118.4, "by_reason": [{"reason": "Занижение габаритов", "amount": 2118.4}]}
    [a] = webapp.build_actions(None, None, f)
    assert a["kind"] == "fine" and a["money"] == 2118 and "Штрафы" in a["title"]
