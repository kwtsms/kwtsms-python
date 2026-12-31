"""Unknown outcome and client_ref behaviour of send()."""
import asyncio
import http.client
import io
import json
import socket
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest.mock import MagicMock, patch
from urllib.error import HTTPError, URLError

import pytest

from kwtsms import AsyncKwtSMS, KwtSMS
from kwtsms._core import UnknownOutcomeError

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


def _raw(body: bytes):
    r = _resp({})
    r.read.return_value = body
    return r


def _assert_reused(result):
    assert result == {
        "result": "ERROR",
        "code": "REFERENCE_REUSED",
        "description": "This client reference was already used for a different message.",
        "action": "Use a new reference for each new message.",
    }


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
        numbers = [f"9655{i:07d}" for i in range(1050)]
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
        numbers = [f"9655{i:07d}" for i in range(1000)]
        part = {"result": "OK", "msg-id": "m", "numbers": 500, "points-charged": 0.1, "balance-after": 9}
        with patch("kwtsms._core.urlopen", side_effect=[_resp(part), _resp({**part, "points-charged": 0.2})]), \
                patch("kwtsms._core.time.sleep"):
            result = _client().send(numbers, "Hi")
        assert result["points-charged"] == 0.3


def _bulk(outcomes, **kw):
    nums = [f"9659{i:07d}" for i in range(501)]
    with patch("kwtsms._core._request", side_effect=outcomes) as req, patch("kwtsms._core.time.sleep"):
        return _bulk_client().send(nums, "Hi", **kw), req.call_count


def _bulk_client():
    return KwtSMS("python_username", "python_password", log_file="", test_mode=True)


def test_client_ref_over_500_numbers_sends_nothing():
    r, calls = _bulk([], client_ref="r1")
    assert (r["result"], r["code"], calls) == ("ERROR", "ERR_INVALID_INPUT", 0)


def test_client_ref_with_500_numbers_is_accepted():
    nums = [f"9659{i:07d}" for i in range(500)]
    ok = {"result": "OK", "msg-id": "a", "numbers": 500, "points-charged": 500, "balance-after": 1}
    with patch("kwtsms._core._request", return_value=ok) as req:
        assert _bulk_client().send(nums, "Hi", client_ref="r1")["result"] == "OK"
    assert req.call_count == 1


def test_bulk_nothing_accepted_and_one_lost_is_unknown():
    r, calls = _bulk([{"result": "ERROR", "code": "ERR010", "description": "x"}, UnknownOutcomeError("no answer")])
    assert (r["result"], r["code"], calls) == ("ERROR", "UNKNOWN_OUTCOME", 2)
    assert "Sending Queue" in r["action"]
    assert [e["code"] for e in r["errors"]] == ["ERR010", "UNKNOWN_OUTCOME"]


def test_bulk_all_refused_has_no_unknown_code():
    r, _ = _bulk([{"result": "ERROR", "code": "ERR010", "description": "x"}] * 2)
    assert r["result"] == "ERROR" and r.get("code") != "UNKNOWN_OUTCOME"


