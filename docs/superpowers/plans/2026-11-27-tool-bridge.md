# Go Tool Bridge Implementation Plan (`g2a-toolbridge`)

> **Status:** Ready for parallel dispatch (Phase 1: Stream S1 `s1-core` || Stream S2 `s2-server` per D1; Phase 2: S2 finalization against real core after S1 merges to `main`).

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
| **Phase 1 — S1** | `s1-core` (`swarm/g2a-toolbridge/s1-core`) | Wave 1 (parallel) | Complete stdlib `gemini_web2api/tool_bridge.py` + `tests/test_tool_bridge.py` covering every Go test intent and golden prompt | AC-1, AC-2 | Ready |
| **Phase 1 — S2** | `s2-server` (`swarm/g2a-toolbridge/s2-server`) | Wave 1 (parallel) | Server bridge wiring (Chat, Responses, Google, streaming, same-account retries, 502), `tools.py` cleanup, `README.md`, stub + server tests | AC-3..AC-11 (against stub in Wave 1) | Ready |
| **Phase 2** | `s2-server` -> `main` (Finalization) | Wave 2 (after S1 merges) | Merge `main` (real S1 core replaces stub), finalize & pass full server test suite against real core, AC-11 hygiene audit, 3x gate on `main` | AC-3..AC-12 (against real core) | Ready |

---

## Phase 1 — Stream S1 (`s1-core`: Bridge Core & Unit Tests)

- **Delivers:** Pure-stdlib `gemini_web2api/tool_bridge.py` implementing the complete frozen interface (prompt builder, OpenAI/Responses/Google history renderers, lenient parser with auto-link stripping and JSON repair, recursive required-argument validation, 3-attempt retry loop with `InvalidToolCall`) and `tests/test_tool_bridge.py` covering every Go test intent and the AC-2 golden prompt.
- **Branch / Worktree:** `swarm/g2a-toolbridge/s1-core` (`wt/s1-core`) — runs in **parallel** with Phase 1 S2.
- **Owns (ONLY these files):** `gemini_web2api/tool_bridge.py` (new), `tests/test_tool_bridge.py` (new).
- **ADR range:** `ADR-101..109` (under `docs/adr/` only if a deviation must be recorded).
- **Gate command:**
  ```bash
  env -i PATH=/usr/bin:/bin HOME=/nonexistent /usr/bin/python3 -m unittest discover -s tests
  ```

### Go Test Intent Mapping (S1 — AC-1, AC-2)

| Go Reference Intent | Python Test Name (`tests/test_tool_bridge.py`) | Task |
|---|---|---|
| `BuildPromptUsesAgentFraming` | `test_build_prompt_uses_agent_framing` | S1.1 |
| `BuildPromptAsksForCodeFence` | `test_build_prompt_asks_for_code_fence` | S1.1 |
| Golden weather prompt (AC-2) | `test_build_prompt_weather_golden` | S1.1 |
| History rendering (tool calls / results / system / images) | `test_render_history_tool_calls_results_system_and_images` | S1.1 |
| Google mode mapping & history rendering | `test_google_tools_mode_mapping_and_filtering`, `test_render_google_history_system_calls_results_and_images` | S1.1 |
| `ParsesLenientReplies` (4 sub-cases) | `test_parses_lenient_replies` | S1.2 |
| `RejectsUnusableCalls` (5 sub-cases) | `test_rejects_unusable_calls` | S1.2 |
| `AllowsEmptyArgumentsWithoutRequiredParameters` | `test_allows_empty_arguments_without_required_parameters` | S1.2 |
| `RepairsInvalidEscapeInArguments` | `test_repairs_invalid_escape_in_arguments` | S1.2 |
| `RejectsMalformedToolCall` | `test_rejects_malformed_tool_call` | S1.2 |
| `ParsesFencedJSXArguments` | `test_parses_fenced_jsx_arguments` | S1.2 |
| `KeepsPlainTextReply` | `test_keeps_plain_text_reply` | S1.2 |
| `StripsAutoLinkedURLsInArguments` | `test_strips_auto_linked_urls_in_arguments` | S1.2 |
| `RetriesUnusableToolCall` | `test_retries_unusable_tool_call` | S1.3 |
| `RetriesMalformedToolCall` | `test_retries_malformed_tool_call` | S1.3 |
| `FailsInsteadOfFabricatingToolCall` | `test_fails_instead_of_fabricating_tool_call` | S1.3 |
| `AutoToolChoiceKeepsPlainText` | `test_auto_tool_choice_keeps_plain_text` | S1.3 |

---

### Task S1.1: Prompt Builder, Tool/Choice Normalization & History Renderers (OpenAI + Google)

- **Phase:** Phase 1 — Stream S1 (`s1-core`)
- **Depends on:** None
- **Difficulty:** Easy
- **ACs:** AC-1 (framing, fence, history, Google mode), AC-2 (weather golden prompt)
- **Files:**
  - Create: `gemini_web2api/tool_bridge.py`
  - Create: `tests/test_tool_bridge.py`
- **Interfaces:**
  - `MAX_ATTEMPTS = 3`, `class InvalidToolCall(Exception): pass`
  - `normalize_tools(tools: list | None) -> list[dict]`: accepts OpenAI chat (`{"type":"function","function":{...}}`) and Responses flat (`{"type":"function","name":...}` or bare `{"name":...}`); skips non-dicts or empty names; returns `[{"name": str, "description": str, "parameters": dict}]`.
  - `tool_choice_mode(tool_choice) -> str`: `"none"` | `"auto"` | `"required"` | `"function"` (supports string and dict forms, both chat `{"type":"function","function":{"name":...}}` and Responses flat `{"type":"function","name":...}`).
  - `forced_tool_name(tool_choice) -> str`: returns forced function name string or `""`.
  - `render_history(messages: list) -> tuple[str, list]`:
    - Reuses `from .tools import _image_from_part` for multimodal content parts (`[Image attached]` + `(bytes|url, mime)` tuples).
    - `system` (or `developer`) -> `System: <content>`
    - `user` -> `User: <content>`
    - `assistant` -> `Model: <lines>` where text (if any) and each tool call `[Call Tool: <name> with ID <id> and Input: <arguments>]` are joined by `"\n"`.
    - `tool` -> `User: [Tool Result for ID <tool_call_id>]: <content>`
    - Turns joined by `"\n"`.
  - `build_prompt(tools: list[dict], mode: str, forced: str, history: str) -> str`: exact verbatim Go template from the "Verbatim Go Prompt" section above; `parameters` formatted with `json.dumps(params, separators=(",", ":"), ensure_ascii=False)`.
  - `google_tools(req: dict) -> tuple[list[dict], str, list[str]]`:
    - Reads `req.get("tools")` (`functionDeclarations`, supporting `parameters` or `parametersJsonSchema`) and `req.get("toolConfig", {}).get("functionCallingConfig", {})`.
    - Filters tools by `allowedFunctionNames` when non-empty.
    - Maps `mode`: `"NONE"` -> `"none"`; `"ANY"` -> `"function"` if `len(allowed) == 1` else `"required"`; else `"auto"`.
  - `render_google_history(req: dict) -> tuple[str, list]`:
    - Renders `systemInstruction.parts` text as `System: <text>` at top of history.
    - Renders each `contents` item with prefix `"Model: "` (`role == "model"`) or `"User: "` (otherwise); handles `text`, `inlineData` (base64 decode with `validate=True` -> `(bytes, mimeType)` + `"[Image attached]"`), `functionCall` (`[Call Tool: <name> with Input: <compact_args>]`), `functionResponse` (`[Tool Result for <name>]: <compact_resp>`).
