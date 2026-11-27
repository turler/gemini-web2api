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

<!-- PHASE_S1_PLACEHOLDER -->
<!-- PHASE_S2_PLACEHOLDER -->
<!-- PHASE_3_PLACEHOLDER -->
<!-- AC_MATRIX_PLACEHOLDER -->
