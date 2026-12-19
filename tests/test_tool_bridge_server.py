"""Server integration tests and non-tool golden tests for the Go tool bridge (S2)."""
import base64
import http.client
import json
import os
import threading
import unittest
from unittest import mock

from gemini_web2api.accounts import Account, AccountPool
from gemini_web2api.catalog import AccountCatalogs, Route, parse_catalog
from gemini_web2api.config import CONFIG
from gemini_web2api.gemini import UpstreamRateLimited
from gemini_web2api.server import GeminiHandler, MultiAccountRuntime, ThreadedServer
from gemini_web2api.session import SessionInfo
from gemini_web2api.tool_bridge import build_prompt, normalize_tools
from gemini_web2api.tools import (
    _compress_b64_if_needed,
    _decode_data_url,
    _image_from_part,
    _image_from_url,
    google_contents_to_prompt,
    messages_to_prompt,
)


class NoToolGoldenPromptTests(unittest.TestCase):
    """AC-10: non-tool prompts remain byte-identical to main (eb35020)."""

    def test_no_tools_prompts_byte_identical_golden(self):
        chat_prompt, chat_images = messages_to_prompt([
            {"role": "system", "content": "Be concise."},
            {"role": "user", "content": "Hello"},
            {"role": "assistant", "content": "Hi there!"},
            {"role": "user", "content": "How are you?"},
        ])
        self.assertEqual(
            chat_prompt,
            "[System instruction]: Be concise.\n\nHello\n\n[Assistant]: Hi there!\n\nHow are you?",
        )
        self.assertEqual(chat_images, [])

        responses_prompt, responses_images = messages_to_prompt([
            {"role": "system", "content": "Follow rules."},
            {"role": "user", "content": "Summarize."},
        ])
        self.assertEqual(
            responses_prompt,
            "[System instruction]: Follow rules.\n\nSummarize.",
        )
        self.assertEqual(responses_images, [])

        google_prompt, google_images = google_contents_to_prompt({
            "systemInstruction": {"parts": [{"text": "You are helpful."}]},
            "contents": [
                {"role": "user", "parts": [{"text": "Hi"}]},
                {"role": "model", "parts": [{"text": "Hello!"}]},
                {"role": "user", "parts": [{"text": "Bye"}]},
            ],
        })
        self.assertEqual(
            google_prompt,
            "You are helpful.\n\nHi\n\n[Assistant]: Hello!\n\nBye",
        )
        self.assertEqual(google_images, [])

        google_none_prompt, google_none_images = google_contents_to_prompt({
            "systemInstruction": {"parts": [{"text": "Sys."}]},
            "contents": [{"role": "user", "parts": [{"text": "Hi"}]}],
            "tools": [
                {
                    "functionDeclarations": [
                        {
                            "name": "get_weather",
                            "description": "Get weather",
                            "parameters": {"type": "object"},
                        }
                    ]
                }
            ],
            "toolConfig": {"functionCallingConfig": {"mode": "NONE"}},
        })
        self.assertEqual(google_none_prompt, "Sys.\n\nHi")
        self.assertEqual(google_none_images, [])

    def test_tools_image_helpers_preserved(self):
        raw = b"fake png bytes"
        b64 = base64.b64encode(raw).decode("ascii")
        self.assertEqual(_compress_b64_if_needed(b64), b64)
        self.assertEqual(_decode_data_url(f"data:image/png;base64,{b64}"), (raw, "image/png"))
        self.assertEqual(
            _image_from_url("https://example.com/pic.png"),
            ("https://example.com/pic.png", "image/png"),
        )
        self.assertEqual(
            _image_from_part({"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b64}"}}),
            (raw, "image/png"),
        )


class _FakeClock:
    def __init__(self, start: float = 1000.0):
        self.now = start

    def __call__(self) -> float:
        return self.now


class _FakeSession:
    def __init__(self, account: Account, tag: str):
        self.account = account
        self._info = SessionInfo(
            account=account,
            cookie_header=f"__Secure-1PSID=FAKE_{tag}; SAPISID=SAP_{tag}",
            xsrf=f"XSRF_{tag}",
            bl=f"bl_{tag}",
            sapisid=f"SAP_{tag}",
            fetched_at=1000.0,
        )

    def info(self, force: bool = False) -> SessionInfo:
        return self._info

    def merge_set_cookies(self, set_cookie_headers: list[str]) -> None:
        pass


class _ServerTestBase(unittest.TestCase):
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

    def _make_two_account_runtime(self, *, max_failover: int = 1):
        clock = _FakeClock()
        acct_a = Account("acct-a@example.com", 0)
        acct_b = Account("acct-b@example.com", 1)
        pool = AccountPool(
            [acct_a, acct_b],
            max_concurrency=2,
            cooldown_sec=60.0,
            acquire_timeout_sec=5.0,
            clock=clock,
        )
        sess_a = _FakeSession(acct_a, "A")
        sess_b = _FakeSession(acct_b, "B")
        rt = MultiAccountRuntime(
            pool,
            {"acct-a@example.com": sess_a, "acct-b@example.com": sess_b},
            max_failover=max_failover,
            refresh_sec=300.0,
            cookie_source_label="cdp (http://127.0.0.1:19222)",
        )
        return rt, sess_a, sess_b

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


DONE_TOOL = {
    "type": "function",
    "function": {
        "name": "done",
        "description": "Finish with answer and document",
        "parameters": {
            "type": "object",
            "properties": {
                "answer": {"type": "string"},
                "document": {
                    "type": "object",
                    "properties": {
                        "title": {"type": "string"},
                        "body": {"type": "string"},
                    },
                    "required": ["title", "body"],
                },
            },
            "required": ["answer", "document"],
        },
    },
}

WRITE_TOOL = {
    "type": "function",
    "function": {
        "name": "write_file",
        "description": "Write a file to disk",
        "parameters": {
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "content": {"type": "string"},
            },
            "required": ["path", "content"],
        },
    },
}

FETCH_TOOL = {
    "type": "function",
    "function": {
        "name": "fetch_url",
        "description": "Download a web page",
        "parameters": {
            "type": "object",
            "properties": {"url": {"type": "string"}},
            "required": ["url"],
        },
    },
}

WEATHER_TOOL = {
    "type": "function",
    "function": {
        "name": "get_weather",
        "description": "Get current weather for a city",
        "parameters": {
            "type": "object",
            "properties": {"city": {"type": "string"}},
            "required": ["city"],
        },
    },
}


