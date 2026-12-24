"""Unknown outcome and client_ref behaviour of send()."""
import http.client
import io
import json
import socket
import threading
from unittest.mock import MagicMock, patch
from urllib.error import HTTPError, URLError

from kwtsms import KwtSMS

NUMBER = "96550000001"
ACTION = ("The message may have been accepted. Check the Sending Queue or message "
          "reports in your kwtSMS account before you send it again.")
OK = {"result": "OK", "msg-id": "abc", "numbers": 1, "points-charged": 1, "balance-after": 99}


def _client() -> KwtSMS:
    return KwtSMS(username="u", password="p", sender_id="TEST", log_file="", test_mode=True)


def _resp(data: dict):
    r = MagicMock()
    r.read.return_value = json.dumps(data).encode()
    r.__enter__.return_value = r
    return r


def _http_error(code=502):
    return HTTPError("https://x/send/", code, "Bad Gateway", {}, io.BytesIO(b"<html>bad gateway</html>"))


def _assert_unknown(result):
    assert result["result"] == "ERROR"
    assert result["code"] == "UNKNOWN_OUTCOME"
    assert result["action"] == ACTION


class TestUnknownOutcome:
    def test_read_timeout_is_unknown_and_not_retried(self):
        with patch("kwtsms._core.urlopen", side_effect=TimeoutError("timed out")) as m:
            result = _client().send(NUMBER, "Hi")
        _assert_unknown(result)
        assert m.call_count == 1

    def test_remote_disconnected_is_unknown(self):
        with patch("kwtsms._core.urlopen", side_effect=http.client.RemoteDisconnected("closed")) as m:
            result = _client().send(NUMBER, "Hi")
        _assert_unknown(result)
        assert m.call_count == 1

    def test_connection_reset_is_unknown(self):
        with patch("kwtsms._core.urlopen", side_effect=ConnectionResetError("reset")):
            _assert_unknown(_client().send(NUMBER, "Hi"))

    def test_reset_wrapped_by_urllib_is_unknown(self):
        with patch("kwtsms._core.urlopen", side_effect=URLError(ConnectionResetError("reset"))):
            _assert_unknown(_client().send(NUMBER, "Hi"))

    def test_502_html_is_unknown(self):
        with patch("kwtsms._core.urlopen", side_effect=_http_error(502)) as m:
            result = _client().send(NUMBER, "Hi")
        _assert_unknown(result)
        assert m.call_count == 1

    def test_non_json_200_is_unknown(self):
        r = MagicMock()
        r.read.return_value = b"<html>oops</html>"
        r.__enter__.return_value = r
        with patch("kwtsms._core.urlopen", return_value=r):
            _assert_unknown(_client().send(NUMBER, "Hi"))

    def test_connection_refused_stays_network(self):
        with patch("kwtsms._core.urlopen", side_effect=URLError(ConnectionRefusedError("refused"))):
            result = _client().send(NUMBER, "Hi")
        assert result["code"] == "NETWORK"
        assert result["action"] == "Check your internet connection and try again."

    def test_dns_failure_stays_network(self):
        with patch("kwtsms._core.urlopen", side_effect=URLError(socket.gaierror(-2, "no name"))):
            assert _client().send(NUMBER, "Hi")["code"] == "NETWORK"

    def test_send_with_retry_does_not_resend_unknown(self):
        with patch("kwtsms._core.urlopen", side_effect=TimeoutError("timed out")) as m:
            result = _client().send_with_retry(NUMBER, "Hi", max_retries=3, wait_seconds=0)
        _assert_unknown(result)
        assert m.call_count == 1

    def test_non_send_endpoint_keeps_old_behaviour(self):
        with patch("kwtsms._core.urlopen", side_effect=_http_error(502)):
            ok, balance, err = _client().verify()
        assert ok is False and balance is None and err


