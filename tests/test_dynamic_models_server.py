import http.client
import json
import os
import tempfile
import threading
import unittest
from unittest import mock

from gemini_web2api.accounts import Account, AccountPool
from gemini_web2api.config import (
    CONFIG,
    DEFAULT_CONFIG,
    load_config,
    resolve_dynamic_default_model,
    validate_multi_account_config,
)
from gemini_web2api.server import GeminiHandler, MultiAccountRuntime, ThreadedServer
from gemini_web2api.session import SessionInfo

try:
    from gemini_web2api.catalog import (
        AccountCatalogs,
        CatalogModel,
        Route,
        parse_catalog,
    )
except ImportError:  # pragma: no cover - removed in Phase 3 after s1 merges
    from gemini_web2api._catalog_stub import (
        AccountCatalogs,
        CatalogModel,
        Route,
        parse_catalog,
    )


FIXTURE_PATH = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "fixtures", "otAQ7b_answer.txt"
)
with open(FIXTURE_PATH, "r", encoding="utf-8") as _f:
    FIXTURE_TEXT = _f.read()

SECRET_COOKIE_A = "FAKE_TEST_COOKIE_A_DO_NOT_LOG_12345"
SECRET_COOKIE_B = "FAKE_TEST_COOKIE_B_DO_NOT_LOG_67890"
SECRET_XSRF_A = "FAKE_TEST_XSRF_A_99999"
SECRET_XSRF_B = "FAKE_TEST_XSRF_B_88888"

LEGACY_MODELS = (
    "gemini-3.7-flash",
    "gemini-3.6-flash",
    "gemini-3.5-flash",
    "gemini-3.5-flash-thinking",
    "gemini-3.5-flash-thinking-lite",
    "gemini-3.1-pro",
    "gemini-3.1-pro-enhanced",
    "gemini-flash-lite",
)

EXPECTED_CANONICAL_NAMES = [
    "gemini-auto",
    "gemini-everyday-help",
    "gemini-deeper-analysis",
    "gemini-code-complex-work",
]


class FakeClock:
    def __init__(self, start: float = 1000.0):
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, sec: float) -> None:
        self.now += sec


class FakeSession:
    def __init__(self, account: Account, cookie_secret: str, xsrf: str, bl: str, sapisid: str = "FAKE_SAP"):
        self.account = account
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


class DynamicCatalogConfigTests(unittest.TestCase):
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

    def test_config_defaults_and_validation_for_model_catalog_and_ttl(self):
        self.assertEqual(DEFAULT_CONFIG["model_catalog"], "dynamic")
        self.assertEqual(DEFAULT_CONFIG["model_catalog_ttl_sec"], 900)
        self.assertEqual(DEFAULT_CONFIG["default_model"], "gemini-3.6-flash")

        parsed_dyn = validate_multi_account_config({
            "accounts": ["acct-a@example.com:4"],
            "model_catalog": "dynamic",
            "model_catalog_ttl_sec": 900,
        })
        self.assertEqual(len(parsed_dyn), 1)

        parsed_static = validate_multi_account_config({
            "accounts": ["acct-a@example.com:4"],
            "model_catalog": "static",
            "model_catalog_ttl_sec": 0.5,
        })
        self.assertEqual(len(parsed_static), 1)

        with self.assertRaises(ValueError):
            validate_multi_account_config({
                "accounts": ["acct-a@example.com:4"],
                "model_catalog": "bogus",
            })

        for bad_ttl in (0, -1, True, False, "900", None):
            with self.subTest(bad_ttl=bad_ttl):
                with self.assertRaises(ValueError):
                    validate_multi_account_config({
                        "accounts": ["acct-a@example.com:4"],
                        "model_catalog_ttl_sec": bad_ttl,
                    })

    def test_dynamic_default_model_defaults_to_gemini_auto_and_honors_explicit_override(self):
        self.assertEqual(
            resolve_dynamic_default_model({"accounts": ["acct-a@example.com:4"]}),
            "gemini-auto",
        )
        self.assertEqual(
            resolve_dynamic_default_model(dict(DEFAULT_CONFIG, accounts=["acct-a@example.com:4"])),
            "gemini-auto",
        )
        self.assertEqual(
            resolve_dynamic_default_model({
                "accounts": ["acct-a@example.com:4"],
                "default_model": "gemini-neon",
            }),
            "gemini-neon",
        )
        cfg_path = self._write_temp_config({
            "accounts": ["acct-a@example.com:4"],
            "default_model": "gemini-3.6-flash",
        })
        load_config(cfg_path)
        self.assertEqual(resolve_dynamic_default_model(CONFIG), "gemini-3.6-flash")

        CONFIG.clear()
        CONFIG.update(DEFAULT_CONFIG)
        cfg_path2 = self._write_temp_config({
            "accounts": ["acct-a@example.com:4"],
        })
        load_config(cfg_path2)
        self.assertEqual(resolve_dynamic_default_model(CONFIG), "gemini-auto")


