# Phase 2b — Stream S3 (Part 2): Server Wiring, CLI, Integration Tests, Docs & Deploy

**Delivers:** `MultiAccountRuntime`, pool leasing/pinning/failover/pre-first-byte SSE in `gemini_web2api/server.py`, `/v1/accounts` & `/healthz`, daemon refresh thread, startup validation & banner in `gemini_web2api/__main__.py`, full integration test suite in `tests/test_multi_account_server.py`, README docs, and `deploy/` files.

**ACs Covered:** AC-6, AC-7, AC-8, AC-9, AC-10, AC-11, AC-12

## Global Constraints

- **Stdlib only:** Core + all tests pass with system `python3` 3.10 and NO third-party packages (`HAS_HTTPX` is `False`; AC-8 is tested by mocking `gemini_web2api.server.generate_stream`).
- **Gate command:** `python3 -m unittest discover -s tests`.
- **No network in tests:** Local `ThreadedServer(("127.0.0.1", 0), ...)` with injected fake `CookieSource` / `AccountSession` / mocked `generate` / `generate_stream` / `upload_image` or in-process fake Gemini HTTP server on `127.0.0.1:0`. Never run `research/probe_cdp_cookies.py`.
- **Never log cookie values:** Capture logs and verify no fake cookie secret appears in logs or `/v1/accounts` JSON.
- **Ownership (S3 only):** Phase 2b touches ONLY `gemini_web2api/server.py`, `gemini_web2api/__main__.py`, `tests/test_multi_account_server.py`, `config.example.json`, `README.md`, `deploy/config.multi.example.json`, `deploy/gemini2api.service`, `deploy/README.md`. Never edit S1/S2 files, `tools.py`, `models.py`, `pyproject.toml`, `requirements.txt`, or root `gemini_web2api.py` (D1).
- **Deploy files are written, NOT executed:** Never install packages, create host venvs, or run `systemctl`.
- **Lead decisions D4 & D5:**
  - **D4:** Rate/auth failure on a PINNED request never fails over; responds `503` `{"error":{"code":"no_account_available","message":...}}` (including account state). Unpinned fails over up to `max_failover` with `exclude`; `NoAccountAvailable` -> `503`; failover budget exhausted -> existing `502` upstream error shape.
  - **D5:** `AuthError` from `info()` or `UpstreamAuthError` -> one `info(force=True)` + one retry on the SAME account, then `lease.fail("auth")`. `EmailMismatch` -> `lease.fail("auth")` immediately.

---

## Task 2b.1: `MultiAccountRuntime`, Routes & Request Flow in `server.py`

- **Phase:** 2b (S3)
- **Depends on:** Phase 2a
- **Difficulty:** Hard
- **Files:**
  - Modify: `gemini_web2api/server.py`
  - Create: `tests/test_multi_account_server.py`

### Interfaces

```python
class MultiAccountRuntime:
    def __init__(
        self,
        pool: AccountPool,
        sessions: dict[str, AccountSession],   # keyed by account.email
        *,
        max_failover: int = 1,
        refresh_sec: float = 300.0,
        cookie_source_label: str = "cdp",
    ) -> None: ...

    @classmethod
    def from_config(cls, cfg: dict) -> "MultiAccountRuntime": ...
    def start_refresh_thread(self) -> None: ...   # daemon thread
    def refresh_once(self) -> None: ...           # deterministic single refresh pass
    def stop(self) -> None: ...                   # sets stop Event

class ThreadedServer(ThreadingMixIn, HTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    def __init__(self, server_address, RequestHandlerClass, *, runtime: MultiAccountRuntime | None = None): ...
```

Helper updates in `gemini_web2api/server.py`:
- `_upload_images(images: list, *, session=None) -> list`: forwards `session=session` to `upload_image(...)` when `session is not None`; lets `UpstreamAuthError` and `UpstreamRateLimited` propagate directly (do NOT wrap them in generic `RuntimeError` so the pool classifies them!).
- `GeminiHandler.send_json(self, data, status=200, extra_headers: dict | None = None)` and `_start_sse(self, extra_headers: dict | None = None)`: write `extra_headers` before `end_headers()`.