class TestBulkUnknown:
    def test_bulk_continues_after_unknown_chunk(self):
        numbers = [f"9655{i:07d}" for i in range(450)]
        outcomes = [_resp(OK), TimeoutError("timed out"), _resp(OK)]
        with patch("kwtsms._core.urlopen", side_effect=outcomes) as m, \
                patch("kwtsms._core.time.sleep"):
            result = _client().send(numbers, "Hi")
        assert m.call_count == 3
        assert result["result"] == "PARTIAL"
        assert len(result["msg-ids"]) == 2
        assert result["errors"][0]["batch"] == 2
        assert result["errors"][0]["code"] == "UNKNOWN_OUTCOME"


class TestClientRef:
    def test_repeat_after_ok_sends_once(self):
        with patch("kwtsms._core.urlopen", return_value=_resp(OK)) as m:
            c = _client()
            first = c.send(NUMBER, "Hi", client_ref="r1")
            second = c.send(NUMBER, "Hi", client_ref="r1")
        assert m.call_count == 1
        assert first["msg-id"] == second["msg-id"] == "abc"
        assert second["already_sent"] is True and "note" in second

    def test_repeat_after_unknown_returns_unknown_without_sending(self):
        with patch("kwtsms._core.urlopen", side_effect=TimeoutError("timed out")) as m:
            c = _client()
            c.send(NUMBER, "Hi", client_ref="r1")
            again = c.send(NUMBER, "Hi", client_ref="r1")
        _assert_unknown(again)
        assert m.call_count == 1

    def test_parallel_same_ref_sends_once(self):
        started, release = threading.Event(), threading.Event()

        def slow(*a, **k):
            started.set()
            release.wait(5)
            return _resp(OK)

        c = _client()
        results = []
        with patch("kwtsms._core.urlopen", side_effect=slow) as m:
            t = threading.Thread(target=lambda: results.append(c.send(NUMBER, "Hi", client_ref="r1")))
            t.start()
            assert started.wait(5)
            second = c.send(NUMBER, "Hi", client_ref="r1")
            release.set()
            t.join(5)
        assert m.call_count == 1
        assert second["result"] == "ERROR" and second["code"] == "SEND_IN_PROGRESS"
        assert results[0]["result"] == "OK"

    def test_api_error_does_not_keep_ref(self):
        err = {"result": "ERROR", "code": "ERR003", "description": "Wrong username or password."}
        with patch("kwtsms._core.urlopen", side_effect=[_resp(err), _resp(OK)]) as m:
            c = _client()
            assert c.send(NUMBER, "Hi", client_ref="r1")["code"] == "ERR003"
            assert c.send(NUMBER, "Hi", client_ref="r1")["result"] == "OK"
        assert m.call_count == 2

    def test_ref_over_128_chars_rejected_nothing_sent(self):
        with patch("kwtsms._core.urlopen") as m:
            result = _client().send(NUMBER, "Hi", client_ref="x" * 129)
        assert result["result"] == "ERROR"
        m.assert_not_called()

    def test_ref_128_chars_accepted(self):
        with patch("kwtsms._core.urlopen", return_value=_resp(OK)) as m:
            assert _client().send(NUMBER, "Hi", client_ref="x" * 128)["result"] == "OK"
        assert m.call_count == 1

    def test_memory_is_bounded(self):
        with patch("kwtsms._core.urlopen", return_value=_resp(OK)):
            c = _client()
            for i in range(1005):
                c.send(NUMBER, "Hi", client_ref=f"r{i}")
        assert len(c._refs) == 1000
        assert "r0" not in c._refs and "r1004" in c._refs


class _FailingSession:
    """Stand-in for aiohttp.ClientSession whose post() raises the given error."""

    def __init__(self, error):
        self._error = error

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def post(self, *args, **kwargs):
        raise self._error


def _async_send(error):
    import asyncio
    from kwtsms import _async
    with patch("kwtsms._async.aiohttp.ClientSession", return_value=_FailingSession(error)):
        return asyncio.run(_async._async_request("send", {"username": "u"}))