- **TDD Steps:**
  1. Create `tests/test_tool_bridge.py` with `PromptAndHistoryTests`:
     - `test_build_prompt_uses_agent_framing`: verifies `"Task: write the next message of a software agent, as JSON only."`, `"The agent is a program running on the user's own computer. The program, not you, executes the functions listed below and sends their results back."`, `"You are not asked to run anything yourself."`, and `"Functions available to the agent:"`.
     - `test_build_prompt_asks_for_code_fence`: verifies opening fence rule (`'Output exactly one of these shapes inside a single ```json code fence, with no text outside the fence:'`), closing repeated rule (`"(End of conversation.) Write the agent's next message now, as one JSON object in one of the shapes above, inside a single ```json code fence and nothing else."`), plus `mode="required"` line (`"- You must return at least one tool call."`) and `mode="function"` line (`"- You must return exactly one tool call with name: done"`).
     - `test_build_prompt_weather_golden` (**AC-2**): constructs `tools = normalize_tools([{"type": "function", "function": {"name": "get_weather", "description": "Get current weather for a city", "parameters": {"type": "object", "properties": {"city": {"type": "string"}}, "required": ["city"]}}}])`, `history, _ = render_history([{"role": "user", "content": "What is the weather in Hanoi?"}])`, and asserts `build_prompt(tools, "auto", "", history)` equals the exact pinned golden string:
       ```python
       EXPECTED_WEATHER_PROMPT = (
           "Task: write the next message of a software agent, as JSON only.\n\n"
           "The agent is a program running on the user's own computer. The program, not you, executes the functions listed below and sends their results back. "
           "Your only job is to read the function list and the conversation, then write the agent's next message as ONE JSON object. You are not asked to run anything yourself.\n\n"
           "Output exactly one of these shapes inside a single ```json code fence, with no text outside the fence:\n"
           '{"tool_calls":[{"name":"<function_name>","arguments":{"<parameter>":<value>}}]}\n'
           '{"content":"<reply text to show the user>"}\n\n'
           "Rules:\n"
           '- Choose "tool_calls" when calling one or more of the functions would help with the latest user message or continue the task; otherwise choose "content".\n'
           "- Use only function names listed below.\n"
           "- arguments must be a JSON object that sets every required parameter of the function's parameters schema.\n"
           '- Escape newlines and double quotes inside JSON strings as \\n and \\".\n'
           "- Earlier calls appear in the conversation as [Call Tool: ...] and their results as [Tool Result for ID ...]; use those results instead of repeating a call.\n\n"
           "Functions available to the agent:\n"
           '- name: get_weather | description: Get current weather for a city | parameters: {"type":"object","properties":{"city":{"type":"string"}},"required":["city"]}\n\n'
           "Conversation so far:\n"
           "User: What is the weather in Hanoi?\n\n"
           "(End of conversation.) Write the agent's next message now, as one JSON object in one of the shapes above, inside a single ```json code fence and nothing else."
       )
       ```
     - `test_normalize_tools_and_tool_choice_modes`: asserts Chat nested and Responses flat tool shapes normalize identically; tests `"none"`, `"auto"`, `"required"`, `None`, `{"type":"function","function":{"name":"done"}}`, and `{"type":"function","name":"done"}`.
     - `test_render_history_tool_calls_results_system_and_images`: covers system message, user message with base64 image + text, assistant message with `tool_calls` -> `Model: [Call Tool: search with ID call_1 and Input: {"query":"x"}]`, tool result -> `User: [Tool Result for ID call_1]: {"ok":true}`, and verifies `images == [(b"fake png", "image/png")]`.
     - `test_google_tools_mode_mapping_and_filtering`: covers `AUTO`, `NONE`, `ANY` without allowed (-> `"required"`), `ANY` with 2 allowed (-> `"required"`, filtered list), `ANY` with 1 allowed (-> `"function"`, filtered list), and `parametersJsonSchema`.
     - `test_render_google_history_system_calls_results_and_images`: verifies `System: ...` at top, `User: ...`, `Model: [Call Tool: get_weather with Input: {"city":"Hanoi"}]`, `User: [Tool Result for get_weather]: {"temp":25}`, and `inlineData` image extraction + malformed base64 ignored.
  2. Run `env -i PATH=/usr/bin:/bin HOME=/nonexistent /usr/bin/python3 -m unittest tests.test_tool_bridge` -> confirm `ModuleNotFoundError`.
  3. Implement `MAX_ATTEMPTS`, `InvalidToolCall`, `normalize_tools`, `tool_choice_mode`, `forced_tool_name`, `render_history`, `build_prompt`, `google_tools`, and `render_google_history` in `gemini_web2api/tool_bridge.py`.
  4. Run `env -i PATH=/usr/bin:/bin HOME=/nonexistent /usr/bin/python3 -m unittest tests.test_tool_bridge` -> PASS.

---

### Task S1.2: Lenient Parser, JSON Repair, Auto-Link Stripping & Required-Arg Validation (`parse_reply`)

- **Phase:** Phase 1 — Stream S1 (`s1-core`)
- **Depends on:** S1.1
- **Difficulty:** Hard
- **ACs:** AC-1 (all 8 parser Go test intents), AC-5 (JSX & auto-link rules)
- **Files:**
  - Modify: `gemini_web2api/tool_bridge.py`
  - Modify: `tests/test_tool_bridge.py`
- **Interfaces:**
  - Private helpers (pure stdlib):
    - `_strip_auto_linked_urls(text: str) -> str`: regex `r'\[(https?:(?:\\/|/)[^\]\s"]+)\]\((https?:(?:\\/|/)[^)\s"]+)\)'`; unwraps only when `label.replace(r"\/", "/") == href.replace(r"\/", "/")`, returning `label.replace(r"\/", "/")`.
    - `_strip_code_fence(text: str) -> str`: strips leading ```` ```[json|JSON] ```` and trailing ```` ``` ```` when trimmed text starts with ```` ``` ````.
    - `_escape_json_string_control_chars(text: str) -> str`: escapes raw `\n`, `\r`, `\t`, and `ord(ch) < 0x20` inside JSON strings; escapes any `\` inside a JSON string not followed by a valid JSON escape (`"`, `\`, `/`, `b`, `f`, `n`, `r`, `t`, or `u` + 4 hex digits) as `\\`.
    - `_extract_first_json_object(text: str) -> str`: balanced-brace scanner starting at first `{`, respecting string literals and backslash escapes.
    - `_decode_bridge_payload(candidate: str) -> tuple[dict | None, str]`: tries `json.loads(candidate)`, then `json.loads(_escape_json_string_control_chars(candidate))`; accepts dicts containing `"tool_calls"` (list) or non-empty `"content"` (string, dict/list serialized as compact JSON, or scalar). Returns `(payload, "")` or `(None, last_json_err)`.
    - `_normalize_arguments(raw) -> dict`: if `raw is None` -> `{}`; if `isinstance(raw, str)` -> `{}` if blank else decode via `json.loads` / `_escape_json_string_control_chars`; if not `isinstance(val, dict)` -> `raise ValueError("arguments must be a JSON object")`.
    - `_check_required_arguments(schema, args: dict, prefix: str = "") -> None`: if `not isinstance(schema, dict)` return (unreadable schema skipped); checks every key in `schema.get("required")` (`key not in args or args[key] is None` -> `raise ValueError(f'missing required argument "{path}"')`); recurses into nested object schemas in `schema.get("properties")` (both required and present optional object properties; if a required object property with nested required fields is not a dict, raises `ValueError(f'argument "{path}" must be a JSON object')`).
  - Public `parse_reply(text: str, tools: list[dict], forced: str) -> tuple[list[dict], str]`:
    1. `text = _strip_auto_linked_urls(text)`
    2. `cleaned = _strip_code_fence(text)`
    3. Decode `cleaned`; if `None`, scan every `{` index in `cleaned` via `_extract_first_json_object` for the first bridge payload.
    4. If still `None`: if `re.search(r'"tool_calls"\s*:', cleaned)` -> `raise ValueError(f"the tool call is not valid JSON ({err_detail})")`; else return `([], text.strip())`.
    5. If `"tool_calls"` is present and non-empty (or present empty with no non-empty `"content"`):
       - For each call dict: read `name` from `tc.get("name")` or nested `tc["function"]["name"]`; skip unknown names (`name not in tool_map`) and skip non-matching names when `forced` is set.
       - Read arguments from first non-None/non-empty-string of `("arguments", "args", "parameters", "input")` on `tc` then nested `tc["function"]`.
       - Normalize via `_normalize_arguments`, validate via `_check_required_arguments(tool_map[name].get("parameters"), args_obj)`, serialize compact JSON `json.dumps(args_obj, separators=(",", ":"), ensure_ascii=False)`.
       - Build `{"id": f"call_{uuid.uuid4().hex[:8]}", "type": "function", "function": {"name": name, "arguments": compact}}`.
       - If no calls remain after filtering -> `raise ValueError("no tool call named one of the requested tools")`.
       - Return `(valid_calls, "")`.
    6. Otherwise return `([], content_str)`.
