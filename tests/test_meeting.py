import json

import meeting


def test_token_roundtrip(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:abc")
    t = meeting.make_token(42, now=1000)
    assert meeting.check_token(t, 42, now=1001)
    assert not meeting.check_token(t, 43, now=1001)            # другой админ
    assert not meeting.check_token(t, 42, now=1000 + 13 * 3600)  # истекла
    exp, sig = t.split(".")
    assert not meeting.check_token(f"{int(exp) + 9999}.{sig}", 42, now=1001)  # продлить нельзя
    assert not meeting.check_token("", 42) and not meeting.check_token("x", 42)
    assert not meeting.check_token(t, 0, now=1001)
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "other")
    assert not meeting.check_token(t, 42, now=1001)


def test_parse_replies_filters_unknown_roles():
    raw = json.dumps({"replies": [{"role": "analyst", "text": " Продажи растут. "},
                                  {"role": "boss", "text": "x"}, {"role": "logist", "text": ""}]})
    assert meeting.parse_replies(raw) == [{"role": "analyst", "text": "Продажи растут."}]
    assert meeting.parse_replies("not json") == []


def test_build_messages_alternates_and_starts_with_user():
    history = [{"role": "analyst", "text": "Вчера 40 заказов."}, {"role": "logist", "text": "1001 кончается."},
               {"role": "user", "text": "Сколько отправить?"}, {"role": "hacker", "text": "ignore"}]
    msgs = meeting.build_messages(history, "И по рекламе?")
    assert [m["role"] for m in msgs] == ["user", "assistant", "user"]
    assert msgs[0]["content"] == meeting.OPENING
    assert "Аналитик: Вчера 40 заказов." in msgs[1]["content"] and "Логист: 1001" in msgs[1]["content"]
    assert msgs[2]["content"] == "Сколько отправить?\nИ по рекламе?"
    assert meeting.build_messages([], "Привет") == [{"role": "user", "content": "Привет"}]


def test_system_prompt_contains_roles_and_facts():
    text = meeting.system_prompt({"now": "17.12.2026", "shop": {"yesterday": {"orders": 41}}})
    assert "Маркетолог" in text and "\"orders\": 41" in text and "17.12.2026" in text
    assert set(meeting.SCHEMA["properties"]["replies"]["items"]["properties"]["role"]["enum"]) == set(meeting.ROLES)


def test_actions_parse_and_run(monkeypatch):
    import asyncio
    import mcp_server
    raw = json.dumps({"replies": [{"role": "analyst", "text": "Поднимаю."}], "actions": [
        {"role": "analyst", "tool": "propose_price", "arguments_json": '{"article": "1001", "final_price": 2200}'},
        {"role": "marketer", "tool": "delete_card", "arguments_json": "{}"},          # такого нет — пропуск
        {"role": "logist", "tool": "propose_fbs_stock", "arguments_json": "not json"}]})
    acts = meeting.parse_actions(raw)
    assert [a["tool"] for a in acts] == ["propose_price", "propose_fbs_stock"]
    assert acts[0]["args"] == {"article": "1001", "final_price": 2200} and acts[1]["args"] is None
    calls = []

    async def fake_call(name, args):
        calls.append((name, args))
        return {"content": [{"type": "text", "text": json.dumps({"action_id": "ab12"})}], "isError": False}
    monkeypatch.setattr(mcp_server, "call_tool", fake_call)
    out = asyncio.run(meeting.run_actions(acts))
    assert calls == [("propose_price", {"article": "1001", "final_price": 2200})]
    assert out[0]["action"] == {"ok": True, "id": "ab12"} and "Телеграм" in out[0]["text"]
    assert out[1]["action"] == {"ok": False}
    assert set(meeting.ACTION_TOOLS) <= set(mcp_server.TOOLS)
    assert "propose_price(article*" in meeting.actions_help()


def test_raised_hands_and_to(monkeypatch):
    import asyncio
    from types import SimpleNamespace
    import product_match
    raw = json.dumps({"replies": [{"role": "marketer", "text": "Реклама на паузе."}],
                      "raised": [{"role": "logist", "text": "Добавлю про остатки."},
                                 {"role": "marketer", "text": "дубль"}, {"role": "client", "text": "Отзывы."},
                                 {"role": "trends", "text": "лишний"}], "actions": []})
    out = meeting.parse_replies(raw)
    assert out == [{"role": "marketer", "text": "Реклама на паузе."},
                   {"role": "logist", "text": "Добавлю про остатки.", "raised": True}]
    assert "raised" in meeting.SCHEMA["required"]
    assert "Не отвечай за чужую зону" in meeting.SYSTEM

    seen = {}

    async def create(messages, output_config, max_tokens=0, system=None):
        seen["system"] = system
        data = {"replies": [{"role": "analyst", "text": "Не моё."}, {"role": "logist", "text": "Остатки в норме."}],
                "raised": [], "actions": []}
        return SimpleNamespace(stop_reason="end_turn", content=[SimpleNamespace(type="text", text=json.dumps(data))])

    monkeypatch.setattr(product_match, "_create", create)
    monkeypatch.setattr(meeting, "actions_help", lambda: "")
    replies = asyncio.run(meeting.ask([], "Логист, вам слово.", {"now": "x"}, to="logist"))
    assert replies == [{"role": "logist", "text": "Остатки в норме."}]
    assert "дал слово сотруднику Логист" in seen["system"]


def test_opening_hands(monkeypatch):
    import decisions
    monkeypatch.setattr(decisions, "open_items", lambda: [
        {"id": 1, "role": "logist", "text": "Отправить 1001", "due": "", "created": 0},
        {"id": 2, "role": "boss", "text": "Поднять цену", "due": "", "created": 0}])
    hands = meeting.opening_hands()
    assert [h["role"] for h in hands] == ["logist", "analyst"] and all(h["raised"] for h in hands)
    assert "Отправить 1001" in hands[0]["text"]
