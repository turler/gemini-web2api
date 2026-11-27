# Phase 2a — Stream S3 (Part 1): Config, Gemini Client & Multimodal Session Wiring

**Delivers:** Multi-account config keys & startup validator in `gemini_web2api/config.py`, optional `session` / `on_set_cookie` / typed upstream exceptions in `gemini_web2api/gemini.py`, per-session page-token cache & `session` support in `gemini_web2api/multimodal.py`, plus AC-1 golden & client unit tests in `tests/test_modular_sync.py`.

**ACs Covered:** AC-1, AC-6 (client layer)

## Global Constraints

- **Stdlib only:** Core must pass with system `python3` 3.10 and NO third-party packages (`httpx` stays optional; `HAS_HTTPX` is `False` in the gate env).
- **Gate command:** `python3 -m unittest discover -s tests` (all 18 existing tests must continue passing unchanged).
- **No network in tests:** Every HTTP peer (Gemini StreamGenerate, page-token GET, Scotty upload) is mocked/faked in-process.
- **Never log cookie values:** Do not log `Cookie`, `Authorization`, `Set-Cookie`, or `SessionInfo.cookie_header` values.
- **Ownership (S3 only, after S1 + S2 merge):** Phase 2a touches ONLY `gemini_web2api/config.py`, `gemini_web2api/gemini.py`, `gemini_web2api/multimodal.py`, `tests/test_modular_sync.py`. Never edit S1/S2 files, `tools.py`, `models.py`, `pyproject.toml`, `requirements.txt`, or root `gemini_web2api.py` (D1).

---

## Task 2a.1: AC-1 Single-Account Golden Request Test (Before Production Edits)

- **Phase:** 2a (S3)
- **Depends on:** S1 and S2 merged on `main`
- **Difficulty:** Easy
- **Files:**
  - Modify: `tests/test_modular_sync.py`

### TDD Steps

1. **Add golden test FIRST** (before editing `gemini.py`) in `tests/test_modular_sync.py` (`SingleAccountGoldenTests`):
   - Fix `CONFIG` to a deterministic single-account snapshot (`accounts=None`, `gemini_bl=DEFAULT_CONFIG["gemini_bl"]`, `auth_user="1"`, `xsrf_token="XSRF_GOLDEN"`, `temporary_chats=False`), patch `gemini_web2api.gemini.time.time` -> `1700000123`, `gemini_web2api.gemini.uuid.uuid4` -> `"00000000-0000-0000-0000-000000000001"`, and `gemini_web2api.gemini.load_cookie` -> `("SID=FAKE_SID; SAPISID=FAKE_SAP", "FAKE_SAP")`.
   - Call `_get_url()`, `_build_headers()`, `_build_payload("hello golden", 1, 4)` against the **unmodified** code to verify exact expected values and assert them verbatim:
     - URL: `"https://gemini.google.com/u/1/_/BardChatUi/data/assistant.lamda.BardFrontendService/StreamGenerate?bl=boq_assistant-bard-web-server_20260716.08_p0&hl=en&_reqid=123&rt=c"`
     - Headers: exact dict (`Content-Type`, `Origin`, `Referer` = `"https://gemini.google.com/u/1/app"`, `X-Same-Domain`, `User-Agent`, `X-Goog-AuthUser` = `"1"`, `Cookie`, `Authorization` = `make_sapisidhash("FAKE_SAP")` at `ts=1700000123`).
     - Body: exact URL-encoded string with `f.req` and `at=XSRF_GOLDEN`.
   - Also assert the anonymous (`auth_user=None`, `xsrf_token=None`, `load_cookie=("", None)`) URL, headers, and body.
2. **Verify against unmodified code:**
   ```bash
   python3 -m unittest tests/test_modular_sync.py
   ```
   Expected: passes immediately on pre-change code, locking in byte-for-byte AC-1 regression protection for Tasks 2a.2–2a.4.

---

## Task 2a.2: Multi-Account Keys & Validator in `config.py`

- **Phase:** 2a (S3)
- **Depends on:** Task 2a.1
- **Difficulty:** Easy
- **Files:**
  - Modify: `gemini_web2api/config.py`
  - Modify: `tests/test_modular_sync.py`

### Interfaces

Add to `DEFAULT_CONFIG` in `gemini_web2api/config.py`:
```python
"accounts": None,
"cookie_source": "file",          # "file" | "cdp"
"cdp_url": "http://127.0.0.1:19222",
"account_max_concurrency": 2,
"account_cooldown_sec": 60,
"cookie_refresh_sec": 300,
"acquire_timeout_sec": 120,
"max_failover": 1,
```

New helper in `gemini_web2api/config.py`:
```python
def validate_multi_account_config(
    cfg: dict,
    *,
    warn=None,
) -> list | None:
    """Return None when accounts is unset (single-account mode).
    When accounts is set:
      - validates cookie_source in {"cdp", "file"} (else ValueError)
      - parses cfg["accounts"] via accounts.parse_accounts (raises ValueError on invalid/forbidden)
      - if auth_user, xsrf_token, or non-default gemini_bl is set, emits ONE warning via warn (default stderr/logger)
      - returns parsed list[Account].
    """
```

