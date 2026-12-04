"""TradeSmart's two rate-limit budgets.

Quotes (/GetQuotes) are metered at 100/sec at the broker with no per-minute
ceiling, so they have their own bucket, paced at 90/sec. Every other endpoint
shares one per-user budget of 10/sec and 120/min, paced at 8 and 110. A quote
burst must never eat into the budget that history, funds and other data calls
draw from.
"""

import threading
import time
import types
from collections import deque

import pytest

from broker.tradesmart.api import rate_limiter as rl


@pytest.fixture(autouse=True)
def _reset_gate(monkeypatch):
    """Each test starts with cold windows in both buckets."""
    monkeypatch.setattr(rl, "_reserved_call_times", deque())
    monkeypatch.setattr(rl, "_reserved_quote_times", deque())
    # Pin the non-gthread behaviour (no booking ceiling): under gthread a far slot
    # is refused instead, which test_gthread_brokers_b_rate_limits.py covers.
    monkeypatch.setattr(rl, "max_queue_wait", lambda kind="data": None)


def _reserve_general() -> float:
    # Read the deque at call time: the fixture replaces it for every test.
    return rl._reserve_slot(
        rl._lock,
        rl._reserved_call_times,
        rl.TRADESMART_MAX_PER_SECOND,
        rl.TRADESMART_MAX_PER_MINUTE,
    )


def _reserve_quote() -> float:
    return rl._reserve_slot(
        rl._quote_lock,
        rl._reserved_quote_times,
        rl.TRADESMART_QUOTE_MAX_PER_SECOND,
        rl.TRADESMART_QUOTE_MAX_PER_MINUTE,
    )


@pytest.fixture
def no_sleep(monkeypatch):
    """Record the sleeps apply_rate_limit asks for instead of really sleeping."""
    sleeps: list[float] = []
    # Replace the limiter's own reference only: patching time.sleep itself would
    # also stop every background thread in the test process from sleeping.
    monkeypatch.setattr(rl, "time", types.SimpleNamespace(time=time.time, sleep=sleeps.append))
    return sleeps


class TestCeilings:
    def test_general_per_second_pace_stays_under_the_broker_cap(self):
        """Broker rejects the 11th call in a second; we stop short of that."""
        assert rl.TRADESMART_MAX_PER_SECOND < 10

    def test_general_per_minute_pace_stays_under_the_broker_cap(self):
        """Broker rejects the 121st call in a minute; we stop short of that."""
        assert rl.TRADESMART_MAX_PER_MINUTE < 120

    def test_quote_per_second_pace_stays_under_the_broker_cap(self):
        assert rl.TRADESMART_QUOTE_MAX_PER_SECOND < 100

    def test_quote_bucket_has_no_per_minute_ceiling(self):
        assert rl.TRADESMART_QUOTE_MAX_PER_MINUTE is None


class TestBucketSplit:
    def test_spent_general_minute_budget_does_not_delay_a_quote(self, no_sleep):
        """Quotes draw from their own bucket, so history cannot starve them."""
        for _ in range(rl.TRADESMART_MAX_PER_MINUTE):
            _reserve_general()
        # The general budget is spent for the minute, which a general call feels.
        assert _reserve_general() > 30.0

        rl.apply_rate_limit("/GetQuotes")
        assert no_sleep == []

    def test_a_quote_call_books_only_the_quote_bucket(self, no_sleep):
        rl.apply_rate_limit("/GetQuotes")
        assert len(rl._reserved_quote_times) == 1
        assert len(rl._reserved_call_times) == 0

    def test_history_and_other_endpoints_share_one_budget(self, no_sleep):
        """The broker counts these per user, not per path."""
        for i in range(rl.TRADESMART_MAX_PER_SECOND):
            rl.apply_rate_limit("/TPSeries" if i % 2 else "/Limits")
        assert no_sleep == []
        assert _reserve_general() > 0.9

    def test_a_call_with_no_endpoint_bills_the_general_budget(self, no_sleep):
        rl.apply_rate_limit()
        assert len(rl._reserved_call_times) == 1
        assert len(rl._reserved_quote_times) == 0


