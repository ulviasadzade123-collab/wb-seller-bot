import asyncio
import json
from types import SimpleNamespace

import product_match
import rival_reviews


FB = {"feedbacks": [
    {"text": "Маломерят, подошва скользкая", "pros": "", "cons": "скользят", "productValuation": 2,
     "matchingSize": "smaller", "createdDate": "2026-12-01T10:00:00Z"},
    {"text": "Отличные, тёплые", "pros": "тёплые", "cons": "", "productValuation": 5,
     "matchingSize": "ok", "createdDate": "2026-12-05T10:00:00Z"},
    {"text": "", "pros": "", "cons": "", "productValuation": 5, "createdDate": "2026-12-06"}]}


def test_parse_and_size_stats():
    items = rival_reviews.parse_feedbacks(FB)
    assert len(items) == 2 and items[0]["stars"] == 5            # новые сначала, пустые выкинуты
    assert rival_reviews.size_stats(items).startswith("в размер 50%, маломерит 50%")
    assert rival_reviews.parse_feedbacks(None) == []


def test_build_text_bad_first():
    items = rival_reviews.parse_feedbacks(FB)
    text = rival_reviews.build_text([{"nm": "1", "title": "Сапоги", "items": items, "own": False}])
    assert text.index("★2") < text.index("★5") and "Минусы: скользят" in text


def test_run(monkeypatch):
    async def fetch(nm):
        return f"Товар {nm}", rival_reviews.parse_feedbacks(FB)

    async def own():
        return {"2"}

    async def create(messages, output_config, max_tokens=0, system=None):
        assert "НАШ 2" in messages[0]["content"]
        data = {"summary": "Главное — скользкая подошва.", "complaints": [
            {"topic": "Скользкая подошва", "share_pct": 40, "quote": "скользят"}], "praises": ["тёплые"],
            "size_fit": "маломерят", "card_ideas": ["Нескользящая подошва"], "factory_ideas": ["Протектор"],
            "vs_us": "У нас подошва лучше"}
        return SimpleNamespace(stop_reason="end_turn", content=[SimpleNamespace(type="text", text=json.dumps(data))])

    monkeypatch.setattr(rival_reviews, "fetch", fetch)
    monkeypatch.setattr(rival_reviews, "own_nms", own)
    monkeypatch.setattr(product_match, "_create", create)
    text = asyncio.run(rival_reviews.run(["1", "2"]))
    assert "Скользкая подошва — ~40%" in text and "2 (наш)" in text and "Мы против них" in text
