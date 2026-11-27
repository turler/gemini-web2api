# Implementation Plan: Multi-Account Pool with Brave CDP Cookies (`gemini-web2api`)

**Goal:** One OpenAI-compatible (plus Responses & Google native) HTTP endpoint that spreads chat and agent tool-call traffic across four Google accounts whose cookies are read live and read-only from Windows Brave over the existing CDP tunnel, while remaining 100% backward-compatible with single-account mode when `accounts` is absent from config.

**Master Spec:** [`docs/specs/2026-11-27-multi-account-pool.md`](../../../specs/2026-11-27-multi-account-pool.md)
**Research Notes:** [`docs/superpowers/plans/notes.md`](../notes.md)

---

## Architecture Overview

```text
                        ┌────────────────────────────────────┐
                        │  HTTP Clients (OpenAI / Codex /    │
                        │  Gemini CLI) + /v1/accounts,       │
                        │  /healthz                          │
                        └─────────────────┬──────────────────┘
                                          │
                                          ▼
                        ┌────────────────────────────────────┐
                        │  server.py (ThreadedServer +       │
                        │  MultiAccountRuntime)  [S3]        │
                        │  - pin resolution & validation     │
                        │  - failover & pre-first-byte SSE   │
                        │  - daemon refresh thread           │
                        └───────┬────────────────────┬───────┘
                                │                    │
              ┌─────────────────▼────┐        ┌──────▼───────────────────┐
              │ accounts.py [S1]     │        │ session.py [S2]          │
              │ - parse_accounts     │        │ - AccountSession.info()  │
              │ - AccountPool.lease  │        │ - email verification     │
              │ - Lease.fail()       │        │ - in-memory Set-Cookie   │
              └──────────────────────┘        └──────┬───────────────────┘
                                                     │
                                              ┌──────▼───────────────────┐
                                              │ cookiesrc.py [S2]        │
                                              │ - CdpCookieSource (RO)   │
                                              │ - FileCookieSource       │
                                              └──────────────────────────┘
                                                     │ (passed as SessionInfo)
                                                     ▼
                                       ┌──────────────────────────────┐
                                       │ gemini.py + multimodal.py    │
                                       │ [S3] optional session param  │
                                       └──────────────────────────────┘
```

- **Wave 1 (parallel):** S1 (`accounts.py`) and S2 (`cookiesrc.py`, `session.py`) run concurrently in separate worktrees with zero shared mutable files. Per D2, S2 imports `Account` only under `typing.TYPE_CHECKING` and uses duck-typed `.email`/`.u_index` in tests.
- **Wave 2 (sequential after S1 + S2 merge):** S3 wires `config.py`, `gemini.py`, `multimodal.py`, `server.py`, `__main__.py`, tests, docs, and `deploy/` files.

---

## Global Constraints

Copied verbatim from the master spec and lead decisions D1–D6:

1. **Standard library only for the core:** `httpx` stays optional; `websockets` is imported lazily only inside `CdpCookieSource`'s websocket method so the module imports without third-party packages. No changes to `pyproject.toml` or `requirements.txt`.
2. **Gate for every stream and for main:** `python3 -m unittest discover -s tests` (must pass with system `python3` 3.10 and NO third-party packages installed: every network peer — CDP, Gemini, the upload endpoint — is a fake injected by the tests).
3. **No network in tests:** Sandbox has no network. Local in-process HTTP servers on `127.0.0.1:0` (ephemeral port) are allowed. Never run `research/probe_cdp_cookies.py`.
4. **Cookie safety (read-only, never persisted, never logged):**
   - Never write back to Brave (only CDP method ever sent is `Storage.getCookies`; no `Storage.setCookies`, `Network.*`, `Target.*`).
   - Never rotate cookies (`RotateCookies` forbidden).
   - Never write cookies to disk.
   - Never log a cookie value (enforced by log-capture tests) and never include cookies in `/v1/accounts` or error responses.
   - Never log other `@gmail.com` addresses on `EmailMismatch` (name only the expected email and count found).
5. **Stream ownership & untouched files:**
   - **S1 owns ONLY:** `gemini_web2api/accounts.py`, `tests/test_accounts.py`.
   - **S2 owns ONLY:** `gemini_web2api/cookiesrc.py`, `gemini_web2api/session.py`, `tests/test_cookiesrc.py`, `tests/test_session.py`.
   - **S3 owns ONLY:** `gemini_web2api/gemini.py`, `gemini_web2api/multimodal.py`, `gemini_web2api/server.py`, `gemini_web2api/config.py`, `gemini_web2api/__main__.py`, `tests/test_modular_sync.py`, `tests/test_multi_account_server.py`, `config.example.json`, `README.md`, `deploy/`.
   - **Never edited by any stream (D1):** root `gemini_web2api.py`, `gemini_web2api/__init__.py`, `gemini_web2api/models.py`, `gemini_web2api/tools.py`, `tests/__init__.py`, `pyproject.toml`, `requirements.txt`, `docs/specs/2026-11-27-multi-account-pool.md`.
   - S1 and S2 must NOT import from `server.py`, `gemini.py`, or `config.py`.