class ChatToolBridgeServerTests(_ServerTestBase):
    """AC-3, AC-4, AC-5, AC-6, AC-9, AC-10 for /v1/chat/completions."""

    def test_chat_forced_tool_retries_three_times_on_same_account(self):
        rt, _sa, _sb = self._make_two_account_runtime()
        port = self._start_server(rt)
        replies = iter([
            "Sure.",
            '{"tool_calls":[{"name":"done","arguments":{}}]}',
            '```json\n{"tool_calls":[{"name":"done","arguments":{"answer":"Done.","document":{"title":"Test","body":"Body"}}}]}\n```',
        ])
        calls = []

        def fake_generate(prompt, model_id, think_mode, file_refs, extra_fields, *, session=None, on_set_cookie=None, **kw):
            calls.append((session.account.email, prompt))
            return next(replies)

        with mock.patch("gemini_web2api.server.generate", side_effect=fake_generate):
            status, headers, body = self._request(
                port,
                "POST",
                "/v1/chat/completions",
                {
                    "model": "gemini-3.6-flash",
                    "messages": [{"role": "user", "content": "Call done."}],
                    "tools": [DONE_TOOL],
                    "tool_choice": {"type": "function", "function": {"name": "done"}},
                },
            )

        self.assertEqual(status, 200)
        data = json.loads(body)
        choice = data["choices"][0]
        self.assertEqual(choice["finish_reason"], "tool_calls")
        self.assertEqual(len(choice["message"]["tool_calls"]), 1)
        tc = choice["message"]["tool_calls"][0]
        self.assertEqual(tc["function"]["name"], "done")
        self.assertEqual(
            tc["function"]["arguments"],
            '{"answer":"Done.","document":{"title":"Test","body":"Body"}}',
        )
        self.assertEqual(len(calls), 3)
        accounts = [acct for acct, _ in calls]
        self.assertEqual(len(set(accounts)), 1)
        self.assertEqual(headers.get("X-Gemini-Account"), accounts[0])
        self.assertIn("Your previous reply could not be used", calls[1][1])
        self.assertIn('expected a tool call for "done"', calls[1][1])
        self.assertIn("Your previous reply could not be used", calls[2][1])
        self.assertIn('missing required argument "answer"', calls[2][1])

    def test_chat_strict_one_sided_alert_fills_null_without_retry(self):
        rt, _sa, _sb = self._make_two_account_runtime()
        port = self._start_server(rt)
        supplied = {
            "symbol": "TESTUSDT", "below": 95, "side_below": "short",
            "plan_below": "Evaluate below the level", "close_below": "5m",
        }
        props = {
            "symbol": {"type": "string"},
            "above": {"type": ["number", "null"], "exclusiveMinimum": 0},
            "side_above": {"type": ["string", "null"], "enum": ["long", "short", None]},
            "plan_above": {"type": ["string", "null"]},
            "close_above": {"type": ["string", "null"], "enum": ["5m", None]},
            "below": {"type": ["number", "null"], "exclusiveMinimum": 0},
            "side_below": {"type": ["string", "null"], "enum": ["long", "short", None]},
            "plan_below": {"type": ["string", "null"]},
            "close_below": {"type": ["string", "null"], "enum": ["5m", None]},
            "venue": {"type": ["string", "null"], "enum": ["paper", None]},
        }
        tool = {"type": "function", "function": {
            "name": "et_set_alert", "strict": True, "parameters": {
                "type": "object", "properties": props, "required": list(props),
                "additionalProperties": False,
            },
        }}
        reply = json.dumps({"tool_calls": [{"name": "et_set_alert", "arguments": supplied}]})

        with mock.patch("gemini_web2api.server.generate", return_value=reply) as generate:
            status, _headers, body = self._request(port, "POST", "/v1/chat/completions", {
                "model": "gemini-3.6-flash",
                "messages": [{"role": "user", "content": "Set a one-sided alert."}],
                "tools": [tool], "tool_choice": "required",
            })

        self.assertEqual(status, 200)
        generate.assert_called_once()
        choice = json.loads(body)["choices"][0]
        self.assertEqual(choice["finish_reason"], "tool_calls")
        [call] = choice["message"]["tool_calls"]
        self.assertEqual(call["function"]["name"], "et_set_alert")
        self.assertEqual(
            json.loads(call["function"]["arguments"]),
            {key: supplied.get(key) for key in props},
        )

    def test_chat_forced_and_required_prose_only_returns_502_after_3_attempts(self):
        for label, tool_choice, expected_reason in [
            ("required", "required", "expected at least one tool call, got plain text"),
            (
                "forced",
                {"type": "function", "function": {"name": "done"}},
                'expected a tool call for "done", got plain text',
            ),
        ]:
            with self.subTest(label=label):
                rt, _sa, _sb = self._make_two_account_runtime()
                port = self._start_server(rt)
                calls = []

                def fake_generate(prompt, model_id, think_mode, file_refs, extra_fields, *, session=None, on_set_cookie=None, **kw):
                    calls.append((session.account.email, prompt))
                    return "I can help with that."

                with mock.patch("gemini_web2api.server.generate", side_effect=fake_generate):
                    status, headers, body = self._request(
                        port,
                        "POST",
                        "/v1/chat/completions",
                        {
                            "model": "gemini-3.6-flash",
                            "messages": [{"role": "user", "content": "Call done."}],
                            "tools": [DONE_TOOL],
                            "tool_choice": tool_choice,
                        },
                    )

                self.assertEqual(status, 502)
                self.assertEqual(len(calls), 3)
                accounts = [acct for acct, _ in calls]
                self.assertEqual(len(set(accounts)), 1)
                self.assertEqual(headers.get("X-Gemini-Account"), accounts[0])
                err_body = json.loads(body)
                self.assertEqual(err_body["error"]["type"], "api_error")
                self.assertEqual(
                    err_body["error"]["message"],
                    f"gemini did not return a valid tool call after 3 attempts: {expected_reason}",
                )
                self.assertNotIn("choices", err_body)
                self.assertNotIn("tool_calls", err_body)

    def test_chat_jsx_malformed_retry_fenced_exact_and_autolink_strip(self):
        rt, _sa, _sb = self._make_two_account_runtime()
        port = self._start_server(rt)
        expected_jsx = 'export const Timer = ({ at }) => <Clock at={at} label="t" />;'
        malformed_jsx = (
            '```json\n'
            '{"tool_calls":[{"name":"write_file","arguments":{"path":"src/Timer.tsx",'
            '"content":"<Clock at="{at}" label="t" />"}}]}\n'
            '```'
        )
        valid_jsx = (
            '```json\n'
            '{"tool_calls":[{"name":"write_file","arguments":{"path":"src/Timer.tsx",'
            '"content":"export const Timer = ({ at }) => <Clock at={at} label=\\"t\\" />;"}}]}\n'
            '```'
        )
        jsx_replies = iter([malformed_jsx, valid_jsx])
        jsx_prompts = []

        def fake_gen_jsx(prompt, *args, **kw):
            jsx_prompts.append(prompt)
            return next(jsx_replies)

        with mock.patch("gemini_web2api.server.generate", side_effect=fake_gen_jsx):
            s1, _h1, b1 = self._request(
                port,
                "POST",
                "/v1/chat/completions",
                {
                    "model": "gemini-3.6-flash",
                    "messages": [{"role": "user", "content": "Write Timer.tsx"}],
                    "tools": [WRITE_TOOL],
                    "tool_choice": "auto",
                },
            )

        self.assertEqual(s1, 200)
        self.assertEqual(len(jsx_prompts), 2)
        self.assertIn("the tool call is not valid JSON", jsx_prompts[1])
        self.assertIn("```json code fence", jsx_prompts[1])
        choice1 = json.loads(b1)["choices"][0]
        self.assertEqual(choice1["finish_reason"], "tool_calls")
        args1 = json.loads(choice1["message"]["tool_calls"][0]["function"]["arguments"])
        self.assertEqual(args1["content"], expected_jsx)

        for label, raw_url, expected_url in [
            (
                "plain_autolink",
                "[https://example.com/docs/api?v=2](https://example.com/docs/api?v=2)",
                "https://example.com/docs/api?v=2",
            ),
            (
                "escaped_slash_autolink",
                r"[https:\/\/example.com\/docs\/api?v=2](https:\/\/example.com\/docs\/api?v=2)",
                "https://example.com/docs/api?v=2",
            ),
            (
                "mismatched_label_preserved",
                "[docs](https://example.com/docs)",
                "[docs](https://example.com/docs)",
            ),
        ]:
            with self.subTest(label=label):
                autolink_reply = (
                    '```json\n'
                    '{"tool_calls":[{"name":"fetch_url","arguments":'
                    f'{{"url":"{raw_url}"}}}}]}}\n'
                    '```'
                )
                with mock.patch("gemini_web2api.server.generate", return_value=autolink_reply):
                    s2, _h2, b2 = self._request(
                        port,
                        "POST",
                        "/v1/chat/completions",
                        {
                            "model": "gemini-3.6-flash",
                            "messages": [{"role": "user", "content": "Fetch docs"}],
                            "tools": [FETCH_TOOL],
                            "tool_choice": "auto",
                        },
                    )

                self.assertEqual(s2, 200)
                choice2 = json.loads(b2)["choices"][0]
                args2 = json.loads(choice2["message"]["tool_calls"][0]["function"]["arguments"])
                self.assertEqual(args2["url"], expected_url)

    def test_chat_auto_plain_text_reply_single_attempt(self):
        rt, _sa, _sb = self._make_two_account_runtime()
        port = self._start_server(rt)
        calls = []

        def fake_generate(prompt, *args, **kw):
            calls.append(prompt)
            return "The guild was founded by Aria Venn."

        with mock.patch("gemini_web2api.server.generate", side_effect=fake_generate):
            status, _headers, body = self._request(
                port,
                "POST",
                "/v1/chat/completions",
                {
                    "model": "gemini-3.6-flash",
                    "messages": [{"role": "user", "content": "Who founded the guild?"}],
                    "tools": [WEATHER_TOOL],
                    "tool_choice": "auto",
                },
            )

        self.assertEqual(status, 200)
        self.assertEqual(len(calls), 1)
        choice = json.loads(body)["choices"][0]
        self.assertEqual(choice["finish_reason"], "stop")
        self.assertEqual(choice["message"]["content"], "The guild was founded by Aria Venn.")
        self.assertNotIn("tool_calls", choice["message"])

    def test_chat_stream_with_tools_emits_delta_chunks_and_done(self):
        rt, _sa, _sb = self._make_two_account_runtime()
        port = self._start_server(rt)
        two_calls_reply = (
            '```json\n'
            '{"tool_calls":['
            '{"name":"get_weather","arguments":{"city":"Hanoi"}},'
            '{"name":"get_weather","arguments":{"city":"Tokyo"}}'
            ']}\n'
            '```'
        )
        with mock.patch("gemini_web2api.server.generate", return_value=two_calls_reply):
            s1, h1, b1 = self._request(
                port,
                "POST",
                "/v1/chat/completions",
                {
                    "model": "gemini-3.6-flash",
                    "messages": [{"role": "user", "content": "Weather in Hanoi and Tokyo?"}],
                    "tools": [WEATHER_TOOL],
                    "stream": True,
                },
            )

        self.assertEqual(s1, 200)
        self.assertIn(h1.get("X-Gemini-Account"), {"acct-a@example.com", "acct-b@example.com"})
        self.assertTrue(b1.endswith("data: [DONE]\n\n"))
        chunks = [
            json.loads(line[len("data: "):])
            for line in b1.splitlines()
            if line.startswith("data: {")
        ]
        self.assertEqual(len(chunks), 3)
        c0 = chunks[0]["choices"][0]
        self.assertEqual(c0["delta"]["role"], "assistant")
        self.assertEqual(c0["delta"]["tool_calls"][0]["index"], 0)
        self.assertEqual(c0["delta"]["tool_calls"][0]["type"], "function")
        self.assertEqual(c0["delta"]["tool_calls"][0]["function"]["name"], "get_weather")
        self.assertEqual(c0["delta"]["tool_calls"][0]["function"]["arguments"], '{"city":"Hanoi"}')
        self.assertIsNone(c0["finish_reason"])

        c1 = chunks[1]["choices"][0]
        self.assertNotIn("role", c1["delta"])
        self.assertEqual(c1["delta"]["tool_calls"][0]["index"], 1)
        self.assertEqual(c1["delta"]["tool_calls"][0]["function"]["arguments"], '{"city":"Tokyo"}')
        self.assertIsNone(c1["finish_reason"])

        c2 = chunks[2]["choices"][0]
        self.assertEqual(c2["delta"], {})
        self.assertEqual(c2["finish_reason"], "tool_calls")

        # Plain text reply under auto with stream=True
        with mock.patch("gemini_web2api.server.generate", return_value="Just text."):
            s2, _h2, b2 = self._request(
                port,
                "POST",
                "/v1/chat/completions",
                {
                    "model": "gemini-3.6-flash",
                    "messages": [{"role": "user", "content": "Say hi"}],
                    "tools": [WEATHER_TOOL],
                    "tool_choice": "auto",
                    "stream": True,
                },
            )

        self.assertEqual(s2, 200)
        self.assertTrue(b2.endswith("data: [DONE]\n\n"))
        text_chunks = [
            json.loads(line[len("data: "):])
            for line in b2.splitlines()
            if line.startswith("data: {")
        ]
        self.assertEqual(len(text_chunks), 1)
        tc0 = text_chunks[0]["choices"][0]
        self.assertEqual(tc0["delta"]["role"], "assistant")
        self.assertEqual(tc0["delta"]["content"], "Just text.")
        self.assertEqual(tc0["finish_reason"], "stop")

    def test_chat_upstream_failover_before_bridge_retry_pins_winning_account(self):
        rt, _sa, _sb = self._make_two_account_runtime(max_failover=1)
        port = self._start_server(rt)
        calls = []

        def fake_generate(prompt, model_id, think_mode, file_refs, extra_fields, *, session=None, on_set_cookie=None, **kw):
            email = session.account.email
            calls.append(email)
            if email == "acct-a@example.com":
                raise UpstreamRateLimited("429 on acct-a")
            if len([c for c in calls if c == "acct-b@example.com"]) == 1:
                return "Sure."
            return '```json\n{"tool_calls":[{"name":"get_weather","arguments":{"city":"Hanoi"}}]}\n```'

        with mock.patch("gemini_web2api.server.generate", side_effect=fake_generate):
            status, headers, body = self._request(
                port,
                "POST",
                "/v1/chat/completions",
                {
                    "model": "gemini-3.6-flash",
                    "messages": [{"role": "user", "content": "Weather?"}],
                    "tools": [WEATHER_TOOL],
                    "tool_choice": "required",
                },
            )

        self.assertEqual(status, 200)
        self.assertEqual(headers.get("X-Gemini-Account"), "acct-b@example.com")
        self.assertEqual(calls, ["acct-a@example.com", "acct-b@example.com", "acct-b@example.com"])
        choice = json.loads(body)["choices"][0]
        self.assertEqual(choice["finish_reason"], "tool_calls")
        self.assertEqual(choice["message"]["tool_calls"][0]["function"]["name"], "get_weather")

    def test_chat_no_tools_and_tool_choice_none_skip_bridge(self):
        rt, _sa, _sb = self._make_two_account_runtime()
        port = self._start_server(rt)
        msgs = [
            {"role": "system", "content": "Be concise."},
            {"role": "user", "content": "Hello"},
            {"role": "assistant", "content": "Hi there!"},
            {"role": "user", "content": "How are you?"},
        ]
        expected_prompt = "[System instruction]: Be concise.\n\nHello\n\n[Assistant]: Hi there!\n\nHow are you?"
        seen_prompts = []

        def fake_generate(prompt, *args, **kw):
            seen_prompts.append(prompt)
            return "Fine."

        with mock.patch("gemini_web2api.server.generate", side_effect=fake_generate):
            s1, _h1, _b1 = self._request(
                port,
                "POST",
                "/v1/chat/completions",
                {"model": "gemini-3.6-flash", "messages": msgs},
            )
            s2, _h2, _b2 = self._request(
                port,
                "POST",
                "/v1/chat/completions",
                {
                    "model": "gemini-3.6-flash",
                    "messages": msgs,
                    "tools": [WEATHER_TOOL],
                    "tool_choice": "none",
                },
            )

        self.assertEqual(s1, 200)
        self.assertEqual(s2, 200)
        self.assertEqual(seen_prompts, [expected_prompt, expected_prompt])

    def test_dynamic_catalog_bridge_retry_reuses_same_account_and_route(self):
        fixture_path = os.path.join(
            os.path.dirname(os.path.abspath(__file__)), "fixtures", "otAQ7b_answer.txt"
        )
        with open(fixture_path, "r", encoding="utf-8") as f:
            fixture_text = f.read()
        parsed_models, _skipped = parse_catalog(fixture_text)
        self.assertTrue(any(m.model_id == "56fdd199312815e2" for m in parsed_models))

        clock = _FakeClock()
        acct_a = Account("acct-a@example.com", 0)
        acct_b = Account("acct-b@example.com", 1)
        pool = AccountPool(
            [acct_a, acct_b],
            max_concurrency=2,
            cooldown_sec=60.0,
            acquire_timeout_sec=5.0,
            clock=clock,
        )
        sess_a = _FakeSession(acct_a, "A")
        sess_b = _FakeSession(acct_b, "B")
        catalogs = AccountCatalogs(
            http_post=lambda url, headers, body: (200, fixture_text),
            clock=clock,
            ttl_sec=900.0,
        )
        rt = MultiAccountRuntime(
            pool,
            {"acct-a@example.com": sess_a, "acct-b@example.com": sess_b},
            max_failover=1,
            refresh_sec=300.0,
            cookie_source_label="cdp (http://127.0.0.1:19222)",
            catalogs=catalogs,
            model_catalog="dynamic",
        )
        rt.refresh_once()
        port = self._start_server(rt)

        replies = iter([
            "Sure.",
            '{"tool_calls":[{"name":"done","arguments":{"answer":"ok","document":{"title":"T","body":"B"}}}]}',
        ])
        calls: list[tuple[str, Route, str]] = []

        def fake_generate(prompt, model_id, think_mode, file_refs, extra_fields, *, session=None, on_set_cookie=None, route=None):
            calls.append((session.account.email, route, prompt))
            return next(replies)

        with mock.patch("gemini_web2api.server.generate", side_effect=fake_generate):
            status, headers, body = self._request(
                port,
                "POST",
                "/v1/chat/completions",
                {
                    "model": "gemini-4-hydrogen",
                    "reasoning_effort": "high",
                    "messages": [{"role": "user", "content": "Finish now."}],
                    "tools": [DONE_TOOL],
                    "tool_choice": {"type": "function", "function": {"name": "done"}},
                },
            )

        self.assertEqual(status, 200)
        data = json.loads(body)
        self.assertEqual(data["model"], "gemini-everyday-help")
        choice = data["choices"][0]
        self.assertEqual(choice["finish_reason"], "tool_calls")
        self.assertEqual(len(choice["message"]["tool_calls"]), 1)
        tc = choice["message"]["tool_calls"][0]
        self.assertEqual(tc["function"]["name"], "done")
        self.assertEqual(
            tc["function"]["arguments"],
            '{"answer":"ok","document":{"title":"T","body":"B"}}',
        )

        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0][0], calls[1][0])
        self.assertEqual(headers.get("X-Gemini-Account"), calls[0][0])
        self.assertIsInstance(calls[0][1], Route)
        self.assertEqual(calls[0][1], calls[1][1])
        self.assertEqual(calls[0][1].model.model_id, "56fdd199312815e2")
        self.assertEqual(calls[0][1].thinking, 2)

        expected_prompt = build_prompt(
            normalize_tools([DONE_TOOL]),
            "function",
            "done",
            "User: Finish now.",
        )
        self.assertEqual(calls[0][2], expected_prompt)
        self.assertTrue(calls[1][2].startswith(expected_prompt))
        self.assertIn("Your previous reply could not be used", calls[1][2])
        self.assertIn('expected a tool call for "done", got plain text', calls[1][2])

    def test_dynamic_catalog_bridge_retry_pins_route_across_catalog_change(self):
        fixture_path = os.path.join(
            os.path.dirname(os.path.abspath(__file__)), "fixtures", "otAQ7b_answer.txt"
        )
        with open(fixture_path, "r", encoding="utf-8") as f:
            fixture_text = f.read()

        def _make_otAQ7b(entries):
            status = [None] * 18
            status[14] = 1000
            status[15] = entries
            status[16] = []
            status[17] = []
            frame = [["wrb.fr", "otAQ7b", json.dumps(status), None, None, None, "generic"]]
            return ")]}'\n\n" + json.dumps(frame)

        # Replacement catalog where gemini-4-hydrogen is absent (would 400 if re-resolved)
        # and only an unrelated model exists.
        other_entry = [None] * 18
        other_entry[0] = "9999999999999999"
        other_entry[1] = "Other Task"
        other_entry[11] = "Gemini 9 Other"
        other_entry[17] = 99
        removed_catalog_text = _make_otAQ7b([other_entry])

        # Second scenario: same alias resolves to a different model_id & number after refresh.
        mutated_catalog_text = fixture_text.replace("56fdd199312815e2", "aaaaaaaaaaaaaaaa")

        for label, next_catalog_text in [
            ("model_removed_between_attempts", removed_catalog_text),
            ("model_id_changed_between_attempts", mutated_catalog_text),
        ]:
            with self.subTest(label=label):
                clock = _FakeClock()
                acct_a = Account("acct-a@example.com", 0)
                acct_b = Account("acct-b@example.com", 1)
                pool = AccountPool(
                    [acct_a, acct_b],
                    max_concurrency=2,
                    cooldown_sec=60.0,
                    acquire_timeout_sec=5.0,
                    clock=clock,
                )
                sess_a = _FakeSession(acct_a, "A")
                sess_b = _FakeSession(acct_b, "B")
                sessions = {"acct-a@example.com": sess_a, "acct-b@example.com": sess_b}
                catalog_body = [fixture_text]
                catalogs = AccountCatalogs(
                    http_post=lambda url, headers, body: (200, catalog_body[0]),
                    clock=clock,
                    ttl_sec=900.0,
                )
                rt = MultiAccountRuntime(
                    pool,
                    sessions,
                    max_failover=1,
                    refresh_sec=300.0,
                    cookie_source_label="cdp (http://127.0.0.1:19222)",
                    catalogs=catalogs,
                    model_catalog="dynamic",
                )
                rt.refresh_once()
                port = self._start_server(rt)

                replies = iter([
                    "Sure.",
                    '{"tool_calls":[{"name":"done","arguments":{}}]}',
                    '{"tool_calls":[{"name":"done","arguments":{"answer":"ok","document":{"title":"T","body":"B"}}}]}',
                ])
                calls: list[tuple[str, Route, int, int]] = []

                def fake_generate(prompt, model_id, think_mode, file_refs, extra_fields, *, session=None, on_set_cookie=None, route=None):
                    email = session.account.email
                    calls.append((email, route, model_id, think_mode))
                    if len(calls) == 1:
                        # Mutate/refresh the catalog between attempt 1 and attempt 2.
                        catalog_body[0] = next_catalog_text
                        rt.catalogs.refresh(email, sessions[email].info())
                    return next(replies)

                from gemini_web2api.catalog import resolve as real_resolve

                with (
                    mock.patch("gemini_web2api.server.generate", side_effect=fake_generate),
                    mock.patch(
                        "gemini_web2api.server.resolve_catalog_model",
                        wraps=real_resolve,
                    ) as resolve_spy,
                ):
                    status, headers, body = self._request(
                        port,
                        "POST",
                        "/v1/chat/completions",
                        {
                            "model": "gemini-4-hydrogen",
                            "reasoning_effort": "high",
                            "messages": [{"role": "user", "content": "Finish now."}],
                            "tools": [DONE_TOOL],
                            "tool_choice": {"type": "function", "function": {"name": "done"}},
                        },
                    )

                self.assertEqual(status, 200)
                data = json.loads(body)
                self.assertEqual(data["model"], "gemini-everyday-help")
                self.assertEqual(len(calls), 3)
                # All 3 attempts hit the same account and identical attempt-1 Route.
                self.assertEqual({c[0] for c in calls}, {calls[0][0]})
                self.assertEqual(headers.get("X-Gemini-Account"), calls[0][0])
                self.assertEqual(calls[0][1], calls[1][1])
                self.assertEqual(calls[0][1], calls[2][1])
                self.assertEqual(calls[1][1].model.model_id, "56fdd199312815e2")
                self.assertEqual(calls[2][1].model.model_id, "56fdd199312815e2")
                self.assertEqual(calls[1][2], calls[0][2])
                self.assertEqual(calls[1][3], 2)
                # resolve_catalog_model ran once in _prepare_dynamic_request and once on attempt 1;
                # attempts 2 and 3 skipped re-resolution completely.
                self.assertEqual(resolve_spy.call_count, 2)

    def test_chat_upstream_error_on_bridge_attempt_2_stops_with_single_response(self):
        for label, attempt2_exc, expected_status, expected_code in [
            ("pinned_account_rate_limited", UpstreamRateLimited("429 on pinned"), 503, "no_account_available"),
            ("pinned_account_upstream_failure", RuntimeError("upstream boom"), 502, None),
        ]:
            with self.subTest(label=label):
                rt, _sa, _sb = self._make_two_account_runtime(max_failover=1)
                port = self._start_server(rt)
                calls: list[str] = []
                response_codes: list[int] = []
                orig_send_response = GeminiHandler.send_response

                def counting_send_response(handler_self, code, message=None):
                    response_codes.append(code)
                    return orig_send_response(handler_self, code, message)

                def fake_generate(prompt, model_id, think_mode, file_refs, extra_fields, *, session=None, on_set_cookie=None, **kw):
                    email = session.account.email
                    calls.append(email)
                    if len(calls) == 1:
                        return "Sure."
                    raise attempt2_exc

                with (
                    mock.patch("gemini_web2api.server.generate", side_effect=fake_generate),
                    mock.patch.object(GeminiHandler, "send_response", counting_send_response),
                ):
                    status, headers, body = self._request(
                        port,
                        "POST",
                        "/v1/chat/completions",
                        {
                            "model": "gemini-3.6-flash",
                            "messages": [{"role": "user", "content": "Weather?"}],
                            "tools": [WEATHER_TOOL],
                            "tool_choice": "required",
                        },
                    )

                self.assertEqual(status, expected_status)
                self.assertEqual(response_codes, [expected_status])
                self.assertEqual(len(calls), 2)
                self.assertEqual(calls[0], calls[1])
                self.assertEqual(headers.get("X-Gemini-Account"), calls[0])
                err = json.loads(body)["error"]
                if expected_code is not None:
                    self.assertEqual(err["code"], expected_code)
                    self.assertIn("pinned account unavailable", err["message"])
                else:
                    self.assertEqual(err, {"message": "upstream error: upstream boom"})

    def test_chat_single_account_mode_upstream_error_returns_502_after_one_call(self):
        port = self._start_server(runtime=None)
        calls: list[str] = []
        response_codes: list[int] = []
        orig_send_response = GeminiHandler.send_response

        def counting_send_response(handler_self, code, message=None):
            response_codes.append(code)
            return orig_send_response(handler_self, code, message)

        def fake_generate(prompt, *args, **kw):
            calls.append(prompt)
            raise RuntimeError("upstream down")

        with (
            mock.patch("gemini_web2api.server.generate", side_effect=fake_generate),
            mock.patch.object(GeminiHandler, "send_response", counting_send_response),
        ):
            status, headers, body = self._request(
                port,
                "POST",
                "/v1/chat/completions",
                {
                    "model": "gemini-3.6-flash",
                    "messages": [{"role": "user", "content": "Weather?"}],
                    "tools": [WEATHER_TOOL],
                    "tool_choice": "required",
                },
            )

        self.assertEqual(status, 502)
        self.assertEqual(response_codes, [502])
        self.assertEqual(len(calls), 1)
        self.assertNotIn("X-Gemini-Account", headers)
        self.assertEqual(json.loads(body), {"error": {"message": "upstream error: upstream down"}})


