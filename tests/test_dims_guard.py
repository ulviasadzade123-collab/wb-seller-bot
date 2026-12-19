import json
from datetime import date

import dims_guard as dg
import risks


def card(nm, art, subj, l, w, h, valid=True):
    return {"nmID": nm, "vendorCode": art, "subjectName": subj,
            "dimensions": {"length": l, "width": w, "height": h, "isValid": valid}}


CARDS = [card(1, "3030М-ЧЕРНЫЙ", "Галоши", 20, 10, 5),       # 1 л — штраф
         card(2, "3030М-БЕЖЕВЫЙ", "Галоши", 30, 20, 12),     # 7.2 л — та же модель
         card(3, "1001", "Галоши", 33, 20, 12),
         card(4, "4321", "Галоши", 32, 20, 12),
         card(5, "Вега-2", "Галоши", 15, 10, 5),           # 0.75 л — риск
         card(6, "Носки", "Носки", 20, 10, 2)]


def test_reason_match():
    assert dg.is_dims_reason("Занижение фактических габаритов упаковки товара")
    assert not dg.is_dims_reason("Штраф МП. Невыполненный заказ")


def test_peer_prefers_same_model():
    assert dg.find_peer(CARDS[0], CARDS, set())["vendorCode"] == "3030М-БЕЖЕВЫЙ"
    peer = dg.find_peer(CARDS[4], CARDS, {"2"})             # 3030М-БЕЖЕВЫЙ в штрафах — не образец
    assert peer["vendorCode"] in ("1001", "4321")
    assert dg.find_peer(CARDS[5], CARDS, set()) is None    # других носков нет


def test_undersized():
    arts = [c["vendorCode"] for c, _ in dg.undersized(CARDS)]
    assert arts == ["Вега-2", "3030М-ЧЕРНЫЙ"]


def test_penalized_and_build():
    with risks._db() as c:
        c.execute("DELETE FROM penalties")
        for i, (reason, amount) in enumerate([("Занижение фактических габаритов упаковки товара", 1000.0),
                                               ("Занижение фактических габаритов упаковки товара", 500.0),
                                               ("Штраф МП. Невыполненный заказ", 300.0)]):
            c.execute("INSERT INTO penalties(key, day, article, kind, reason, amount, created_at, details) "
                      "VALUES(?,?,?,?,?,?,?,?)", (f"k{i}", "2026-12-10", "3030м-черный р.40", "штраф", reason, amount,
                                                  "", json.dumps({"nm": "1", "article": "3030м-черный"})))
    pen = dg.penalized(today=date(2026, 12, 18))
    assert list(pen) == ["1"] and pen["1"]["amount"] == 1500 and pen["1"]["count"] == 2
    text, buttons = dg.build(CARDS, pen)
    assert "1 500 ₽" in text and "3030М-ЧЕРНЫЙ как у 3030М-БЕЖЕВЫЙ" in buttons[0][0]
    assert "Вега-2" in text
    assert dg._pending[buttons[0][1]] == {"nms": [1], "dims": {"length": 30, "width": 20, "height": 12}}