- **TDD Steps:**
  1. Add `ParseReplyTests` to `tests/test_tool_bridge.py` with all 8 Go test intents:
     - `test_parses_lenient_replies` (4 `subTest` cases: (a) raw unescaped newline inside JSON string value, (b) nested `{"function":{"name":"write_file","arguments":"{\"path\":\"a.txt\",\"content\":\"hi\"}"}}`, (c) `"args":{"city":"Hanoi"}` key alias, (d) prose with braces `Note {draft}: {"tool_calls":[{"name":"get_weather","arguments":{"city":"Hanoi"}}]}` before the JSON).
     - `test_rejects_unusable_calls` (5 `subTest` cases asserting exact substrings: (a) unknown tool -> `"no tool call named one of the requested tools"`, (b) wrong tool under `forced="done"` -> `"no tool call named one of the requested tools"`, (c) non-object arguments `["a"]` and `"plain"` -> `"arguments must be a JSON object"`, (d) missing top-level required `"answer"` -> `'missing required argument "answer"'`, (e) missing nested `"body"` inside `"document"` -> `'missing required argument "document.body"'`).
     - `test_allows_empty_arguments_without_required_parameters`: tool with no `required` array accepts missing `arguments`, `null`, `""`, and `{}` -> normalized `arguments == "{}"`; tool with non-dict/unreadable schema does not crash.
     - `test_repairs_invalid_escape_in_arguments`: reply `'{"tool_calls":[{"name":"run","arguments":{"cmd":"echo \\$HOME"}}]}'` parses with `json.loads(calls[0]["function"]["arguments"])["cmd"] == r"echo \$HOME"`.
     - `test_rejects_malformed_tool_call`: reply ```` ```json\n{"tool_calls":[{"name":"write_file","arguments":{"path":"src/Timer.tsx","content":"<Clock at="{at}" label="t" />"}}]}\n``` ```` raises `ValueError` with `"the tool call is not valid JSON"` (never returns as assistant content).
     - `test_parses_fenced_jsx_arguments`: reply ```` ```json\n{"tool_calls":[{"name":"write_file","arguments":{"path":"src/Timer.tsx","content":"export const Timer = ({ at }) => <Clock at={at} label=\"t\" />;"}}]}\n``` ```` parses byte-exact `content == 'export const Timer = ({ at }) => <Clock at={at} label="t" />;'`.
     - `test_keeps_plain_text_reply`: plain prose returns `([], prose)`; `{"content":"Hello"}` returns `([], "Hello")`; `{"content":{"status":"ok"}}` returns `([], '{"status":"ok"}')`; `{"tool_calls":[],"content":"Done"}` returns `([], "Done")`; `{"tool_calls":[]}` raises `ValueError("no tool call named one of the requested tools")`.
     - `test_strips_auto_linked_urls_in_arguments`: unwraps `[https://example.com/docs/api?v=2](https://example.com/docs/api?v=2)` and JSON-escaped `[https:\/\/example.com\/a](https:\/\/example.com\/a)` inside arguments to plain URLs; preserves `[docs](https://example.com)` and `[https://a.example](https://b.example)` untouched.
  2. Run `env -i PATH=/usr/bin:/bin HOME=/nonexistent /usr/bin/python3 -m unittest tests.test_tool_bridge` -> confirm failure (`AttributeError: module has no attribute 'parse_reply'`).
  3. Implement all parser helpers and `parse_reply` in `gemini_web2api/tool_bridge.py`.
  4. Run `env -i PATH=/usr/bin:/bin HOME=/nonexistent /usr/bin/python3 -m unittest tests.test_tool_bridge` -> PASS.

---

### Task S1.3: Retry Loop (`retry_suffix` and `run_bridge`)

- **Phase:** Phase 1 — Stream S1 (`s1-core`)
- **Depends on:** S1.2
- **Difficulty:** Medium
- **ACs:** AC-1 (all 4 retry Go test intents)
- **Files:**
  - Modify: `gemini_web2api/tool_bridge.py`
  - Modify: `tests/test_tool_bridge.py`
- **Interfaces:**
  - `retry_suffix(reason: str) -> str`:
    ```python
    return (
        f"\n\nYour previous reply could not be used: {reason}. "
        "Reply again with one JSON object inside a single ```json code fence, "
        "exactly matching the output schema above, and set every required argument."
    )
    ```
  - `run_bridge(generate_once, prompt: str, tools, mode, forced) -> tuple[list[dict], str]`:
    - Loops `MAX_ATTEMPTS` (3) times.
    - Attempt 1 calls `generate_once(prompt)`; subsequent retries call `generate_once(prompt + retry_suffix(last_reason))` (always appending to the ORIGINAL `prompt`, never stacking suffixes).
    - Catches ONLY `ValueError` from `parse_reply`; upstream exceptions from `generate_once` propagate untouched.
    - If `calls` is non-empty -> returns `(calls, "")`.
    - If `calls` is empty and `mode == "function"` (with `forced`) -> fails attempt with `last_reason = f'expected a tool call for "{forced}", got plain text'` and retries.
    - If `calls` is empty and `mode == "required"` -> fails attempt with `last_reason = "expected at least one tool call, got plain text"` and retries.
    - If `calls` is empty and `mode == "auto"` -> returns `([], content)` on attempt 1.
    - After `MAX_ATTEMPTS` failures -> raises `InvalidToolCall(f"gemini did not return a valid tool call after {MAX_ATTEMPTS} attempts: {last_reason}")`.
- **TDD Steps:**
  1. Add `RunBridgeRetryTests` to `tests/test_tool_bridge.py`:
     - `test_retries_unusable_tool_call`: fake `generate_once` returns `["Sure.", '{"tool_calls":[{"name":"done","arguments":{}}]}', '```json\n{"tool_calls":[{"name":"done","arguments":{"answer":"ok","document":{"title":"T","body":"B"}}}]}\n```']` with `mode="function"`, `forced="done"`. Asserts 3 prompts sent, prompts[1] and prompts[2] start with `prompt` and contain `"Your previous reply could not be used"`, prompts[2] mentions `'missing required argument "answer"'`, and result has 1 valid `done` call.
     - `test_retries_malformed_tool_call`: fake `generate_once` returns malformed re-quoted JSX on attempt 1 and valid fenced JSX on attempt 2. Asserts 2 prompts sent, prompts[1] contains `"not valid JSON"` and ```` "```json code fence" ````, and result has byte-exact JSX argument.
     - `test_fails_instead_of_fabricating_tool_call`: `subTest` for `mode="required"` (`forced=""`) and `mode="function"` (`forced="done"`) with 3 prose replies -> asserts exactly 3 calls to `generate_once`, raises `InvalidToolCall` whose message starts with `"gemini did not return a valid tool call after 3 attempts: "`.
     - `test_auto_tool_choice_keeps_plain_text`: `mode="auto"`, reply `"Just an answer."` -> asserts exactly 1 call to `generate_once`, returns `([], "Just an answer.")`.
     - `test_run_bridge_does_not_catch_upstream_errors`: `generate_once` raises `RuntimeError("HTTP 429")` -> propagates immediately after 1 attempt (not wrapped in `InvalidToolCall`, not retried).
  2. Run `env -i PATH=/usr/bin:/bin HOME=/nonexistent /usr/bin/python3 -m unittest tests.test_tool_bridge` -> confirm failure (`AttributeError` on `run_bridge`/`retry_suffix`).
  3. Implement `retry_suffix` and `run_bridge` in `gemini_web2api/tool_bridge.py`.
  4. Run `env -i PATH=/usr/bin:/bin HOME=/nonexistent /usr/bin/python3 -m unittest tests.test_tool_bridge` -> PASS.

---

### Task S1.4: S1 Frozen Contract Audit & Full Gate Verification

- **Phase:** Phase 1 — Stream S1 (`s1-core`)
- **Depends on:** S1.3
- **Difficulty:** Easy
- **ACs:** AC-1, AC-2, AC-11 (no real emails/secrets)
- **Files:** Read-only verification on `gemini_web2api/tool_bridge.py`, `tests/test_tool_bridge.py`.
- **Verification Steps:**
  1. Confirm S1 only touched its owned files (`gemini_web2api/tool_bridge.py`, `tests/test_tool_bridge.py`):
     ```bash
     git diff --name-only main...HEAD
     ```
  2. Confirm every frozen symbol exists with exact signature:
     ```bash
     /usr/bin/python3 -c 'import gemini_web2api.tool_bridge as tb; assert tb.MAX_ATTEMPTS == 3; [getattr(tb, n) for n in ("InvalidToolCall","normalize_tools","tool_choice_mode","forced_tool_name","render_history","build_prompt","parse_reply","retry_suffix","run_bridge","google_tools","render_google_history")]'
     ```
  3. Run full gate:
     ```bash
     env -i PATH=/usr/bin:/bin HOME=/nonexistent /usr/bin/python3 -m unittest discover -s tests
     ```
     -> ALL tests PASS (145 existing + all new S1 tests).

