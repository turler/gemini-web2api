"""Unit tests for gemini_web2api.accounts (Task 1a.1 & Task 1a.2)."""

from __future__ import annotations

import threading
import time
import unittest

from gemini_web2api.accounts import (
    Account,
    AccountPool,
    FORBIDDEN_EMAILS,
    Lease,
    NoAccountAvailable,
    parse_accounts,
)


class FakeClock:
    """Thread-safe controllable monotonic clock for deterministic tests."""

    def __init__(self, start: float = 100.0) -> None:
        self._lock = threading.Lock()
        self._now = float(start)

    def __call__(self) -> float:
        with self._lock:
            return self._now

    def advance(self, seconds: float) -> float:
        with self._lock:
            self._now += float(seconds)
            return self._now


class ParseAccountsTests(unittest.TestCase):
    def test_builtin_forbidden_emails_is_empty_frozenset(self):
        # Real addresses live in config ("forbidden_accounts"), never in the repo.
        self.assertEqual(FORBIDDEN_EMAILS, frozenset())
        self.assertIsInstance(FORBIDDEN_EMAILS, frozenset)

    def test_no_account_available_is_exception(self):
        self.assertTrue(issubclass(NoAccountAvailable, Exception))

    def test_account_normalizes_and_validates(self):
        acct = Account("  User@Example.COM ", 0)
        self.assertEqual(acct.email, "user@example.com")
        self.assertEqual(acct.u_index, 0)
        with self.assertRaises(Exception):
            acct.email = "other@example.com"  # type: ignore[misc]
        for bad_email, bad_u in [
            ("no-at-sign", 0),
            ("@gmail.com", 0),
            ("user@", 0),
            ("a b@gmail.com", 0),
            ("a@b@gmail.com", 0),
            ("a@gmail.com", -1),
            ("a@gmail.com", True),
            ("a@gmail.com", "1"),
            (123, 0),
        ]:
            with self.subTest(bad_email=bad_email, bad_u=bad_u):
                with self.assertRaises(ValueError):
                    Account(bad_email, bad_u)  # type: ignore[arg-type]

    def test_parse_csv_string_preserves_order_and_normalizes(self):
        got = parse_accounts(" Demo-A@gmail.com:4 , demo-b@gmail.com:2 ")
        self.assertEqual(
            got,
            [
                Account("demo-a@gmail.com", 4),
                Account("demo-b@gmail.com", 2),
            ],
        )

    def test_parse_list_of_strings_and_dicts_including_u_zero(self):
        got = parse_accounts(
            [
                "a@gmail.com:0",
                {"email": "B@Gmail.com", "u": 2},
            ]
        )
        self.assertEqual(
            got,
            [Account("a@gmail.com", 0), Account("b@gmail.com", 2)],
        )

    def test_parse_tuple_form(self):
        got = parse_accounts(("first@gmail.com:6", {"email": "second@gmail.com", "u": 8}))
        self.assertEqual(
            got,
            [Account("first@gmail.com", 6), Account("second@gmail.com", 8)],
        )

    def test_rejects_forbidden_email_case_insensitive(self):
        with self.assertRaisesRegex(ValueError, "blocked-demo@gmail.com"):
            parse_accounts("Blocked-Demo@gmail.com:0,a@gmail.com:1",
                           forbidden=["blocked-demo@gmail.com"])
        with self.assertRaisesRegex(ValueError, "blocked-demo@gmail.com"):
            parse_accounts([{"email": " BLOCKED-DEMO@GMAIL.COM ", "u": 3}],
                           forbidden=["blocked-demo@gmail.com"])

    def test_rejects_duplicate_email_and_duplicate_u_index(self):
        with self.assertRaisesRegex(ValueError, "a@gmail.com"):
            parse_accounts("a@gmail.com:1,A@gmail.com:2")
        with self.assertRaisesRegex(ValueError, "4"):
            parse_accounts("a@gmail.com:4,b@gmail.com:4")

    def test_rejects_malformed_negative_bool_and_empty(self):
        for bad in [
            "",
            "   ",
            [],
            (),
            None,
            "no_colon",
            "a@gmail.com:abc",
            "a@gmail.com:-1",
            "a@gmail.com:+1",
            "a@gmail.com:1:2",
            "not-an-email:1",
            "@gmail.com:1",
            "a@:1",
            "a b@gmail.com:1",
            "a@gmail.com:1,",
            ",a@gmail.com:1",
            "a@gmail.com:1,,b@gmail.com:2",
            [{"email": "a@gmail.com", "u": True}],
            [{"email": "a@gmail.com", "u": False}],
            [{"email": "a@gmail.com", "u": -1}],
            [{"email": "a@gmail.com", "u": "1"}],
            [{"email": "a@gmail.com"}],
            [{"u": 1}],
            [{"email": 123, "u": 1}],
            [123],
            {"email": "a@gmail.com", "u": 1},
            123,
        ]:
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    parse_accounts(bad)


