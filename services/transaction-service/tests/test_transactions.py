from app.common.errors import APIError
from app.models import LedgerEntry, OutboxEvent, Transaction

from .conftest import auth


def test_requires_token(client, accounts):
    a = accounts.open("alice")
    resp = client.post("/transactions/deposit", json={"account_number": a, "amount": "10.00"})
    assert resp.status_code == 401


def test_deposit_success(client, accounts, app):
    a = accounts.open("alice", "100.00")
    resp = client.post("/transactions/deposit", headers=auth("alice"),
                       json={"account_number": a, "amount": 1500, "description": "Salary"})
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["type"] == "DEPOSIT" and body["status"] == "COMPLETED"
    assert body["account_number"] == a
    assert body["amount"] == "1500.00" and body["balance_after"] == "1600.00"
    assert body["currency"] == "INR" and body["idempotent_replay"] is False
    assert len(body["request_id"]) == 36  # generated when absent
    assert "Idempotent-Replayed" not in resp.headers
    assert accounts.balance(a) == "1600.00"
    # posting operation_id is the transaction_id (stable across retries)
    assert accounts.posting_calls == [body["transaction_id"]]


def test_amount_validation(client, accounts):
    a = accounts.open("alice", "100.00")
    for amount in ["0", "-5.00", "10.123", "1000000.01", "abc", True, None]:
        resp = client.post("/transactions/deposit", headers=auth("alice"), json={"account_number": a, "amount": amount})
        assert resp.status_code == 422, amount
        assert resp.json()["error"]["code"] == "VALIDATION_ERROR"
    ok = client.post("/transactions/deposit", headers=auth("alice"), json={"account_number": a, "amount": "1000000.00"})
    assert ok.status_code == 201


def test_request_id_validation(client, accounts):
    a = accounts.open("alice", "100.00")
    b = accounts.open("bob")
    for rid in ["short", "x" * 65, "has space!!"]:
        resp = client.post("/transactions/transfer", headers=auth("alice"),
                           json={"request_id": rid, "from_account": a, "to_account": b, "amount": "1.00"})
        assert resp.status_code == 422
    missing = client.post("/transactions/transfer", headers=auth("alice"),
                          json={"from_account": a, "to_account": b, "amount": "1.00"})
    assert missing.status_code == 422


def test_withdraw_insufficient_funds(client, accounts, app):
    a = accounts.open("alice", "100.00")
    resp = client.post("/transactions/withdraw", headers=auth("alice"),
                       json={"account_number": a, "amount": "500.00", "request_id": "wd-nsf-0001"})
    assert resp.status_code == 422
    err = resp.json()["error"]
    assert err["code"] == "INSUFFICIENT_FUNDS"
    assert err["message"] == "Insufficient funds: withdrawal of 500.00 exceeds available balance"
    assert err["details"]["status"] == "FAILED"
    assert accounts.balance(a) == "100.00"
    with app.state.session_factory() as s:
        txn = s.query(Transaction).filter_by(request_id="wd-nsf-0001").one()
        assert txn.status == "FAILED" and txn.failure_code == "INSUFFICIENT_FUNDS"
        assert s.query(LedgerEntry).count() == 0 and s.query(OutboxEvent).count() == 0

    # Replaying the failed request returns the same failure, flagged as a replay.
    again = client.post("/transactions/withdraw", headers=auth("alice"),
                        json={"account_number": a, "amount": "500.00", "request_id": "wd-nsf-0001"})
    assert again.status_code == 422
    assert again.headers["Idempotent-Replayed"] == "true"
    assert again.json()["error"]["details"]["idempotent_replay"] is True


def test_withdraw_success(client, accounts):
    a = accounts.open("alice", "100.00")
    resp = client.post("/transactions/withdraw", headers=auth("alice"), json={"account_number": a, "amount": "40.25"})
    assert resp.status_code == 201
    assert resp.json()["balance_after"] == "59.75"


def test_transfer_success_hides_counterparty_balance(client, accounts, app):
    a = accounts.open("alice", "1000.00")
    b = accounts.open("bob", "5000.00")
    resp = client.post("/transactions/transfer", headers=auth("alice"),
                       json={"request_id": "tr-ok-000001", "from_account": a, "to_account": b, "amount": "250.00"})
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["from_account"] == a and body["to_account"] == b
    assert "account_number" not in body
    assert body["balance_after"] == "750.00"
    assert "5250.00" not in resp.text  # never the counterparty's balance
    assert accounts.balance(a) == "750.00" and accounts.balance(b) == "5250.00"


def test_transfer_replay_no_double_debit(client, accounts):
    a = accounts.open("alice", "1000.00")
    b = accounts.open("bob")
    payload = {"request_id": "tr-replay-01", "from_account": a, "to_account": b, "amount": "100.00"}
    first = client.post("/transactions/transfer", headers=auth("alice"), json=payload)
    second = client.post("/transactions/transfer", headers=auth("alice"), json=payload)
    assert first.status_code == 201
    assert second.status_code == 200
    assert second.headers["Idempotent-Replayed"] == "true"
    assert second.json()["idempotent_replay"] is True
    assert second.json()["transaction_id"] == first.json()["transaction_id"]
    assert second.json()["balance_after"] == "900.00"
    assert accounts.balance(a) == "900.00" and accounts.balance(b) == "100.00"
    assert len(accounts.posting_calls) == 1  # the replay never reached account-service


def test_idempotency_conflict(client, accounts):
    a = accounts.open("alice", "1000.00")
    b = accounts.open("bob")
    client.post("/transactions/transfer", headers=auth("alice"),
                json={"request_id": "tr-conflict-1", "from_account": a, "to_account": b, "amount": "100.00"})
    resp = client.post("/transactions/transfer", headers=auth("alice"),
                       json={"request_id": "tr-conflict-1", "from_account": a, "to_account": b, "amount": "200.00"})
    assert resp.status_code == 409
    assert resp.json()["error"]["code"] == "IDEMPOTENCY_CONFLICT"
    assert accounts.balance(a) == "900.00"