class TestReferenceContent:
    @pytest.mark.parametrize("args", [
        (NUMBER, "Other code", None),
        ("96550000002", "Hi", None),
        (NUMBER, "Hi", "OTHER"),
    ])
    def test_finished_ref_with_other_content_is_refused(self, args):
        with patch("kwtsms._core.urlopen", return_value=_resp(OK)) as m:
            c = _client()
            c.send(NUMBER, "Hi", client_ref="r1")
            _assert_reused(c.send(args[0], args[1], sender=args[2], client_ref="r1"))
        assert m.call_count == 1

    def test_other_test_flag_is_refused(self):
        with patch("kwtsms._core.urlopen", return_value=_resp(OK)) as m:
            c = _client()
            c.send(NUMBER, "Hi", client_ref="r1")
            c.test_mode = False
            _assert_reused(c.send(NUMBER, "Hi", client_ref="r1"))
        assert m.call_count == 1

    def test_running_ref_with_other_content_is_refused(self):
        c = _client()
        inner = []

        def during_send(*_a, **_k):
            inner.append(c.send(NUMBER, "Other", client_ref="r1"))
            return _resp(OK)

        with patch("kwtsms._core.urlopen", side_effect=during_send) as m:
            assert c.send(NUMBER, "Hi", client_ref="r1")["result"] == "OK"
        _assert_reused(inner[0])
        assert m.call_count == 1

    def test_order_and_duplicates_of_numbers_do_not_matter(self):
        with patch("kwtsms._core.urlopen", return_value=_resp(OK)) as m:
            c = _client()
            c.send([NUMBER, "96550000002"], "Hi", client_ref="r1")
            again = c.send(["96550000002", NUMBER, "+" + NUMBER], "Hi", client_ref="r1")
        assert again["already_sent"] is True
        assert m.call_count == 1

    def test_limit_never_drops_a_running_ref(self):
        c = _client()
        inner = []
        busy = []

        def during_send(*_a, **_k):
            if not busy:
                busy.append(1)
                for i in range(1005):
                    c.send(NUMBER, "Hi", client_ref=f"n{i}")
                inner.append(c.send(NUMBER, "Hi", client_ref="slow"))
            return _resp(OK)

        with patch("kwtsms._core.urlopen", side_effect=during_send) as m:
            c.send(NUMBER, "Hi", client_ref="slow")
        assert inner[0]["code"] == "SEND_IN_PROGRESS"
        assert m.call_count == 1006
        assert len(c._refs) == 1000

    def test_store_grows_when_nothing_is_finished(self):
        c = _client()
        for i in range(1002):
            assert c._ref_begin(f"p{i}", "x") is None
        assert c._ref_begin("p0", "x")["code"] == "SEND_IN_PROGRESS"

    def test_interrupted_send_keeps_the_ref_unknown(self):
        c = _client()
        with patch("kwtsms._core.urlopen", side_effect=KeyboardInterrupt) as m:
            with pytest.raises(KeyboardInterrupt):
                c.send(NUMBER, "Hi", client_ref="r1")
            _assert_unknown(c.send(NUMBER, "Hi", client_ref="r1"))
        assert m.call_count == 1


BAD_REPLIES = [b"[]", b"null", b'"ok"', b"42", b'{"message":"bad gateway"}', b"\xff\xfe{"]


class TestUnusableReply:
    @pytest.mark.parametrize("body", BAD_REPLIES)
    def test_200_is_unknown_and_ref_is_kept(self, body):
        with patch("kwtsms._core.urlopen", return_value=_raw(body)) as m:
            c = _client()
            _assert_unknown(c.send(NUMBER, "Hi", client_ref="r1"))
            _assert_unknown(c.send(NUMBER, "Hi", client_ref="r1"))
        assert m.call_count == 1

    @pytest.mark.parametrize("status", [502, 504])
    @pytest.mark.parametrize("body", BAD_REPLIES)
    def test_5xx_is_unknown(self, status, body):
        err = HTTPError("https://x/send/", status, "Bad Gateway", {}, io.BytesIO(body))
        with patch("kwtsms._core.urlopen", side_effect=err):
            _assert_unknown(_client().send(NUMBER, "Hi"))

    def test_error_code_with_5xx_stays_that_code(self):
        body = b'{"result":"ERROR","code":"ERR003","description":"x"}'
        err = HTTPError("https://x/send/", 502, "Bad Gateway", {}, io.BytesIO(body))
        with patch("kwtsms._core.urlopen", side_effect=err):
            assert _client().send(NUMBER, "Hi")["code"] == "ERR003"

    @pytest.mark.parametrize("body", [b"[]", b"\xff\xfe{"])
    def test_other_calls_do_not_crash(self, body):
        with patch("kwtsms._core.urlopen", return_value=_raw(body)):
            ok, balance, error = _client().verify()
        assert ok is False and error

    @pytest.mark.parametrize("body", BAD_REPLIES)
    def test_bulk_keeps_sent_batches_and_goes_on(self, body):
        numbers = [f"9655{i:07d}" for i in range(1050)]
        with patch("kwtsms._core.urlopen", side_effect=[_resp(OK), _raw(body), _resp(OK)]) as m, \
                patch("kwtsms._core.time.sleep"):
            result = _client().send(numbers, "Hi")
        assert m.call_count == 3
        assert result["result"] == "PARTIAL"
        assert result["msg-ids"] == ["abc", "abc"]
        assert [(e["batch"], e["code"]) for e in result["errors"]] == [(2, "UNKNOWN_OUTCOME")]


