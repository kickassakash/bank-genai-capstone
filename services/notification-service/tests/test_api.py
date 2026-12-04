from app.main import consumer_health_check
from conftest import event, make_token

import pytest


def _auth(token):
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
def seeded(client):
    proc = client.app.state.processor
    proc.process(event("user.login", {"user_id": "u1", "username": "alice", "role": "CUSTOMER"}))
    proc.process(event("user.login", {"user_id": "u2", "username": "bob", "role": "CUSTOMER"}))
    proc.process(event("transaction.deposit.completed", {"account_number": "KB10000001", "user_id": "u1",
                                                         "amount": "10.00", "balance_after": "10.00"}))
    proc.process(event("document.uploaded", {"name": "faq.md", "uploaded_by": "admin"}))
    return client


def test_me_requires_token(client):
    r = client.get("/notifications/me")
    assert r.status_code == 401
    assert r.json()["error"]["code"] == "UNAUTHORIZED"


def test_me_returns_only_own_notifications_newest_first(seeded):
    r = seeded.get("/notifications/me", headers=_auth(make_token("u1")))
    assert r.status_code == 200
    body = r.json()
    assert body["count"] == 2
    assert {i["user_id"] for i in body["items"]} == {"u1"}
    stamps = [i["created_at"] for i in body["items"]]
    assert stamps == sorted(stamps, reverse=True)
    assert {i["event_type"] for i in body["items"]} == {"user.login", "transaction.deposit.completed"}
    item = body["items"][0]
    assert set(item) == {"notification_id", "event_id", "event_type", "audience", "user_id", "channel", "title",
                         "message", "correlation_id", "created_at"}
    assert item["created_at"].endswith("Z")


def test_me_limit_validation(seeded):
    h = _auth(make_token("u1"))
    assert seeded.get("/notifications/me?limit=1", headers=h).json()["count"] == 1
    r = seeded.get("/notifications/me?limit=0", headers=h)
    assert r.status_code == 422 and r.json()["error"]["code"] == "VALIDATION_ERROR"


def test_admin_me_includes_admin_audience(seeded):
    body = seeded.get("/notifications/me", headers=_auth(make_token("admin-id", "ADMIN"))).json()
    assert body["count"] == 1 and body["items"][0]["audience"] == "ADMIN"


def test_admin_search_requires_admin(seeded):
    r = seeded.get("/notifications", headers=_auth(make_token("u1")))
    assert r.status_code == 403 and r.json()["error"]["code"] == "FORBIDDEN"


def test_admin_search_filters(seeded):
    h = _auth(make_token("admin-id", "ADMIN"))
    assert seeded.get("/notifications", headers=h).json()["count"] == 4
    assert seeded.get("/notifications?user_id=u1", headers=h).json()["count"] == 2
    body = seeded.get("/notifications?event_type=user.login&limit=1", headers=h).json()
    assert body["count"] == 1 and body["items"][0]["event_type"] == "user.login"
    assert seeded.get("/notifications?audience=ADMIN", headers=h).json()["count"] == 1


def test_health_ok_with_db(client):
    r = client.get("/health")
    assert r.status_code == 200
    assert r.json()["checks"] == {"db": "ok", "consumer": "ok"}


class _FakeConsumer:
    connected = False


def test_consumer_health_grace_period():
    consumer, now = _FakeConsumer(), [100.0]
    check = consumer_health_check(consumer, started_at=100.0, grace_s=60, clock=lambda: now[0])
    assert check() == "starting"
    now[0] = 161.0
    with pytest.raises(RuntimeError):
        check()
    consumer.connected = True
    assert check() == "connected"


def test_consumer_started_in_lifespan(engine, settings):
    from dataclasses import replace

    from fastapi.testclient import TestClient

    from app.main import create_application

    created = {}

    class FakeEventConsumer:
        def __init__(self, url, queue, bindings, handler):
            created.update(url=url, queue=queue, bindings=bindings, handler=handler)
            self.connected = False
            self.stopped = False

        def start(self):
            created["started"] = True

        def stop(self):
            created["stopped"] = True

        def join(self, timeout=None):
            pass

    s = replace(settings, consumer_enabled=True, rabbitmq_url="amqp://guest:guest@localhost:5672/%2F")
    app = create_application(settings=s, engine=engine, consumer_factory=FakeEventConsumer)
    with TestClient(app) as c:
        assert c.get("/health").status_code == 200  # within the startup grace period
    assert created["queue"] == "notification-service.events"
    assert created["bindings"] == ["transaction.#", "user.login", "document.#", "ai.escalation.#"]
    assert created["started"] and created["stopped"]