class _DynamicServerTestBase(unittest.TestCase):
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

    def _make_dynamic_runtime(
        self,
        *,
        http_post=None,
        max_failover: int = 1,
        default_model: str | None = None,
        refresh: bool = True,
    ):
        clock = FakeClock()
        acct_a = Account("acct-a@example.com", 4)
        acct_b = Account("acct-b@example.com", 2)
        pool = AccountPool(
            [acct_a, acct_b],
            max_concurrency=2,
            cooldown_sec=60.0,
            acquire_timeout_sec=5.0,
            clock=clock,
        )
        sess_a = FakeSession(acct_a, SECRET_COOKIE_A, SECRET_XSRF_A, "bl_A", "SAP_A")
        sess_b = FakeSession(acct_b, SECRET_COOKIE_B, SECRET_XSRF_B, "bl_B", "SAP_B")
        post_fn = http_post or (lambda url, headers, body: (200, FIXTURE_TEXT))
        catalogs = AccountCatalogs(http_post=post_fn, clock=clock, ttl_sec=900.0)
        rt = MultiAccountRuntime(
            pool,
            {"acct-a@example.com": sess_a, "acct-b@example.com": sess_b},
            max_failover=max_failover,
            refresh_sec=300.0,
            cookie_source_label="cdp (http://127.0.0.1:19222)",
            catalogs=catalogs,
            model_catalog="dynamic",
            default_model=default_model,
        )
        if refresh:
            rt.refresh_once()
        return rt, clock, sess_a, sess_b


