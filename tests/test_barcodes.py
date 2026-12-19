import pytest

import barcodes


def gtin(body12: str) -> str:
    digits = [int(c) for c in body12]
    total = sum(d * (3 if i % 2 == 0 else 1) for i, d in enumerate(reversed(digits)))
    return body12 + str((10 - total % 10) % 10)


G1, G2, G3 = gtin("460123456789"), gtin("460123456790"), gtin("460123456791")

CARD = {"nmID": 333333333, "vendorCode": "Вега-2", "dimensions": {"length": 24, "width": 22, "height": 8},
        "sizes": [{"chrtID": 11, "techSize": "23", "wbSize": "37-39", "skus": ["2041065610207"]},
                  {"chrtID": 12, "techSize": "25", "wbSize": "39-41", "skus": ["2041065610208"]}]}
OTHER = {"nmID": 1, "vendorCode": "Вега-1", "sizes": [{"chrtID": 1, "techSize": "23", "skus": [G3]}]}


def test_gtin_to_barcode():
    assert barcodes.gtin_to_barcode("0" + G1) == G1             # 14 цифр с 0 → 13
    assert barcodes.gtin_to_barcode(G1) == G1
    assert barcodes.gtin_to_barcode("01" + "0" + G1) == G1      # «01» + GTIN из кода маркировки
    for bad, msg in (("2041065610207", "внутренний"), (G1[:-1] + str((int(G1[-1]) + 1) % 10), "контрольная"),
                     ("12345", "14 цифр"), ("1" + G1, "начинаться с 0")):
        with pytest.raises(ValueError, match=msg):
            barcodes.gtin_to_barcode(bad)


def test_parse_args():
    key, pairs, dims = barcodes.parse_args(["Вега-2", f"23=0{G1}", f"39-41={G2}"])
    assert key == "Вега-2" and pairs == [("23", G1), ("39-41", G2)] and dims is None
    key, pairs, dims = barcodes.parse_args(["4321", f"41=0{G1}", "габ", "33", "22", "12", "0.9"])
    assert key == "4321" and dims == {"length": 33, "width": 22, "height": 12, "weightBrutto": 0.9}
    for args in ([], ["Вега-2"], [f"23={G1}"], ["Вега-2", f"23={G1}", f"25={G1}"]):
        with pytest.raises(ValueError):
            barcodes.parse_args(args)


def test_plan_and_apply():
    add, errors = barcodes.plan_changes(CARD, [("23", G1), ("39-41", G2), ("27", G1), ("25", G3)], [CARD, OTHER])
    assert add == {11: [G1], 12: [G2]}
    assert any("27" in e for e in errors) and any("Вега-1" in e for e in errors)
    new = barcodes.apply_changes(CARD, add, {"length": 25, "width": 20, "height": 3})
    assert new["sizes"][0]["skus"] == ["2041065610207", G1] and new["sizes"][1]["skus"] == ["2041065610208", G2]
    assert new["dimensions"] == {"length": 25, "width": 20, "height": 3}
    assert CARD["sizes"][0]["skus"] == ["2041065610207"]            # исходная карточка не меняется
    again, _ = barcodes.plan_changes(new, [("23", G1)], [new])
    assert again == {}                                              # уже есть — не дублируем


def test_texts():
    assert "⚠️ только баркоды WB" in barcodes.sizes_text(CARD)
    add = {11: [G1]}
    text = barcodes.preview_text(CARD, add, {"length": 25, "width": 20, "height": 3}, [])
    assert f"23 (37-39): 2041065610207 + {G1}" in text and "Габариты: 24×22×8 см" in text
    assert "Без GTIN останутся размеры: 25 (39-41)" in text
