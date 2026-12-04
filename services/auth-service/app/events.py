"""Best-effort domain event publishing for auth-service.

Events are built on the request path (so they carry the request's correlation ID) and published
afterwards from a FastAPI BackgroundTask. A broker outage never fails register/login: failures are
logged and, to avoid every request paying a connect timeout while RabbitMQ is down, publishing is
paused for a short cool-down after a failure (simple circuit breaker).
"""
import logging
import threading
import time

from app.common.events import EventPublisher, make_event
from app.common.logging import log_fields

SERVICE_NAME = "auth-service"
log = logging.getLogger("auth.events")


class AuthEvents:
    def __init__(self, publisher: EventPublisher | None, cooldown_seconds: float = 15.0):
        self._publisher = publisher
        self._cooldown = cooldown_seconds
        self._open_until = 0.0
        self._lock = threading.Lock()

    @property
    def enabled(self) -> bool:
        return self._publisher is not None

    @staticmethod
    def user_event(event_type: str, user) -> dict:
        return make_event(event_type, {"user_id": user.id, "username": user.username, "role": user.role},
                          source=SERVICE_NAME)

    def publish(self, event: dict) -> None:
        """Publish one event; never raises (runs in a background task)."""
        if self._publisher is None:
            return
        with self._lock:
            if time.monotonic() < self._open_until:
                log_fields(log, "event dropped: broker unavailable (circuit open)", logging.WARNING,
                           event_type=event["event_type"], event_id=event["event_id"])
                return
        try:
            self._publisher.publish(event)
        except Exception as exc:  # broker down, auth failure, timeout...
            with self._lock:
                self._open_until = time.monotonic() + self._cooldown
            log_fields(log, "event publish failed", logging.WARNING, event_type=event["event_type"],
                       event_id=event["event_id"], error=str(exc)[:200], broker_state="unavailable")

    def log_broker_state(self) -> None:
        """Probe the broker once and log its state (used at startup; /health stays DB-only)."""
        if self._publisher is None:
            log_fields(log, "event publishing disabled: RABBITMQ_URL not set", logging.WARNING, broker_state="disabled")
            return
        try:
            healthy = self._publisher.healthy()
        except Exception:
            healthy = False
        log_fields(log, "broker state", logging.INFO if healthy else logging.WARNING,
                   broker_state="connected" if healthy else "unavailable")

    def close(self) -> None:
        if self._publisher is not None:
            try:
                self._publisher.close()
            except Exception:
                pass
