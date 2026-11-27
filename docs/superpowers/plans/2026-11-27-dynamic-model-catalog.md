# Dynamic Model Catalog Implementation Plan (`g2a-models`)

> **Status:** Ready for parallel dispatch (Wave 1: Phase S1 `s1-catalog` || Phase S2 `s2-server`; Wave 2: Phase 3 Integration).

**Goal:** In multi-account mode, dynamically discover each Google account's real Gemini Web model catalog via RPC `otAQ7b`, route `StreamGenerate` requests using the account's discovered model ID, model number, capacity header layout, thinking level, and per-session generation UUID, expose discovered canonical names on `/v1/models`, `/v1beta/models`, and `/`, and reject unknown/legacy hard-coded model names with HTTP `400` (no legacy alias map, zero silent fallback). Single-account mode and `model_catalog: "static"` remain 100% backward-compatible.

**Master Spec:** [`docs/specs/2026-11-27-dynamic-model-catalog.md`](../../specs/2026-11-27-dynamic-model-catalog.md)  
**Research Doc:** [`docs/research/2026-11-27-dynamic-model-catalog.md`](../../research/2026-11-27-dynamic-model-catalog.md)  
**Research Notes & ADRs:** [`docs/superpowers/plans/notes.md`](notes.md)  
**Fixture (read-only):** [`tests/fixtures/otAQ7b_answer.txt`](../../../tests/fixtures/otAQ7b_answer.txt)

---

## Architecture Overview

```text
                    ┌──────────────────────────────────────────┐
                    │ HTTP Clients (/v1/chat/completions,      │
                    │ /v1/responses, /v1beta/models/*,         │
                    │ /v1/models, /v1/accounts, /)             │
                    └────────────────────┬─────────────────────┘
                                         │
                                         ▼
                    ┌──────────────────────────────────────────┐
                    │ server.py + config.py [Phase S2]         │
                    │ - MultiAccountRuntime owns AccountCatalogs│
                    │ - Pre-lease union check (400 / 503)      │
                    │ - Post-lease per-account resolve &       │
                    │   penalty-free failover / pinned 400     │
                    │ - reasoning_effort / thinkingBudget      │
                    └──────────┬───────────────────┬───────────┘
                               │                   │ (passes Route)
                               ▼                   ▼
             ┌─────────────────────────┐   ┌──────────────────────────┐
             │ catalog.py [Phase S1]   │   │ gemini.py [Phase S1]     │
             │ - fetch_catalog (otAQ7b)│   │ - optional route: Route  │
             │ - parse_catalog         │   │ - 4 routing headers      │
             │ - resolve / parse_think │   │ - inner[59,79,80]        │
             │ - AccountCatalogs cache │   │ - fresh req UUID/attempt │
             └────────────┬────────────┘   └────────────┬─────────────┘
                          │ (uses SessionInfo:          │
                          │  sid, gen_id, bl, xsrf)     │
                          ▼                             ▼
             ┌────────────────────────────────────────────────────────┐
             │ session.py [Phase S1]                                  │
             │ - SessionInfo(..., sid: str | None = None,             │
             │                    gen_id: str = <uuid4 upper>)        │
             │ - AccountSession reuses one gen_id across refreshes    │
             └────────────────────────────────────────────────────────┘
```

- **Parallel Wave 1:** **Phase S1 (`s1-catalog`)** and **Phase S2 (`s2-server`)** run concurrently in separate worktrees (`wt/s1-catalog`, `wt/s2-server`) with disjoint file ownership. S2 imports the frozen interface with a temporary fallback to `gemini_web2api/_catalog_stub.py`.
- **Integration Wave 2:** **Phase 3 (Integration)** runs on the lead's merge branch after S1 and S2 merge: removes `gemini_web2api/_catalog_stub.py` and the `ImportError` fallback, adds an end-to-end integration test combining real `catalog.py` + `session.py` + `gemini.py` + `server.py`, and verifies AC-9 and 3x gate runs.

---

## Global Constraints

Copied verbatim from the master spec and `streams.md`:

1. **Gate for every stream, every merge, and `main`:**
   ```bash
   env -i PATH=/usr/bin:/bin HOME=/nonexistent /usr/bin/python3 -m unittest discover -s tests
   ```
   (97 tests OK on `main` `b8806c2`). System Python only: `httpx` and `websockets` are NOT installed; keep their imports lazy and fake them in tests.
2. **No new dependency:** stdlib + the existing optional `httpx`. Never edit `pyproject.toml` or `requirements.txt`.
3. **No network in tests:** Sandbox has no network. Gemini, Brave, and CDP are NEVER contacted; all HTTP goes through injectable callables (`http_post`, `http_get`, mocked `urlopen` / fake `httpx` client) and the recorded fixture `tests/fixtures/otAQ7b_answer.txt`. Local ephemeral `127.0.0.1:0` HTTP servers are allowed in server tests.
4. **Public repo hygiene (AC-9):** Tests, docs, and examples use ONLY fake emails (`*@example.com`); never commit a new `@gmail.com` address, cookie value, `SNlM0e`, or token value in any file.
5. **No deploy / no restart / no cookie writes:** `deploy: none`. `RotateCookies` and writing cookies to disk or Brave remain strictly forbidden.
6. **Stream ownership (strictly disjoint):**
   - **S1 (`s1-catalog`, ADR-101..109):** `gemini_web2api/catalog.py` (new), `gemini_web2api/session.py` (`sid` + `gen_id` and their bootstrap only), `gemini_web2api/gemini.py` (routing only), `tests/test_catalog.py` (new), `tests/test_routing.py` (new); `tests/fixtures/otAQ7b_answer.txt` read-only.
   - **S2 (`s2-server`, ADR-201..209):** `gemini_web2api/server.py`, `gemini_web2api/config.py`, `gemini_web2api/models.py`, `gemini_web2api/_catalog_stub.py` (temporary stub, removed in Phase 3), `README.md`, `deploy/config.multi.example.json`, `tests/test_dynamic_models_server.py` (new).
   - **Never edited by S1 or S2:** `gemini_web2api/__main__.py`, `gemini_web2api/accounts.py`, `gemini_web2api/cookiesrc.py`, `gemini_web2api/multimodal.py`, `gemini_web2api/tools.py`, `gemini_web2api.py`, `tests/test_accounts.py`, `tests/test_cookiesrc.py`, `tests/test_session.py`, `tests/test_modular_sync.py`, `tests/test_multi_account_server.py`.

---

## Frozen Interface (S1 <-> S2 Contract)

```python
# gemini_web2api/catalog.py (faked in gemini_web2api/_catalog_stub.py during S2)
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
    unavailable: bool    # True = empty catalog (503), False = bad/ambiguous name (400)
    def __init__(self, message: str, *, unavailable: bool = False) -> None: ...

class CatalogError(RuntimeError):
    session_rejected: bool = False

class CatalogSessionError(CatalogError):
    session_rejected: bool = True

def parse_catalog(body: str) -> tuple[list[CatalogModel], list[str]]
def fetch_catalog(sinfo: SessionInfo, *, http_post=None) -> tuple[list[CatalogModel], list[str]]
def resolve(requested: str, models: list[CatalogModel]) -> CatalogModel
def parse_thinking(effort: str | None) -> int

@dataclass(frozen=True)
class Route:
    model: CatalogModel
    thinking: int

class AccountCatalogs:
    def __init__(self, *, http_post=None, clock=time.monotonic, ttl_sec: float = 900.0): ...
    def refresh(self, email: str, sinfo: SessionInfo) -> list[CatalogModel]: ...
    def models(self, email: str) -> list[CatalogModel]: ...
    def union(self) -> list[CatalogModel]: ...
    def snapshot(self) -> dict[str, dict]: ...

# gemini_web2api/gemini.py (new optional keyword, default None = byte-identical to main)
def generate(..., route: Route | None = None) -> str
def generate_stream(..., route: Route | None = None)
```

---

## Pinned Fixture Canonical Names & Aliases (Derived from Go `geminiModelNames`)

Algorithm rules ported from Go `geminiModelNames`:
- `slug(text)`: `re.sub(r"[^a-z0-9.]+", "-", text.strip().lower()).strip("-.")`
- `gemini_prefixed(s)`: `s if (s == "gemini" or s.startswith("gemini-")) else f"gemini-{s}"`
- `canonical`: `gemini_prefixed(slug(display or category))` (on collision across entries, suffix colliding canonical names with `-{model_id[:8].lower()}`).
- `aliases`: ordered deduplicated lowercased tuple (excluding `canonical`) built from:
  1. `model_id` (lowercased)
  2. `category` (lowercased raw), `slug(category)`, `gemini_prefixed(slug(category))`
  3. `display` (lowercased raw), `slug(display)`, `gemini_prefixed(slug(display))`
  4. If `display` contains a version number (`\b\d+(?:\.\d+)*\b`) and `slug(category)` is non-empty: `f"gemini-{version}-{slug(category)}"`