class TestPacing:
    def test_a_burst_up_to_the_general_cap_goes_out_immediately(self):
        """Burst-friendly: the gate does not space calls that fit the window."""
        started = time.monotonic()
        for _ in range(rl.TRADESMART_MAX_PER_SECOND):
            rl.apply_rate_limit("/TPSeries")
        assert time.monotonic() - started < 0.1

    def test_a_quote_burst_up_to_the_quote_cap_goes_out_immediately(self):
        started = time.monotonic()
        for _ in range(rl.TRADESMART_QUOTE_MAX_PER_SECOND):
            rl.apply_rate_limit("/GetQuotes")
        assert time.monotonic() - started < 0.5

    def test_the_general_call_after_the_cap_waits_a_full_second(self):
        for _ in range(rl.TRADESMART_MAX_PER_SECOND):
            _reserve_general()
        wait = _reserve_general()
        assert 0.9 <= wait <= 1.05, f"expected ~1s wait, got {wait:.3f}s"

    def test_the_quote_call_after_the_quote_cap_waits_a_full_second(self):
        for _ in range(rl.TRADESMART_QUOTE_MAX_PER_SECOND):
            _reserve_quote()
        wait = _reserve_quote()
        assert 0.9 <= wait <= 1.05, f"expected ~1s wait, got {wait:.3f}s"

    def test_a_large_general_batch_is_paced_not_rejected(self):
        """82 general calls spread over ~10s instead of failing."""
        waits = [_reserve_general() for _ in range(82)]
        expected = (82 - 1) // rl.TRADESMART_MAX_PER_SECOND
        assert expected - 0.5 <= max(waits) <= expected + 0.5

    def test_an_option_chain_of_quotes_fits_the_quote_window_without_waiting(self):
        """A 41-strike chain is 82 quotes; the quote bucket takes it at once."""
        waits = [_reserve_quote() for _ in range(82)]
        assert max(waits) == pytest.approx(0.0, abs=0.05)


class TestWindowBookkeeping:
    def test_general_entries_older_than_a_minute_stop_constraining(self):
        """A stale window must not throttle a fresh burst."""
        rl._reserved_call_times.extend([time.time() - 120.0] * rl.TRADESMART_MAX_PER_MINUTE)
        assert _reserve_general() == pytest.approx(0.0, abs=0.05)

    def test_quote_bucket_ignores_a_minute_of_history(self):
        """No per-minute window: quotes from 2 to 59s ago never delay a new one."""
        now = time.time()
        stale = [now - 59.0 + (57.0 * i / 999) for i in range(1000)]
        rl._reserved_quote_times.extend(stale)
        assert _reserve_quote() == pytest.approx(0.0, abs=0.05)

    def test_quote_entries_older_than_a_second_are_purged(self):
        rl._reserved_quote_times.extend([time.time() - 5.0] * 10)
        _reserve_quote()
        assert len(rl._reserved_quote_times) == 1

    def test_general_reservations_stay_ordered(self):
        for _ in range(50):
            _reserve_general()
        stamps = list(rl._reserved_call_times)
        assert stamps == sorted(stamps)


class TestConcurrency:
    def test_threads_space_out_rather_than_firing_together(self):
        """The slot is reserved under the lock, so waiters do not collide.

        If the timestamp were only written after sleeping, every thread would
        measure against the same stale window and fire at once.
        """
        stamps: list[float] = []
        stamps_lock = threading.Lock()

        def call():
            rl.apply_rate_limit("/TPSeries")
            with stamps_lock:
                stamps.append(time.monotonic())

        n = rl.TRADESMART_MAX_PER_SECOND * 2
        threads = [threading.Thread(target=call) for _ in range(n)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10)

        assert len(stamps) == n
        stamps.sort()
        # The second half must land a second after the first, not alongside it.
        assert stamps[-1] - stamps[0] >= 0.9

    def test_sleep_happens_outside_the_lock(self):
        """A waiter must not block others from computing their slot.

        Holding the lock across sleep would serialise the threads into
        sequential sleeps; with the sleep outside, total wall time stays close
        to the span of the reserved slots rather than their sum.
        """
        started = time.monotonic()
        threads = [
            threading.Thread(target=rl.apply_rate_limit, args=("/TPSeries",))
            for _ in range(rl.TRADESMART_MAX_PER_SECOND * 2)
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10)
        assert time.monotonic() - started < 2.0


class TestRateLimitDetection:
    def test_detects_the_per_minute_message(self):
        assert rl.is_rate_limit_error(
            {
                "stat": "Not_Ok",
                "emsg": "Invalid Input :  Order Recieved 121 in a current minute "
                "exceeds Limit 120 for user",
            }
        )

    def test_detects_the_per_second_message(self):
        assert rl.is_rate_limit_error(
            {
                "stat": "Not_Ok",
                "emsg": "Invalid Input :  Order Recieved 11 in a current second "
                "exceeds Limit 10 for user",
            }
        )

    def test_matches_a_changed_ceiling(self):
        """The number is not hardcoded, so a new limit is still recognised."""
        assert rl.is_rate_limit_error(
            {"stat": "Not_Ok", "emsg": "Order Recieved 101 exceeds Limit 100 for user"}
        )

    @pytest.mark.parametrize(
        "response",
        [
            {"stat": "Ok", "lp": "100"},
            {"stat": "Not_Ok", "emsg": "Session expired"},
            {"stat": "Not_Ok"},
            {"stat": "Not_Ok", "emsg": None},
            None,
            [],
            "not a dict",
        ],
    )
    def test_ignores_everything_else(self, response):
        assert rl.is_rate_limit_error(response) is False


class TestRetryDelay:
    def test_backs_off_exponentially(self):
        assert [rl.retry_delay(i) for i in range(3)] == [2.0, 4.0, 8.0]
