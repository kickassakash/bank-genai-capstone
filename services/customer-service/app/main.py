"""customer-service: customer profiles and KYC status for Kestrel Bank."""
import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI
from sqlalchemy.engine import Engine

from app.common.app_factory import create_app
from app.common.config import env
from app.common.db import db_health, init_db, make_engine, make_session_factory
from app.common.logging import log_fields
from app.models import Base
from app.routes import internal_router, router

SERVICE_NAME = "customer-service"
log = logging.getLogger("customer.main")


def build_app(engine: Engine | None = None) -> FastAPI:
    """Compose the application. Tests inject an in-memory SQLite engine."""
    # Fail fast on missing security configuration rather than on the first request.
    env("JWT_SECRET", required=True)
    env("INTERNAL_SERVICE_TOKEN", required=True)
    engine = engine or make_engine(env("DATABASE_URL", required=True))
    session_factory = make_session_factory(engine)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        init_db(engine, Base)
        log_fields(log, "customer-service started")
        yield
        engine.dispose()

    app = create_app(SERVICE_NAME, "Kestrel Bank - Customer Service", lifespan=lifespan,
                     description="Customer profiles and KYC status.")
    app.state.session_factory = session_factory
    app.state.health_checks["db"] = lambda: db_health(engine)
    app.include_router(router)
    app.include_router(internal_router)
    return app


app = build_app()
