"""Tests for session routing fields and Gemini StreamGenerate routing."""
from __future__ import annotations

from email.message import Message
import io
import json
import re
from types import SimpleNamespace
import unittest
from unittest import mock
import urllib.error
import urllib.parse
import uuid

from gemini_web2api.catalog import CatalogModel, Route
from gemini_web2api.config import CONFIG
from gemini_web2api.gemini import (
    _build_headers,
    _build_payload,
    generate,
    generate_stream,
)
from gemini_web2api.session import AccountSession, SessionInfo


class _FakeCookieSource:
    def __init__(self, header: str) -> None:
        self.header = header

    def get_cookie_header(self, force: bool = False) -> str:
        return self.header


class SessionRoutingFieldsTests(unittest.TestCase):
    def test_session_info_defaults_keep_existing_constructors_compatible(self):
        acc = SimpleNamespace(email="acct-a@example.com", u_index=4)

        info_pos = SessionInfo(
            acc,
            "SID=FAKE; SAPISID=SAP_FAKE",
            "XSRF_FAKE",
            "boq_test",
            "SAP_FAKE",
            100.0,
        )
        info_kw = SessionInfo(
            account=acc,
            cookie_header="SID=FAKE; SAPISID=SAP_FAKE",
            xsrf="XSRF_FAKE",
            bl="boq_test",
            sapisid="SAP_FAKE",
            fetched_at=100.0,
        )

        for info in (info_pos, info_kw):
            self.assertIsNone(info.sid)
            self.assertTrue(info.gen_id)
            self.assertEqual(info.gen_id, info.gen_id.upper())
            parsed = uuid.UUID(info.gen_id)
            self.assertEqual(parsed.version, 4)

        self.assertNotEqual(info_pos.gen_id, info_kw.gen_id)

    def test_account_session_extracts_optional_sid_and_reuses_gen_id_across_refreshes(self):
        cookie_src = _FakeCookieSource("SID=FAKE; SAPISID=SAP_FAKE")
        html_with_sid = (
            '<html><script>window.WIZ_global_data = {'
            '"SNlM0e":"XSRF_1","cfb2h":"BL_1","FdrFJe":"-1234567890",'
            '"oPEP7c":"acct-a@example.com"};</script></html>'
        )
        html_without_sid = (
            '<html><script>window.WIZ_global_data = {'
            '"SNlM0e":"XSRF_2","cfb2h":"BL_2",'
            '"oPEP7c":"acct-a@example.com"};</script></html>'
        )
        responses = [html_with_sid, html_without_sid]
        idx = 0

        def fake_http_get(url: str, _headers: dict[str, str]):
            nonlocal idx
            body = responses[idx]
            idx += 1
            return 200, url, body, []

        acc = SimpleNamespace(email="acct-a@example.com", u_index=4)
        example_re = re.compile(r"[\w.+-]+@example\.com", re.IGNORECASE)
        with mock.patch("gemini_web2api.session._GMAIL_RE", example_re):
            sess = AccountSession(acc, cookie_src, http_get=fake_http_get)
            info1 = sess.info()
            info2 = sess.info(force=True)

        self.assertEqual(info1.sid, "-1234567890")
        self.assertIsNone(info2.sid)
        self.assertEqual(info1.gen_id, info2.gen_id)
        self.assertEqual(info1.gen_id, info1.gen_id.upper())
        self.assertEqual(uuid.UUID(info1.gen_id).version, 4)


