# Master spec: multi-account pool with Brave CDP cookies (gemini-web2api)

Status: draft for the owner's approval, 2026-11-27.

Goal: one OpenAI-compatible endpoint that spreads chat / agent tool-call traffic over the owner's four
Google accounts. Cookies are read live from the owner's Windows Brave over the existing CDP tunnel
(read-only, never written back, never rotated, never stored on disk). When the new config is absent
the server behaves exactly as today (single account, cookie file). Standard library only for the
core; `httpx` stays optional; `websockets` is imported lazily only by the CDP cookie source.

Gate for every stream and for main: `python3 -m unittest discover -s tests` (must pass with the
system `python3` 3.10 and NO third-party packages installed: every network peer — CDP, Gemini, the
upload endpoint — is a fake injected by the tests). No network in tests.
deploy: none (kickoff uses `--deploy no`). The only remote is the local source repo.
Lead environment: the gate runs inside the run's clone and worktrees. Nothing is installed or
started anywhere (no venv outside the clone, no systemd, no service); the sandbox has no network, so
Brave CDP, gemini.google.com and the upload endpoint exist only as test fakes. The real probe
(`research/probe_cdp_cookies.py`) is reference material: never run it.

Read first: `research/2026-11-27-brave-cdp-cookie-probe.md` (measured facts, and the list of what is
NOT established). Reference design for the pool (do not copy code, it is another repo): the sibling
services `flow2api` / `muse2api` use `with pool.lease(...)` plus per-account health states.

## Streams
| Stream | Owns | Depends on |
|---|---|---|
| S1 accounts + pool | `gemini_web2api/accounts.py`, `tests/test_accounts.py` | — |
| S2 cookie source + account session | `gemini_web2api/cookiesrc.py`, `gemini_web2api/session.py`, `tests/test_cookiesrc.py`, `tests/test_session.py` | — |
| S3 wiring + docs + deploy files | `gemini_web2api/gemini.py`, `gemini_web2api/multimodal.py`, `gemini_web2api/server.py`, `gemini_web2api/config.py`, `gemini_web2api/__main__.py`, `tests/test_modular_sync.py`, `tests/test_multi_account_server.py`, `config.example.json`, `README.md`, `deploy/` | S1, S2 merged |
Shared files: everything under S3 "Owns" is edited by S3 only. S1 and S2 must not import from
`server.py`; S2 may import `accounts.Account` from S1 only through the interface below (S2 codes
against it before S1 merges; the names are fixed here).

## Interfaces (fixed names)
```python
# accounts.py (S1)
FORBIDDEN_EMAILS = frozenset()   # built-in list is empty; real values come from config "forbidden_accounts"
@dataclass(frozen=True)
class Account:            # email lower-cased/stripped; u_index >= 0
    email: str
    u_index: int
def parse_accounts(spec) -> list[Account]   # "a@x:4,b@y:2" or list of "a@x:4" / {"email","u"}
class AccountPool:
    def __init__(self, accounts, *, max_concurrency=2, cooldown_sec=60.0,
                 acquire_timeout_sec=120.0, clock=time.monotonic): ...
    def lease(self, *, pin: str | None = None, exclude: frozenset = frozenset()) -> "Lease"  # context manager
    def mark_cooldown(self, email: str, reason: str, seconds: float | None = None) -> None
    def mark_invalid(self, email: str, reason: str) -> None
    def mark_ok(self, email: str) -> None
    def snapshot(self) -> list[dict]          # public status, never cookies
class Lease:  # .account; .fail(kind: str, reason: str) where kind in {"rate","auth","upstream"}

# cookiesrc.py (S2)
class CookieSource(Protocol):
    def get_cookie_header(self, force: bool = False) -> str
class CdpCookieSource:   # reads Storage.getCookies via the browser websocket of <cdp_url>/json/version
    def __init__(self, cdp_url: str, *, refresh_sec=300.0, clock=time.monotonic,
                 fetch_version=None, ws_call=None): ...   # fetch_version / ws_call are test seams
class FileCookieSource:  # wraps today's load_cookie() behaviour (cookie_file, mtime cache)

# session.py (S2)
@dataclass
class SessionInfo:
    account: Account; cookie_header: str; xsrf: str; bl: str; sapisid: str | None; fetched_at: float
class AccountSession:
    def __init__(self, account, cookie_source, *, http_get=None, clock=time.monotonic,
                 max_age_sec=300.0): ...
    def info(self, force: bool = False) -> SessionInfo   # bootstrap / refresh, raises AuthError, EmailMismatch
    def merge_set_cookies(self, set_cookie_headers: list[str]) -> None  # in memory only
class AuthError(Exception): ...
class EmailMismatch(AuthError): ...
```

