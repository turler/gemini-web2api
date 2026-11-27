# Go Tool Bridge Implementation Plan (`g2a-toolbridge`)

> **Status:** Skeleton committed — Phase 1 (S1 + S2) and Phase 2 (S2 finalization) sections follow in subsequent commits.

**Goal:** Replace the legacy ```` ```tool_call ```` / ```` ```function_call ```` prompting and regex parsing in `gemini-web2api` with a faithful Python port of the Go "tool bridge" (`ntthanh2603/gemini-web-to-api` commit `0b172b2`) across OpenAI Chat Completions (`/v1/chat/completions`), the Responses API (`/v1/responses`), and the Google native API (`/v1beta/models/{model}:generateContent` / `:streamGenerateContent`): third-person agent framing, one ```` ```json ```` code fence, rules repeated after the conversation, lenient parsing with auto-link stripping and JSON repair, recursive required-argument validation, up to 3 retry attempts on the same leased account with failure explanations, and HTTP `502` instead of fabricated or leaked tool calls. Requests without tools remain byte-identical to `main`. Stdlib only; zero new dependencies.

**Master Spec:** [`/home/minhdc/dsh-swarm-runs/g2a-toolbridge/master-spec.md`](/home/minhdc/dsh-swarm-runs/g2a-toolbridge/master-spec.md) (source of truth; AC-1..AC-12)  
**Research Doc:** [`docs/research/2026-11-27-tool-bridge.md`](../../research/2026-11-27-tool-bridge.md) (live A/B 10/15 vs 15/15)  
**Research Notes:** [`docs/superpowers/plans/notes.md`](notes.md)  
**Streams Spec:** [`/home/minhdc/dsh-swarm-runs/g2a-toolbridge/streams.md`](/home/minhdc/dsh-swarm-runs/g2a-toolbridge/streams.md)

---

## Architecture Overview

```text
           ┌──────────────────────────────────────────────────────────┐
           │ HTTP Clients                                             │
           │  - POST /v1/chat/completions (stream=false|true)         │
           │  - POST /v1/responses        (stream=false|true)         │
           │  - POST /v1beta/models/{m}:(stream)generateContent       │
           └────────────────────────────┬─────────────────────────────┘
                                        │
                  tools absent or       │       tools enabled
                  mode == "none"        │       (mode != "none")
                 ┌──────────────────────┴───────────────────────┐
                 ▼                                              ▼
 ┌───────────────────────────────┐      ┌──────────────────────────────────────────┐
 │ Legacy Non-Tool Path [S2]     │      │ Tool Bridge Path [S2 server.py]          │
 │ - tools.messages_to_prompt    │      │ - _run_tool_bridge() shared helper       │
 │ - tools.google_contents_to_   │      │ - Attempt 1: _execute_pooled(pin)        │
 │   prompt                      │      │   (normal lease/route/failover)          │
 │ - Byte-identical to main      │      │ - Attempts 2..3: _execute_pooled(        │
 │   (AC-10 golden tests)        │      │   pin=chosen_account) (same acct/route)  │
 └───────────────────────────────┘      │ - InvalidToolCall -> 502 + X-Gemini-Acct │
                                        │ - Upstream errors -> existing pool/502   │
                                        └────────────────────┬─────────────────────┘
                                                             │ calls frozen interface
                                                             ▼
                                        ┌──────────────────────────────────────────┐
                                        │ gemini_web2api/tool_bridge.py [S1]       │
                                        │ (pure stdlib; temporary stub in S2 wt    │
                                        │  during Phase 1, replaced on S1 merge)   │
                                        │ - normalize_tools / tool_choice_mode /   │
                                        │   forced_tool_name / google_tools        │
                                        │ - render_history / render_google_history │
                                        │ - build_prompt (verbatim Go prompt)      │
                                        │ - parse_reply (autolink/fence/repair/    │
                                        │   scan/normalize/required-arg check)     │
                                        │ - retry_suffix / run_bridge (MAX=3)      │
                                        └──────────────────────────────────────────┘