---

## Phase 1 — Stream S2 (`s2-server`: Server Wiring, `tools.py` Cleanup, Docs & Server Tests)

- **Delivers:** Full tool-bridge server wiring across `/v1/chat/completions` (non-stream + SSE tool-call delta chunks), `/v1/responses`, and `/v1beta/models/{model}:(stream)generateContent` with same-account retry pinning and `502` error responses, unused legacy tool helpers removed from `gemini_web2api/tools.py` while keeping non-tool prompts byte-identical, updated `README.md` "Tool Calling" documentation, updated legacy assertions in `tests/test_multi_account_server.py` and `tests/test_modular_sync.py`, and comprehensive server tests in `tests/test_tool_bridge_server.py` passing against a temporary D1 stub `gemini_web2api/tool_bridge.py`.
- **Branch / Worktree:** `swarm/g2a-toolbridge/s2-server` (`wt/s2-server`) — runs in **parallel** with Phase 1 S1 (Decision D1).
- **Owns (ONLY these files):** `gemini_web2api/server.py`, `gemini_web2api/tools.py`, `README.md`, `tests/test_tool_bridge_server.py` (new), old-format tool assertions only in `tests/test_multi_account_server.py` and `tests/test_modular_sync.py`, plus temporary stub `gemini_web2api/tool_bridge.py` (dropped in Phase 2 when merging `main` after S1).
- **ADR range:** `ADR-201..209` (under `docs/adr/` only if a deviation must be recorded).
- **Gate command:**
  ```bash
  env -i PATH=/usr/bin:/bin HOME=/nonexistent /usr/bin/python3 -m unittest discover -s tests
  ```

---

### Task S2.1: Create Temporary D1 Stub `tool_bridge.py`, Clean Up `tools.py` & Add AC-10 Non-Tool Golden Tests

- **Phase:** Phase 1 — Stream S2 (`s2-server`)
- **Depends on:** None
- **Difficulty:** Easy
- **ACs:** AC-10 (non-tool prompts byte-identical to `main`), D1 (parallel stub)
- **Files:**
  - Create (temporary stub, replaced in Phase 2): `gemini_web2api/tool_bridge.py`
  - Modify: `gemini_web2api/tools.py`
  - Create: `tests/test_tool_bridge_server.py` (`NoToolGoldenPromptTests`)
- **Interfaces:**
  - Temporary stub `gemini_web2api/tool_bridge.py`: header `# TEMPORARY S2 STUB (D1) — replaced by S1's real gemini_web2api/tool_bridge.py on Phase 2 merge`; implements the exact frozen signatures (`MAX_ATTEMPTS = 3`, `InvalidToolCall`, `normalize_tools`, `tool_choice_mode`, `forced_tool_name`, `render_history`, `build_prompt`, `parse_reply`, `retry_suffix`, `run_bridge`, `google_tools`, `render_google_history`) with minimal stdlib logic sufficient for Wave 1 server wiring tests (no `try/except ImportError` needed in `server.py`).
  - `gemini_web2api/tools.py`:
    - Keep untouched: `MAX_IMAGE_B64_SIZE`, `_compress_b64_if_needed`, `_decode_data_url`, `_image_from_url`, `_image_from_part`.
    - Keep non-tool `messages_to_prompt(messages: list, tools: list = None, tool_choice=None) -> tuple` (L132-168 behavior byte-identical) and `google_contents_to_prompt(req: dict) -> tuple` (non-tool `systemInstruction` + `contents` behavior byte-identical).
    - Remove unused old tool code: `_build_tool_choice_instruction`, old `if tools and tool_choice != "none":` `# Tool Use` block in `messages_to_prompt`, `parse_tool_calls`, `build_tool_prompt`, `_google_tool_choice_instruction`, old `if tool_defs:` block in `google_contents_to_prompt`, `parse_google_function_calls`, and unused `import uuid`.
- **TDD Steps:**
  1. Create `tests/test_tool_bridge_server.py` with `NoToolGoldenPromptTests`:
     - `test_no_tools_prompts_byte_identical_golden` (**AC-10**): pins exact `main` (`eb35020`) outputs of `messages_to_prompt` and `google_contents_to_prompt`:
       - Chat (`system` + `user` + `assistant` + `user`): `"[System instruction]: Be concise.\n\nHello\n\n[Assistant]: Hi there!\n\nHow are you?"`
       - Responses (`system` + `user`): `"[System instruction]: Follow rules.\n\nSummarize."`
       - Google (`systemInstruction` + `user`/`model`/`user`): `"You are helpful.\n\nHi\n\n[Assistant]: Hello!\n\nBye"`
       - Google with `tools` and `toolConfig.functionCallingConfig.mode == "NONE"`: `"Sys.\n\nHi"`
     - `test_tools_image_helpers_preserved`: asserts `_compress_b64_if_needed`, `_decode_data_url`, `_image_from_url`, and `_image_from_part` remain importable and functional from `gemini_web2api.tools`.
  2. Run `env -i PATH=/usr/bin:/bin HOME=/nonexistent /usr/bin/python3 -m unittest tests.test_tool_bridge_server` -> PASS on baseline `main`.
  3. Create the minimal temporary D1 stub `gemini_web2api/tool_bridge.py` implementing all frozen interface symbols.
  4. Wait to remove `parse_tool_calls` and `parse_google_function_calls` from `gemini_web2api/tools.py` until Task S2.2/S2.4 remove their imports in `server.py` (or update `server.py` imports in Task S2.2 and remove them right after so the gate never breaks mid-stream). In Task S2.1, remove only `_build_tool_choice_instruction`, `build_tool_prompt`, `_google_tool_choice_instruction`, and the old tool prompt blocks in `messages_to_prompt` / `google_contents_to_prompt` (keep `parse_tool_calls` / `parse_google_function_calls` until Task S2.4 removes their last caller in `server.py`, then delete both and unused `import uuid`).
  5. Run `env -i PATH=/usr/bin:/bin HOME=/nonexistent /usr/bin/python3 -m unittest tests.test_tool_bridge_server tests.test_modular_sync` -> PASS.

---

### Task S2.2: Shared `_run_tool_bridge` Helper & Wire `_handle_chat` (Retries, Same-Account Pin, 502, SSE Delta Chunks)

- **Phase:** Phase 1 — Stream S2 (`s2-server`)
- **Depends on:** S2.1
- **Difficulty:** Hard
- **ACs:** AC-3, AC-4, AC-5, AC-6, AC-9, AC-10
- **Files:**
  - Modify: `gemini_web2api/server.py`
  - Modify: `tests/test_tool_bridge_server.py`
  - Modify: `tests/test_multi_account_server.py` (ONLY L519 & L567-568 old-format tool assertions)
