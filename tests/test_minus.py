import asyncio

import ads
import minus


def _s(q, spend, orders=0, atbs=0, advert=1, nm=10):
    return {"advert": advert, "nm": nm, "query": q, "spend": spend, "clicks": 20, "views": 500,
            "atbs": atbs, "orders": orders}


def test_analyze_and_build():
    stats = [_s("сапоги мужские", 400), _s("сапоги женские зимние", 200), _s("сапоги", 900, orders=3),
             _s("валенки", 300, atbs=2), _s("галоши", 50), _s("ботинки", 180, advert=2, nm=20)]
    res = minus.analyze(stats)
    assert [g["advert"] for g in res["groups"]] == [1, 2]
    assert [r["query"] for r in res["groups"][0]["rows"]] == ["сапоги мужские", "сапоги женские зимние"]
    assert [r["query"] for r in res["careful"]] == ["валенки"]
    assert res["waste"] == 780
    text, kb = minus.build(res, 14, {"10": "1001"}, {1: "Поиск 1001"})
    assert "впустую 780 ₽" in text and "1001 — Поиск 1001: 600 ₽" in text and "валенки" in text
    token = kb.inline_keyboard[0][0].callback_data.split(":")[1]
    assert minus._pending[token]["phrases"] == ["сапоги мужские", "сапоги женские зимние"]


def test_add_minus_merges(monkeypatch):
    calls = []

    async def req(method, path, **kw):
        calls.append((path, kw.get("json")))
        if path.endswith("get-minus"):
            return {"items": [{"advert_id": 1, "nm_id": 10, "norm_queries": ["старая", "сапоги мужские"]}]}
        return None

    monkeypatch.setattr(ads, "_request", req)
    assert asyncio.run(minus.add_minus(1, 10, ["Сапоги мужские", "валенки"])) == 1
    assert calls[-1] == ("/adv/v0/normquery/set-minus",
                         {"advert_id": 1, "nm_id": 10, "norm_queries": ["старая", "сапоги мужские", "валенки"]})
    calls.clear()
    assert asyncio.run(minus.add_minus(1, 10, ["старая"])) == 0
    assert not any(p.endswith("set-minus") for p, _ in calls)


def test_pairs(monkeypatch):
    async def camps():
        return [{"id": 7, "status": 11, "type": 9}]

    async def req(method, path, **kw):
        assert path == "/api/advert/v2/adverts" and kw["params"]["ids"] == "7"
        return {"adverts": [{"id": 7, "settings": {"name": "Поиск"}, "nm_settings": [{"nm_id": 10}, {"nm_id": 11}]}]}

    monkeypatch.setattr(ads, "campaigns", camps)
    monkeypatch.setattr(ads, "_request", req)
    assert asyncio.run(minus.pairs()) == [{"advert": 7, "nm": 10, "name": "Поиск"},
                                          {"advert": 7, "nm": 11, "name": "Поиск"}]
