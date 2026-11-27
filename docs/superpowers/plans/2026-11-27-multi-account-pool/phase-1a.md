# Phase 1a — Stream S1: Accounts & Thread-Safe Pool

**Delivers:** `Account`, `FORBIDDEN_EMAILS`, `NoAccountAvailable`, `parse_accounts`, `AccountPool`, and `Lease` in `gemini_web2api/accounts.py`, verified by `tests/test_accounts.py` (stdlib only, thread-safe, fake-clock deterministic).

**ACs Covered:** AC-2, AC-3

## Global Constraints

- **Stdlib only:** No third-party imports (`dataclasses`, `threading`, `time`, `typing` only).
- **Gate command:** `python3 -m unittest discover -s tests` (system `python3` 3.10, no third-party packages).
- **No network in tests:** Pure in-memory unit & threading tests only.
- **Never log cookie values:** This module handles emails and `/u/N` indices only; `snapshot()` must never contain cookie fields.
- **Ownership (S1 only):** Edit ONLY `gemini_web2api/accounts.py` and `tests/test_accounts.py`. Never import from `server.py`, `gemini.py`, or `config.py`. Never edit `pyproject.toml`, `requirements.txt`, or root `gemini_web2api.py` (D1).
- **Lead decision D3:** `NoAccountAvailable(Exception)` lives in `gemini_web2api/accounts.py`.

---

## Task 1a.1: `Account`, `FORBIDDEN_EMAILS`, `NoAccountAvailable`, and `parse_accounts`

- **Phase:** 1a (S1)
- **Depends on:** none
- **Difficulty:** Easy
- **Files:**
  - Create: `gemini_web2api/accounts.py`
  - Create: `tests/test_accounts.py`

### Interfaces (fixed by spec + D3)

```python
FORBIDDEN_EMAILS: frozenset[str] = frozenset({"blocked-demo@gmail.com"})

class NoAccountAvailable(Exception):
    """Raised when no usable account can be leased within timeout."""

@dataclass(frozen=True)
class Account:
    email: str   # lower-cased & stripped
    u_index: int # >= 0

def parse_accounts(spec) -> list[Account]:
    """Parse "a@x:4,b@y:2" or list of "a@x:4" / {"email": ..., "u": ...}.
    Preserves order. Raises ValueError (naming the bad item) on invalid input,
    negative/non-int u_index, duplicate email or u_index, empty spec, or
    any email in FORBIDDEN_EMAILS.
    """
```

### TDD Steps

1. **Write failing tests first** in `tests/test_accounts.py` (`ParseAccountsTests`):
   ```python
   import unittest
   from gemini_web2api.accounts import Account, FORBIDDEN_EMAILS, parse_accounts

   class ParseAccountsTests(unittest.TestCase):
       def test_parse_csv_string_preserves_order_and_normalizes(self):
           got = parse_accounts(" Demo-A@gmail.com:4 , demo-b@gmail.com:2 ")
           self.assertEqual(got, [
               Account("demo-a@gmail.com", 4),
               Account("demo-b@gmail.com", 2),
           ])

       def test_parse_list_of_strings_and_dicts_including_u_zero(self):
           got = parse_accounts([
               "a@gmail.com:0",
               {"email": "B@Gmail.com", "u": 2},
           ])
           self.assertEqual(got, [Account("a@gmail.com", 0), Account("b@gmail.com", 2)])

       def test_rejects_forbidden_email_case_insensitive(self):
           with self.assertRaisesRegex(ValueError, "blocked-demo@gmail.com"):
               parse_accounts("Blocked-Demo@gmail.com:0,a@gmail.com:1")

       def test_rejects_duplicate_email_and_duplicate_u_index(self):
           with self.assertRaisesRegex(ValueError, "a@gmail.com"):
               parse_accounts("a@gmail.com:1,A@gmail.com:2")
           with self.assertRaisesRegex(ValueError, "4"):
               parse_accounts("a@gmail.com:4,b@gmail.com:4")

       def test_rejects_malformed_negative_bool_and_empty(self):
           for bad in [
               "", "   ", [], "no_colon", "a@gmail.com:abc", "a@gmail.com:-1",
               "not-an-email:1", "a@gmail.com:1,", [{"email": "a@gmail.com", "u": True}],
               [{"email": "a@gmail.com"}], 123,
           ]:
               with self.subTest(bad=bad):
                   with self.assertRaises(ValueError):
                       parse_accounts(bad)
   ```
   Run: `python3 -m unittest tests/test_accounts.py` -> expect `ModuleNotFoundError`.

