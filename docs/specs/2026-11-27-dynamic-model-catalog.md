# Master spec: dynamic model catalog like the Go reference (gemini-web2api)

Status: approved by the owner 2026-11-27 (old model names removed → 400, no alias map). Read
`docs/research/2026-11-27-dynamic-model-catalog.md` FIRST: every RPC index, header layout and
number below comes from it (measured live on 3 accounts) and from the Go reference
`ntthanh2603/gemini-web-to-api` commit `0b172b2`, `internal/modules/providers/gemini_models.go`
and `gemini_service.go` (`buildGeminiModelHeaders`, `ParseThinkingLevel`). Port that logic; do
not re-derive the protocol.

Goal: in multi-account mode the gateway lists and routes the models each account's Gemini Web
picker really offers (today: Auto, 4 Hydrogen, Neon, Carbon), discovered with RPC `otAQ7b`,
instead of the stale hard-coded table in `models.py`. Unknown names are rejected (400) instead
of silently falling back. The old hard-coded names are removed: a request using one gets 400
(owner decision 2026-11-27). No new
dependency (stdlib + the existing optional `httpx`).

Gate for every stream and for main:
`env -i PATH=/usr/bin:/bin HOME=/nonexistent /usr/bin/python3 -m unittest discover -s tests`
(97 tests OK on `main` `11a8fb6`, measured 2026-11-27). System Python only: `httpx` and
`websockets` are NOT installed there, keep their imports lazy and fake them in tests.

Lead environment: the sandbox has no network. Gemini, Brave and the CDP tunnel are NEVER
contacted; all HTTP goes through injectable callables (the pattern `AccountSession(http_get=...)`
already uses) and the recorded answer `tests/fixtures/otAQ7b_answer.txt` (a real `otAQ7b`
answer, measured 2026-11-27, no secret in it). No deploy, no restart. This repo is PUBLIC:
tests, docs and examples use only fake emails (`*@example.com`); never write a real address.

deploy: none (kickoff uses `--deploy no`). The only remote is the local source repo.

## Ground truth (from the research doc; do not re-derive)

- Discovery request/answer exactly as research §2 (Go `fetchGeminiModels` /
  `parseGeminiModelsReport`): batchexecute `otAQ7b`, `f.req=[[["otAQ7b","[]",null,"generic"]]]`,
  `x-goog-ext-525001261-jspb` = 17 items `[0]=1, [8]=[4,5,6,8], [16]=<GEN uuid upper>`,
  `x-goog-ext-73010989-jspb: [0]`, query `rpcids, hl=en, _reqid, rt=c, source-path=/u/<N>/app,
  bl`, `f.sid` when the app page has `"FdrFJe":"..."`. Answer: XSSI `)]}'` + length-prefixed
  JSON frames; collect every `["wrb.fr"|"er","otAQ7b",...]`; record[5][0] non-zero → session
  rejected; status = JSON of record[2]; status[14] present and != 1000 → account cannot select
  models; entries = status[15]; per entry id = first string of [0], category = first of [1],[10],
  display = first of [11],[19],[1], number = [17] else [9] else 1 (must be int > 0); skip and
  report malformed/duplicate entries; capacity from status[16]/status[17] by Go
  `geminiAccountCapacity` priorities. Measured fixture → 4 models, capacity (2, 12).
- Public names: Go `geminiModelNames` (canonical = `gemini-` + slug(display or category),
  aliases = id, category, display, their slugs and `gemini-` prefixed slugs, `gemini-<version>-
  <category>` when display has a number; collision → suffix `-<first 8 chars of id>`). For the
  fixture that gives canonical `gemini-auto`, `gemini-everyday-help`, `gemini-deeper-analysis`,
  `gemini-code-complex-work` with aliases incl. `gemini-4-hydrogen`, `gemini-neon`,
  `gemini-carbon` (the lead derives the exact lists from the port and pins them in a test).
- Resolution: Go `resolveGeminiModel` (canonical name or id first, then exact alias; >1 match →
  ambiguous error; none → unsupported error listing available names, with the `gemini-auto` /
  `reasoning_effort` hint when Auto is listed; empty catalog → "unavailable").
