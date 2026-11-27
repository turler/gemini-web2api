# Master spec: Go "tool bridge" for tool calling (gemini-web2api)

Status: approved by the owner 2026-11-27 ("cherry-pick the better tool-call part of the Go
repo"). Read `docs/research/2026-11-27-tool-bridge.md` FIRST: the live A/B there (current 10/15
vs bridge 15/15) is why this exists, and it names every Go function to port. Port the Go
behaviour faithfully (prompt text verbatim where quoted below); do not invent a new format.

Goal: OpenAI chat completions, the Responses API and the Google `/v1beta` generateContent path
produce tool calls through the Go tool bridge: third-person agent framing, one ```json fence,
rule repeated after the conversation, lenient parsing with JSON repair, required-argument
validation, up to 3 attempts with an explanation, and a 502 instead of a fabricated or leaked
call. Requests without tools are byte-identical to today. No new dependency.

Gate for every stream and for main:
`env -i PATH=/usr/bin:/bin HOME=/nonexistent /usr/bin/python3 -m unittest discover -s tests`
(145 tests OK on `main` `ae578c7`). System Python only (no httpx/websockets there; keep imports
lazy, fake them).

Lead environment: no network; Gemini, Brave and the CDP tunnel are never contacted; all
upstream calls go through the existing injectable `generate` / fake transports used by
`tests/test_multi_account_server.py` and `tests/test_dynamic_models_server.py`. No deploy, no
restart. PUBLIC repo: tests and docs use only `*@example.com`; never write a real address.

deploy: none (kickoff uses `--deploy no`). The only remote is the local source repo.

## Ground truth (Go `0b172b2`, port these)

Prompt (`buildToolBridgePrompt`, OpenAI path), exact text in this order:
```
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
[- You must return at least one tool call.]                        (tool_choice "required")
[- You must return exactly one tool call with name: <name>]        (tool_choice forced function)

Functions available to the agent:
- name: <name> | description: <description> | parameters: <compact JSON schema>
...

Conversation so far:
<history>