_GOLDEN_PAYLOAD = (
    "f.req=%5Bnull%2C+%22%5B%5B%5C%22hello%5C%22%2C+0%2C+null%2C+null%2C+null%2C+null%2C+0%5D"
    "%2C+%5B%5C%22en%5C%22%5D%2C+%5B%5C%22%5C%22%2C+%5C%22%5C%22%2C+%5C%22%5C%22%2C+null%2C+"
    "null%2C+null%2C+null%2C+null%2C+null%2C+%5C%22%5C%22%5D%2C+null%2C+null%2C+null%2C+%5B0%5D"
    "%2C+1%2C+null%2C+null%2C+1%2C+0%2C+null%2C+null%2C+null%2C+null%2C+null%2C+%5B%5B4%5D%5D%2C+"
    "0%2C+null%2C+null%2C+null%2C+null%2C+null%2C+null%2C+null%2C+null%2C+1%2C+null%2C+null%2C+"
    "%5B4%5D%2C+2%2C+null%2C+null%2C+null%2C+null%2C+null%2C+null%2C+null%2C+null%2C+null%2C+"
    "%5B2%5D%2C+null%2C+null%2C+null%2C+null%2C+null%2C+null%2C+null%2C+null%2C+null%2C+null%2C+"
    "null%2C+0%2C+null%2C+null%2C+null%2C+null%2C+null%2C+%5C%2211111111-2222-3333-4444-"
    "555555555555%5C%22%2C+null%2C+%5B%5D%2C+null%2C+null%2C+null%2C+null%2C+null%2C+null%2C+"
    "1%2C+null%2C+null%2C+null%2C+null%2C+null%2C+null%2C+null%2C+null%2C+null%2C+null%2C+3%2C+"
    "3%2C+null%2C+null%2C+null%2C+null%2C+null%2C+null%2C+null%2C+null%2C+null%2C+null%2C+null"
    "%2C+null%2C+null%2C+null%2C+null%2C+null%2C+null%2C+null%2C+null%2C+null%2C+null%5D%22%5D"
    "&at=XSRF_GOLDEN"
)

_GOLDEN_HEADERS = {
    "Content-Type": "application/x-www-form-urlencoded",
    "Origin": "https://gemini.google.com",
    "Referer": "https://gemini.google.com/u/4/app",
    "X-Same-Domain": "1",
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
    "X-Goog-AuthUser": "4",
    "Cookie": "SID=FAKE; SAPISID=SAP_GOLDEN",
    "Authorization": "SAPISIDHASH 1700000123_d999ab343993320e841ffbedb7502517ddb42fce",
}


def _parse_inner(form_body: str | bytes) -> list:
    if isinstance(form_body, bytes):
        form_body = form_body.decode("utf-8")
    qs = urllib.parse.parse_qs(form_body)
    outer = json.loads(qs["f.req"][0])
    return json.loads(outer[1])


def _make_wrb_ok_line(text: str = "pong") -> str:
    inner_payload = json.dumps(["pad" * 10, None, None, None, [[None, [text]]]])
    return json.dumps([["wrb.fr", None, inner_payload]]) + (" " * 200)