Applying this exact algorithm to [`tests/fixtures/otAQ7b_answer.txt`](../../../tests/fixtures/otAQ7b_answer.txt) (capacity `2`, capacity_field `12` from `status[16] = [8, 0, 38]`):

| # | `model_id` | `category` (`[1]`) | `display` (`[11]`) | `number` (`[17]`) | Canonical `name` | Pinned `aliases` tuple |
|---|---|---|---|---|---|---|
| 0 | `8c46e95b1a07cecc` | `Auto` | `Auto` | `6` | `gemini-auto` | `("8c46e95b1a07cecc", "auto")` |
| 1 | `56fdd199312815e2` | `4 Hydrogen` | `Everyday help` | `1` | `gemini-everyday-help` | `("56fdd199312815e2", "4 hydrogen", "4-hydrogen", "gemini-4-hydrogen", "everyday help", "everyday-help")` |
| 2 | `e6fa609c3fa255c0` | `Neon` | `Deeper analysis` | `3` | `gemini-deeper-analysis` | `("e6fa609c3fa255c0", "neon", "gemini-neon", "deeper analysis", "deeper-analysis")` |
| 3 | `95a4c0abcba24364` | `Carbon` | `Code & complex work` | `8` | `gemini-code-complex-work` | `("95a4c0abcba24364", "carbon", "gemini-carbon", "code & complex work", "code-complex-work")` |

---

## Self-Chosen Values

1. **`CatalogError` / `CatalogSessionError` (`session_rejected` attribute):** `parse_catalog` raises `CatalogSessionError(session_rejected=True)` on non-zero `record[5][0]`; `fetch_catalog` raises `CatalogSessionError(session_rejected=True)` on HTTP 401/403 or `accounts.google.com` redirect; `status[14] != 1000` and malformed payloads raise `CatalogError(session_rejected=False)`. `server.py` checks `getattr(exc, "session_rejected", False)` to decide whether to call `pool.mark_invalid(email, ...)` during `refresh_once`.
2. **`MultiAccountRuntime` default constructor mode:** Direct `MultiAccountRuntime(pool, sessions, ...)` defaults `catalogs=None` (static mode) so all existing tests in `tests/test_multi_account_server.py` stay green untouched; `MultiAccountRuntime.from_config(cfg)` enables dynamic mode by default (`model_catalog="dynamic"`).
3. **Startup catalog refresh without editing `__main__.py`:** `MultiAccountRuntime._refresh_loop` runs one initial `self.refresh_once()` immediately before entering `while not self._stop_event.wait(interval):` when `self.catalogs is not None`.
4. **Penalty-free failover on account missing model:** In dynamic mode, when an unpinned request leases an account whose catalog lacks the requested model, the lease is released with NO `lease.fail(...)`, the account is added to `excluded`, and remaining accounts are tried (capped at `len(rt.sessions)` skips) without burning `rt.max_failover`.
5. **Dynamic `default_model` resolution:** `DEFAULT_CONFIG["default_model"]` remains `"gemini-3.6-flash"` for static/single-account compatibility. `load_config` tracks explicitly configured keys; in dynamic mode, `MultiAccountRuntime` defaults to `"gemini-auto"` unless `default_model` was explicitly set.
6. **`AccountCatalogs.snapshot()` shape:** `{email: {"count": int, "age": float | None, "last_error": str | None}}`, mapped onto `/v1/accounts` rows as `models`, `catalog_age_sec`, `catalog_error`.
7. **Responses API reasoning effort:** Reads `req.get("reasoning_effort")`, falling back to `req["reasoning"]["effort"]` when `req.get("reasoning")` is a dict.
8. **HTTP POST body cap:** `_default_http_post` caps response reads at `8 * 1024 * 1024` bytes (8 MiB + 1 byte check -> raises `CatalogError("catalog response exceeded 8 MiB limit")`), timeout `30` s.
9. **Test seam for `AccountSession` without `@gmail.com`:** New tests in `tests/test_routing.py` patch `gemini_web2api.session._GMAIL_RE` to match `@example.com` so AC-9 finds zero new `@gmail.com` literals.

---

## Phase Overview

| Phase | Stream | Wave | Scope | ACs Covered |
|---|---|---|---|---|
| **Phase S1** | `s1-catalog` | Wave 1 (parallel) | `session.py` (`sid`/`gen_id`), `catalog.py` (discovery/parse/resolve/thinking/cache), `gemini.py` (routing + fresh retry UUID), `tests/test_catalog.py`, `tests/test_routing.py` | AC-1, AC-2, AC-3, AC-4 |
| **Phase S2** | `s2-server` | Wave 1 (parallel) | `_catalog_stub.py`, `config.py`, `server.py` (dynamic runtime, endpoints, pre/post-lease routing, failover, thinking params), `models.py` note, `README.md`, `deploy/config.multi.example.json`, `tests/test_dynamic_models_server.py` | AC-5, AC-6, AC-7, AC-8, AC-9 |
| **Phase 3** | Lead (Integration) | Wave 2 (after S1+S2 merge) | Remove `_catalog_stub.py` + fallback import, add real catalog+session+gemini+server integration test, AC-9 grep checks, 3x gate verification | AC-9, AC-10 |

---

## Phase S1 — Stream `s1-catalog` (Catalog Discovery, Resolution, Cache & Routing)

- **Branch / Worktree:** `swarm/g2a-models/s1-catalog` (`wt/s1-catalog`) — runs in **parallel** with Phase S2.
- **Owns (only these files):** `gemini_web2api/catalog.py` (new), `gemini_web2api/session.py` (`sid` + `gen_id` only), `gemini_web2api/gemini.py` (routing only), `tests/test_catalog.py` (new), `tests/test_routing.py` (new). `tests/fixtures/otAQ7b_answer.txt` is read-only.
- **ADR range:** `ADR-101..109` (append to `docs/superpowers/plans/notes.md` if needed).
- **Gate command:**
  ```bash
  env -i PATH=/usr/bin:/bin HOME=/nonexistent /usr/bin/python3 -m unittest discover -s tests
  ```

### Go Test Intent Mapping (S1)

Every Go reference test intent required by the master spec maps 1-to-1 to a Python test in `tests/test_catalog.py`:

| Go Reference Intent | Python Test Name (`tests/test_catalog.py`) | Task |
|---|---|---|
| `UsesAccountModelIdentity` | `test_uses_account_model_identity` | S1.2 |
| `ReadsAccountCapacity` | `test_reads_account_capacity` | S1.2 |
| `HandlesAlternateRPCFields` | `test_handles_alternate_rpc_fields` | S1.2 |
| `RejectsUnavailableSessions` | `test_rejects_unavailable_sessions` | S1.2 |
| `RejectsMissingOrMalformedDiscovery` | `test_rejects_missing_or_malformed_discovery` | S1.2 |
| `RejectsInvalidModelNumbers` | `test_rejects_invalid_model_numbers` | S1.2 |
| `ReportsSkippedEntries` | `test_reports_skipped_entries` | S1.2 |
| `ResolveNeverFallsBackFromPro` | `test_resolve_never_falls_back_from_pro` | S1.2 |
| `ExplainsAutoOnlyAccounts` | `test_explains_auto_only_accounts` | S1.2 |
| `RejectsAmbiguousAliases` | `test_rejects_ambiguous_aliases` | S1.2 |
| `PrefersCanonicalNamesOverDisplayAliases` | `test_prefers_canonical_names_over_display_aliases` | S1.2 |
| `DoesNotInventLegacyAliases` | `test_does_not_invent_legacy_aliases` | S1.2 |
| `FetchSendsAuthenticatedRPC` | `test_fetch_sends_authenticated_rpc` | S1.3 |
| `ReportsFailuresWithoutSessionValues` | `test_reports_failures_without_session_values` | S1.3 |
| `WithoutModelsIsUnavailable` | `test_without_models_is_unavailable` | S1.2 |

---

### Task S1.1: Add `sid` and Persistent `gen_id` to `SessionInfo` and `AccountSession`

- **Phase:** Phase S1 (`s1-catalog`)
- **Depends on:** None
- **Difficulty:** Easy
- **ACs:** AC-2, AC-4 (prerequisite for S1.3 and S1.4)
- **Files:**
  - Modify: `gemini_web2api/session.py`
  - Create: `tests/test_routing.py` (initial `SessionInfo` / `AccountSession` test class)
- **Interfaces:**
  - `SessionInfo` gains two fields **with defaults** so existing positional/keyword call sites (`tests/test_multi_account_server.py:49`, `tests/test_modular_sync.py:630,876`) remain unchanged:
    ```python
    @dataclass
    class SessionInfo:
        account: Account
        cookie_header: str
        xsrf: str
        bl: str
        sapisid: str | None
        fetched_at: float
        sid: str | None = None
        gen_id: str = field(default_factory=lambda: str(uuid.uuid4()).upper())
    ```
  - `AccountSession.__init__` generates `self._gen_id = str(uuid.uuid4()).upper()` once and reuses it on every `_fetch_once` refresh.
  - `_SID_RE = re.compile(r'"FdrFJe":"([^"]+)"')` extracts optional `sid` (`sid_m.group(1) if sid_m else None`). Bootstrap errors, email check, and `merge_set_cookies` are untouched.
