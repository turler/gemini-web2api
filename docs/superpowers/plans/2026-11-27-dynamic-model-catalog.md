# Dynamic Model Catalog Implementation Plan (`g2a-models`)

> **Status:** Skeleton committed — Phase S1, Phase S2, Phase 3 (Integration), and AC Traceability Matrix follow in incremental commits.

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

<!-- PHASE_S2_PLACEHOLDER -->
<!-- PHASE_S2_PLACEHOLDER -->
<!-- PHASE_3_PLACEHOLDER -->
<!-- AC_MATRIX_PLACEHOLDER -->