- Routing a generate call (research §3, verified live: the raw answer echoes the model id):
  header `x-goog-ext-525001261-jspb` built like Go `buildGeminiModelHeaders`
  (`17 + (field-12)` items; [0]=1, [4]=id, [7]=0, [8]=[4,5,6,8], [field-1]=capacity,
  [14+off]=number, [15+off]=thinking, [16+off]=GEN), plus `x-goog-ext-525005358-jspb:
  ["<request uuid>",1]`, `x-goog-ext-73010989-jspb: [0]`, `x-goog-ext-73010990-jspb: [0,0,0]`;
  body inner[79] = number, inner[80] = thinking, inner[59] = the same request uuid. Thinking:
  low=1 (default), medium=4, high=2; `reasoning_effort` none/minimal → low, xhigh → high,
  anything else → 400. Upstream silently falls back on an unknown id, so never send an id that
  was not discovered for THAT account.
- GEN uuid: one per account session, kept across refreshes (Go keeps `generationID`).

## Streams

| Stream | Owns | Depends on |
|---|---|---|
| S1 catalog + routing | new `gemini_web2api/catalog.py`, `gemini_web2api/session.py` (add `sid` + `gen_id` to `SessionInfo`, nothing else), `gemini_web2api/gemini.py` (routing only: `_build_payload`, `_build_headers`, `generate`, `generate_stream` gain an optional `route`), new `tests/test_catalog.py`, new `tests/test_routing.py`, `tests/fixtures/otAQ7b_answer.txt` (read only) | — |
| S2 server + config | `gemini_web2api/server.py`, `gemini_web2api/config.py`, `gemini_web2api/models.py`, `README.md`, `deploy/config.multi.example.json`, new `tests/test_dynamic_models_server.py` | S1's frozen interface below (S2 starts in parallel against fakes of it) |

Shared files: `gemini.py` / `session.py` belong to S1 only; `server.py` / `config.py` to S2
only. Existing tests stay green; a stream may update an existing test only for a behaviour this
spec changes on purpose (unknown model → 400), and says so in its commit message.

### Frozen interface (S1 writes it, S2 uses it)

```python
# gemini_web2api/catalog.py
@dataclass(frozen=True)
class CatalogModel:
    name: str            # canonical public name
    model_id: str        # internal id, e.g. "8c46e95b1a07cecc"
    number: int          # [17] / [9] / 1
    capacity: int
    capacity_field: int  # 12 or 13
    display: str
    category: str
    aliases: tuple[str, ...]

class ModelSelectionError(ValueError):
    unavailable: bool    # True = empty catalog (503), False = bad name (400)

def parse_catalog(body: str) -> tuple[list[CatalogModel], list[str]]   # models, skipped notes
def fetch_catalog(sinfo: SessionInfo, *, http_post) -> tuple[list[CatalogModel], list[str]]
def resolve(requested: str, models: list[CatalogModel]) -> CatalogModel  # raises ModelSelectionError
def parse_thinking(effort: str | None) -> int                             # raises ValueError

@dataclass(frozen=True)
class Route:
    model: CatalogModel
    thinking: int

class AccountCatalogs:
    """Per-account cache. refresh(email, sinfo) re-fetches; models(email) returns the last good
    list (kept when a refresh fails); union() returns names across accounts for /v1/models."""
    def __init__(self, *, http_post, clock=time.monotonic, ttl_sec: float = 900.0): ...
    def refresh(self, email: str, sinfo: SessionInfo) -> list[CatalogModel]: ...
    def models(self, email: str) -> list[CatalogModel]: ...           # refreshes when stale
    def union(self) -> list[CatalogModel]: ...                        # dedup by canonical name
    def snapshot(self) -> dict[str, dict]: ...  # per account: count, age, last_error (no secrets)

# gemini_web2api/gemini.py (new optional keyword, default None = today's behaviour byte for byte)
def generate(..., route: Route | None = None) -> str
def generate_stream(..., route: Route | None = None)
```

## Requirements

### S1 catalog + routing

- `session.py`: `SessionInfo` gains `sid: str | None` (from `"FdrFJe":"..."`, optional) and
  `gen_id: str` (uuid4 upper, created once per `AccountSession` and reused on every refresh).
  Bootstrap behaviour, email check and errors unchanged.
- `catalog.py`: port of the Go functions listed above, names in snake_case. `http_post(url,
  headers, body) -> (status, text)` injectable; default implementation uses `urllib.request`
  with the gateway's SSL context / proxy settings (same as `gemini.generate`), timeout 30 s,
  body capped at 8 MiB. Errors never include cookie, `at`, `f.sid` or the query string. Skipped
  entries are returned (caller logs them).