- **TDD Steps:**
  1. Create `tests/test_routing.py` with `SessionRoutingFieldsTests`:
     - `test_session_info_defaults_keep_existing_constructors_compatible`: constructs `SessionInfo` with the original 6 positional and keyword arguments; asserts `sid is None` and `gen_id` is a non-empty uppercase UUID4 (`uuid.UUID(info.gen_id)` valid and `info.gen_id == info.gen_id.upper()`).
     - `test_account_session_extracts_optional_sid_and_reuses_gen_id_across_refreshes`: patches `gemini_web2api.session._GMAIL_RE` to match `@example.com` (AC-9 hygiene: no `@gmail.com` in new tests), runs `AccountSession(SimpleNamespace(email="acct-a@example.com", u_index=4), ...)` with HTML containing `"FdrFJe":"-1234567890"` on first fetch and omitting `"FdrFJe"` on `info(force=True)`. Asserts `info1.sid == "-1234567890"`, `info2.sid is None`, and `info1.gen_id == info2.gen_id` (uppercase UUID4).
  2. Run `env -i PATH=/usr/bin:/bin HOME=/nonexistent /usr/bin/python3 -m unittest tests.test_routing` -> confirm failure (`TypeError` / `AttributeError` on `sid`/`gen_id`).
  3. Update `gemini_web2api/session.py`: import `field` from `dataclasses` and `uuid`; add `_SID_RE`; add `sid` and `gen_id` defaults to `SessionInfo`; initialize `self._gen_id = str(uuid.uuid4()).upper()` in `AccountSession.__init__`; extract `sid` and pass `sid=sid, gen_id=self._gen_id` in `_fetch_once`.
  4. Run `env -i PATH=/usr/bin:/bin HOME=/nonexistent /usr/bin/python3 -m unittest tests.test_routing tests.test_session` -> PASS.

---

### Task S1.2: Implement `parse_catalog`, Naming, `resolve`, and `parse_thinking` in `gemini_web2api/catalog.py`

- **Phase:** Phase S1 (`s1-catalog`)
- **Depends on:** S1.1
- **Difficulty:** Medium
- **ACs:** AC-1, AC-2 (parse/resolve intents), AC-3
- **Files:**
  - Create: `gemini_web2api/catalog.py`
  - Create: `tests/test_catalog.py`
  - Read-only: `tests/fixtures/otAQ7b_answer.txt`
- **Interfaces:**
  - `CatalogModel`, `ModelSelectionError(ValueError)` (`.unavailable: bool`), `CatalogError(RuntimeError)` (`.session_rejected = False`), `CatalogSessionError(CatalogError)` (`.session_rejected = True`), `Route`.
  - `parse_catalog(body: str) -> tuple[list[CatalogModel], list[str]]`:
    - Strips XSSI prefix `)]}'` (if present) and decodes length-prefixed JSON frames (both `<len>\n<json>` and newline-delimited JSON arrays).
    - Recursively collects every record list where `len(rec) >= 2 and rec[0] in ("wrb.fr", "er") and rec[1] == "otAQ7b"`.
    - Checks `rec[5][0]` if `len(rec) > 5 and isinstance(rec[5], list) and rec[5]`: non-zero int -> raise `CatalogSessionError(f"otAQ7b rejected session (code={rec[5][0]})")`.
    - Parses `status = json.loads(rec[2])` (must be a non-empty list, else raise `CatalogError`).
    - If `len(status) > 14 and status[14] is not None and status[14] != 1000`: raise `CatalogError(f"account cannot select models (status={status[14]})")`.
    - Reads `tiers = status[16]` (list of ints if present), `caps = status[17]` (list of ints if present), computes `(capacity, capacity_field)` with exact Go `geminiAccountCapacity` priority:
      1. `21 in tiers` -> `(1, 13)`
      2. `22 in tiers` -> `(2, 13)`
      3. `115 in caps` -> `(4, 12)`
      4. `16 in tiers or 106 in caps` -> `(3, 12)`
      5. `8 in tiers or 19 in caps` -> `(2, 12)`
      6. else -> `(1, 12)`
    - Iterates `entries = status[15]` (must be list, else `CatalogError`):
      - `model_id`: first non-empty string of `entry[0]` (or nested list in `entry[0]`); missing -> skip with note.
      - Duplicate `model_id` (case-insensitive) -> skip with note.
      - `category`: first non-empty string of `entry[1]`, `entry[10]`.
      - `display`: first non-empty string of `entry[11]`, `entry[19]`, `entry[1]`.
      - Both `category` and `display` empty -> skip with note.
      - `number`: inspect `entry[17]` (if present and not `None`), else `entry[9]` (if present and not `None`), else default `1`. Must be `isinstance(val, int) and not isinstance(val, bool) and val > 0`; otherwise skip with note `"entry <id>: invalid model number"`.
    - If 0 valid entries remain -> raise `CatalogError("otAQ7b returned no valid models")`.
    - Assigns canonical names + collision suffix `-{model_id[:8].lower()}` + alias tuples using the exact `geminiModelNames` rules pinned in the table above.
  - `resolve(requested: str, models: list[CatalogModel]) -> CatalogModel`:
    - If `not models`: raise `ModelSelectionError("no Gemini models are currently available", unavailable=True)`.
    - `key = (requested or "").strip().lower()`.
    - Pass 1 (direct): match `m.name.lower() == key or m.model_id.lower() == key`. 1 match -> return; `>1` -> raise `ModelSelectionError(..., unavailable=False)` ("ambiguous").
    - Pass 2 (alias): match `key in m.aliases`. 1 match -> return; `>1` -> raise `ModelSelectionError(..., unavailable=False)` ("ambiguous", listing candidate canonical names).
    - Pass 3 (miss): raise `ModelSelectionError(msg, unavailable=False)` listing available canonical names (`", ".join(m.name for m in models)`), and when any `m.name == "gemini-auto"`, append hint `"Use 'gemini-auto' (optionally with reasoning_effort) for automatic selection."`.
  - `parse_thinking(effort: str | None) -> int`:
    - `None` or `""` -> `1` (low).
    - Normalized `effort.strip().lower()`: `{"none": 1, "minimal": 1, "low": 1, "medium": 4, "high": 2, "xhigh": 2}`.
    - Anything else -> raise `ValueError(f"unsupported reasoning_effort: {effort!r} (expected low, medium, high, none, minimal, or xhigh)")`.
- **TDD Steps:**
  1. Create `tests/test_catalog.py` with tests:
     - `test_parse_catalog_fixture_pinned` (reads `tests/fixtures/otAQ7b_answer.txt`, asserts all 4 models match the pinned table verbatim: ids, numbers `6/1/3/8`, capacity `2`, field `12`, canonical names, display, category, and exact `aliases` tuples; `skipped == []`).
     - `test_uses_account_model_identity`
     - `test_reads_account_capacity` (all 6 priority rows + precedence overrides)
     - `test_handles_alternate_rpc_fields` (`[10]`, `[19]`, `[1]` fallback, `[9]`, default `1`)
     - `test_rejects_unavailable_sessions` (`status[14]=1040` -> `CatalogError(session_rejected=False)`; `status[14]=1000` -> OK; `record[5]=[7]` and `["er","otAQ7b",...]` -> `CatalogSessionError(session_rejected=True)`, no secrets in message)
     - `test_rejects_missing_or_malformed_discovery` (empty, bad JSON, missing `otAQ7b`, non-list `status`, missing `status[15]`)
     - `test_rejects_invalid_model_numbers` (`0`, `-1`, `"x"`, `True`, `1.5`, all-invalid -> raises `CatalogError`)
     - `test_reports_skipped_entries` (valid + malformed + duplicate id -> returns valid models + descriptive `skipped` notes)
     - `test_resolve_never_falls_back_from_pro`
     - `test_explains_auto_only_accounts` (error lists available names and mentions `gemini-auto` and `reasoning_effort`)
     - `test_rejects_ambiguous_aliases` (colliding display names get `-{id[:8]}` canonical names; shared alias raises ambiguous; disambiguated names resolve)
     - `test_prefers_canonical_names_over_display_aliases`
     - `test_does_not_invent_legacy_aliases` (all 8 legacy names fail against fixture)
     - `test_without_models_is_unavailable` (`unavailable is True`, `"unavailable"` in message)
     - `test_resolve_fixture_neon_aliases_and_id` (`"gemini-neon"`, `"e6fa609c3fa255c0"`, `"gemini-deeper-analysis"` -> Neon)
     - `test_parse_thinking_levels_and_invalid` (`None`/`""`/`"none"`/`"minimal"`/`"low"`->1, `"medium"`->4, `"high"`/`"xhigh"`->2, `"bogus"`->`ValueError`)
  2. Run `env -i PATH=/usr/bin:/bin HOME=/nonexistent /usr/bin/python3 -m unittest tests.test_catalog` -> confirm ImportError/failure.
  3. Implement the parsing, naming, resolution, and thinking functions in `gemini_web2api/catalog.py`.
  4. Re-run `tests.test_catalog` -> PASS.

