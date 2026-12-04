"""auth-service: user registration, login (JWT issuing) and token validation for Kestrel Bank."""
import logging
import threading
from contextlib import asynccontextmanager

from fastapi import FastAPI
from sqlalchemy.engine import Engine

from app.common.app_factory import create_app
from app.common.db import db_health, init_db, make_engine, make_session_factory
from app.common.events import EventPublisher
from app.common.logging import log_fields
from app.events import SERVICE_NAME, AuthEvents
from app.lockout import LoginLockout
from app.models import Base
from app.passwords import PasswordHasher
from app.routes import router
from app.service import AuthService
from app.settings import Settings
from app.tokens import TokenIssuer

log = logging.getLogger("auth.main")


def build_app(settings: Settings | None = None, engine: Engine | None = None,
              publisher: EventPublisher | None = None) -> FastAPI:
    """Compose the application. Tests inject a SQLite engine and a fake publisher."""
    settings = settings or Settings.from_env()
    engine = engine or make_engine(settings.database_url)
    if publisher is None and settings.rabbitmq_url:
        publisher = EventPublisher(settings.rabbitmq_url)  # connects lazily, never at import time
    session_factory = make_session_factory(engine)
    events = AuthEvents(publisher)
    auth_service = AuthService(hasher=PasswordHasher(settings.bcrypt_rounds),
                               issuer=TokenIssuer(settings.jwt_secret, settings.jwt_expires_minutes),
                               lockout=LoginLockout(settings.lockout_max_attempts, settings.lockout_seconds))

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        init_db(engine, Base)
        with session_factory() as db:
            auth_service.seed_admin(db, settings.admin_username, settings.admin_password)
        # Report broker state without delaying startup or affecting /health.
        threading.Thread(target=events.log_broker_state, name="broker-probe", daemon=True).start()
        log_fields(log, "auth-service started", token_ttl_minutes=settings.jwt_expires_minutes,
                   events_enabled=events.enabled)
        yield
        events.close()
        engine.dispose()

    app = create_app(SERVICE_NAME, "Kestrel Bank - Auth Service", lifespan=lifespan,
                     description="Registration, login and JWT validation.")
    app.state.session_factory = session_factory
    app.state.auth_service = auth_service
    app.state.events = events
    app.state.health_checks["db"] = lambda: db_health(engine)
    app.include_router(router)
    return app


app = build_app()