class ResponsesToolBridgeServerTests(_ServerTestBase):
    """AC-7, AC-10 for /v1/responses."""

    def test_responses_tool_call_and_result_round_trip(self):
        rt, _sa, _sb = self._make_two_account_runtime()
        port = self._start_server(rt)
        flat_weather_tool = {
            "type": "function",
            "name": "get_weather",
            "description": "Get weather",
            "parameters": {
                "type": "object",
                "properties": {"city": {"type": "string"}},
                "required": ["city"],
            },
        }

        # Turn 1: tool call returned as function_call item with compact JSON arguments
        tool_reply = '```json\n{"tool_calls":[{"name":"get_weather","arguments":{"city":"Hanoi"}}]}\n```'
        with mock.patch("gemini_web2api.server.generate", return_value=tool_reply):
            s1, h1, b1 = self._request(
                port,
                "POST",
                "/v1/responses",
                {
                    "model": "gemini-3.6-flash",
                    "input": "What is the weather in Hanoi?",
                    "tools": [flat_weather_tool],
                },
            )

        self.assertEqual(s1, 200)
        self.assertIn(h1.get("X-Gemini-Account"), {"acct-a@example.com", "acct-b@example.com"})
        resp1 = json.loads(b1)
        self.assertEqual(len(resp1["output"]), 1)
        item0 = resp1["output"][0]
        self.assertEqual(item0["type"], "function_call")
        self.assertEqual(item0["name"], "get_weather")
        self.assertEqual(item0["arguments"], '{"city":"Hanoi"}')

        # Turn 2: round-trip function_call + function_call_output -> Go history markers
        captured_prompts = []

        def fake_gen_turn2(prompt, *args, **kw):
            captured_prompts.append(prompt)
            return "It is 28°C in Hanoi."

        with mock.patch("gemini_web2api.server.generate", side_effect=fake_gen_turn2):
            s2, _h2, b2 = self._request(
                port,
                "POST",
                "/v1/responses",
                {
                    "model": "gemini-3.6-flash",
                    "input": [
                        {"role": "user", "content": "What is the weather in Hanoi?"},
                        {
                            "type": "function_call",
                            "call_id": "call_1",
                            "name": "get_weather",
                            "arguments": '{"city":"Hanoi"}',
                        },
                        {
                            "type": "function_call_output",
                            "call_id": "call_1",
                            "output": '{"temp":28}',
                        },
                    ],
                    "tools": [flat_weather_tool],
                },
            )

        self.assertEqual(s2, 200)
        self.assertEqual(len(captured_prompts), 1)
        self.assertIn('[Call Tool: get_weather with ID call_1 and Input: {"city":"Hanoi"}]', captured_prompts[0])
        self.assertIn('User: [Tool Result for ID call_1]: {"temp":28}', captured_prompts[0])
        resp2 = json.loads(b2)
        self.assertEqual(resp2["output"][0]["type"], "message")
        self.assertEqual(resp2["output"][0]["content"][0]["text"], "It is 28°C in Hanoi.")

        # Turn 3: invalid tool call under tool_choice="required" -> 502 + X-Gemini-Account
        fail_calls = []

        def fake_gen_fail(prompt, *args, session=None, **kw):
            fail_calls.append(session.account.email)
            return "Sorry, I cannot call tools."

        with mock.patch("gemini_web2api.server.generate", side_effect=fake_gen_fail):
            s3, h3, b3 = self._request(
                port,
                "POST",
                "/v1/responses",
                {
                    "model": "gemini-3.6-flash",
                    "input": "Check weather",
                    "tools": [flat_weather_tool],
                    "tool_choice": "required",
                },
            )

        self.assertEqual(s3, 502)
        self.assertEqual(len(fail_calls), 3)
        self.assertEqual(len(set(fail_calls)), 1)
        self.assertEqual(h3.get("X-Gemini-Account"), fail_calls[0])
        err3 = json.loads(b3)
        self.assertEqual(err3["error"]["type"], "api_error")
        self.assertEqual(
            err3["error"]["message"],
            "gemini did not return a valid tool call after 3 attempts: expected at least one tool call, got plain text",
        )

    def test_responses_no_tools_prompt_byte_identical(self):
        rt, _sa, _sb = self._make_two_account_runtime()
        port = self._start_server(rt)
        seen = []

        def fake_generate(prompt, *args, **kw):
            seen.append(prompt)
            return "Summary."

        with mock.patch("gemini_web2api.server.generate", side_effect=fake_generate):
            status, _headers, _body = self._request(
                port,
                "POST",
                "/v1/responses",
                {
                    "model": "gemini-3.6-flash",
                    "instructions": "Follow rules.",
                    "input": "Summarize.",
                },
            )

        self.assertEqual(status, 200)
        self.assertEqual(seen, ["[System instruction]: Follow rules.\n\nSummarize."])


