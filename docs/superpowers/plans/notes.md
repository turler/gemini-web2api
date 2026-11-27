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


---

# Research Notes — Dynamic Model Catalog (g2a-models)

Captured from worktree `swarm/g2a-models/plan` (base commit `b8806c2`).
Baseline gate: `env -i PATH=/usr/bin:/bin HOME=/nonexistent /usr/bin/python3 -m unittest discover -s tests` -> **97 tests OK** (2.3s, system Python 3.10, stdlib only; `httpx` and `websockets` NOT installed).

## Go Reference Fetch Note

- The sandboxed environment has no direct network access to `raw.githubusercontent.com` (and `search_web` did not index the raw Go source files of commit `0b172b2`).
- Every RPC index, capacity priority row, header slot, payload index, thinking level enum, naming rule, resolution priority, and Go test intent is carried verbatim in `docs/specs/2026-11-27-dynamic-model-catalog.md` and `docs/research/2026-11-27-dynamic-model-catalog.md`, verified against the real recorded fixture `tests/fixtures/otAQ7b_answer.txt`.

## In-Scope Code Verified (file:line)

- `gemini_web2api/session.py` (185 lines)
  - `SessionInfo` dataclass (L32-39): `account`, `cookie_header`, `xsrf`, `bl`, `sapisid`, `fetched_at`.
  - `_XSRF_RE` (L23), `_BL_RE` (L24), `_GMAIL_RE` (L25) — add `_SID_RE = re.compile(r'"FdrFJe":"([^"]+)"')`.
  - `AccountSession.__init__` (L92-107): generate `self._gen_id = str(uuid.uuid4()).upper()` once per `AccountSession` and pass it into `SessionInfo(..., sid=sid, gen_id=self._gen_id)` in `_fetch_once` (L145-152) so `gen_id` persists across refreshes.
  - Existing callers constructing `SessionInfo` without `sid`/`gen_id`:
    - `tests/test_multi_account_server.py:49`
    - `tests/test_modular_sync.py:630`, `876`
    - Therefore `sid: str | None = None` and `gen_id: str = field(default_factory=lambda: str(uuid.uuid4()).upper())` MUST have defaults on `SessionInfo`.
- `gemini_web2api/gemini.py` (413 lines)
  - `_build_headers(session=None)` (L135-157), `_build_payload(prompt, model_id, think_mode, file_refs=None, extra_fields=None, *, session=None)` (L170-209), `generate(...)` (L270-325), `generate_stream(...)` (L328-413).
  - `_get_ssl_ctx()` (L77-81), `_get_httpx_client()` (L84-90), `HAS_HTTPX` (L13-18).
  - **Gotcha 1 (existing test in `tests/test_modular_sync.py:762-770`)**: `test_generate_stream_fallback_forwards_session_and_callback` asserts `gen.assert_called_once_with("hi", 1, 4, None, None, session=sess, on_set_cookie=cb)`. Therefore `generate_stream` fallback (`if not HAS_HTTPX:`) MUST only pass `route=route` when `route is not None`!
  - **Gotcha 2 (retry request UUID)**: Today `body = _build_payload(...)` and `headers = _build_headers(...)` are built once before the `for attempt in range(attempts):` loop in both `generate` (L281-292) and `generate_stream` (L353-365). When `route is not None`, each retry attempt MUST generate a fresh uppercase UUID4 `request_id` and rebuild `body` and `headers` inside the loop so `x-goog-ext-525005358-jspb[0] == inner[59]` differs across attempts.
- `gemini_web2api/models.py` (68 lines)
  - `MODELS` (L6-43) — 9 hard-coded entries (8 old names + `gemini-auto`).
  - `resolve_model(model_name, default="gemini-3.6-flash")` (L46-68) — kept untouched for static and single-account modes.
- `gemini_web2api/config.py` (97 lines)
  - `DEFAULT_CONFIG` (L8-32), `CONFIG` (L34), `validate_multi_account_config(cfg, *, warn=None)` (L42-81), `load_config(path=None)` (L84-89).
  - Add `"model_catalog": "dynamic"` and `"model_catalog_ttl_sec": 900` to `DEFAULT_CONFIG`; keep `"default_model": "gemini-3.6-flash"` for single-account/static compatibility.
