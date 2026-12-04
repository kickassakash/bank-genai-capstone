from unittest.mock import patch

from app import postings
from app.models import Posting
from app.postings import execute_posting
from app.schemas import PostingRequest

from .conftest import INTERNAL, auth


def post(client, operation_id, kind, entries):
    return client.post("/internal/postings", headers=INTERNAL,
                       json={"operation_id": operation_id, "kind": kind, "entries": entries})


def balance(client, number):
    return client.get(f"/internal/accounts/{number}", headers=INTERNAL).json()["balance"]


def test_postings_require_internal_token(client, open_account):
    a1 = open_account("alice")
    resp = client.post("/internal/postings", json={"operation_id": "op-00000001", "kind": "DEPOSIT",
                                                   "entries": [{"account_number": a1, "amount": "1.00"}]})
    assert resp.status_code == 403
    assert resp.json()["error"]["code"] == "INTERNAL_ONLY"


def test_deposit_and_withdrawal(client, open_account):
    a1 = open_account("alice")
    dep = post(client, "op-dep-0001", "DEPOSIT", [{"account_number": a1, "amount": "1500.00"}])
    assert dep.status_code == 200
    assert dep.json()["replayed"] is False
    assert dep.json()["balances"] == [{"account_number": a1, "balance_after": "1500.00"}]
    wd = post(client, "op-wd-0001", "WITHDRAWAL", [{"account_number": a1, "amount": -499.5}])
    assert wd.json()["balances"][0]["balance_after"] == "1000.50"
    assert balance(client, a1) == "1000.50"


def test_transfer_is_atomic_and_balanced(client, open_account):
    a1 = open_account("alice", balance="1000.00")
    b1 = open_account("bob", balance="50.00")
    resp = post(client, "op-tr-0001", "TRANSFER",
                [{"account_number": a1, "amount": "-300.00"}, {"account_number": b1, "amount": "300.00"}])
    assert resp.status_code == 200, resp.text
    assert resp.json()["balances"] == [{"account_number": a1, "balance_after": "700.00"},
                                       {"account_number": b1, "balance_after": "350.00"}]
    assert "posted_at" in resp.json()
    assert balance(client, a1) == "700.00" and balance(client, b1) == "350.00"


def test_replay_returns_stored_result_without_double_apply(client, open_account):
    a1 = open_account("alice", balance="1000.00")
    b1 = open_account("bob")
    entries = [{"account_number": a1, "amount": "-100.00"}, {"account_number": b1, "amount": "100.00"}]
    first = post(client, "op-replay-1", "TRANSFER", entries)
    second = post(client, "op-replay-1", "TRANSFER", entries)
    assert second.status_code == 200
    assert second.json()["replayed"] is True
    assert second.json()["balances"] == first.json()["balances"]
    assert balance(client, a1) == "900.00" and balance(client, b1) == "100.00"


def test_replay_with_different_payload_conflicts(client, open_account):
    a1 = open_account("alice", balance="100.00")
    post(client, "op-conf-01", "DEPOSIT", [{"account_number": a1, "amount": "5.00"}])
    resp = post(client, "op-conf-01", "DEPOSIT", [{"account_number": a1, "amount": "6.00"}])
    assert resp.status_code == 409
    assert resp.json()["error"]["code"] == "IDEMPOTENCY_CONFLICT"
    assert balance(client, a1) == "105.00"


def test_insufficient_funds_leaves_both_balances_unchanged(client, open_account):
    a1 = open_account("alice", balance="100.00")
    b1 = open_account("bob", balance="20.00")
    resp = post(client, "op-nsf-0001", "TRANSFER",
                [{"account_number": b1, "amount": "500.00"}, {"account_number": a1, "amount": "-500.00"}])
    assert resp.status_code == 422
    err = resp.json()["error"]
    assert err["code"] == "INSUFFICIENT_FUNDS"
    assert "100.00" in err["message"] and "500.00" in err["message"]
    assert err["details"]["account_number"] == a1
    assert err["details"]["available_balance"] == "100.00"
    # The credited account's balance is never disclosed.
    assert "20.00" not in err["message"] and "20.00" not in str(err["details"])
    assert balance(client, a1) == "100.00" and balance(client, b1) == "20.00"


def test_rejection_is_final_for_the_operation_id(client, open_account):
    a1 = open_account("alice", balance="10.00")
    entries = [{"account_number": a1, "amount": "-50.00"}]
    assert post(client, "op-final-01", "WITHDRAWAL", entries).status_code == 422
    post(client, "op-topup-01", "DEPOSIT", [{"account_number": a1, "amount": "100.00"}])
    again = post(client, "op-final-01", "WITHDRAWAL", entries)
    assert again.status_code == 422
    assert again.json()["error"]["details"]["replayed"] is True
    assert balance(client, a1) == "110.00"


