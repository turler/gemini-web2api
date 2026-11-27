import http.client
from email.message import Message
import io
import json
import os
import sys
import tempfile
import threading
import unittest
from unittest import mock
from urllib.parse import parse_qs

from gemini_web2api import __main__ as cli_main
from gemini_web2api.accounts import Account, AccountPool, parse_accounts
from gemini_web2api.config import CONFIG, DEFAULT_CONFIG
from gemini_web2api.cookiesrc import AuthError
from gemini_web2api.gemini import UpstreamAuthError, UpstreamRateLimited
from gemini_web2api.server import GeminiHandler, MultiAccountRuntime, ThreadedServer
from gemini_web2api.session import AccountSession, EmailMismatch, SessionInfo


SECRET_COOKIE_A = "SECRET_1PSID_ACCOUNT_A_99999"
SECRET_COOKIE_B = "SECRET_1PSID_ACCOUNT_B_88888"


class FakeClock:
    def __init__(self, start: float = 1000.0):
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, sec: float) -> None:
        self.now += sec


class FakeSession:
    """In-memory AccountSession stand-in for deterministic server integration tests."""

    def __init__(self, account: Account, cookie_secret: str, xsrf: str, bl: str, sapisid: str = "SAP_FAKE"):
        self.account = account
        self.cookie_secret = cookie_secret
        self.xsrf = xsrf
        self.bl = bl
        self.sapisid = sapisid
        self.info_calls: list[bool] = []
        self.merged_set_cookies: list[list[str]] = []
        self.info_side_effect = None
        self._info_obj = SessionInfo(
            account=account,
            cookie_header=f"__Secure-1PSID={cookie_secret}; SAPISID={sapisid}",
            xsrf=xsrf,
            bl=bl,
            sapisid=sapisid,
            fetched_at=1000.0,
        )

    def info(self, force: bool = False) -> SessionInfo:
        self.info_calls.append(force)
        if self.info_side_effect is not None:
            effect = self.info_side_effect
            if callable(effect):
                res = effect(force)
                if res is not None:
                    return res
            elif isinstance(effect, Exception):
                raise effect
        return self._info_obj

    def merge_set_cookies(self, set_cookie_headers: list[str]) -> None:
        self.merged_set_cookies.append(list(set_cookie_headers))


def _make_wrb_body(text: str) -> bytes:
    inner_payload = json.dumps(["pad" * 10, None, None, None, [[None, [text]]]])
    line = json.dumps([["wrb.fr", None, inner_payload]]) + (" " * 200)
    return line.encode("utf-8")