## Requirements
- S1 `parse_accounts`: accepts the string and list forms above; rejects (ValueError, message names the
  bad item) duplicates by email or by `u_index`, malformed items, negative index, and any email in
  `FORBIDDEN_EMAILS`. Order is preserved.
- S1 `AccountPool.lease`: thread-safe (`threading.Condition`; the server is a `ThreadingMixIn`
  server). Picks the usable account with the fewest in-flight leases, ties broken by least recently
  leased. Usable = not `invalid`, not in cooldown, in-flight < `max_concurrency`, not in `exclude`.
  `pin` restricts the choice to that email (unknown email → `ValueError`; pinned account busy → wait;
  pinned account invalid or cooling down → raise `NoAccountAvailable` at once with its state). Waits up
  to `acquire_timeout_sec` then raises `NoAccountAvailable` (message lists each account's state).
  Leaving the context releases the slot even on exceptions. `Lease.fail("rate")` → cooldown
  `cooldown_sec`; `fail("auth")` → `invalid`; `fail("upstream")` → no state change. A successful lease
  that did not call `fail` records `last_ok`. `invalid` accounts become usable again only via
  `mark_ok` (called by S3 when a later refresh succeeds). `snapshot()` returns per account: email,
  u, status (`ok|cooldown|invalid`), in_flight, cooldown_remaining_sec, last_error, last_ok_age_sec.
- S2 `CdpCookieSource`: GET `<cdp_url>/json/version` → `webSocketDebuggerUrl`; one websocket
  call `Storage.getCookies` (no target, no tab, nothing else sent); keep cookies whose domain is one of
  `.google.com`, `google.com`, `gemini.google.com`, `.gemini.google.com`; header = `name=value` joined
  by `; `. Cache in memory for `refresh_sec`; `force=True` bypasses the cache. Missing
  `__Secure-1PSID` or `__Secure-1PSIDTS` → `AuthError("cookies missing ...")`. CDP unreachable →
  keep serving the last good header (log a warning, rate-limited to once per refresh window); with no
  last good header raise `AuthError("cdp unreachable")`. Real websocket client: `websockets.sync.client`
  imported inside the method so the module imports without the package. Never writes to Brave (no
  `Storage.setCookies`, no `Network.*`, no `Target.*`): a test asserts the only CDP method ever sent is
  `Storage.getCookies`. Never writes cookies to disk. Never logs a cookie value (test greps captured
  logs for the fake values).
- S2 `AccountSession.info`: GET `https://gemini.google.com/u/<N>/app?hl=en` (no `/u/` segment when
  N is 0) with the cookie header; final URL on `accounts.google.com` or status 401/403 → `AuthError`;
  extract xsrf with `"SNlM0e":"([^"]+)"` and `bl` with `"cfb2h":"([^"]+)"` (either missing →
  `AuthError`); collect `[\w.+-]+@gmail\.com` addresses on the page: the expected email must be
  present and be the only gmail address, else `EmailMismatch` naming the expected email and the count
  found (do not log other addresses). `sapisid` from the `SAPISID` cookie. Cached for `max_age_sec`;
  `force=True` re-reads cookies with `force=True` too. On `AuthError` it retries ONCE with
  `force=True` before raising. `merge_set_cookies` updates the in-memory header for that account
  only (e.g. `SIDCC`), never touches the cookie source or disk, and is dropped at the next forced
  re-read from Brave.
- S3 `gemini.py` / `multimodal.py`: `generate`, `generate_stream` and `upload_image` take an optional
  `session: SessionInfo | None = None`. With `session` they use its cookie header, sapisid, xsrf
  (`at=`), `bl` and `/u/<N>` + `X-Goog-AuthUser: <N>` (N > 0); without it they behave byte-for-byte
  as today (global `CONFIG`, `load_cookie`). Response `Set-Cookie` headers are handed back through a
  callback the caller passes (`on_set_cookie`), never stored globally. Errors are raised as typed
  exceptions so the server can classify them: `UpstreamAuthError` (401/403, redirect to
  accounts.google.com), `UpstreamRateLimited` (429, or `BardErrorInfo` — treat every code as rate
  limit for now, the codes are NOT established), `UpstreamError` (everything else). The existing
  retry loop must not retry `UpstreamAuthError` / `UpstreamRateLimited` (the pool handles them).
- S3 config (`config.py`, JSON as today): new keys `accounts` (default `null`), `cookie_source`
  (`"file"` default | `"cdp"`), `cdp_url` (default `"http://127.0.0.1:19222"`),
  `account_max_concurrency` (2), `account_cooldown_sec` (60), `cookie_refresh_sec` (300),
  `acquire_timeout_sec` (120), `max_failover` (1). Multi-account mode is ON only when `accounts` is
  set; then `cookie_source` must be `"cdp"` or `"file"` (file = one cookie file shared by all accounts)
  and the legacy `auth_user` / `xsrf_token` / `gemini_bl` keys are ignored with one startup warning.
  Invalid `accounts` → exit at startup with the ValueError message. `__main__.py` prints the account
  list (emails and `/u/N`, never cookies) and the cookie source.
- S3 `server.py` request flow in multi-account mode, for `/v1/chat/completions`, `/v1/responses`
  and the Google `:generateContent` / `:streamGenerateContent` routes: pin = body field `account` or
  header `X-Gemini-Account` (body wins; the field is removed before prompt building); lease →
  `session.info()` → upload images (if any) and generate with that session. Classification:
  `UpstreamRateLimited` → `lease.fail("rate")`; `UpstreamAuthError` or `AuthError` from `info()` →
  one forced `info(force=True)` and one retry on the SAME account, then `lease.fail("auth")`;
  `EmailMismatch` → `lease.fail("auth")` at once. After a rate/auth failure retry on another account up
  to `max_failover` times (exclude the failed ones), only if nothing was sent to the client yet.
  Unpinned requests failover; pinned requests never move to another account. Once a stream has emitted
  its first byte, a failure ends the stream with the existing error path and is not retried.
  HTTP status for clients: `NoAccountAvailable` → 503 with `{"error":{"code":"no_account_available",
  "message":...}}`; unknown/forbidden `account` → 400 `invalid_request`; upstream errors keep today's
  502 / 500 shapes. Every response in multi-account mode carries header `X-Gemini-Account: <email>`
  (non-stream and stream, sent with the headers). A background thread (daemon) re-runs
  `info(force=True)` for every account each `cookie_refresh_sec`; success on an `invalid` account calls
  `pool.mark_ok`, an `EmailMismatch` keeps it invalid with that reason. The thread never raises out.
- S3 new routes: `GET /v1/accounts` (behind the existing api-key check) → `{"object":"list",
  "data": pool.snapshot()}`; `GET /healthz` (no auth) → 200 `{"ok":true,"accounts_ok":<n>}` when at
  least one account is `ok`, else 503 with the same shape. In single-account mode `/v1/accounts`
  returns 404 and `/healthz` returns 200 `{"ok":true}`.
- S3 tool calling: keep the existing bridge (`tools.py`) unchanged; add server tests that a
  `tools` request in multi-account mode returns OpenAI `tool_calls` for both stream and non-stream,
  with the fake Gemini replying in the bridge's `<tool_call>` format.
- S3 docs + deploy files (written, NOT executed): README section "Multi-account mode (Brave CDP)"
  with the config keys, the safety rules (read-only cookies, no rotation, no disk), the pin field and
  the error codes; `config.example.json` gains a commented multi-account example in a separate file
  `deploy/config.multi.example.json` (JSON has no comments) with the four accounts
  `demo-a@gmail.com:4, demo-b@gmail.com:2, demo-c@gmail.com:6, demo-d@gmail.com:8`,
  `port` 18630, `host` "0.0.0.0", `temporary_chats` true, `api_keys` ["CHANGE_ME"];
  `deploy/gemini2api.service` (systemd --user) running `<venv>/bin/python -m gemini_web2api --config
  %h/.config/gemini-web2api/config.json`, `After=brave-cdp-tunnel.service`,
  `Wants=brave-cdp-tunnel.service`, `Restart=always`, `RestartSec=5`; `deploy/README.md` with the
  install checklist (venv with `httpx` and `websockets`, config 0600, `systemctl --user enable --now`)
  marked "owner runs this".

## Acceptance
| AC | Statement |
|---|---|
| AC-1 | No `accounts` in config → every existing test passes unchanged and a new test asserts the StreamGenerate request (URL, headers, body) built for a sample prompt is identical to the one built before this work (golden captured in the test from the pre-change code path). |
| AC-2 | `parse_accounts("demo-a@gmail.com:4,demo-b@gmail.com:2")` → two `Account`s in order; duplicates, malformed items and `blocked-demo@gmail.com` raise `ValueError`. |
| AC-3 | Pool with 2 accounts, concurrency 1, four threads leasing at once: never more than 1 in-flight per account, the 3rd/4th wait and get a slot after a release; pinned lease only ever returns the pinned account; `fail("rate")` puts the account in cooldown for `cooldown_sec` (fake clock) and it is skipped until then. |
| AC-4 | `CdpCookieSource` against a fake CDP: only `Storage.getCookies` is sent, header contains only the allowed domains, cached for `refresh_sec`, `force=True` re-reads, CDP down → last good header kept, no header ever → `AuthError`; captured logs contain none of the fake cookie values. |
| AC-5 | `AccountSession` against a fake app page: extracts xsrf and bl; wrong email or two gmail addresses → `EmailMismatch`; redirect to accounts.google.com → `AuthError` after exactly one forced retry. |
| AC-6 | Multi-account server with a fake Gemini: a chat request is served by a leased account and the outgoing request uses `/u/<N>`, `X-Goog-AuthUser: <N>`, that session's `at=` and `bl`; response has `X-Gemini-Account`. |
| AC-7 | Fake Gemini answers 429 for account A → request is retried once on account B and succeeds; A is in cooldown in `/v1/accounts`. Pinned to A → 503 `no_account_available`, B never called. |
| AC-8 | Streaming: failure before the first byte fails over; failure after the first byte is not retried and the client sees the existing error path. |
| AC-9 | Tool calling in multi-account mode returns OpenAI `tool_calls` (stream and non-stream). |
| AC-10 | `/healthz` and `/v1/accounts` behave as specified in both modes; `/v1/accounts` requires the api key and never contains cookie values. |
| AC-11 | `deploy/gemini2api.service` and `deploy/config.multi.example.json` exist with the values above; the example config parses with `parse_accounts`. |
| AC-12 | Gate passes on main after merge with system `python3` 3.10 and no third-party packages; S1 and S2 ran in parallel in separate worktrees. |

## Values chosen by the assistant (owner may change before kickoff)
- Concurrency per account 2, cooldown after a rate limit 60 s, cookie re-read from Brave every 300 s,
  acquire timeout 120 s, failover at most 1 extra account. None of these were measured; Gemini Web's
  per-account limits are NOT established.
- Port 18630 (flow2api 18620, muse2api 18610), bind 0.0.0.0 (tailnet reachable, api key required).
- Accounts come from config; the deny list is the config key `forbidden_accounts` (default `[]`), nothing is hard-coded (unlike flow2api,
  where the whole allow-list is code and an account swap needs a code edit).
- `temporary_chats` true in the deploy example so the four accounts' Gemini history stays clean.

## Not in
- Image generation (moved to `flow2api`, Nano Banana), video, music, canvas.
- Cookie rotation of any kind, writing to Brave, storing cookies on disk.
- Conversation affinity (the bridge resends the whole history on every request).
- Installing or starting the service on wiink-1 (owner's step after review).

## Clarifications (recorded by run gw2a-pool, 2026-11-27)
- The legacy root file `gemini_web2api.py` is out of scope and unchanged.
- `session.py` imports `Account` only under `typing.TYPE_CHECKING` (duck-typed `.email` / `.u_index`).
- `NoAccountAvailable(Exception)` lives in `accounts.py`; `AuthError` lives in `cookiesrc.py` and is re-exported by
  `session.py`; `EmailMismatch(AuthError)` lives in `session.py`.
- `AccountPool.lease` raises `NoAccountAvailable` at once when no non-excluded account is `ok` (all invalid or
  cooling down); it waits up to `acquire_timeout_sec` only when an `ok` account exists but is busy.
- A rate/auth failure on a pinned request never fails over: the client gets 503 `no_account_available` with the
  account state. Unpinned: failover up to `max_failover` (excluding failed accounts); when the budget is exhausted
  the client gets today's 502 upstream error shape.
- `AuthError` from `info()` or `UpstreamAuthError`: one `info(force=True)` and one retry on the same account, then
  `lease.fail("auth")`; `EmailMismatch` fails the account at once. `info(force=True)` does not retry internally.
- `UpstreamError` subclasses `RuntimeError`; `UpstreamAuthError` and `UpstreamRateLimited` subclass `UpstreamError`.
- The refresh thread calls `mark_ok` only for `invalid` accounts; it never clears an active cooldown.
- `FileCookieSource` with a missing/empty file raises `AuthError("cookie file missing or empty")`.