### Behavioral Contract

1. **Single-account mode (`getattr(self.server, "runtime", None) is None`):**
   - `GET /healthz` -> `200` `{"ok": true}` (no auth check).
   - `GET /v1/accounts` -> behind `_authorized()`; returns `404` `{"error": "not found"}`.
   - All POST handlers behave identically to today (all 18 existing tests in `tests/test_modular_sync.py` pass unchanged).
2. **Multi-account routes (`runtime is not None`):**
   - `GET /healthz` (NO `_authorized()` check): count `n = sum(1 for row in runtime.pool.snapshot() if row["status"] == "ok")`; return `200` `{"ok": True, "accounts_ok": n}` if `n >= 1` else `503` `{"ok": False, "accounts_ok": 0}`.
   - `GET /v1/accounts` (behind `_authorized()` check): return `200` `{"object": "list", "data": runtime.pool.snapshot()}`.
3. **Pin extraction (`_extract_pin(self, req: dict) -> str | None`):**
   - Pop `body_pin = req.pop("account", None)` BEFORE prompt building (`messages_to_prompt` / `google_contents_to_prompt`).
   - Fallback to `self.headers.get("X-Gemini-Account")`. Body wins when non-empty string. Return stripped string or `None`.
4. **Non-streaming & buffered execution (`_execute_pooled(self, pin, action)`):**
   - Used by `/v1/chat/completions` (non-stream & tool-call stream), `/v1/responses` (both non-stream and stream, since Responses buffers `generate()`), and `/v1beta/models/...:generateContent` (and tool-call `:streamGenerateContent`).
   - `action(sinfo, on_set_cookie)` uploads images with `session=sinfo` and calls `generate(..., session=sinfo, on_set_cookie=on_set_cookie)`.
   - Failover loop (`excluded = set()`, `attempts = 1 if pin else 1 + rt.max_failover`):
     - Acquire `with rt.pool.lease(pin=pin, exclude=frozenset(excluded)) as lease:`.
       - `ValueError as e` -> respond `400` `{"error": {"code": "invalid_request", "message": str(e)}}`, return `None`.
       - `NoAccountAvailable as e` -> respond `503` `{"error": {"code": "no_account_available", "message": str(e)}}`, return `None`.
     - Inside lease: run `sinfo = sess.info()` then `action(sinfo, sess.merge_set_cookies)`.
     - Catch `EmailMismatch as e` (D5): `lease.fail("auth", str(e))`; `excluded.add(email)`; if `pin`: respond `503` `no_account_available` (D4) with state, return `None`; else continue failover loop.
     - Catch `(AuthError, UpstreamAuthError) as e` (D5): retry ONCE on same account (`sinfo = sess.info(force=True)`, then `action(sinfo, sess.merge_set_cookies)`):
       - If retry raises `(EmailMismatch, AuthError, UpstreamAuthError) as e2`: `lease.fail("auth", str(e2))`; `excluded.add(email)`; if `pin`: respond `503` `no_account_available` (D4); else continue.
       - If retry raises `UpstreamRateLimited as e2`: `lease.fail("rate", str(e2))`; `excluded.add(email)`; if `pin`: respond `503` `no_account_available` (D4); else continue.
       - If retry raises other `Exception as e2`: `lease.fail("upstream", str(e2))`; respond `502` `{"error": {"message": f"upstream error: {e2}"}}`.
     - Catch `UpstreamRateLimited as e`: `lease.fail("rate", str(e))`; `excluded.add(email)`; if `pin`: respond `503` `no_account_available` (D4); else continue.
     - Catch other `Exception as e`: `lease.fail("upstream", str(e))`; respond `502` `{"error": {"message": f"upstream error: {e}"}}`.
   - If loop finishes without success (failover budget exhausted): respond `502` `{"error": {"message": f"upstream error: {last_err}"}}`.
   - On success: return `(result, account_email)` and pass `extra_headers={"X-Gemini-Account": account_email}` to `send_json` / `_start_sse`.
