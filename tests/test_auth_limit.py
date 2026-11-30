from app.api.auth_limit import OVERFLOW, FailureLimiter


class Clock:
    now = 1000.0

    def __call__(self):
        return self.now


def test_blocks_after_limit_and_recovers_after_window():
    clock = Clock()
    limiter = FailureLimiter(limit=3, window=60, clock=clock)
    for _ in range(3):
        assert limiter.retry_after("a") == 0
        limiter.record("a")
        clock.now += 1
    assert limiter.retry_after("a") == 57
    assert limiter.retry_after("b") == 0
    clock.now += 58
    assert limiter.retry_after("a") == 0
    assert limiter.failures.get("a") is None or len(limiter.failures["a"]) < 3


def test_full_table_shares_an_overflow_bucket():
    clock = Clock()
    limiter = FailureLimiter(limit=2, window=60, max_clients=2, clock=clock)
    limiter.record("a")
    limiter.record("b")
    limiter.record("c")
    limiter.record("d")
    assert set(limiter.failures) == {"a", "b", OVERFLOW}
    # Clients that did not fit are limited together; known clients keep their own count.
    assert limiter.retry_after("e") > 0
    assert limiter.retry_after("a") == 0
