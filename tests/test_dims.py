import pytest

import dims


@pytest.mark.parametrize("args, keys, expected", [
    (["Вега-1", "30", "20", "3"], ["Вега-1"], {"length": 30, "width": 20, "height": 3}),
    (["Вега-1", "30", "20", "3", "0,35"], ["Вега-1"],
     {"length": 30, "width": 20, "height": 3, "weightBrutto": 0.35}),
    (["1001", "30", "20", "3"], ["1001"], {"length": 30, "width": 20, "height": 3}),
    (["1001", "30", "20", "3", "0.3"], ["1001"], {"length": 30, "width": 20, "height": 3, "weightBrutto": 0.3}),
    (["Вега-1,Вега-2", "30.4", "20", "3"], ["Вега-1", "Вега-2"], {"length": 30, "width": 20, "height": 3}),
    (["1001,", "2006", "30", "20", "3"], ["1001", "2006"], {"length": 30, "width": 20, "height": 3}),
    (["1001", "2006", "30", "20", "3"], ["1001 2006"], {"length": 30, "width": 20, "height": 3}),
])
def test_parse_set_args(args, keys, expected):
    assert dims.parse_set_args(args) == (keys, expected)


@pytest.mark.parametrize("args, message", [
    ([], "Использование"), (["Вега-1", "30", "20"], "Использование"), (["30", "20", "3"], "Использование"),
    (["Вега-1", "30", "20", "0"], "сантиметрах"), (["Вега-1", "30", "20", "3", "350"], "граммах"),
])
def test_parse_set_args_errors(args, message):
    with pytest.raises(ValueError, match=message):
        dims.parse_set_args(args)


CARDS = [
    {"nmID": 1, "vendorCode": "Вега-1", "dimensions": {"length": 20, "width": 15, "height": 2,
                                                          "weightBrutto": 0.2, "isValid": True},
     "sizes": [{"skus": ["2041065610207"]}]},
    {"nmID": 2, "vendorCode": "1001", "dimensions": {}, "sizes": [{"skus": ["4601234567890", "2040000000001"]}]},
]


def test_match_cards_and_preview():
    found, missing = dims.match_cards(CARDS, ["вега-1", "2", "нет-такого"])
    assert [c["nmID"] for c in found] == [1, 2] and missing == ["нет-такого"]
    new = dims.new_dims(CARDS[0], {"length": 30, "width": 20, "height": 3})
    assert new == {"length": 30, "width": 20, "height": 3, "weightBrutto": 0.2}     # вес сохраняется, isValid — нет
    text = dims.preview_text(found, {"length": 30, "width": 20, "height": 3}, missing)
    assert "Вега-1 (1): 20×15×2 см (0.6 л), 0.2 кг → 30×20×3 см (1.8 л), 0.2 кг" in text
    assert "1001 (2): не заполнены → 30×20×3 см (1.8 л)" in text
    assert "Не нашёл: нет-такого" in text
    assert "⚠️ Только баркоды WB (20…): Вега-1." in text      # у 1001 есть GTIN-баркод — не предупреждаем
