# Phase 1b — Stream S2: Cookie Sources & Per-Account Session Bootstrap

**Delivers:** `AuthError`, `CookieSource`, `CdpCookieSource`, `FileCookieSource` in `gemini_web2api/cookiesrc.py`, and `EmailMismatch`, `SessionInfo`, `AccountSession` in `gemini_web2api/session.py`, verified by `tests/test_cookiesrc.py` and `tests/test_session.py`.

**ACs Covered:** AC-4, AC-5

## Global Constraints

- **Stdlib only at import time:** `websockets.sync.client` is imported lazily ONLY inside the default websocket call helper so importing `cookiesrc.py` and running all tests succeed with NO third-party packages installed.
- **Gate command:** `python3 -m unittest discover -s tests` (system `python3` 3.10, no third-party packages).
- **No network in tests:** CDP and Gemini app page HTTP fetches are injected fakes (`fetch_version`, `ws_call`, `http_get`). Never run `research/probe_cdp_cookies.py`.
- **Cookie safety:**
  - Read-only on Brave: the ONLY CDP method ever sent is `Storage.getCookies` (no target, no tab, no `Storage.setCookies`, no `Network.*`, no `Target.*`).
  - Never rotate cookies, never write cookies to disk.
  - Never log any cookie value (verified by log-capture test grepping for fake secret values).
  - Never log other `@gmail.com` addresses on `EmailMismatch` (message names only the expected email and the count found).
- **Ownership (S2 only):** Edit ONLY `gemini_web2api/cookiesrc.py`, `gemini_web2api/session.py`, `tests/test_cookiesrc.py`, `tests/test_session.py`. Never import from `server.py`, `gemini.py`, or `config.py`.
- **Lead decision D2:** `session.py` must NOT import `accounts.py` at runtime — import `Account` ONLY inside `if TYPE_CHECKING: from .accounts import Account`. S2 tests use a local fake account (`types.SimpleNamespace(email=..., u_index=...)` or local frozen dataclass). Commit no stub of `accounts.py`.

---

## Task 1b.1: `AuthError`, `CookieSource`, `CdpCookieSource`, `FileCookieSource`

- **Phase:** 1b (S2)
- **Depends on:** none
- **Difficulty:** Medium
- **Files:**
  - Create: `gemini_web2api/cookiesrc.py`
  - Create: `tests/test_cookiesrc.py`

### Interfaces (fixed by spec)

```python
ALLOWED_COOKIE_DOMAINS: frozenset[str] = frozenset({
    ".google.com", "google.com", "gemini.google.com", ".gemini.google.com",
})
REQUIRED_COOKIE_NAMES: tuple[str, ...] = ("__Secure-1PSID", "__Secure-1PSIDTS")

class AuthError(Exception):
    """Raised when cookies are missing/unusable or auth fails."""

class CookieSource(Protocol):
    def get_cookie_header(self, force: bool = False) -> str: ...

class CdpCookieSource:
    def __init__(
        self,
        cdp_url: str,
        *,
        refresh_sec: float = 300.0,
        clock=time.monotonic,
        fetch_version=None,   # callable(url: str) -> dict  (returns {"webSocketDebuggerUrl": ...})
        ws_call=None,         # callable(ws_url: str, payload: dict) -> dict
    ) -> None: ...
    def get_cookie_header(self, force: bool = False) -> str: ...

class FileCookieSource:
    def __init__(self, cookie_file: str) -> None: ...
    def get_cookie_header(self, force: bool = False) -> str: ...
```

### Behavioral Contract

