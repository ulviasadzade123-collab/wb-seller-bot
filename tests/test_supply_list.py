import io
import math
from datetime import datetime

from openpyxl import load_workbook

import supply_list


def _r(nm, size, need, fbs=0, rate=1.0, days=5.0, wb=0, article="A"):
    return {"nm": nm, "size": size, "article": article, "need": need, "fbs": fbs, "rate": rate,
            "days": days, "wb": wb}


def test_barcodes_gtin_first():
    cards = [{"nmID": 1, "sizes": [{"techSize": "42", "skus": ["2000001", "4601234567890"]}]}]
    assert supply_list.barcodes(cards) == {("1", "42"): "4601234567890, 2000001"}


def test_rows_and_xlsx():
    plan = [_r("1", "43", 10, fbs=4, days=3), _r("1", "42", 0), _r("2", "41", 5, rate=0.2, days=60, article="B"),
            _r("3", "40", 2, rate=0, days=math.inf, article="C")]
    items = supply_list.rows(plan, {("1", "43"): "460"})
    assert [i["article"] for i in items] == ["A", "B", "C"]
    a = items[0]
    assert (a["take"], a["order"], a["urgent"], a["barcode"]) == (4, 6, True, "460")
    assert items[2]["days"] is None and not items[2]["urgent"]
    assert "17 шт." in supply_list.summary(items)
    wb = load_workbook(io.BytesIO(supply_list.build_xlsx(items, datetime(2026, 12, 18))))
    ws = wb.active
    assert ws["A2"].value == "Артикул" and ws["D3"].value == "460"
    assert ws.cell(ws.max_row, 9).value.startswith("=SUM(")


def test_summary_empty():
    assert "ничего" in supply_list.summary([])
