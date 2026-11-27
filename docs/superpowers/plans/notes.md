# Research Notes — Multi-Account Pool (gw2a-pool)

Captured from worktree `swarm/gw2a-pool/plan` (base commit `6f8a702`).
Baseline gate: `python3 -m unittest discover -s tests` -> 18 tests OK (Python 3.10.12, stdlib only; `httpx` and `websockets` NOT installed).

## In-Scope Files & Symbols

- `gemini_web2api/config.py` (38 lines)
  - `DEFAULT_CONFIG` (L5-20): `port`, `host`, `retry_attempts`, `retry_delay_sec`, `request_timeout_sec`, `gemini_bl`, `auth_user`, `xsrf_token`, `default_model`, `log_requests`, `cookie_file`, `proxy`, `api_keys`, `temporary_chats`.
  - `CONFIG = dict(DEFAULT_CONFIG)` (L22), `load_config(path=None)` (L25-30), `find_config()` (L33-38).
- `gemini_web2api/gemini.py` (280 lines)
  - `HAS_HTTPX` (L12-16) — `False` in gate env.
  - `_cookie_cache` (L21), `load_cookie()` (L48-71) — reads JSON `{"cookie","sapisid"}` or plain `k=v; ...` with mtime cache.
  - `make_sapisidhash(sapisid)` (L74-77).
  - `_account_prefix()` (L80-85) — reads `CONFIG["auth_user"]`.
  - `_build_headers()` (L88-104) — sets `Content-Type`, `Origin`, `Referer`, `X-Same-Domain`, `User-Agent`, optional `X-Goog-AuthUser`, `Cookie`, `Authorization`.
  - `_apply_chat_persistence_flags(inner)` (L107-114).
  - `_build_payload(prompt, model_id, think_mode, file_refs=None, extra_fields=None)` (L117-147) — sets `f.req` and optional `at` from `CONFIG["xsrf_token"]`.
  - `_get_url()` (L150-157) — uses `_account_prefix()` and `CONFIG["gemini_bl"]`.
  - `extract_response_text(raw)` (L192-202) — raises `RuntimeError` on `BardErrorInfo [code]`.
  - `generate(...)` (L205-232) — urllib POST with retry loop (`CONFIG["retry_attempts"]`).
  - `generate_stream(...)` (L235-280) — if `not HAS_HTTPX`, falls back to `generate()`; else `httpx` stream with retry loop & `emitted_raw_text` dedupe.
- `gemini_web2api/multimodal.py` (175 lines)
  - `_get_page_tokens()` (L15-49) — GET `https://gemini.google.com/app` with `load_cookie()`.
  - `_page_tokens_cache` (L52), `_cached_page_tokens()` (L55-60) — global 600s cache (must become per-session when `session` is given).
  - `upload_image(image_bytes, filename="image.png", mime_type="image/png")` (L88-152) — Scotty 2-step upload to `https://content-push.googleapis.com/upload/`.
- `gemini_web2api/server.py` (596 lines)
  - `_upload_images(images)` (L23-43) — calls `fetch_image_bytes`, `detect_image_mime`, `upload_image`.
  - `GeminiHandler` (L46-592):
    - `send_json(data, status=200)` (L51-58), `_start_sse()` (L60-65).
    - `_authorized()` (L99-116) — checks `Authorization: Bearer`, `x-api-key`, `x-goog-api-key`, `?key=`.
    - `do_GET()` (L125-147) — gates `/v1*` with `_authorized()`; routes `/v1/models`, `/v1beta/models`, `/`.
    - `do_POST()` (L149-172) — gates `/v1*` with `_authorized()`; routes `/v1/chat/completions`, `/v1/responses`, `:streamGenerateContent`, `:generateContent`.
    - `_handle_chat` (L176-262) — NOTE: currently calls `_start_sse()` + writes role chunk BEFORE `generate_stream(...)` (L204-218). Must pull first delta before `_start_sse()` in multi-account mode to support AC-8 pre-first-byte failover!
    - `_handle_responses` (L266-486) — always uses `generate(...)` then emits JSON or SSE events.
    - `_handle_google_generate` (L490-591) — NOTE: same as `_handle_chat`, calls `_start_sse()` before `generate_stream(...)` (L519-521).
  - `ThreadedServer(ThreadingMixIn, HTTPServer)` (L594-596).
- `gemini_web2api/__main__.py` (51 lines)
  - `main()` (L12-48) — parses CLI args, loads config, constructs `ThreadedServer`, prints startup banner.
- `gemini_web2api/tools.py` (344 lines) — read-only (not owned by any stream).
  - OpenAI tool bridge expects Gemini reply containing ```` ```tool_call\n{"name": "...", "arguments": {...}}\n``` ```` (parsed by `parse_tool_calls`, L171-194).
- `tests/test_modular_sync.py` (445 lines)
  - 18 existing tests. `StreamingEndpointTests` starts `ThreadedServer(("127.0.0.1", 0), GeminiHandler)` and mocks `gemini_web2api.server.generate`, `generate_stream`, `upload_image`, `fetch_image_bytes`, `parse_tool_calls`.

## Key Design Notes & Edge Cases

1. **Fake-clock safety in `AccountPool.lease()`**: `threading.Condition.wait(timeout)` uses wall clock, not injected `clock`. If all accounts are `invalid` or `cooldown` (zero `ok` accounts), raise `NoAccountAvailable` immediately; when waiting for busy `ok` accounts, guard timeout with both logical deadline (`clock() + timeout`) and wall deadline (`time.monotonic() + timeout`) so tests with frozen fake clocks never hang.
2. **LRU tie-breaking under frozen clock**: Track a monotonic integer sequence `_lease_seq` per lease grant plus config index `(in_flight, last_lease_seq, idx)` so ties break deterministically even when `clock()` returns identical values.
3. **S1/S2 independence (D2)**: `session.py` imports `Account` only under `if TYPE_CHECKING:`; `AuthError` is defined in `cookiesrc.py` and re-exported by `session.py` (with `EmailMismatch(AuthError)` in `session.py`) so both modules share one exception class with no circular import.
4. **Upstream exception hierarchy (S3)**: `UpstreamError(RuntimeError)`, `UpstreamAuthError(UpstreamError)`, `UpstreamRateLimited(UpstreamError)` keep backward compatibility with `RuntimeError` callers while enabling clean classification and non-retry in `gemini.py`.
5. **Streaming AC-8 without `httpx`**: Since `HAS_HTTPX` is `False` in the gate env, test AC-8 at the server level by mocking `gemini_web2api.server.generate_stream` with generators that fail before yield (verifying failover) and after yielding one chunk (verifying no retry and existing error path).
6. **Background refresh & cooldown**: Background refresh thread calls `pool.mark_ok(email)` ONLY when the account's current status is `"invalid"` (never clearing an active rate-limit `"cooldown"`).
7. **Legacy file out of scope (D1)**: Root `gemini_web2api.py` is never modified.
