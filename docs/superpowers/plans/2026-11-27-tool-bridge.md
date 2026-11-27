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
