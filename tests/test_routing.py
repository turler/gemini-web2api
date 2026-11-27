"""Tests for session routing fields and Gemini StreamGenerate routing."""
from __future__ import annotations

import re
from types import SimpleNamespace
import unittest
from unittest import mock
import uuid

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


if __name__ == "__main__":
    unittest.main()