5. **Pre-first-byte streaming (`_stream_pooled(self, pin, make_stream, emit_stream)` — AC-8):**
   - Used by `/v1/chat/completions` (`stream=True` without tools) and `:streamGenerateContent` (`stream=True` without tools) when `runtime is not None`.
   - Inside the same lease + D4/D5 retry/failover loop:
     1. Obtain `sinfo = sess.info()`, upload images with `session=sinfo`, create `gen = make_stream(sinfo, sess.merge_set_cookies)`.
     2. Pull the first delta via `first_delta = next(gen, _STREAM_DONE)` **BEFORE** calling `self._start_sse(...)`!
     3. Any failure at step 1 or 2 happens before a single byte is written -> handled by the exact D4/D5 same-account-auth-retry / unpinned-failover / pinned-503 logic!
     4. Once `first_delta` is obtained (or `_STREAM_DONE`): call `self._start_sse(extra_headers={"X-Gemini-Account": email})`, then invoke `emit_stream(first_delta, gen)` which writes the initial SSE chunk(s) and consumes the rest of `gen`.
     5. If an exception is raised AFTER `_start_sse(...)`: record `lease.fail("rate"|"auth"|"upstream", str(e))` appropriately, call `log(f"Stream error: {e}")`, and return immediately — NO retry, NO failover.
6. **Background daemon refresh thread (`MultiAccountRuntime.refresh_once`):**
   - For each `email, sess` in `self.sessions.items()`:
     - Snapshot current status for `email`.
     - Try `sess.info(force=True)`:
       - On success: if current status == `"invalid"`, call `self.pool.mark_ok(email)` (do NOT clear an active `"cooldown"`).
     - Except `EmailMismatch as e`: `self.pool.mark_invalid(email, str(e))`.
     - Except `Exception as e`: log warning (never cookie values); never raise out of thread.

### TDD Steps

1. **Write failing integration tests first** in `tests/test_multi_account_server.py` covering AC-6, AC-7, AC-8, AC-9, AC-10:
   - **AC-6 (real client-layer wiring via in-process fake Gemini or `urlopen` spy):**
     - `test_chat_uses_leased_account_u_index_headers_xsrf_bl_and_sets_response_header`: send `/v1/chat/completions` -> assert outgoing StreamGenerate request uses `/u/4/`, `X-Goog-AuthUser: 4`, `bl=<session.bl>`, `at=<session.xsrf>`, `Cookie: <session.cookie_header>`, and HTTP response has `X-Gemini-Account: a@gmail.com`.
     - `test_pin_body_beats_header_and_is_stripped_before_prompt_and_unknown_pin_400`: test `account` body vs `X-Gemini-Account` header, verify `"account"` absent from prompt, verify unknown and forbidden (`blocked-demo@gmail.com`) pins return `400` with `code == "invalid_request"`.
     - `test_responses_and_google_generate_work_in_multi_account_mode`: verify `/v1/responses` and `/v1beta/models/gemini-3.6-flash:generateContent` both lease accounts and return `X-Gemini-Account`.
   - **AC-7 (429 failover + pinned 503 + D5 auth retry):**
     - `test_429_unpinned_fails_over_to_b_and_puts_a_in_cooldown`: fake Gemini raises `UpstreamRateLimited("429")` for A, succeeds for B -> `200`, `X-Gemini-Account: b@...`, `GET /v1/accounts` shows A `status == "cooldown"`.
     - `test_429_pinned_to_a_returns_503_and_never_calls_b`: pin A -> `503`, `error.code == "no_account_available"`, B call count == `0`.
     - `test_auth_error_retries_once_forced_on_same_account_then_fails_over`: A fails once with `UpstreamAuthError`, succeeds on forced refresh -> stays on A (`200`); second test where A fails twice -> A marked `"invalid"`, fails over to B (`200`).
     - `test_email_mismatch_marks_invalid_at_once_without_same_account_retry`: A's `info()` raises `EmailMismatch` -> `info` called once for A (no `force=True` retry), A marked `"invalid"`, fails over to B.
   - **AC-8 (streaming pre- vs post-first-byte without `httpx`):**
     - Mock `gemini_web2api.server.generate_stream` at server level:
       - `test_stream_failure_before_first_byte_fails_over`: A's generator immediately raises `UpstreamRateLimited("429")` before any `yield`; B yields `["hel", "lo"]` -> client gets `200`, `X-Gemini-Account: b@...`, SSE chunks `role`, `hel`, `lo`, `[DONE]`, A in cooldown.
       - `test_stream_failure_after_first_byte_not_retried`: A's generator yields `"part1"` then raises `UpstreamRateLimited("429")` -> client gets `200`, `X-Gemini-Account: a@...`, SSE contains `"part1"` and does NOT end with `[DONE]`, B is NEVER called.
   - **AC-9 (tool calling in multi-account mode):**
     - `test_tool_calling_non_stream_and_stream_in_multi_account_mode`: fake Gemini replies with ```` ```tool_call\n{"name": "get_weather", "arguments": {"city": "Hanoi"}}\n``` ````; send `/v1/chat/completions` with `tools=[...]` for both `stream=False` and `stream=True` -> assert `tool_calls[0]["function"]["name"] == "get_weather"`, `finish_reason == "tool_calls"`, and `X-Gemini-Account` header present.
   - **AC-10 (`/healthz`, `/v1/accounts`, auth, no cookie leaks, refresh recovery):**
     - `test_healthz_and_accounts_single_vs_multi_mode`: single-account mode `/healthz` -> `200 {"ok": true}`, `/v1/accounts` -> `404`; multi-account mode `/v1/accounts` requires API key (`401` without, `200` with Bearer key), never contains fake cookie values; `/healthz` needs NO API key (`200 {"ok": true, "accounts_ok": 2}`), returns `503 {"ok": false, "accounts_ok": 0}` when all accounts are cooldown/invalid.
     - `test_refresh_once_recovers_invalid_account_but_preserves_cooldown`: mark A invalid and B cooldown; `refresh_once()` succeeds for both -> A becomes `"ok"`, B stays `"cooldown"`. If `info(force=True)` raises `EmailMismatch`, A stays `"invalid"` with that reason.

   Run: `python3 -m unittest tests/test_multi_account_server.py` -> expect failure before implementation.