### TDD Steps

1. **Write failing tests** in `tests/test_modular_sync.py` (`MultiAccountConfigTests`):
   - `test_default_config_has_multi_account_keys_and_accounts_none`: assert all 8 new keys and exact default values.
   - `test_validate_returns_none_when_accounts_unset`: single-account mode returns `None`, emits no warning.
   - `test_validate_rejects_invalid_cookie_source_and_invalid_accounts`: `"cookie_source": "bad"` -> `ValueError`; `"accounts": "blocked-demo@gmail.com:0"` -> `ValueError`.
   - `test_validate_emits_single_warning_when_legacy_keys_set`: set `accounts="a@gmail.com:4"`, `auth_user="1"`, `xsrf_token="tok"`, `gemini_bl="custom_bl"`, capture `warn` calls -> `len(warnings) == 1` naming the ignored legacy keys.
2. **Implement** updates in `gemini_web2api/config.py`.
3. **Verify:** `python3 -m unittest tests/test_modular_sync.py` -> pass.

---

## Task 2a.3: Optional `session`, `on_set_cookie`, and Typed Upstream Errors in `gemini.py`

- **Phase:** 2a (S3)
- **Depends on:** Task 2a.2
- **Difficulty:** Medium
- **Files:**
  - Modify: `gemini_web2api/gemini.py`
  - Modify: `tests/test_modular_sync.py`

### Interfaces (exact signatures)

```python
class UpstreamError(RuntimeError):
    """Generic Gemini upstream failure."""

class UpstreamAuthError(UpstreamError):
    """HTTP 401/403 or redirect to accounts.google.com."""

class UpstreamRateLimited(UpstreamError):
    """HTTP 429 or BardErrorInfo response."""

def _account_prefix(session=None) -> str: ...
def _build_headers(session=None) -> dict: ...
def _build_payload(
    prompt: str, model_id: int, think_mode: int,
    file_refs: list = None, extra_fields: dict = None,
    *, session=None,
) -> str: ...
def _get_url(session=None) -> str: ...

def generate(
    prompt: str, model_id: int, think_mode: int,
    file_refs: list = None, extra_fields: dict = None,
    *, session=None, on_set_cookie=None,
) -> str: ...

def generate_stream(
    prompt: str, model_id: int, think_mode: int,
    file_refs: list = None, extra_fields: dict = None,
    *, session=None, on_set_cookie=None,
): ...
```

### Behavioral Contract

- **When `session is None`:** `_account_prefix`, `_build_headers`, `_build_payload`, `_get_url` execute the exact existing `CONFIG` / `load_cookie()` code path (AC-1 golden stays byte-for-byte identical).
- **When `session is not None` (`SessionInfo`):**
  - `_account_prefix(session)`: `f"/u/{session.account.u_index}"` if `session.account.u_index > 0` else `""`.
  - `_build_headers(session)`: sets `Referer` with that prefix; sets `X-Goog-AuthUser: str(session.account.u_index)` ONLY when `u_index > 0`; sets `Cookie: session.cookie_header` (if non-empty) and `Authorization: make_sapisidhash(session.sapisid)` (if `session.sapisid`). Never calls `load_cookie()`.
  - `_build_payload(..., session=session)`: sets `params["at"] = session.xsrf` if `session.xsrf` (ignores `CONFIG["xsrf_token"]`).
  - `_get_url(session)`: uses `_account_prefix(session)` and `bl={session.bl}` (ignores `CONFIG["gemini_bl"]`).
- **Response `Set-Cookie` callback (`on_set_cookie`):**
  - In `generate` (urllib): `sc = resp.headers.get_all("Set-Cookie") or []`; if `on_set_cookie and sc`: call `on_set_cookie(sc)`.
  - In `generate_stream` (httpx branch): `sc = resp.headers.get_list("set-cookie")`; if `on_set_cookie and sc`: call `on_set_cookie(sc)`.
  - In `generate_stream` (`not HAS_HTTPX` fallback): forward `session=session, on_set_cookie=on_set_cookie` to `generate(...)`.