```

- **Phase 1 (Parallel Wave):** **Stream S1 (`s1-core`)** and **Stream S2 (`s2-server`)** run concurrently in separate worktrees (`wt/s1-core`, `wt/s2-server`) per Decision D1. S2 holds a minimal temporary stub `gemini_web2api/tool_bridge.py` matching the frozen interface so S2 can implement and test all server wiring in parallel without touching S1's files.
- **Phase 2 (S2 Finalization after S1 merges):** S1 merges to `main` first. S2 then merges `main` into `swarm/g2a-toolbridge/s2-server` taking `main`'s real `gemini_web2api/tool_bridge.py` (dropping the stub), runs and finalizes all server integration tests against the real bridge core (AC-3..AC-10), verifies public-repo hygiene (AC-11), and passes the gate 3 consecutive times on `main` (AC-12).

---

## Global Constraints

Copied verbatim from the master spec and `streams.md`:

1. **Gate for every stream and for `main`:**
   ```bash
   env -i PATH=/usr/bin:/bin HOME=/nonexistent /usr/bin/python3 -m unittest discover -s tests
   ```
   (145 tests OK on `main` `eb35020`). System Python only (no `httpx`/`websockets` there; keep imports lazy, fake them).
2. **No new dependency:** stdlib only. Never edit `pyproject.toml`, `requirements.txt`, lockfiles, `Dockerfile`, `gemini_web2api.py` (root monolith), `cloudflare/`, or `deploy/`.
3. **No network in tests:** Lead and worker environments have no network; Gemini, Brave, and the CDP tunnel are never contacted; all upstream calls go through the existing injectable `generate` / fake transports used by `tests/test_multi_account_server.py` and `tests/test_dynamic_models_server.py`. Local `127.0.0.1:0` ephemeral test servers are allowed.
4. **No deploy, no restart:** `deploy: none` (kickoff uses `--deploy no`). The only remote is the local source repo.
5. **Public repo hygiene (AC-11):** Tests and docs use only `*@example.com` addresses; never commit a real email address, cookie, `SNlM0e`, or token.
6. **Stream ownership & shared files (`streams.md`):**
   - **S1 (`swarm/g2a-toolbridge/s1-core`, ADR-101..109):** `gemini_web2api/tool_bridge.py` (new), `tests/test_tool_bridge.py` (new).
   - **S2 (`swarm/g2a-toolbridge/s2-server`, ADR-201..209):** `gemini_web2api/server.py`, `gemini_web2api/tools.py`, `README.md`, `tests/test_tool_bridge_server.py` (new), old-format tool assertions only in `tests/test_multi_account_server.py` and `tests/test_modular_sync.py`; temporary stub `gemini_web2api/tool_bridge.py` (dropped when merging `main` after S1; S1 version wins).
   - **Never edited by streams:** `docs/specs/*`, master spec, `pyproject.toml`, `requirements.txt`, `gemini_web2api.py` (root monolith), `gemini_web2api/accounts.py`, `gemini_web2api/catalog.py`, `gemini_web2api/config.py`, `gemini_web2api/cookiesrc.py`, `gemini_web2api/gemini.py`, `gemini_web2api/models.py`, `gemini_web2api/multimodal.py`, `gemini_web2api/session.py`.
7. **Decisions already made (do not re-litigate):**
   - Port the Go bridge as-is (prompt text verbatim, 3 attempts, 502) for Chat, Responses, and Google paths.
   - Retries stay on the account and route that served the first attempt.
   - No feature flag: the bridge replaces the old ```` ```tool_call ```` format.
   - **D1:** S2 runs in parallel with S1 against the frozen interface using a stub `gemini_web2api/tool_bridge.py` in its own worktree; S1 merges first; S2 then merges `main` (real core wins) and finalizes its tests against the real core.

---

## Frozen Interface (`gemini_web2api/tool_bridge.py`)

S1 implements this exact public contract; S2 stubs and consumes these exact signatures:

```python
# gemini_web2api/tool_bridge.py  (pure functions, stdlib only)
MAX_ATTEMPTS = 3

class InvalidToolCall(Exception):
    """Raised when all MAX_ATTEMPTS fail.
    str(e) == f"gemini did not return a valid tool call after {MAX_ATTEMPTS} attempts: {last_reason}"
    """

def normalize_tools(tools: list | None) -> list[dict]:
    """OpenAI chat + Responses flat shape -> [{"name", "description", "parameters"}]."""

def tool_choice_mode(tool_choice) -> str:
    """Return one of: "none" | "auto" | "required" | "function"."""

def forced_tool_name(tool_choice) -> str:
    """Return forced function name, or "" unless forced."""

def render_history(messages: list) -> tuple[str, list]:
    """Render OpenAI/Responses messages in Go format -> (history_text, images)."""

def build_prompt(tools: list[dict], mode: str, forced: str, history: str) -> str:
    """Build verbatim Go tool-bridge prompt."""

def parse_reply(text: str, tools: list[dict], forced: str) -> tuple[list[dict], str]:
    """Parse model output -> (calls, content).
    calls: [{"id": "call_...", "type": "function", "function": {"name": ..., "arguments": <compact JSON str>}}]
    Raises ValueError(reason) on malformed or unusable tool call.
    """

def retry_suffix(reason: str) -> str:
    """Return exact Go retry explanation suffix to append to original prompt."""

def run_bridge(generate_once, prompt: str, tools, mode, forced) -> tuple[list[dict], str]:
    """Call generate_once(cur_prompt) up to MAX_ATTEMPTS; return (calls, content) or raise InvalidToolCall."""

# Google path (same core, Google shapes)
def google_tools(req: dict) -> tuple[list[dict], str, list[str]]:
    """Extract (tools filtered by allowedFunctionNames, mode, allowed).
    mode mapping: ANY -> "required" (or "function" when len(allowed) == 1), NONE -> "none", else "auto".
    """

def render_google_history(req: dict) -> tuple[str, list]:
    """Render systemInstruction as System: ... + contents with
    functionCall -> [Call Tool: <name> with Input: <compact_args>]
    functionResponse -> [Tool Result for <name>]: <compact_resp>
    and inlineData images -> (history_text, images).
    """
```

---

## Verbatim Go Prompt, Retry Suffix & Error Strings (Pinned)

1. **`build_prompt` exact template:**
   ```text
   Task: write the next message of a software agent, as JSON only.

   The agent is a program running on the user's own computer. The program, not you, executes the functions listed below and sends their results back. Your only job is to read the function list and the conversation, then write the agent's next message as ONE JSON object. You are not asked to run anything yourself.

   Output exactly one of these shapes inside a single ```json code fence, with no text outside the fence:
   {"tool_calls":[{"name":"<function_name>","arguments":{"<parameter>":<value>}}]}
   {"content":"<reply text to show the user>"}

   Rules:
   - Choose "tool_calls" when calling one or more of the functions would help with the latest user message or continue the task; otherwise choose "content".
   - Use only function names listed below.
   - arguments must be a JSON object that sets every required parameter of the function's parameters schema.
   - Escape newlines and double quotes inside JSON strings as \n and \".
   - Earlier calls appear in the conversation as [Call Tool: ...] and their results as [Tool Result for ID ...]; use those results instead of repeating a call.
   [- You must return at least one tool call.]                        (only when mode == "required")
   [- You must return exactly one tool call with name: <name>]        (only when mode == "function" and forced)

   Functions available to the agent:
   - name: <name> | description: <description> | parameters: <compact JSON schema>
   ...

   Conversation so far:
   <history>

   (End of conversation.) Write the agent's next message now, as one JSON object in one of the shapes above, inside a single ```json code fence and nothing else.
   ```

2. **`retry_suffix(reason)` exact string:**
   ```python
   (
       f"\n\nYour previous reply could not be used: {reason}. "
       "Reply again with one JSON object inside a single ```json code fence, "
       "exactly matching the output schema above, and set every required argument."
   )
   ```

3. **502 error bodies on `InvalidToolCall`:**
   - OpenAI (`/v1/chat/completions`, `/v1/responses`):
     ```json
     {"error": {"message": "gemini did not return a valid tool call after 3 attempts: <last>", "type": "api_error"}}
     ```
     with header `X-Gemini-Account: <email>` in multi-account mode.
   - Google (`/v1beta/models/{model}:generateContent` and `:streamGenerateContent`):
     ```json
     {"error": {"code": 502, "message": "gemini did not return a valid tool call after 3 attempts: <last>", "status": "UNAVAILABLE"}}
     ```
     with header `X-Gemini-Account: <email>` in multi-account mode.

---

## Self-Chosen Values

1. **Image extraction reuse in `tool_bridge.py`:** `render_history` imports `_image_from_part` from `gemini_web2api.tools` (which already exists on `main` and is explicitly kept in `tools.py`), avoiding duplicated data-URL / multimodal decoding logic. `render_google_history` uses stdlib `base64.b64decode(..., validate=True)` matching `google_contents_to_prompt` exactly.
2. **Empty `{"tool_calls": []}` handling in `parse_reply`:** If decoded JSON has `"tool_calls": []` and a non-empty `"content"`, return `([], content_str)`; if `"tool_calls": []` and no content, raise `ValueError("no tool call named one of the requested tools")` so empty tool-call JSON is never leaked as assistant text.
3. **Auto-linked URL matching (`StripAutoLinkedURLs`):** Unwrap `[label](href)` when both start with `https?://` and `label.replace(r"\/", "/") == href.replace(r"\/", "/")`, returning `label.replace(r"\/", "/")`. Links where label differs from href (e.g. `[docs](https://example.com)` or `[https://a.example](https://b.example)`) are preserved verbatim.
4. **Invalid `\u` escape repair:** In `EscapeJSONStringControlChars`, `\` followed by `u` is treated as a valid JSON escape only when followed by 4 hex digits (`[0-9a-fA-F]{4}`); otherwise the backslash is escaped to `\\` (same as `\$HOME` -> `\\$HOME`).
5. **Pooled retry pinning & abort sentinel in `server.py`:** A private exception `class _PooledResponseSent(Exception): pass` aborts `run_bridge` immediately whenever `_execute_pooled` (or single-account `generate`) has already written an upstream HTTP error (400/502/503) and returned `None`. After attempt 1 succeeds on account `E`, subsequent bridge retries pass `pin=E` to `_execute_pooled` so retries stay on the exact same account and route. Image `file_refs` uploaded for account `E` on attempt 1 are cached across bridge retries 2..3 so images are not re-uploaded on retry.
6. **Responses API top-level `function_call` input item:** In `_handle_responses`, in addition to nested `function_call` inside an assistant message and `function_call_output` items, a top-level `{"type": "function_call", "call_id": ..., "name": ..., "arguments": ...}` input item is converted to an assistant message with `tool_calls`, so standard Responses API multi-turn round-trips render both `[Call Tool: ...]` and `[Tool Result for ID ...]` cleanly.
7. **Google `allowedFunctionNames` when `mode != "NONE"`:** `google_tools` filters `functionDeclarations` by `allowedFunctionNames` when non-empty; `server.py` passes `forced = allowed[0] if mode == "function" and len(allowed) == 1 else ""` to `build_prompt` and `run_bridge`. If `tools` is empty after filtering (or `mode == "none"`), the bridge is NOT invoked and the non-tool path runs.
8. **Shared handler helper `_run_tool_bridge`:** One private helper method on `GeminiHandler` serves Chat, Responses, and Google endpoints to avoid 3x duplicated pooled/dynamic/static/single-account bridge dispatch.

---

## Phase Overview

| Phase | Stream | Wave | Delivers | ACs Covered | Status |
|---|---|---|---|---|---|
| **Phase 1 — S1** | `s1-core` (`swarm/g2a-toolbridge/s1-core`) | Wave 1 (parallel) | Complete stdlib `gemini_web2api/tool_bridge.py` + `tests/test_tool_bridge.py` covering every Go test intent and golden prompt | AC-1, AC-2 | Pending section |
| **Phase 1 — S2** | `s2-server` (`swarm/g2a-toolbridge/s2-server`) | Wave 1 (parallel) | Server bridge wiring (Chat, Responses, Google, streaming, same-account retries, 502), `tools.py` cleanup, `README.md`, stub + server tests | AC-3..AC-11 (against stub in Wave 1) | Pending section |
| **Phase 2** | `s2-server` -> `main` (Finalization) | Wave 2 (after S1 merges) | Merge `main` (real S1 core replaces stub), finalize & pass full server test suite against real core, AC-11 hygiene audit, 3x gate on `main` | AC-3..AC-12 (against real core) | Pending section |