2. **Implement** `MultiAccountRuntime`, `ThreadedServer(runtime=...)`, routes, and pooled handlers in `gemini_web2api/server.py`.
3. **Verify:** `python3 -m unittest discover -s tests` -> all existing + new tests pass.

---

## Task 2b.2: Startup Wiring & Banner in `__main__.py`

- **Phase:** 2b (S3)
- **Depends on:** Task 2b.1
- **Difficulty:** Easy
- **Files:**
  - Modify: `gemini_web2api/__main__.py`
  - Modify: `tests/test_multi_account_server.py`

### Behavioral Contract

- After loading config and applying CLI flags in `main()`:
  - Call `validate_multi_account_config(CONFIG)`: if `ValueError` is raised, print the error message to `sys.stderr` and `sys.exit(1)`.
  - If `CONFIG.get("accounts")` is set:
    - Build `runtime = MultiAccountRuntime.from_config(CONFIG)` and call `runtime.start_refresh_thread()`.
    - Pass `runtime=runtime` to `ThreadedServer((CONFIG["host"], port), GeminiHandler, runtime=runtime)`.
    - Print multi-account banner lines showing the configured accounts (`email (/u/N)` for each, NEVER cookies) and the cookie source (`cdp (<cdp_url>)` or `file (<cookie_file>)`).
    - On `KeyboardInterrupt`: call `runtime.stop()` before `server.shutdown()`.
  - If `CONFIG.get("accounts")` is unset: identical single-account startup and banner as today.

### TDD Steps

1. **Add tests** in `tests/test_multi_account_server.py` (`MainStartupTests`):
   - `test_main_exits_nonzero_on_invalid_or_forbidden_accounts`: pass config file with `blocked-demo@gmail.com:0` -> `SystemExit` with non-zero code and error message on stderr.
   - `test_main_prints_accounts_and_cookie_source_never_cookies`: patch `ThreadedServer.serve_forever` to return immediately, pass valid multi-account config -> capture stdout, assert account emails and `/u/N` and `cdp` appear, no cookie strings appear.
