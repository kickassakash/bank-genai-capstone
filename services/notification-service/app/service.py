"""Idempotent event processing: event -> notifications rows (+ simulated email/SMS outbox file)."""
import datetime
import json
import logging
import os
import threading

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from app.common.logging import log_fields
from app.handlers import build_notifications, MalformedEvent
from app.models import CHANNEL_IN_APP, Notification

log = logging.getLogger("notifications")


def iso_utc(value: datetime.datetime) -> str:
    if value.tzinfo is None:  # SQLite returns naive datetimes; values are always stored as UTC
        value = value.replace(tzinfo=datetime.timezone.utc)
    return value.astimezone(datetime.timezone.utc).isoformat().replace("+00:00", "Z")


def to_public(n: Notification) -> dict:
    """API representation (contract §5 notification-service)."""
    return {
        "notification_id": n.notification_id, "event_id": n.event_id, "event_type": n.event_type,
        "audience": n.audience, "user_id": n.user_id, "channel": n.channel, "title": n.title,
        "message": n.message, "correlation_id": n.correlation_id, "created_at": iso_utc(n.created_at),
    }


class OutboxFile:
    """Append-only JSONL file standing in for an email/SMS provider. Best effort: never fails the event."""

    def __init__(self, path: str):
        self.path = path
        self._lock = threading.Lock()

    def append(self, notifications: list[Notification]) -> None:
        if not notifications or not self.path:
            return
        lines = "".join(json.dumps({**to_public(n), "delivery": "SIMULATED"}, ensure_ascii=False) + "\n"
                        for n in notifications)
        try:
            with self._lock:
                directory = os.path.dirname(self.path)
                if directory:
                    os.makedirs(directory, exist_ok=True)
                with open(self.path, "a", encoding="utf-8") as fh:
                    fh.write(lines)
        except OSError as exc:
            log_fields(log, "outbox file write failed", logging.WARNING, path=self.path, error=str(exc))


class NotificationProcessor:
    """Consumer handler. Safe under redelivery: the whole event is stored atomically, once."""

    def __init__(self, session_factory: sessionmaker, outbox: OutboxFile):
        self.session_factory = session_factory
        self.outbox = outbox

    def __call__(self, event: dict) -> None:
        self.process(event)

    def process(self, event: dict) -> list[Notification]:
        event_id, event_type = event.get("event_id"), event.get("event_type")
        if not event_id or not event_type:
            raise MalformedEvent("event envelope missing event_id or event_type")
        drafts = build_notifications(event)
        if drafts is None:
            log_fields(log, "event type not handled, acknowledging", event_type=event_type, event_id=event_id)
            return []

        with self.session_factory() as db:  # type: Session
            existing = db.scalar(select(Notification.notification_id).where(Notification.event_id == event_id).limit(1))
            if existing is not None:
                log_fields(log, "duplicate event ignored", event_type=event_type, event_id=event_id)
                return []
            rows = [Notification(event_id=str(event_id), event_type=str(event_type), audience=d.audience,
                                 user_id=d.user_id, channel=CHANNEL_IN_APP, title=d.title, message=d.message,
                                 data=d.data, correlation_id=event.get("correlation_id"))
                    for d in drafts]
            db.add_all(rows)
            try:
                db.commit()
            except IntegrityError:
                # A concurrent consumer stored the same event first: treat as an already-processed duplicate.
                db.rollback()
                log_fields(log, "duplicate event ignored (unique constraint)", event_type=event_type, event_id=event_id)
                return []

        self.outbox.append(rows)
        log_fields(log, "notifications created", event_type=event_type, event_id=event_id, count=len(rows),
                   audiences=sorted({r.audience for r in rows}))
        return rows