class DynamicCatalogEndpointsAndRefreshTests(_DynamicServerTestBase):
    def test_dynamic_model_listings_v1_v1beta_and_root(self):
        rt, _clock, _sa, _sb = self._make_dynamic_runtime()
        port = self._start_server(rt)

        # GET /v1/models
        st, _h, body = self._request(port, "GET", "/v1/models")
        self.assertEqual(st, 200)
        data = json.loads(body)
        self.assertEqual(data["object"], "list")
        ids = [item["id"] for item in data["data"]]
        self.assertEqual(ids, EXPECTED_CANONICAL_NAMES)
        by_id = {item["id"]: item for item in data["data"]}
        self.assertEqual(by_id["gemini-everyday-help"]["display_name"], "Everyday help")
        self.assertEqual(by_id["gemini-everyday-help"]["description"], "4 Hydrogen")
        self.assertEqual(by_id["gemini-deeper-analysis"]["display_name"], "Deeper analysis")
        self.assertEqual(by_id["gemini-deeper-analysis"]["description"], "Neon")
        for legacy in LEGACY_MODELS:
            self.assertNotIn(legacy, ids)
        for alias in ("gemini-4-hydrogen", "gemini-neon", "gemini-carbon"):
            self.assertNotIn(alias, ids)

        # GET /v1beta/models
        st2, _h2, body2 = self._request(port, "GET", "/v1beta/models")
        self.assertEqual(st2, 200)
        v1beta = json.loads(body2)
        v1beta_names = [m["name"] for m in v1beta["models"]]
        self.assertEqual(v1beta_names, [f"models/{n}" for n in EXPECTED_CANONICAL_NAMES])
        v1beta_by_name = {m["name"]: m for m in v1beta["models"]}
        self.assertEqual(v1beta_by_name["models/gemini-code-complex-work"]["displayName"], "Code & complex work")
        self.assertEqual(v1beta_by_name["models/gemini-code-complex-work"]["description"], "Carbon")
        self.assertEqual(
            v1beta_by_name["models/gemini-auto"]["supportedGenerationMethods"],
            ["generateContent", "streamGenerateContent"],
        )

        # GET /
        st3, _h3, body3 = self._request(port, "GET", "/")
        self.assertEqual(st3, 200)
        root = json.loads(body3)
        self.assertEqual(root["status"], "ok")
        self.assertEqual(root["models"], EXPECTED_CANONICAL_NAMES)

    def test_accounts_endpoint_includes_catalog_fields_and_no_secrets(self):
        rt, clock, _sa, _sb = self._make_dynamic_runtime()
        clock.advance(12.5)
        port = self._start_server(rt)

        st, _h, raw = self._request(port, "GET", "/v1/accounts")
        self.assertEqual(st, 200)
        self.assertNotIn(SECRET_COOKIE_A, raw)
        self.assertNotIn(SECRET_COOKIE_B, raw)
        self.assertNotIn(SECRET_XSRF_A, raw)
        self.assertNotIn(SECRET_XSRF_B, raw)
        for internal_id in ("8c46e95b1a07cecc", "56fdd199312815e2", "e6fa609c3fa255c0", "95a4c0abcba24364"):
            self.assertNotIn(internal_id, raw)

        rows = {row["email"]: row for row in json.loads(raw)["data"]}
        for email in ("acct-a@example.com", "acct-b@example.com"):
            self.assertEqual(rows[email]["models"], 4)
            self.assertEqual(rows[email]["catalog_age_sec"], 12.5)
            self.assertIsNone(rows[email]["catalog_error"])

    def test_refresh_once_failure_keeps_last_good_leaves_ok_unless_session_rejected(self):
        mode = {"acct-a": "ok", "acct-b": "ok"}

        def fake_http_post(url, headers, body):
            key = "acct-a" if "/u/4/" in url else "acct-b"
            state = mode[key]
            if state == "ok":
                return 200, FIXTURE_TEXT
            if state == "http500":
                return 500, "temporary upstream failure"
            if state == "http401":
                return 401, "unauthorized"
            raise AssertionError(f"unexpected state {state}")

        rt, clock, _sa, _sb = self._make_dynamic_runtime(http_post=fake_http_post, refresh=True)
        port = self._start_server(rt)

        # Second refresh: non-session error on acct-a keeps last good list and status=ok
        mode["acct-a"] = "http500"
        clock.advance(10.0)
        logs: list[str] = []
        with mock.patch("gemini_web2api.server.log", side_effect=logs.append):
            rt.refresh_once()

        self.assertEqual(len(rt.catalogs.models("acct-a@example.com")), 4)
        st, _h, raw = self._request(port, "GET", "/v1/accounts")
        self.assertEqual(st, 200)
        rows = {r["email"]: r for r in json.loads(raw)["data"]}
        self.assertEqual(rows["acct-a@example.com"]["status"], "ok")
        self.assertEqual(rows["acct-a@example.com"]["models"], 4)
        self.assertIsNotNone(rows["acct-a@example.com"]["catalog_error"])
        joined_logs = "\n".join(logs)
        self.assertIn("acct-a@example.com", joined_logs)
        self.assertNotIn(SECRET_COOKIE_A, joined_logs)
        self.assertNotIn(SECRET_XSRF_A, joined_logs)

        # Third refresh: session_rejected (HTTP 401) marks acct-a invalid
        mode["acct-a"] = "http401"
        clock.advance(10.0)
        with mock.patch("gemini_web2api.server.log", side_effect=logs.append):
            rt.refresh_once()

        rows2 = {r["email"]: r for r in rt.pool.snapshot()}
        self.assertEqual(rows2["acct-a@example.com"]["status"], "invalid")
        self.assertEqual(rows2["acct-b@example.com"]["status"], "ok")

    def test_refresh_once_logs_warning_when_configured_default_model_missing_from_union(self):
        rt, _clock, _sa, _sb = self._make_dynamic_runtime(
            default_model="gemini-3.6-flash",
            refresh=False,
        )
        logs: list[str] = []
        with mock.patch("gemini_web2api.server.log", side_effect=logs.append):
            rt.refresh_once()

        joined = "\n".join(logs)
        self.assertIn("gemini-3.6-flash", joined)