2. **Implement `Account`, `FORBIDDEN_EMAILS`, `NoAccountAvailable`, `parse_accounts`** in `gemini_web2api/accounts.py`:
   - In `Account.__post_init__`: normalize `email = self.email.strip().lower()` via `object.__setattr__`; validate `isinstance(self.u_index, int) and not isinstance(self.u_index, bool) and self.u_index >= 0`, and `"@" in self.email` with no whitespace.
   - In `parse_accounts(spec)`:
     - Accept `str` (split by `,`, reject blank/trailing empty segment) or `list`/`tuple` of `str` or `dict` (`{"email": ..., "u": ...}`).
     - For `"email:u"` strings: split on `":"` (must yield exactly 2 parts, parse `u` as integer, reject non-digits/negative).
     - For dicts: require keys `"email"` (str) and `"u"` (int, rejecting `bool`, or digit-only str if desired—prefer strict int excluding `bool` so config JSON integers work cleanly).
     - Check `email in FORBIDDEN_EMAILS`, `email in seen_emails`, `u_index in seen_u` -> raise `ValueError` naming the offending item/value.
     - Reject empty result list (`ValueError("accounts list is empty")`).

3. **Verify:** `python3 -m unittest tests/test_accounts.py` -> all `ParseAccountsTests` pass.

---

## Task 1a.2: Thread-Safe `AccountPool` and `Lease`

- **Phase:** 1a (S1)
- **Depends on:** Task 1a.1
- **Difficulty:** Hard
- **Files:**
  - Modify: `gemini_web2api/accounts.py`
  - Modify: `tests/test_accounts.py`

### Interfaces (fixed by spec)

```python
class AccountPool:
    def __init__(
        self,
        accounts: list[Account],
        *,
        max_concurrency: int = 2,
        cooldown_sec: float = 60.0,
        acquire_timeout_sec: float = 120.0,
        clock=time.monotonic,
    ) -> None: ...

    def lease(
        self,
        *,
        pin: str | None = None,
        exclude: frozenset[str] = frozenset(),
    ) -> "Lease": ...   # context manager

    def mark_cooldown(self, email: str, reason: str, seconds: float | None = None) -> None: ...
    def mark_invalid(self, email: str, reason: str) -> None: ...
    def mark_ok(self, email: str) -> None: ...
    def snapshot(self) -> list[dict]: ...  # public status only, never cookies

class Lease:
    account: Account
    def fail(self, kind: str, reason: str) -> None: ...  # kind in {"rate", "auth", "upstream"}
    def __enter__(self) -> "Lease": ...
    def __exit__(self, exc_type, exc_val, exc_tb) -> None: ...
```

### Behavioral Contract

- **Internal state (`_SlotState`)**: `account`, `status` (`"ok" | "cooldown" | "invalid"`), `in_flight` (int), `cooldown_until` (float), `last_lease_seq` (int, 0 initially), `last_ok` (float | None), `last_error` (str | None). Protected by a single `threading.Condition()`.
- **Constructor validation**: reject empty `accounts` (`ValueError`), `max_concurrency < 1` (`ValueError`).
- **Cooldown expiry**: before every selection or `snapshot()`, for any slot with `status == "cooldown"` and `clock() >= cooldown_until`, set `status = "ok"`, `cooldown_until = 0.0`.
- **Selection (`pin=None`)**:
  - Normalize `exclude = frozenset(e.strip().lower() for e in exclude)`.
  - Usable candidates = slots with `email not in exclude`, `status == "ok"`, `in_flight < max_concurrency`.
  - Pick `min` by `(s.in_flight, s.last_lease_seq, config_idx)`. Increment `s.in_flight += 1`, `self._lease_seq += 1`, `s.last_lease_seq = self._lease_seq`.
  - If no candidate is usable right now:
    - Check if any non-excluded slot has `status == "ok"` (i.e. busy, `in_flight >= max_concurrency`).
    - If ZERO non-excluded slots are `"ok"`, raise `NoAccountAvailable(self._format_states(now))` immediately.
    - Otherwise wait on `self._cond.wait(timeout=wait_for)` until either a slot opens or `clock() >= logical_deadline` OR `time.monotonic() >= wall_deadline` (dual-deadline guard ensures fake clocks never spin infinitely). On timeout, raise `NoAccountAvailable(self._format_states(now))`.