class TestSyncRedirect:
    """The sync client against a local server: a redirect on send is not followed."""

    @pytest.mark.parametrize("body", [b"", b'{"result":"ERROR","code":"ERR003"}'])
    @pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
    def test_send_is_unknown_and_nothing_follows(self, status, body):
        hits = []

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                self.rfile.read(int(self.headers.get("Content-Length", 0)))
                hits.append(self.command)
                code, data = (status, body) if len(hits) == 1 else (200, json.dumps(OK).encode())
                self.send_response(code)
                self.send_header("Content-Length", str(len(data)))
                if 300 <= code < 400:
                    self.send_header("Location", "/again/")
                self.end_headers()
                self.wfile.write(data)

            do_GET = do_POST

            def log_message(self, *_a):
                pass

        server = HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            with patch("kwtsms._core.BASE_URL", f"http://127.0.0.1:{server.server_port}/"):
                _assert_unknown(_client().send(NUMBER, "Hi"))
        finally:
            server.shutdown()
            server.server_close()
        assert hits == ["POST"]


class TestAsyncReply:
    """The async client against a local server: same rules, and no redirect is followed."""

    @pytest.mark.parametrize("status,body", [
        (200, b"[]"), (200, b"null"), (200, b'"ok"'), (502, b'{"message":"x"}'),
        (504, b"\xff\xfe{"), (200, b"\xff\xfe{"), (307, b""), (308, b""),
    ])
    def test_send_is_unknown_and_posted_once(self, status, body):
        pytest.importorskip("aiohttp")
        hits = []

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                hits.append(self.path)
                self.rfile.read(int(self.headers["Content-Length"]))
                code, data = (status, body) if len(hits) == 1 else (200, json.dumps(OK).encode())
                self.send_response(code)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(data)))
                if 300 <= code < 400:
                    self.send_header("Location", "/again/")
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *_a):
                pass

        server = HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            with patch("kwtsms._async.BASE_URL", f"http://127.0.0.1:{server.server_port}/"):
                sms = AsyncKwtSMS("u", "p", sender_id="TEST", test_mode=True)
                _assert_unknown(asyncio.run(sms.send(NUMBER, "Hi")))
        finally:
            server.shutdown()
            server.server_close()
        assert len(hits) == 1


NO_VERDICT = [
    (300, b'{"result":"ERROR","code":"ERR010","description":"x"}'),
    (307, b'{"result":"ERROR","code":"ERR010","description":"x"}'),
    (307, b'{"result":"OK","msg-id":"m1","numbers":1,"points-charged":1,"balance-after":9}'),
    (200, b'{"result":null,"code":"ERR010"}'),
    (500, b'{"result":null,"code":"ERR010"}'),
    (200, b'{"result":null}'),
    (500, b'{"result":"OK","msg-id":"m1","numbers":1,"points-charged":1,"balance-after":9}'),
    (503, b'{"result":"ERROR","code":"X1"}'),
]


@pytest.mark.parametrize("status,body", NO_VERDICT)
def test_sync_reply_that_is_no_verdict_is_unknown_and_kept(status, body):
    if status < 300:
        kw = {"return_value": _raw(body)}
    else:
        kw = {"side_effect": HTTPError("https://x/send/", status, "x", {}, io.BytesIO(body))}
    with patch("kwtsms._core.urlopen", **kw) as m:
        c = _client()
        _assert_unknown(c.send(NUMBER, "Hi", client_ref="r1"))
        _assert_unknown(c.send(NUMBER, "Hi", client_ref="r1"))
    assert m.call_count == 1


@pytest.mark.parametrize("status,body", NO_VERDICT)
def test_async_reply_that_is_no_verdict_is_unknown(status, body):
    web = pytest.importorskip("aiohttp.web")
    from aiohttp.test_utils import TestServer

    async def run():
        async def handler(_request):
            return web.Response(status=status, body=body, content_type="application/json")

        app = web.Application()
        app.router.add_post("/API/send/", handler)
        async with TestServer(app) as server:
            with patch("kwtsms._async.BASE_URL", str(server.make_url("/API/"))):
                return await AsyncKwtSMS("u", "p", test_mode=True, log_file="").send(NUMBER, "Hi")

    _assert_unknown(asyncio.run(run()))


class TestBlockedNumbers:
    MANY = [f"9655{1000000 + i}" for i in range(1050)]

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