def _fixture_without_carbon() -> str:
    """Build a valid otAQ7b payload identical to FIXTURE_TEXT but omitting Carbon."""
    lines = FIXTURE_TEXT.splitlines()
    frame = json.loads(lines[3])
    status = json.loads(frame[0][2])
    status[15] = [entry for entry in status[15] if entry[0] != "95a4c0abcba24364"]
    frame[0][2] = json.dumps(status)
    encoded = json.dumps(frame)
    return f")]}}'\n\n{len(encoded)}\n{encoded}"


class DynamicCatalogRoutingAndFailoverTests(_DynamicServerTestBase):
    def test_unknown_and_all_eight_legacy_models_return_400_with_zero_upstream_calls_across_all_endpoints(self):
        rt, _clock, _sa, _sb = self._make_dynamic_runtime()
        port = self._start_server(rt)
        calls = []

        def fail_if_called(*args, **kwargs):
            calls.append((args, kwargs))
            raise AssertionError("upstream must not be called for unsupported model")

        bad_names = ("gemini-9-ultra",) + LEGACY_MODELS
        with mock.patch("gemini_web2api.server.generate", side_effect=fail_if_called), \
             mock.patch("gemini_web2api.server.generate_stream", side_effect=fail_if_called):
            for name in bad_names:
                with self.subTest(endpoint="chat", model=name):
                    st, _h, body = self._request(
                        port,
                        "POST",
                        "/v1/chat/completions",
                        {"model": name, "messages": [{"role": "user", "content": "hi"}]},
                    )
                    self.assertEqual(st, 400)
                    for canon in EXPECTED_CANONICAL_NAMES:
                        self.assertIn(canon, body)

                with self.subTest(endpoint="responses", model=name):
                    st, _h, body = self._request(
                        port,
                        "POST",
                        "/v1/responses",
                        {"model": name, "input": "hi"},
                    )
                    self.assertEqual(st, 400)
                    for canon in EXPECTED_CANONICAL_NAMES:
                        self.assertIn(canon, body)

                with self.subTest(endpoint="google_generate", model=name):
                    st, _h, body = self._request(
                        port,
                        "POST",
                        f"/v1beta/models/{name}:generateContent",
                        {"contents": [{"role": "user", "parts": [{"text": "hi"}]}]},
                    )
                    self.assertEqual(st, 400)
                    for canon in EXPECTED_CANONICAL_NAMES:
                        self.assertIn(canon, body)

                with self.subTest(endpoint="google_stream", model=name):
                    st, _h, body = self._request(
                        port,
                        "POST",
                        f"/v1beta/models/{name}:streamGenerateContent",
                        {"contents": [{"role": "user", "parts": [{"text": "hi"}]}]},
                    )
                    self.assertEqual(st, 400)
                    for canon in EXPECTED_CANONICAL_NAMES:
                        self.assertIn(canon, body)

        self.assertEqual(calls, [])

    def test_alias_routes_to_discovered_model_and_returns_canonical_name_and_default_auto(self):
        rt, _clock, _sa, _sb = self._make_dynamic_runtime()
        port = self._start_server(rt)
        seen_routes: list[Route] = []

        def fake_generate(prompt, model_id, think_mode, file_refs, extra_fields, *, session=None, on_set_cookie=None, route=None):
            seen_routes.append(route)
            return "pong"

        def fake_stream(prompt, model_id, think_mode, file_refs, extra_fields, *, session=None, on_set_cookie=None, route=None):
            seen_routes.append(route)
            yield "po"
            yield "ng"

        with mock.patch("gemini_web2api.server.generate", side_effect=fake_generate), \
             mock.patch("gemini_web2api.server.generate_stream", side_effect=fake_stream):
            # Alias on non-stream chat
            st, _h, body = self._request(
                port,
                "POST",
                "/v1/chat/completions",
                {"model": "gemini-4-hydrogen", "messages": [{"role": "user", "content": "ping"}]},
            )
            self.assertEqual(st, 200)
            self.assertEqual(json.loads(body)["model"], "gemini-everyday-help")
            self.assertIsInstance(seen_routes[-1], Route)
            self.assertEqual(seen_routes[-1].model.model_id, "56fdd199312815e2")
            self.assertEqual(seen_routes[-1].thinking, 1)

            # Alias on streaming chat (SSE)
            st_s, _hs, body_s = self._request(
                port,
                "POST",
                "/v1/chat/completions",
                {"model": "gemini-4-hydrogen", "stream": True, "messages": [{"role": "user", "content": "ping"}]},
            )
            self.assertEqual(st_s, 200)
            self.assertEqual(seen_routes[-1].model.model_id, "56fdd199312815e2")
            sse_models = [
                json.loads(line[6:])["model"]
                for line in body_s.splitlines()
                if line.startswith("data: ") and line != "data: [DONE]"
            ]
            self.assertTrue(sse_models)
            self.assertTrue(all(m == "gemini-everyday-help" for m in sse_models))

            # Omitted model -> gemini-auto
            st_d, _hd, body_d = self._request(
                port,
                "POST",
                "/v1/chat/completions",
                {"messages": [{"role": "user", "content": "ping"}]},
            )
            self.assertEqual(st_d, 200)
            self.assertEqual(json.loads(body_d)["model"], "gemini-auto")
            self.assertEqual(seen_routes[-1].model.model_id, "8c46e95b1a07cecc")

            # Legacy @think=0 suffix stripped with one log line and routed to Neon
            logs: list[str] = []
            with mock.patch("gemini_web2api.server.log", side_effect=logs.append):
                st_t, _ht, body_t = self._request(
                    port,
                    "POST",
                    "/v1/chat/completions",
                    {"model": "gemini-neon@think=0", "messages": [{"role": "user", "content": "ping"}]},
                )
            self.assertEqual(st_t, 200)
            self.assertEqual(json.loads(body_t)["model"], "gemini-deeper-analysis")
            self.assertEqual(seen_routes[-1].model.model_id, "e6fa609c3fa255c0")
            think_logs = [entry for entry in logs if "@think" in entry]
            self.assertEqual(len(think_logs), 1)

            # Google endpoint alias -> canonical modelVersion
            st_g, _hg, body_g = self._request(
                port,
                "POST",
                "/v1beta/models/gemini-neon:generateContent",
                {"contents": [{"role": "user", "parts": [{"text": "ping"}]}]},
            )
            self.assertEqual(st_g, 200)
            self.assertEqual(json.loads(body_g)["modelVersion"], "gemini-deeper-analysis")
            self.assertEqual(seen_routes[-1].model.model_id, "e6fa609c3fa255c0")

    def test_reasoning_effort_and_google_thinking_budget_mapping_and_invalid_400(self):
        rt, _clock, _sa, _sb = self._make_dynamic_runtime()
        port = self._start_server(rt)
        seen_routes: list[Route] = []

        def fake_generate(prompt, model_id, think_mode, file_refs, extra_fields, *, session=None, on_set_cookie=None, route=None):
            seen_routes.append(route)
            return "ok"

        with mock.patch("gemini_web2api.server.generate", side_effect=fake_generate):
            effort_cases = [
                (None, 1),
                ("none", 1),
                ("minimal", 1),
                ("low", 1),
                ("medium", 4),
                ("high", 2),
                ("xhigh", 2),
            ]
            for effort, expected in effort_cases:
                with self.subTest(endpoint="chat", effort=effort):
                    payload = {"model": "gemini-neon", "messages": [{"role": "user", "content": "hi"}]}
                    if effort is not None:
                        payload["reasoning_effort"] = effort
                    st, _h, _b = self._request(port, "POST", "/v1/chat/completions", payload)
                    self.assertEqual(st, 200)
                    self.assertEqual(seen_routes[-1].thinking, expected)

                with self.subTest(endpoint="responses", effort=effort):
                    payload = {"model": "gemini-neon", "input": "hi"}
                    if effort is not None:
                        payload["reasoning"] = {"effort": effort}
                    st, _h, _b = self._request(port, "POST", "/v1/responses", payload)
                    self.assertEqual(st, 200)
                    self.assertEqual(seen_routes[-1].thinking, expected)

            # Invalid reasoning_effort -> 400 with 0 upstream calls
            before = len(seen_routes)
            st_bad_c, _hc, _bc = self._request(
                port,
                "POST",
                "/v1/chat/completions",
                {"model": "gemini-neon", "reasoning_effort": "bogus", "messages": [{"role": "user", "content": "hi"}]},
            )
            self.assertEqual(st_bad_c, 400)
            st_bad_r, _hr, _br = self._request(
                port,
                "POST",
                "/v1/responses",
                {"model": "gemini-neon", "reasoning_effort": "bogus", "input": "hi"},
            )
            self.assertEqual(st_bad_r, 400)
            self.assertEqual(len(seen_routes), before)

            # Google generationConfig.thinkingConfig.thinkingBudget mapping
            for budget, expected in ((0, 1), (-1, 1), (8192, 4), (8193, 2)):
                with self.subTest(endpoint="google", budget=budget):
                    st, _h, _b = self._request(
                        port,
                        "POST",
                        "/v1beta/models/gemini-neon:generateContent",
                        {
                            "contents": [{"role": "user", "parts": [{"text": "hi"}]}],
                            "generationConfig": {"thinkingConfig": {"thinkingBudget": budget}},
                        },
                    )
                    self.assertEqual(st, 200)
                    self.assertEqual(seen_routes[-1].thinking, expected)

            # Invalid Google thinkingBudget -> 400 with 0 upstream calls
            before_g = len(seen_routes)
            for bad_budget in ("bad", True):
                with self.subTest(bad_budget=bad_budget):
                    st_bg, _hbg, _bbg = self._request(
                        port,
                        "POST",
                        "/v1beta/models/gemini-neon:generateContent",
                        {
                            "contents": [{"role": "user", "parts": [{"text": "hi"}]}],
                            "generationConfig": {"thinkingConfig": {"thinkingBudget": bad_budget}},
                        },
                    )
                    self.assertEqual(st_bg, 400)
            self.assertEqual(len(seen_routes), before_g)

    def test_account_missing_model_fails_over_without_penalty_and_pinned_returns_400(self):
        no_carbon_fixture = _fixture_without_carbon()

        def per_account_post(url, headers, body):
            if "/u/4/" in url:
                return 200, no_carbon_fixture
            return 200, FIXTURE_TEXT

        for max_failover in (0, 1):
            with self.subTest(max_failover=max_failover):
                rt, _clock, _sa, _sb = self._make_dynamic_runtime(
                    http_post=per_account_post,
                    max_failover=max_failover,
                )
                port = self._start_server(rt)
                seen = []

                def fake_generate(prompt, model_id, think_mode, file_refs, extra_fields, *, session=None, on_set_cookie=None, route=None):
                    seen.append((session.account.email, route.model.model_id))
                    return "carbon-ok"

                def fake_stream(prompt, model_id, think_mode, file_refs, extra_fields, *, session=None, on_set_cookie=None, route=None):
                    seen.append((session.account.email, route.model.model_id))
                    yield "carbon-stream"

                with mock.patch("gemini_web2api.server.generate", side_effect=fake_generate), \
                     mock.patch("gemini_web2api.server.generate_stream", side_effect=fake_stream):
                    # Unpinned non-stream -> lands on acct-b without penalizing acct-a
                    st, hdrs, body = self._request(
                        port,
                        "POST",
                        "/v1/chat/completions",
                        {"model": "gemini-carbon", "messages": [{"role": "user", "content": "hi"}]},
                    )
                    self.assertEqual(st, 200)
                    self.assertEqual(hdrs.get("X-Gemini-Account"), "acct-b@example.com")
                    self.assertEqual(json.loads(body)["model"], "gemini-code-complex-work")
                    self.assertEqual(seen[-1], ("acct-b@example.com", "95a4c0abcba24364"))

                    # Unpinned stream=True -> lands on acct-b without penalizing acct-a
                    st_s, hdrs_s, body_s = self._request(
                        port,
                        "POST",
                        "/v1/chat/completions",
                        {"model": "gemini-carbon", "stream": True, "messages": [{"role": "user", "content": "hi"}]},
                    )
                    self.assertEqual(st_s, 200)
                    self.assertEqual(hdrs_s.get("X-Gemini-Account"), "acct-b@example.com")
                    self.assertIn("gemini-code-complex-work", body_s)
                    self.assertEqual(seen[-1], ("acct-b@example.com", "95a4c0abcba24364"))

                    # Account A remained ok with last_error=None
                    snap = {row["email"]: row for row in rt.pool.snapshot()}
                    self.assertEqual(snap["acct-a@example.com"]["status"], "ok")
                    self.assertIsNone(snap["acct-a@example.com"]["last_error"])

                    # Pinned to A -> 400 mentioning "not available on pinned account", 0 upstream calls
                    before_pin = len(seen)
                    st_p, _hp, body_p = self._request(
                        port,
                        "POST",
                        "/v1/chat/completions",
                        {
                            "model": "gemini-carbon",
                            "account": "acct-a@example.com",
                            "messages": [{"role": "user", "content": "hi"}],
                        },
                    )
                    self.assertEqual(st_p, 400)
                    self.assertIn("not available on pinned account", body_p)

                    st_ps, _hps, body_ps = self._request(
                        port,
                        "POST",
                        "/v1/chat/completions",
                        {
                            "model": "gemini-carbon",
                            "account": "acct-a@example.com",
                            "stream": True,
                            "messages": [{"role": "user", "content": "hi"}],
                        },
                    )
                    self.assertEqual(st_ps, 400)
                    self.assertIn("not available on pinned account", body_ps)
                    self.assertEqual(len(seen), before_pin)

    def test_empty_catalog_union_returns_503_on_chat_responses_and_google(self):
        rt, _clock, _sa, _sb = self._make_dynamic_runtime(refresh=False)
        port = self._start_server(rt)
        calls = []

        def fail_if_called(*args, **kwargs):
            calls.append((args, kwargs))
            raise AssertionError("upstream must not be called when catalog is empty")

        with mock.patch("gemini_web2api.server.generate", side_effect=fail_if_called), \
             mock.patch("gemini_web2api.server.generate_stream", side_effect=fail_if_called):
            st1, _h1, _b1 = self._request(
                port,
                "POST",
                "/v1/chat/completions",
                {"model": "gemini-auto", "messages": [{"role": "user", "content": "hi"}]},
            )
            self.assertEqual(st1, 503)

            st2, _h2, _b2 = self._request(
                port,
                "POST",
                "/v1/responses",
                {"model": "gemini-auto", "input": "hi"},
            )
            self.assertEqual(st2, 503)

            st3, _h3, _b3 = self._request(
                port,
                "POST",
                "/v1beta/models/gemini-auto:generateContent",
                {"contents": [{"role": "user", "parts": [{"text": "hi"}]}]},
            )
            self.assertEqual(st3, 503)

            st4, _h4, _b4 = self._request(
                port,
                "POST",
                "/v1beta/models/gemini-auto:streamGenerateContent",
                {"contents": [{"role": "user", "parts": [{"text": "hi"}]}]},
            )
            self.assertEqual(st4, 503)

        self.assertEqual(calls, [])

    def test_static_mode_and_single_account_mode_preserve_legacy_behavior(self):
        # Static multi-account mode via from_config
        rt_static = MultiAccountRuntime.from_config({
            "accounts": ["acct-a@example.com:4"],
            "model_catalog": "static",
            "cookie_source": "file",
        })
        self.assertFalse(rt_static.is_dynamic)
        acct_a = Account("acct-a@example.com", 4)
        rt_static.sessions["acct-a@example.com"] = FakeSession(
            acct_a, SECRET_COOKIE_A, SECRET_XSRF_A, "bl_A", "SAP_A"
        )
        port_static = self._start_server(rt_static)

        st_m, _hm, body_m = self._request(port_static, "GET", "/v1/models")
        self.assertEqual(st_m, 200)
        static_ids = [item["id"] for item in json.loads(body_m)["data"]]
        self.assertIn("gemini-3.6-flash", static_ids)
        self.assertIn("gemini-3.1-pro", static_ids)

        static_kwargs = []

        def legacy_generate(*args, **kwargs):
            static_kwargs.append(kwargs)
            return "legacy-ok"

        with mock.patch("gemini_web2api.server.generate", side_effect=legacy_generate):
            st_ok, _h, body_ok = self._request(
                port_static,
                "POST",
                "/v1/chat/completions",
                {"model": "gemini-3.6-flash", "messages": [{"role": "user", "content": "hi"}]},
            )
            self.assertEqual(st_ok, 200)
            self.assertEqual(json.loads(body_ok)["model"], "gemini-3.6-flash")
            self.assertNotIn("route", static_kwargs[-1])

            # Unknown model falls back to default in static mode
            st_fb, _h, body_fb = self._request(
                port_static,
                "POST",
                "/v1/chat/completions",
                {"model": "gemini-9-ultra", "messages": [{"role": "user", "content": "hi"}]},
            )
            self.assertEqual(st_fb, 200)
            self.assertEqual(json.loads(body_fb)["model"], "gemini-3.6-flash")
            self.assertNotIn("route", static_kwargs[-1])

        # Single-account mode (runtime=None)
        port_single = self._start_server(None)
        st_sm, _hsm, body_sm = self._request(port_single, "GET", "/v1/models")
        self.assertEqual(st_sm, 200)
        self.assertIn("gemini-3.6-flash", [item["id"] for item in json.loads(body_sm)["data"]])

        with mock.patch("gemini_web2api.server.generate", side_effect=legacy_generate):
            st_s1, _hs1, body_s1 = self._request(
                port_single,
                "POST",
                "/v1/chat/completions",
                {"model": "gemini-9-ultra", "messages": [{"role": "user", "content": "hi"}]},
            )
            self.assertEqual(st_s1, 200)
            self.assertEqual(json.loads(body_s1)["model"], "gemini-3.6-flash")
            self.assertNotIn("route", static_kwargs[-1])

    def test_deploy_multi_example_and_readme_document_dynamic_catalog(self):
        repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        cfg_path = os.path.join(repo_root, "deploy", "config.multi.example.json")
        with open(cfg_path, "r", encoding="utf-8") as f:
            cfg = json.load(f)
        self.assertEqual(cfg.get("model_catalog"), "dynamic")
        self.assertEqual(cfg.get("model_catalog_ttl_sec"), 900)

        readme_path = os.path.join(repo_root, "README.md")
        with open(readme_path, "r", encoding="utf-8") as f:
            readme = f.read()
        for token in (
            "model_catalog",
            "model_catalog_ttl_sec",
            "reasoning_effort",
            "gemini-auto",
            '"static"',
            "thinkingBudget",
            "catalog_age_sec",
            "catalog_error",
        ):
            self.assertIn(token, readme)


if __name__ == "__main__":
    unittest.main()