- **Selection (`pin` given)**:
  - Normalize `pin = pin.strip().lower()`. Unknown email -> raise `ValueError(f"unknown account: {pin}")` immediately.
  - If `pin in exclude` -> raise `NoAccountAvailable(...)` immediately.
  - If pinned slot has `status in ("invalid", "cooldown")` (after cooldown expiry check) -> raise `NoAccountAvailable(...)` immediately including its state.
  - If pinned slot is `"ok"` and `in_flight >= max_concurrency` -> wait up to `acquire_timeout_sec` (dual-deadline guard), then raise `NoAccountAvailable(...)`.
- **`Lease` lifecycle**:
  - `__enter__` returns `self`.
  - `fail(kind, reason)`: validate `kind in {"rate", "auth", "upstream"}` (else `ValueError`); mark `self._failed = True`.
    - `"rate"` -> `pool.mark_cooldown(email, reason)`
    - `"auth"` -> `pool.mark_invalid(email, reason)`
    - `"upstream"` -> no state change on slot.
  - `__exit__`: idempotent release (guarded by `self._released` flag) under `self._cond`: decrement `in_flight -= 1`; if `not self._failed and exc_type is None`: set `s.last_ok = clock()`; call `self._cond.notify_all()`. Always releases even if an exception was raised inside `with`.
- **`mark_ok(email)`**: under lock, set `status = "ok"`, `cooldown_until = 0.0`, `last_error = None`, `last_ok = clock()`, `self._cond.notify_all()`. (Only way an `"invalid"` account becomes usable again.)
- **`snapshot()`**: returns list of dicts in account order:
  ```python
  {
      "email": s.account.email,
      "u": s.account.u_index,
      "status": s.status,
      "in_flight": s.in_flight,
      "cooldown_remaining_sec": round(max(0.0, s.cooldown_until - now), 2) if s.status == "cooldown" else 0.0,
      "last_error": s.last_error,
      "last_ok_age_sec": round(max(0.0, now - s.last_ok), 2) if s.last_ok is not None else None,
  }
  ```

### TDD Steps

1. **Write failing tests first** in `tests/test_accounts.py` (`AccountPoolTests`) covering AC-3 and every state transition:
   - `test_four_threads_two_accounts_concurrency_one` (AC-3): 2 accounts, `max_concurrency=1`, 4 threads leasing simultaneously; track per-account concurrent count and global peak with a barrier/event; assert `max_in_flight_per_account <= 1`, threads 3 & 4 block until a release and then succeed, final `in_flight == 0` for both accounts.
   - `test_fewest_in_flight_and_lru_tie_breaking`: frozen fake clock; lease A, release, lease next -> B (LRU); while B is held, next lease -> A (fewest in-flight).
   - `test_pin_valid_busy_invalid_cooldown_unknown`:
     - Unknown pin -> `ValueError`.
     - Valid pin -> always returns pinned account even when another account has fewer in-flight.
     - Busy pin -> waits and acquires after release (or raises `NoAccountAvailable` after `acquire_timeout_sec`).
     - Pinned account in cooldown or invalid -> raises `NoAccountAvailable` immediately (assert elapsed < 0.1s even with `acquire_timeout_sec=120`) and message contains account email and state.
   - `test_fail_rate_cooldown_and_fake_clock_recovery` (AC-3): `lease.fail("rate", "429")` puts A in cooldown for `cooldown_sec=60`; next lease skips A and picks B; `snapshot()` shows A `status="cooldown"`, `cooldown_remaining_sec=60.0`; advance fake clock by 60s -> A becomes `"ok"` and is leased again.
   - `test_fail_auth_invalid_requires_mark_ok`: `lease.fail("auth", "401")` marks A `"invalid"`; advancing clock does NOT recover A; `pool.mark_ok(A)` makes A `"ok"` again.
   - `test_fail_upstream_keeps_status_ok_without_updating_last_ok`: `lease.fail("upstream", "500")` leaves status `"ok"` and `last_ok` unchanged (`None`).
   - `test_exception_inside_with_releases_slot`: raising `RuntimeError` inside `with pool.lease()` decrements `in_flight` back to 0 and notifies waiters.
   - `test_exclude_and_all_exhausted_message`: excluding all usable accounts raises `NoAccountAvailable` listing each account's state.
   - `test_snapshot_keys_and_no_cookies`: verify exact 7 keys (`email`, `u`, `status`, `in_flight`, `cooldown_remaining_sec`, `last_error`, `last_ok_age_sec`) and `last_ok_age_sec` updates after a successful lease.

2. **Implement `AccountPool` and `Lease`** in `gemini_web2api/accounts.py`.

3. **Run full gate:**
   ```bash
   python3 -m unittest discover -s tests
   ```
   Expected: all 18 existing tests + all new `test_accounts.py` tests PASS.
