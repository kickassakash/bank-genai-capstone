from app.lockout import LoginLockout
from app.passwords import PasswordHasher


def test_lockout_triggers_on_fifth_failure_within_window():
    now = [0.0]
    lk = LoginLockout(max_attempts=5, window_seconds=300, clock=lambda: now[0])
    for i in range(4):
        assert lk.register_failure("u") is False
        now[0] += 10
    assert lk.retry_after("u") == 0
    assert lk.register_failure("u") is True
    assert lk.retry_after("u") == 300
    now[0] += 299.5
    assert lk.retry_after("u") == 1
    now[0] += 1
    assert lk.retry_after("u") == 0


def test_old_failures_fall_out_of_the_window():
    now = [0.0]
    lk = LoginLockout(max_attempts=5, window_seconds=300, clock=lambda: now[0])
    for _ in range(4):
        lk.register_failure("u")
    now[0] += 400
    assert lk.register_failure("u") is False
    assert lk.retry_after("u") == 0


def test_reset_clears_state():
    lk = LoginLockout(max_attempts=2)
    lk.register_failure("u")
    lk.reset("u")
    assert lk.register_failure("u") is False


def test_password_hasher_roundtrip_and_limits():
    h = PasswordHasher(rounds=4)
    stored = h.hash("correct horse")
    assert h.verify("correct horse", stored) is True
    assert h.verify("wrong horse", stored) is False
    assert h.verify("anything", None) is False
    assert h.verify("anything", "not-a-bcrypt-hash") is False
    # 72-byte prefix collision must not authenticate an over-long password
    long_pw = "a" * 72
    stored_long = h.hash(long_pw)
    assert h.verify(long_pw + "extra", stored_long) is False
