import logging
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
import unittest

from gemini_web2api.cookiesrc import AuthError as CookiesrcAuthError
from gemini_web2api.session import AccountSession, AuthError, EmailMismatch, SessionInfo

FAKE_PSID = "SECRET_PSID_VALUE_999"
FAKE_SAPISID = "SECRET_SAPISID_VALUE_888"
FAKE_NEW_SIDCC = "SECRET_NEW_SIDCC_777"


class FakeClock:
    def __init__(self, now: float = 100.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


class FakeCookieSource:
    def __init__(self, header: str) -> None:
        self.header = header
        self.calls: list[bool] = []

    def get_cookie_header(self, force: bool = False) -> str:
        self.calls.append(force)
        return self.header


def _valid_html(email: str, xsrf: str = "XSRF_TOK_1", bl: str = "boq_gemini-web-uiserver_20261125.05_p0") -> str:
    return (
        f'<html><script>window.WIZ_global_data = {{"SNlM0e":"{xsrf}",'
        f'"cfb2h":"{bl}","oPEP7c":"{email}"}};</script></html>'
    )


class AccountSessionTests(unittest.TestCase):
    def test_auth_error_reexported_and_no_accounts_runtime_import(self):
        self.assertIs(AuthError, CookiesrcAuthError)
        repo_root = Path(__file__).resolve().parent.parent
        proc = subprocess.run(
            [
                sys.executable,
                "-c",
                "import sys, gemini_web2api.session; assert 'gemini_web2api.accounts' not in sys.modules",
            ],
            cwd=repo_root,
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_bootstrap_extracts_xsrf_bl_sapisid_and_uses_u_index_url(self):
        clock = FakeClock(100.0)
        urls_seen: list[str] = []
        headers_seen: list[dict[str, str]] = []
        cookie_src = FakeCookieSource(f"__Secure-1PSID={FAKE_PSID}; SAPISID={FAKE_SAPISID}")

        def fake_http_get(url: str, headers: dict[str, str]):
            urls_seen.append(url)
            headers_seen.append(headers)
            return (
                200,
                url,
                _valid_html("alice@gmail.com", xsrf="AT_4", bl="BL_4"),
                ["COMPASS=abc; Path=/; HttpOnly"],
            )

        acc4 = SimpleNamespace(email="alice@gmail.com", u_index=4)
        session4 = AccountSession(
            acc4, cookie_src, http_get=fake_http_get, clock=clock, max_age_sec=300.0
        )
        info = session4.info()
        self.assertIsInstance(info, SessionInfo)
        self.assertEqual(urls_seen, ["https://gemini.google.com/u/4/app?hl=en"])
        self.assertEqual(headers_seen[0]["Cookie"], f"__Secure-1PSID={FAKE_PSID}; SAPISID={FAKE_SAPISID}")
        self.assertEqual(info.xsrf, "AT_4")
        self.assertEqual(info.bl, "BL_4")
        self.assertEqual(info.sapisid, FAKE_SAPISID)
        self.assertIn("COMPASS=abc", info.cookie_header)
        self.assertEqual(info.fetched_at, 100.0)

        # Cached within max_age_sec
        clock.now = 250.0
        info2 = session4.info()
        self.assertIs(info2, info)
        self.assertEqual(len(urls_seen), 1)

        # Expires after max_age_sec
        clock.now = 401.0
        session4.info()
        self.assertEqual(len(urls_seen), 2)

        # u_index == 0 omits /u/<N>
        acc0 = SimpleNamespace(email="alice@gmail.com", u_index=0)
        session0 = AccountSession(acc0, cookie_src, http_get=fake_http_get, clock=clock)
        session0.info()
        self.assertEqual(urls_seen[-1], "https://gemini.google.com/app?hl=en")

    def test_wrong_email_raises_email_mismatch_without_leaking_other_email(self):
        cookie_src = FakeCookieSource(f"__Secure-1PSID={FAKE_PSID}")
        http_calls = 0

        def fake_http_get(url: str, _headers: dict[str, str]):
            nonlocal http_calls
            http_calls += 1
            return 200, url, _valid_html("other@gmail.com"), []

        acc = SimpleNamespace(email="expected@gmail.com", u_index=2)
        session = AccountSession(acc, cookie_src, http_get=fake_http_get)

        with self.assertRaises(EmailMismatch) as ctx:
            session.info()

        self.assertIsInstance(ctx.exception, AuthError)
        msg = str(ctx.exception)
        self.assertIn("expected@gmail.com", msg)
        self.assertIn("1", msg)
        self.assertNotIn("other@gmail.com", msg)
        self.assertEqual(http_calls, 1)
        self.assertEqual(cookie_src.calls, [False])

    def test_two_gmail_addresses_raises_email_mismatch(self):
        cookie_src = FakeCookieSource(f"__Secure-1PSID={FAKE_PSID}")

        def fake_http_get(url: str, _headers: dict[str, str]):
            html = _valid_html("expected@gmail.com") + "<!-- leak@gmail.com -->"
            return 200, url, html, []

        acc = SimpleNamespace(email="expected@gmail.com", u_index=2)
        session = AccountSession(acc, cookie_src, http_get=fake_http_get)

        with self.assertRaises(EmailMismatch) as ctx:
            session.info()

        msg = str(ctx.exception)
        self.assertIn("expected@gmail.com", msg)
        self.assertIn("2", msg)
        self.assertNotIn("leak@gmail.com", msg)

    def test_redirect_to_accounts_google_retries_once_forced_then_raises_auth_error(self):
        cookie_src = FakeCookieSource(f"__Secure-1PSID={FAKE_PSID}")
        http_calls = 0

        def fake_http_get(_url: str, _headers: dict[str, str]):
            nonlocal http_calls
            http_calls += 1
            return 200, "https://accounts.google.com/v3/signin", "", []

        acc = SimpleNamespace(email="expected@gmail.com", u_index=4)
        session = AccountSession(acc, cookie_src, http_get=fake_http_get)

        with self.assertRaises(AuthError):
            session.info()

        self.assertEqual(cookie_src.calls, [False, True])
        self.assertEqual(http_calls, 2)

        # Calling info(force=True) directly only attempts once (no internal second retry)
        cookie_src.calls.clear()
        http_calls = 0
        with self.assertRaises(AuthError):
            session.info(force=True)
        self.assertEqual(cookie_src.calls, [True])
        self.assertEqual(http_calls, 1)

    def test_401_then_success_on_forced_retry_recovers(self):
        cookie_src = FakeCookieSource(f"__Secure-1PSID={FAKE_PSID}; SAPISID={FAKE_SAPISID}")
        attempt = 0

        def fake_http_get(url: str, _headers: dict[str, str]):
            nonlocal attempt
            attempt += 1
            if attempt == 1:
                return 401, url, "unauthorized", []
            return 200, url, _valid_html("alice@gmail.com", xsrf="FRESH_AT", bl="FRESH_BL"), []

        acc = SimpleNamespace(email="alice@gmail.com", u_index=4)
        session = AccountSession(acc, cookie_src, http_get=fake_http_get)

        info = session.info()
        self.assertEqual(cookie_src.calls, [False, True])
        self.assertEqual(attempt, 2)
        self.assertEqual(info.xsrf, "FRESH_AT")
        self.assertEqual(info.bl, "FRESH_BL")
        # Subsequent call returns cached info without hitting http_get again
        self.assertIs(session.info(), info)
        self.assertEqual(attempt, 2)

    def test_missing_xsrf_or_bl_retries_once_then_raises_auth_error(self):
        cookie_src = FakeCookieSource(f"__Secure-1PSID={FAKE_PSID}")
        http_calls = 0

        def fake_http_get(url: str, _headers: dict[str, str]):
            nonlocal http_calls
            http_calls += 1
            return 200, url, "<html>alice@gmail.com no tokens</html>", []

        acc = SimpleNamespace(email="alice@gmail.com", u_index=4)
        session = AccountSession(acc, cookie_src, http_get=fake_http_get)

        with self.assertRaises(AuthError):
            session.info()

        self.assertEqual(cookie_src.calls, [False, True])
        self.assertEqual(http_calls, 2)

    def test_merge_set_cookies_in_memory_only_and_dropped_on_force_refresh(self):
        original_header = f"__Secure-1PSID={FAKE_PSID}; SIDCC=OLD_VAL; SAPISID={FAKE_SAPISID}"
        cookie_src = FakeCookieSource(original_header)

        def fake_http_get(url: str, _headers: dict[str, str]):
            email = "a@gmail.com" if "/u/4/" in url else "b@gmail.com"
            return 200, url, _valid_html(email), []

        session_a = AccountSession(
            SimpleNamespace(email="a@gmail.com", u_index=4),
            cookie_src,
            http_get=fake_http_get,
        )
        session_b = AccountSession(
            SimpleNamespace(email="b@gmail.com", u_index=2),
            cookie_src,
            http_get=fake_http_get,
        )

        session_a.info()
        session_b.info()

        session_a.merge_set_cookies([f"SIDCC={FAKE_NEW_SIDCC}; Path=/; HttpOnly"])

        self.assertIn(f"SIDCC={FAKE_NEW_SIDCC}", session_a.info().cookie_header)
        self.assertEqual(cookie_src.get_cookie_header(), original_header)
        self.assertNotIn(FAKE_NEW_SIDCC, session_b.info().cookie_header)
        self.assertIn("SIDCC=OLD_VAL", session_b.info().cookie_header)

        refreshed = session_a.info(force=True)
        self.assertNotIn(FAKE_NEW_SIDCC, refreshed.cookie_header)
        self.assertIn("SIDCC=OLD_VAL", refreshed.cookie_header)

    def test_no_cookie_values_in_logs_or_errors(self):
        cookie_src = FakeCookieSource(
            f"__Secure-1PSID={FAKE_PSID}; SAPISID={FAKE_SAPISID}"
        )

        def fake_http_get(_url: str, _headers: dict[str, str]):
            return 403, "https://gemini.google.com/u/4/app", f"bad {FAKE_PSID}", []

        session = AccountSession(
            SimpleNamespace(email="alice@gmail.com", u_index=4),
            cookie_src,
            http_get=fake_http_get,
        )

        with self.assertLogs("gemini_web2api", level="DEBUG") as cm:
            logging.getLogger("gemini_web2api").debug("starting test")
            with self.assertRaises(AuthError) as ctx:
                session.info()

        combined = "\n".join(cm.output) + "\n" + str(ctx.exception)
        self.assertNotIn(FAKE_PSID, combined)
        self.assertNotIn(FAKE_SAPISID, combined)

    def test_bootstrap_failure_drops_cached_session(self):
        # Subcase 1: EmailMismatch clears cached session so later info() re-fetches
        clock = FakeClock(100.0)
        cookie_src = FakeCookieSource(f"__Secure-1PSID={FAKE_PSID}; SAPISID={FAKE_SAPISID}")
        mode = "ok"
        http_calls = 0

        def fake_http_get(url: str, _headers: dict[str, str]):
            nonlocal http_calls
            http_calls += 1
            if mode == "ok":
                return 200, url, _valid_html("alice@gmail.com", xsrf="OLD_AT", bl="OLD_BL"), []
            if mode == "mismatch":
                return 200, url, _valid_html("other@gmail.com", xsrf="BAD_AT", bl="BAD_BL"), []
            if mode == "auth_fail":
                return 401, url, "unauthorized", []
            return 200, url, _valid_html("alice@gmail.com", xsrf="NEW_AT", bl="NEW_BL"), []

        acc = SimpleNamespace(email="alice@gmail.com", u_index=4)
        session = AccountSession(
            acc, cookie_src, http_get=fake_http_get, clock=clock, max_age_sec=300.0
        )

        info1 = session.info()
        self.assertEqual(info1.xsrf, "OLD_AT")
        self.assertEqual(http_calls, 1)

        # Still within max_age_sec, forced refresh hits EmailMismatch -> cache must be dropped.
        clock.now = 150.0
        mode = "mismatch"
        with self.assertRaises(EmailMismatch):
            session.info(force=True)
        self.assertEqual(http_calls, 2)

        # Later non-forced info() within max_age_sec must NOT return stale info1.
        clock.now = 160.0
        with self.assertRaises(EmailMismatch):
            session.info()
        self.assertEqual(http_calls, 3)

        # Recover with fresh tokens, then trigger AuthError on forced refresh.
        mode = "recovered"
        info2 = session.info()
        self.assertEqual(info2.xsrf, "NEW_AT")
        self.assertEqual(http_calls, 4)

        clock.now = 200.0
        mode = "auth_fail"
        with self.assertRaises(AuthError):
            session.info(force=True)
        self.assertEqual(http_calls, 5)

        # Subsequent info() within max_age_sec must NOT return stale info2; it must re-fetch.
        clock.now = 210.0
        mode = "ok"
        info3 = session.info()
        self.assertEqual(info3.xsrf, "OLD_AT")
        self.assertIsNot(info3, info2)
        self.assertEqual(http_calls, 6)


if __name__ == "__main__":
    unittest.main()