class MultiAccountServerTests(unittest.TestCase):
    def setUp(self):
        self.original_config = dict(CONFIG)
        CONFIG["api_keys"] = []
        CONFIG["log_requests"] = False
        CONFIG["retry_attempts"] = 1
        CONFIG["retry_delay_sec"] = 0
        self._servers: list[tuple[ThreadedServer, threading.Thread]] = []

    def tearDown(self):
        for srv, thread in self._servers:
            rt = getattr(srv, "runtime", None)
            if rt is not None:
                rt.stop()
            srv.shutdown()
            srv.server_close()
            thread.join(timeout=5)
        CONFIG.clear()
        CONFIG.update(self.original_config)

    def _start_server(self, runtime: MultiAccountRuntime | None = None) -> int:
        srv = ThreadedServer(("127.0.0.1", 0), GeminiHandler, runtime=runtime)
        thread = threading.Thread(
            target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
        )
        thread.start()
        self._servers.append((srv, thread))
        return srv.server_address[1]

    def _make_two_account_runtime(self, *, max_failover: int = 1, max_concurrency: int = 2, cooldown_sec: float = 60.0):
        clock = FakeClock()
        acct_a = Account("a@gmail.com", 4)
        acct_b = Account("b@gmail.com", 2)
        pool = AccountPool(
            [acct_a, acct_b],
            max_concurrency=max_concurrency,
            cooldown_sec=cooldown_sec,
            acquire_timeout_sec=5.0,
            clock=clock,
        )
        sess_a = FakeSession(acct_a, SECRET_COOKIE_A, "XSRF_A", "bl_A", "SAP_A")
        sess_b = FakeSession(acct_b, SECRET_COOKIE_B, "XSRF_B", "bl_B", "SAP_B")
        rt = MultiAccountRuntime(
            pool,
            {"a@gmail.com": sess_a, "b@gmail.com": sess_b},
            max_failover=max_failover,
            refresh_sec=300.0,
            cookie_source_label="cdp (http://127.0.0.1:19222)",
        )
        return rt, clock, sess_a, sess_b

    def _request(self, port: int, method: str, path: str, payload=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        req_headers = dict(headers or {})
        body = None
        if payload is not None:
            body = json.dumps(payload).encode("utf-8")
            req_headers.setdefault("Content-Type", "application/json")
        conn.request(method, path, body=body, headers=req_headers)
        resp = conn.getresponse()
        raw = resp.read().decode("utf-8")
        resp_headers = dict(resp.getheaders())
        conn.close()
        return resp.status, resp_headers, raw

    # ─── AC-6 ────────────────────────────────────────────────────────────────

    def test_chat_uses_leased_account_u_index_headers_xsrf_bl_and_sets_response_header(self):
        rt, _clock, sess_a, _sess_b = self._make_two_account_runtime()
        port = self._start_server(rt)
        captured = []

        def fake_urlopen(req, context=None, timeout=180):
            captured.append(req)
            resp = mock.MagicMock()
            resp.geturl.return_value = req.full_url
            hdrs = Message()
            hdrs.add_header("Set-Cookie", "SIDCC=NEW_A; Path=/")
            resp.headers = hdrs
            resp.read.return_value = _make_wrb_body("hello from account A")
            return resp

        with mock.patch("gemini_web2api.gemini.urllib.request.urlopen", side_effect=fake_urlopen):
            status, headers, body = self._request(
                port,
                "POST",
                "/v1/chat/completions",
                {
                    "model": "gemini-3.6-flash",
                    "messages": [{"role": "user", "content": "hi"}],
                },
            )

        self.assertEqual(status, 200)
        self.assertEqual(headers.get("X-Gemini-Account"), "a@gmail.com")
        self.assertEqual(json.loads(body)["choices"][0]["message"]["content"], "hello from account A")
        self.assertEqual(len(captured), 1)
        req = captured[0]
        self.assertIn("/u/4/_/BardChatUi/", req.full_url)
        self.assertIn("bl=bl_A", req.full_url)
        req_headers = {k.lower(): v for k, v in req.header_items()}
        self.assertEqual(req_headers["x-goog-authuser"], "4")
        self.assertEqual(req_headers["cookie"], sess_a._info_obj.cookie_header)
        self.assertEqual(parse_qs(req.data.decode("utf-8"))["at"], ["XSRF_A"])
        self.assertEqual(sess_a.merged_set_cookies, [["SIDCC=NEW_A; Path=/"]])

    def test_pin_body_beats_header_and_is_stripped_before_prompt_and_unknown_pin_400(self):
        rt, _clock, _sess_a, _sess_b = self._make_two_account_runtime()
        port = self._start_server(rt)
        seen_prompts = []

        def fake_generate(prompt, model_id, think_mode, file_refs, extra_fields, *, session=None, on_set_cookie=None):
            seen_prompts.append((prompt, session.account.email))
            return f"ok:{session.account.email}"

        with mock.patch("gemini_web2api.server.generate", side_effect=fake_generate):
            # Body pin beats header pin
            status, headers, body = self._request(
                port,
                "POST",
                "/v1/chat/completions",
                {
                    "model": "gemini-3.6-flash",
                    "account": "b@gmail.com",
                    "messages": [{"role": "user", "content": "ping"}],
                },
                headers={"X-Gemini-Account": "a@gmail.com"},
            )
            self.assertEqual(status, 200)
            self.assertEqual(headers.get("X-Gemini-Account"), "b@gmail.com")
            self.assertEqual(seen_prompts[-1][1], "b@gmail.com")
            self.assertNotIn("b@gmail.com", seen_prompts[-1][0])

            # Header pin works when body pin absent
            status2, headers2, _ = self._request(
                port,
                "POST",
                "/v1/chat/completions",
                {
                    "model": "gemini-3.6-flash",
                    "messages": [{"role": "user", "content": "ping2"}],
                },
                headers={"X-Gemini-Account": "b@gmail.com"},
            )
            self.assertEqual(status2, 200)
            self.assertEqual(headers2.get("X-Gemini-Account"), "b@gmail.com")

            # Unknown pin -> 400 invalid_request
            status3, _, body3 = self._request(
                port,
                "POST",
                "/v1/chat/completions",
                {
                    "model": "gemini-3.6-flash",
                    "account": "unknown@gmail.com",
                    "messages": [{"role": "user", "content": "ping"}],
                },
            )
            self.assertEqual(status3, 400)
            self.assertEqual(json.loads(body3)["error"]["code"], "invalid_request")

            # Forbidden pin -> 400 invalid_request
            status4, _, body4 = self._request(
                port,
                "POST",
                "/v1/chat/completions",
                {
                    "model": "gemini-3.6-flash",
                    "account": "blocked-demo@gmail.com",
                    "messages": [{"role": "user", "content": "ping"}],
                },
            )
            self.assertEqual(status4, 400)
            self.assertEqual(json.loads(body4)["error"]["code"], "invalid_request")

    def test_responses_and_google_generate_work_in_multi_account_mode(self):
        rt, _clock, _sess_a, _sess_b = self._make_two_account_runtime()
        port = self._start_server(rt)

        def fake_generate(prompt, model_id, think_mode, file_refs, extra_fields, *, session=None, on_set_cookie=None):
            return f"reply from {session.account.email}"

        def fake_stream(prompt, model_id, think_mode, file_refs, extra_fields, *, session=None, on_set_cookie=None):
            yield f"chunk from {session.account.email}"

        with mock.patch("gemini_web2api.server.generate", side_effect=fake_generate), \
             mock.patch("gemini_web2api.server.generate_stream", side_effect=fake_stream):
            s1, h1, b1 = self._request(
                port,
                "POST",
                "/v1/responses",
                {"model": "gemini-3.6-flash", "input": "hello"},
            )
            self.assertEqual(s1, 200)
            self.assertIn(h1.get("X-Gemini-Account"), {"a@gmail.com", "b@gmail.com"})
            self.assertIn("reply from", b1)

            s2, h2, b2 = self._request(
                port,
                "POST",
                "/v1/responses",
                {"model": "gemini-3.6-flash", "input": "hello stream", "stream": True},
            )
            self.assertEqual(s2, 200)
            self.assertIn(h2.get("X-Gemini-Account"), {"a@gmail.com", "b@gmail.com"})
            self.assertIn("response.completed", b2)

            s3, h3, b3 = self._request(
                port,
                "POST",
                "/v1beta/models/gemini-3.6-flash:generateContent",
                {"contents": [{"role": "user", "parts": [{"text": "hi google"}]}]},
            )
            self.assertEqual(s3, 200)
            self.assertIn(h3.get("X-Gemini-Account"), {"a@gmail.com", "b@gmail.com"})
            self.assertIn("reply from", b3)

            s4, h4, b4 = self._request(
                port,
                "POST",
                "/v1beta/models/gemini-3.6-flash:streamGenerateContent",
                {"contents": [{"role": "user", "parts": [{"text": "hi google stream"}]}]},
            )
            self.assertEqual(s4, 200)
            self.assertIn(h4.get("X-Gemini-Account"), {"a@gmail.com", "b@gmail.com"})
            self.assertIn("chunk from", b4)

    # ─── AC-7 ────────────────────────────────────────────────────────────────

    def test_429_unpinned_fails_over_to_b_and_puts_a_in_cooldown(self):
        rt, _clock, _sess_a, _sess_b = self._make_two_account_runtime()
        port = self._start_server(rt)

        def fake_generate(prompt, model_id, think_mode, file_refs, extra_fields, *, session=None, on_set_cookie=None):
            if session.account.email == "a@gmail.com":
                raise UpstreamRateLimited("HTTP 429")
            return "served by B"

        with mock.patch("gemini_web2api.server.generate", side_effect=fake_generate):
            status, headers, body = self._request(
                port,
                "POST",
                "/v1/chat/completions",
                {"model": "gemini-3.6-flash", "messages": [{"role": "user", "content": "hi"}]},
            )

        self.assertEqual(status, 200)
        self.assertEqual(headers.get("X-Gemini-Account"), "b@gmail.com")
        self.assertEqual(json.loads(body)["choices"][0]["message"]["content"], "served by B")

        s_acc, _, b_acc = self._request(port, "GET", "/v1/accounts")
        self.assertEqual(s_acc, 200)
        rows = {row["email"]: row for row in json.loads(b_acc)["data"]}
        self.assertEqual(rows["a@gmail.com"]["status"], "cooldown")
        self.assertEqual(rows["b@gmail.com"]["status"], "ok")

    def test_429_pinned_to_a_returns_503_and_never_calls_b(self):
        rt, _clock, _sess_a, _sess_b = self._make_two_account_runtime()
        port = self._start_server(rt)
        calls = []

        def fake_generate(prompt, model_id, think_mode, file_refs, extra_fields, *, session=None, on_set_cookie=None):
            calls.append(session.account.email)
            if session.account.email == "a@gmail.com":
                raise UpstreamRateLimited("HTTP 429")
            return "should not happen"

        with mock.patch("gemini_web2api.server.generate", side_effect=fake_generate):
            status, _, body = self._request(
                port,
                "POST",
                "/v1/chat/completions",
                {
                    "model": "gemini-3.6-flash",
                    "account": "a@gmail.com",
                    "messages": [{"role": "user", "content": "hi"}],
                },
            )

        self.assertEqual(status, 503)
        err = json.loads(body)["error"]
        self.assertEqual(err["code"], "no_account_available")
        self.assertIn("cooldown", err["message"])
        self.assertEqual(calls, ["a@gmail.com"])

    def test_auth_error_retries_once_forced_on_same_account_then_fails_over(self):
        # Subcase 1: A fails once with UpstreamAuthError, succeeds on forced refresh -> stays on A
        rt1, _clock1, sess_a1, _sess_b1 = self._make_two_account_runtime()
        port1 = self._start_server(rt1)
        a_attempts = 0
        b_calls = 0

        def fake_gen_recover(prompt, model_id, think_mode, file_refs, extra_fields, *, session=None, on_set_cookie=None):
            nonlocal a_attempts, b_calls
            if session.account.email == "a@gmail.com":
                a_attempts += 1
                if a_attempts == 1:
                    raise UpstreamAuthError("HTTP 401")
                return "recovered on A"
            b_calls += 1
            return "from B"

        with mock.patch("gemini_web2api.server.generate", side_effect=fake_gen_recover):
            status, headers, body = self._request(
                port1,
                "POST",
                "/v1/chat/completions",
                {"model": "gemini-3.6-flash", "messages": [{"role": "user", "content": "hi"}]},
            )

        self.assertEqual(status, 200)
        self.assertEqual(headers.get("X-Gemini-Account"), "a@gmail.com")
        self.assertEqual(json.loads(body)["choices"][0]["message"]["content"], "recovered on A")
        self.assertEqual(sess_a1.info_calls, [False, True])
        self.assertEqual(b_calls, 0)

        # Subcase 2: A fails twice -> A marked invalid, fails over to B
        rt2, _clock2, sess_a2, _sess_b2 = self._make_two_account_runtime()
        port2 = self._start_server(rt2)

        def fake_gen_fail_twice(prompt, model_id, think_mode, file_refs, extra_fields, *, session=None, on_set_cookie=None):
            if session.account.email == "a@gmail.com":
                raise UpstreamAuthError("HTTP 401")
            return "failed over to B"

        with mock.patch("gemini_web2api.server.generate", side_effect=fake_gen_fail_twice):
            status2, headers2, body2 = self._request(
                port2,
                "POST",
                "/v1/chat/completions",
                {"model": "gemini-3.6-flash", "messages": [{"role": "user", "content": "hi"}]},
            )

        self.assertEqual(status2, 200)
        self.assertEqual(headers2.get("X-Gemini-Account"), "b@gmail.com")
        self.assertEqual(json.loads(body2)["choices"][0]["message"]["content"], "failed over to B")
        self.assertEqual(sess_a2.info_calls, [False, True])
        rows = {row["email"]: row for row in rt2.pool.snapshot()}
        self.assertEqual(rows["a@gmail.com"]["status"], "invalid")

    def test_email_mismatch_marks_invalid_at_once_without_same_account_retry(self):
        rt, _clock, sess_a, _sess_b = self._make_two_account_runtime()
        sess_a.info_side_effect = EmailMismatch("expected a@gmail.com, found 2 gmail address(es)")
        port = self._start_server(rt)

        def fake_generate(prompt, model_id, think_mode, file_refs, extra_fields, *, session=None, on_set_cookie=None):
            return f"ok:{session.account.email}"

        with mock.patch("gemini_web2api.server.generate", side_effect=fake_generate):
            status, headers, body = self._request(
                port,
                "POST",
                "/v1/chat/completions",
                {"model": "gemini-3.6-flash", "messages": [{"role": "user", "content": "hi"}]},
            )

        self.assertEqual(status, 200)
        self.assertEqual(headers.get("X-Gemini-Account"), "b@gmail.com")
        self.assertEqual(sess_a.info_calls, [False])
        rows = {row["email"]: row for row in rt.pool.snapshot()}
        self.assertEqual(rows["a@gmail.com"]["status"], "invalid")

    # ─── AC-8 ────────────────────────────────────────────────────────────────

    def test_stream_failure_before_first_byte_fails_over(self):
        rt, _clock, _sess_a, _sess_b = self._make_two_account_runtime()
        port = self._start_server(rt)

        def fake_stream(prompt, model_id, think_mode, file_refs, extra_fields, *, session=None, on_set_cookie=None):
            if session.account.email == "a@gmail.com":
                def _fail_gen():
                    raise UpstreamRateLimited("HTTP 429")
                    yield ""  # pragma: no cover
                return _fail_gen()
            return iter(["hel", "lo"])

        with mock.patch("gemini_web2api.server.generate_stream", side_effect=fake_stream):
            status, headers, body = self._request(
                port,
                "POST",
                "/v1/chat/completions",
                {
                    "model": "gemini-3.6-flash",
                    "messages": [{"role": "user", "content": "hi"}],
                    "stream": True,
                },
            )

        self.assertEqual(status, 200)
        self.assertEqual(headers.get("X-Gemini-Account"), "b@gmail.com")
        chunks = [
            json.loads(line[len("data: "):])
            for line in body.splitlines()
            if line.startswith("data: {")
        ]
        self.assertEqual(chunks[0]["choices"][0]["delta"], {"role": "assistant"})
        self.assertEqual(chunks[1]["choices"][0]["delta"], {"content": "hel"})
        self.assertEqual(chunks[2]["choices"][0]["delta"], {"content": "lo"})
        self.assertTrue(body.endswith("data: [DONE]\n\n"))
        rows = {row["email"]: row for row in rt.pool.snapshot()}
        self.assertEqual(rows["a@gmail.com"]["status"], "cooldown")

    def test_stream_failure_after_first_byte_not_retried(self):
        rt, _clock, _sess_a, _sess_b = self._make_two_account_runtime()
        port = self._start_server(rt)
        called_accounts = []

        def fake_stream(prompt, model_id, think_mode, file_refs, extra_fields, *, session=None, on_set_cookie=None):
            called_accounts.append(session.account.email)
            def _partial_gen():
                yield "part1"
                raise UpstreamRateLimited("HTTP 429")
            return _partial_gen()

        with mock.patch("gemini_web2api.server.generate_stream", side_effect=fake_stream):
            status, headers, body = self._request(
                port,
                "POST",
                "/v1/chat/completions",
                {
                    "model": "gemini-3.6-flash",
                    "messages": [{"role": "user", "content": "hi"}],
                    "stream": True,
                },
            )

        self.assertEqual(status, 200)
        self.assertEqual(headers.get("X-Gemini-Account"), "a@gmail.com")
        self.assertIn("part1", body)
        self.assertFalse(body.endswith("data: [DONE]\n\n"))
        self.assertEqual(called_accounts, ["a@gmail.com"])
        rows = {row["email"]: row for row in rt.pool.snapshot()}
        self.assertEqual(rows["a@gmail.com"]["status"], "cooldown")

    # ─── AC-9 ────────────────────────────────────────────────────────────────

    def test_tool_calling_non_stream_and_stream_in_multi_account_mode(self):
        rt, _clock, _sess_a, _sess_b = self._make_two_account_runtime()
        port = self._start_server(rt)
        tool_reply = '```json\n{"tool_calls":[{"name":"get_weather","arguments":{"city":"Hanoi"}}]}\n```'
        tools_spec = [
            {
                "type": "function",
                "function": {
                    "name": "get_weather",
                    "description": "Get weather",
                    "parameters": {"type": "object", "properties": {"city": {"type": "string"}}},
                },
            }
        ]

        with mock.patch("gemini_web2api.server.generate", return_value=tool_reply):
            s1, h1, b1 = self._request(
                port,
                "POST",
                "/v1/chat/completions",
                {
                    "model": "gemini-3.6-flash",
                    "messages": [{"role": "user", "content": "weather in Hanoi?"}],
                    "tools": tools_spec,
                    "stream": False,
                },
            )
            self.assertEqual(s1, 200)
            self.assertIn(h1.get("X-Gemini-Account"), {"a@gmail.com", "b@gmail.com"})
            choice1 = json.loads(b1)["choices"][0]
            self.assertEqual(choice1["finish_reason"], "tool_calls")
            self.assertEqual(choice1["message"]["tool_calls"][0]["function"]["name"], "get_weather")

            s2, h2, b2 = self._request(
                port,
                "POST",
                "/v1/chat/completions",
                {
                    "model": "gemini-3.6-flash",
                    "messages": [{"role": "user", "content": "weather in Hanoi?"}],
                    "tools": tools_spec,
                    "stream": True,
                },
            )
            self.assertEqual(s2, 200)
            self.assertIn(h2.get("X-Gemini-Account"), {"a@gmail.com", "b@gmail.com"})
            chunks = [
                json.loads(line[len("data: "):])
                for line in b2.splitlines()
                if line.startswith("data: {")
            ]
            self.assertIsNone(chunks[0]["choices"][0]["finish_reason"])
            self.assertEqual(chunks[0]["choices"][0]["delta"]["tool_calls"][0]["function"]["name"], "get_weather")
            self.assertEqual(chunks[-1]["choices"][0]["finish_reason"], "tool_calls")
            self.assertTrue(b2.endswith("data: [DONE]\n\n"))

    # ─── AC-10 ───────────────────────────────────────────────────────────────

    def test_healthz_and_accounts_single_vs_multi_mode(self):
        CONFIG["api_keys"] = ["sk-secret"]
        CONFIG["log_requests"] = True

        # Single-account mode
        single_port = self._start_server(runtime=None)
        stderr_buf = io.StringIO()
        with mock.patch("sys.stderr", stderr_buf):
            s_h, _, b_h = self._request(single_port, "GET", "/healthz")
            self.assertEqual(s_h, 200)
            self.assertEqual(json.loads(b_h), {"ok": True})

            s_a_unauth, _, _ = self._request(single_port, "GET", "/v1/accounts")
            self.assertEqual(s_a_unauth, 401)
            s_a_auth, _, _ = self._request(
                single_port, "GET", "/v1/accounts", headers={"Authorization": "Bearer sk-secret"}
            )
            self.assertEqual(s_a_auth, 404)

            # Multi-account mode
            rt, _clock, _sess_a, _sess_b = self._make_two_account_runtime()
            multi_port = self._start_server(runtime=rt)
            s_unauth, _, _ = self._request(multi_port, "GET", "/v1/accounts")
            self.assertEqual(s_unauth, 401)

            s_ok, _, b_ok = self._request(
                multi_port, "GET", "/v1/accounts", headers={"Authorization": "Bearer sk-secret"}
            )
            self.assertEqual(s_ok, 200)
            self.assertNotIn(SECRET_COOKIE_A, b_ok)
            self.assertNotIn(SECRET_COOKIE_B, b_ok)
            payload = json.loads(b_ok)
            self.assertEqual(payload["object"], "list")
            self.assertEqual(len(payload["data"]), 2)

            s_hz, _, b_hz = self._request(multi_port, "GET", "/healthz")
            self.assertEqual(s_hz, 200)
            self.assertEqual(json.loads(b_hz), {"ok": True, "accounts_ok": 2})

            # All accounts unavailable -> 503
            rt.pool.mark_cooldown("a@gmail.com", "429")
            rt.pool.mark_invalid("b@gmail.com", "expired")
            s_hz_down, _, b_hz_down = self._request(multi_port, "GET", "/healthz")
            self.assertEqual(s_hz_down, 503)
            self.assertEqual(json.loads(b_hz_down), {"ok": False, "accounts_ok": 0})

        logs = stderr_buf.getvalue()
        self.assertNotIn(SECRET_COOKIE_A, logs)
        self.assertNotIn(SECRET_COOKIE_B, logs)

    def test_failover_budget_exhausted_returns_502_and_all_unavailable_returns_503(self):
        rt, _clock, _sess_a, _sess_b = self._make_two_account_runtime(max_failover=1)
        port = self._start_server(rt)

        with mock.patch("gemini_web2api.server.generate", side_effect=UpstreamRateLimited("HTTP 429")):
            s1, _, b1 = self._request(
                port,
                "POST",
                "/v1/chat/completions",
                {"model": "gemini-3.6-flash", "messages": [{"role": "user", "content": "hi"}]},
            )
        self.assertEqual(s1, 502)
        self.assertIn("upstream error", json.loads(b1)["error"]["message"])

        # Now both A and B are in cooldown -> immediate 503 no_account_available
        with mock.patch("gemini_web2api.server.generate", return_value="unreachable"):
            s2, _, b2 = self._request(
                port,
                "POST",
                "/v1/chat/completions",
                {"model": "gemini-3.6-flash", "messages": [{"role": "user", "content": "hi"}]},
            )
        self.assertEqual(s2, 503)
        self.assertEqual(json.loads(b2)["error"]["code"], "no_account_available")

    def test_error_responses_account_header_rules(self):
        # 1. 400 invalid pin -> no X-Gemini-Account header
        rt, _clock, _sess_a, _sess_b = self._make_two_account_runtime(max_failover=1)
        port = self._start_server(rt)
        s_400, h_400, _ = self._request(
            port,
            "POST",
            "/v1/chat/completions",
            {
                "model": "gemini-3.6-flash",
                "account": "missing@gmail.com",
                "messages": [{"role": "user", "content": "hi"}],
            },
        )
        self.assertEqual(s_400, 400)
        self.assertIsNone(h_400.get("X-Gemini-Account"))

        # 2. 503 before any lease (pinned already in cooldown / all unavailable) -> no header
        rt.pool.mark_cooldown("a@gmail.com", "429")
        s_503_pin_pre, h_503_pin_pre, _ = self._request(
            port,
            "POST",
            "/v1/chat/completions",
            {
                "model": "gemini-3.6-flash",
                "account": "a@gmail.com",
                "messages": [{"role": "user", "content": "hi"}],
            },
        )
        self.assertEqual(s_503_pin_pre, 503)
        self.assertIsNone(h_503_pin_pre.get("X-Gemini-Account"))

        rt.pool.mark_invalid("b@gmail.com", "401")
        s_503_all_pre, h_503_all_pre, _ = self._request(
            port,
            "POST",
            "/v1/chat/completions",
            {"model": "gemini-3.6-flash", "messages": [{"role": "user", "content": "hi"}]},
        )
        self.assertEqual(s_503_all_pre, 503)
        self.assertIsNone(h_503_all_pre.get("X-Gemini-Account"))

        # 3. 503 after pinned account tried and failed (non-stream and stream) -> header set
        rt.pool.mark_ok("a@gmail.com")
        rt.pool.mark_ok("b@gmail.com")
        with mock.patch("gemini_web2api.server.generate", side_effect=UpstreamRateLimited("HTTP 429")):
            s_503_pin, h_503_pin, _ = self._request(
                port,
                "POST",
                "/v1/chat/completions",
                {
                    "model": "gemini-3.6-flash",
                    "account": "a@gmail.com",
                    "messages": [{"role": "user", "content": "hi"}],
                },
            )
        self.assertEqual(s_503_pin, 503)
        self.assertEqual(h_503_pin.get("X-Gemini-Account"), "a@gmail.com")

        rt.pool.mark_ok("a@gmail.com")

        def fake_stream_429(*_args, **_kwargs):
            def _gen():
                raise UpstreamRateLimited("HTTP 429")
                yield ""  # pragma: no cover
            return _gen()

        with mock.patch("gemini_web2api.server.generate_stream", side_effect=fake_stream_429):
            s_503_pin_s, h_503_pin_s, _ = self._request(
                port,
                "POST",
                "/v1/chat/completions",
                {
                    "model": "gemini-3.6-flash",
                    "account": "a@gmail.com",
                    "stream": True,
                    "messages": [{"role": "user", "content": "hi"}],
                },
            )
        self.assertEqual(s_503_pin_s, 503)
        self.assertEqual(h_503_pin_s.get("X-Gemini-Account"), "a@gmail.com")

        # 4. 502 upstream error after lease (non-stream and stream) -> header set
        rt.pool.mark_ok("a@gmail.com")
        with mock.patch("gemini_web2api.server.generate", side_effect=RuntimeError("boom")):
            s_502_up, h_502_up, _ = self._request(
                port,
                "POST",
                "/v1/chat/completions",
                {
                    "model": "gemini-3.6-flash",
                    "account": "a@gmail.com",
                    "messages": [{"role": "user", "content": "hi"}],
                },
            )
        self.assertEqual(s_502_up, 502)
        self.assertEqual(h_502_up.get("X-Gemini-Account"), "a@gmail.com")

        def fake_stream_boom(*_args, **_kwargs):
            def _gen():
                raise RuntimeError("boom")
                yield ""  # pragma: no cover
            return _gen()

        with mock.patch("gemini_web2api.server.generate_stream", side_effect=fake_stream_boom):
            s_502_up_s, h_502_up_s, _ = self._request(
                port,
                "POST",
                "/v1/chat/completions",
                {
                    "model": "gemini-3.6-flash",
                    "account": "a@gmail.com",
                    "stream": True,
                    "messages": [{"role": "user", "content": "hi"}],
                },
            )
        self.assertEqual(s_502_up_s, 502)
        self.assertEqual(h_502_up_s.get("X-Gemini-Account"), "a@gmail.com")

        # 5. 502 failover budget exhausted (A fails, B fails) -> header names last tried (B)
        rt2, _clock2, _sa2, _sb2 = self._make_two_account_runtime(max_failover=1)
        port2 = self._start_server(rt2)
        with mock.patch("gemini_web2api.server.generate", side_effect=UpstreamRateLimited("HTTP 429")):
            s_502_exh, h_502_exh, _ = self._request(
                port2,
                "POST",
                "/v1/chat/completions",
                {"model": "gemini-3.6-flash", "messages": [{"role": "user", "content": "hi"}]},
            )
        self.assertEqual(s_502_exh, 502)
        self.assertEqual(h_502_exh.get("X-Gemini-Account"), "b@gmail.com")

        rt2.pool.mark_ok("a@gmail.com")
        rt2.pool.mark_ok("b@gmail.com")
        with mock.patch("gemini_web2api.server.generate_stream", side_effect=fake_stream_429):
            s_502_exh_s, h_502_exh_s, _ = self._request(
                port2,
                "POST",
                "/v1/chat/completions",
                {
                    "model": "gemini-3.6-flash",
                    "stream": True,
                    "messages": [{"role": "user", "content": "hi"}],
                },
            )
        self.assertEqual(s_502_exh_s, 502)
        self.assertIn(h_502_exh_s.get("X-Gemini-Account"), {"a@gmail.com", "b@gmail.com"})

        # 6. 503 after failover finds no remaining account (A tried & failed, B already invalid)
        rt3, _clock3, _sa3, _sb3 = self._make_two_account_runtime(max_failover=1)
        rt3.pool.mark_invalid("b@gmail.com", "401")
        port3 = self._start_server(rt3)
        with mock.patch("gemini_web2api.server.generate", side_effect=UpstreamRateLimited("HTTP 429")):
            s_503_after, h_503_after, _ = self._request(
                port3,
                "POST",
                "/v1/chat/completions",
                {"model": "gemini-3.6-flash", "messages": [{"role": "user", "content": "hi"}]},
            )
        self.assertEqual(s_503_after, 503)
        self.assertEqual(h_503_after.get("X-Gemini-Account"), "a@gmail.com")

    def test_refresh_once_recovers_invalid_account_but_preserves_cooldown(self):
        rt, _clock, sess_a, sess_b = self._make_two_account_runtime()
        rt.pool.mark_invalid("a@gmail.com", "auth expired")
        rt.pool.mark_cooldown("b@gmail.com", "HTTP 429")

        rt.refresh_once()

        rows = {row["email"]: row for row in rt.pool.snapshot()}
        self.assertEqual(rows["a@gmail.com"]["status"], "ok")
        self.assertEqual(rows["b@gmail.com"]["status"], "cooldown")
        self.assertEqual(sess_a.info_calls, [True])
        self.assertEqual(sess_b.info_calls, [True])

        # EmailMismatch marks/keeps account invalid with reason and does not raise
        sess_a.info_side_effect = EmailMismatch("expected a@gmail.com, found 0 gmail address(es)")
        rt.refresh_once()
        rows2 = {row["email"]: row for row in rt.pool.snapshot()}
        self.assertEqual(rows2["a@gmail.com"]["status"], "invalid")
        self.assertIn("expected a@gmail.com", rows2["a@gmail.com"]["last_error"])


class MainStartupTests(unittest.TestCase):
    def setUp(self):
        self.original_config = dict(CONFIG)
        CONFIG.clear()
        CONFIG.update(DEFAULT_CONFIG)

    def tearDown(self):
        CONFIG.clear()
        CONFIG.update(self.original_config)

    def _write_temp_config(self, data: dict) -> str:
        fd, path = tempfile.mkstemp(suffix=".json")
        self.addCleanup(lambda: os.path.exists(path) and os.unlink(path))
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f)
        return path

    def test_main_exits_nonzero_on_invalid_or_forbidden_accounts(self):
        cfg_path = self._write_temp_config({
            "host": "127.0.0.1",
            "port": 0,
            "cookie_source": "cdp",
            "accounts": ["blocked-demo@gmail.com:0"],
            "forbidden_accounts": ["blocked-demo@gmail.com"],
        })
        stderr_buf = io.StringIO()
        with mock.patch.object(sys, "argv", ["gemini_web2api", "--config", cfg_path]), \
             mock.patch.object(ThreadedServer, "serve_forever", side_effect=AssertionError("should not start server")), \
             mock.patch("sys.stderr", stderr_buf):
            with self.assertRaises(SystemExit) as ctx:
                cli_main.main()

        self.assertNotEqual(ctx.exception.code, 0)
        self.assertIn("blocked-demo@gmail.com", stderr_buf.getvalue())

    def test_main_prints_accounts_and_cookie_source_never_cookies(self):
        cfg_path = self._write_temp_config({
            "host": "127.0.0.1",
            "port": 0,
            "cookie_source": "cdp",
            "cdp_url": "http://127.0.0.1:19222",
            "cookie_refresh_sec": 300,
            "accounts": ["a@gmail.com:4", "b@gmail.com:2"],
        })
        stdout_buf = io.StringIO()
        stderr_buf = io.StringIO()
        with mock.patch.object(sys, "argv", ["gemini_web2api", "--config", cfg_path]), \
             mock.patch.object(ThreadedServer, "serve_forever", return_value=None), \
             mock.patch("sys.stdout", stdout_buf), \
             mock.patch("sys.stderr", stderr_buf):
            cli_main.main()

        out = stdout_buf.getvalue()
        self.assertIn("a@gmail.com (/u/4)", out)
        self.assertIn("b@gmail.com (/u/2)", out)
        self.assertIn("cdp (http://127.0.0.1:19222)", out)
        self.assertNotIn("__Secure-1PSID", out)
        self.assertNotIn("SAPISID", out)


