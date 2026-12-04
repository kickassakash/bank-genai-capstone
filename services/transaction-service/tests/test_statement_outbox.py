import datetime

import pytest

from app.models import OutboxEvent
from app.outbox import OutboxRelay, PublishFailed

from .conftest import auth


def _deposit(client, user, account, amount):
    resp = client.post("/transactions/deposit", headers=auth(user), json={"account_number": account, "amount": amount})
    assert resp.status_code == 201, resp.text
    return resp.json()


def test_statement_newest_first_with_running_balance(client, accounts):
    a = accounts.open("alice", "0.00")
    b = accounts.open("bob", "0.00")
    _deposit(client, "alice", a, "1000.00")
    client.post("/transactions/withdraw", headers=auth("alice"), json={"account_number": a, "amount": "200.00"})
    client.post("/transactions/transfer", headers=auth("alice"),
                json={"request_id": "st-tr-000001", "from_account": a, "to_account": b, "amount": "300.00",
                      "description": "Rent"})
    resp = client.get(f"/accounts/{a}/statement", headers=auth("alice"))
    assert resp.status_code == 200
    body = resp.json()
    assert body["account_number"] == a and body["count"] == 3
    types = [e["type"] for e in body["entries"]]
    assert types == ["TRANSFER_OUT", "WITHDRAWAL", "DEPOSIT"]
    assert [e["amount"] for e in body["entries"]] == ["-300.00", "-200.00", "1000.00"]
    assert [e["balance_after"] for e in body["entries"]] == ["500.00", "800.00", "1000.00"]
    assert body["entries"][0]["counterparty_account"] == b
    assert body["entries"][0]["description"] == "Rent"

    # recipient sees TRANSFER_IN with their own running balance
    theirs = client.get(f"/accounts/{b}/statement", headers=auth("bob")).json()
    assert theirs["entries"][0]["type"] == "TRANSFER_IN"
    assert theirs["entries"][0]["amount"] == "300.00" and theirs["entries"][0]["balance_after"] == "300.00"


def test_statement_access_and_filters(client, accounts):
    a = accounts.open("alice", "0.00")
    for _ in range(3):
        _deposit(client, "alice", a, "10.00")
    assert client.get(f"/accounts/{a}/statement", headers=auth("mallory")).status_code == 403
    assert client.get(f"/accounts/{a}/statement", headers=auth("admin", "ADMIN")).status_code == 200
    assert client.get("/accounts/KB99999999/statement", headers=auth("alice")).status_code == 404

    limited = client.get(f"/accounts/{a}/statement", params={"limit": 2}, headers=auth("alice")).json()
    assert limited["count"] == 2 and limited["entries"][0]["balance_after"] == "30.00"
    assert client.get(f"/accounts/{a}/statement", params={"limit": 501}, headers=auth("alice")).status_code == 422

    today = datetime.datetime.now(datetime.timezone.utc).date()
    same_day = client.get(f"/accounts/{a}/statement", params={"from": today.isoformat(), "to": today.isoformat()},
                          headers=auth("alice")).json()
    assert same_day["count"] == 3 and same_day["from"] == today.isoformat()
    past = (today - datetime.timedelta(days=10)).isoformat()
    older = client.get(f"/accounts/{a}/statement", params={"from": past, "to": past}, headers=auth("alice")).json()
    assert older["count"] == 0

    bad = client.get(f"/accounts/{a}/statement", params={"from": today.isoformat(), "to": past},
                     headers=auth("alice"))
    assert bad.status_code == 400 and bad.json()["error"]["code"] == "INVALID_DATE_RANGE"
    assert client.get(f"/accounts/{a}/statement", params={"from": "2026-13-01"},
                      headers=auth("alice")).status_code == 422


def test_outbox_rows_created_with_contract_payloads(client, accounts, app):
    a = accounts.open("alice", "500.00")
    b = accounts.open("bob", "0.00")
    dep = _deposit(client, "alice", a, "100.00")
    tr = client.post("/transactions/transfer", headers=auth("alice"),
                     json={"request_id": "ob-tr-000001", "from_account": a, "to_account": b, "amount": "50.00"}).json()
    with app.state.session_factory() as s:
        rows = s.query(OutboxEvent).order_by(OutboxEvent.id).all()
    assert [r.event_type for r in rows] == ["transaction.deposit.completed", "transaction.transfer.completed"]
    assert all(r.published_at is None for r in rows)

    deposit_evt = rows[0].payload
    assert deposit_evt["source"] == "transaction-service" and deposit_evt["event_id"] == rows[0].event_id
    assert deposit_evt["data"] == {"transaction_id": dep["transaction_id"], "request_id": dep["request_id"],
                                   "account_number": a, "user_id": "alice", "amount": "100.00",
                                   "currency": "INR", "balance_after": "600.00"}
    transfer_data = rows[1].payload["data"]
    assert transfer_data == {"transaction_id": tr["transaction_id"], "request_id": "ob-tr-000001",
                             "from_account": a, "to_account": b, "from_user_id": "alice", "to_user_id": "bob",
                             "amount": "50.00", "currency": "INR", "from_balance_after": "550.00",
                             "to_balance_after": "50.00"}


def test_outbox_relay_publishes_and_marks_rows(client, accounts, app, publisher):
    a = accounts.open("alice", "0.00")
    _deposit(client, "alice", a, "10.00")
    _deposit(client, "alice", a, "20.00")
    relay = OutboxRelay(app.state.session_factory, publisher, interval=0.01)
    assert relay.run_once() == 2
    assert [k for k, _ in publisher.published] == ["transaction.deposit.completed"] * 2
    assert relay.run_once() == 0  # nothing left; nothing published twice
    with app.state.session_factory() as s:
        assert all(r.published_at is not None for r in s.query(OutboxEvent))


def test_outbox_relay_failure_records_attempt_and_retries(client, accounts, app, publisher):
    a = accounts.open("alice", "0.00")
    _deposit(client, "alice", a, "10.00")
    relay = OutboxRelay(app.state.session_factory, publisher, interval=0.01)
    publisher.fail = True
    with pytest.raises(PublishFailed):
        relay.run_once()
    with app.state.session_factory() as s:
        row = s.query(OutboxEvent).one()
        assert row.published_at is None and row.attempts == 1 and "broker unreachable" in row.last_error
    publisher.fail = False
    assert relay.run_once() == 1
    assert len(publisher.published) == 1


def test_outbox_relay_thread_publishes_in_background(client, accounts, app, publisher):
    a = accounts.open("alice", "0.00")
    _deposit(client, "alice", a, "10.00")
    relay = OutboxRelay(app.state.session_factory, publisher, interval=0.01)
    relay.start()
    try:
        deadline = datetime.datetime.now() + datetime.timedelta(seconds=5)
        while not publisher.published and datetime.datetime.now() < deadline:
            relay.join(0.02)
    finally:
        relay.stop()
    assert len(publisher.published) == 1
    assert not relay.is_alive()


def test_health(client):
    body = client.get("/health").json()
    assert body["checks"] == {"db": "ok", "broker": "ok", "outbox": "ok"}
