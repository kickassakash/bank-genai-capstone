"""Best-effort publication of document.uploaded / document.deleted events.

Events are published from a background task after the HTTP response has been sent, so a broker
outage never fails or slows an upload; failures are logged (the blob operation already succeeded).
"""
import logging

from app.common.events import EventPublisher, make_event
from app.common.logging import log_fields
from app.config import SERVICE_NAME

log = logging.getLogger("document-events")

DOCUMENT_UPLOADED = "document.uploaded"
DOCUMENT_DELETED = "document.deleted"


class DocumentEvents:
    def __init__(self, url: str | None = None, publisher=None):
        self._publisher = publisher if publisher is not None else (EventPublisher(url) if url else None)
        if self._publisher is None:
            log_fields(log, "RABBITMQ_URL not set; document events disabled", logging.WARNING)

    @property
    def enabled(self) -> bool:
        return self._publisher is not None

    @staticmethod
    def build(event_type: str, data: dict) -> dict:
        """Build the envelope now (inside the request) so it carries the request's correlation ID."""
        return make_event(event_type, data, source=SERVICE_NAME)

    def publish(self, event: dict) -> None:
        if self._publisher is None:
            return
        try:
            self._publisher.publish(event)
        except Exception as exc:
            log_fields(log, "event publish failed (best effort, not retried)", logging.WARNING,
                       event_type=event.get("event_type"), event_id=event.get("event_id"),
                       error_type=type(exc).__name__)

    def check(self) -> None:
        if self._publisher is not None and not self._publisher.healthy():
            raise RuntimeError("message broker unreachable")

    def close(self) -> None:
        if self._publisher is not None:
            self._publisher.close()
