import asyncio
import json
from types import SimpleNamespace

import decisions
import product_match


def _resp(data):
    return SimpleNamespace(stop_reason="end_turn", content=[SimpleNamespace(type="text", text=json.dumps(data))])


def test_transcript_and_parse():
    hist = [{"role": "all", "text": "Здравствуйте"}, {"role": "user", "text": "Отправим 1001"},
            {"role": "logist", "text": "Хорошо"}, {"role": "x", "text": "?"}]
    assert decisions.transcript(hist) == "Руководитель: Отправим 1001\nЛогист: Хорошо"
    raw = json.dumps({"decisions": [{"role": "logist", "text": "Отправить 1001 45 — 29 шт.", "due": "сегодня"},
                                    {"role": "nobody", "text": "Проверить цену", "due": ""},
                                    {"role": "analyst", "text": " ", "due": ""}]})
    out = decisions.parse(raw)
    assert [d["role"] for d in out] == ["logist", "boss"]
    assert decisions.parse("not json") == []


def test_finish_store_done(monkeypatch):
    sent = []

    async def create(messages, output_config, max_tokens=0, system=None):
        assert "Отправим 1001" in messages[0]["content"]
        return _resp({"decisions": [{"role": "logist", "text": "Отправить 1001 на WB", "due": "сегодня"}]})

    class Bot:
        async def send_message(self, chat_id, text, reply_markup=None):
            sent.append((text, reply_markup))

    monkeypatch.setattr(product_match, "_create", create)
    new = asyncio.run(decisions.finish(Bot(), [{"role": "user", "text": "Отправим 1001"}]))
    assert len(new) == 1 and "Логист: Отправить 1001 на WB — сегодня" in sent[0][0]
    assert sent[0][1].inline_keyboard[0][0].callback_data == f"dec:{new[0]['id']}"
    facts = decisions.for_facts()
    assert any(f["что"] == "Отправить 1001 на WB" for f in facts)
    assert decisions.mark_done(new[0]["id"]) and not decisions.mark_done(new[0]["id"])
    assert all(d["id"] != new[0]["id"] for d in decisions.open_items())


def test_no_user_no_call(monkeypatch):
    async def create(*a, **k):
        raise AssertionError("should not call")
    monkeypatch.setattr(product_match, "_create", create)
    assert asyncio.run(decisions.extract([{"role": "analyst", "text": "Доклад"}])) == []
