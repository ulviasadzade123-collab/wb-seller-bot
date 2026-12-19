import anthropic
import httpx
import pytest

import product_match

KEY = "sk-ant-api03-" + "x" * 80 + "AbCd"


def api_error(cls, status, message):
    req = httpx.Request("POST", "https://api.anthropic.com/v1/messages")
    resp = httpx.Response(status, request=req, json={"type": "error", "error": {"type": "x", "message": message}})
    return cls(message, response=resp, body={"type": "error", "error": {"type": "x", "message": message}})


@pytest.fixture(autouse=True)
def key(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", KEY)


def test_key_hint_hides_secret():
    hint = product_match.key_hint()
    assert hint.startswith("sk-ant-api03") and "AbCd" in hint and f"{len(KEY)} симв." in hint
    assert "x" * 20 not in hint


def test_auth_error_shows_raw_and_key():
    text = product_match.describe_error(api_error(anthropic.AuthenticationError, 401, "invalid x-api-key"))
    assert "HTTP 401: invalid x-api-key" in text and "AbCd" in text and "Deploy" in text


def test_401_in_unrelated_text_is_not_auth():
    exc = api_error(anthropic.BadRequestError, 400, "messages.0: image too large (4015410 bytes)")
    text = product_match.describe_error(exc)
    assert "ключ" not in text and "HTTP 400" in text


def test_billing_and_not_found():
    bill = api_error(anthropic.BadRequestError, 400, "Your credit balance is too low")
    assert "нет денег" in product_match.describe_error(bill)
    nf = api_error(anthropic.NotFoundError, 404, "model: not found")
    assert "недоступна" in product_match.describe_error(nf)


def test_key_never_leaks():
    exc = api_error(anthropic.AuthenticationError, 401, f"bad key {KEY}")
    assert KEY not in product_match.describe_error(exc)