---

### Task S1.3: Implement `fetch_catalog` and `AccountCatalogs` in `gemini_web2api/catalog.py`

- **Phase:** Phase S1 (`s1-catalog`)
- **Depends on:** S1.2
- **Difficulty:** Medium
- **ACs:** AC-2 (`FetchSendsAuthenticatedRPC`, `ReportsFailuresWithoutSessionValues`), AC-7 (cache semantics)
- **Files:**
  - Modify: `gemini_web2api/catalog.py`
  - Modify: `tests/test_catalog.py`
- **Interfaces:**
  - `fetch_catalog(sinfo: SessionInfo, *, http_post=None) -> tuple[list[CatalogModel], list[str]]`:
    - Builds prefix `/u/{u}` when `sinfo.account.u_index > 0` else `""`; `source_path = f"{prefix}/app"`.
    - URL: `https://gemini.google.com{prefix}/_/BardChatUi/data/batchexecute?<query>`.
    - Query params: `rpcids=otAQ7b`, `hl=en`, `_reqid=<5-digit int>`, `rt=c`, `source-path=<source_path>`, `bl=<sinfo.bl>`, and `f.sid=<sinfo.sid>` ONLY when `sinfo.sid` is non-empty.
    - Form body: `urllib.parse.urlencode({"f.req": '[[["otAQ7b","[]",null,"generic"]]]', "at": sinfo.xsrf})`.
    - Headers: `Content-Type: application/x-www-form-urlencoded;charset=UTF-8`, `Origin: https://gemini.google.com`, `Referer: https://gemini.google.com{prefix}/app`, `X-Same-Domain: 1`, `User-Agent`, `Cookie: sinfo.cookie_header`, `Authorization: make_sapisidhash(sinfo.sapisid)` (when `sapisid`), `X-Goog-AuthUser: str(u)` (when `u > 0`), `x-goog-ext-525001261-jspb` = compact JSON of 17 items (`[0]=1, [8]=[4,5,6,8], [16]=sinfo.gen_id`), `x-goog-ext-73010989-jspb: [0]`.
    - `http_post(url: str, headers: dict[str, str], body: str) -> tuple[int, str]`.
    - Default `_default_http_post`: uses `urllib.request` with `gemini._get_ssl_ctx()` and `CONFIG.get("proxy")`, timeout `30` s, reads at most `8 * 1024 * 1024 + 1` bytes (raises `CatalogError("otAQ7b response exceeded 8 MiB limit")` if exceeded); checks redirect to `accounts.google.com` -> raises `CatalogSessionError("otAQ7b redirected to accounts.google.com")`.
    - Status `401`/`403` -> raises `CatalogSessionError(f"otAQ7b HTTP {status}")`. Status `>= 400` -> raises `CatalogError(f"otAQ7b HTTP {status}")`. Transport exceptions caught and wrapped as `CatalogError(f"otAQ7b request failed: {type(exc).__name__}")` — NEVER embedding cookie, `xsrf`/`at`, `sapisid`, `sid`/`f.sid`, or query string.
  - `AccountCatalogs`:
    - Thread-safe (`threading.Lock()`) cache keyed by `email` (never holds lock across `fetch_catalog`).
    - `refresh(email, sinfo) -> list[CatalogModel]`: remembers `sinfo`; on success updates `models`, `fetched_at=clock()`, `last_error=None`; on exception keeps previous `models` & `fetched_at`, records safe `last_error=f"{type(e).__name__}: {e}"`, re-raises.
    - `models(email) -> list[CatalogModel]`: if stale (`fetched_at is None` or `clock() - fetched_at >= ttl_sec`) and a prior `sinfo` exists, attempts `self.refresh(email, sinfo)` catching exceptions so the last good list is returned.
    - `union() -> list[CatalogModel]`: preserves first-seen canonical order, deduplicates by `m.name`.
    - `snapshot() -> dict[str, dict]`: `{email: {"count": len(models), "age": round(max(0.0, now - fetched_at), 1) if fetched_at is not None else None, "last_error": last_error}}`.
- **TDD Steps:**
  1. Add tests to `tests/test_catalog.py`:
     - `test_fetch_sends_authenticated_rpc` (checks `/u/4` with `sid` and `/u/0` without `sid`: path, query params, form body, all headers including 17-item `525001261` with `sinfo.gen_id` and `73010989: [0]`).
     - `test_reports_failures_without_session_values` (HTTP 401/403/500, transport `OSError` containing secrets, error payload echoing cookie/`xsrf`/`sid`/query -> asserts none of those secret substrings appear in raised exception text).
     - `test_default_http_post_enforces_8mib_cap_and_redacts_errors` (mocks `urllib.request.urlopen` returning `8*1024*1024 + 10` bytes -> `CatalogError`; `URLError` carrying query string -> redacted).
     - `test_account_catalogs_cache_ttl_failure_keeps_last_good_union_snapshot` (fake clock: initial refresh -> cached within TTL -> stale triggers refresh -> failed refresh keeps last good list & records `last_error` without secrets -> `union()` deduplicates across 2 accounts -> `snapshot()` fields match).
  2. Run `env -i PATH=/usr/bin:/bin HOME=/nonexistent /usr/bin/python3 -m unittest tests.test_catalog` -> confirm new tests fail.
  3. Implement `_default_http_post`, `fetch_catalog`, and `AccountCatalogs` in `gemini_web2api/catalog.py`.
  4. Re-run `tests.test_catalog` -> PASS.

---

### Task S1.4: Add Optional `route: Route | None = None` Routing Support to `gemini_web2api/gemini.py`

- **Phase:** Phase S1 (`s1-catalog`)
- **Depends on:** S1.1, S1.2
- **Difficulty:** Hard
- **ACs:** AC-4 (routing headers field-12 & field-13, payload sync, fresh retry UUIDs, byte-identical `route=None` golden test)
- **Files:**
  - Modify: `gemini_web2api/gemini.py`
  - Modify: `tests/test_routing.py`
- **Interfaces:**
  - Helper `_build_route_headers(route: Route, gen_id: str, request_id: str) -> dict[str, str]`:
    ```python
    field = int(route.model.capacity_field)
    off = field - 12
    jspb = [None] * (17 + off)
    jspb[0] = 1
    jspb[4] = route.model.model_id
    jspb[7] = 0
    jspb[8] = [4, 5, 6, 8]
    jspb[field - 1] = route.model.capacity
    jspb[14 + off] = route.model.number
    jspb[15 + off] = route.thinking
    jspb[16 + off] = gen_id
    return {
        "x-goog-ext-525001261-jspb": json.dumps(jspb, separators=(",", ":")),
        "x-goog-ext-525005358-jspb": json.dumps([request_id, 1], separators=(",", ":")),
        "x-goog-ext-73010989-jspb": "[0]",
        "x-goog-ext-73010990-jspb": "[0,0,0]",
    }
    ```
  - `_build_headers(session=None, *, route=None, request_id: str | None = None) -> dict`:
    - When `route is None`: exact existing behavior (byte-identical).
    - When `route is not None`: resolves `gen_id = session.gen_id` (requires `session` with `gen_id`) and `req_id = request_id or str(uuid.uuid4()).upper()`, merges `_build_route_headers(route, gen_id, req_id)`.
  - `_build_payload(prompt, model_id, think_mode, file_refs=None, extra_fields=None, *, session=None, route=None, request_id: str | None = None) -> str`:
    - When `route is None`: exact existing behavior (`inner[17] = [[think_mode]]`, `inner[59] = str(uuid.uuid4())`, `inner[79] = model_id`, applies `extra_fields`).
    - When `route is not None`: leaves `inner[17] = None`, sets `inner[59] = request_id or str(uuid.uuid4()).upper()`, `inner[79] = route.model.number`, `inner[80] = route.thinking`, does NOT apply legacy `extra_fields`.
  - `generate(..., session=None, on_set_cookie=None, route=None) -> str`:
    - When `route is None`: builds `body` and `headers` before the retry loop (exact existing behavior).
    - When `route is not None`: inside `for attempt in range(attempts):`, creates fresh `request_id = str(uuid.uuid4()).upper()`, builds `body = _build_payload(..., session=session, route=route, request_id=request_id).encode()` and `headers = _build_headers(session, route=route, request_id=request_id)` so every retry attempt carries a fresh request UUID matching `inner[59]`.
  - `generate_stream(..., session=None, on_set_cookie=None, route=None)`:
    - In `if not HAS_HTTPX:` fallback: only include `route=route` in kwargs to `generate(...)` when `route is not None` (preserves `tests/test_modular_sync.py:762` mock assertion!).
    - In `httpx` loop: when `route is not None`, creates fresh `request_id = str(uuid.uuid4()).upper()` and rebuilds `body` and `headers` inside `for attempt in range(attempts):`.
