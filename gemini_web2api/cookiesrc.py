"""Read-only cookie sources for Brave CDP and cookie files."""
from __future__ import annotations

import json
import logging
import os
import threading
import time
import urllib.request
from typing import Any, Callable, Protocol

logger = logging.getLogger(__name__)

ALLOWED_COOKIE_DOMAINS: frozenset[str] = frozenset({
    ".google.com",
    "google.com",
    "gemini.google.com",
    ".gemini.google.com",
})
REQUIRED_COOKIE_NAMES: tuple[str, ...] = ("__Secure-1PSID", "__Secure-1PSIDTS")


class AuthError(Exception):
    """Raised when cookies are missing/unusable or auth fails."""


class CookieSource(Protocol):
    def get_cookie_header(self, force: bool = False) -> str: ...


def _default_fetch_version(url: str) -> dict[str, Any]:
    with urllib.request.urlopen(url, timeout=5) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _default_ws_call(
    ws_url: str, payload: dict[str, Any], *, timeout: float = 10.0
) -> dict[str, Any]:
    from websockets.sync.client import connect

    with connect(
        ws_url,
        max_size=None,
        open_timeout=timeout,
        close_timeout=timeout,
    ) as ws:
        ws.send(json.dumps(payload))
        target_id = payload["id"]
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("CDP websocket recv timed out")
            msg = json.loads(ws.recv(timeout=remaining))
            if isinstance(msg, dict) and msg.get("id") == target_id:
                return msg


class CdpCookieSource:
    """Reads Google cookies read-only from Brave via CDP Storage.getCookies."""

    def __init__(
        self,
        cdp_url: str,
        *,
        refresh_sec: float = 300.0,
        clock: Callable[[], float] = time.monotonic,
        fetch_version: Callable[[str], dict[str, Any]] | None = None,
        ws_call: Callable[[str, dict[str, Any]], dict[str, Any]] | None = None,
        ws_timeout_sec: float = 10.0,
    ) -> None:
        if isinstance(ws_timeout_sec, bool) or ws_timeout_sec <= 0:
            raise ValueError(f"ws_timeout_sec must be > 0, got {ws_timeout_sec!r}")
        self._cdp_url = cdp_url.rstrip("/")
        self._refresh_sec = refresh_sec
        self._clock = clock
        self._fetch_version = fetch_version or _default_fetch_version
        self._ws_timeout_sec = float(ws_timeout_sec)
        if ws_call is not None:
            self._ws_call = ws_call
        else:
            timeout = self._ws_timeout_sec
            self._ws_call = lambda ws_url, payload: _default_ws_call(
                ws_url, payload, timeout=timeout
            )
        self._lock = threading.Lock()
        self._last_header: str | None = None
        self._fetched_at: float = 0.0
        self._last_warn_at: float | None = None

    def get_cookie_header(self, force: bool = False) -> str:
        with self._lock:
            now = self._clock()
            if (
                not force
                and self._last_header is not None
                and (now - self._fetched_at) < self._refresh_sec
            ):
                return self._last_header

            try:
                version = self._fetch_version(f"{self._cdp_url}/json/version")
                ws_url = version["webSocketDebuggerUrl"]
                if not isinstance(ws_url, str) or not ws_url:
                    raise ValueError("missing webSocketDebuggerUrl")
                resp = self._ws_call(ws_url, {"id": 1, "method": "Storage.getCookies"})
                cookies = resp["result"]["cookies"]
                if not isinstance(cookies, list):
                    raise ValueError("malformed cookies payload")
            except Exception as exc:
                if self._last_header is not None:
                    warn_now = self._clock()
                    if (
                        self._last_warn_at is None
                        or (warn_now - self._last_warn_at) >= self._refresh_sec
                    ):
                        logger.warning(
                            "CDP cookie read failed (%s); serving cached cookie header",
                            type(exc).__name__,
                        )
                        self._last_warn_at = warn_now
                    return self._last_header
                raise AuthError("cdp unreachable") from exc

            jar: dict[str, str] = {}
            for cookie in cookies:
                if not isinstance(cookie, dict):
                    continue
                domain = cookie.get("domain")
                name = cookie.get("name")
                if domain in ALLOWED_COOKIE_DOMAINS and isinstance(name, str) and name:
                    value = cookie.get("value")
                    jar[name] = "" if value is None else str(value)

            missing = [name for name in REQUIRED_COOKIE_NAMES if not jar.get(name)]
            if missing:
                raise AuthError(f"cookies missing: {', '.join(missing)}")

            header = "; ".join(f"{k}={v}" for k, v in jar.items())
            self._last_header = header
            self._fetched_at = self._clock()
            return header


class FileCookieSource:
    """Reads cookies from a plain or JSON cookie file with mtime caching."""

    def __init__(self, cookie_file: str) -> None:
        self._cookie_file = cookie_file
        self._lock = threading.Lock()
        self._cached_header: str | None = None
        self._cached_mtime: float | None = None

    def get_cookie_header(self, force: bool = False) -> str:
        with self._lock:
            if not self._cookie_file or not os.path.exists(self._cookie_file):
                raise AuthError("cookie file missing or empty")

            try:
                mtime = os.path.getmtime(self._cookie_file)
                if (
                    not force
                    and self._cached_header is not None
                    and mtime == self._cached_mtime
                ):
                    return self._cached_header

                with open(self._cookie_file, "r", encoding="utf-8") as f:
                    content = f.read().strip()

                if content.startswith("{"):
                    data = json.loads(content)
                    cookie_str = (
                        str(data.get("cookie") or "").strip()
                        if isinstance(data, dict)
                        else ""
                    )
                else:
                    cookie_str = content
            except (OSError, json.JSONDecodeError) as exc:
                raise AuthError("cookie file missing or empty") from exc

            if not cookie_str:
                raise AuthError("cookie file missing or empty")

            self._cached_header = cookie_str
            self._cached_mtime = mtime
            return cookie_str