2. **Implement** updates in `gemini_web2api/__main__.py`.
3. **Verify:** `python3 -m unittest discover -s tests` -> pass.

---

## Task 2b.3: Documentation & Deploy Artifacts (AC-11, AC-12)

- **Phase:** 2b (S3)
- **Depends on:** Task 2b.2
- **Difficulty:** Easy
- **Files:**
  - Modify: `README.md`
  - Create: `deploy/config.multi.example.json`
  - Create: `deploy/gemini2api.service`
  - Create: `deploy/README.md`
  - Modify: `tests/test_multi_account_server.py`

### Deliverables (exact values from spec)

1. **`deploy/config.multi.example.json`** (valid JSON, NO comments):
   - `"port": 18630`, `"host": "0.0.0.0"`, `"temporary_chats": true`, `"api_keys": ["CHANGE_ME"]`, `"cookie_source": "cdp"`, `"cdp_url": "http://127.0.0.1:19222"`, `"account_max_concurrency": 2`, `"account_cooldown_sec": 60`, `"cookie_refresh_sec": 300`, `"acquire_timeout_sec": 120`, `"max_failover": 1`,
   - `"accounts"`: `["demo-a@gmail.com:4", "demo-b@gmail.com:2", "demo-c@gmail.com:6", "demo-d@gmail.com:8"]`.
2. **`deploy/gemini2api.service`** (systemd `--user` unit, NOT executed):
   - `[Unit]` with `Description=gemini-web2api multi-account proxy`, `After=brave-cdp-tunnel.service`, `Wants=brave-cdp-tunnel.service`.
   - `[Service]` with `ExecStart=<venv>/bin/python -m gemini_web2api --config %h/.config/gemini-web2api/config.json`, `Restart=always`, `RestartSec=5`.
   - `[Install]` with `WantedBy=default.target`.
3. **`deploy/README.md`**: marked **"owner runs this"** with step-by-step install checklist: create venv + install `httpx` and `websockets`, copy `deploy/config.multi.example.json` to `~/.config/gemini-web2api/config.json`, `chmod 0600`, replace `CHANGE_ME` and `<venv>`, install unit to `~/.config/systemd/user/gemini2api.service`, run `systemctl --user daemon-reload && systemctl --user enable --now gemini2api.service`.
4. **`README.md`**: add section `## Multi-account mode (Brave CDP)` documenting:
   - All new config keys & pointer to `deploy/config.multi.example.json`.
   - Safety rules (read-only `Storage.getCookies`, never writes to Brave, never rotates cookies, never writes cookies to disk, never logs cookie values).
   - Pinning (`"account"` JSON field or `X-Gemini-Account` header; body wins) and response header `X-Gemini-Account`.
   - Health/status endpoints (`GET /v1/accounts`, `GET /healthz`) and error codes (`503 no_account_available`, `400 invalid_request`).

### TDD Steps

1. **Add AC-11 test** in `tests/test_multi_account_server.py` (`DeployFilesTests`):
   - Load `deploy/config.multi.example.json`, assert `port == 18630`, `host == "0.0.0.0"`, `temporary_chats is True`, `api_keys == ["CHANGE_ME"]`, `cookie_source == "cdp"`, and `parse_accounts(cfg["accounts"])` returns the 4 exact `Account`s (`u=4, 2, 6, 8`).
   - Read `deploy/gemini2api.service`, assert it contains `After=brave-cdp-tunnel.service`, `Wants=brave-cdp-tunnel.service`, `Restart=always`, `RestartSec=5`, `-m gemini_web2api --config %h/.config/gemini-web2api/config.json`.
   - Assert `deploy/README.md` exists and contains `"owner runs this"`.
2. **Create/update** the 4 doc/deploy files.
3. **Run final AC-12 gate:**
   ```bash
   python3 -m unittest discover -s tests
   ```
   Expected: ALL tests pass with system `python3` 3.10 and NO third-party packages; `git status` clean except S3-owned files; root `gemini_web2api.py` untouched.
