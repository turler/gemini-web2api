# Research: dynamic Gemini Web model catalog (2026-11-27)

Measured on wiink-1 with the three configured accounts (cookies read over CDP, never stored).
Raw dumps stay outside the repo on wiink-1 (`~/g2a-models-probe.json`). This repo is public:
no email, cookie or token appears here.

## 1. Why the static table is wrong

`gemini_web2api/models.py` hard-codes 9 names (`gemini-3.7-flash` … `gemini-flash-lite`) and
selects a model only through the payload's numeric `mode` (inner[79]) plus `think` (inner[17]).
The Gemini Web picker today offers four entries that are not in that table, and an unknown
request name silently falls back to `gemini-3.6-flash`.

## 2. Discovery RPC `otAQ7b` (same as the Go reference)

Go reference: `ntthanh2603/gemini-web-to-api`, commit `0b172b2`,
`internal/modules/providers/gemini_models.go` (`fetchGeminiModels`, `parseGeminiModelsReport`,
`geminiAccountCapacity`, `geminiModelNames`, `resolveGeminiModel`).

Request: `POST https://gemini.google.com/u/<N>/_/BardChatUi/data/batchexecute`
query `rpcids=otAQ7b&hl=en&_reqid=<5 digits>&rt=c&source-path=/u/<N>/app&bl=<cfb2h>[&f.sid=<FdrFJe>]`,
form `at=<SNlM0e>&f.req=[[["otAQ7b","[]",null,"generic"]]]`, headers
`x-goog-ext-525001261-jspb: [1,null,null,null,null,null,null,null,[4,5,6,8],null,null,null,null,null,null,null,"<GEN UUID upper>"]`,
`x-goog-ext-73010989-jspb: [0]`, plus the usual cookie / origin / `X-Same-Domain`.

Answer: XSSI-guarded length-prefixed frames; the record `["wrb.fr","otAQ7b","<json>",...]`.
Inside the status list (25 items measured):

| index | content measured (all 3 accounts identical) |
|---|---|
| 14 | absent here (Go: must be 1000 when present; another account once returned 1040) |
| 15 | model entries (4) |
| 16 | tier flags `[8, 0, 38]` |
| 17 | capability flags (125 numbers; none of 115 / 106 / 19) |

Model entries (20 items each):

| [0] model id | [1] category | [11] display | [17] number | [9] |
|---|---|---|---|---|
| `8c46e95b1a07cecc` | `Auto` | `Auto` | 6 | 1 |
| `56fdd199312815e2` | `4 Hydrogen` | `Everyday help` | 1 | 20 |
| `e6fa609c3fa255c0` | `Neon` | `Deeper analysis` | 3 | 4 |
| `95a4c0abcba24364` | `Carbon` | `Code & complex work` | 8 | 44 |

Capacity (Go `geminiAccountCapacity`, flag priority): tiers 21 → (1, field 13); 22 → (2, 13);
capability 115 → (4, 12); tier 16 or capability 106 → (3, 12); tier 8 or capability 19 → (2, 12);
else (1, 12). Measured flags give **capacity 2, field 12**.

## 3. Selecting a model in StreamGenerate (Go `buildGeminiModelHeaders`), verified live

Header `x-goog-ext-525001261-jspb` = list of `17 + (field-12)` items: `[0]=1`, `[4]=<model id>`,
`[7]=0`, `[8]=[4,5,6,8]`, `[field-1]=capacity`, `[14+off]=<model number>`,
`[15+off]=<thinking level>`, `[16+off]=<GEN UUID>`; plus `x-goog-ext-525005358-jspb: ["<request
uuid upper>",1]`, `x-goog-ext-73010989-jspb: [0]`, `x-goog-ext-73010990-jspb: [0,0,0]`.
Body: inner[79] = model number, inner[80] = thinking level, inner[59] = the same request uuid.
Thinking level enum (Go `ParseThinkingLevel`): low=1 (default), medium=4, high=2; OpenAI
`reasoning_effort` none/minimal → low, xhigh → high.

Live check, account `/u/4`, prompt "Reply with exactly one word: pong", one call each:

| request | latency | reply | model id echoed in the raw answer |
|---|---|---|---|
| no model header (current gateway behaviour) | 12.1 s | pong | none |
| Auto (num 6) | 5.4 s | pong | `8c46e95b1a07cecc` |
| 4 Hydrogen (num 1) | 5.0 s | pong | `56fdd199312815e2` |
| Neon (num 3) | 263.9 s (outlier) | pong | `e6fa609c3fa255c0` |
| Carbon (num 8) | 15.1 s | pong | `95a4c0abcba24364` |
| Neon, thinking high (2) | 6.6 s | pong | `e6fa609c3fa255c0` |
| bogus id `0000000000000000` | 8.2 s | pong | `56fdd199312815e2` (server fell back to Hydrogen silently) |

So: the echo of the model id proves routing; an unknown id is NOT an error upstream (silent
fallback), which is why the gateway must validate names itself.

## 4. Consequences for the design

- Discover per account (each account's catalog and capacity can differ), cache with a TTL,
  re-discover on session refresh.
- Route with header + inner[79]/inner[80] exactly as above; never send a model id that was not
  discovered for that account.
- The Neon outlier (264 s) is longer than the gateway's `request_timeout_sec` default is
  intended for; no change proposed, just noted.