- **TDD Steps:**
  1. Add tests to `tests/test_routing.py`:
     - `test_route_none_payload_and_headers_golden`: fixes `uuid.uuid4` -> `UUID("11111111-2222-3333-4444-555555555555")` and `time.time` -> `1700000123`, asserts `_build_payload("hello", 3, 4, extra_fields={31: 2, 80: 3}, session=sess)` and `_build_headers(sess)` equal the exact golden strings captured from `main` (and none of the 4 `x-goog-ext-*` headers exist).
     - `test_route_field12_headers_and_payload`: Neon (`e6fa609c3fa255c0`, number `3`, capacity `2`, field `12`, thinking `1`, `gen_id="GEN-UUID-1"`), captures `urlopen` request from `generate(..., session=sess, route=route)`:
       - Asserts `x-goog-ext-525001261-jspb == '[1,null,null,null,"e6fa609c3fa255c0",null,null,0,[4,5,6,8],null,null,2,null,null,3,1,"GEN-UUID-1"]'` (17 items).
       - Asserts `x-goog-ext-73010989-jspb == "[0]"` and `x-goog-ext-73010990-jspb == "[0,0,0]"`.
       - Parses `x-goog-ext-525005358-jspb` -> `[req_uuid, 1]`, parses `f.req` -> `inner`, asserts `inner[59] == req_uuid`, `inner[79] == 3`, `inner[80] == 1`, `inner[17] is None`.
     - `test_route_field13_header_has_18_items`: model with `capacity=2, capacity_field=13, number=8, thinking=2` -> asserts `json.loads(hdr["x-goog-ext-525001261-jspb"])` has length `18` with `[12]==2, [15]==8, [16]==2, [17]==gen_id`.
     - `test_generate_retry_uses_fresh_request_uuid_per_attempt`: `CONFIG["retry_attempts"] = 2`, fake `urlopen` returns HTTP 500 on attempt 1 and valid `wrb.fr` on attempt 2 -> asserts 2 requests captured, `req_uuid_1 != req_uuid_2`, and each attempt's `525005358[0]` equals its own `inner[59]`.
     - `test_generate_stream_httpx_retry_uses_fresh_request_uuid_and_fallback_forwards_route`: tests fake `httpx` client failing attempt 1 (HTTP 500) and succeeding attempt 2 (asserts distinct `request_id` per attempt with header/body sync), PLUS `HAS_HTTPX = False` fallback forwarding `route=route` when set and omitting `route` when `None`.
  2. Run `env -i PATH=/usr/bin:/bin HOME=/nonexistent /usr/bin/python3 -m unittest tests.test_routing` -> confirm failure.
  3. Implement routing changes in `gemini_web2api/gemini.py`.
  4. Run full S1 gate:
     ```bash
     env -i PATH=/usr/bin:/bin HOME=/nonexistent /usr/bin/python3 -m unittest discover -s tests
     ```
     -> ALL tests PASS (existing 97 + all new S1 tests).

---

## Phase S2 — Stream `s2-server` (Config, Dynamic Server Routing, Endpoints & Docs)

- **Branch / Worktree:** `swarm/g2a-models/s2-server` (`wt/s2-server`) — runs in **parallel** with Phase S1.
- **Owns (only these files):** `gemini_web2api/server.py`, `gemini_web2api/config.py`, `gemini_web2api/models.py`, `gemini_web2api/_catalog_stub.py` (temporary stub, deleted in Phase 3), `README.md`, `deploy/config.multi.example.json`, `tests/test_dynamic_models_server.py` (new).
- **Must NOT edit:** `gemini_web2api/catalog.py` (do not create it), `gemini_web2api/session.py`, `gemini_web2api/gemini.py`, `gemini_web2api/__main__.py`, or any existing `tests/test_*.py`.
- **ADR range:** `ADR-201..209` (append to `docs/superpowers/plans/notes.md` if needed).
- **Gate command:**
  ```bash
  env -i PATH=/usr/bin:/bin HOME=/nonexistent /usr/bin/python3 -m unittest discover -s tests
  ```

---

### Task S2.1: Create Temporary `_catalog_stub.py` and Add Config Keys & Validation in `gemini_web2api/config.py`

- **Phase:** Phase S2 (`s2-server`)
- **Depends on:** None
- **Difficulty:** Easy
- **ACs:** AC-5, AC-8 (config foundation)
- **Files:**
  - Create: `gemini_web2api/_catalog_stub.py` (temporary parallel stub matching the Frozen Interface)
  - Modify: `gemini_web2api/config.py`
  - Create: `tests/test_dynamic_models_server.py` (initial config test class)
- **Interfaces:**
  - `gemini_web2api/_catalog_stub.py`: implements `CatalogModel`, `ModelSelectionError(ValueError)` (`.unavailable`), `CatalogError(RuntimeError)` (`.session_rejected = False`), `CatalogSessionError(CatalogError)` (`.session_rejected = True`), `Route`, `parse_catalog`, `fetch_catalog`, `resolve`, `parse_thinking`, and `AccountCatalogs` with identical signatures to the Frozen Interface so S2's server implementation and tests run independently before S1 merges.
  - `gemini_web2api/config.py`:
    - Add to `DEFAULT_CONFIG`:
      - `"model_catalog": "dynamic"`
      - `"model_catalog_ttl_sec": 900`
      - Keep `"default_model": "gemini-3.6-flash"` (single-account & static mode default).
    - Track `_EXPLICIT_CONFIG_KEYS: set[str] = set()` populated in `load_config(path)` with `loaded.keys()`.
    - Add `resolve_dynamic_default_model(cfg: dict) -> str`: returns `cfg["default_model"]` if explicitly configured (`cfg is CONFIG and "default_model" in _EXPLICIT_CONFIG_KEYS`, or `cfg.get("default_model") not in (None, "", DEFAULT_CONFIG["default_model"])`), else `"gemini-auto"`.
    - Extend `validate_multi_account_config(cfg, *, warn=None)`:
      - Validate `cfg.get("model_catalog", "dynamic") in {"dynamic", "static"}` (else raise `ValueError`).
      - Validate `ttl = cfg.get("model_catalog_ttl_sec", 900)` is `isinstance(ttl, (int, float)) and not isinstance(ttl, bool) and ttl > 0` (else raise `ValueError`).
- **TDD Steps:**
  1. Create `tests/test_dynamic_models_server.py` with `DynamicCatalogConfigTests`:
     - `test_config_defaults_and_validation_for_model_catalog_and_ttl`: asserts `DEFAULT_CONFIG["model_catalog"] == "dynamic"`, `DEFAULT_CONFIG["model_catalog_ttl_sec"] == 900`, `validate_multi_account_config` accepts `"dynamic"`/`"static"` and positive numeric TTLs, and raises `ValueError` for `"bogus"`, `0`, `-1`, `True`, `"900"` (using `acct-a@example.com:4`).
     - `test_dynamic_default_model_defaults_to_gemini_auto_and_honors_explicit_override`: verifies omitted `default_model` -> `"gemini-auto"`, explicit `"gemini-neon"` -> `"gemini-neon"`, and JSON loaded via `load_config` with explicit `"default_model": "gemini-3.6-flash"` -> `"gemini-3.6-flash"`.
  2. Run `env -i PATH=/usr/bin:/bin HOME=/nonexistent /usr/bin/python3 -m unittest tests.test_dynamic_models_server` -> confirm failure.
  3. Create `gemini_web2api/_catalog_stub.py` and update `gemini_web2api/config.py`.
  4. Re-run `tests.test_dynamic_models_server` -> PASS.

---

### Task S2.2: Wire `AccountCatalogs` into `MultiAccountRuntime` and Dynamic GET Endpoints in `gemini_web2api/server.py`

- **Phase:** Phase S2 (`s2-server`)
- **Depends on:** S2.1
- **Difficulty:** Medium
- **ACs:** AC-5 (`/v1/models`, `/v1beta/models`, `/`), AC-7 (refresh failure keeps last good list, `/v1/accounts` catalog fields, safe logging)
- **Files:**
  - Modify: `gemini_web2api/server.py`
  - Modify: `tests/test_dynamic_models_server.py`