def test_unknown_account_404_and_nothing_applied(client, open_account):
    a1 = open_account("alice", balance="100.00")
    resp = post(client, "op-404-0001", "TRANSFER",
                [{"account_number": a1, "amount": "-10.00"}, {"account_number": "KB99999999", "amount": "10.00"}])
    assert resp.status_code == 404
    assert resp.json()["error"]["code"] == "ACCOUNT_NOT_FOUND"
    assert balance(client, a1) == "100.00"


def test_inactive_account_409(client, open_account):
    a1 = open_account("alice", balance="100.00")
    b1 = open_account("bob")
    client.put(f"/accounts/{b1}/status", json={"status": "FROZEN"}, headers=auth("adm", "ADMIN"))
    resp = post(client, "op-frz-0001", "TRANSFER",
                [{"account_number": a1, "amount": "-10.00"}, {"account_number": b1, "amount": "10.00"}])
    assert resp.status_code == 409
    assert resp.json()["error"]["code"] == "ACCOUNT_NOT_ACTIVE"
    assert balance(client, a1) == "100.00"


def test_entry_validation(client, open_account):
    a1 = open_account("alice", balance="100.00")
    b1 = open_account("bob")
    cases = [
        ("DEPOSIT", [{"account_number": a1, "amount": "0.00"}]),                  # zero
        ("DEPOSIT", [{"account_number": a1, "amount": "1.001"}]),                 # 3 decimals
        ("DEPOSIT", [{"account_number": a1, "amount": "-1.00"}]),                 # wrong sign
        ("WITHDRAWAL", [{"account_number": a1, "amount": "1.00"}]),               # wrong sign
        ("TRANSFER", [{"account_number": a1, "amount": "-1.00"},
                      {"account_number": b1, "amount": "2.00"}]),                 # unbalanced
        ("TRANSFER", [{"account_number": a1, "amount": "-1.00"},
                      {"account_number": a1, "amount": "1.00"}]),                 # same account
        ("TRANSFER", [{"account_number": a1, "amount": "-1.00"}]),                # one leg
        ("DEPOSIT", []),                                                          # empty
        ("DEPOSIT", [{"account_number": a1, "amount": "abc"}]),                   # not a number
        ("DEPOSIT", [{"account_number": a1, "amount": True}]),                    # bool
    ]
    for i, (kind, entries) in enumerate(cases):
        resp = post(client, f"op-invalid-{i:03d}", kind, entries)
        assert resp.status_code == 422, (kind, entries, resp.text)
        assert resp.json()["error"]["code"] == "VALIDATION_ERROR"
    assert balance(client, a1) == "100.00"


def test_concurrent_duplicate_operation_id_replays(app, client, open_account):
    """Simulate losing the race: our insert hits the unique key after the winner committed."""
    a1 = open_account("alice", balance="100.00")
    factory = app.state.session_factory
    req = PostingRequest(operation_id="op-race-0001", kind="DEPOSIT",
                         entries=[{"account_number": a1, "amount": "10.00"}])
    winner = execute_posting(factory, req)
    assert winner["replayed"] is False

    # Pretend the winner's row was not yet visible on our two pre-insert checks.
    with patch.object(postings, "_find", side_effect=_blind_for_first_two_calls(postings._find)):
        loser = execute_posting(factory, req)
    assert loser["replayed"] is True
    assert loser["balances"] == winner["balances"]
    assert balance(client, a1) == "110.00"
    with factory() as s:
        assert s.query(Posting).filter_by(operation_id="op-race-0001").count() == 1


def test_race_on_transfer_rolls_back_loser_balances(app, client, open_account):
    """The loser applies its balance changes, then hits the unique key: everything it did is rolled back."""
    a1 = open_account("alice", balance="100.00")
    b1 = open_account("bob", balance="0.00")
    factory = app.state.session_factory
    req = PostingRequest(operation_id="op-race-0002", kind="TRANSFER",
                         entries=[{"account_number": a1, "amount": "-40.00"},
                                  {"account_number": b1, "amount": "40.00"}])
    execute_posting(factory, req)  # winner

    with patch.object(postings, "_find", side_effect=_blind_for_first_two_calls(postings._find)):
        result = execute_posting(factory, req)
    assert result["replayed"] is True
    assert balance(client, a1) == "60.00" and balance(client, b1) == "40.00"


def _blind_for_first_two_calls(real):
    state = {"n": 0}

    def _inner(session, operation_id):
        state["n"] += 1
        return None if state["n"] <= 2 else real(session, operation_id)

    return _inner