- **`CdpCookieSource`**:
  - Protected by `threading.Lock`.
  - Cache check: if `not force` and `self._last_header is not None` and `(self._clock() - self._fetched_at) < self._refresh_sec`: return `self._last_header`.
  - Default `fetch_version(url)`: `urllib.request.urlopen(url, timeout=5)` -> `json.loads(resp.read().decode("utf-8"))`. Called with `f"{self._cdp_url.rstrip('/')}/json/version"`.
  - Default `ws_call(ws_url, payload)`: lazily `from websockets.sync.client import connect`, opens `with connect(ws_url, max_size=None) as ws:`, sends `json.dumps(payload)`, loops `json.loads(ws.recv())` until `msg.get("id") == payload["id"]`, returns `msg`.
  - Payload sent is ALWAYS exactly `{"id": 1, "method": "Storage.getCookies"}` — no `params`, no target, no other CDP method ever.
  - Extract `cookies = resp["result"]["cookies"]`. Keep only items where `c.get("domain") in ALLOWED_COOKIE_DOMAINS` and `c.get("name")` is non-empty. Build `jar[c["name"]] = c["value"]` and join `"; ".join(f"{k}={v}" for k, v in jar.items())`.
  - Validate required cookies: if `__Secure-1PSID` or `__Secure-1PSIDTS` is missing/empty in `jar` -> raise `AuthError(f"cookies missing: {', '.join(missing)}")` (do NOT fall back to stale header when CDP answered cleanly without auth cookies; never include cookie values in the error).
  - CDP unreachable (exception from `fetch_version` or `ws_call`, missing `webSocketDebuggerUrl`, malformed JSON):
    - If `self._last_header is not None`: emit `logger.warning("CDP cookie read failed (%s); serving cached cookie header", type(exc).__name__)` rate-limited to once per `self._refresh_sec` window (`now - self._last_warn_at >= self._refresh_sec`), never logging any cookie value, and return `self._last_header`.
    - If `self._last_header is None`: raise `AuthError("cdp unreachable")`.
- **`FileCookieSource`**:
  - Wraps today's `load_cookie()` format support: reads `cookie_file` (plain `"K=V; ..."` or JSON `{"cookie": "...", "sapisid": "..."}`) with mtime caching (`os.path.getmtime`). `force=True` bypasses mtime cache and re-reads from disk.
  - If file does not exist or parsed cookie string is empty -> raise `AuthError("cookie file missing or empty")`. Never writes to disk.

### TDD Steps

1. **Write failing tests first** in `tests/test_cookiesrc.py`:
   ```python
   import logging, tempfile, os, json, unittest
   from gemini_web2api.cookiesrc import AuthError, CdpCookieSource, FileCookieSource

   FAKE_PSID = "SECRET_1PSID_VALUE_DO_NOT_LOG"
   FAKE_PSIDTS = "SECRET_1PSIDTS_VALUE_DO_NOT_LOG"
   FAKE_SAPISID = "SECRET_SAPISID_VALUE_DO_NOT_LOG"
   ```
   Test cases (covering AC-4):
   - `test_cdp_only_calls_storage_get_cookies_and_filters_domains`: fake `fetch_version` and `ws_call` record every payload sent; feed cookies across `.google.com`, `google.com`, `gemini.google.com`, `.gemini.google.com`, `youtube.com`, `accounts.google.com`, `evil.google.com.example.com`. Assert:
     - `sent_methods == ["Storage.getCookies"]` and `len(sent_payloads) == 1`.
     - Returned header contains only the 4 allowed domains (`__Secure-1PSID`, `__Secure-1PSIDTS`, `SAPISID`, etc.) and excludes `youtube.com`, `accounts.google.com`, `evil.google.com.example.com`.
   - `test_cdp_caches_for_refresh_sec_and_force_bypasses_cache`: fake clock at `t=100.0`, `refresh_sec=300.0`; 2nd call at `t=200.0` does NOT re-call `ws_call`; `force=True` at `t=200.0` DOES re-call; normal call at `t=401.0` DOES re-call.
   - `test_cdp_missing_required_cookie_raises_auth_error`: omit `__Secure-1PSIDTS` -> raises `AuthError` matching `"cookies missing"`.
   - `test_cdp_unreachable_keeps_last_good_header_and_rate_limits_warning`: first call succeeds; then `ws_call` raises `ConnectionRefusedError`; capture logs with `self.assertLogs("gemini_web2api.cookiesrc", level="WARNING")`. Assert:
     - Returns last good header.
     - Calling again within `refresh_sec` does NOT emit a second warning; advancing clock past `refresh_sec` emits a second warning.
     - None of `FAKE_PSID`, `FAKE_PSIDTS`, `FAKE_SAPISID` appear anywhere in captured logs!
   - `test_cdp_unreachable_with_no_last_good_raises_auth_error`: `fetch_version` fails on first call -> raises `AuthError("cdp unreachable")`.
   - `test_module_imports_without_websockets_installed`: verify importing `cookiesrc` does not import `websockets`.
   - `test_file_cookie_source_plain_json_mtime_and_force`: test plain format, JSON format, mtime cache reuse, `force=True` re-read, and missing file -> `AuthError`.

   Run: `python3 -m unittest tests/test_cookiesrc.py` -> expect `ModuleNotFoundError`.