- **Interfaces:**
  - Fallback import at top of `gemini_web2api/server.py`:
    ```python
    try:
        from .catalog import (
            AccountCatalogs,
            CatalogModel,
            ModelSelectionError,
            Route,
            parse_thinking,
            resolve as resolve_catalog_model,
        )
    except ImportError:  # pragma: no cover - removed in Phase 3 after s1 merges
        from ._catalog_stub import (
            AccountCatalogs,
            CatalogModel,
            ModelSelectionError,
            Route,
            parse_thinking,
            resolve as resolve_catalog_model,
        )
    ```
  - `MultiAccountRuntime.__init__`: adds optional keyword args `catalogs: AccountCatalogs | None = None`, `model_catalog: str | None = None`, `default_model: str | None = None`.
    - Sets `self.catalogs = catalogs`, `self.model_catalog = model_catalog or ("dynamic" if catalogs is not None else "static")`, `self.is_dynamic = (self.model_catalog == "dynamic" and self.catalogs is not None)`, `self.default_model = default_model or ("gemini-auto" if self.is_dynamic else CONFIG["default_model"])`.
    - Direct calls `MultiAccountRuntime(pool, sessions, ...)` without `catalogs` default to static mode -> all existing `tests/test_multi_account_server.py` tests stay untouched and green.
  - `MultiAccountRuntime.from_config(cls, cfg, *, accounts=None, http_post=None)`:
    - When `cfg.get("model_catalog", "dynamic") == "dynamic"`: builds `AccountCatalogs(http_post=http_post, ttl_sec=float(cfg.get("model_catalog_ttl_sec", 900)))` and passes `catalogs=catalogs, model_catalog="dynamic", default_model=resolve_dynamic_default_model(cfg)`.
    - When `"static"`: passes `catalogs=None, model_catalog="static", default_model=cfg.get("default_model", CONFIG["default_model"])`.
  - `_refresh_loop`: if `self.is_dynamic`, calls `self.refresh_once()` once immediately before `while not self._stop_event.wait(interval):` so startup populates catalogs without editing `__main__.py`.
  - `refresh_once()`:
    - After `sinfo = sess.info(force=True)` succeeds, if `self.is_dynamic`: calls `self.catalogs.refresh(email, sinfo)`.
    - On exception `e`: logs `f"Catalog refresh failed for {email}: {type(e).__name__}: {e}"` (never cookies/tokens); if `getattr(e, "session_rejected", False)`, marks account invalid via `self.pool.mark_invalid(email, f"{type(e).__name__}: {e}")`; otherwise keeps account `ok` and preserves the last good catalog inside `AccountCatalogs`.
    - After iterating all accounts, if `self.is_dynamic`, checks `union = self.catalogs.union()`: if `union` is non-empty and `self.default_model` fails `resolve_catalog_model(self.default_model, union)`, logs one warning line.
  - `do_GET`:
    - `GET /v1/models` (dynamic): returns `{"object": "list", "data": [{"id": m.name, "object": "model", "created": 1700000000, "owned_by": "google", "display_name": m.display, "description": m.category} for m in rt.catalogs.union()]}` (only canonical discovered names; no old names, no alias rows).
    - `GET /v1beta/models` (dynamic): returns `{"models": [{"name": f"models/{m.name}", "displayName": m.display, "description": m.category, "supportedGenerationMethods": ["generateContent", "streamGenerateContent"]} for m in rt.catalogs.union()]}`.
    - `GET /` (dynamic): returns `{"status": "ok", "version": __version__, "models": [m.name for m in rt.catalogs.union()]}`.
    - `GET /v1/accounts` (dynamic): enriches each `rt.pool.snapshot()` row with `models` (`count`), `catalog_age_sec` (`age`), `catalog_error` (`last_error`) from `rt.catalogs.snapshot()`. Static/single-account responses stay identical to `main`.
- **TDD Steps:**
  1. Add tests to `tests/test_dynamic_models_server.py`:
     - `test_dynamic_model_listings_v1_v1beta_and_root`: verifies `/v1/models` lists exactly the 4 canonical names (`gemini-auto`, `gemini-everyday-help`, `gemini-deeper-analysis`, `gemini-code-complex-work`) with `display_name` and `description` and NO legacy names or aliases; verifies `/v1beta/models` Google shape and `/` `models` list.
     - `test_accounts_endpoint_includes_catalog_fields_and_no_secrets`: verifies `/v1/accounts` rows contain `models`, `catalog_age_sec`, `catalog_error` and never contain cookies, `xsrf`, or internal model ids.
     - `test_refresh_once_failure_keeps_last_good_leaves_ok_unless_session_rejected`: initial refresh succeeds -> second refresh raises non-session `CatalogError` -> last good models kept, account stays `ok`, safe log written without cookie/xsrf, `/v1/accounts` shows `catalog_error` -> third refresh raises `CatalogSessionError(session_rejected=True)` -> account marked `invalid`.
     - `test_refresh_once_logs_warning_when_configured_default_model_missing_from_union`: configures `default_model="gemini-3.6-flash"` in dynamic mode, runs `refresh_once()`, asserts warning logged without raising.
  2. Run `env -i PATH=/usr/bin:/bin HOME=/nonexistent /usr/bin/python3 -m unittest tests.test_dynamic_models_server` -> confirm new tests fail.
  3. Implement runtime and `do_GET` changes in `gemini_web2api/server.py`.
  4. Re-run `tests.test_dynamic_models_server` and `tests.test_multi_account_server` -> PASS.

---

### Task S2.3: Implement Dynamic Request Validation, Thinking Mapping, Per-Account Resolution & Failover in `gemini_web2api/server.py`

- **Phase:** Phase S2 (`s2-server`)
- **Depends on:** S2.2
- **Difficulty:** Hard
- **ACs:** AC-5 (unknown + 8 legacy names -> 400, alias routing, default `gemini-auto`, `reasoning_effort` + `thinkingBudget`), AC-6 (account missing model fails over without penalty; pinned -> 400), AC-7 (empty union -> 503), AC-8 (static & single-account preserved)
- **Files:**
  - Modify: `gemini_web2api/server.py`
  - Modify: `tests/test_dynamic_models_server.py`
- **Interfaces:**
  - Helper `_strip_legacy_think_suffix(raw_model: str) -> str`: if `"@think="` in `raw_model`, strips suffix, emits ONE `log(...)` line noting `@think` is ignored in dynamic mode, and returns the base name.
  - Helper `_parse_google_thinking_budget(req: dict) -> int`: reads `req.get("generationConfig", {}).get("thinkingConfig", {}).get("thinkingBudget")`; `None` -> `parse_thinking(None)` (`1`); non-int or bool -> `ValueError`; `<= 0` -> `"low"` (`1`), `<= 8192` -> `"medium"` (`4`), else `"high"` (`2`).
  - Helper `_prepare_dynamic_request(self, rt, raw_model, *, effort=None, thinking_budget_req=None) -> tuple[str, int] | None`:
    - Strips `@think=` suffix if present.
    - Parses thinking level (`_parse_google_thinking_budget` on Google path; `parse_thinking(effort)` on chat/responses where responses also checks `req.get("reasoning", {}).get("effort")`); invalid -> sends `400 {"error": {"code": "invalid_request", "message": str(e)}}`, returns `None`.
    - Validates `requested_name` against `rt.catalogs.union()` BEFORE leasing via `resolve_catalog_model(requested_name, rt.catalogs.union())`:
      - `ModelSelectionError` with `unavailable=True` -> `503 {"error": {"code": "models_unavailable", "message": str(e)}}`.
      - `ModelSelectionError` with `unavailable=False` -> `400 {"error": {"code": "invalid_request", "message": str(e)}}`.
      - Returns `None` (0 upstream calls, 0 leases).
  - Update `_execute_pooled` and `_stream_pooled`:
    - Accept optional `requested_model: str | None = None, thinking: int | None = None`.
    - In dynamic mode (`rt.is_dynamic and requested_model is not None`):
      - After leasing `email`, resolve `acct_model = resolve_catalog_model(requested_model, rt.catalogs.models(email))`.
      - On `ModelSelectionError`:
        - Do NOT call `lease.fail(...)` (account A is NOT penalized).
        - If `pin`: send `400 {"error": {"code": "invalid_request", "message": f"model {requested_model!r} not available on pinned account {email}"}}` and return.
        - If unpinned: `excluded.add(email)` and continue to another account without consuming `rt.max_failover` (bounded by `len(rt.sessions)` skips; if none left, `rt.pool.lease` raises `NoAccountAvailable` -> 503).
      - Build `route = Route(model=acct_model, thinking=thinking)` and invoke `action` / `make_stream` with `route` (passing `route=route` into `generate` / `generate_stream`).
      - Return/forward `acct_model.name` (canonical name) so chat JSON/SSE, responses JSON/SSE, and Google JSON/SSE all emit the canonical model name.
    - In static mode (`not rt.is_dynamic`) and single-account mode (`rt is None`): call `resolve_model(...)` and `generate` / `generate_stream` WITHOUT `route=...` (identical to `main`).
