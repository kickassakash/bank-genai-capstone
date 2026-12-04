"""SQLAlchemy 2.0 (sync) helpers. Each service defines its own models on its own Base."""
import logging
import time
from typing import Iterator

from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

log = logging.getLogger("db")


def make_engine(url: str) -> Engine:
    if url.startswith("sqlite"):
        return create_engine(url, connect_args={"check_same_thread": False})
    return create_engine(url, pool_pre_ping=True, pool_size=5, max_overflow=10)


def make_session_factory(engine: Engine) -> sessionmaker:
    return sessionmaker(bind=engine, expire_on_commit=False)


def wait_for_db(engine: Engine, attempts: int = 30, delay: float = 2.0) -> None:
    for i in range(1, attempts + 1):
        try:
            with engine.connect() as conn:
                conn.execute(text("SELECT 1"))
            return
        except Exception as exc:
            log.warning("database not ready", extra={"fields": {"attempt": i, "error": str(exc)[:200]}})
            time.sleep(delay)
    raise RuntimeError("database not reachable")


def init_db(engine: Engine, base) -> None:
    """Wait for the database, then create tables for the service's models."""
    wait_for_db(engine)
    base.metadata.create_all(engine)


def db_health(engine: Engine) -> None:
    with engine.connect() as conn:
        conn.execute(text("SELECT 1"))


def session_dependency(factory: sessionmaker):
    """Build a FastAPI dependency yielding a Session: get_db = session_dependency(SessionLocal)."""

    def _get_db() -> Iterator[Session]:
        db = factory()
        try:
            yield db
        finally:
            db.close()

    return _get_db