6. **Lead decisions D1–D6:**
   - **D1:** Root `gemini_web2api.py` is out of scope.
   - **D2:** S2 avoids runtime import of `accounts.py` (uses `TYPE_CHECKING` only; S2 tests use a local fake account object).
   - **D3:** `NoAccountAvailable(Exception)` lives in `gemini_web2api/accounts.py` (S1).
   - **D4:** Rate/auth failure on a PINNED request does not failover; responds `503` `no_account_available` (with account state). Unpinned fails over up to `max_failover` with `exclude`; `NoAccountAvailable` -> `503`; failover budget exhausted -> existing `502` upstream error shape.
   - **D5:** `AuthError` from `info()` or `UpstreamAuthError` -> server runs one `info(force=True)` + one retry on the same account, then `lease.fail("auth")`. `EmailMismatch` -> `lease.fail("auth")` immediately.
   - **D6:** No DB / no e2e in this repo.
7. **Deploy files are written, NOT executed:** Nothing is installed or started on the host (`deploy: none`).

---

## Self-Chosen Values

Values not fixed by the spec or D1–D6 (for lead review before dispatch):

1. **`AuthError` definition location:** Defined in `gemini_web2api/cookiesrc.py` and imported/re-exported by `gemini_web2api/session.py` (`EmailMismatch(AuthError)` defined in `session.py`) so `cookiesrc.AuthError is session.AuthError` with zero circular imports.
2. **`AccountPool.lease()` fail-fast when zero `ok` accounts exist:** After expiring elapsed cooldowns against `clock()`, if NO non-excluded candidate has `status == "ok"` (all are `invalid` or still in `cooldown`), `lease()` raises `NoAccountAvailable` immediately rather than blocking up to 120s. When at least one `ok` account exists but all are busy (`in_flight >= max_concurrency`), `lease()` waits up to `acquire_timeout_sec` (guarded by both logical `clock()` deadline and wall-clock deadline so fake-clock tests never hang).
3. **LRU tie-breaking:** Monotonic integer sequence `_lease_seq` assigned on each lease grant, selecting `min` by `(in_flight, last_lease_seq, config_index)` so tie-breaking is deterministic even with a frozen fake clock.
4. **`AccountSession` `http_get` test seam signature:** `http_get(url: str, headers: dict[str, str]) -> tuple[int, str, str, list[str]]` returning `(status_code, final_url, body_text, set_cookie_headers)`.
5. **`AccountSession.info(force=True)` retry count:** `info(force=False)` retries once with `force=True` on `AuthError` (2 total attempts, matching AC-5). `info(force=True)` already forces a cookie re-read and does NOT retry a second time internally (preventing redundant retries when the server invokes D5).
6. **`UpstreamError` inheritance:** `class UpstreamError(RuntimeError)`, `class UpstreamAuthError(UpstreamError)`, `class UpstreamRateLimited(UpstreamError)` so existing callers catching `RuntimeError` continue working unchanged.
7. **Background refresh thread behavior on `cooldown`:** Only calls `pool.mark_ok(email)` when the account's status is `"invalid"` (does not prematurely clear an active rate-limit `"cooldown"`). Exposes `refresh_once()` and `stop()` on `MultiAccountRuntime` for deterministic unit testing and clean server shutdown.
8. **`FileCookieSource` empty/missing file:** Raises `AuthError("cookie file missing or empty")` so multi-account `cookie_source="file"` fails cleanly during bootstrap instead of making anonymous requests.
9. **Testing AC-8 without `httpx`:** Gate env has `HAS_HTTPX = False`; AC-8 is verified by mocking `gemini_web2api.server.generate_stream` at the server level with fake generators that raise before vs. after the first yielded chunk.

---

## Phase Table

| Phase | Stream | Wave | File | Status | Delivers | ACs Covered |
|---|---|---|---|---|---|---|
| Phase 1a | S1 (`accounts+pool`) | Wave 1 (parallel) | [`phase-1a.md`](phase-1a.md) | planned | `Account`, `FORBIDDEN_EMAILS`, `NoAccountAvailable`, `parse_accounts`, `AccountPool`, `Lease` + unit tests | AC-2, AC-3 |
| Phase 1b | S2 (`cookiesrc+session`) | Wave 1 (parallel) | [`phase-1b.md`](phase-1b.md) | planned | `CookieSource`, `CdpCookieSource`, `FileCookieSource`, `SessionInfo`, `AccountSession`, `AuthError`, `EmailMismatch` + unit tests | AC-4, AC-5 |
| Phase 2a | S3 part 1 (`config+gemini+multimodal`) | Wave 2 (after S1+S2) | [`phase-2a.md`](phase-2a.md) | planned | Multi-account config keys/validation, optional `session` + typed upstream errors + `on_set_cookie` in `gemini.py`, per-session token cache + `session` in `multimodal.py`, AC-1 golden test | AC-1, AC-6 (client layer) |
| Phase 2b | S3 part 2 (`server+cli+docs+deploy`) | Wave 2 (after 2a) | [`phase-2b.md`](phase-2b.md) | planned | `MultiAccountRuntime`, pool leasing/pinning/failover/pre-first-byte SSE in `server.py`, `/v1/accounts`, `/healthz`, daemon refresh, `__main__.py`, server tests, README & `deploy/` files | AC-6, AC-7, AC-8, AC-9, AC-10, AC-11, AC-12 |