- **TDD Steps:**
  1. Add tests to `tests/test_dynamic_models_server.py`:
     - `test_unknown_and_all_eight_legacy_models_return_400_with_zero_upstream_calls_across_all_endpoints`: tests `"gemini-9-ultra"` and every one of the 8 legacy names (`gemini-3.7-flash`, `gemini-3.6-flash`, `gemini-3.5-flash`, `gemini-3.5-flash-thinking`, `gemini-3.5-flash-thinking-lite`, `gemini-3.1-pro`, `gemini-3.1-pro-enhanced`, `gemini-flash-lite`) against `/v1/chat/completions`, `/v1/responses`, `/v1beta/models/<name>:generateContent`, and `/v1beta/models/<name>:streamGenerateContent`; asserts HTTP `400`, available canonical names listed in error body, and `0` upstream `generate`/`generate_stream` calls.
     - `test_alias_routes_to_discovered_model_and_returns_canonical_name_and_default_auto`: verifies `model: "gemini-4-hydrogen"` passes `route.model.model_id == "56fdd199312815e2"` and returns `"model": "gemini-everyday-help"` (both JSON and SSE); verifies omitted `model` routes to `gemini-auto` (`8c46e95b1a07cecc`); verifies `"gemini-neon@think=0"` strips suffix, logs one line, and routes to Neon.
     - `test_reasoning_effort_and_google_thinking_budget_mapping_and_invalid_400`: verifies `reasoning_effort` (`None`->1, `"none"`->1, `"minimal"`->1, `"low"`->1, `"medium"`->4, `"high"`->2, `"xhigh"`->2, `"bogus"`->400 with 0 upstream calls) on chat & responses, and Google `generationConfig.thinkingConfig.thinkingBudget` (`0`->1, `-1`->1, `8192`->4, `8193`->2, `"bad"`->400).
     - `test_account_missing_model_fails_over_without_penalty_and_pinned_returns_400`: Account A (`acct-a@example.com`) lacks Carbon, Account B (`acct-b@example.com`) has Carbon (`max_failover=0` and `1`): unpinned Carbon (both non-stream and `stream=True`) lands on B (`X-Gemini-Account: acct-b@example.com`), A remains `status == "ok"` with `last_error is None`; pinned to A -> `400` mentioning `"not available on pinned account"`, 0 upstream calls.
     - `test_empty_catalog_union_returns_503_on_chat_responses_and_google`: empty union -> `503` with 0 upstream calls on all 3 endpoints.
     - `test_static_mode_and_single_account_mode_preserve_legacy_behavior`: `MultiAccountRuntime.from_config({"accounts": ["acct-a@example.com:4"], "model_catalog": "static"})` serves `MODELS` on `/v1/models`, accepts `gemini-3.6-flash`, falls back on unknown names, and does not pass `route`; single-account (`runtime=None`) behaves identically to `main`.
  2. Run `env -i PATH=/usr/bin:/bin HOME=/nonexistent /usr/bin/python3 -m unittest tests.test_dynamic_models_server` -> confirm failure.
  3. Implement dynamic request handling in `gemini_web2api/server.py`.
  4. Re-run `tests.test_dynamic_models_server` and `tests.test_multi_account_server` -> PASS.

---

### Task S2.4: Update `models.py` Docstring, `README.md`, and `deploy/config.multi.example.json`

- **Phase:** Phase S2 (`s2-server`)
- **Depends on:** S2.1, S2.3
- **Difficulty:** Easy
- **ACs:** AC-9
- **Files:**
  - Modify: `gemini_web2api/models.py` (docstring note only; `MODELS` and `resolve_model` untouched)
  - Modify: `deploy/config.multi.example.json`
  - Modify: `README.md`
  - Modify: `tests/test_dynamic_models_server.py`
- **Interfaces:**
  - `deploy/config.multi.example.json`: add `"model_catalog": "dynamic"` and `"model_catalog_ttl_sec": 900` (keep existing fields and `accounts` unchanged so `DeployFilesTests` passes).
  - `README.md`:
    - Rewrite the `## Available Models` section to document: dynamic per-account discovery via `otAQ7b` in multi-account mode, canonical name format + catalog aliases (e.g. `gemini-auto`, `gemini-everyday-help` / `gemini-4-hydrogen`, `gemini-deeper-analysis` / `gemini-neon`, `gemini-code-complex-work` / `gemini-carbon`), removal of the 8 legacy hard-coded names (`400`, no alias map), `default_model` (`gemini-auto` in dynamic mode), `reasoning_effort` (`none`/`minimal`/`low`/`medium`/`high`/`xhigh`) & Google `thinkingBudget`, `"static"` escape hatch (`model_catalog: "static"`), and `@think=N` deprecation (ignored in dynamic mode, kept for static/single-account).
    - Add `model_catalog` and `model_catalog_ttl_sec` rows to the `### Multi-account configuration keys` table, and update `GET /v1/accounts` description with `models`, `catalog_age_sec`, `catalog_error`.
    - Use ONLY `*@example.com` in any new or edited examples (zero new `@gmail.com` addresses).
- **TDD Steps:**
  1. Add `test_deploy_multi_example_and_readme_document_dynamic_catalog` to `tests/test_dynamic_models_server.py`: asserts `deploy/config.multi.example.json` has `"model_catalog": "dynamic"` and `"model_catalog_ttl_sec": 900`; asserts `README.md` documents `model_catalog`, `model_catalog_ttl_sec`, `reasoning_effort`, `gemini-auto`, and `"static"` escape hatch.
  2. Run `env -i PATH=/usr/bin:/bin HOME=/nonexistent /usr/bin/python3 -m unittest tests.test_dynamic_models_server` -> confirm failure.
  3. Update `gemini_web2api/models.py`, `deploy/config.multi.example.json`, and `README.md`.
  4. Run full S2 gate:
     ```bash
     env -i PATH=/usr/bin:/bin HOME=/nonexistent /usr/bin/python3 -m unittest discover -s tests
     ```
     -> ALL tests PASS (existing 97 + all new S2 tests).

---
## Phase 3 — Integration (Lead, Wave 2 After S1 + S2 Merge)

- **Branch:** Lead integration / `main` after merging `swarm/g2a-models/s1-catalog` and `swarm/g2a-models/s2-server`.
- **Goal:** Remove the temporary stub and import fallback, prove real `catalog.py` + `session.py` + `gemini.py` + `server.py` work together end-to-end against `tests/fixtures/otAQ7b_answer.txt`, and verify AC-9 and AC-10 (3 consecutive gate passes).

---

### Task 3.1: Remove Temporary `_catalog_stub.py` and Import Fallback

- **Phase:** Phase 3 (Integration)
- **Depends on:** Phase S1 (`s1-catalog` merged), Phase S2 (`s2-server` merged)
- **Difficulty:** Easy
- **ACs:** AC-10
- **Files:**
  - Delete: `gemini_web2api/_catalog_stub.py`
  - Modify: `gemini_web2api/server.py`
  - Modify (if needed): `tests/test_dynamic_models_server.py` (ensure imports come from `gemini_web2api.catalog`, never `_catalog_stub`)
- **TDD Steps:**
  1. Delete `gemini_web2api/_catalog_stub.py` (`git rm gemini_web2api/_catalog_stub.py`).
  2. In `gemini_web2api/server.py`, replace the `try: from .catalog import ... except ImportError: from ._catalog_stub import ...` block with a direct `from .catalog import (...)`.
  3. Confirm zero remaining references: `git grep -n "_catalog_stub"` returns no matches.
  4. Run gate:
     ```bash
     env -i PATH=/usr/bin:/bin HOME=/nonexistent /usr/bin/python3 -m unittest discover -s tests
     ```
     -> ALL tests PASS against real `gemini_web2api/catalog.py`.

---

### Task 3.2: Add Real End-to-End Integration Tests (Catalog + Session + Gemini Routing + Server)

- **Phase:** Phase 3 (Integration)
- **Depends on:** 3.1
- **Difficulty:** Medium
- **ACs:** AC-1, AC-4, AC-5, AC-6, AC-10
- **Files:**
  - Modify: `tests/test_dynamic_models_server.py` (append `DynamicCatalogRealIntegrationTests`)
  - Read-only: `tests/fixtures/otAQ7b_answer.txt`
- **Interfaces:**
  - Wires REAL `AccountSession` (with fake `http_get` returning HTML with `"FdrFJe"`, `"SNlM0e"`, `"cfb2h"`, and patched `_GMAIL_RE` for `@example.com`) + REAL `AccountCatalogs(http_post=...)` returning `tests/fixtures/otAQ7b_answer.txt` + REAL `MultiAccountRuntime` + REAL `ThreadedServer` + REAL `gemini.generate` (intercepting only `gemini_web2api.gemini.urllib.request.urlopen`). No mocks on `catalog`, `resolve`, or `gemini._build_headers` / `_build_payload`.
