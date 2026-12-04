import datetime

import bcrypt
import jwt
import pytest

from conftest import ADMIN_PASSWORD, bearer
from app.models import User
from app.settings import Settings


def all_logs(capsys, caplog) -> str:
    """create_app() swaps the root handler for a JSON stdout handler, so records may land in either."""
    return capsys.readouterr().out + caplog.text


# ------------------------------------------------------------------ health / plumbing
def test_health_reports_db_only(client):
    resp = client.get("/health")
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "ok" and body["service"] == "auth-service"
    assert body["checks"] == {"db": "ok"}


def test_correlation_id_is_echoed(client):
    resp = client.get("/health", headers={"X-Correlation-ID": "abc-123"})
    assert resp.headers["X-Correlation-ID"] == "abc-123"


# ------------------------------------------------------------------ register
def test_register_returns_contract_shape(register):
    resp = register(username="  Asha.K ", email="Asha@Example.com")
    assert resp.status_code == 201
    body = resp.json()
    assert set(body) == {"user_id", "username", "role", "created_at"}
    assert body["username"] == "asha.k"
    assert body["role"] == "CUSTOMER"
    created = datetime.datetime.fromisoformat(body["created_at"].replace("Z", "+00:00"))
    assert created.tzinfo is not None


def test_register_stores_bcrypt_hash_and_lowercase_email(register, client):
    register(email="Asha@Example.com")
    with client.app.state.session_factory() as db:
        user = db.query(User).filter_by(username="asha.k").one()
    assert user.password_hash.startswith("$2")
    assert bcrypt.checkpw(b"s3cure-pass", user.password_hash.encode())
    assert user.email == "asha@example.com"
    assert user.is_active is True


def test_register_duplicate_username_is_case_insensitive(register):
    assert register(username="asha.k").status_code == 201
    resp = register(username="ASHA.K")
    assert resp.status_code == 409
    assert resp.json()["error"]["code"] == "USERNAME_TAKEN"


def test_register_cannot_take_admin_username(register):
    resp = register(username="admin")
    assert resp.status_code == 409


@pytest.mark.parametrize("body", [
    {"username": "ab", "password": "longenough"},                       # too short
    {"username": "a" * 33, "password": "longenough"},                   # too long
    {"username": "bad-name!", "password": "longenough"},                # bad chars
    {"username": "valid_name", "password": "short"},                    # password < 8
    {"username": "valid_name", "password": "        "},                 # blank password
    {"username": "valid_name", "password": "x" * 73},                   # > bcrypt 72 bytes
    {"username": "valid_name", "password": "longenough", "email": "not-an-email"},
    {"username": "valid_name", "password": "longenough", "role": "ADMIN"},  # no self-promotion
    {"password": "longenough"},
])
def test_register_validation_errors(client, body):
    resp = client.post("/auth/register", json=body)
    assert resp.status_code == 422
    err = resp.json()["error"]
    assert err["code"] == "VALIDATION_ERROR"
    assert "longenough" not in resp.text  # submitted values are never echoed


def test_register_publishes_user_registered_event(register, publisher, client):
    resp = client.post("/auth/register", json={"username": "ravi", "password": "s3cure-pass"},
                       headers={"X-Correlation-ID": "corr-reg-1"})
    assert resp.status_code == 201
    event = publisher.events[-1]
    assert event["event_type"] == "user.registered"
    assert event["source"] == "auth-service"
    assert event["correlation_id"] == "corr-reg-1"
    assert event["data"] == {"user_id": resp.json()["user_id"], "username": "ravi", "role": "CUSTOMER"}


# ------------------------------------------------------------------ login
def test_login_returns_token_with_contract_claims(register, login):
    user_id = register().json()["user_id"]
    resp = login()
    assert resp.status_code == 200
    body = resp.json()
    assert body["token_type"] == "bearer"
    assert body["expires_in"] == 3600
    assert body["user_id"] == user_id and body["username"] == "asha.k" and body["role"] == "CUSTOMER"
    claims = jwt.decode(body["access_token"], Settings.from_env().jwt_secret, algorithms=["HS256"],
                        issuer="kestrel-auth")
    assert claims["sub"] == user_id
    assert claims["username"] == "asha.k"
    assert claims["role"] == "CUSTOMER"
    assert claims["exp"] - claims["iat"] == 3600
    assert claims["jti"]