- `gemini_web2api/server.py` (1123 lines)
  - `MultiAccountRuntime` (L29-119): `__init__` (L32), `from_config` (L50), `_refresh_loop` (L85), `start_refresh_thread` (L90), `refresh_once` (L101), `stop` (L116).
  - `_execute_pooled` (L212-302), `_stream_pooled` (L304-412).
  - `do_GET` (L472-508): `/healthz` (L476), `/v1/accounts` (L486), `/v1/models` (L491), `/v1beta/models` (L497), `/` (L503).
  - `_handle_chat` (L537-692), `_handle_responses` (L696-939), `_handle_google_generate` (L943-1114).
  - **Gotcha 3 (existing tests in `tests/test_multi_account_server.py`)**: `_make_two_account_runtime` (L109-129) constructs `MultiAccountRuntime(pool, sessions, ...)` directly without `catalogs`, sends `"model": "gemini-3.6-flash"`, and mocks `server.generate` / `server.generate_stream` WITHOUT a `route=` parameter. Therefore:
    1. `MultiAccountRuntime.__init__` defaults `catalogs: AccountCatalogs | None = None` (static mode when `catalogs is None`).
    2. `MultiAccountRuntime.from_config` creates `AccountCatalogs` when `cfg.get("model_catalog", "dynamic") == "dynamic"`.
    3. `server.py` only passes `route=route` to `generate`/`generate_stream` when `rt is not None and rt.catalogs is not None` (dynamic mode).
    4. All 97 existing tests stay green without touching `tests/test_multi_account_server.py`.
  - **Gotcha 4 (`__main__.py` ownership)**: `gemini_web2api/__main__.py` is NOT owned by S2. To satisfy "at start and in `refresh_once` it refreshes each account's catalog" without editing `__main__.py`, `_refresh_loop` runs an initial `self.refresh_once()` immediately before entering `while not self._stop_event.wait(interval):` when `self.catalogs is not None` (and `test_main_prints_accounts_and_cookie_source_never_cookies` still passes cleanly because `refresh_once` catches connection-refused errors in <5ms).
  - **Gotcha 5 (public repo `@gmail.com` hygiene, AC-9)**: `session._GMAIL_RE` matches `@gmail.com` in production, so new unit tests exercising `AccountSession` (in `tests/test_routing.py`) should patch `gemini_web2api.session._GMAIL_RE` to match `@example.com` so no new `@gmail.com` literal is committed anywhere.

## Fixture Verification (`tests/fixtures/otAQ7b_answer.txt`)

Inspected directly with `/usr/bin/python3`:
- Outer frame: `[["wrb.fr", "otAQ7b", "<json>", null, null, null, "generic"]]`, `record[5]` is `None`.
- `status` list length: 25. `status[14]` is `None`.
- `status[16]` (tier flags): `[8, 0, 38]`.
- `status[17]` (capability flags): 125 ints, none of `{115, 106, 19}`.
- Capacity by Go `geminiAccountCapacity`: tier `8` -> `(capacity=2, capacity_field=12)`.
- `status[15]` has 4 entries (length 20 each):
  1. `[0]='8c46e95b1a07cecc'`, `[1]='Auto'`, `[10]='Auto'`, `[11]='Auto'`, `[17]=6`, `[9]=1`, `[19]='Auto'`
  2. `[0]='56fdd199312815e2'`, `[1]='4 Hydrogen'`, `[10]='4 Hydrogen'`, `[11]='Everyday help'`, `[17]=1`, `[9]=20`, `[19]='4 Hydrogen'`
  3. `[0]='e6fa609c3fa255c0'`, `[1]='Neon'`, `[10]='Neon'`, `[11]='Deeper analysis'`, `[17]=3`, `[9]=4`, `[19]='4 Neon'`
  4. `[0]='95a4c0abcba24364'`, `[1]='Carbon'`, `[10]='Carbon'`, `[11]='Code & complex work'`, `[17]=8`, `[9]=44`, `[19]='4 Carbon'`

## Decisions (Plan Author)

- **ADR-001 (Session rejection signal across frozen boundary):** `catalog.py` defines `class CatalogError(RuntimeError): session_rejected = False` and `class CatalogSessionError(CatalogError): session_rejected = True` (raised on non-zero `record[5][0]` or HTTP 401/403 or `accounts.google.com` redirect). `server.py` inspects `getattr(exc, "session_rejected", False)` so S2 works identically against `_catalog_stub.py` and real `catalog.py` without adding unrequested imports to the frozen interface.
- **ADR-002 (Model-missing failover does not burn upstream failover budget or penalize account):** In dynamic mode, when an unpinned request leases an account whose catalog lacks the requested model, the server releases the lease WITHOUT calling `lease.fail(...)`, adds the account to `excluded`, and continues to try remaining accounts (bounded by `len(rt.sessions)` skips) without consuming `rt.max_failover`.
- **ADR-003 (`default_model` in dynamic vs static mode):** `DEFAULT_CONFIG["default_model"]` remains `"gemini-3.6-flash"` for static/single-account compatibility. `load_config` records explicitly configured keys in `_EXPLICIT_CONFIG_KEYS`. `MultiAccountRuntime.from_config` selects `"gemini-auto"` in dynamic mode unless `default_model` was explicitly configured (in which case that configured name is used, logged at `refresh_once` if missing from union, and returns 400 at request time).

## Decisions (Stream s1-catalog)

- **ADR-101 (Pinned alias tuple ordering & slug trim):** `catalog._build_aliases` follows the plan's pinned fixture table (ordered deduplicated lowercased tuple excluding `canonical`: `model_id`, `category`/slug/prefixed, `display`/slug/prefixed, versioned `gemini-<version>-<slug(category)>`) rather than a sorted set containing `canonical`. Because `resolve` checks canonical name and `model_id` in Pass 1 before checking `aliases` in Pass 2, excluding `canonical` from `aliases` has identical resolution semantics (and colliding canonical names get suffixed with `-{id[:8]}`, keeping the unsuffixed base in `aliases` so ambiguous queries still reject). `_slug` trims `'-'` only (matching Go `geminiModelNames`).