class DeployFilesTests(unittest.TestCase):
    def setUp(self):
        self.repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

    def test_deploy_config_service_and_readme(self):
        cfg_path = os.path.join(self.repo_root, "deploy", "config.multi.example.json")
        with open(cfg_path, "r", encoding="utf-8") as f:
            cfg = json.load(f)

        self.assertEqual(cfg["port"], 18630)
        self.assertEqual(cfg["host"], "0.0.0.0")
        self.assertIs(cfg["temporary_chats"], True)
        self.assertEqual(cfg["api_keys"], ["CHANGE_ME"])
        self.assertEqual(cfg["cookie_source"], "cdp")
        parsed = parse_accounts(cfg["accounts"])
        self.assertEqual(
            parsed,
            [
                Account("demo-a@gmail.com", 4),
                Account("demo-b@gmail.com", 2),
                Account("demo-c@gmail.com", 6),
                Account("demo-d@gmail.com", 8),
            ],
        )

        svc_path = os.path.join(self.repo_root, "deploy", "gemini2api.service")
        with open(svc_path, "r", encoding="utf-8") as f:
            svc = f.read()
        self.assertIn("After=brave-cdp-tunnel.service", svc)
        self.assertIn("Wants=brave-cdp-tunnel.service", svc)
        self.assertIn("Restart=always", svc)
        self.assertIn("RestartSec=5", svc)
        self.assertIn("-m gemini_web2api --config %h/.config/gemini-web2api/config.json", svc)

        readme_path = os.path.join(self.repo_root, "deploy", "README.md")
        self.assertTrue(os.path.exists(readme_path))
        with open(readme_path, "r", encoding="utf-8") as f:
            deploy_readme = f.read()
        self.assertIn("owner runs this", deploy_readme.lower())


if __name__ == "__main__":
    unittest.main()