def test_login_tokens_have_unique_jti(register, login):
    register()
    t1, t2 = login().json()["access_token"], login().json()["access_token"]
    assert jwt.decode(t1, options={"verify_signature": False})["jti"] != \
        jwt.decode(t2, options={"verify_signature": False})["jti"]


def test_login_is_case_insensitive_on_username(register, login):
    register()
    assert login(username="ASHA.K").status_code == 200


def test_login_updates_last_login_and_publishes_event(register, login, client, publisher):
    register()
    resp = login()
    with client.app.state.session_factory() as db:
        user = db.get(User, resp.json()["user_id"])
    assert user.last_login_at is not None
    event = publisher.events[-1]
    assert event["event_type"] == "user.login"
    assert event["data"]["user_id"] == resp.json()["user_id"]
    assert "password" not in str(event)


def test_login_wrong_password_and_unknown_user_are_indistinguishable(register, login):
    register()
    wrong = login(password="wrong-password")
    unknown = login(username="nobody", password="wrong-password")
    assert wrong.status_code == unknown.status_code == 401
    assert wrong.json()["error"]["code"] == unknown.json()["error"]["code"] == "INVALID_CREDENTIALS"
    assert wrong.json()["error"]["message"] == unknown.json()["error"]["message"]


def test_login_runs_bcrypt_even_for_unknown_user(client, monkeypatch):
    calls = []
    real = bcrypt.checkpw
    monkeypatch.setattr("app.passwords.bcrypt.checkpw", lambda p, h: calls.append(1) or real(p, h))
    resp = client.post("/auth/login", json={"username": "ghost", "password": "whatever1"})
    assert resp.status_code == 401
    assert calls == [1]


def test_inactive_user_cannot_login(register, login, client):
    user_id = register().json()["user_id"]
    with client.app.state.session_factory() as db:
        db.get(User, user_id).is_active = False
        db.commit()
    resp = login()
    assert resp.status_code == 401
    assert resp.json()["error"]["code"] == "INVALID_CREDENTIALS"


# ------------------------------------------------------------------ lockout
def test_lockout_after_five_failures(register, login, client):
    register()
    for _ in range(5):
        assert login(password="wrong-password").status_code == 401
    resp = login()  # even the correct password is refused while locked
    assert resp.status_code == 429
    assert resp.json()["error"]["code"] == "TOO_MANY_ATTEMPTS"
    assert 1 <= int(resp.headers["Retry-After"]) <= 300


def test_lockout_is_per_username_and_expires(register, login, client):
    register()
    register(username="other")
    now = [1000.0]
    client.app.state.auth_service.lockout._clock = lambda: now[0]
    for _ in range(5):
        login(password="wrong-password")
    assert login().status_code == 429
    assert login(username="other").status_code == 200
    now[0] += 301
    assert login().status_code == 200


def test_lockout_applies_to_unknown_usernames(login):
    for _ in range(5):
        assert login(username="ghost", password="wrong-pass").status_code == 401
    assert login(username="ghost", password="wrong-pass").status_code == 429


def test_successful_login_resets_failure_count(register, login):
    register()
    for _ in range(4):
        login(password="wrong-password")
    assert login().status_code == 200
    for _ in range(4):
        assert login(password="wrong-password").status_code == 401
    assert login().status_code == 200


# ------------------------------------------------------------------ validate / me
def test_validate_valid_token(customer_token, client):
    resp = client.get("/auth/validate", headers=bearer(customer_token))
    assert resp.status_code == 200
    body = resp.json()
    assert body["valid"] is True and body["username"] == "asha.k" and body["role"] == "CUSTOMER"


def test_validate_without_token(client):
    resp = client.get("/auth/validate")
    assert resp.status_code == 401
    assert resp.json()["error"]["code"] == "UNAUTHORIZED"


def test_validate_garbage_and_wrong_signature(client, customer_token):
    assert client.get("/auth/validate", headers=bearer("not.a.jwt")).json()["error"]["code"] == "INVALID_TOKEN"
    claims = jwt.decode(customer_token, options={"verify_signature": False})
    forged = jwt.encode(claims, "another-secret-that-is-at-least-32-characters", algorithm="HS256")
    resp = client.get("/auth/validate", headers=bearer(forged))
    assert resp.status_code == 401 and resp.json()["error"]["code"] == "INVALID_TOKEN"


def test_validate_rejects_none_algorithm(client, customer_token):
    claims = jwt.decode(customer_token, options={"verify_signature": False})
    unsigned = jwt.encode(claims, key=None, algorithm="none")
    assert client.get("/auth/validate", headers=bearer(unsigned)).status_code == 401