- **Interfaces:**
  - In `gemini_web2api/server.py`:
    - Import from `.tool_bridge`: `InvalidToolCall`, `build_prompt`, `forced_tool_name`, `google_tools`, `normalize_tools`, `render_google_history`, `render_history`, `run_bridge`, `tool_choice_mode`.
    - Add module-level `class _PooledResponseSent(Exception): pass`.
    - Add `GeminiHandler._run_tool_bridge(self, *, rt, pin, is_dynamic, requested_model, thinking, model_name, model_id, think_mode, extra_fields, prompt, images, tools, mode, forced, google_error=False)`:
      - Holds `chosen_account: str | None = None`, `resolved_model = model_name`, `cached_file_refs: dict[str | None, list | None] = {}`.
      - Inner `generate_once(cur_prompt: str) -> str`:
        - Multi-account (`rt is not None`):
          - `attempt_pin = chosen_account if chosen_account is not None else pin`
          - Dynamic branch: `_run(sinfo, on_set_cookie, route)` uploads images once per `sinfo.account.email` (cached in `cached_file_refs`), calls `generate(cur_prompt, route.model.number, route.thinking, file_refs, None, session=sinfo, on_set_cookie=on_set_cookie, route=route)`. Calls `self._execute_pooled(attempt_pin, _run, requested_model=requested_model, thinking=thinking)`. If `pooled is None`: `raise _PooledResponseSent()`. Sets `chosen_account = email`, `resolved_model = canonical_name`, returns `text`.
          - Static branch: `_run(sinfo, on_set_cookie)` caches `file_refs`, calls `generate(cur_prompt, model_id, think_mode, file_refs, extra_fields, session=sinfo, on_set_cookie=on_set_cookie)`. Calls `self._execute_pooled(attempt_pin, _run)`. If `pooled is None`: `raise _PooledResponseSent()`. Sets `chosen_account = email`, returns `text`.
        - Single-account (`rt is None`):
          - Uploads `images` once (cached under `None`); calls `generate(cur_prompt, model_id, think_mode, file_refs, extra_fields)`; on `Exception as e`, calls `self.send_json({"error": {"message": f"upstream error: {e}"}}, 502)` and raises `_PooledResponseSent()`.
      - Runs `calls, content = run_bridge(generate_once, prompt, tools, mode, forced)`.
      - `except _PooledResponseSent: return None`
      - `except InvalidToolCall as e:`
        - `extra = {"X-Gemini-Account": chosen_account} if chosen_account else None`
        - If `google_error`: `self.send_json({"error": {"code": 502, "message": str(e), "status": "UNAVAILABLE"}}, 502, extra_headers=extra)`
        - Else: `self.send_json({"error": {"message": str(e), "type": "api_error"}}, 502, extra_headers=extra)`
        - `return None`
      - Returns `(calls, content, resolved_model, {"X-Gemini-Account": chosen_account} if chosen_account else None)`.
    - In `_handle_chat`:
      - Compute `norm_tools = normalize_tools(req.get("tools"))`, `mode = tool_choice_mode(req.get("tool_choice", "auto"))`, `forced = forced_tool_name(req.get("tool_choice", "auto"))`, `use_bridge = bool(norm_tools) and mode != "none"`.
      - When `not use_bridge`: exact existing `messages_to_prompt(req.get("messages", []))` + existing streaming/non-streaming code untouched (no `parse_tool_calls`).
      - When `use_bridge`: `history, images = render_history(req.get("messages", []))`; if `not history.strip()` -> 400 `"empty prompt"`; `prompt = build_prompt(norm_tools, mode, forced, history)`; `res = self._run_tool_bridge(...)`; if `res is None`: `return`; unpack `tool_calls, text, model_name, extra_headers = res`.
      - Non-stream response: `msg = {"role": "assistant", "content": text or None}`; if `tool_calls`: `msg["tool_calls"] = tool_calls`; `finish = "tool_calls" if tool_calls else "stop"`; return existing OpenAI JSON payload with `extra_headers`.
      - Stream response (`stream: true`, **AC-9**):
        - Call `self._start_sse(extra_headers=extra_headers)`.
        - If `tool_calls`:
          - For `idx, tc` in `enumerate(tool_calls)`: emit chunk with `delta = {"tool_calls": [{"index": idx, "id": tc["id"], "type": "function", "function": {"name": tc["function"]["name"], "arguments": tc["function"]["arguments"]}}]}` (plus `"role": "assistant"` when `idx == 0`), `finish_reason: None`.
          - Emit final chunk with `delta = {}`, `finish_reason: "tool_calls"`.
          - Emit `data: [DONE]\n\n` and flush.
        - Else (plain text reply under `auto`): emit one chunk with `delta = {"role": "assistant", "content": text or ""}`, `finish_reason: "stop"`, then `data: [DONE]\n\n` and flush.
