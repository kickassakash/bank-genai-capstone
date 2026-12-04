import json

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.handlers import MalformedEvent, build_notifications
from app.models import Notification
from conftest import event

SENDER, RECIPIENT = "user-sender", "user-recipient"


def transfer_event(**overrides):
    data = {"transaction_id": "tx-1", "request_id": "req-12345678", "from_account": "KB10000001",
            "to_account": "KB10000002", "from_user_id": SENDER, "to_user_id": RECIPIENT, "amount": "1500.00",
            "currency": "INR", "from_balance_after": "8500.00", "to_balance_after": "77777.00"}
    data.update(overrides)
    return event("transaction.transfer.completed", data)


def count(engine) -> int:
    with Session(engine) as db:
        return db.scalar(select(func.count()).select_from(Notification))


def test_transfer_creates_sender_and_recipient_notifications(processor, engine):
    rows = processor.process(transfer_event())
    by_user = {r.user_id: r for r in rows}
    assert set(by_user) == {SENDER, RECIPIENT}
    assert all(r.audience == "USER" and r.channel == "IN_APP" for r in rows)
    sender, recipient = by_user[SENDER], by_user[RECIPIENT]
    assert sender.message.startswith("You sent INR 1,500.00 to KB10000002")
    assert recipient.message.startswith("You received INR 1,500.00 from KB10000001")
    # each party sees only their own balance - never the counterparty's
    assert "8,500.00" in sender.message and "77,777.00" not in sender.message
    assert "77,777.00" in recipient.message and "8,500.00" not in recipient.message
    assert "77777" not in json.dumps(sender.data) and "8500" not in json.dumps(recipient.data)
    assert sender.correlation_id == "corr-123"
    assert count(engine) == 2


def test_redelivered_event_is_not_duplicated(processor, engine, outbox_path):
    ev = transfer_event()
    assert len(processor.process(ev)) == 2
    assert processor.process(ev) == []
    assert processor.process(dict(ev)) == []
    assert count(engine) == 2
    assert len(outbox_path.read_text(encoding="utf-8").splitlines()) == 2


def test_admin_audience_event_is_idempotent(processor, engine):
    ev = event("document.uploaded", {"name": "fees.pdf", "blob_path": "fees.pdf", "size": 2048,
                                     "etag": "0x1", "uploaded_by": "admin"})
    rows = processor.process(ev)
    assert len(rows) == 1 and rows[0].audience == "ADMIN" and rows[0].user_id is None
    assert "fees.pdf" in rows[0].message
    assert processor.process(ev) == []
    assert count(engine) == 1


def test_outbox_file_gets_json_lines_and_dir_is_created(processor, outbox_path):
    processor.process(event("user.login", {"user_id": "u1", "username": "alice", "role": "CUSTOMER"}))
    lines = [json.loads(line) for line in outbox_path.read_text(encoding="utf-8").splitlines()]
    assert len(lines) == 1
    assert lines[0]["title"] == "New sign-in" and lines[0]["user_id"] == "u1"
    assert lines[0]["delivery"] == "SIMULATED"


def test_own_account_transfer_creates_single_notification(processor):
    rows = processor.process(transfer_event(to_user_id=SENDER))
    assert len(rows) == 1 and rows[0].user_id == SENDER
    assert "moved INR 1,500.00 from KB10000001 to KB10000002" in rows[0].message


@pytest.mark.parametrize("etype,phrase", [("transaction.deposit.completed", "deposited into KB10000001"),
                                          ("transaction.withdrawal.completed", "withdrawn from KB10000001")])
def test_deposit_and_withdrawal(processor, etype, phrase):
    rows = processor.process(event(etype, {"transaction_id": "t", "account_number": "KB10000001",
                                           "user_id": "u1", "amount": "250.5", "currency": "INR",
                                           "balance_after": "1250.50"}))
    assert len(rows) == 1 and rows[0].user_id == "u1"
    assert phrase in rows[0].message and "INR 250.50" in rows[0].message and "INR 1,250.50" in rows[0].message


def test_escalation_notifies_user_and_admins(processor):
    rows = processor.process(event("ai.escalation.requested", {"escalation_id": "esc-1", "user_id": "u9",
                                                               "reason": "low_confidence",
                                                               "question_masked": "my card [CARD_NUMBER]"}))
    audiences = sorted((r.audience, r.user_id) for r in rows)
    assert audiences == [("ADMIN", None), ("USER", "u9")]
    user_msg = next(r for r in rows if r.audience == "USER").message
    assert "A human advisor will contact you" in user_msg


def test_unknown_event_type_is_acknowledged_without_rows(processor, engine):
    assert processor.process(event("transaction.something.else", {"x": 1})) == []
    assert processor.process(event("user.registered", {"user_id": "u1"})) == []
    assert count(engine) == 0


def test_malformed_known_event_raises_for_dead_lettering(processor):
    with pytest.raises(MalformedEvent):
        processor.process(event("transaction.deposit.completed", {"amount": "10.00"}))
    with pytest.raises(MalformedEvent):
        processor.process({"event_type": "user.login", "data": {"user_id": "u"}})


def test_document_deleted_is_admin_only():
    drafts = build_notifications(event("document.deleted", {"name": "old.md"}))
    assert [(d.audience, d.user_id) for d in drafts] == [("ADMIN", None)]
