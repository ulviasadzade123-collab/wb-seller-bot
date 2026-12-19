import hashlib
import hmac
import json
import time
from urllib.parse import urlencode

import cost_batch
import webapp


# ---------------------------------------------------------------- средняя себестоимость партии
def test_average_cost():
    assert cost_batch.average(10, 100.0, 10, 200.0) == 150.0
    assert cost_batch.average(0, 100.0, 5, 200.0) == 200.0     # остатка нет — цена новой партии
    assert cost_batch.average(5, None, 5, 120.0) == 120.0


# ---------------------------------------------------------------- подпись Telegram Mini App
TOKEN = "123456:TEST"
ADMIN = 42


def signed(user_id, auth_date=None, token=TOKEN):
    pairs = {"auth_date": str(int(auth_date or time.time())), "query_id": "q1",
             "user": json.dumps({"id": user_id, "first_name": "A"})}
    check = "\n".join(f"{k}={v}" for k, v in sorted(pairs.items()))
    secret = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()
    pairs["hash"] = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    return urlencode(pairs)


def test_init_data_admin_ok():
    assert webapp.check_init_data(signed(ADMIN), TOKEN, ADMIN)


def test_init_data_rejects_other_user():
    assert not webapp.check_init_data(signed(7), TOKEN, ADMIN)


def test_init_data_rejects_wrong_token():
    assert not webapp.check_init_data(signed(ADMIN, token="999:OTHER"), TOKEN, ADMIN)


def test_init_data_rejects_expired():
    assert not webapp.check_init_data(signed(ADMIN, auth_date=time.time() - 2 * 86400), TOKEN, ADMIN)


def test_init_data_rejects_tampered():
    data = signed(ADMIN).replace("q1", "q2")
    assert not webapp.check_init_data(data, TOKEN, ADMIN)


def test_init_data_rejects_garbage_and_no_admin():
    assert not webapp.check_init_data("garbage", TOKEN, ADMIN)
    assert not webapp.check_init_data(signed(0), TOKEN, 0)


def test_clean_url():
    assert webapp._clean_url("https://https://host.app/ ") == "https://host.app"
    assert webapp._clean_url("host.app") == "https://host.app"
    assert webapp._clean_url("") == ""
