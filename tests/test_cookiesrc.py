import json
import logging
import os
import sys
import tempfile
import unittest

from gemini_web2api.cookiesrc import AuthError, CdpCookieSource, FileCookieSource

FAKE_PSID = "SECRET_1PSID_VALUE_DO_NOT_LOG"
FAKE_PSIDTS = "SECRET_1PSIDTS_VALUE_DO_NOT_LOG"
FAKE_SAPISID = "SECRET_SAPISID_VALUE_DO_NOT_LOG"
FAKE_OTHER = "SECRET_OTHER_VALUE_DO_NOT_LOG"


class FakeClock:
    def __init__(self, now: float = 100.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


class CdpCookieSourceTests(unittest.TestCase):
    def _make_cookies(self):
        return [
            {"name": "__Secure-1PSID", "value": FAKE_PSID, "domain": ".google.com"},
            {"name": "__Secure-1PSIDTS", "value": FAKE_PSIDTS, "domain": "google.com"},
            {"name": "SAPISID", "value": FAKE_SAPISID, "domain": "gemini.google.com"},
            {"name": "GEM_PREF", "value": "dark", "domain": ".gemini.google.com"},
            {"name": "YT_ID", "value": FAKE_OTHER, "domain": "youtube.com"},
            {"name": "ACCOUNTS_ID", "value": FAKE_OTHER, "domain": "accounts.google.com"},
            {"name": "EVIL_ID", "value": FAKE_OTHER, "domain": "evil.google.com.example.com"},
            {"name": "", "value": "ignored", "domain": ".google.com"},
        ]

    def test_cdp_only_calls_storage_get_cookies_and_filters_domains(self):
        version_urls = []
        sent_payloads = []

        def fake_fetch_version(url: str) -> dict:
            version_urls.append(url)
            return {"webSocketDebuggerUrl": "ws://127.0.0.1:19222/devtools/browser/abc"}

        def fake_ws_call(ws_url: str, payload: dict) -> dict:
            sent_payloads.append((ws_url, payload))
            return {"id": payload["id"], "result": {"cookies": self._make_cookies()}}

        src = CdpCookieSource(
            "http://127.0.0.1:19222/",
            fetch_version=fake_fetch_version,
            ws_call=fake_ws_call,
        )
        header = src.get_cookie_header()

        self.assertEqual(version_urls, ["http://127.0.0.1:19222/json/version"])
        self.assertEqual(len(sent_payloads), 1)
        self.assertEqual(
            sent_payloads[0][0],
            "ws://127.0.0.1:19222/devtools/browser/abc",
        )
        sent_methods = [p[1].get("method") for p in sent_payloads]
        self.assertEqual(sent_methods, ["Storage.getCookies"])
        self.assertEqual(sent_payloads[0][1], {"id": 1, "method": "Storage.getCookies"})

        self.assertIn(f"__Secure-1PSID={FAKE_PSID}", header)
        self.assertIn(f"__Secure-1PSIDTS={FAKE_PSIDTS}", header)
        self.assertIn(f"SAPISID={FAKE_SAPISID}", header)
        self.assertIn("GEM_PREF=dark", header)
        self.assertNotIn("YT_ID", header)
        self.assertNotIn("ACCOUNTS_ID", header)
        self.assertNotIn("EVIL_ID", header)
        self.assertNotIn(FAKE_OTHER, header)

    def test_cdp_caches_for_refresh_sec_and_force_bypasses_cache(self):
        clock = FakeClock(100.0)
        ws_calls = 0

        def fake_fetch_version(_url: str) -> dict:
            return {"webSocketDebuggerUrl": "ws://127.0.0.1:19222/devtools/browser/abc"}

        def fake_ws_call(_ws_url: str, payload: dict) -> dict:
            nonlocal ws_calls
            ws_calls += 1
            return {
                "id": payload["id"],
                "result": {
                    "cookies": [
                        {"name": "__Secure-1PSID", "value": FAKE_PSID, "domain": ".google.com"},
                        {"name": "__Secure-1PSIDTS", "value": f"{FAKE_PSIDTS}_{ws_calls}", "domain": ".google.com"},
                    ]
                },
            }

        src = CdpCookieSource(
            "http://127.0.0.1:19222",
            refresh_sec=300.0,
            clock=clock,
            fetch_version=fake_fetch_version,
            ws_call=fake_ws_call,
        )

        h1 = src.get_cookie_header()
        self.assertEqual(ws_calls, 1)
        self.assertIn(f"{FAKE_PSIDTS}_1", h1)

        clock.now = 200.0
        h2 = src.get_cookie_header()
        self.assertEqual(ws_calls, 1)
        self.assertEqual(h2, h1)

        h3 = src.get_cookie_header(force=True)
        self.assertEqual(ws_calls, 2)
        self.assertIn(f"{FAKE_PSIDTS}_2", h3)

        clock.now = 501.0
        h4 = src.get_cookie_header()
        self.assertEqual(ws_calls, 3)
        self.assertIn(f"{FAKE_PSIDTS}_3", h4)

    def test_cdp_missing_required_cookie_raises_auth_error(self):
        def fake_fetch_version(_url: str) -> dict:
            return {"webSocketDebuggerUrl": "ws://127.0.0.1:19222/devtools/browser/abc"}

        def fake_ws_call(_ws_url: str, payload: dict) -> dict:
            return {
                "id": payload["id"],
                "result": {
                    "cookies": [
                        {"name": "__Secure-1PSID", "value": FAKE_PSID, "domain": ".google.com"},
                    ]
                },
            }

        src = CdpCookieSource(
            "http://127.0.0.1:19222",
            fetch_version=fake_fetch_version,
            ws_call=fake_ws_call,
        )
        with self.assertRaises(AuthError) as ctx:
            src.get_cookie_header()
        self.assertIn("cookies missing", str(ctx.exception))
        self.assertIn("__Secure-1PSIDTS", str(ctx.exception))
        self.assertNotIn(FAKE_PSID, str(ctx.exception))

    def test_cdp_does_not_fallback_to_stale_when_cdp_answers_without_required_cookies(self):
        clock = FakeClock(100.0)
        cookies_list = [
            {"name": "__Secure-1PSID", "value": FAKE_PSID, "domain": ".google.com"},
            {"name": "__Secure-1PSIDTS", "value": FAKE_PSIDTS, "domain": ".google.com"},
        ]

        src = CdpCookieSource(
            "http://127.0.0.1:19222",
            refresh_sec=300.0,
            clock=clock,
            fetch_version=lambda _u: {"webSocketDebuggerUrl": "ws://x"},
            ws_call=lambda _w, p: {"id": p["id"], "result": {"cookies": cookies_list}},
        )
        first = src.get_cookie_header()
        self.assertIn(FAKE_PSIDTS, first)

        cookies_list = [{"name": "__Secure-1PSID", "value": FAKE_PSID, "domain": ".google.com"}]
        clock.now = 450.0
        with self.assertRaises(AuthError) as ctx:
            src.get_cookie_header()
        self.assertIn("cookies missing", str(ctx.exception))

    def test_cdp_unreachable_keeps_last_good_header_and_rate_limits_warning(self):
        clock = FakeClock(100.0)
        fail = False

        def fake_fetch_version(_url: str) -> dict:
            return {"webSocketDebuggerUrl": "ws://127.0.0.1:19222/devtools/browser/abc"}

        def fake_ws_call(_ws_url: str, payload: dict) -> dict:
            if fail:
                raise ConnectionRefusedError("tunnel down")
            return {"id": payload["id"], "result": {"cookies": self._make_cookies()}}

        src = CdpCookieSource(
            "http://127.0.0.1:19222",
            refresh_sec=300.0,
            clock=clock,
            fetch_version=fake_fetch_version,
            ws_call=fake_ws_call,
        )
        good = src.get_cookie_header()
        fail = True
        clock.now = 405.0

        with self.assertLogs("gemini_web2api.cookiesrc", level="WARNING") as cm:
            h1 = src.get_cookie_header()
            clock.now = 500.0
            h2 = src.get_cookie_header(force=True)
            clock.now = 710.0
            h3 = src.get_cookie_header()

        self.assertEqual(h1, good)
        self.assertEqual(h2, good)
        self.assertEqual(h3, good)
        self.assertEqual(len(cm.output), 2)
        joined_logs = "\n".join(cm.output)
        for secret in (FAKE_PSID, FAKE_PSIDTS, FAKE_SAPISID, FAKE_OTHER):
            self.assertNotIn(secret, joined_logs)

    def test_cdp_unreachable_with_no_last_good_raises_auth_error(self):
        def fake_fetch_version(_url: str) -> dict:
            raise ConnectionRefusedError("no brave")

        src = CdpCookieSource(
            "http://127.0.0.1:19222",
            fetch_version=fake_fetch_version,
            ws_call=lambda _w, _p: {},
        )
        with self.assertRaises(AuthError) as ctx:
            src.get_cookie_header()
        self.assertIn("cdp unreachable", str(ctx.exception))

    def test_module_imports_without_websockets_installed(self):
        self.assertNotIn("websockets", sys.modules)


class FileCookieSourceTests(unittest.TestCase):
    def test_file_cookie_source_plain_json_mtime_and_force(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            plain_path = os.path.join(tmpdir, "cookies.txt")
            with open(plain_path, "w", encoding="utf-8") as f:
                f.write(f"__Secure-1PSID={FAKE_PSID}; SAPISID={FAKE_SAPISID}\n")
            os.utime(plain_path, (1000, 1000))

            src = FileCookieSource(plain_path)
            self.assertEqual(
                src.get_cookie_header(),
                f"__Secure-1PSID={FAKE_PSID}; SAPISID={FAKE_SAPISID}",
            )

            # Overwrite with same mtime -> cached value returned
            with open(plain_path, "w", encoding="utf-8") as f:
                f.write(f"__Secure-1PSID={FAKE_PSID}_NEW")
            os.utime(plain_path, (1000, 1000))
            self.assertEqual(
                src.get_cookie_header(),
                f"__Secure-1PSID={FAKE_PSID}; SAPISID={FAKE_SAPISID}",
            )

            # force=True bypasses mtime cache
            self.assertEqual(
                src.get_cookie_header(force=True),
                f"__Secure-1PSID={FAKE_PSID}_NEW",
            )

            # JSON format + newer mtime auto-reloads
            json_path = os.path.join(tmpdir, "cookies.json")
            with open(json_path, "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "cookie": f"__Secure-1PSID={FAKE_PSID}; __Secure-1PSIDTS={FAKE_PSIDTS}",
                        "sapisid": FAKE_SAPISID,
                    },
                    f,
                )
            json_src = FileCookieSource(json_path)
            self.assertEqual(
                json_src.get_cookie_header(),
                f"__Secure-1PSID={FAKE_PSID}; __Secure-1PSIDTS={FAKE_PSIDTS}",
            )

            # Empty file raises AuthError
            empty_path = os.path.join(tmpdir, "empty.txt")
            with open(empty_path, "w", encoding="utf-8") as f:
                f.write("   \n")
            with self.assertRaises(AuthError):
                FileCookieSource(empty_path).get_cookie_header()

            # Missing file raises AuthError
            missing_path = os.path.join(tmpdir, "does_not_exist.txt")
            with self.assertRaises(AuthError):
                FileCookieSource(missing_path).get_cookie_header()


if __name__ == "__main__":
    unittest.main()
