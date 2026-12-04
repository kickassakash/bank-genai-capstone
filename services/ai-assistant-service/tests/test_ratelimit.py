from app.ratelimit import SlidingWindowRateLimiter


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def test_sliding_window_blocks_then_recovers():
    clock = Clock()
    limiter = SlidingWindowRateLimiter(60, clock=clock)
    assert all(limiter.check("u1", 3)[0] for _ in range(3))
    allowed, retry_after = limiter.check("u1", 3)
    assert not allowed and retry_after == 60
    clock.now += 30
    allowed, retry_after = limiter.check("u1", 3)
    assert not allowed and retry_after == 30
    clock.now += 30.1
    assert limiter.check("u1", 3)[0]


def test_limits_are_per_user():
    limiter = SlidingWindowRateLimiter(60, clock=Clock())
    assert limiter.check("u1", 1)[0]
    assert not limiter.check("u1", 1)[0]
    assert limiter.check("u2", 1)[0]


def test_rejected_requests_do_not_extend_the_window():
    clock = Clock()
    limiter = SlidingWindowRateLimiter(60, clock=clock)
    limiter.check("u", 1)
    for _ in range(5):
        clock.now += 10
        assert not limiter.check("u", 1)[0]
    clock.now += 10.1
    assert limiter.check("u", 1)[0]