class TestAsyncUnknown:
    def test_reset_after_write_is_unknown(self):
        import asyncio

        import pytest
        aiohttp = pytest.importorskip("aiohttp")
        from kwtsms._core import UnknownOutcomeError
        for err in (aiohttp.ClientOSError(104, "reset"), aiohttp.ServerDisconnectedError(),
                    aiohttp.ClientPayloadError("cut"), asyncio.TimeoutError("t")):
            try:
                _async_send(err)
                raise AssertionError("no error raised")
            except UnknownOutcomeError:
                pass

    def test_pre_request_failures_stay_network(self):
        import pytest
        aiohttp = pytest.importorskip("aiohttp")
        from kwtsms._core import UnknownOutcomeError
        key = type("K", (), {"ssl": None, "host": "h", "port": 443})()
        for err in (aiohttp.ClientConnectorError(key, OSError("refused")),
                    aiohttp.ClientSSLError(key, OSError("tls")),
                    aiohttp.InvalidURL("bad")):
            try:
                _async_send(err)
                raise AssertionError("no error raised")
            except UnknownOutcomeError:
                raise AssertionError("must stay a network error")
            except RuntimeError:
                pass


class TestBulkCreditTotal:
    def test_fractional_credits_do_not_drift(self):
        numbers = [f"9655{i:07d}" for i in range(400)]
        part = {"result": "OK", "msg-id": "m", "numbers": 200, "points-charged": 0.1, "balance-after": 9}
        with patch("kwtsms._core.urlopen", side_effect=[_resp(part), _resp({**part, "points-charged": 0.2})]), \
                patch("kwtsms._core.time.sleep"):
            result = _client().send(numbers, "Hi")
        assert result["points-charged"] == 0.3


class TestBlockedNumbers:
    MANY = [f"9655{1000000 + i}" for i in range(450)]

    def test_err038_is_final_and_frees_the_reference(self):
        body = json.dumps({"result": "ERROR", "code": "ERR038", "description": "Blocked."}).encode()

        def refuse(*args, **kwargs):
            raise HTTPError("https://x/send/", 406, "Not Acceptable", {}, io.BytesIO(body))

        client = _client()
        with patch("kwtsms._core.urlopen", side_effect=refuse) as m:
            first = client.send(NUMBER, "Hi", client_ref="r1")
            assert m.call_count == 1
            second = client.send(NUMBER, "Hi", client_ref="r1")
        assert first["result"] == "ERROR"
        assert first["code"] == "ERR038"
        assert first["action"] == "The number does not accept SMS from kwtSMS. Nothing was charged. Do not send to this number again."
        assert second["code"] == "ERR038"
        assert m.call_count == 2

    def test_blocked_numbers_and_unknown_field_of_ok_answer(self):
        answer = dict(OK, **{"blocked-numbers": ["96550000002"], "new-field": {}})
        with patch("kwtsms._core.urlopen", return_value=_resp(answer)):
            result = _client().send(NUMBER, "Hi")
        assert result["result"] == "OK"
        assert result["blocked-numbers"] == ["96550000002"]

    def test_lists_of_all_batches_are_joined(self):
        answers = [_resp(dict(OK, **{"blocked-numbers": ["1"]})), _resp(OK),
                   _resp(dict(OK, **{"blocked-numbers": ["2"]}))]
        with patch("kwtsms._core.urlopen", side_effect=answers):
            result = _client().send(self.MANY, "Hi")
        assert result["blocked-numbers"] == ["1", "2"]

    def test_blocked_numbers_that_is_not_a_list_is_ignored(self):
        for bad in ("96550000002", 5, {"a": 1}, None):
            answer = _resp(dict(OK, **{"blocked-numbers": bad}))
            with patch("kwtsms._core.urlopen", return_value=answer):
                assert _client().send(NUMBER, "Hi")["result"] == "OK"
                result = _client().send(self.MANY, "Hi")
            assert result["result"] == "OK"
            assert "blocked-numbers" not in result