def test_request_id_reuse_by_another_user_conflicts(client, accounts):
    a = accounts.open("alice", "100.00")
    m = accounts.open("mallory", "100.00")
    client.post("/transactions/deposit", headers=auth("alice"),
                json={"account_number": a, "amount": "1.00", "request_id": "shared-id-01"})
    resp = client.post("/transactions/deposit", headers=auth("mallory"),
                       json={"account_number": m, "amount": "1.00", "request_id": "shared-id-01"})
    assert resp.status_code == 409


def test_pending_resume_after_timeout(client, accounts, app):
    a = accounts.open("alice", "1000.00")
    b = accounts.open("bob")
    payload = {"request_id": "tr-pending-01", "from_account": a, "to_account": b, "amount": "300.00"}

    accounts.lose_next_response = True  # applied by account-service, response lost
    first = client.post("/transactions/transfer", headers=auth("alice"), json=payload)
    assert first.status_code == 504
    assert first.json()["error"]["details"]["status"] == "PENDING"
    with app.state.session_factory() as s:
        assert s.query(Transaction).filter_by(request_id="tr-pending-01").one().status == "PENDING"
        assert s.query(OutboxEvent).count() == 0

    retry = client.post("/transactions/transfer", headers=auth("alice"), json=payload)
    assert retry.status_code == 201, retry.text
    assert retry.json()["status"] == "COMPLETED"
    assert retry.json()["balance_after"] == "700.00"
    # same operation_id both times; money moved exactly once
    assert accounts.posting_calls == [first.json()["error"]["details"]["transaction_id"]] * 2
    assert accounts.balance(a) == "700.00" and accounts.balance(b) == "300.00"
    with app.state.session_factory() as s:
        assert s.query(LedgerEntry).count() == 2
        assert s.query(OutboxEvent).count() == 1


def test_pending_resume_after_unavailable(client, accounts):
    a = accounts.open("alice", "100.00")
    accounts.fail_next = APIError(503, "DOWNSTREAM_UNAVAILABLE", "account-service is unavailable")
    payload = {"account_number": a, "amount": "10.00", "request_id": "dep-unavail-1"}
    first = client.post("/transactions/deposit", headers=auth("alice"), json=payload)
    assert first.status_code == 503
    assert first.json()["error"]["code"] == "DOWNSTREAM_UNAVAILABLE"
    assert accounts.balance(a) == "100.00"
    retry = client.post("/transactions/deposit", headers=auth("alice"), json=payload)
    assert retry.status_code == 201 and retry.json()["balance_after"] == "110.00"


def test_forbidden_on_foreign_account(client, accounts):
    a = accounts.open("alice", "100.00")
    b = accounts.open("bob", "100.00")
    for path, payload in [
        ("/transactions/deposit", {"account_number": a, "amount": "1.00"}),
        ("/transactions/withdraw", {"account_number": a, "amount": "1.00"}),
        ("/transactions/transfer", {"request_id": "steal-000001", "from_account": a, "to_account": b, "amount": "1.00"}),
    ]:
        resp = client.post(path, headers=auth("mallory"), json=payload)
        assert resp.status_code == 403, path
        assert resp.json()["error"]["code"] == "FORBIDDEN"
    assert accounts.balance(a) == "100.00" and accounts.posting_calls == []


def test_unknown_account_and_same_account(client, accounts):
    a = accounts.open("alice", "100.00")
    resp = client.post("/transactions/transfer", headers=auth("alice"),
                       json={"request_id": "tr-404-00001", "from_account": a, "to_account": "KB99999999", "amount": "1"})
    assert resp.status_code == 404 and resp.json()["error"]["code"] == "ACCOUNT_NOT_FOUND"
    same = client.post("/transactions/transfer", headers=auth("alice"),
                       json={"request_id": "tr-same-0001", "from_account": a, "to_account": a, "amount": "1"})
    assert same.status_code == 400 and same.json()["error"]["code"] == "SAME_ACCOUNT"


def test_inactive_account_marks_failed(client, accounts):
    a = accounts.open("alice", "100.00")
    b = accounts.open("bob", status="FROZEN")
    resp = client.post("/transactions/transfer", headers=auth("alice"),
                       json={"request_id": "tr-frozen-01", "from_account": a, "to_account": b, "amount": "1"})
    assert resp.status_code == 409 and resp.json()["error"]["code"] == "ACCOUNT_NOT_ACTIVE"
    assert accounts.balance(a) == "100.00"


def test_get_transaction_participants(client, accounts):
    a = accounts.open("alice", "1000.00")
    b = accounts.open("bob", "10.00")
    tx = client.post("/transactions/transfer", headers=auth("alice"),
                     json={"request_id": "tr-get-00001", "from_account": a, "to_account": b, "amount": "100"}).json()
    tid = tx["transaction_id"]
    sender = client.get(f"/transactions/{tid}", headers=auth("alice"))
    assert sender.status_code == 200 and sender.json()["balance_after"] == "900.00"
    recipient = client.get(f"/transactions/{tid}", headers=auth("bob"))
    assert recipient.status_code == 200 and recipient.json()["balance_after"] == "110.00"
    assert "900.00" not in recipient.text
    assert client.get(f"/transactions/{tid}", headers=auth("admin", "ADMIN")).status_code == 200
    assert client.get(f"/transactions/{tid}", headers=auth("mallory")).status_code == 403
    assert client.get("/transactions/not-a-uuid", headers=auth("alice")).status_code == 404