2. **Implement `gemini_web2api/cookiesrc.py`**.
3. **Verify:** `python3 -m unittest tests/test_cookiesrc.py` -> all pass.

---

## Task 1b.2: `EmailMismatch`, `SessionInfo`, and `AccountSession`

- **Phase:** 1b (S2)
- **Depends on:** Task 1b.1
- **Difficulty:** Medium
- **Files:**
  - Create: `gemini_web2api/session.py`
  - Create: `tests/test_session.py`

### Interfaces (fixed by spec + D2)

```python
from typing import TYPE_CHECKING
from .cookiesrc import AuthError, CookieSource
if TYPE_CHECKING:
    from .accounts import Account

class EmailMismatch(AuthError):
    """Raised when the Gemini app page does not match the sole expected Gmail address."""

@dataclass
class SessionInfo:
    account: "Account"
    cookie_header: str
    xsrf: str
    bl: str
    sapisid: str | None
    fetched_at: float

class AccountSession:
    def __init__(
        self,
        account: "Account",
        cookie_source: CookieSource,
        *,
        http_get=None,          # callable(url: str, headers: dict) -> tuple[int, str, str, list[str]]
        clock=time.monotonic,
        max_age_sec: float = 300.0,
    ) -> None: ...
    def info(self, force: bool = False) -> SessionInfo: ...
    def merge_set_cookies(self, set_cookie_headers: list[str]) -> None: ...
```

### Behavioral Contract

- **URL selection**:
  - `u = self._account.u_index`
  - `f"https://gemini.google.com/u/{u}/app?hl=en"` if `u > 0` else `"https://gemini.google.com/app?hl=en"`.
- **Default `http_get(url, headers)`**:
  - Uses stdlib `urllib.request.urlopen` (with `ssl.create_default_context()`, timeout 30s). Follows redirects; `resp.geturl()` gives `final_url`; `resp.headers.get_all("Set-Cookie") or []` gives `set_cookie_headers`. Catches `urllib.error.HTTPError` to return `(e.code, e.geturl(), e.read().decode("utf-8", errors="replace"), e.headers.get_all("Set-Cookie") or [])`.
- **Bootstrap validation (`_fetch_once(force_cookies: bool)`)**:
  1. `cookie_header = self._cookie_source.get_cookie_header(force=force_cookies)`.
  2. Call `status, final_url, html, set_cookies = self._http_get(url, {"User-Agent": ..., "Cookie": cookie_header})`.
  3. If `urllib.parse.urlparse(final_url).hostname == "accounts.google.com"` or `status in (401, 403)` -> raise `AuthError(f"auth failed for /u/{u}: status={status}")`.
  4. If `status >= 400` -> raise `AuthError(f"bootstrap HTTP {status}")`.
  5. Match `xsrf_m = re.search(r'"SNlM0e":"([^"]+)"', html)` and `bl_m = re.search(r'"cfb2h":"([^"]+)"', html)`. If either is None -> raise `AuthError("missing SNlM0e or cfb2h")`.
  6. Match `emails = {e.lower() for e in re.findall(r'[\w.+-]+@gmail\.com', html, re.IGNORECASE)}`. Expected `expected = self._account.email.lower()`. If `emails != {expected}` -> raise `EmailMismatch(f"expected {expected}, found {len(emails)} gmail address(es)")` (NEVER include any other email address in the exception or logs!).
  7. Merge any `set_cookies` returned by the app page into `cookie_header` (in memory only) via pure helper `_apply_set_cookies(header, set_cookies)`; extract `sapisid` from the resulting cookie map (`pairs.get("SAPISID") or None`).
  8. Store and return `SessionInfo(account=self._account, cookie_header=merged, xsrf=xsrf_m.group(1), bl=bl_m.group(1), sapisid=sapisid, fetched_at=self._clock())`.
