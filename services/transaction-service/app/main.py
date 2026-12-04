"""transaction-service: deposits, withdrawals, transfers, statements; events via a transactional outbox."""
from contextlib import asynccontextmanager

from sqlalchemy.engine import Engine

from app.clients import AccountClient
from app.common.app_factory import create_app
from app.common.db import db_health, init_db, make_engine, make_session_factory
from app.common.events import EventPublisher
from app.config import SERVICE_NAME, Settings
from app.models import Base
from app.outbox import OutboxRelay, pending_count
from app.routes import router
from app.service import TransactionService


def build_app(*, engine: Engine | None = None, account_client=None, publisher=None, start_relay: bool = True):
    """Assemble the service. Tests pass an SQLite engine, a fake account-service and a fake publisher."""
    settings = Settings.from_env()
    engine = engine if engine is not None else make_engine(settings.database_url)
    session_factory = make_session_factory(engine)
    account_client = account_client or AccountClient(settings.account_service_url,
                                                     settings.downstream_timeout_seconds)
    # EventPublisher connects lazily: a broker outage never blocks startup or the API.
    publisher = publisher or EventPublisher(settings.rabbitmq_url)
    relay_holder: dict[str, OutboxRelay | None] = {"relay": None}

    @asynccontextmanager
    async def lifespan(app):
        init_db(engine, Base)
        if start_relay:
            relay = OutboxRelay(session_factory, publisher, settings.outbox_poll_interval_seconds,
                                settings.outbox_batch_size, settings.outbox_max_backoff_seconds)
            relay.start()
            relay_holder["relay"] = relay
        yield
        if relay_holder["relay"] is not None:
            relay_holder["relay"].stop()
        for closable in (publisher, account_client):
            close = getattr(closable, "close", None)
            if close:
                close()
        engine.dispose()

    def outbox_check():
        relay = relay_holder["relay"]
        if start_relay and (relay is None or not relay.is_alive()):
            raise RuntimeError("outbox relay is not running")
        if relay is not None and relay.consecutive_failures >= 3:
            raise RuntimeError(f"publishing failing ({relay.last_error}); "
                               f"{pending_count(session_factory)} events pending")

    app = create_app(SERVICE_NAME, "Kestrel Bank - Transaction Service", lifespan=lifespan,
                     description="Idempotent deposits, withdrawals and transfers; statements; outbox events.")
    app.state.engine = engine
    app.state.session_factory = session_factory
    app.state.publisher = publisher
    app.state.relay = relay_holder
    app.state.transaction_service = TransactionService(session_factory, account_client)
    app.state.health_checks["db"] = lambda: db_health(engine)
    app.state.health_checks["broker"] = publisher.healthy
    app.state.health_checks["outbox"] = outbox_check
    app.include_router(router)
    return app


app = build_app()