- `gemini.py`: when `route` is given, add the four routing headers and set inner[79] =
  number, inner[80] = thinking, inner[59] = the request uuid used in `525005358`; each retry
  attempt builds a FRESH request uuid (Go `buildAttempt`). When `route` is None the request is
  byte-identical to today (golden test on `_build_payload` + `_build_headers` with fixed
  uuid/time). `think_mode` (inner[17]) and `extra_fields` keep working for the legacy path only.
- Tests (`tests/test_catalog.py`, `tests/test_routing.py`) mirror the Go tests by name/intent:
  `UsesAccountModelIdentity`, `ReadsAccountCapacity` (each priority row), `HandlesAlternateRPC
  Fields` ([10]/[19]/[9]), `RejectsUnavailableSessions` (status 1040, record[5] code),
  `RejectsMissingOrMalformedDiscovery`, `RejectsInvalidModelNumbers`, `ReportsSkippedEntries`,
  `ResolveNeverFallsBackFromPro`, `ExplainsAutoOnlyAccounts`, `RejectsAmbiguousAliases`,
  `PrefersCanonicalNamesOverDisplayAliases`, `DoesNotInventLegacyAliases`,
  `FetchSendsAuthenticatedRPC` (query/form/headers as above, `/u/N` path), `ReportsFailures
  WithoutSessionValues`, `WithoutModelsIsUnavailable`; plus the fixture test (4 models, names,
  numbers 6/1/3/8, capacity (2,12)) and header layout tests for field 12 and field 13.

### S2 server + config

- `config.py` new keys (with `DEFAULT_CONFIG` entries, validated at start): `model_catalog`
  `"dynamic"` (default in multi-account mode) | `"static"` (today's table, escape hatch);
  `model_catalog_ttl_sec` 900. NO alias map: the old names (`gemini-3.7-flash`,
  `gemini-3.6-flash`, `gemini-3.5-flash`, `gemini-3.5-flash-thinking`,
  `gemini-3.5-flash-thinking-lite`, `gemini-3.1-pro`, `gemini-3.1-pro-enhanced`,
  `gemini-flash-lite`) are not accepted in dynamic mode and get the normal 400 "unsupported
  model" error listing the available names (`gemini-auto` keeps working because the catalog
  itself lists it). `default_model` (used only when the request has no `model`) becomes
  `gemini-auto` in dynamic mode (static mode keeps `gemini-3.6-flash`); a configured
  `default_model` that is not in the union → 400 at request time, logged at refresh.
- `MultiAccountRuntime`: owns an `AccountCatalogs`; at start and in `refresh_once` it refreshes
  each account's catalog after `sess.info(force=True)`; a catalog failure is logged
  (`type(e).__name__` + safe message) and keeps the last good list; it does NOT mark the
  account invalid (chat may still work) unless the RPC says the session is rejected.
- Request path (chat, responses, `/v1beta/...:generateContent`/stream): the name (after
  stripping a legacy `@think=N` suffix, which is ignored in dynamic mode with one log line) is validated against `union()` BEFORE leasing → unknown/ambiguous → 400
  OpenAI error body listing available names; empty union → 503. After leasing, resolve against
  THAT account's list; if missing there, release the lease without penalty and fail over to
  another account (excluded set), pinned → 400 "model not available on pinned account".
  `reasoning_effort` (chat/responses) and `generationConfig.thinkingConfig.thinkingBudget`
  (Google path: ≤0 → low, ≤8192 → medium, else high) map to `parse_thinking`; invalid → 400.
  The response `model` field is the canonical name.
- `GET /v1/models` (dynamic): `union()` entries `{id, object:"model", created, owned_by:
  "google", display_name, description: category}` only (no old names, no alias entries).
  `/v1beta/models` the same in Google shape. `/` lists
  names. `GET /v1/accounts` rows gain `models: <count>`, `catalog_age_sec`,
  `catalog_error` (no ids needed, never secrets).
- Static mode and single-account mode: behaviour identical to `main` (existing tests prove it).
- `README.md`: "Models" section rewritten (dynamic catalog, how names are formed and which
  catalog aliases resolve, old names removed → 400, reasoning_effort, static escape hatch,
  `@think` deprecated in dynamic mode); `deploy/config.multi.example.json`: the two new keys.