- **Caching & retry in `info(force=False)`**:
  - Under `self._lock`: if `not force` and `self._cached is not None` and `(self._clock() - self._cached.fetched_at) < self._max_age_sec`: return `self._cached`.
  - Call `_fetch_once(force_cookies=force)`.
  - If `EmailMismatch` is raised -> re-raise immediately (no retry).
  - If `AuthError` is raised and `not force` -> retry ONCE with `_fetch_once(force_cookies=True)`; if that also fails, re-raise.
  - If `AuthError` is raised and `force` is True -> re-raise immediately (already forced).
- **`merge_set_cookies(set_cookie_headers)`**:
  - Under `self._lock`, if `self._cached is None`: no-op.
  - For each `Set-Cookie` header string, take the first `;`-separated token `name=value` (strip whitespace; skip if `"="` not in token or name empty), update this session's in-memory cookie map, rebuild `self._cached.cookie_header` and refresh `self._cached.sapisid`.
  - Never modifies `cookie_source`, never writes to disk; next `info(force=True)` replaces `self._cached` cleanly from `cookie_source.get_cookie_header(force=True)`.

### TDD Steps

1. **Write failing tests first** in `tests/test_session.py` (using a local fake account `SimpleNamespace(email=..., u_index=...)`, zero imports from `accounts.py`):
   - `test_bootstrap_extracts_xsrf_bl_sapisid_and_uses_u_index_url` (AC-5): verify `/u/4/app?hl=en` for `u_index=4` and `/app?hl=en` (no `/u/`) for `u_index=0`; verify `xsrf`, `bl`, `sapisid`, and caching for `max_age_sec`.
   - `test_wrong_email_raises_email_mismatch_without_leaking_other_email` (AC-5): page contains `other@gmail.com` instead of `expected@gmail.com` -> raises `EmailMismatch`, message mentions `expected@gmail.com` and `1`, and does NOT contain `other@gmail.com`. Verify `http_get` called only once (no retry on `EmailMismatch`).
   - `test_two_gmail_addresses_raises_email_mismatch` (AC-5): page contains both `expected@gmail.com` and `leak@gmail.com` -> raises `EmailMismatch`, message contains `2`, does NOT contain `leak@gmail.com`.
   - `test_redirect_to_accounts_google_retries_once_forced_then_raises_auth_error` (AC-5): `http_get` returns `(200, "https://accounts.google.com/v3/signin", "", [])` -> `cookie_source.get_cookie_header` called twice (`force=False`, then `force=True`), `http_get` called twice, then raises `AuthError`.
   - `test_401_then_success_on_forced_retry_recovers`: 1st `http_get` returns `401`, 2nd returns valid HTML -> succeeds and caches refreshed `SessionInfo`.
   - `test_missing_xsrf_or_bl_retries_once_then_raises_auth_error`: HTML without `SNlM0e` or `cfb2h` -> retries once forced, then raises `AuthError`.
   - `test_merge_set_cookies_in_memory_only_and_dropped_on_force_refresh`:
     - Session A calls `merge_set_cookies(["SIDCC=NEW_VAL; Path=/; HttpOnly"])` -> `session_a.info().cookie_header` contains `SIDCC=NEW_VAL`, while `cookie_source` still returns original header and a second `AccountSession` B sharing the same `cookie_source` does NOT see `SIDCC=NEW_VAL`.
     - Calling `session_a.info(force=True)` drops `SIDCC=NEW_VAL` and restores Brave's value.
   - `test_no_cookie_values_in_logs_or_errors`: assert secret cookie strings never appear in raised error messages or logs.

   Run: `python3 -m unittest tests/test_session.py` -> expect `ModuleNotFoundError`.

2. **Implement `gemini_web2api/session.py`**.
3. **Run full gate:**
   ```bash
   python3 -m unittest discover -s tests
   ```
   Expected: all 18 existing tests + `test_cookiesrc.py` + `test_session.py` PASS with stdlib only.