- **Typed error classification & retry loop:**
  - `extract_response_text(raw)`: `BardErrorInfo [code]` raises `UpstreamRateLimited(f"Gemini upstream rejected request: BardErrorInfo [{code}]")`. (Same in `generate_stream`'s httpx chunk parser.)
  - Final URL check on `resp.geturl()` (urllib) or `str(resp.url)` (httpx): if `urlparse(url).hostname == "accounts.google.com"` -> raise `UpstreamAuthError("redirected to accounts.google.com")`.
  - `urllib.error.HTTPError` (and `httpx.HTTPStatusError`):
    - status `401` or `403` -> raise `UpstreamAuthError(f"HTTP {status}")`.
    - status `429` -> raise `UpstreamRateLimited(f"HTTP 429")`.
    - any other status -> wrap in `UpstreamError(f"HTTP {status}")` (eligible for existing retry loop).
  - **No retry on pool-handled errors:** inside `generate` and `generate_stream` retry loops, `except (UpstreamAuthError, UpstreamRateLimited): raise` immediately (must NOT sleep or retry `CONFIG["retry_attempts"]` times!).
  - Other exceptions remain retryable up to `CONFIG["retry_attempts"]`, then raise `UpstreamError(str(last_err)) from last_err` (or re-raise `last_err` if already `UpstreamError`).

### TDD Steps

1. **Write failing tests** in `tests/test_modular_sync.py` (`GeminiSessionClientTests`):
   - `test_session_overrides_url_headers_and_payload`: pass `SessionInfo` with `u_index=4`, `bl="boq_live"`, `xsrf="XSRF_S"`, `cookie_header="SID=FAKE; SAPISID=SAP_S"`, `sapisid="SAP_S"` -> verify URL has `/u/4/` and `bl=boq_live`, headers have `X-Goog-AuthUser: 4`, `Referer: .../u/4/app`, session cookie + SAPISIDHASH, payload has `at=XSRF_S`. Also verify `u_index=0` omits `/u/0` and omits `X-Goog-AuthUser`.
   - `test_generate_invokes_on_set_cookie_callback`: mock `urllib.request.urlopen` returning a fake response with `Set-Cookie: SIDCC=NEW; Path=/` -> verify `on_set_cookie` received `["SIDCC=NEW; Path=/"]`.
   - `test_generate_401_403_redirect_raises_upstream_auth_without_retry`: set `CONFIG["retry_attempts"] = 3`; mock `urlopen` raising `HTTPError(..., 401, ...)` (and separately 403 and redirect to `https://accounts.google.com/signin`) -> raises `UpstreamAuthError` and `urlopen.call_count == 1`.
   - `test_generate_429_and_bard_error_info_raise_rate_limited_without_retry`: mock 429 and `BardErrorInfo [1050]` -> raises `UpstreamRateLimited` and `urlopen.call_count == 1`.
   - `test_generate_500_retries_then_raises_upstream_error`: `retry_attempts=2`, `retry_delay_sec=0` -> calls `urlopen` twice then raises `UpstreamError`.
   - `test_generate_stream_fallback_forwards_session_and_callback`: with `HAS_HTTPX=False`, mock `generate` -> verify `generate_stream(..., session=s, on_set_cookie=cb)` forwards both kwargs.
2. **Implement** updates in `gemini_web2api/gemini.py`.
3. **Verify:** `python3 -m unittest tests/test_modular_sync.py` -> AC-1 golden + all existing + new tests pass.

---

## Task 2a.4: Per-Session Token Cache & `session` in `multimodal.py`

- **Phase:** 2a (S3)
- **Depends on:** Task 2a.3
- **Difficulty:** Medium
- **Files:**
  - Modify: `gemini_web2api/multimodal.py`
  - Modify: `tests/test_modular_sync.py`

### Interfaces

```python
def _get_page_tokens(session=None) -> dict: ...
def _cached_page_tokens(session=None) -> dict: ...
def upload_image(
    image_bytes: bytes,
    filename: str = "image.png",
    mime_type: str = "image/png",
    *,
    session=None,
) -> str: ...
```

### Behavioral Contract

- **When `session is None`:** Uses global `_page_tokens_cache` (600s TTL), `https://gemini.google.com/app`, and `load_cookie()` — identical to today.
- **When `session is not None`:**
  - Per-session cache dict `_session_page_tokens_cache: dict[tuple[str, int], dict]` protected by `threading.Lock()`, keyed by `(session.account.email, session.account.u_index)`, 600s TTL.
  - `_get_page_tokens(session)` fetches `https://gemini.google.com/u/{u}/app` (or `/app` when `u == 0`) with `Cookie: session.cookie_header`, `Authorization: make_sapisidhash(session.sapisid)` (if present), and `X-Goog-AuthUser: str(u)` when `u > 0`.
  - `upload_image(..., session=session)` uses `_cached_page_tokens(session=session)`, `session.cookie_header`, `session.sapisid`, and adds `X-Goog-AuthUser: str(u)` to `start_headers` when `u > 0`.
  - Catch `urllib.error.HTTPError` on Scotty upload calls: `401`/`403` -> raise `UpstreamAuthError`, `429` -> raise `UpstreamRateLimited`.

### TDD Steps

1. **Write failing tests** in `tests/test_modular_sync.py` (`MultimodalSessionTests`):
   - `test_cached_page_tokens_isolated_per_session`: two different `SessionInfo` objects (A at `/u/4`, B at `/u/2`) fetch distinct URLs and cache distinct `push_id`/`pctx` without cross-contamination or touching `_page_tokens_cache`.
   - `test_upload_image_with_session_uses_session_headers_and_classifies_401_429`: mock `urlopen` to capture request headers (`Cookie`, `Authorization`, `X-Goog-AuthUser: 4`) and verify HTTP 401 -> `UpstreamAuthError`, HTTP 429 -> `UpstreamRateLimited`.
2. **Implement** updates in `gemini_web2api/multimodal.py`.
3. **Run full gate:**
   ```bash
   python3 -m unittest discover -s tests
   ```
   Expected: all tests across `tests/` PASS with system `python3` 3.10 and no third-party packages.
