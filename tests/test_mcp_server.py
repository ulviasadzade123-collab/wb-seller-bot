import asyncio
import json
from types import SimpleNamespace

import mcp_server as m


def run(coro):
    return asyncio.run(coro)


def test_initialize_and_list():
    r = run(m.handle_rpc({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                          "params": {"protocolVersion": "2025-03-26", "capabilities": {}}}))
    assert r["result"]["protocolVersion"] == "2025-03-26" and "tools" in r["result"]["capabilities"]
    r = run(m.handle_rpc({"jsonrpc": "2.0", "id": 2, "method": "initialize", "params": {"protocolVersion": "1999"}}))
    assert r["result"]["protocolVersion"] == m.PROTOCOLS[0]
    assert run(m.handle_rpc({"jsonrpc": "2.0", "method": "notifications/initialized"})) is None
    tools = run(m.handle_rpc({"jsonrpc": "2.0", "id": 3, "method": "tools/list"}))["result"]["tools"]
    names = {t["name"] for t in tools}
    assert "get_stock" in names and "propose_price" in names
    assert not any("delete" in n for n in names)
    for t in tools:   # все изменения — только предложения
        assert t["annotations"]["readOnlyHint"] == t["name"].startswith(("get_", "find_", "action_"))
        assert t["inputSchema"]["type"] == "object"
    assert run(m.handle_rpc({"jsonrpc": "2.0", "id": 4, "method": "nope"}))["error"]["code"] == -32601


def test_call_tool_errors():
    r = run(m.call_tool("missing", {}))
    assert r["isError"]
    r = run(m.call_tool("propose_answer", {"kind": "bad", "item_id": "1", "text": "hi", "junk": 1}))
    assert r["isError"] and "kind" in r["content"][0]["text"]


def test_secret(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "1:x")
    monkeypatch.delenv("MCP_SECRET", raising=False)
    s1 = m.secret()
    assert len(s1) == 32
    monkeypatch.setenv("MCP_SECRET", "my-own")
    assert m.secret() == "my-own"
    ok = SimpleNamespace(match_info={"secret": "my-own"})
    bad = SimpleNamespace(match_info={"secret": s1})
    assert m._authorized(ok) and not m._authorized(bad)


def test_price_limit():
    assert m.price_change_ok(1000, 1300) and not m.price_change_ok(1000, 1301)
    assert not m.price_change_ok(0, 100)


def test_propose_then_confirm(monkeypatch):
    sent, replies = [], []

    async def send_message(chat, text, reply_markup=None):
        sent.append((chat, text, reply_markup))
    monkeypatch.setattr(m, "_bot", lambda: SimpleNamespace(send_message=send_message))
    monkeypatch.setattr(m.funnel_daily, "_admin_id", lambda: 7)
    applied = []

    async def act():
        applied.append(1)
        return "готово"
    res = run(m._propose("тест", "было → стало", act))
    assert not applied and "ничего не изменилось" in res["note"]
    aid = res["action_id"]
    assert sent[0][0] == 7 and f"mcp:ok:{aid}" in json.dumps(sent[0][2].to_dict())

    async def answer():
        pass

    async def edit(_):
        pass

    async def reply(text):
        replies.append(text)

    def update(data, user=7):
        q = SimpleNamespace(data=data, answer=answer, edit_message_reply_markup=edit,
                            message=SimpleNamespace(reply_text=reply))
        return SimpleNamespace(callback_query=q, effective_user=SimpleNamespace(id=user))

    run(m.on_button(update(f"mcp:ok:{aid}", user=8), None))     # чужой — ничего
    assert not applied
    run(m.on_button(update(f"mcp:ok:{aid}"), None))
    assert applied == [1] and m._actions[aid]["status"] == "применено" and replies[-1] == "✅ готово"
    run(m.on_button(update(f"mcp:ok:{aid}"), None))             # повторно — не применяется
    assert applied == [1]
    st = run(m.action_status(aid))["actions"][0]
    assert st["status"] == "применено" and st["result"] == "готово"
