"""Per-account Gemini Web session bootstrap and in-memory cookie state."""
from __future__ import annotations

from dataclasses import dataclass, field
import re
import ssl
import threading
import time
from typing import TYPE_CHECKING, Callable
import urllib.error
import urllib.parse
import urllib.request
import uuid

from .cookiesrc import AuthError, CookieSource

if TYPE_CHECKING:
    from .accounts import Account

_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
_XSRF_RE = re.compile(r'"SNlM0e":"([^"]+)"')
_BL_RE = re.compile(r'"cfb2h":"([^"]+)"')
_SID_RE = re.compile(r'"FdrFJe":"([^"]+)"')
_GMAIL_RE = re.compile(r"[\w.+-]+@gmail\.com", re.IGNORECASE)


class EmailMismatch(AuthError):
    """Raised when the Gemini app page does not match the sole expected Gmail address."""


@dataclass
class SessionInfo:
    account: Account
    cookie_header: str
    xsrf: str
    bl: str
    sapisid: str | None
    fetched_at: float
    sid: str | None = None
    gen_id: str = field(default_factory=lambda: str(uuid.uuid4()).upper())


def _parse_cookie_header(header: str) -> dict[str, str]:
    pairs: dict[str, str] = {}
    for part in header.split(";"):
        item = part.strip()
        if "=" not in item:
            continue
        name, value = item.split("=", 1)
        name = name.strip()
        value = value.strip()
        if name:
            pairs[name] = value
    return pairs


def _apply_set_cookies(header: str, set_cookies: list[str]) -> tuple[str, dict[str, str]]:
    pairs = _parse_cookie_header(header)
    for raw in set_cookies:
        token = raw.split(";", 1)[0].strip()
        if "=" not in token:
            continue
        name, value = token.split("=", 1)
        name = name.strip()
        value = value.strip()
        if name:
            pairs[name] = value
    merged = "; ".join(f"{k}={v}" for k, v in pairs.items())
    return merged, pairs


def _default_http_get(
    url: str, headers: dict[str, str]
) -> tuple[int, str, str, list[str]]:
    ctx = ssl.create_default_context()
    req = urllib.request.Request(url, headers=headers, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=30, context=ctx) as resp:
            body = resp.read().decode("utf-8", errors="replace")
            set_cookies = resp.headers.get_all("Set-Cookie") or []
            return resp.status, resp.geturl(), body, set_cookies
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        set_cookies = (exc.headers.get_all("Set-Cookie") or []) if exc.headers else []
        return exc.code, exc.geturl(), body, set_cookies
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise AuthError(f"bootstrap request failed: {type(exc).__name__}") from exc


class AccountSession:
    """Bootstraps and caches per-account Gemini Web session tokens."""

    def __init__(
        self,
        account: Account,
        cookie_source: CookieSource,
        *,
        http_get: Callable[[str, dict[str, str]], tuple[int, str, str, list[str]]] | None = None,
        clock: Callable[[], float] = time.monotonic,
        max_age_sec: float = 300.0,
    ) -> None:
        self._account = account
        self._cookie_source = cookie_source
        self._http_get = http_get or _default_http_get
        self._clock = clock
        self._max_age_sec = max_age_sec
        self._lock = threading.Lock()
        self._cached: SessionInfo | None = None
        self._gen_id = str(uuid.uuid4()).upper()

    def _app_url(self) -> str:
        u = self._account.u_index
        if u > 0:
            return f"https://gemini.google.com/u/{u}/app?hl=en"
        return "https://gemini.google.com/app?hl=en"

    def _fetch_once(self, force_cookies: bool) -> SessionInfo:
        try:
            cookie_header = self._cookie_source.get_cookie_header(force=force_cookies)
            u = self._account.u_index
            status, final_url, html, set_cookies = self._http_get(
                self._app_url(),
                {"User-Agent": _USER_AGENT, "Cookie": cookie_header},
            )
            if (
                urllib.parse.urlparse(final_url).hostname == "accounts.google.com"
                or status in (401, 403)
            ):
                raise AuthError(f"auth failed for /u/{u}: status={status}")
            if status >= 400:
                raise AuthError(f"bootstrap HTTP {status}")

            xsrf_m = _XSRF_RE.search(html)
            bl_m = _BL_RE.search(html)
            if xsrf_m is None or bl_m is None:
                raise AuthError("missing SNlM0e or cfb2h")

            emails = {e.lower() for e in _GMAIL_RE.findall(html)}
            expected = self._account.email.strip().lower()
            if emails != {expected}:
                raise EmailMismatch(
                    f"expected {expected}, found {len(emails)} gmail address(es)"
                )

            merged, pairs = _apply_set_cookies(cookie_header, set_cookies)
            sapisid = pairs.get("SAPISID") or None
            sid_m = _SID_RE.search(html)
            sid = sid_m.group(1) if sid_m else None
            info = SessionInfo(
                account=self._account,
                cookie_header=merged,
                xsrf=xsrf_m.group(1),
                bl=bl_m.group(1),
                sapisid=sapisid,
                fetched_at=self._clock(),
                sid=sid,
                gen_id=self._gen_id,
            )
            self._cached = info
            return info
        except AuthError:
            self._cached = None
            raise

    def info(self, force: bool = False) -> SessionInfo:
        with self._lock:
            if (
                not force
                and self._cached is not None
                and (self._clock() - self._cached.fetched_at) < self._max_age_sec
            ):
                return self._cached

            try:
                return self._fetch_once(force_cookies=force)
            except EmailMismatch:
                raise
            except AuthError:
                if force:
                    raise
                return self._fetch_once(force_cookies=True)

    def merge_set_cookies(self, set_cookie_headers: list[str]) -> None:
        with self._lock:
            if self._cached is None:
                return
            merged, pairs = _apply_set_cookies(
                self._cached.cookie_header, set_cookie_headers
            )
            self._cached.cookie_header = merged
            self._cached.sapisid = pairs.get("SAPISID") or None