def test_validate_expired_token(client, register):
    register()
    svc = client.app.state.auth_service
    with client.app.state.session_factory() as db:
        user = db.query(User).filter_by(username="asha.k").one()
        past = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(hours=2)
        token = svc.issuer.issue(user, now=past)
    resp = client.get("/auth/validate", headers=bearer(token))
    assert resp.status_code == 401
    assert resp.json()["error"]["code"] == "TOKEN_EXPIRED"


def test_validate_disabled_user(customer_token, client):
    with client.app.state.session_factory() as db:
        db.query(User).filter_by(username="asha.k").one().is_active = False
        db.commit()
    resp = client.get("/auth/validate", headers=bearer(customer_token))
    assert resp.status_code == 401
    assert resp.json()["error"]["code"] == "USER_DISABLED"


def test_validate_deleted_user(customer_token, client):
    with client.app.state.session_factory() as db:
        db.delete(db.query(User).filter_by(username="asha.k").one())
        db.commit()
    resp = client.get("/auth/validate", headers=bearer(customer_token))
    assert resp.status_code == 401
    assert resp.json()["error"]["code"] == "INVALID_TOKEN"


def test_validate_rejects_token_after_role_change(customer_token, client):
    with client.app.state.session_factory() as db:
        db.query(User).filter_by(username="asha.k").one().role = "ADMIN"
        db.commit()
    assert client.get("/auth/validate", headers=bearer(customer_token)).status_code == 401


def test_me_returns_user_record_without_secrets(client, register, login):
    register(email="asha@example.com")
    token = login().json()["access_token"]
    resp = client.get("/auth/me", headers=bearer(token))
    assert resp.status_code == 200
    body = resp.json()
    assert set(body) == {"user_id", "username", "email", "role", "is_active", "created_at", "last_login_at"}
    assert body["email"] == "asha@example.com" and body["is_active"] is True
    assert body["last_login_at"] is not None
    assert "password" not in resp.text


def test_me_requires_token(client):
    assert client.get("/auth/me").status_code == 401


# ------------------------------------------------------------------ admin seed
def test_admin_is_seeded_and_can_login(client):
    resp = client.post("/auth/login", json={"username": "admin", "password": ADMIN_PASSWORD})
    assert resp.status_code == 200
    assert resp.json()["role"] == "ADMIN"
    claims = jwt.decode(resp.json()["access_token"], options={"verify_signature": False})
    assert claims["role"] == "ADMIN"


def test_admin_seed_is_idempotent_and_never_logs_password(make_client, capsys, caplog):
    first = make_client()
    make_client()  # second startup against the same database
    with first.app.state.session_factory() as db:
        admins = db.query(User).filter_by(role="ADMIN").all()
    assert len(admins) == 1 and admins[0].username == "admin"
    out = all_logs(capsys, caplog)
    assert out.count("admin user seeded") == 1
    assert "admin user already present" in out
    assert ADMIN_PASSWORD not in out


def test_admin_seed_skipped_without_password(make_client):
    c = make_client(admin_password=None)
    with c.app.state.session_factory() as db:
        assert db.query(User).count() == 0


# ------------------------------------------------------------------ broker outage
def test_broker_outage_never_fails_register_or_login(client, publisher, capsys, caplog):
    publisher.fail = True
    assert client.post("/auth/register", json={"username": "neha", "password": "s3cure-pass"}).status_code == 201
    assert client.post("/auth/login", json={"username": "neha", "password": "s3cure-pass"}).status_code == 200
    out = all_logs(capsys, caplog)
    assert "event publish failed" in out
    # Circuit breaker: after the first failure, the login event is dropped without another broker call.
    assert publisher.calls == 1
    assert "circuit open" in out


def test_no_broker_configured_still_works(make_client, engine):
    from fastapi.testclient import TestClient
    from app.main import build_app
    with TestClient(build_app(settings=Settings.from_env(), engine=engine, publisher=None)) as c:
        assert c.app.state.events.enabled is False
        assert c.post("/auth/register", json={"username": "zara", "password": "s3cure-pass"}).status_code == 201


# ------------------------------------------------------------------ settings
def test_short_jwt_secret_is_rejected(monkeypatch):
    monkeypatch.setenv("JWT_SECRET", "too-short")
    with pytest.raises(RuntimeError, match="JWT_SECRET"):
        Settings.from_env()