class GoogleToolBridgeServerTests(_ServerTestBase):
    """AC-8, AC-10 for /v1beta/models/{model}:(stream)generateContent."""

    def test_google_tool_bridge_function_call_modes_history_and_502(self):
        rt, _sa, _sb = self._make_two_account_runtime()
        port = self._start_server(rt)
        weather_decl = {
            "name": "get_weather",
            "description": "Get weather for a city",
            "parameters": {
                "type": "object",
                "properties": {"city": {"type": "string"}},
                "required": ["city"],
            },
        }
        other_decl = {
            "name": "only_this",
            "description": "Forced tool",
            "parameters": {
                "type": "object",
                "properties": {"x": {"type": "string"}},
                "required": ["x"],
            },
        }

        # (a) AUTO mode + bridge JSON reply -> functionCall with dict args
        reply_a = '```json\n{"tool_calls":[{"name":"get_weather","arguments":{"city":"Hanoi"}}]}\n```'
        with mock.patch("gemini_web2api.server.generate", return_value=reply_a):
            s1, h1, b1 = self._request(
                port,
                "POST",
                "/v1beta/models/gemini-3.6-flash:generateContent",
                {
                    "contents": [{"role": "user", "parts": [{"text": "Weather in Hanoi?"}]}],
                    "tools": [{"functionDeclarations": [weather_decl]}],
                    "toolConfig": {"functionCallingConfig": {"mode": "AUTO"}},
                },
            )
        self.assertEqual(s1, 200)
        self.assertIn(h1.get("X-Gemini-Account"), {"acct-a@example.com", "acct-b@example.com"})
        parts1 = json.loads(b1)["candidates"][0]["content"]["parts"]
        self.assertEqual(parts1, [{"functionCall": {"name": "get_weather", "args": {"city": "Hanoi"}}}])
        self.assertIsInstance(parts1[0]["functionCall"]["args"], dict)

        # (b) ANY + single allowedFunctionNames forces only_this and filters out get_weather
        prompts_b = []

        def fake_gen_b(prompt, *args, **kw):
            prompts_b.append(prompt)
            return '```json\n{"tool_calls":[{"name":"only_this","arguments":{"x":"ok"}}]}\n```'

        with mock.patch("gemini_web2api.server.generate", side_effect=fake_gen_b):
            s2, _h2, b2 = self._request(
                port,
                "POST",
                "/v1beta/models/gemini-3.6-flash:generateContent",
                {
                    "contents": [{"role": "user", "parts": [{"text": "Do it"}]}],
                    "tools": [{"functionDeclarations": [weather_decl, other_decl]}],
                    "toolConfig": {
                        "functionCallingConfig": {
                            "mode": "ANY",
                            "allowedFunctionNames": ["only_this"],
                        }
                    },
                },
            )
        self.assertEqual(s2, 200)
        self.assertEqual(len(prompts_b), 1)
        self.assertIn("- You must return exactly one tool call with name: only_this", prompts_b[0])
        self.assertNotIn("- name: get_weather", prompts_b[0])
        parts2 = json.loads(b2)["candidates"][0]["content"]["parts"]
        self.assertEqual(parts2, [{"functionCall": {"name": "only_this", "args": {"x": "ok"}}}])

        # (c) NONE mode bypasses bridge and sends exact non-tool golden prompt
        prompts_c = []

        def fake_gen_c(prompt, *args, **kw):
            prompts_c.append(prompt)
            return "Plain text response."

        with mock.patch("gemini_web2api.server.generate", side_effect=fake_gen_c):
            s3, _h3, b3 = self._request(
                port,
                "POST",
                "/v1beta/models/gemini-3.6-flash:generateContent",
                {
                    "systemInstruction": {"parts": [{"text": "Sys."}]},
                    "contents": [{"role": "user", "parts": [{"text": "Hi"}]}],
                    "tools": [{"functionDeclarations": [weather_decl]}],
                    "toolConfig": {"functionCallingConfig": {"mode": "NONE"}},
                },
            )
        self.assertEqual(s3, 200)
        self.assertEqual(prompts_c, ["Sys.\n\nHi"])
        parts3 = json.loads(b3)["candidates"][0]["content"]["parts"]
        self.assertEqual(parts3, [{"text": "Plain text response."}])

        # (d) Multi-turn history with systemInstruction + functionCall + functionResponse
        prompts_d = []

        def fake_gen_d(prompt, *args, **kw):
            prompts_d.append(prompt)
            return "It is 25°C."

        with mock.patch("gemini_web2api.server.generate", side_effect=fake_gen_d):
            s4, _h4, b4 = self._request(
                port,
                "POST",
                "/v1beta/models/gemini-3.6-flash:generateContent",
                {
                    "systemInstruction": {"parts": [{"text": "Be concise."}]},
                    "contents": [
                        {"role": "user", "parts": [{"text": "Weather in Hanoi?"}]},
                        {"role": "model", "parts": [{"functionCall": {"name": "get_weather", "args": {"city": "Hanoi"}}}]},
                        {"role": "user", "parts": [{"functionResponse": {"name": "get_weather", "response": {"temp": 25}}}]},
                    ],
                    "tools": [{"functionDeclarations": [weather_decl]}],
                },
            )
        self.assertEqual(s4, 200)
        self.assertEqual(len(prompts_d), 1)
        self.assertIn("System: Be concise.", prompts_d[0])
        self.assertIn('Model: [Call Tool: get_weather with Input: {"city":"Hanoi"}]', prompts_d[0])
        self.assertIn('User: [Tool Result for get_weather]: {"temp":25}', prompts_d[0])
        parts4 = json.loads(b4)["candidates"][0]["content"]["parts"]
        self.assertEqual(parts4, [{"text": "It is 25°C."}])

        # (e) ANY mode with 3 prose replies -> 502 Google error payload + X-Gemini-Account
        fail_calls = []

        def fake_gen_e(prompt, *args, session=None, **kw):
            fail_calls.append(session.account.email)
            return "I will not call any tool."

        with mock.patch("gemini_web2api.server.generate", side_effect=fake_gen_e):
            s5, h5, b5 = self._request(
                port,
                "POST",
                "/v1beta/models/gemini-3.6-flash:generateContent",
                {
                    "contents": [{"role": "user", "parts": [{"text": "Weather?"}]}],
                    "tools": [{"functionDeclarations": [weather_decl]}],
                    "toolConfig": {"functionCallingConfig": {"mode": "ANY"}},
                },
            )
        self.assertEqual(s5, 502)
        self.assertEqual(len(fail_calls), 3)
        self.assertEqual(len(set(fail_calls)), 1)
        self.assertEqual(h5.get("X-Gemini-Account"), fail_calls[0])
        err5 = json.loads(b5)
        self.assertEqual(err5["error"]["code"], 502)
        self.assertEqual(err5["error"]["status"], "UNAVAILABLE")
        self.assertEqual(
            err5["error"]["message"],
            "gemini did not return a valid tool call after 3 attempts: expected at least one tool call, got plain text",
        )

    def test_google_no_tools_prompt_byte_identical(self):
        rt, _sa, _sb = self._make_two_account_runtime()
        port = self._start_server(rt)
        seen = []

        def fake_generate(prompt, *args, **kw):
            seen.append(prompt)
            return "Goodbye."

        with mock.patch("gemini_web2api.server.generate", side_effect=fake_generate):
            status, _headers, _body = self._request(
                port,
                "POST",
                "/v1beta/models/gemini-3.6-flash:generateContent",
                {
                    "systemInstruction": {"parts": [{"text": "You are helpful."}]},
                    "contents": [
                        {"role": "user", "parts": [{"text": "Hi"}]},
                        {"role": "model", "parts": [{"text": "Hello!"}]},
                        {"role": "user", "parts": [{"text": "Bye"}]},
                    ],
                },
            )

        self.assertEqual(status, 200)
        self.assertEqual(seen, ["You are helpful.\n\nHi\n\n[Assistant]: Hello!\n\nBye"])

    def test_google_stream_generate_content_with_tools_200_and_502(self):
        rt, _sa, _sb = self._make_two_account_runtime()
        port = self._start_server(rt)
        weather_decl = {
            "name": "get_weather",
            "description": "Get weather for a city",
            "parameters": {
                "type": "object",
                "properties": {"city": {"type": "string"}},
                "required": ["city"],
            },
        }

        # (a) 200 SSE functionCall
        reply_ok = '```json\n{"tool_calls":[{"name":"get_weather","arguments":{"city":"Hanoi"}}]}\n```'
        with mock.patch("gemini_web2api.server.generate", return_value=reply_ok):
            s1, h1, b1 = self._request(
                port,
                "POST",
                "/v1beta/models/gemini-3.6-flash:streamGenerateContent?alt=sse",
                {
                    "contents": [{"role": "user", "parts": [{"text": "Weather in Hanoi?"}]}],
                    "tools": [{"functionDeclarations": [weather_decl]}],
                    "toolConfig": {"functionCallingConfig": {"mode": "AUTO"}},
                },
            )
        self.assertEqual(s1, 200)
        self.assertEqual(h1.get("Content-Type"), "text/event-stream")
        self.assertIn(h1.get("X-Gemini-Account"), {"acct-a@example.com", "acct-b@example.com"})
        events = [
            json.loads(line[len("data: "):])
            for line in b1.splitlines()
            if line.startswith("data: {")
        ]
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["modelVersion"], "gemini-3.6-flash")
        self.assertEqual(events[0]["candidates"][0]["finishReason"], "STOP")
        self.assertEqual(
            events[0]["candidates"][0]["content"]["parts"],
            [{"functionCall": {"name": "get_weather", "args": {"city": "Hanoi"}}}],
        )

        # (b) 502 InvalidToolCall after 3 prose replies under ANY
        fail_calls: list[str] = []

        def fake_gen_fail(prompt, *args, session=None, **kw):
            fail_calls.append(session.account.email)
            return "I cannot call functions right now."

        with mock.patch("gemini_web2api.server.generate", side_effect=fake_gen_fail):
            s2, h2, b2 = self._request(
                port,
                "POST",
                "/v1beta/models/gemini-3.6-flash:streamGenerateContent?alt=sse",
                {
                    "contents": [{"role": "user", "parts": [{"text": "Weather?"}]}],
                    "tools": [{"functionDeclarations": [weather_decl]}],
                    "toolConfig": {"functionCallingConfig": {"mode": "ANY"}},
                },
            )
        self.assertEqual(s2, 502)
        self.assertEqual(h2.get("Content-Type"), "application/json")
        self.assertEqual(len(fail_calls), 3)
        self.assertEqual(len(set(fail_calls)), 1)
        self.assertEqual(h2.get("X-Gemini-Account"), fail_calls[0])
        err2 = json.loads(b2)
        self.assertEqual(err2["error"]["code"], 502)
        self.assertEqual(err2["error"]["status"], "UNAVAILABLE")
        self.assertEqual(
            err2["error"]["message"],
            "gemini did not return a valid tool call after 3 attempts: expected at least one tool call, got plain text",
        )


class ReadmeDocumentationTests(unittest.TestCase):
    """AC-11: README Tool Calling section documents the bridge, retries, 502, and history."""

    def test_readme_documents_tool_bridge(self):
        readme_path = os.path.join(os.path.dirname(os.path.dirname(__file__)), "README.md")
        with open(readme_path, "r", encoding="utf-8") as f:
            content = f.read()
        self.assertIn("## Tool Calling", content)
        section = content.split("## Tool Calling", 1)[1].split("\n## ", 1)[0]
        self.assertIn("```json", section)
        self.assertIn("third-person", section.lower())
        self.assertIn("3 attempts", section)
        self.assertIn("same account", section.lower())
        self.assertIn("502", section)
        self.assertIn("[Call Tool:", section)
        self.assertIn("[Tool Result for ID", section)


if __name__ == "__main__":
    unittest.main()
