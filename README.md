# gemini-web2api

<p align="center">
  <img src="logo.png" width="200" alt="gemini-web2api logo">
</p>

[中文文档](README_CN.md)

Convert Google Gemini's web interface into an OpenAI-compatible API. Zero cost, cross-platform, single file.

## Features

- **Optional API Keys**: no auth when `api_keys` is empty, OpenAI-style Bearer auth when configured
- **OpenAI Compatible**: Drop-in replacement for `/v1/chat/completions` and `/v1/models`
- **Tool Calling**: Full function calling support (OpenAI format)
- **Multiple Models**: Flash (3.6), Extended Thinking (20k+ char output), Pro, Auto, Lite
- **Thinking Depth**: Adjustable via `@think=N` suffix (0=deepest, 4=shallowest)
- **Web Search**: Built-in internet access (Gemini's native search)
- **Cross-Platform**: Pure Python, single optional dependency (`httpx` for streaming)
- **Streaming**: SSE streaming support via `httpx`
- **Codex CLI**: Responses API (`/v1/responses`) for OpenAI Codex integration
- **Gemini CLI**: Google native API (`/v1beta/models`) for Gemini CLI compatibility

## Quick Start

```bash
pip install httpx
python gemini_web2api.py
```

Server starts at `http://localhost:8081/v1`.

## Generated images

When Gemini generates an image, the reply text contains it inline as a markdown data URL:

```
![generated image](data:image/jpeg;base64,...)
```

- Works on every endpoint that returns text (`/v1/chat/completions`, `/v1/responses`, Google native). No new fields.
- The image is downloaded server-side with the account cookies, because Google's URL returns 403 to anyone else. It is the up-to-2048px JPEG rendition.
- Image generation needs a signed-in account.
- With streaming, the data URL arrives split over several `content` deltas; concatenate them before decoding.
- If the download fails you get `[Image was generated but could not be downloaded]` instead.
- Data URLs you send back as chat history are replaced with `[generated image]` before reaching Gemini, and are not counted in `usage`.

Decode in Python:

```python
import base64, re
b64 = re.search(r"data:image/\w+;base64,([A-Za-z0-9+/=]+)", content).group(1)
open("out.jpg", "wb").write(base64.b64decode(b64))
```

## Client Configuration

### Cherry Studio / ChatBox / any OpenAI client

| Field | Value |
|-------|-------|
| Base URL | `http://localhost:8081/v1` |
| API Key | any `api_keys` value from `config.json`; anything if not configured |
| Model | `gemini-3.5-flash-thinking` |

### curl

#### bash / macOS / Linux

```bash
curl http://localhost:8081/v1/chat/completions \
  -H "Content-Type: application/json" \
  -H "Authorization: Bearer sk-your-key" \
  -d '{"model":"gemini-3.5-flash","messages":[{"role":"user","content":"Hello!"}]}'
```

#### PowerShell (Windows)

```powershell
curl.exe --% http://127.0.0.1:8081/v1/chat/completions -H "Content-Type: application/json" -H "Authorization: Bearer sk-your-key" -d "{\"model\":\"gemini-3.5-flash\",\"messages\":[{\"role\":\"user\",\"content\":\"Hello!\"}]}"
```

> Note: On Windows PowerShell, use `curl.exe` and `--%` so PowerShell does not reinterpret JSON quoting or curl options.

### OpenAI Python SDK

```python
from openai import OpenAI
client = OpenAI(base_url="http://localhost:8081/v1", api_key="sk-your-key")
resp = client.chat.completions.create(
    model="gemini-3.5-flash-thinking",
    messages=[{"role": "user", "content": "Explain quantum computing"}]
)
print(resp.choices[0].message.content)
```

### Gemini CLI

```bash
export GEMINI_API_KEY=none
export GOOGLE_GEMINI_BASE_URL=http://localhost:8081
gemini
```

Supports Google native API endpoints:
- `GET /v1beta/models` — list models
- `POST /v1beta/models/{model}:generateContent` — non-streaming
- `POST /v1beta/models/{model}:streamGenerateContent` — streaming (SSE)

## Available Models

### Multi-account mode (dynamic model catalog — default)

In multi-account mode (`"model_catalog": "dynamic"`), the gateway discovers each configured account's real Gemini Web model picker catalog via RPC `otAQ7b` on startup and on every session refresh.

- **`GET /v1/models`**, **`GET /v1beta/models`**, and **`GET /`** list only the discovered canonical model names (the union across configured accounts).
- **Canonical names & catalog aliases**: each discovered entry gets a canonical `gemini-<slug(display)>` name plus aliases derived from its internal model id, category, and display name (for example):

| Canonical name (`GET /v1/models`) | Example catalog aliases accepted | Category |
|---|---|---|
| `gemini-auto` | `auto`, internal model id | `Auto` |
| `gemini-everyday-help` | `gemini-4-hydrogen`, `4-hydrogen`, `everyday-help`, internal id | `4 Hydrogen` |
| `gemini-deeper-analysis` | `gemini-neon`, `neon`, `deeper-analysis`, internal id | `Neon` |
| `gemini-code-complex-work` | `gemini-carbon`, `carbon`, `code-complex-work`, internal id | `Carbon` |

- **Default model**: when a request omits `"model"`, dynamic mode defaults to `gemini-auto` (unless `default_model` is explicitly configured).
- **Strict validation (old hard-coded names removed)**: unknown, ambiguous, or legacy hard-coded names (`gemini-3.7-flash`, `gemini-3.6-flash`, `gemini-3.5-flash`, `gemini-3.5-flash-thinking`, `gemini-3.5-flash-thinking-lite`, `gemini-3.1-pro`, `gemini-3.1-pro-enhanced`, `gemini-flash-lite`) are rejected with HTTP `400` listing the available canonical names (no legacy alias map and no silent fallback). If no account has a discovered catalog yet, requests return HTTP `503`.
- **Per-account availability**: if a leased account's catalog does not include the requested model, unpinned requests fail over to another account without penalizing the first account; pinned requests return HTTP `400`.
- **Thinking depth**:
  - OpenAI `/v1/chat/completions` and `/v1/responses`: pass `reasoning_effort` (or `reasoning.effort` on `/v1/responses`) with `"none"`, `"minimal"`, `"low"` (default), `"medium"`, `"high"`, or `"xhigh"`. Any other value returns HTTP `400`.
  - Google `/v1beta/models/{model}:generateContent` / `:streamGenerateContent`: pass `generationConfig.thinkingConfig.thinkingBudget` (`<= 0` → low, `<= 8192` → medium, `> 8192` → high; non-integer → HTTP `400`).
  - The legacy `@think=N` suffix is deprecated and ignored in dynamic mode (stripped with a single log warning).
- **Static escape hatch**: set `"model_catalog": "static"` in multi-account config to restore the legacy static table below.

### Single-account mode (and `"model_catalog": "static"`)

| Model | Description | Output |
|-------|-------------|--------|
| `gemini-3.6-flash` | All-around model (latest) | ~12k chars |
| `gemini-3.5-flash` | Alias for gemini-3.6-flash | ~12k chars |
| `gemini-3.5-flash-thinking` | Extended thinking, longest output | **~20k chars** |
| `gemini-3.5-flash-thinking-lite` | Adaptive thinking depth | ~15k chars |
| `gemini-3.1-pro` | Advanced math & code (needs cookie) | ~12k chars |
| `gemini-auto` | Auto model selection | varies |
| `gemini-flash-lite` | Fastest answers, lightweight | ~10k chars |

#### Thinking Depth (single-account / static mode)

Append `@think=N` to any model name:

```
gemini-3.5-flash-thinking@think=0   # deepest (default)
gemini-3.5-flash-thinking@think=2   # medium
gemini-3.5-flash-thinking@think=4   # shallowest
```

## Optional: Cookie for Pro

Anonymous access works for all models, but `gemini-3.1-pro` routes to Flash without authentication. To get real Pro routing, you need a **Gemini Advanced (paid subscription)** account cookie:

```bash
python gemini_web2api.py --cookie-file cookie.txt
```

### How to get cookies

1. Open Chrome, go to [gemini.google.com](https://gemini.google.com) and sign in with a **Gemini Advanced** Google account
2. Open DevTools (F12) → Application → Cookies → `https://gemini.google.com`
3. Copy these cookie values: `SID`, `HSID`, `SSID`, `APISID`, `SAPISID`, `__Secure-1PSID`
4. Create `cookie.txt` in this format:

```
SID=your_sid_value; HSID=your_hsid_value; SSID=your_ssid_value; APISID=your_apisid_value; SAPISID=your_sapisid_value; __Secure-1PSID=your_1psid_value
```

Or use the JSON format:
```json
{"cookie": "SID=xxx; HSID=xxx; SSID=xxx; APISID=xxx; SAPISID=xxx; __Secure-1PSID=xxx", "sapisid": "your_sapisid_value"}
```

**Alternative (browser extension)**: Use any "Export Cookies" extension to export cookies for `gemini.google.com` in Netscape format, then convert to the single-line format above.

### Authenticated account path and XSRF token

If the signed-in Gemini page URL contains an account index, such as:

```
https://gemini.google.com/u/1/app/...
```

set `auth_user` to that index. Authenticated web requests may also require the page XSRF token. In the rendered Gemini page source, this token is exposed as `SNlM0e`; pass it as `xsrf_token` in `config.json`. The server sends it as the `at` form field.

Example:

```json
{
  "cookie_file": "/app/cookie.txt",
  "auth_user": "1",
  "xsrf_token": "AOOh0P...",
  "gemini_bl": "boq_assistant-bard-web-server_YYYYMMDD.xx_p0"
}
```

If authenticated requests return HTTP 400 with an `xsrf` error, refresh Gemini Web, update `xsrf_token`, and make sure `auth_user` matches the `/u/<index>/` part of the browser URL.

Pro routing requires **Gemini Advanced** (paid subscription). A free Google account cookie will authenticate but silently fall back to Flash.

## Configuration

Create `config.json` in the same directory:

```json
{
  "port": 8081,
  "host": "0.0.0.0",
  "retry_attempts": 3,
  "retry_delay_sec": 2,
  "request_timeout_sec": 180,
  "gemini_bl": "boq_assistant-bard-web-server_20260716.08_p0",
  "auth_user": null,
  "xsrf_token": null,
  "api_keys": ["sk-your-key"],
  "cookie_file": null,
  "proxy": null,
  "log_requests": true,
  "temporary_chats": false
}
```

Set `temporary_chats` to `true` to use Gemini Web temporary chats instead of
persisting conversations to the account history.

When `api_keys` is `[]`, authentication is disabled. When one or more keys are set, `/v1/*` endpoints require `Authorization: Bearer <key>` or `x-api-key: <key>`.

## Multi-account mode (Brave CDP)

To spread chat, Responses API, Google native, and tool-calling traffic across multiple Google accounts, configure `"accounts"` in `config.json` and run the modular package (`python -m gemini_web2api --config ...`). When `"accounts"` is unset or `null`, the server runs in single-account mode with zero behavior change.

See [`deploy/config.multi.example.json`](deploy/config.multi.example.json) for a ready-to-use multi-account configuration and [`deploy/README.md`](deploy/README.md) for the systemd `--user` deployment checklist.

> **Note:** In both single-account and multi-account modes, HTTP `401`/`403`/`429` and `BardErrorInfo` responses are no longer retried by the internal retry loop; they are raised immediately as typed errors (`UpstreamAuthError` / `UpstreamRateLimited`) so the pool can handle refresh and failover.

### Multi-account configuration keys

| Key | Default | Description |
|-----|---------|-------------|
| `accounts` | `null` | Enables multi-account mode when set. Accepts `"a@gmail.com:4,b@gmail.com:2"`, a list of `"email:u"` strings, or a list of `{"email": "...", "u": 4}` objects. |
| `forbidden_accounts` | `[]` | Emails that must never be used in the pool (case-insensitive). Startup fails if one appears in `accounts`; pinning one gives `400`. Keep real addresses here, in your private config, not in the repo. |
| `cookie_source` | `"file"` | `"cdp"` (read cookies live from Brave CDP) or `"file"` (shared cookie file). |
| `cdp_url` | `"http://127.0.0.1:19222"` | Brave CDP HTTP endpoint used to discover the browser WebSocket (`<cdp_url>/json/version`). |
| `account_max_concurrency` | `2` | Maximum concurrent in-flight requests leased per account. |
| `account_cooldown_sec` | `60` | Cooldown duration (seconds) after an upstream rate-limit (`429` / `BardErrorInfo`). |
| `cookie_refresh_sec` | `300` | In-memory cache TTL and background refresh interval (seconds) for cookies and per-account session tokens. |
| `acquire_timeout_sec` | `120` | Maximum seconds a request waits for a busy account slot before returning `503`. |
| `max_failover` | `1` | Maximum additional accounts tried on rate-limit or auth failures before the first byte is sent (unpinned requests only). |
| `model_catalog` | `"dynamic"` | `"dynamic"` (discover per-account models via `otAQ7b`, reject unknown/legacy names with `400`) or `"static"` (legacy hard-coded `MODELS` table escape hatch). |
| `model_catalog_ttl_sec` | `900` | Per-account discovered model catalog cache TTL (seconds); positive number. |

In multi-account mode, legacy single-account keys (`auth_user`, `xsrf_token`, non-default `gemini_bl`) are ignored with a startup warning.

### Cookie safety rules

- **Read-only CDP:** The only CDP method ever sent is `Storage.getCookies` (no `Storage.setCookies`, no `Network.*`, no `Target.*`). The proxy never writes back to Brave.
- **No cookie rotation:** `RotateCookies` is never called.
- **No disk persistence:** Cookies and `Set-Cookie` updates are held strictly in memory and never written to disk.
- **No cookie logging:** Cookie values are never written to logs, error responses, or `/v1/accounts`.
- **Account verification:** Each `/u/<N>/app` bootstrap verifies that the expected Gmail address is the sole Gmail address on the page; any mismatch immediately marks that account `invalid`.

### Account pinning and response header

- Every response in multi-account mode (both JSON and SSE streaming) includes the response header `X-Gemini-Account: <email>` identifying which account served the request.
- Clients may pin a request to a specific configured account using either:
  - the top-level JSON body field `"account": "user@gmail.com"` (stripped before prompt building), or
  - the request header `X-Gemini-Account: user@gmail.com`.
- When both are supplied, the JSON body `"account"` field takes precedence.
- Pinned requests never fail over to another account.

### Status endpoints and error codes

- `GET /v1/accounts` (requires API key when `api_keys` is configured): returns `{"object": "list", "data": [...]}` with per-account `email`, `u`, `status` (`ok` | `cooldown` | `invalid`), `in_flight`, `cooldown_remaining_sec`, `last_error`, `last_ok_age_sec`, and (in dynamic catalog mode) `models` (count), `catalog_age_sec`, and `catalog_error` (never cookies, tokens, or internal model ids). Returns `404` in single-account mode.
- `GET /healthz` (no auth required):
  - Multi-account mode: `200 {"ok": true, "accounts_ok": <n>}` when at least one account is `ok`, otherwise `503 {"ok": false, "accounts_ok": 0}`.
  - Single-account mode: `200 {"ok": true}`.
- Error responses:
  - `400` `{"error": {"code": "invalid_request", "message": "..."}}`: unknown or forbidden `"account"` / `X-Gemini-Account` pin.
  - `503` `{"error": {"code": "no_account_available", "message": "..."}}`: no usable account available, acquire timeout reached, or a pinned account failed/is unavailable.
  - `502` `{"error": {"message": "upstream error: ..."}}`: upstream failure or failover budget exhausted.

## Docker

```bash
cp config.example.json config.json
docker build -t gemini-web2api .
docker run -d --name gemini-web2api -p 8081:8081 -v ./config.json:/app/config.json gemini-web2api
```

Or use Docker Compose:

```bash
cp config.example.json config.json
docker compose up -d
```

To mount a cookie file:

```bash
docker run -d --name gemini-web2api -p 8081:8081 -v ./config.json:/app/config.json -v ./cookie.txt:/app/cookie.txt gemini-web2api
```

Set `"cookie_file": "/app/cookie.txt"` in `config.json`.

> **Note**: If you get empty responses (`content: null`) with Docker's default bridge network, switch to host networking: `docker run --network host ...` or add `network_mode: host` in your compose file. This is caused by Gemini's upstream rejecting requests from certain Docker NAT IP ranges.

## Proxy

If you cannot access `gemini.google.com` directly (connection timeout), configure a proxy:

**Method 1: CLI argument**
```bash
python gemini_web2api.py --proxy http://127.0.0.1:7890
```

**Method 2: config.json**
```json
{"proxy": "http://127.0.0.1:7890"}
```

**Method 3: Environment variable** (auto-detected)
```bash
export HTTPS_PROXY=http://127.0.0.1:7890
python gemini_web2api.py
```

Works with Clash, V2Ray, Shadowsocks, or any HTTP proxy.

## Tool Calling

Tool calling is supported across `/v1/chat/completions` (non-streaming and `stream: true` tool-call delta chunks), `/v1/responses` (`function_call` / `function_call_output` items), and the Google native `/v1beta/models/{model}:generateContent` / `:streamGenerateContent` endpoints.

```python
resp = client.chat.completions.create(
    model="gemini-3.5-flash",
    messages=[{"role": "user", "content": "What's the weather in Tokyo?"}],
    tools=[{
        "type": "function",
        "function": {
            "name": "get_weather",
            "description": "Get weather for a city",
            "parameters": {"type": "object", "properties": {"city": {"type": "string"}}, "required": ["city"]}
        }
    }]
)
```

### How the Tool Bridge Works

- **Third-person agent framing & fenced JSON**: When `tools` are provided (and `tool_choice` is not `"none"`, or Google `functionCallingConfig.mode` is not `"NONE"`), the gateway wraps the conversation in a third-person software-agent prompt and asks Gemini to reply with a single ```` ```json ```` code fence containing either `{"tool_calls":[...]}` or `{"content":"..."}`, repeating the output rule after the conversation.
- **Lenient parsing & validation**: The parser unwraps Gemini auto-linked URLs (`[url](url)`), strips code fences, repairs unescaped control characters and invalid backslash escapes inside JSON strings, validates tool names and forced choices, enforces object arguments, and recursively checks required schema parameters.
- **Retries & account affinity**: If a reply is malformed, names an unknown/disallowed tool, misses a required argument, or returns plain text when `tool_choice` is `"required"` or forced, the gateway appends a failure explanation to the original prompt and retries up to **3 attempts** on the **same account** and route that served attempt 1. Upstream auth or rate-limit errors still use the account pool's normal failover.
- **HTTP `502` error semantics**: If all 3 attempts fail to produce a usable tool call, the gateway returns HTTP `502` instead of fabricating arguments or leaking raw JSON as assistant text:
  - OpenAI (`/v1/chat/completions`, `/v1/responses`): `{"error":{"message":"gemini did not return a valid tool call after 3 attempts: <reason>","type":"api_error"}}`
  - Google (`/v1beta`): `{"error":{"code":502,"message":"gemini did not return a valid tool call after 3 attempts: <reason>","status":"UNAVAILABLE"}}`
  - In multi-account mode, the `X-Gemini-Account` response header identifies the account used.
- **Conversation history format**: Earlier assistant calls are rendered as `[Call Tool: <name> with ID <id> and Input: <arguments>]` (Google: `[Call Tool: <name> with Input: <args>]`) and tool results as `[Tool Result for ID <id>]: <content>` (Google: `[Tool Result for <name>]: <response>`).
- **Non-tool pass-through**: Requests without `tools` (or with `tool_choice: "none"` / Google `mode: "NONE"`) bypass the tool bridge completely.

## Image Input

OpenAI-style multimodal messages are supported for Chat Completions and the
Responses API. Use either HTTP(S) image URLs or base64 data URLs:

```python
resp = client.chat.completions.create(
    model="gemini-3.6-flash",
    messages=[{
        "role": "user",
        "content": [
            {"type": "text", "text": "Describe this image"},
            {"type": "image_url", "image_url": {"url": "https://example.com/image.png"}}
        ]
    }]
)
```

## Limitations

- **Image upload may require cookies**: Multimodal input uses Gemini Web's image upload endpoint. If anonymous upload fails, configure a Gemini cookie.
- **Not real Pro/Ultra**: Without a paid subscription cookie, `gemini-3.1-pro` routes to the same Flash model. The "Pro" label is a UI preference, not a backend model switch.
- **Single-turn only**: Each request is an independent conversation. Multi-turn context is simulated by including previous messages in the prompt.
- **Rate limits**: Google may throttle high-frequency requests. The server retries automatically but sustained heavy use may be blocked.

## Requirements

- Python 3.8+
- `httpx` (`pip install httpx`) — used for streaming requests
- Network access to `gemini.google.com` (proxy/VPN may be needed in some regions)

## How It Works

This tool reverse-engineers Google Gemini's web StreamGenerate protocol. It sends requests to the same endpoint that the Gemini web app uses, converting between OpenAI's API format and Gemini's internal protobuf-like format.

The model selection is controlled by field `[79]` in the request payload, mapped from Gemini's frontend JavaScript source (`MODE_CATEGORY` enum).

## Acknowledgments

- Inspired by the open-source API proxy ecosystem

## License

MIT

---

## 致谢

本项目的开发 agent 能力由 [GenericAgent](https://github.com/lsdefine/GenericAgent) 提供。

### 🚩 友情链接

[![GenericAgent](https://img.shields.io/badge/Agent_Framework-GenericAgent-orange?style=for-the-badge&logo=github)](https://github.com/lsdefine/GenericAgent)
[![LinuxDo](https://img.shields.io/badge/社区-LinuxDo-blue?style=for-the-badge)](https://linux.do/)
