"""Account parsing and thread-safe leasing pool for multi-account mode.

Standard library only. Handles emails and /u/N indices only; never stores or
exposes cookie values.
"""

from __future__ import annotations

from dataclasses import dataclass
import threading
import time
from typing import Any, Callable, Iterable


# Built-in deny list. Empty on purpose: real addresses belong in the config key
# "forbidden_accounts", not in a public repo.
FORBIDDEN_EMAILS: frozenset[str] = frozenset()

_VALID_FAIL_KINDS: frozenset[str] = frozenset({"rate", "auth", "upstream"})


class NoAccountAvailable(Exception):
    """Raised when no usable account can be leased within timeout."""


@dataclass(frozen=True)
class Account:
    email: str   # lower-cased & stripped
    u_index: int  # >= 0

    def __post_init__(self) -> None:
        if not isinstance(self.email, str):
            raise ValueError(f"invalid account email: {self.email!r}")
        normalized = self.email.strip().lower()
        local, sep, domain = normalized.partition("@")
        if (
            not sep
            or not local
            or not domain
            or "@" in domain
            or any(ch.isspace() for ch in normalized)
        ):
            raise ValueError(f"invalid account email: {self.email!r}")
        if (
            isinstance(self.u_index, bool)
            or not isinstance(self.u_index, int)
            or self.u_index < 0
        ):
            raise ValueError(f"invalid account u_index: {self.u_index!r}")
        object.__setattr__(self, "email", normalized)


def _parse_account_item(item: Any) -> Account:
    if isinstance(item, str):
        stripped = item.strip()
        if not stripped:
            raise ValueError(f"invalid account item: {item!r}")
        parts = stripped.split(":")
        if len(parts) != 2:
            raise ValueError(f"invalid account item: {item!r}")
        email_raw, u_raw = parts[0].strip(), parts[1].strip()
        if not u_raw or not u_raw.isascii() or not u_raw.isdigit():
            raise ValueError(f"invalid account item: {item!r}")
        try:
            return Account(email_raw, int(u_raw))
        except ValueError as exc:
            raise ValueError(f"invalid account item {item!r}: {exc}") from exc

    if isinstance(item, dict):
        if "email" not in item or "u" not in item:
            raise ValueError(f"invalid account item: {item!r}")
        email_raw = item["email"]
        u_raw = item["u"]
        if (
            not isinstance(email_raw, str)
            or isinstance(u_raw, bool)
            or not isinstance(u_raw, int)
            or u_raw < 0
        ):
            raise ValueError(f"invalid account item: {item!r}")
        try:
            return Account(email_raw, u_raw)
        except ValueError as exc:
            raise ValueError(f"invalid account item {item!r}: {exc}") from exc

    raise ValueError(f"invalid account item: {item!r}")


def parse_accounts(spec: Any, forbidden: Iterable[str] | None = None) -> list[Account]:
    """Parse "a@x:4,b@y:2" or list of "a@x:4" / {"email": ..., "u": ...}.

    Preserves order. Raises ValueError (naming the bad item) on invalid input,
    negative/non-int u_index, duplicate email or u_index, empty spec, or
    any email in FORBIDDEN_EMAILS or the `forbidden` argument.
    """
    if isinstance(spec, str):
        if not spec.strip():
            raise ValueError("accounts spec is empty")
        raw_items: list[Any] = spec.split(",")
    elif isinstance(spec, (list, tuple)):
        if not spec:
            raise ValueError("accounts list is empty")
        raw_items = list(spec)
    else:
        raise ValueError(f"invalid accounts spec: {spec!r}")

    if forbidden is None:
        extra_forbidden: frozenset[str] = frozenset()
    elif isinstance(forbidden, (list, tuple, set, frozenset)):
        extra_forbidden = frozenset(
            str(e).strip().lower() for e in forbidden if str(e).strip()
        )
    else:
        raise ValueError(f"invalid forbidden list: {forbidden!r}")
    denied = FORBIDDEN_EMAILS | extra_forbidden

    accounts: list[Account] = []
    seen_emails: set[str] = set()
    seen_u: set[int] = set()

    for raw in raw_items:
        acct = _parse_account_item(raw)
        if acct.email in denied:
            raise ValueError(f"forbidden account email: {acct.email}")
        if acct.email in seen_emails:
            raise ValueError(f"duplicate account email: {acct.email}")
        if acct.u_index in seen_u:
            raise ValueError(f"duplicate account u_index: {acct.u_index}")
        seen_emails.add(acct.email)
        seen_u.add(acct.u_index)
        accounts.append(acct)

    return accounts


