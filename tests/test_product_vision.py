import asyncio
import base64
import io
import json
from types import SimpleNamespace

import pytest
from PIL import Image

import product_vision as pv


def jpeg_data_url(color=(200, 50, 50), size=(1600, 900)):
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, "JPEG")
    return "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode()


def test_decode_image_resizes_and_rejects_garbage():
    jpeg = pv.decode_image(jpeg_data_url())
    assert max(Image.open(io.BytesIO(jpeg)).size) == pv.SHOT_SIDE
    for bad in ("", "data:image/jpeg;base64,!!!", base64.b64encode(b"not an image").decode()):
        with pytest.raises(ValueError):
            pv.decode_image(bad)


def test_save_keeps_last_shots(tmp_path, monkeypatch):
    monkeypatch.setattr(pv, "SHOTS_DIR", str(tmp_path))
    shot = pv.decode_image(jpeg_data_url())
    pv.save_shots("123", [shot] * 5, now=1000)
    assert pv.save_shots("123", [shot] * 5, now=2000) == pv.SHOTS_PER_ITEM
    files = pv.remembered()["123"]
    assert len(files) == pv.SHOTS_PER_ITEM and files[-1].endswith("2000004.jpg")
    pv.save_shots("../etc", [shot], now=1)            # путь не выходит из папки
    assert set(pv.remembered()) == {"123", "0"}
    pv.forget("123")
    assert "123" not in pv.remembered()


def test_choose_refs_prefers_remembered():
    cards = [{"nmID": i, "vendorCode": f"a{i}", "photos": [{"c246x328": f"http://x/{i}.jpg"}]} for i in range(1, 60)]
    known = {"5": ["/s/5/1.jpg", "/s/5/9.jpg"], "7": ["/s/7/3.jpg"]}
    refs = pv.choose_refs(cards, known, limit=10)
    assert len(refs) == 10
    assert refs[0] == (cards[4], "camera:/s/5/9.jpg") and refs[1] == (cards[6], "camera:/s/7/3.jpg")
    assert ("camera:/s/5/1.jpg") in [s for _, s in refs]
    assert all(s.startswith("wb:") for _, s in refs[3:]) and "wb:http://x/5.jpg" not in [s for _, s in refs]


def test_identify_maps_answer_to_card(monkeypatch, tmp_path):
    monkeypatch.setattr(pv, "SHOTS_DIR", str(tmp_path))
    cards = [{"nmID": 11, "vendorCode": "1001", "title": "Галоши", "photos": [{"c246x328": "u1"}]},
             {"nmID": 12, "vendorCode": "1001-1", "title": "Галоши", "photos": [{"c246x328": "u2"}]}]

    async def fake_cards():
        return cards

    async def fake_download(urls):
        return [pv.to_jpeg(pv.decode_image(jpeg_data_url()), 100) for _ in urls]
    sent = {}

    async def fake_create(messages, output_config, max_tokens=0, system=None):
        sent["content"] = messages[0]["content"]
        answer = {"found": True, "nm": "", "article": "1001-1", "confidence": "medium",
                  "alternatives": ["1001"], "note": "чёрные галоши"}
        return SimpleNamespace(stop_reason="end_turn", content=[SimpleNamespace(type="text", text=json.dumps(answer))])
    monkeypatch.setattr(pv, "_cards", fake_cards)
    monkeypatch.setattr(pv, "_download", fake_download)
    monkeypatch.setattr(pv.product_match, "_create", fake_create)
    monkeypatch.setattr(pv.product_match, "enabled", lambda: True)
    res = asyncio.run(pv.identify(jpeg_data_url()))
    assert res["found"] and res["nm"] == "12" and res["article"] == "1001-1" and res["references"] == 2
    assert sum(1 for b in sent["content"] if b["type"] == "image") == 3   # кадр + 2 эталона