---

# Research Notes — Go Tool Bridge (g2a-toolbridge)

Captured from worktree `swarm/g2a-toolbridge/plan` (base commit `eb35020`).
Baseline gate: `env -i PATH=/usr/bin:/bin HOME=/nonexistent /usr/bin/python3 -m unittest discover -s tests` -> **145 tests OK** (2.55s, system Python, stdlib only; `httpx`/`websockets` not installed).

## In-Scope Files & Symbols Verified (file:line)

- `gemini_web2api/tools.py` (344 lines)
  - Keep untouched (image helpers): `MAX_IMAGE_B64_SIZE` (L10), `_compress_b64_if_needed` (L13-33), `_decode_data_url` (L56-68), `_image_from_url` (L71-76), `_image_from_part` (L79-101).
  - Keep non-tool behavior byte-identical: `messages_to_prompt` (L104-168; keep signature `(messages, tools=None, tool_choice=None)` and L132-168 message formatting; remove unused old `# Tool Use` block L112-130), `google_contents_to_prompt` (L236-304; keep `systemInstruction` + `contents` non-tool formatting; remove unused old `build_tool_prompt` path L244-270).
  - Remove unused old tool helpers: `_build_tool_choice_instruction` (L36-53), `parse_tool_calls` (L171-194), `build_tool_prompt` (L200-216), `_google_tool_choice_instruction` (L219-233), `parse_google_function_calls` (L307-344), unused `import uuid` (L4).
  - Grep confirmed ZERO other callers in `gemini_web2api/` or `tests/` outside `server.py:23` and `tests/test_modular_sync.py:28,403`.
- `gemini_web2api/server.py` (1650 lines)
  - Import line: L23 (`from .tools import messages_to_prompt, parse_tool_calls, google_contents_to_prompt, parse_google_function_calls`).
  - Pooled execution: `_execute_pooled` (L346-493) — returns `(result, email, canonical_name)` in dynamic mode, `(result, email)` in static mode, or `None` after sending 400/502/503 HTTP response; `_stream_pooled` (L495-660).
  - `_handle_chat` (L828-1080): tools check L859-861; streaming bypass when no tools or `tool_choice == "none"` at L871 (pooled) and L1019 (single-account); tool parsing L1057-1063; buffered stream emission L1065-1071 (currently emits a single chunk with `finish_reason` — must change per AC-9 to per-call delta chunk + final `finish_reason: "tool_calls"` chunk + `[DONE]`).
  - `_handle_responses` (L1083-1370): input conversion L1114-1152 (`function_call_output` already sets `tool_call_id`; add top-level `type == "function_call"` handling); tool normalization L1153-1158; parse L1215-1217; output items L1221-1228 (`function_call` items); SSE events L1230-1365 (already handles `function_call` items cleanly).
  - `_handle_google_generate` (L1373-1642): toolConfig check L1404-1407; non-tool streaming L1417/L1567; parse & `functionCall` response parts L1607-1619.
- Existing tests touching old tool format (ONLY 2 locations across all 145 tests):
  - `tests/test_multi_account_server.py:516-569` (`test_tool_calling_non_stream_and_stream_in_multi_account_mode`): L519 uses old ```` ```tool_call ```` reply; L567 asserts single-chunk `chunks[0]["choices"][0]["finish_reason"] == "tool_calls"` (update to bridge JSON reply and multi-chunk delta + final `chunks[-1]` `finish_reason == "tool_calls"`).
  - `tests/test_modular_sync.py:403-458` (`test_responses_function_call_stream_has_complete_event_sequence`): L403 mocks `gemini_web2api.server.parse_tool_calls` (update to remove `parse_tool_calls` patch and return a bridge JSON reply from `server.generate`).
- Existing non-tool prompt tests (MUST stay untouched & passing):
  - `tests/test_modular_sync.py:88-155` (`MessageParsingTests` for `messages_to_prompt` and `google_contents_to_prompt` image extraction).
- `README.md` (384 lines): existing `## Tool Calling` section at L313-328 (just a 14-line SDK snippet — expand with bridge behavior, retries, 502 meaning, history format).
- Reference Python prototype in repo: `docs/research/scripts/tool_bridge_ab.py` (236 lines) — confirms verbatim Go prompt wording and utility logic.

## Captured Non-Tool Golden Prompts on `main` (`eb35020`, for AC-10)

- Chat (`system` + `user` + `assistant` + `user`): `'[System instruction]: Be concise.\n\nHello\n\n[Assistant]: Hi there!\n\nHow are you?'`
- Responses (`instructions` + `input`): `'[System instruction]: Follow rules.\n\nSummarize.'`
- Google (`systemInstruction` + `user`/`model`/`user`): `'You are helpful.\n\nHi\n\n[Assistant]: Hello!\n\nBye'`
- Google (`tools` + `toolConfig.functionCallingConfig.mode = "NONE"`): `'Sys.\n\nHi'`