- **TDD Steps:**
  1. Add `ChatToolBridgeServerTests` to `tests/test_tool_bridge_server.py` (using a two-account `MultiAccountRuntime` with `acct-a@example.com` and `acct-b@example.com`, ephemeral `127.0.0.1:0` server, and mocked `gemini_web2api.server.generate` — zero `@gmail.com`, zero network):
     - `test_chat_forced_tool_retries_three_times_on_same_account` (**AC-3**): fake `generate` records `(session.account.email, prompt)` and yields `["Sure.", '{"tool_calls":[{"name":"done","arguments":{}}]}', '```json\n{"tool_calls":[{"name":"done","arguments":{"answer":"Done.","document":{"title":"Test","body":"Body"}}}]}\n```']` for forced `done`. Asserts HTTP `200`, 1 `done` call with compact JSON args, `len(calls) == 3`, all 3 calls hit the SAME account matching `X-Gemini-Account`, and retry prompts 2 & 3 contain `"Your previous reply could not be used"`.
     - `test_chat_forced_and_required_prose_only_returns_502_after_3_attempts` (**AC-4**): sub-cases for `tool_choice="required"` and `tool_choice={"type":"function","function":{"name":"done"}}` where `generate` always returns `"I can help with that."`. Asserts HTTP `502`, exactly 3 upstream calls on the same account, header `X-Gemini-Account` set, body `{"error":{"message":"gemini did not return a valid tool call after 3 attempts: ...","type":"api_error"}}`, and no `tool_calls` or raw JSON leaked in any 200 body.
     - `test_chat_jsx_malformed_retry_fenced_exact_and_autolink_strip` (**AC-5**): (a) reply 1 is ```` ```json ```` with re-quoted JSX `at="{at}"` -> retried (never returned as assistant content), reply 2 is valid fenced JSX -> 200 with byte-exact `export const Timer = ({ at }) => <Clock at={at} label="t" />;`; (b) reply with `[https://example.com/docs/api?v=2](https://example.com/docs/api?v=2)` in `url` arg -> 200 with plain URL `"https://example.com/docs/api?v=2"`.
     - `test_chat_auto_plain_text_reply_single_attempt` (**AC-6**): `tool_choice="auto"`, `generate` returns `"The guild was founded by Aria Venn."` -> HTTP `200`, `finish_reason == "stop"`, `message.content == "The guild was founded by Aria Venn."`, `message` has no `tool_calls`, exactly 1 upstream call.
     - `test_chat_stream_with_tools_emits_delta_chunks_and_done` (**AC-9**): (a) 2 tool calls returned under `stream: true` -> SSE chunks[0] has `delta.role == "assistant"`, `delta.tool_calls[0].index == 0`, `finish_reason is None`; chunks[1] has `delta.tool_calls[0].index == 1`, no `"role"`, `finish_reason is None`; chunks[2] has `delta == {}`, `finish_reason == "tool_calls"`; body ends with `data: [DONE]\n\n`; `X-Gemini-Account` header set; (b) `auto` plain-text reply under `stream: true` -> content chunk with `finish_reason == "stop"` + `data: [DONE]\n\n`.
     - `test_chat_upstream_failover_before_bridge_retry_pins_winning_account`: attempt 1 raises `UpstreamRateLimited` on `acct-a@example.com` -> `_execute_pooled` fails over to `acct-b@example.com` which returns `"Sure."` -> bridge retry attempt 2 runs on `acct-b@example.com` (NOT `acct-a@example.com`) and returns valid tool call -> HTTP `200` with `X-Gemini-Account: acct-b@example.com`.
     - `test_chat_no_tools_and_tool_choice_none_skip_bridge`: asserts exact non-tool golden prompt reaches `generate` when `tools` omitted or `tool_choice == "none"`.
  2. Run `env -i PATH=/usr/bin:/bin HOME=/nonexistent /usr/bin/python3 -m unittest tests.test_tool_bridge_server` -> confirm new tests FAIL.
  3. Implement `_PooledResponseSent`, `_run_tool_bridge`, and `_handle_chat` wiring in `gemini_web2api/server.py`.
  4. Update `tests/test_multi_account_server.py` ONLY at L519 (replace old ```` ```tool_call ```` reply with ```` ```json\n{"tool_calls":[{"name":"get_weather","arguments":{"city":"Hanoi"}}]}\n``` ````) and L567-568 (assert `chunks[0]["choices"][0]["delta"]["tool_calls"][0]["function"]["name"] == "get_weather"`, `chunks[0]["choices"][0]["finish_reason"] is None`, and `chunks[-1]["choices"][0]["finish_reason"] == "tool_calls"`).
  5. Run `env -i PATH=/usr/bin:/bin HOME=/nonexistent /usr/bin/python3 -m unittest tests.test_tool_bridge_server tests.test_multi_account_server` -> PASS.

---

### Task S2.3: Wire `_handle_responses` (Responses API Tool Bridge & Round-Trip)

- **Phase:** Phase 1 — Stream S2 (`s2-server`)
- **Depends on:** S2.2
- **Difficulty:** Medium
- **ACs:** AC-7, AC-10
- **Files:**
  - Modify: `gemini_web2api/server.py`
  - Modify: `tests/test_tool_bridge_server.py`
  - Modify: `tests/test_modular_sync.py` (ONLY L403-418 removing `@mock.patch("gemini_web2api.server.parse_tool_calls")`)
- **Interfaces:**
  - In `_handle_responses`:
    - Input conversion (L1122-1152): add `elif item.get("type") == "function_call":` branch converting top-level `{"type":"function_call","call_id":...,"name":...,"arguments":...}` to `{"role":"assistant","content":None,"tool_calls":[{"id":item.get("call_id", item.get("id", "")),"type":"function","function":{"name":item.get("name",""),"arguments":item.get("arguments","{}")}}]}` (existing `function_call_output` already produces `{"role":"tool","tool_call_id":...,"name":...,"content":...}`).
    - Normalize tools via `norm_tools = normalize_tools(req.get("tools"))`, `mode = tool_choice_mode(req.get("tool_choice", "auto"))`, `forced = forced_tool_name(req.get("tool_choice", "auto"))`, `use_bridge = bool(norm_tools) and mode != "none"`.
    - When `not use_bridge`: exact existing `messages_to_prompt(messages)` + existing generation code (byte-identical for no-tools!).
    - When `use_bridge`: `history, images = render_history(messages)`; if `not history.strip()` -> 400 `"empty input"`; `prompt = build_prompt(norm_tools, mode, forced, history)`; call `self._run_tool_bridge(...)`. On success, map `tool_calls` to existing `{"type":"function_call","id":tc["id"],"call_id":tc["id"],"name":tc["function"]["name"],"arguments":tc["function"]["arguments"],"status":"completed"}` items (both JSON and Responses SSE stream events already emit `function_call` items!).
- **TDD Steps:**
  1. Add `ResponsesToolBridgeServerTests` to `tests/test_tool_bridge_server.py`:
     - `test_responses_tool_call_and_result_round_trip` (**AC-7**):
       - Turn 1: `POST /v1/responses` with flat Responses tool `{"type":"function","name":"get_weather","description":"Get weather","parameters":{"type":"object","properties":{"city":{"type":"string"}},"required":["city"]}}` -> fake `generate` returns fenced bridge JSON -> asserts HTTP `200`, `output[0]["type"] == "function_call"`, `output[0]["name"] == "get_weather"`, `output[0]["arguments"] == '{"city":"Hanoi"}'` (compact JSON, no spaces).
       - Turn 2: `POST /v1/responses` passing `input` with user message + `{"type":"function_call","call_id":"call_1","name":"get_weather","arguments":'{"city":"Hanoi"}'}` + `{"type":"function_call_output","call_id":"call_1","output":'{"temp":28}'}` -> asserts prompt sent to `generate` contains `[Call Tool: get_weather with ID call_1 and Input: {"city":"Hanoi"}]` and `User: [Tool Result for ID call_1]: {"temp":28}`, and plain-text reply returns HTTP `200` `message` item.
       - Invalid tool call under `tool_choice="required"` (3 prose replies) -> HTTP `502` with OpenAI error body and `X-Gemini-Account`.
     - `test_responses_no_tools_prompt_byte_identical` (**AC-10**): `POST /v1/responses` without `tools` sends exact `"[System instruction]: Follow rules.\n\nSummarize."` to `generate`.
  2. Run `env -i PATH=/usr/bin:/bin HOME=/nonexistent /usr/bin/python3 -m unittest tests.test_tool_bridge_server` -> confirm new Responses tests FAIL.
  3. Wire `_handle_responses` in `gemini_web2api/server.py`.
  4. Update `tests/test_modular_sync.py` L403-418: remove `@mock.patch("gemini_web2api.server.parse_tool_calls")` and set `@mock.patch("gemini_web2api.server.generate", return_value='```json\n{"tool_calls":[{"name":"get_weather","arguments":{"city":"Shanghai"}}]}\n```')`.
  5. Run `env -i PATH=/usr/bin:/bin HOME=/nonexistent /usr/bin/python3 -m unittest tests.test_tool_bridge_server tests.test_modular_sync` -> PASS.

---

### Task S2.4: Wire `_handle_google_generate` & Finish `tools.py` Dead-Code Removal

- **Phase:** Phase 1 — Stream S2 (`s2-server`)
- **Depends on:** S2.3
- **Difficulty:** Medium
- **ACs:** AC-8, AC-10
- **Files:**
  - Modify: `gemini_web2api/server.py`
  - Modify: `gemini_web2api/tools.py` (remove now-unused `parse_tool_calls`, `parse_google_function_calls`, and `import uuid`)
  - Modify: `tests/test_tool_bridge_server.py`
- **Interfaces:**
  - In `_handle_google_generate`:
    - Call `g_tools, g_mode, g_allowed = google_tools(req)`.
    - `has_tools = bool(g_tools) and g_mode != "none"`.
    - `g_forced = g_allowed[0] if g_mode == "function" and len(g_allowed) == 1 else ""`.
    - When `not has_tools`: exact existing `google_contents_to_prompt(req)` + streaming/non-streaming code untouched (no `parse_google_function_calls`).
    - When `has_tools`:
      - `history, images = render_google_history(req)`; if `not history.strip()` -> 400 `"empty content"`; `prompt = build_prompt(g_tools, g_mode, g_forced, history)`.
      - Call `res = self._run_tool_bridge(..., tools=g_tools, mode=g_mode, forced=g_forced, google_error=True)`; if `res is None`: `return`; unpack `tool_calls, text, model_name, extra_headers = res`.
      - Build `response_parts`: if `tool_calls`, append `{"functionCall": {"name": tc["function"]["name"], "args": json.loads(tc["function"]["arguments"])}}` for each call; else append `{"text": text or "I apologize, but I was unable to generate a response. Please try again."}`.
      - Emit existing Google JSON or SSE `data: <response_obj>\n\n` response with `extra_headers`.
  - Remove `parse_tool_calls` and `parse_google_function_calls` from `gemini_web2api/server.py` L23 imports and delete both functions + unused `import uuid` from `gemini_web2api/tools.py`.
- **TDD Steps:**
  1. Add `GoogleToolBridgeServerTests` to `tests/test_tool_bridge_server.py`:
     - `test_google_tool_bridge_function_call_modes_history_and_502` (**AC-8**):
       - (a) `AUTO` mode + bridge JSON reply -> HTTP `200`, `candidates[0].content.parts == [{"functionCall": {"name": "get_weather", "args": {"city": "Hanoi"}}}]` (`args` is a JSON object, NOT a string).
       - (b) `ANY` + `allowedFunctionNames: ["only_this"]` -> prompt contains `- You must return exactly one tool call with name: only_this`, filters out non-allowed declarations, and forces `"only_this"`.
       - (c) `NONE` mode with tools declared -> bypasses bridge completely, sends exact non-tool golden prompt `"Sys.\n\nHi"` to `generate`, returns plain text `parts`.
       - (d) Multi-turn history with `systemInstruction` + `functionCall` + `functionResponse` -> prompt contains `System: ...`, `Model: [Call Tool: get_weather with Input: {"city":"Hanoi"}]`, and `User: [Tool Result for get_weather]: {"temp":25}`.
       - (e) `ANY` mode with 3 prose replies -> HTTP `502`, body `{"error": {"code": 502, "message": "gemini did not return a valid tool call after 3 attempts: ...", "status": "UNAVAILABLE"}}`, header `X-Gemini-Account` set, 3 upstream calls on the same account.
     - `test_google_no_tools_prompt_byte_identical` (**AC-10**): `POST /v1beta/models/gemini-3.6-flash:generateContent` without `tools` sends exact `"You are helpful.\n\nHi\n\n[Assistant]: Hello!\n\nBye"` to `generate`.
  2. Run `env -i PATH=/usr/bin:/bin HOME=/nonexistent /usr/bin/python3 -m unittest tests.test_tool_bridge_server` -> confirm new Google tests FAIL.
  3. Wire `_handle_google_generate`, remove old tool parser imports from `server.py`, and remove `parse_tool_calls`, `parse_google_function_calls`, and unused `import uuid` from `gemini_web2api/tools.py`.
  4. Run `env -i PATH=/usr/bin:/bin HOME=/nonexistent /usr/bin/python3 -m unittest discover -s tests` -> PASS.

---

### Task S2.5: Update `README.md` "Tool Calling" Section & S2 Wave 1 Gate Check

- **Phase:** Phase 1 — Stream S2 (`s2-server`)
- **Depends on:** S2.4
- **Difficulty:** Easy
- **ACs:** AC-11
- **Files:**
  - Modify: `README.md` (`## Tool Calling`, L313-328)
  - Modify: `tests/test_tool_bridge_server.py`
- **TDD Steps:**
  1. Add `test_readme_documents_tool_bridge` (**AC-11**) to `tests/test_tool_bridge_server.py`: reads `README.md` and asserts the `## Tool Calling` section documents the bridge (```` ```json ```` fence / third-person agent framing), up to 3 retry attempts on the same account, `502` error meaning, and history markers (`[Call Tool:` and `[Tool Result for ID`).
  2. Update `README.md` `## Tool Calling` section to explain:
     - Supported endpoints: `/v1/chat/completions` (non-streaming and `stream: true` tool-call deltas), `/v1/responses`, and Google `/v1beta/models/{model}:generateContent` / `:streamGenerateContent`.
     - How the tool bridge works: third-person software-agent framing, single ```` ```json ```` code fence, lenient JSON repair and auto-linked URL unwrapping, recursive required-argument validation.
     - Retries & account affinity: up to 3 attempts with a failure explanation appended to the prompt, pinned to the same account and route that served attempt 1 (upstream auth/rate-limit errors still use the account pool's normal failover).
     - `502` error meaning: if all 3 attempts fail to produce a valid tool call, the gateway returns HTTP `502` (`{"error":{"message":"gemini did not return a valid tool call after 3 attempts: ...","type":"api_error"}}` on OpenAI endpoints; `{"error":{"code":502,"message":...,"status":"UNAVAILABLE"}}` on Google `/v1beta`) instead of fabricating a call or leaking raw JSON as assistant text.
     - History format: previous tool calls appear as `[Call Tool: <name> with ID <id> and Input: <arguments>]` (Google: `[Call Tool: <name> with Input: <args>]`) and tool results as `[Tool Result for ID <id>]: <content>` (Google: `[Tool Result for <name>]: <response>`).
     - Requests without `tools` (or with `tool_choice: "none"` / `mode: "NONE"`) bypass the bridge completely.
  3. Confirm S2 only edited owned files and zero real emails/secrets exist:
     ```bash
     git diff --name-only main...HEAD
     ! git diff main...HEAD | grep -E '^\+.*[A-Za-z0-9._%+-]+@gmail\.com'
     ```
  4. Run full gate:
     ```bash
     env -i PATH=/usr/bin:/bin HOME=/nonexistent /usr/bin/python3 -m unittest discover -s tests
     ```
     -> ALL tests PASS (145 existing + all new S2 tests against stub).

---

## Phase 2 — S2 Finalization Against Real Core (Wave 2, After S1 Merges to `main`)

- **Delivers:** Temporary S2 stub replaced cleanly by S1's real `gemini_web2api/tool_bridge.py` via `git merge main`, all server integration tests (Chat, Responses, Google, streaming, dynamic-catalog route reuse across retries, JSX/auto-link repair, 502 error bodies, non-tool byte-identical golden prompts) finalized and passing against the real bridge core, public-repo hygiene verified (AC-11), and 3 consecutive clean gate runs on `main` (AC-12).
- **Branch / Worktree:** `swarm/g2a-toolbridge/s2-server` (`wt/s2-server`), then merged to `main`.
- **Gate command:**
  ```bash
  env -i PATH=/usr/bin:/bin HOME=/nonexistent /usr/bin/python3 -m unittest discover -s tests
  ```

---

### Task 2.1: Merge `main` (Real S1 Core) into `s2-server` & Drop Temporary Stub

- **Phase:** Phase 2 (S2 Finalization)
- **Depends on:** Phase 1 S1 merged to `main`, Phase 1 S2 (S2.5) complete
- **Difficulty:** Easy
- **ACs:** AC-12, D1
- **Files:**
  - Replace with `main` (S1 real core): `gemini_web2api/tool_bridge.py`
  - Unchanged from `main` (S1): `tests/test_tool_bridge.py`
- **TDD Steps:**
  1. In `wt/s2-server`, merge `main` (which now contains S1's `gemini_web2api/tool_bridge.py` and `tests/test_tool_bridge.py`) and resolve `gemini_web2api/tool_bridge.py` in favor of `main` (real S1 core wins):
     ```bash
     git merge --no-commit main || true
     git checkout --theirs gemini_web2api/tool_bridge.py
     git add gemini_web2api/tool_bridge.py
     git commit -m "merge(s2-server): merge main (real S1 tool_bridge core replaces D1 stub)"
     ```
  2. Confirm zero stub markers remain anywhere in the tree:
     ```bash
     ! git grep -n "TEMPORARY S2 STUB"
     ```
  3. Run the full suite immediately against the real core:
     ```bash
     env -i PATH=/usr/bin:/bin HOME=/nonexistent /usr/bin/python3 -m unittest discover -s tests
     ```
     -> Confirm all S1 unit tests (`tests/test_tool_bridge.py`), all 145 existing tests, and all S2 server tests (`tests/test_tool_bridge_server.py`) run against real `gemini_web2api/tool_bridge.py`.

---

### Task 2.2: Finalize End-to-End Server Tests Against Real Core (Including Dynamic Route Reuse)

- **Phase:** Phase 2 (S2 Finalization)
- **Depends on:** 2.1
- **Difficulty:** Medium
- **ACs:** AC-3, AC-4, AC-5, AC-6, AC-7, AC-8, AC-9, AC-10
- **Files:**
  - Modify: `tests/test_tool_bridge_server.py` (fix any stub-vs-real-core discrepancy; add dynamic-catalog retry test)
  - Modify (only if real-core integration reveals a wiring mismatch): `gemini_web2api/server.py`
- **Interfaces:**
  - Verifies zero mocks on `gemini_web2api.tool_bridge` inside `tests/test_tool_bridge_server.py` — every server test exercises the real `build_prompt`, `parse_reply`, `retry_suffix`, `run_bridge`, `render_history`, `google_tools`, and `render_google_history`.
- **TDD Steps:**
  1. Add `test_dynamic_catalog_bridge_retry_reuses_same_account_and_route` to `tests/test_tool_bridge_server.py`:
     - Builds a two-account `MultiAccountRuntime` in dynamic catalog mode (`acct-a@example.com`, `acct-b@example.com`) using `tests/fixtures/otAQ7b_answer.txt` (via `parse_catalog`), requests `POST /v1/chat/completions` with `"model": "gemini-4-hydrogen"`, `"reasoning_effort": "high"`, forced tool `done`, and fake `generate` capturing `(session.account.email, route, prompt)` returning `["Sure.", '{"tool_calls":[{"name":"done","arguments":{"answer":"ok","document":{"title":"T","body":"B"}}}]}']`.
     - Asserts HTTP `200`, `response["model"] == "gemini-everyday-help"`, both attempts hit the EXACT SAME `session.account.email` AND identical `route` (`route.model.model_id == "56fdd199312815e2"`, `route.thinking == 2`), and prompt 2 contains the exact verbatim Go bridge prompt + `"Your previous reply could not be used"`.
  2. Audit `tests/test_tool_bridge_server.py` to confirm all AC-3..AC-10 assertions run directly against real `tool_bridge.py`:
     - AC-3 retry prompt explanations include the real `parse_reply` error messages (`expected a tool call for "done"` on attempt 2, `missing required argument "answer"` on attempt 3).
     - AC-5 re-quoted JSX (`at="{at}"`) fails with `"the tool call is not valid JSON"` and retries with `"```json code fence"`; fenced JSX parses byte-exact; `[url](url)` and JSON-escaped `\/` links unwrap to plain URLs.
     - AC-7 Responses API compact JSON arguments and `[Tool Result for ID ...]` prompt rendering.
     - AC-8 Google `functionCall` dict args, `ANY` + 1 allowed forcing, `NONE` bypass, history rendering, and 502 Google error payload.
  3. Run:
     ```bash
     env -i PATH=/usr/bin:/bin HOME=/nonexistent /usr/bin/python3 -m unittest tests.test_tool_bridge tests.test_tool_bridge_server tests.test_multi_account_server tests.test_modular_sync
     ```
     -> PASS.

---

### Task 2.3: Hygiene Audit (AC-11), Scope Check (AC-10) & 3x Gate on `main` (AC-12)

- **Phase:** Phase 2 (S2 Finalization -> `main`)
- **Depends on:** 2.2
- **Difficulty:** Easy
- **ACs:** AC-10, AC-11, AC-12
- **Files:** Read-only verification on `s2-server` and `main` (after S2 merges to `main`).
- **Verification Steps:**
  1. Confirm zero stub markers remain:
     ```bash
     ! git grep -n "TEMPORARY S2 STUB"
     ```
  2. Confirm out-of-scope files were never modified since `eb35020`:
     ```bash
     ! git diff --name-only eb35020..HEAD | grep -E '^(gemini_web2api\.py|pyproject\.toml|requirements\.txt|Dockerfile|cloudflare/|deploy/)'
     ```
  3. Confirm zero new `@gmail.com` addresses or real credentials/cookies/tokens introduced since `eb35020` (**AC-11**):
     ```bash
     ! git diff eb35020..HEAD -- ':!docs/superpowers/plans/*' | grep -E '^\+.*[A-Za-z0-9._%+-]+@gmail\.com'
     ! git diff eb35020..HEAD | grep -E '^\+.*(__Secure-1PSID=[A-Za-z0-9._-]{20,}|SNlM0e":"[A-Za-z0-9._-]{20,})'
     ```
  4. Confirm only the two old-format tool test blocks in `tests/test_multi_account_server.py` (L516-569) and `tests/test_modular_sync.py` (L403-424) were modified among existing tests (**AC-10**), and are named in S2's commit message:
     ```bash
     git diff eb35020..HEAD -- tests/test_multi_account_server.py tests/test_modular_sync.py
     ```
  5. After merging S2 to `main`, run the full test gate 3 consecutive times on `main` (**AC-12**):
     ```bash
     for i in 1 2 3; do
       env -i PATH=/usr/bin:/bin HOME=/nonexistent /usr/bin/python3 -m unittest discover -s tests || exit 1
     done
     ```
     -> All 3 runs exit `0` with `OK`.

---

## Acceptance Criteria Traceability Matrix (AC-1..AC-12)

| AC | Requirement Summary | Phase / Task(s) | Exact Test Name(s) / Verification |
|---|---|---|---|
| **AC-1** | Every Go test intent listed in S1 has a passing Python test with matching name intent and expected values/substrings | Phase 1 S1: S1.1, S1.2, S1.3, S1.4 | `tests/test_tool_bridge.py`: `test_parses_lenient_replies`, `test_rejects_unusable_calls`, `test_allows_empty_arguments_without_required_parameters`, `test_repairs_invalid_escape_in_arguments`, `test_rejects_malformed_tool_call`, `test_parses_fenced_jsx_arguments`, `test_keeps_plain_text_reply`, `test_strips_auto_linked_urls_in_arguments`, `test_retries_unusable_tool_call`, `test_retries_malformed_tool_call`, `test_fails_instead_of_fabricating_tool_call`, `test_auto_tool_choice_keeps_plain_text`, `test_build_prompt_uses_agent_framing`, `test_build_prompt_asks_for_code_fence`, `test_render_history_tool_calls_results_system_and_images`, `test_google_tools_mode_mapping_and_filtering`, `test_render_google_history_system_calls_results_and_images` |
| **AC-2** | `build_prompt` for weather tool + one user message equals pinned golden string | Phase 1 S1: S1.1 | `tests/test_tool_bridge.py::test_build_prompt_weather_golden` |
| **AC-3** | Chat forced `done`, fake replies `["Sure.", missing-args, valid]` -> 200 with 1 `done` call, 3 calls on SAME account, retry prompts explain failure | Phase 1 S2: S2.2; Phase 2: 2.2 | `tests/test_tool_bridge_server.py::test_chat_forced_tool_retries_three_times_on_same_account`, `test_chat_upstream_failover_before_bridge_retry_pins_winning_account`, `test_dynamic_catalog_bridge_retry_reuses_same_account_and_route` |
| **AC-4** | Chat forced/required with only prose replies -> 502 after exactly 3 calls, body explains failure, no `tool_calls` or raw JSON in any 200 body | Phase 1 S2: S2.2; Phase 2: 2.2 | `tests/test_tool_bridge_server.py::test_chat_forced_and_required_prose_only_returns_502_after_3_attempts` |
| **AC-5** | ```` ```json ```` + re-quoted JSX retried (never assistant content); fenced JSX byte-exact; `[url](url)` -> plain URL | Phase 1 S1: S1.2; Phase 1 S2: S2.2; Phase 2: 2.2 | `tests/test_tool_bridge.py::test_rejects_malformed_tool_call`, `test_parses_fenced_jsx_arguments`, `test_strips_auto_linked_urls_in_arguments`; `tests/test_tool_bridge_server.py::test_chat_jsx_malformed_retry_fenced_exact_and_autolink_strip` |
| **AC-6** | `auto` + plain text reply -> 200 text, 1 upstream call, `finish_reason:"stop"` | Phase 1 S1: S1.3; Phase 1 S2: S2.2; Phase 2: 2.2 | `tests/test_tool_bridge.py::test_auto_tool_choice_keeps_plain_text`; `tests/test_tool_bridge_server.py::test_chat_auto_plain_text_reply_single_attempt` |
| **AC-7** | Responses API: `function_call` item with compact JSON args; tool result round-trip renders `[Tool Result for ID …]` | Phase 1 S2: S2.3; Phase 2: 2.2 | `tests/test_tool_bridge_server.py::test_responses_tool_call_and_result_round_trip`; `tests/test_modular_sync.py::test_responses_function_call_stream_has_complete_event_sequence` |
| **AC-8** | Google path: `functionCall` part with args object; `ANY` + 1 allowed forces it; `NONE` -> no bridge; history `[Call Tool: …]`/`[Tool Result for …]`; 502 Google shape | Phase 1 S1: S1.1; Phase 1 S2: S2.4; Phase 2: 2.2 | `tests/test_tool_bridge.py::test_google_tools_mode_mapping_and_filtering`, `test_render_google_history_system_calls_results_and_images`; `tests/test_tool_bridge_server.py::test_google_tool_bridge_function_call_modes_history_and_502` |
| **AC-9** | `stream:true` with tools -> tool-call delta chunks (`index`, `id`, `type`, `function`, `role` on first) + final `finish_reason:"tool_calls"` chunk + `[DONE]` | Phase 1 S2: S2.2; Phase 2: 2.2 | `tests/test_tool_bridge_server.py::test_chat_stream_with_tools_emits_delta_chunks_and_done`; `tests/test_multi_account_server.py::test_tool_calling_non_stream_and_stream_in_multi_account_mode` |
| **AC-10** | Requests without tools (chat, responses, google) byte-identical to `main` (golden tests); all 145 existing tests pass (only 2 old-format assertions updated, named in commit) | Phase 1 S2: S2.1, S2.2, S2.3, S2.4; Phase 2: 2.2, 2.3 | `tests/test_tool_bridge_server.py::test_no_tools_prompts_byte_identical_golden`, `test_tools_image_helpers_preserved`, `test_chat_no_tools_and_tool_choice_none_skip_bridge`, `test_responses_no_tools_prompt_byte_identical`, `test_google_no_tools_prompt_byte_identical` + full 145-test suite |
| **AC-11** | `README.md` updated ("Tool Calling" section); no real email/cookie/token in any committed file | Phase 1 S2: S2.5; Phase 2: 2.3 | `tests/test_tool_bridge_server.py::test_readme_documents_tool_bridge` + Task 2.3 `git diff` grep checks |
| **AC-12** | Gate passes 3x on `main` after merge; S1 and S2 ran in parallel in separate worktrees | Phase 1 S1 & S2; Phase 2: 2.1, 2.3 | Task 2.3 3x gate loop (`env -i PATH=/usr/bin:/bin HOME=/nonexistent /usr/bin/python3 -m unittest discover -s tests`) |