class AccountPoolTests(unittest.TestCase):
    def setUp(self) -> None:
        self.acct_a = Account("a@gmail.com", 4)
        self.acct_b = Account("b@gmail.com", 2)

    def test_constructor_validation(self):
        with self.assertRaises(ValueError):
            AccountPool([])
        with self.assertRaises(ValueError):
            AccountPool([self.acct_a, Account("A@gmail.com", 5)])
        with self.assertRaises(ValueError):
            AccountPool([self.acct_a], max_concurrency=0)
        with self.assertRaises(ValueError):
            AccountPool([self.acct_a], max_concurrency=True)  # type: ignore[arg-type]
        with self.assertRaises(ValueError):
            AccountPool([self.acct_a], cooldown_sec=-1.0)
        with self.assertRaises(ValueError):
            AccountPool([self.acct_a], acquire_timeout_sec=-0.1)

    def test_four_threads_two_accounts_concurrency_one(self):
        pool = AccountPool(
            [self.acct_a, self.acct_b],
            max_concurrency=1,
            acquire_timeout_sec=5.0,
        )
        tracker_lock = threading.Lock()
        active_per_acct = {self.acct_a.email: 0, self.acct_b.email: 0}
        peak_per_acct = {self.acct_a.email: 0, self.acct_b.email: 0}
        active_global = 0
        peak_global = 0
        completed: list[str] = []
        errors: list[BaseException] = []

        holders_ready = threading.Event()
        release_holders = threading.Event()
        waiter_started = [threading.Event(), threading.Event()]
        waiter_acquired = [threading.Event(), threading.Event()]

        def holder() -> None:
            nonlocal active_global, peak_global
            try:
                with pool.lease() as lease:
                    self.assertIsInstance(lease, Lease)
                    email = lease.account.email
                    with tracker_lock:
                        active_per_acct[email] += 1
                        peak_per_acct[email] = max(peak_per_acct[email], active_per_acct[email])
                        active_global += 1
                        peak_global = max(peak_global, active_global)
                        if active_global == 2:
                            holders_ready.set()
                    if not release_holders.wait(timeout=5.0):
                        raise TimeoutError("release_holders timed out")
                    with tracker_lock:
                        active_per_acct[email] -= 1
                        active_global -= 1
                        completed.append(email)
            except BaseException as exc:  # pragma: no cover - surfaced below
                errors.append(exc)

        def waiter(idx: int) -> None:
            nonlocal active_global, peak_global
            try:
                waiter_started[idx].set()
                with pool.lease() as lease:
                    waiter_acquired[idx].set()
                    email = lease.account.email
                    with tracker_lock:
                        active_per_acct[email] += 1
                        peak_per_acct[email] = max(peak_per_acct[email], active_per_acct[email])
                        active_global += 1
                        peak_global = max(peak_global, active_global)
                    with tracker_lock:
                        active_per_acct[email] -= 1
                        active_global -= 1
                        completed.append(email)
            except BaseException as exc:  # pragma: no cover - surfaced below
                errors.append(exc)

        threads = [
            threading.Thread(target=holder, daemon=True),
            threading.Thread(target=holder, daemon=True),
        ]
        for t in threads:
            t.start()

        self.assertTrue(holders_ready.wait(timeout=5.0), "holders did not acquire both accounts")

        waiter_threads = [
            threading.Thread(target=waiter, args=(0,), daemon=True),
            threading.Thread(target=waiter, args=(1,), daemon=True),
        ]
        for t in waiter_threads:
            t.start()
        for ev in waiter_started:
            self.assertTrue(ev.wait(timeout=5.0))

        # Waiters 3 & 4 must remain blocked while both accounts are at max_concurrency=1.
        self.assertFalse(waiter_acquired[0].wait(timeout=0.05))
        self.assertFalse(waiter_acquired[1].wait(timeout=0.05))

        release_holders.set()

        for t in threads + waiter_threads:
            t.join(timeout=5.0)
            self.assertFalse(t.is_alive(), "worker thread leaked")

        self.assertEqual(errors, [])
        self.assertEqual(len(completed), 4)
        self.assertEqual(peak_per_acct[self.acct_a.email], 1)
        self.assertEqual(peak_per_acct[self.acct_b.email], 1)
        self.assertEqual(peak_global, 2)
        snap = pool.snapshot()
        self.assertEqual([row["in_flight"] for row in snap], [0, 0])

    def test_fewest_in_flight_and_lru_tie_breaking(self):
        clock = FakeClock(100.0)
        pool = AccountPool(
            [self.acct_a, self.acct_b],
            max_concurrency=2,
            clock=clock,
        )
        # First lease picks A (config order tie-break).
        with pool.lease() as lease1:
            self.assertEqual(lease1.account, self.acct_a)

        # Both at in_flight=0; B is least recently leased -> picks B.
        with pool.lease() as lease2:
            self.assertEqual(lease2.account, self.acct_b)
            # While B is held (in_flight=1), A has in_flight=0 -> picks A.
            with pool.lease() as lease3:
                self.assertEqual(lease3.account, self.acct_a)
                # Both at in_flight=1; B's lease_seq (2) < A's lease_seq (3) -> picks B.
                with pool.lease() as lease4:
                    self.assertEqual(lease4.account, self.acct_b)

        self.assertEqual([r["in_flight"] for r in pool.snapshot()], [0, 0])

    def test_pin_valid_busy_invalid_cooldown_unknown(self):
        clock = FakeClock(200.0)
        pool = AccountPool(
            [self.acct_a, self.acct_b],
            max_concurrency=2,
            cooldown_sec=60.0,
            acquire_timeout_sec=120.0,
            clock=clock,
        )

        # Unknown pin -> ValueError immediately.
        with self.assertRaisesRegex(ValueError, "unknown@gmail.com"):
            pool.lease(pin="Unknown@Gmail.com")

        # Valid pin always picks pinned account even if other account has fewer in_flight.
        with pool.lease(pin=" B@Gmail.com ") as l1:
            self.assertEqual(l1.account, self.acct_b)
            with pool.lease(pin="b@gmail.com") as l2:
                self.assertEqual(l2.account, self.acct_b)

        # Pinned account excluded -> NoAccountAvailable immediately.
        t0 = time.monotonic()
        with self.assertRaisesRegex(NoAccountAvailable, "a@gmail.com"):
            pool.lease(pin="a@gmail.com", exclude=frozenset({"A@gmail.com"}))
        self.assertLess(time.monotonic() - t0, 0.1)

        # Pinned account in cooldown -> NoAccountAvailable immediately (no 120s wait).
        pool.mark_cooldown("a@gmail.com", "429 rate limit")
        t0 = time.monotonic()
        with self.assertRaises(NoAccountAvailable) as ctx:
            pool.lease(pin="a@gmail.com")
        self.assertLess(time.monotonic() - t0, 0.1)
        self.assertIn("a@gmail.com", str(ctx.exception))
        self.assertIn("cooldown", str(ctx.exception))

        # Pinned account invalid -> NoAccountAvailable immediately (no 120s wait).
        pool.mark_invalid("b@gmail.com", "401 expired")
        t0 = time.monotonic()
        with self.assertRaises(NoAccountAvailable) as ctx:
            pool.lease(pin="b@gmail.com")
        self.assertLess(time.monotonic() - t0, 0.1)
        self.assertIn("b@gmail.com", str(ctx.exception))
        self.assertIn("invalid", str(ctx.exception))

    def test_pin_busy_waits_for_release_and_times_out_when_unreleased(self):
        pool = AccountPool(
            [self.acct_a, self.acct_b],
            max_concurrency=1,
            acquire_timeout_sec=5.0,
        )
        worker_started = threading.Event()
        worker_acquired = threading.Event()
        leased_emails: list[str] = []
        errors: list[BaseException] = []

        def worker() -> None:
            try:
                worker_started.set()
                with pool.lease(pin="a@gmail.com") as lease:
                    leased_emails.append(lease.account.email)
                    worker_acquired.set()
            except BaseException as exc:  # pragma: no cover
                errors.append(exc)

        with pool.lease(pin="a@gmail.com") as held:
            self.assertEqual(held.account, self.acct_a)
            t = threading.Thread(target=worker, daemon=True)
            t.start()
            self.assertTrue(worker_started.wait(timeout=5.0))
            self.assertFalse(worker_acquired.wait(timeout=0.05))
        # Released `held`; worker should acquire A immediately.
        t.join(timeout=5.0)
        self.assertFalse(t.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(leased_emails, ["a@gmail.com"])

        # Timeout case with short acquire_timeout_sec and frozen fake clock (dual-deadline guard).
        clock = FakeClock(500.0)
        short_pool = AccountPool(
            [self.acct_a, self.acct_b],
            max_concurrency=1,
            acquire_timeout_sec=0.05,
            clock=clock,
        )
        with short_pool.lease(pin="a@gmail.com"):
            t0 = time.monotonic()
            with self.assertRaisesRegex(NoAccountAvailable, "a@gmail.com"):
                short_pool.lease(pin="a@gmail.com")
            elapsed = time.monotonic() - t0
            self.assertGreaterEqual(elapsed, 0.04)
            self.assertLess(elapsed, 1.0)

    def test_fail_rate_cooldown_and_fake_clock_recovery(self):
        clock = FakeClock(1000.0)
        pool = AccountPool(
            [self.acct_a, self.acct_b],
            max_concurrency=1,
            cooldown_sec=60.0,
            clock=clock,
        )
        with pool.lease() as lease:
            self.assertEqual(lease.account, self.acct_a)
            lease.fail("rate", "429")

        snap = {row["email"]: row for row in pool.snapshot()}
        self.assertEqual(snap["a@gmail.com"]["status"], "cooldown")
        self.assertEqual(snap["a@gmail.com"]["cooldown_remaining_sec"], 60.0)
        self.assertEqual(snap["a@gmail.com"]["last_error"], "429")
        self.assertIsNone(snap["a@gmail.com"]["last_ok_age_sec"])

        # While A is in cooldown, pool skips A and picks B.
        with pool.lease() as lease:
            self.assertEqual(lease.account, self.acct_b)

        clock.advance(30.0)
        snap = {row["email"]: row for row in pool.snapshot()}
        self.assertEqual(snap["a@gmail.com"]["status"], "cooldown")
        self.assertEqual(snap["a@gmail.com"]["cooldown_remaining_sec"], 30.0)
        with pool.lease() as lease:
            self.assertEqual(lease.account, self.acct_b)

        # Advance to full 60s -> A becomes ok and is leased (LRU: A seq=1 < B seq=3).
        clock.advance(30.0)
        snap = {row["email"]: row for row in pool.snapshot()}
        self.assertEqual(snap["a@gmail.com"]["status"], "ok")
        self.assertEqual(snap["a@gmail.com"]["cooldown_remaining_sec"], 0.0)
        with pool.lease() as lease:
            self.assertEqual(lease.account, self.acct_a)

        # Custom cooldown seconds override.
        pool.mark_cooldown("b@gmail.com", "custom-rate", seconds=15.0)
        snap = {row["email"]: row for row in pool.snapshot()}
        self.assertEqual(snap["b@gmail.com"]["cooldown_remaining_sec"], 15.0)
        clock.advance(15.0)
        snap = {row["email"]: row for row in pool.snapshot()}
        self.assertEqual(snap["b@gmail.com"]["status"], "ok")

    def test_waiter_wakes_when_cooldown_expires_before_acquire_timeout(self):
        clock = FakeClock(1000.0)
        acct_c = Account("c@gmail.com", 6)
        pool = AccountPool(
            [self.acct_a, self.acct_b, acct_c],
            max_concurrency=1,
            cooldown_sec=0.08,
            acquire_timeout_sec=3.0,
            clock=clock,
        )

        # Put B on short cooldown and C on long cooldown while A is held busy.
        pool.mark_cooldown("b@gmail.com", "429 short", seconds=0.08)
        pool.mark_cooldown("c@gmail.com", "429 long", seconds=10.0)

        waiter_started = threading.Event()
        leased_emails: list[str] = []
        elapsed_box: list[float] = []
        errors: list[BaseException] = []

        def waiter() -> None:
            try:
                waiter_started.set()
                t0 = time.monotonic()
                with pool.lease() as lease:
                    elapsed_box.append(time.monotonic() - t0)
                    leased_emails.append(lease.account.email)
            except BaseException as exc:  # pragma: no cover
                errors.append(exc)

        def advancer() -> None:
            waiter_started.wait(timeout=5.0)
            time.sleep(0.02)
            clock.advance(0.1)

        with pool.lease(pin="a@gmail.com"):
            t_wait = threading.Thread(target=waiter, daemon=True)
            t_adv = threading.Thread(target=advancer, daemon=True)
            t_wait.start()
            t_adv.start()
            t_wait.join(timeout=5.0)
            t_adv.join(timeout=5.0)
            self.assertFalse(t_wait.is_alive())
            self.assertFalse(t_adv.is_alive())

        self.assertEqual(errors, [])
        self.assertEqual(leased_emails, ["b@gmail.com"])
        self.assertEqual(len(elapsed_box), 1)
        self.assertLess(elapsed_box[0], 0.5)

        # Fail-fast rule unchanged: when zero accounts are ok, raise immediately.
        pool.mark_cooldown("a@gmail.com", "429", seconds=5.0)
        pool.mark_cooldown("b@gmail.com", "429", seconds=5.0)
        t0 = time.monotonic()
        with self.assertRaises(NoAccountAvailable):
            pool.lease()
        self.assertLess(time.monotonic() - t0, 0.1)

    def test_fail_auth_invalid_requires_mark_ok(self):
        clock = FakeClock(100.0)
        pool = AccountPool([self.acct_a, self.acct_b], clock=clock)

        with pool.lease() as lease:
            self.assertEqual(lease.account, self.acct_a)
            lease.fail("auth", "401")

        # Advancing clock never recovers an invalid account.
        clock.advance(10_000.0)
        snap = {row["email"]: row for row in pool.snapshot()}
        self.assertEqual(snap["a@gmail.com"]["status"], "invalid")
        self.assertEqual(snap["a@gmail.com"]["last_error"], "401")
        self.assertIsNone(snap["a@gmail.com"]["last_ok_age_sec"])

        with pool.lease() as lease:
            self.assertEqual(lease.account, self.acct_b)

        # mark_ok restores A to ok, clears last_error, and records last_ok.
        pool.mark_ok("A@gmail.com")
        snap = {row["email"]: row for row in pool.snapshot()}
        self.assertEqual(snap["a@gmail.com"]["status"], "ok")
        self.assertIsNone(snap["a@gmail.com"]["last_error"])
        self.assertEqual(snap["a@gmail.com"]["last_ok_age_sec"], 0.0)

        with pool.lease() as lease:
            self.assertEqual(lease.account, self.acct_a)

    def test_mark_cooldown_does_not_revive_invalid_account(self):
        clock = FakeClock(100.0)
        pool = AccountPool(
            [self.acct_a, self.acct_b],
            max_concurrency=2,
            cooldown_sec=60.0,
            clock=clock,
        )

        # Two concurrent leases on A: one fails with auth, the other with rate.
        with pool.lease(pin="a@gmail.com") as lease1:
            with pool.lease(pin="a@gmail.com") as lease2:
                lease1.fail("auth", "401 expired")
                lease2.fail("rate", "429")

        # Direct mark_cooldown on an invalid account must also keep it invalid.
        pool.mark_cooldown("a@gmail.com", "429 again", seconds=30.0)

        snap = {row["email"]: row for row in pool.snapshot()}
        self.assertEqual(snap["a@gmail.com"]["status"], "invalid")
        self.assertEqual(snap["a@gmail.com"]["cooldown_remaining_sec"], 0.0)
        self.assertIn("401 expired", snap["a@gmail.com"]["last_error"])

        # Advancing clock well past cooldown never revives an invalid account.
        clock.advance(120.0)
        snap = {row["email"]: row for row in pool.snapshot()}
        self.assertEqual(snap["a@gmail.com"]["status"], "invalid")
        self.assertEqual(snap["a@gmail.com"]["cooldown_remaining_sec"], 0.0)
        with self.assertRaises(NoAccountAvailable):
            pool.lease(pin="a@gmail.com")

        # Only mark_ok revives it.
        pool.mark_ok("a@gmail.com")
        snap = {row["email"]: row for row in pool.snapshot()}
        self.assertEqual(snap["a@gmail.com"]["status"], "ok")
        with pool.lease(pin="a@gmail.com") as lease:
            self.assertEqual(lease.account, self.acct_a)

    def test_fail_upstream_keeps_status_ok_without_updating_last_ok(self):
        clock = FakeClock(100.0)
        pool = AccountPool([self.acct_a], clock=clock)

        with pool.lease() as lease:
            lease.fail("upstream", "500")
            with self.assertRaises(ValueError):
                lease.fail("bogus", "nope")

        row = pool.snapshot()[0]
        self.assertEqual(row["status"], "ok")
        self.assertEqual(row["in_flight"], 0)
        self.assertIsNone(row["last_error"])
        self.assertIsNone(row["last_ok_age_sec"])

    def test_exception_inside_with_releases_slot_and_wakes_waiter(self):
        pool = AccountPool([self.acct_a], max_concurrency=1, acquire_timeout_sec=5.0)
        waiter_started = threading.Event()
        waiter_done = threading.Event()
        errors: list[BaseException] = []

        def waiter() -> None:
            try:
                waiter_started.set()
                with pool.lease() as lease:
                    self.assertEqual(lease.account, self.acct_a)
                    waiter_done.set()
            except BaseException as exc:  # pragma: no cover
                errors.append(exc)

        t = threading.Thread(target=waiter, daemon=True)
        with self.assertRaisesRegex(RuntimeError, "boom"):
            with pool.lease() as lease:
                t.start()
                self.assertTrue(waiter_started.wait(timeout=5.0))
                self.assertFalse(waiter_done.wait(timeout=0.05))
                raise RuntimeError("boom")

        t.join(timeout=5.0)
        self.assertFalse(t.is_alive())
        self.assertEqual(errors, [])
        self.assertTrue(waiter_done.is_set())
        self.assertEqual(pool.snapshot()[0]["in_flight"], 0)

        # Idempotent double __exit__ never decrements below zero.
        lease = pool.lease()
        lease.__enter__()
        lease.__exit__(None, None, None)
        lease.__exit__(None, None, None)
        self.assertEqual(pool.snapshot()[0]["in_flight"], 0)

    def test_exclude_and_all_exhausted_message(self):
        clock = FakeClock(300.0)
        pool = AccountPool(
            [self.acct_a, self.acct_b],
            max_concurrency=1,
            acquire_timeout_sec=120.0,
            clock=clock,
        )

        # Excluding A selects B.
        with pool.lease(exclude=frozenset({" A@gmail.com "})) as lease:
            self.assertEqual(lease.account, self.acct_b)

        # Excluding all accounts fails fast (no 120s wait) and lists states.
        t0 = time.monotonic()
        with self.assertRaises(NoAccountAvailable) as ctx:
            pool.lease(exclude=frozenset({"a@gmail.com", "b@gmail.com"}))
        self.assertLess(time.monotonic() - t0, 0.1)
        msg = str(ctx.exception)
        self.assertIn("a@gmail.com", msg)
        self.assertIn("b@gmail.com", msg)

        # Zero ok accounts (one cooldown, one invalid) fails fast and lists each state.
        pool.mark_cooldown("a@gmail.com", "429")
        pool.mark_invalid("b@gmail.com", "401")
        t0 = time.monotonic()
        with self.assertRaises(NoAccountAvailable) as ctx:
            pool.lease()
        self.assertLess(time.monotonic() - t0, 0.1)
        msg = str(ctx.exception)
        self.assertIn("a@gmail.com", msg)
        self.assertIn("cooldown", msg)
        self.assertIn("b@gmail.com", msg)
        self.assertIn("invalid", msg)

        # Unpinned timeout when all ok accounts are busy.
        short_pool = AccountPool(
            [self.acct_a],
            max_concurrency=1,
            acquire_timeout_sec=0.05,
            clock=clock,
        )
        with short_pool.lease():
            t0 = time.monotonic()
            with self.assertRaisesRegex(NoAccountAvailable, "a@gmail.com"):
                short_pool.lease()
            self.assertLess(time.monotonic() - t0, 1.0)

    def test_snapshot_keys_and_no_cookies(self):
        clock = FakeClock(500.0)
        pool = AccountPool([self.acct_a, self.acct_b], clock=clock)
        expected_keys = {
            "email",
            "u",
            "status",
            "in_flight",
            "cooldown_remaining_sec",
            "last_error",
            "last_ok_age_sec",
        }
        snap0 = pool.snapshot()
        self.assertEqual(len(snap0), 2)
        for row in snap0:
            self.assertEqual(set(row.keys()), expected_keys)
            self.assertIsNone(row["last_ok_age_sec"])
            for k in row:
                self.assertNotIn("cookie", k.lower())

        with pool.lease() as lease:
            self.assertEqual(lease.account, self.acct_a)
            snap_mid = pool.snapshot()
            self.assertEqual(snap_mid[0]["in_flight"], 1)

        snap_after = pool.snapshot()
        self.assertEqual(snap_after[0]["in_flight"], 0)
        self.assertEqual(snap_after[0]["last_ok_age_sec"], 0.0)
        self.assertIsNone(snap_after[1]["last_ok_age_sec"])

        clock.advance(12.345)
        snap_later = pool.snapshot()
        self.assertEqual(snap_later[0]["last_ok_age_sec"], 12.35)

    def test_mark_methods_reject_unknown_email(self):
        pool = AccountPool([self.acct_a])
        with self.assertRaises(ValueError):
            pool.mark_cooldown("missing@gmail.com", "429")
        with self.assertRaises(ValueError):
            pool.mark_invalid("missing@gmail.com", "401")
        with self.assertRaises(ValueError):
            pool.mark_ok("missing@gmail.com")


if __name__ == "__main__":
    unittest.main()


class ConfiguredForbiddenTests(unittest.TestCase):
    def test_extra_forbidden_from_argument_is_rejected_case_insensitive(self):
        with self.assertRaisesRegex(ValueError, "never-use@gmail.com"):
            parse_accounts(
                "ok@gmail.com:1, Never-Use@gmail.com:2",
                forbidden=[" NEVER-USE@gmail.com "],
            )

    def test_without_argument_only_builtin_list_applies(self):
        got = parse_accounts("never-use@gmail.com:2")
        self.assertEqual(got, [Account("never-use@gmail.com", 2)])

    def test_bad_forbidden_argument_is_value_error(self):
        with self.assertRaises(ValueError):
            parse_accounts("a@gmail.com:1", forbidden="not-a-list")
