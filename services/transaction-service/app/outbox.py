"""Transactional-outbox relay: publishes committed events to RabbitMQ from a background thread.

Events are written in the same DB transaction that completes a transaction, so an event exists if and
only if the money moved. This thread delivers them at-least-once (consumers dedupe on event_id); the API
never waits for the broker. Rows are claimed with FOR UPDATE SKIP LOCKED, so several replicas could run
the relay safely. On a publish failure the row's attempts/last_error are recorded and the relay backs off
exponentially (max OUTBOX_MAX_BACKOFF_SECONDS) while keeping event order.
"""
import logging
import threading

from sqlalchemy import func, select
from sqlalchemy.orm import sessionmaker

from app.common.correlation import set_correlation_id
from app.common.logging import log_fields
from app.models import OutboxEvent
from app.money import utcnow

log = logging.getLogger("outbox")


class PublishFailed(Exception):
    pass


class OutboxRelay(threading.Thread):
    def __init__(self, session_factory: sessionmaker, publisher, interval: float = 1.0, batch_size: int = 50,
                 max_backoff: float = 30.0):
        super().__init__(daemon=True, name="outbox-relay")
        self._factory = session_factory
        self._publisher = publisher
        self._interval = interval
        self._batch_size = batch_size
        self._max_backoff = max_backoff
        self._stop_event = threading.Event()
        self.consecutive_failures = 0
        self.last_error: str | None = None

    def run_once(self) -> int:
        """Publish one batch. Returns the number published; raises PublishFailed after recording the error."""
        published, failure = 0, None
        with self._factory() as session, session.begin():
            rows = session.execute(
                select(OutboxEvent).where(OutboxEvent.published_at.is_(None)).order_by(OutboxEvent.id)
                .limit(self._batch_size).with_for_update(skip_locked=True)
            ).scalars().all()
            for row in rows:
                set_correlation_id(row.payload.get("correlation_id"))
                try:
                    self._publisher.publish(row.payload, routing_key=row.event_type)
                except Exception as exc:  # broker down / unroutable: keep order, retry later
                    row.attempts += 1
                    row.last_error = str(exc)[:500]
                    failure = exc
                    log_fields(log, "outbox publish failed", level=logging.WARNING, event_id=row.event_id,
                               event_type=row.event_type, attempts=row.attempts, error=str(exc)[:200])
                    break
                row.published_at = utcnow()
                row.attempts += 1
                published += 1
        set_correlation_id(None)
        if published:
            log_fields(log, "outbox events relayed", count=published)
        if failure is not None:
            raise PublishFailed(str(failure))
        return published

    def run(self) -> None:
        log_fields(log, "outbox relay started", interval_s=self._interval)
        backoff = self._interval
        while not self._stop_event.is_set():
            try:
                published = self.run_once()
                self.consecutive_failures, self.last_error = 0, None
                backoff = self._interval
                if published >= self._batch_size:
                    continue  # more waiting: drain without sleeping
                self._stop_event.wait(self._interval)
            except Exception as exc:
                self.consecutive_failures += 1
                self.last_error = str(exc)[:200]
                backoff = min(max(backoff, self._interval) * 2, self._max_backoff)
                if not isinstance(exc, PublishFailed):
                    log_fields(log, "outbox relay error", level=logging.WARNING, error=str(exc)[:200])
                self._stop_event.wait(backoff)
        log_fields(log, "outbox relay stopped")

    def stop(self, timeout: float = 5.0) -> None:
        self._stop_event.set()
        if self.is_alive():
            self.join(timeout)


def pending_count(session_factory: sessionmaker) -> int:
    with session_factory() as session:
        return session.scalar(select(func.count()).select_from(OutboxEvent)
                              .where(OutboxEvent.published_at.is_(None))) or 0
