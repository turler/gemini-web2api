"""Real end-to-end integration tests for dynamic model catalog routing."""
from __future__ import annotations

from email.message import Message
import http.client
import json
import os
import re
import threading
import unittest
from unittest import mock
import urllib.parse

from gemini_web2api.accounts import Account, AccountPool
from gemini_web2api.catalog import AccountCatalogs
from gemini_web2api.config import CONFIG
from gemini_web2api.server import GeminiHandler, MultiAccountRuntime, ThreadedServer
from gemini_web2api.session import AccountSession


_FIXTURE_PATH = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "fixtures", "otAQ7b_answer.txt"
)
with open(_FIXTURE_PATH, "r", encoding="utf-8") as _f:
    _FIXTURE_TEXT = _f.read()

_EXPECTED_CANONICAL_NAMES = [
    "gemini-auto",
    "gemini-everyday-help",
    "gemini-deeper-analysis",
    "gemini-code-complex-work",
]

_EXAMPLE_EMAIL_RE = re.compile(r"[\w.+-]+@example\.com", re.IGNORECASE)


class _FakeClock:
    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now


class _FakeCookieSource:
    def __init__(self, header: str) -> None:
        self.header = header

    def get_cookie_header(self, force: bool = False) -> str:
        return self.header


def _fixture_without_carbon() -> str:
    """Build a valid otAQ7b payload identical to _FIXTURE_TEXT but omitting Carbon."""
    lines = _FIXTURE_TEXT.splitlines()
    frame = json.loads(lines[3])
    status = json.loads(frame[0][2])
    status[15] = [entry for entry in status[15] if entry[0] != "95a4c0abcba24364"]
    frame[0][2] = json.dumps(status)
    encoded = json.dumps(frame)
    return f")]}}'\n\n{len(encoded)}\n{encoded}"


def _parse_inner(form_body: str | bytes) -> list:
    if isinstance(form_body, bytes):
        form_body = form_body.decode("utf-8")
    qs = urllib.parse.parse_qs(form_body)
    outer = json.loads(qs["f.req"][0])
    return json.loads(outer[1])


def _make_wrb_ok_line(text: str = "pong") -> str:
    inner_payload = json.dumps(["pad" * 10, None, None, None, [[None, [text]]]])
    return json.dumps([["wrb.fr", None, inner_payload]]) + (" " * 200)


class DynamicCatalogRealIntegrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.original_config = dict(CONFIG)
        CONFIG["api_keys"] = []
        CONFIG["log_requests"] = False
        CONFIG["retry_attempts"] = 1
        CONFIG["retry_delay_sec"] = 0
        CONFIG["proxy"] = None
        self._servers: list[tuple[ThreadedServer, threading.Thread]] = []

    def tearDown(self) -> None:
        for srv, thread in self._servers:
            rt = getattr(srv, "runtime", None)
            if rt is not None:
                rt.stop()
            srv.shutdown()
            srv.server_close()
            thread.join(timeout=5)
        CONFIG.clear()
        CONFIG.update(self.original_config)

    def _start_server(self, runtime: MultiAccountRuntime) -> int:
        srv = ThreadedServer(("127.0.0.1", 0), GeminiHandler, runtime=runtime)
        thread = threading.Thread(
            target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
        )
        thread.start()
        self._servers.append((srv, thread))
        return srv.server_address[1]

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

    def _make_fake_http_get(self, accounts_by_prefix: dict[str, tuple[str, str, str, str]]):
        def fake_http_get(url: str, _headers: dict[str, str]):
            for prefix, (email, xsrf, bl, sid) in accounts_by_prefix.items():
                if prefix in url:
                    html = (
                        "<html><script>window.WIZ_global_data = {"
                        f'"SNlM0e":"{xsrf}","cfb2h":"{bl}","FdrFJe":"{sid}",'
                        f'"oPEP7c":"{email}"'
                        "};</script></html>"
                    )
                    return 200, url, html, []
            raise AssertionError(f"unexpected bootstrap url: {url}")

        return fake_http_get

    def _fake_urlopen_response(self, url: str, text: str = "pong"):
        resp = mock.MagicMock()
        resp.geturl.return_value = url
        resp.headers = Message()
        resp.read.return_value = _make_wrb_ok_line(text).encode("utf-8")
        return resp

    def test_real_catalog_session_gemini_server_end_to_end_routing_and_headers(self):
        clock = _FakeClock()
        acct_a = Account("acct-a@example.com", 4)
        pool = AccountPool(
            [acct_a],
            max_concurrency=2,
            cooldown_sec=60.0,
            acquire_timeout_sec=5.0,
            clock=clock,
        )
        fake_get = self._make_fake_http_get(
            {"/u/4/": ("acct-a@example.com", "XSRF_A", "boq_bl_a", "-111111")}
        )
        sess_a = AccountSession(
            acct_a,
            _FakeCookieSource("SID=FAKE_A; SAPISID=SAP_A"),
            http_get=fake_get,
            clock=clock,
        )
        catalogs = AccountCatalogs(
            http_post=lambda _url, _hdrs, _body: (200, _FIXTURE_TEXT),
            clock=clock,
            ttl_sec=900.0,
        )
        rt = MultiAccountRuntime(
            pool,
            {"acct-a@example.com": sess_a},
            max_failover=1,
            refresh_sec=300.0,
            cookie_source_label="cdp (http://127.0.0.1:19222)",
            catalogs=catalogs,
            model_catalog="dynamic",
        )

        captured_reqs = []

        def fake_urlopen(req, context=None, timeout=30):
            captured_reqs.append(req)
            return self._fake_urlopen_response("https://gemini.google.com/u/4/app", "pong")

        with mock.patch("gemini_web2api.session._GMAIL_RE", _EXAMPLE_EMAIL_RE), \
             mock.patch("gemini_web2api.gemini.HAS_HTTPX", False), \
             mock.patch("gemini_web2api.gemini.urllib.request.urlopen", side_effect=fake_urlopen):
            rt.refresh_once()
            port = self._start_server(rt)

            st_models, _hm, body_models = self._request(port, "GET", "/v1/models")
            self.assertEqual(st_models, 200)
            model_ids = [item["id"] for item in json.loads(body_models)["data"]]
            self.assertEqual(model_ids, _EXPECTED_CANONICAL_NAMES)

            st_chat, hdrs_chat, body_chat = self._request(
                port,
                "POST",
                "/v1/chat/completions",
                {
                    "model": "gemini-4-hydrogen",
                    "reasoning_effort": "high",
                    "messages": [{"role": "user", "content": "ping"}],
                },
            )
            self.assertEqual(st_chat, 200)
            self.assertEqual(hdrs_chat.get("X-Gemini-Account"), "acct-a@example.com")
            self.assertEqual(json.loads(body_chat)["model"], "gemini-everyday-help")
            self.assertEqual(len(captured_reqs), 1)

            req = captured_reqs[0]
            hdrs = {k.lower(): v for k, v in req.header_items()}
            jspb = json.loads(hdrs["x-goog-ext-525001261-jspb"])
            self.assertEqual(len(jspb), 17)
            self.assertEqual(jspb[4], "56fdd199312815e2")
            self.assertEqual(jspb[11], 2)
            self.assertEqual(jspb[14], 1)
            self.assertEqual(jspb[15], 2)
            self.assertEqual(jspb[16], sess_a.info().gen_id)

            ext5358 = json.loads(hdrs["x-goog-ext-525005358-jspb"])
            inner = _parse_inner(req.data)
            self.assertEqual(ext5358[0], inner[59])
            self.assertEqual(inner[79], 1)
            self.assertEqual(inner[80], 2)

            before_legacy = len(captured_reqs)
            st_legacy, _hl, _bl = self._request(
                port,
                "POST",
                "/v1/chat/completions",
                {
                    "model": "gemini-3.6-flash",
                    "messages": [{"role": "user", "content": "ping"}],
                },
            )
            self.assertEqual(st_legacy, 400)
            self.assertEqual(len(captured_reqs), before_legacy)

    def test_real_catalog_per_account_subset_failover_and_pinned_400(self):
        clock = _FakeClock()
        acct_a = Account("acct-a@example.com", 4)
        acct_b = Account("acct-b@example.com", 2)
        pool = AccountPool(
            [acct_a, acct_b],
            max_concurrency=2,
            cooldown_sec=60.0,
            acquire_timeout_sec=5.0,
            clock=clock,
        )
        fake_get = self._make_fake_http_get(
            {
                "/u/4/": ("acct-a@example.com", "XSRF_A", "boq_bl_a", "-111111"),
                "/u/2/": ("acct-b@example.com", "XSRF_B", "boq_bl_b", "-222222"),
            }
        )
        sess_a = AccountSession(
            acct_a,
            _FakeCookieSource("SID=FAKE_A; SAPISID=SAP_A"),
            http_get=fake_get,
            clock=clock,
        )
        sess_b = AccountSession(
            acct_b,
            _FakeCookieSource("SID=FAKE_B; SAPISID=SAP_B"),
            http_get=fake_get,
            clock=clock,
        )
        no_carbon_fixture = _fixture_without_carbon()

        def per_account_post(url: str, _hdrs: dict[str, str], _body: str):
            if "/u/4/" in url:
                return 200, no_carbon_fixture
            if "/u/2/" in url:
                return 200, _FIXTURE_TEXT
            raise AssertionError(f"unexpected otAQ7b url: {url}")

        catalogs = AccountCatalogs(
            http_post=per_account_post,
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

        captured_reqs = []

        def fake_urlopen(req, context=None, timeout=30):
            captured_reqs.append(req)
            return self._fake_urlopen_response("https://gemini.google.com/u/2/app", "carbon-ok")

        with mock.patch("gemini_web2api.session._GMAIL_RE", _EXAMPLE_EMAIL_RE), \
             mock.patch("gemini_web2api.gemini.HAS_HTTPX", False), \
             mock.patch("gemini_web2api.gemini.urllib.request.urlopen", side_effect=fake_urlopen):
            rt.refresh_once()
            port = self._start_server(rt)

            st, hdrs, body = self._request(
                port,
                "POST",
                "/v1/chat/completions",
                {
                    "model": "gemini-carbon",
                    "messages": [{"role": "user", "content": "ping"}],
                },
            )
            self.assertEqual(st, 200)
            self.assertEqual(hdrs.get("X-Gemini-Account"), "acct-b@example.com")
            self.assertEqual(json.loads(body)["model"], "gemini-code-complex-work")
            self.assertEqual(len(captured_reqs), 1)

            req_hdrs = {k.lower(): v for k, v in captured_reqs[0].header_items()}
            jspb = json.loads(req_hdrs["x-goog-ext-525001261-jspb"])
            self.assertEqual(jspb[4], "95a4c0abcba24364")
            self.assertEqual(jspb[14], 8)

            snap = {row["email"]: row for row in rt.pool.snapshot()}
            self.assertEqual(snap["acct-a@example.com"]["status"], "ok")
            self.assertIsNone(snap["acct-a@example.com"]["last_error"])

            before_pin = len(captured_reqs)
            st_pin, _hp, _bp = self._request(
                port,
                "POST",
                "/v1/chat/completions",
                {
                    "model": "gemini-carbon",
                    "account": "acct-a@example.com",
                    "messages": [{"role": "user", "content": "ping"}],
                },
            )
            self.assertEqual(st_pin, 400)
            self.assertEqual(len(captured_reqs), before_pin)


if __name__ == "__main__":
    unittest.main()
