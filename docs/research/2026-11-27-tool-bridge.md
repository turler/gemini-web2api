# Research: tool calling, current gateway vs the Go "tool bridge" (2026-11-27)

Go reference: `ntthanh2603/gemini-web-to-api` commit `0b172b2`,
`internal/modules/openai/openai_service.go` (`buildToolBridgePrompt`, `generateToolBridge`,
`parseToolBridgeOutput`, `decodeToolBridgePayload`, `normalizeArguments`,
`checkRequiredArguments`), `internal/commons/utils/utils.go` (`StripCodeFence`,
`StripAutoLinkedURLs`, `ExtractFirstJSONObject`, `EscapeJSONStringControlChars`),
`internal/modules/openai/dto/openai_dto.go` (`[Call Tool: …]` / `[Tool Result for ID …]`),
`openai_controller.go` (`ErrInvalidToolCall` → 502). Tests: `openai_tool_bridge*_test.go`.

## 1. What differs

| Aspect | Current gateway (`tools.py`) | Go tool bridge |
|---|---|---|
| Framing | "# Tool Use … You can call the following tools" (second person) | Third person: "write the next message of a software agent … the program, not you, executes the functions". Gemini Web refuses prompts that say *it* has tools. |
| Output shape | One or more ```` ```tool_call ```` fences, `{"name","arguments"}` | ONE ```` ```json ```` fence holding `{"tool_calls":[…]}` OR `{"content":"…"}` |
| Fence reason | — | Gemini Web rewrites HTML/JSX attributes in unfenced text (`at={x}` → `at="{x}"`), breaking JSON; fenced text is left alone |
| Rule position | Rules only before the conversation | Rules before, and repeated after "(End of conversation.)" |
| Tool spec | Pretty JSON array | One line per tool: `- name: … \| description: … \| parameters: <compact schema>` |
| History | `[Assistant]: ```tool_call …` / `[Tool result for <name>]` | `[Call Tool: <name> with ID <id> and Input: <args>]` / `[Tool Result for ID <id>]: …` |
| Parsing | Regex for exact fence; `json.loads` or silently dropped | Strip auto-links `[url](url)`, strip fence, decode; else scan every `{` for the first bridge object; repair raw control chars + invalid backslash escapes; accept `arguments`/`args`/`parameters`/`input` and nested `{"function":{…}}`; string arguments decoded |
| Validation | none (bad JSON → dropped, text leaks) | unknown tool names skipped; `tool_choice` forced name enforced; arguments must be a JSON object; required args (nested) checked; malformed `"tool_calls"` JSON is an ERROR, never leaked as text |
| Retry | none | up to 3 attempts, each re-prompt says what was wrong; `required`/forced choice with no call = error; all fail → 502 `ErrInvalidToolCall` (never fabricates a call) |

## 2. Live A/B (wiink-1, `gemini-auto`, 3 runs each, 2026-11-27)

A = gateway as deployed (`tools` → `tool_calls`). B = Go bridge prompt + Go-style parser, sent
as plain chat, FIRST attempt only (no retry). Script: `docs/research/scripts/tool_bridge_ab.py`.

| Scenario | A | B |
|---|---|---|
| weather (simple, auto) | 3/3, 7.4 s | 3/3, 6.8 s |
| forced tool, nested required object | 2/3 (once replied with prose) | 3/3 |
| JSX in an argument (`<Clock at={at} label="t" />`) | 2/3 (once prose, JSX re-quoted `at="{at}"`) | 3/3, exact |
| URL in an argument | **0/3** ("I do not have a fetch_url tool…", URL auto-linked) | 3/3, exact URL |
| answer after a tool result (text expected) | 3/3, 17.4 s | 3/3, 47.7 s (one slow Neon-like outlier pulls the median) |
| **Total** | **10/15** | **15/15** |

The A failures are exactly the cases the Go code was written for: refusal under "you have
tools" framing, unfenced JSX re-quoting, and auto-linked URLs.

## 3. Consequence

Port the Go bridge (prompt, parser, validation, retry, history format, 502 on unusable call)
for the OpenAI chat and Responses paths, and the same prompt/parser shape for the Google
`/v1beta` path (Go `gemini/gemini_service.go` uses the same bridge with `functionCall`).