(End of conversation.) Write the agent's next message now, as one JSON object in one of the shapes above, inside a single ```json code fence and nothing else.
```
History lines (Go `BuildPromptFromMessages` + dto): `System: …`, `User: …`, `Model: …`;
an assistant tool call → `[Call Tool: <name> with ID <id> and Input: <arguments>]`; a tool
message → `User: [Tool Result for ID <tool_call_id>]: <content>`. Images keep today's upload
path and placeholder text.

Parser (`parseToolBridgeOutput` + utils): `StripAutoLinkedURLs` (unwrap `[url](url)` only when
label == href, incl. JSON-escaped `\/`), `StripCodeFence`, decode as bridge JSON
(`{"tool_calls":[…]}` or non-empty `content`; `content` may be an object/array → its JSON text);
on failure retry with `EscapeJSONStringControlChars` (escape raw control chars; a backslash not
followed by a valid JSON escape becomes a literal backslash); then scan every `{` with
`ExtractFirstJSONObject` for the first bridge object. Not bridge JSON: if the text contains
`"tool_calls"\s*:` → ERROR "the tool call is not valid JSON (...)", else plain assistant text.
Per call: name from `name` or nested `function.name`; arguments from first non-empty of
`arguments`, `args`, `parameters`, `input` (or nested `function.*`); string arguments are
JSON-decoded; missing/null → `{}`; non-object → error "arguments must be a JSON object"; result
compact JSON. Unknown names skipped; when a forced name is set other names skipped; every call
skipped → error "no tool call named one of the requested tools". Required args checked
recursively (`missing required argument "document.body"`); unreadable schemas not checked.

Retry (`generateToolBridge`): up to 3 attempts. An attempt fails on a parse error, or when
tool_choice is `required`/forced and there is no call. The next prompt = original prompt +
`"\n\nYour previous reply could not be used: " + <error> + ". Reply again with one JSON object
inside a single ```json code fence, exactly matching the output schema above, and set every
required argument."`. All 3 fail → error class `InvalidToolCall` → HTTP 502, OpenAI error body
`{"error":{"message":"gemini did not return a valid tool call after 3 attempts: <last>",
"type":"api_error"}}`. A plain-text reply under `auto` is accepted on the first attempt.
Upstream errors (auth, rate limit, transport) are NOT retried by the bridge: they keep today's
pool/failover handling.

## Streams

| Stream | Owns | Depends on |
|---|---|---|
| S1 bridge core | new `gemini_web2api/tool_bridge.py`, new `tests/test_tool_bridge.py` | — |
| S2 server wiring | `gemini_web2api/server.py`, `gemini_web2api/tools.py`, `README.md`, new `tests/test_tool_bridge_server.py`, the existing tool tests in `tests/test_multi_account_server.py` / `tests/test_modular_sync.py` (only lines asserting the old ```` ```tool_call ```` format) | S1 frozen interface (S2 starts in parallel against it) |

### Frozen interface (S1 writes it, S2 uses it)

```python
# gemini_web2api/tool_bridge.py  (pure functions, stdlib only)
MAX_ATTEMPTS = 3
class InvalidToolCall(Exception): ...          # str(e) = message above

def normalize_tools(tools: list | None) -> list[dict]          # OpenAI chat + Responses flat shape → [{"name","description","parameters"}]
def tool_choice_mode(tool_choice) -> str                        # "none"|"auto"|"required"|"function"
def forced_tool_name(tool_choice) -> str                        # "" unless forced
def render_history(messages: list) -> tuple[str, list]          # (history text, images) Go format above
def build_prompt(tools: list[dict], mode: str, forced: str, history: str) -> str
def parse_reply(text: str, tools: list[dict], forced: str) -> tuple[list[dict], str]
    # -> (calls [{"id","type":"function","function":{"name","arguments"}}], content); raises ValueError(reason)
def retry_suffix(reason: str) -> str
def run_bridge(generate_once, prompt: str, tools, mode, forced) -> tuple[list[dict], str]
    # generate_once(prompt) -> reply text; loops MAX_ATTEMPTS; raises InvalidToolCall

# Google path (same core, Google shapes)
def google_tools(req: dict) -> tuple[list[dict], str, list[str]]   # (tools filtered by allowedFunctionNames, mode, allowed)
def render_google_history(req: dict) -> tuple[str, list]            # functionCall → [Call Tool: n with Input: args], functionResponse → [Tool Result for n]: resp
```
Google mode mapping: `functionCallingConfig.mode` ANY → "required" (or "function" when exactly
one allowed name), NONE → "none", else "auto". Google output: `functionCall {name, args}` parts.

## Requirements

### S1 bridge core
- Implement the interface exactly as above, porting the Go functions; Python `json` with
  `separators=(",", ":")` for compact output.
- `tests/test_tool_bridge.py` ports EVERY Go test intent by name: `ParsesLenientReplies` (4
  sub-cases: raw newlines, nested function with string arguments, `args`, prose with braces
  before the JSON), `RejectsUnusableCalls` (5 sub-cases with the exact error substrings),
  `AllowsEmptyArgumentsWithoutRequiredParameters`, `RepairsInvalidEscapeInArguments` (`\$HOME`
  kept), `RejectsMalformedToolCall` (re-quoted JSX, error not leaked as content),
  `ParsesFencedJSXArguments` (byte-exact), `KeepsPlainTextReply`, `StripsAutoLinkedURLsInArguments`,
  `RetriesUnusableToolCall` (3 replies → 3 prompts, retry prompts contain "Your previous reply
  could not be used"), `RetriesMalformedToolCall` (retry prompt mentions "not valid JSON" and
  "```json code fence"), `FailsInsteadOfFabricatingToolCall` (required + forced, 3 attempts,
  `InvalidToolCall`), `AutoToolChoiceKeepsPlainText` (1 attempt), `BuildPromptUsesAgentFraming`
  and `BuildPromptAsksForCodeFence` (pin the quoted lines), plus history rendering of tool calls
  / tool results / system / images, and the Google mode mapping.

### S2 server wiring
- Chat completions (`_handle_chat`) and Responses (`_handle_responses`): when tools are enabled
  (`tools` non-empty and mode != "none"), build the prompt with `render_history` + `build_prompt`
  and run `run_bridge`, where `generate_once` performs ONE pooled generate (same lease/route/
  failover as today) and returns the text. The account and route chosen for the first attempt
  are reused for retries (pin the leased account for the retry attempts). `InvalidToolCall` →
  502 body above with `X-Gemini-Account`. Response shapes stay as today (`tool_calls`,
  `finish_reason:"tool_calls"`, Responses `function_call` items). `stream:true` with tools:
  today it already buffers; emit a tool-call delta chunk (`index`, `id`, `type`, `function`
  name+arguments, role on the first) per call, then a final chunk `finish_reason:"tool_calls"`,
  then `[DONE]` (Go `CreateChatCompletionStream` case 1); text reply streams as one content
  chunk as today.
- Google `/v1beta` (`_handle_google_generate`) with tools: same bridge via `google_tools` +
  `render_google_history` + `build_prompt` (system instruction rendered as `System: …` at the
  top of history), `run_bridge`, output `functionCall` parts (args as object); `InvalidToolCall`
  → 502 Google-style `{"error":{"code":502,"message":…,"status":"UNAVAILABLE"}}`.
- Remove the old tool prompt/parsers from `tools.py` only where no longer used (keep the image
  helpers and the non-tool `messages_to_prompt` / `google_contents_to_prompt` behaviour exactly);
  requests WITHOUT tools must produce byte-identical prompts (golden test against `main`).
- README "Tool calling" section: the bridge, retries, 502 meaning, history format.

## Acceptance

| AC | Statement |
|---|---|
| AC-1 | Every Go test intent listed in S1 has a passing Python test with the same name intent and the same expected values/substrings. |
| AC-2 | `build_prompt` output for the weather tool + one user message equals a golden string pinned in the test (agent framing, fence instruction, repeated rule, one-line tool spec). |
| AC-3 | Chat, fake upstream replies `["Sure.", '{"tool_calls":[{"name":"done","arguments":{}}]}', <valid>]`, forced `done` → 200 with one `done` call; upstream called 3 times on the SAME account; retry prompts explain the failure. |
| AC-4 | Chat forced/required with only prose replies → 502 after exactly 3 upstream calls, body says what was wrong; no `tool_calls` and no raw JSON in any 200 body. |
| AC-5 | Reply ```` ```json ```` + re-quoted JSX → never returned as assistant content (it is retried); fenced JSX → byte-exact arguments; `[url](url)` in an argument → plain URL. |
| AC-6 | `auto` + plain text reply → 200 text, 1 upstream call, `finish_reason:"stop"`. |
| AC-7 | Responses API: tool call → `function_call` output item with compact JSON arguments; tool result round-trip renders `[Tool Result for ID …]` in the next prompt. |
| AC-8 | Google path: `functionCall` part with args object; ANY + one allowed name forces it; NONE → no bridge; history `functionCall`/`functionResponse` rendered as `[Call Tool: …]`/`[Tool Result for …]`. |
| AC-9 | `stream:true` with tools → tool-call delta chunks + final `tool_calls` chunk + `[DONE]`. |
| AC-10 | Requests without tools (chat, responses, google) produce prompts byte-identical to `main` (golden tests); all 145 existing tests pass (only old-format tool assertions updated, named in the commit). |
| AC-11 | README updated; no real email/cookie/token in any committed file. |
| AC-12 | Gate passes on main after merge (3 runs); S1 and S2 ran in parallel in separate worktrees. |

## Decisions already made (do not ask)

- Port the Go bridge as-is (prompt text, 3 attempts, 502), for chat, Responses and Google paths.
- Retries stay on the account that served the first attempt.
- No feature flag: the bridge replaces the old ```` ```tool_call ```` format (A/B: 15/15 vs 10/15).

## Not in

- JSON mode / `response_format` (Go `openai_json_mode.go`), Claude API, canvas/music/video.
- Changes to the account pool, catalog, routing, timeouts.
- Deploy / restart on wiink-1 (Nyx does it after acceptance, with the owner's OK).

## Clarifications (run g2a-toolbridge)

- C1: S2 ran in parallel with S1 against a temporary stub `gemini_web2api/tool_bridge.py` with the frozen signatures; when merging `main` after S1, S1's real module replaced the stub (no stub remains).
- C2: Retry pinning: attempt 1 goes through the normal pooled lease/failover; the account (and dynamic route) that served attempt 1 is pinned for attempts 2-3. Upstream errors during any attempt keep today's pool/failover handling and are not counted as bridge attempts.
- C3: Image uploads are cached per account across bridge attempts (uploaded once, reused on retries).
- C4: The root `gemini_web2api.py` single-file script is out of scope and unchanged.
