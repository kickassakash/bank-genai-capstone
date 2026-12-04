"""account-service: owns accounts and balances; the only writer of money (POST /internal/postings)."""
from contextlib import asynccontextmanager

from sqlalchemy.engine import Engine

from app.clients import CustomerClient
from app.common.app_factory import create_app
from app.common.db import db_health, init_db, make_engine, make_session_factory
from app.config import SERVICE_NAME, Settings
from app.models import Base
from app.routes_internal import router as internal_router
from app.routes_public import router as public_router


def build_app(*, engine: Engine | None = None, customer_client=None):
    """Assemble the service. Tests pass an SQLite engine and a fake customer client."""
    settings = Settings.from_env()
    engine = engine if engine is not None else make_engine(settings.database_url)
    customer_client = customer_client or CustomerClient(settings.customer_service_url,
                                                        settings.downstream_timeout_seconds)

    @asynccontextmanager
    async def lifespan(app):
        init_db(engine, Base)
        yield
        close = getattr(customer_client, "close", None)
        if close:
            close()
        engine.dispose()

    app = create_app(SERVICE_NAME, "Kestrel Bank - Account Service", lifespan=lifespan,
                     description="Accounts, balances and atomic idempotent postings.")
    app.state.engine = engine
    app.state.session_factory = make_session_factory(engine)
    app.state.customer_client = customer_client
    app.state.health_checks["db"] = lambda: db_health(engine)
    app.include_router(public_router)
    app.include_router(internal_router)
    return app


app = build_app()