## Acceptance

| AC | Statement |
|---|---|
| AC-1 | `parse_catalog(fixture)` → 4 models with ids `8c46e95b1a07cecc`, `56fdd199312815e2`, `e6fa609c3fa255c0`, `95a4c0abcba24364`, numbers 6/1/3/8, capacity 2 field 12, canonical names and alias sets pinned in the test. |
| AC-2 | Every Go test intent listed in S1 has a Python test that passes; status 1040 and record[5] code raise with a message free of session values. |
| AC-3 | `resolve("gemini-neon")`, `resolve("e6fa609c3fa255c0")`, `resolve("gemini-deeper-analysis")` → the Neon entry; `resolve("gemini-3.1-pro", fixture)` raises (no invented legacy alias in `catalog.py`); empty list → `unavailable=True`. |
| AC-4 | With `route`, the captured request (fake transport) has header 525001261 = `[1,null,null,null,"e6fa…",null,null,0,[4,5,6,8],null,null,2,null,null,3,1,"<GEN>"]` for Neon/low, `525005358[0]` == inner[59], inner[79]=3, inner[80]=1; field-13 layout has 18 items; two retry attempts carry different request uuids. Without `route` the payload and headers equal a golden captured from `main`. |
| AC-5 | Server (fake sessions + fake catalog transport): `/v1/models` lists exactly the 4 canonical names; `model: "gemini-9-ultra"` → 400 listing names, 0 upstream generate calls; each of the 8 old names (`gemini-3.6-flash`, `gemini-3.1-pro`, …) → 400, 0 upstream calls, on chat, responses and `/v1beta/models/<name>:generateContent`; `model: "gemini-4-hydrogen"` routes to Hydrogen (header id `56fdd199312815e2`); no `model` → `gemini-auto`; `reasoning_effort: "high"` → thinking 2; `"xhigh"` → 2; `"bogus"` → 400. |
| AC-6 | Account A's catalog lacks Carbon, B has it: an unpinned Carbon request lands on B without penalising A; pinned to A → 400. |
| AC-7 | Catalog refresh failure keeps the last good list, logs without secrets, leaves the account `ok`; empty union → 503 on chat. |
| AC-8 | `model_catalog: "static"` and single-account mode keep today's behaviour (existing tests unchanged and green). |
| AC-9 | README "Models" + example config updated; `git grep -nE "[A-Za-z0-9._%+-]+@gmail\.com"` finds nothing new; no cookie/`SNlM0e`/token value in any committed file. |
| AC-10 | Gate passes on main after merge (3 runs); S1 and S2 ran in parallel in separate worktrees. |

## Decisions already made (do not ask)

- Old hard-coded names are removed in dynamic mode: 400, no alias map (owner, 2026-11-27).
- Default model in dynamic mode: `gemini-auto`.

## Not in

- Canvas / music / video / image generation models of the Go repo, model-specific uploads.
- Cookie rotation (`RotateCookies`) or writing cookies anywhere (forbidden in this project).
- Changing the account pool, failover counts, timeouts, or the single-account code path.
- Deploy / restart on wiink-1 (Nyx does it after acceptance, with the owner's OK).

## Clarifications recorded during run g2a-models

- Frozen interface additions: `CatalogError(RuntimeError)` with `session_rejected = False` and
  `CatalogSessionError(CatalogError)` with `session_rejected = True` (non-zero record[5][0],
  HTTP 401/403, redirect to accounts.google.com). The server marks an account invalid on a
  catalog failure only when `session_rejected` is true (ADR-001).
- `CatalogModel.aliases` is an ordered, de-duplicated tuple that excludes the canonical name
  (Go keeps a sorted set including it); resolution is unchanged because canonical name and id
  are matched first (ADR-101).
- `default_model`: `DEFAULT_CONFIG` keeps `gemini-3.6-flash` for static/single-account mode;
  dynamic mode uses `gemini-auto` unless `default_model` is set explicitly in the config file
  (ADR-003).
- A missing model on the leased account releases the lease without penalty and does not use
  the `max_failover` budget; skips are bounded by the number of accounts (ADR-002).
- `MultiAccountRuntime(...)` constructed directly without `catalogs` stays in static mode;
  `MultiAccountRuntime.from_config` enables dynamic mode by default. The first catalog refresh
  runs at the start of the refresh thread (no change to `__main__.py`).
