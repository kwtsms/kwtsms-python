"""
FILE:      tests/test_exact.py
CREATED:   2026-12-09 15:36 +03
TASK:      #2172
AUTHOR:    M Alhassoun
WHAT:      Tests that the *-exact credit fields are preferred over the rounded plain fields.
WHY:       Accounts with a credit factor above 1.00 get rounded integers plus decimal *-exact fields.
USAGE:     pytest tests/test_exact.py
DEPENDS:   pytest, pytest-asyncio; all HTTP is mocked (no network).
"""
from unittest.mock import AsyncMock, patch

import pytest

from kwtsms import AsyncKwtSMS, KwtSMS

BAL_EXACT = {"result": "OK", "available": 44, "purchased": 0,
             "available-exact": 44.5, "purchased-exact": 0}
SEND_EXACT = {"result": "OK", "msg-id": "m1", "numbers": 1,
              "points-charged": 3, "balance-after": 44,
              "points-charged-exact": 2.5, "balance-after-exact": 44.5}
BAL_PLAIN = {"result": "OK", "available": 44, "purchased": 100}
SEND_PLAIN = {"result": "OK", "msg-id": "m1", "numbers": 1,
              "points-charged": 3, "balance-after": 44}


def _client() -> KwtSMS:
    return KwtSMS("python_username", "python_password", sender_id="TEST", log_file="")


def _aclient() -> AsyncKwtSMS:
    return AsyncKwtSMS("python_username", "python_password", sender_id="TEST", log_file="")


def test_verify_prefers_exact():
    with patch("kwtsms._core._request", return_value=dict(BAL_EXACT)):
        ok, bal, err = _client().verify()
    assert ok and bal == 44.5 and err is None


def test_balance_and_purchased_exact():
    with patch("kwtsms._core._request", return_value=dict(BAL_EXACT)):
        c = _client()
        assert c.balance() == 44.5
        assert c.purchased == 0


def test_verify_without_exact_unchanged():
    with patch("kwtsms._core._request", return_value=dict(BAL_PLAIN)):
        c = _client()
        ok, bal, _ = c.verify()
    assert bal == 44.0 and c.purchased == 100.0


def test_send_prefers_exact_and_keeps_exact_keys(num):
    with patch("kwtsms._core._request", return_value=dict(SEND_EXACT)):
        c = _client()
        r = c.send(num, "Hello")
    assert r["points-charged"] == 2.5
    assert r["balance-after"] == 44.5
    assert r["points-charged-exact"] == 2.5
    assert c._cached_balance == 44.5


def test_send_without_exact_unchanged(num):
    with patch("kwtsms._core._request", return_value=dict(SEND_PLAIN)):
        r = _client().send(num, "Hello")
    assert r["points-charged"] == 3 and r["balance-after"] == 44
    assert "points-charged-exact" not in r


def test_bulk_prefers_exact():
    nums = [f"9659{str(i).zfill(7)}" for i in range(201)]
    responses = [
        {"result": "OK", "msg-id": "b1", "numbers": 200, "points-charged": 3, "balance-after": 44,
         "points-charged-exact": 2.5, "balance-after-exact": 44.5},
        {"result": "OK", "msg-id": "b2", "numbers": 1, "points-charged": 1, "balance-after": 44,
         "points-charged-exact": 0.5, "balance-after-exact": 44.0},
    ]
    with patch("kwtsms._core._request", side_effect=responses):
        with patch("kwtsms._core.time.sleep"):
            r = _client().send(nums, "Bulk")
    assert r["points-charged"] == 3
    assert r["balance-after"] == 44.0


@pytest.mark.asyncio
async def test_async_verify_and_send_prefer_exact(num):
    with patch("kwtsms._async._async_request", new_callable=AsyncMock, return_value=dict(BAL_EXACT)):
        ok, bal, _ = await _aclient().verify()
    assert ok and bal == 44.5
    with patch("kwtsms._async._async_request", new_callable=AsyncMock, return_value=dict(SEND_EXACT)):
        r = await _aclient().send(num, "Hello")
    assert r["points-charged"] == 2.5 and r["balance-after"] == 44.5
