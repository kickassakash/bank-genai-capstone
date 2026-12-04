"""notification-service: consumes bank events and keeps per-user / admin in-app notifications."""
import logging
import time
from contextlib import asynccontextmanager
from typing import Callable

from fastapi import FastAPI
from sqlalchemy.engine import Engine

from app.api import router
from app.common.app_factory import create_app
from app.common.db import db_health, init_db, make_engine, make_session_factory
from app.common.events import EventConsumer
from app.common.logging import log_fields
from app.config import BINDINGS, QUEUE_NAME, SERVICE_NAME, Settings
from app.models import Base
from app.service import NotificationProcessor, OutboxFile

log = logging.getLogger("notification-service")


def consumer_health_check(consumer, started_at: float, grace_s: float,
                          clock: Callable[[], float] = time.monotonic) -> Callable[[], str]:
    """Health check for the broker consumer, tolerant during the startup grace period."""

    def check() -> str:
        if consumer is None:
            return "disabled"
        if consumer.connected:
            return "connected"
        if clock() - started_at < grace_s:
            return "starting"
        raise RuntimeError("event consumer is not connected to the broker")

    return check


def create_application(settings: Settings | None = None, engine: Engine | None = None,
                       consumer_factory: Callable[..., EventConsumer] = EventConsumer) -> FastAPI:
    settings = settings or Settings.from_env()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        eng = engine or make_engine(settings.database_url)
        init_db(eng, Base)
        app.state.session_factory = make_session_factory(eng)
        app.state.health_checks["db"] = lambda: db_health(eng)

        processor = NotificationProcessor(app.state.session_factory, OutboxFile(settings.log_file))
        app.state.processor = processor
        consumer = None
        if settings.consumer_enabled and settings.rabbitmq_url:
            consumer = consumer_factory(settings.rabbitmq_url, QUEUE_NAME, BINDINGS, processor)
            consumer.start()  # background thread; reconnects with backoff if the broker is not up yet
        else:
            log_fields(log, "event consumer disabled", logging.WARNING)
        app.state.consumer = consumer
        app.state.health_checks["consumer"] = consumer_health_check(
            consumer, time.monotonic(), settings.consumer_startup_grace_s)
        log_fields(log, "notification-service started", queue=QUEUE_NAME, bindings=BINDINGS,
                   outbox_file=settings.log_file)
        try:
            yield
        finally:
            if consumer is not None:
                consumer.stop()
                try:
                    consumer.join(timeout=5)
                except (TypeError, RuntimeError):
                    # Defensive: test doubles may not be real threads. The consumer is a daemon thread,
                    # so failing to join never blocks shutdown.
                    pass
            if engine is None:
                eng.dispose()

    app = create_app(SERVICE_NAME, "Kestrel Bank - Notification Service", lifespan=lifespan,
                     description="Idempotent event consumer and in-app notification inbox.")
    app.include_router(router)
    return app


app = create_application()