- **TDD Steps:**
  1. Add `DynamicCatalogRealIntegrationTests` to `tests/test_dynamic_models_server.py` with:
     - `test_real_catalog_session_gemini_server_end_to_end_routing_and_headers`:
       - Calls `rt.refresh_once()`, verifies `GET /v1/models` returns the exact 4 pinned canonical names.
       - Sends `POST /v1/chat/completions` with `{"model": "gemini-4-hydrogen", "reasoning_effort": "high", "messages": [{"role": "user", "content": "ping"}]}`: asserts captured `urlopen` request carries header `x-goog-ext-525001261-jspb` with id `"56fdd199312815e2"`, capacity `2` at `[11]`, number `1` at `[14]`, thinking `2` at `[15]`, and `sess.info().gen_id` at `[16]`; `x-goog-ext-525005358-jspb[0] == inner[59]`; `inner[79] == 1`; `inner[80] == 2`; HTTP `200` response body has `"model": "gemini-everyday-help"` and header `X-Gemini-Account: acct-a@example.com`.
       - Sends `POST /v1/chat/completions` with `{"model": "gemini-3.6-flash", "messages": [{"role": "user", "content": "ping"}]}`: asserts HTTP `400` and `0` upstream `urlopen` calls.
     - `test_real_catalog_per_account_subset_failover_and_pinned_400`:
       - Account A (`acct-a@example.com`) receives a real `otAQ7b` answer containing 3 models (Auto, Hydrogen, Neon — Carbon omitted); Account B (`acct-b@example.com`) receives the full 4-model fixture.
       - Unpinned `POST /v1/chat/completions` for `"gemini-carbon"` lands on Account B with captured upstream `525001261` carrying Carbon id `"95a4c0abcba24364"` and number `8`, while Account A remains `status == "ok"` with `last_error is None`.
       - Pinned `POST /v1/chat/completions` for `"gemini-carbon"` with `"account": "acct-a@example.com"` returns HTTP `400` with `0` upstream `urlopen` calls.
  2. Run:
     ```bash
     env -i PATH=/usr/bin:/bin HOME=/nonexistent /usr/bin/python3 -m unittest tests.test_dynamic_models_server
     ```
     -> PASS.

---

### Task 3.3: Public-Repo Hygiene Check (AC-9) and 3x Gate Verification (AC-10)

- **Phase:** Phase 3 (Integration)
- **Depends on:** 3.2
- **Difficulty:** Easy
- **ACs:** AC-9, AC-10
- **Files:** Read-only verification on `main`.
- **Verification Commands:**
  1. Verify zero `_catalog_stub` remnants:
     ```bash
     ! git grep -n "_catalog_stub"
     ```
  2. Verify zero new `@gmail.com` addresses introduced since `b8806c2`:
     ```bash
     ! git diff b8806c2..HEAD -- ':!docs/superpowers/plans/*' | grep -E '^\+.*[A-Za-z0-9._%+-]+@gmail\.com'
     ```
  3. Verify no cookie / `SNlM0e` / token secrets in committed files:
     ```bash
     ! git diff b8806c2..HEAD | grep -E '^\+.*(__Secure-1PSID=[A-Za-z0-9._-]{20,}|SNlM0e":"[A-Za-z0-9._-]{20,})'
     ```
  4. Run the full test gate 3 times consecutively on `main`:
     ```bash
     for i in 1 2 3; do
       env -i PATH=/usr/bin:/bin HOME=/nonexistent /usr/bin/python3 -m unittest discover -s tests || exit 1
     done
     ```
     -> All 3 runs exit `0` with `OK`.

---

## Acceptance Criteria Traceability Matrix (AC-1..AC-10)

| AC | Requirement Summary | Phase / Task(s) | Exact Test Name(s) / Verification |
|---|---|---|---|
| **AC-1** | `parse_catalog(fixture)` -> 4 models (`8c46e95b1a07cecc`, `56fdd199312815e2`, `e6fa609c3fa255c0`, `95a4c0abcba24364`), numbers 6/1/3/8, capacity 2 field 12, pinned canonical names & alias tuples | Phase S1: S1.2; Phase 3: 3.2 | `tests/test_catalog.py::test_parse_catalog_fixture_pinned`, `tests/test_dynamic_models_server.py::test_real_catalog_session_gemini_server_end_to_end_routing_and_headers` |
| **AC-2** | Every Go test intent in S1 has a passing Python test; status 1040 and `record[5]` code raise with messages free of session values | Phase S1: S1.1, S1.2, S1.3 | `tests/test_catalog.py`: all 15 mapped tests (`test_uses_account_model_identity`, `test_reads_account_capacity`, `test_handles_alternate_rpc_fields`, `test_rejects_unavailable_sessions`, `test_rejects_missing_or_malformed_discovery`, `test_rejects_invalid_model_numbers`, `test_reports_skipped_entries`, `test_resolve_never_falls_back_from_pro`, `test_explains_auto_only_accounts`, `test_rejects_ambiguous_aliases`, `test_prefers_canonical_names_over_display_aliases`, `test_does_not_invent_legacy_aliases`, `test_fetch_sends_authenticated_rpc`, `test_reports_failures_without_session_values`, `test_without_models_is_unavailable`, `test_default_http_post_enforces_8mib_cap_and_redacts_errors`) |
| **AC-3** | `resolve("gemini-neon")`, `resolve("e6fa609c3fa255c0")`, `resolve("gemini-deeper-analysis")` -> Neon; `resolve("gemini-3.1-pro", fixture)` raises; empty list -> `unavailable=True` | Phase S1: S1.2 | `tests/test_catalog.py::test_resolve_fixture_neon_aliases_and_id`, `test_does_not_invent_legacy_aliases`, `test_without_models_is_unavailable` |
| **AC-4** | With `route`, header `525001261` matches Neon/low 17-item layout, `525005358[0] == inner[59]`, `inner[79]=3`, `inner[80]=1`; field-13 has 18 items; retries carry distinct request UUIDs; without `route` byte-identical golden | Phase S1: S1.1, S1.4; Phase 3: 3.2 | `tests/test_routing.py::test_session_info_defaults_keep_existing_constructors_compatible`, `test_account_session_extracts_optional_sid_and_reuses_gen_id_across_refreshes`, `test_route_none_payload_and_headers_golden`, `test_route_field12_headers_and_payload`, `test_route_field13_header_has_18_items`, `test_generate_retry_uses_fresh_request_uuid_per_attempt`, `test_generate_stream_httpx_retry_uses_fresh_request_uuid_and_fallback_forwards_route` |
| **AC-5** | `/v1/models` lists exactly 4 canonical names; `gemini-9-ultra` & all 8 legacy names -> 400 + 0 upstream calls on chat/responses/Google; `gemini-4-hydrogen` -> `56fdd199312815e2`; no `model` -> `gemini-auto`; `reasoning_effort` (`high`->2, `xhigh`->2, `bogus`->400) & Google `thinkingBudget` | Phase S2: S2.1, S2.2, S2.3; Phase 3: 3.2 | `tests/test_dynamic_models_server.py::test_config_defaults_and_validation_for_model_catalog_and_ttl`, `test_dynamic_default_model_defaults_to_gemini_auto_and_honors_explicit_override`, `test_dynamic_model_listings_v1_v1beta_and_root`, `test_unknown_and_all_eight_legacy_models_return_400_with_zero_upstream_calls_across_all_endpoints`, `test_alias_routes_to_discovered_model_and_returns_canonical_name_and_default_auto`, `test_reasoning_effort_and_google_thinking_budget_mapping_and_invalid_400`, `test_real_catalog_session_gemini_server_end_to_end_routing_and_headers` |
| **AC-6** | Account A lacks Carbon, B has it: unpinned Carbon lands on B without penalizing A; pinned to A -> 400 | Phase S2: S2.3; Phase 3: 3.2 | `tests/test_dynamic_models_server.py::test_account_missing_model_fails_over_without_penalty_and_pinned_returns_400`, `test_real_catalog_per_account_subset_failover_and_pinned_400` |
| **AC-7** | Catalog refresh failure keeps last good list, logs without secrets, leaves account `ok` (unless session rejected); empty union -> 503 | Phase S1: S1.3; Phase S2: S2.2, S2.3 | `tests/test_catalog.py::test_account_catalogs_cache_ttl_failure_keeps_last_good_union_snapshot`, `tests/test_dynamic_models_server.py::test_accounts_endpoint_includes_catalog_fields_and_no_secrets`, `test_refresh_once_failure_keeps_last_good_leaves_ok_unless_session_rejected`, `test_refresh_once_logs_warning_when_configured_default_model_missing_from_union`, `test_empty_catalog_union_returns_503_on_chat_responses_and_google` |
| **AC-8** | `model_catalog: "static"` and single-account mode keep today's behavior (existing tests unchanged & green) | Phase S2: S2.1, S2.2, S2.3 | `tests/test_dynamic_models_server.py::test_static_mode_and_single_account_mode_preserve_legacy_behavior` + all 97 existing tests unchanged (`tests/test_accounts.py`, `test_cookiesrc.py`, `test_session.py`, `test_modular_sync.py`, `test_multi_account_server.py`) |
| **AC-9** | `README.md` "Available Models" + `deploy/config.multi.example.json` updated; zero new `@gmail.com`; zero cookies/`SNlM0e`/tokens in committed files | Phase S2: S2.4; Phase 3: 3.3 | `tests/test_dynamic_models_server.py::test_deploy_multi_example_and_readme_document_dynamic_catalog` + Task 3.3 `git diff` grep checks |
| **AC-10** | Gate passes 3x on `main` after merge; S1 and S2 ran in parallel in separate worktrees | Phase S1, Phase S2, Phase 3: 3.1, 3.3 | Task 3.3 3x gate loop (`env -i PATH=/usr/bin:/bin HOME=/nonexistent /usr/bin/python3 -m unittest discover -s tests`) |