@dataclass
class _SlotState:
    account: Account
    config_idx: int
    status: str = "ok"          # "ok" | "cooldown" | "invalid"
    in_flight: int = 0
    cooldown_until: float = 0.0
    last_lease_seq: int = 0
    last_ok: float | None = None
    last_error: str | None = None


class Lease:
    """Context manager representing an active lease on one Account."""

    def __init__(self, pool: AccountPool, account: Account) -> None:
        self._pool = pool
        self.account = account
        self._failed = False
        self._released = False

    def fail(self, kind: str, reason: str) -> None:
        if kind not in _VALID_FAIL_KINDS:
            raise ValueError(f"invalid failure kind: {kind!r}")
        self._failed = True
        if kind == "rate":
            self._pool.mark_cooldown(self.account.email, reason)
        elif kind == "auth":
            self._pool.mark_invalid(self.account.email, reason)
        # kind == "upstream": no state change on slot

    def __enter__(self) -> Lease:
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        succeeded = (not self._failed) and (exc_type is None)
        self._pool._release(self, succeeded=succeeded)


class AccountPool:
    """Thread-safe account pool with concurrency limits, pinning, and health states."""

    def __init__(
        self,
        accounts: list[Account],
        *,
        max_concurrency: int = 2,
        cooldown_sec: float = 60.0,
        acquire_timeout_sec: float = 120.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        acct_list = list(accounts)
        if not acct_list:
            raise ValueError("accounts must not be empty")
        if (
            isinstance(max_concurrency, bool)
            or not isinstance(max_concurrency, int)
            or max_concurrency < 1
        ):
            raise ValueError(f"max_concurrency must be >= 1, got {max_concurrency!r}")
        if isinstance(cooldown_sec, bool) or cooldown_sec < 0:
            raise ValueError(f"cooldown_sec must be >= 0, got {cooldown_sec!r}")
        if isinstance(acquire_timeout_sec, bool) or acquire_timeout_sec < 0:
            raise ValueError(
                f"acquire_timeout_sec must be >= 0, got {acquire_timeout_sec!r}"
            )

        self._cond = threading.Condition()
        self._slots: list[_SlotState] = []
        self._by_email: dict[str, _SlotState] = {}
        for idx, acct in enumerate(acct_list):
            if acct.email in self._by_email:
                raise ValueError(f"duplicate account email: {acct.email}")
            slot = _SlotState(account=acct, config_idx=idx)
            self._slots.append(slot)
            self._by_email[acct.email] = slot

        self._max_concurrency = max_concurrency
        self._cooldown_sec = float(cooldown_sec)
        self._acquire_timeout_sec = float(acquire_timeout_sec)
        self._clock = clock
        self._lease_seq = 0

    def _get_slot_locked(self, email: str) -> _SlotState:
        key = email.strip().lower()
        slot = self._by_email.get(key)
        if slot is None:
            raise ValueError(f"unknown account: {key}")
        return slot

    def _expire_cooldowns_locked(self, now: float) -> None:
        for slot in self._slots:
            if slot.status == "cooldown" and now >= slot.cooldown_until:
                slot.status = "ok"
                slot.cooldown_until = 0.0

    def _format_states_locked(self, now: float) -> str:
        parts: list[str] = []
        for slot in self._slots:
            desc = (
                f"{slot.account.email}: status={slot.status} "
                f"in_flight={slot.in_flight}/{self._max_concurrency}"
            )
            if slot.status == "cooldown":
                rem = max(0.0, slot.cooldown_until - now)
                desc += f" cooldown_remaining={rem:.1f}s"
            if slot.last_error:
                desc += f" last_error={slot.last_error}"
            parts.append(desc)
        return "; ".join(parts)

    def _grant_locked(self, slot: _SlotState) -> Lease:
        slot.in_flight += 1
        self._lease_seq += 1
        slot.last_lease_seq = self._lease_seq
        return Lease(self, slot.account)

    def _release(self, lease: Lease, *, succeeded: bool) -> None:
        with self._cond:
            if lease._released:
                return
            lease._released = True
            slot = self._by_email[lease.account.email]
            slot.in_flight = max(0, slot.in_flight - 1)
            if succeeded:
                slot.last_ok = self._clock()
            self._cond.notify_all()

    def lease(
        self,
        *,
        pin: str | None = None,
        exclude: Iterable[str] = frozenset(),
    ) -> Lease:
        exclude_norm = frozenset(e.strip().lower() for e in exclude)
        pin_norm = pin.strip().lower() if pin is not None else None

        with self._cond:
            if pin_norm is not None and pin_norm not in self._by_email:
                raise ValueError(f"unknown account: {pin_norm}")

            logical_deadline = self._clock() + self._acquire_timeout_sec
            wall_deadline = time.monotonic() + self._acquire_timeout_sec

            while True:
                now = self._clock()
                self._expire_cooldowns_locked(now)
                next_cooldown_rem: float | None = None

                if pin_norm is not None:
                    slot = self._by_email[pin_norm]
                    if pin_norm in exclude_norm:
                        raise NoAccountAvailable(
                            f"pinned account {pin_norm} is excluded; "
                            f"{self._format_states_locked(now)}"
                        )
                    if slot.status != "ok":
                        raise NoAccountAvailable(
                            f"pinned account {pin_norm} unavailable ({slot.status}); "
                            f"{self._format_states_locked(now)}"
                        )
                    if slot.in_flight < self._max_concurrency:
                        return self._grant_locked(slot)
                else:
                    non_excluded = [
                        s for s in self._slots if s.account.email not in exclude_norm
                    ]
                    usable = [
                        s
                        for s in non_excluded
                        if s.status == "ok" and s.in_flight < self._max_concurrency
                    ]
                    if usable:
                        chosen = min(
                            usable,
                            key=lambda s: (s.in_flight, s.last_lease_seq, s.config_idx),
                        )
                        return self._grant_locked(chosen)
                    if not any(s.status == "ok" for s in non_excluded):
                        raise NoAccountAvailable(
                            f"no account available: {self._format_states_locked(now)}"
                        )
                    cooldown_rems = [
                        s.cooldown_until - now
                        for s in non_excluded
                        if s.status == "cooldown" and s.cooldown_until > now
                    ]
                    if cooldown_rems:
                        next_cooldown_rem = min(cooldown_rems)

                rem_logical = logical_deadline - now
                rem_wall = wall_deadline - time.monotonic()
                wait_for = min(rem_logical, rem_wall)
                if wait_for <= 0:
                    raise NoAccountAvailable(
                        f"timed out waiting for account: {self._format_states_locked(now)}"
                    )
                if next_cooldown_rem is not None:
                    wait_for = min(wait_for, next_cooldown_rem)
                self._cond.wait(timeout=wait_for)

    def mark_cooldown(
        self, email: str, reason: str, seconds: float | None = None
    ) -> None:
        dur = self._cooldown_sec if seconds is None else float(seconds)
        if isinstance(seconds, bool) or dur < 0:
            raise ValueError(f"cooldown seconds must be >= 0, got {seconds!r}")
        with self._cond:
            slot = self._get_slot_locked(email)
            if slot.status == "invalid":
                if not slot.last_error:
                    slot.last_error = reason
                return
            slot.status = "cooldown"
            slot.cooldown_until = self._clock() + dur
            slot.last_error = reason
            self._cond.notify_all()

    def mark_invalid(self, email: str, reason: str) -> None:
        with self._cond:
            slot = self._get_slot_locked(email)
            slot.status = "invalid"
            slot.cooldown_until = 0.0
            slot.last_error = reason
            self._cond.notify_all()

    def mark_ok(self, email: str) -> None:
        with self._cond:
            slot = self._get_slot_locked(email)
            slot.status = "ok"
            slot.cooldown_until = 0.0
            slot.last_error = None
            slot.last_ok = self._clock()
            self._cond.notify_all()

    def snapshot(self) -> list[dict[str, Any]]:
        with self._cond:
            now = self._clock()
            self._expire_cooldowns_locked(now)
            return [
                {
                    "email": s.account.email,
                    "u": s.account.u_index,
                    "status": s.status,
                    "in_flight": s.in_flight,
                    "cooldown_remaining_sec": (
                        round(max(0.0, s.cooldown_until - now), 2)
                        if s.status == "cooldown"
                        else 0.0
                    ),
                    "last_error": s.last_error,
                    "last_ok_age_sec": (
                        round(max(0.0, now - s.last_ok), 2)
                        if s.last_ok is not None
                        else None
                    ),
                }
                for s in self._slots
            ]