class GeminiRoutingTests(unittest.TestCase):
    def setUp(self) -> None:
        self.original_config = dict(CONFIG)
        CONFIG["log_requests"] = False
        CONFIG["temporary_chats"] = False
        CONFIG["retry_attempts"] = 1
        CONFIG["retry_delay_sec"] = 0

    def tearDown(self) -> None:
        CONFIG.clear()
        CONFIG.update(self.original_config)

    def _make_session(self, *, gen_id: str = "GEN-UUID-1") -> SessionInfo:
        return SessionInfo(
            account=SimpleNamespace(email="acct-a@example.com", u_index=4),
            cookie_header="SID=FAKE; SAPISID=SAP_GOLDEN",
            xsrf="XSRF_GOLDEN",
            bl="boq_golden",
            sapisid="SAP_GOLDEN",
            fetched_at=100.0,
            sid="-123456",
            gen_id=gen_id,
        )

    def _neon_route(self, *, thinking: int = 1) -> Route:
        model = CatalogModel(
            name="gemini-deeper-analysis",
            model_id="e6fa609c3fa255c0",
            number=3,
            capacity=2,
            capacity_field=12,
            display="Deeper analysis",
            category="Neon",
            aliases=("e6fa609c3fa255c0", "neon", "gemini-neon"),
        )
        return Route(model=model, thinking=thinking)

    def _fake_urllib_ok_resp(self, text: str = "pong"):
        resp = mock.MagicMock()
        resp.geturl.return_value = "https://gemini.google.com/u/4/app"
        resp.headers = Message()
        resp.read.return_value = _make_wrb_ok_line(text).encode("utf-8")
        return resp

    def test_route_none_payload_and_headers_golden(self):
        sess = self._make_session()
        fixed_uuid = uuid.UUID("11111111-2222-3333-4444-555555555555")
        with mock.patch("gemini_web2api.gemini.uuid.uuid4", return_value=fixed_uuid), \
             mock.patch("gemini_web2api.gemini.time.time", return_value=1700000123):
            payload = _build_payload("hello", 3, 4, extra_fields={31: 2, 80: 3}, session=sess)
            headers = _build_headers(sess)

        self.assertEqual(payload, _GOLDEN_PAYLOAD)
        self.assertEqual(headers, _GOLDEN_HEADERS)
        for ext_key in (
            "x-goog-ext-525001261-jspb",
            "x-goog-ext-525005358-jspb",
            "x-goog-ext-73010989-jspb",
            "x-goog-ext-73010990-jspb",
        ):
            self.assertNotIn(ext_key, headers)

    def test_route_field12_headers_and_payload(self):
        sess = self._make_session(gen_id="GEN-UUID-1")
        route = self._neon_route(thinking=1)
        captured_reqs = []

        def fake_urlopen(req, context=None, timeout=30):
            captured_reqs.append(req)
            return self._fake_urllib_ok_resp("pong")

        with mock.patch("gemini_web2api.gemini.urllib.request.urlopen", side_effect=fake_urlopen):
            out = generate("hello", 99, 99, extra_fields={31: 2}, session=sess, route=route)

        self.assertEqual(out, "pong")
        self.assertEqual(len(captured_reqs), 1)
        req = captured_reqs[0]
        hdrs = {k.lower(): v for k, v in req.header_items()}

        self.assertEqual(
            hdrs["x-goog-ext-525001261-jspb"],
            '[1,null,null,null,"e6fa609c3fa255c0",null,null,0,[4,5,6,8],null,null,2,null,null,3,1,"GEN-UUID-1"]',
        )
        self.assertEqual(len(json.loads(hdrs["x-goog-ext-525001261-jspb"])), 17)
        self.assertEqual(hdrs["x-goog-ext-73010989-jspb"], "[0]")
        self.assertEqual(hdrs["x-goog-ext-73010990-jspb"], "[0,0,0]")

        ext5358 = json.loads(hdrs["x-goog-ext-525005358-jspb"])
        self.assertEqual(len(ext5358), 2)
        self.assertEqual(ext5358[1], 1)
        req_uuid = ext5358[0]
        self.assertEqual(req_uuid, req_uuid.upper())
        self.assertEqual(uuid.UUID(req_uuid).version, 4)

        inner = _parse_inner(req.data)
        self.assertEqual(inner[59], req_uuid)
        self.assertEqual(inner[79], 3)
        self.assertEqual(inner[80], 1)
        self.assertIsNone(inner[17])
        self.assertIsNone(inner[31])

    def test_route_field13_header_has_18_items(self):
        sess = self._make_session(gen_id="GEN-UUID-13")
        model = CatalogModel(
            name="gemini-code-complex-work",
            model_id="95a4c0abcba24364",
            number=8,
            capacity=2,
            capacity_field=13,
            display="Code & complex work",
            category="Carbon",
            aliases=("95a4c0abcba24364", "carbon", "gemini-carbon"),
        )
        route = Route(model=model, thinking=2)
        headers = _build_headers(sess, route=route, request_id="REQ-UUID-13")

        jspb = json.loads(headers["x-goog-ext-525001261-jspb"])
        self.assertEqual(len(jspb), 18)
        self.assertEqual(jspb[0], 1)
        self.assertEqual(jspb[4], "95a4c0abcba24364")
        self.assertEqual(jspb[7], 0)
        self.assertEqual(jspb[8], [4, 5, 6, 8])
        self.assertIsNone(jspb[11])
        self.assertEqual(jspb[12], 2)
        self.assertEqual(jspb[15], 8)
        self.assertEqual(jspb[16], 2)
        self.assertEqual(jspb[17], "GEN-UUID-13")
        self.assertEqual(headers["x-goog-ext-525005358-jspb"], '["REQ-UUID-13",1]')
        self.assertEqual(headers["x-goog-ext-73010989-jspb"], "[0]")
        self.assertEqual(headers["x-goog-ext-73010990-jspb"], "[0,0,0]")

    def test_generate_retry_uses_fresh_request_uuid_per_attempt(self):
        CONFIG["retry_attempts"] = 2
        CONFIG["retry_delay_sec"] = 0
        sess = self._make_session(gen_id="GEN-UUID-RETRY")
        route = self._neon_route(thinking=2)
        captured_reqs = []

        def fake_urlopen(req, context=None, timeout=30):
            captured_reqs.append(req)
            if len(captured_reqs) == 1:
                raise urllib.error.HTTPError(
                    req.full_url, 500, "Server Error", Message(), io.BytesIO(b"")
                )
            return self._fake_urllib_ok_resp("recovered")

        with mock.patch("gemini_web2api.gemini.urllib.request.urlopen", side_effect=fake_urlopen):
            out = generate("hello", 1, 4, session=sess, route=route)

        self.assertEqual(out, "recovered")
        self.assertEqual(len(captured_reqs), 2)

        uuids = []
        for req in captured_reqs:
            hdrs = {k.lower(): v for k, v in req.header_items()}
            req_uuid = json.loads(hdrs["x-goog-ext-525005358-jspb"])[0]
            inner = _parse_inner(req.data)
            self.assertEqual(inner[59], req_uuid)
            self.assertEqual(inner[79], 3)
            self.assertEqual(inner[80], 2)
            uuids.append(req_uuid)

        self.assertNotEqual(uuids[0], uuids[1])

    def test_generate_stream_httpx_retry_uses_fresh_request_uuid_and_fallback_forwards_route(self):
        CONFIG["retry_attempts"] = 2
        CONFIG["retry_delay_sec"] = 0
        sess = self._make_session(gen_id="GEN-UUID-STREAM")
        route = self._neon_route(thinking=4)

        class FakeHeaders:
            def get_list(self, _name):
                return []

        class FakeStreamResponse:
            def __init__(self, status_code: int, chunks=()):
                self.status_code = status_code
                self._chunks = list(chunks)
                self.headers = FakeHeaders()
                self.url = "https://gemini.google.com/u/4/app"

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                return False

            def raise_for_status(self):
                pass

            def iter_text(self):
                for ch in self._chunks:
                    yield ch

        class FakeHttpxClient:
            def __init__(self):
                self.calls = []

            def stream(self, method, url, content=None, headers=None):
                self.calls.append((method, url, content, headers))
                if len(self.calls) == 1:
                    return FakeStreamResponse(500)
                return FakeStreamResponse(200, chunks=[_make_wrb_ok_line("stream-ok") + "\n"])

        client = FakeHttpxClient()
        with mock.patch("gemini_web2api.gemini.HAS_HTTPX", True), \
             mock.patch("gemini_web2api.gemini._get_httpx_client", return_value=client):
            chunks = list(generate_stream("hello", 1, 4, session=sess, route=route))

        self.assertEqual(chunks, ["stream-ok"])
        self.assertEqual(len(client.calls), 2)

        stream_uuids = []
        for _method, _url, content, hdrs in client.calls:
            req_uuid = json.loads(hdrs["x-goog-ext-525005358-jspb"])[0]
            inner = _parse_inner(content)
            self.assertEqual(inner[59], req_uuid)
            self.assertEqual(inner[79], 3)
            self.assertEqual(inner[80], 4)
            self.assertIsNone(inner[17])
            stream_uuids.append(req_uuid)
        self.assertNotEqual(stream_uuids[0], stream_uuids[1])

        # Fallback (HAS_HTTPX=False): forwards route when set, omits route when None
        with mock.patch("gemini_web2api.gemini.HAS_HTTPX", False), \
             mock.patch("gemini_web2api.gemini.generate", return_value="fb-route") as gen_mock:
            out_route = list(generate_stream("hi", 1, 4, session=sess, route=route))
        self.assertEqual(out_route, ["fb-route"])
        gen_mock.assert_called_once_with(
            "hi", 1, 4, None, None, session=sess, on_set_cookie=None, route=route
        )

        with mock.patch("gemini_web2api.gemini.HAS_HTTPX", False), \
             mock.patch("gemini_web2api.gemini.generate", return_value="fb-none") as gen_mock:
            out_none = list(generate_stream("hi", 1, 4, session=sess))
        self.assertEqual(out_none, ["fb-none"])
        gen_mock.assert_called_once_with(
            "hi", 1, 4, None, None, session=sess, on_set_cookie=None
        )


if __name__ == "__main__":
    unittest.main()
