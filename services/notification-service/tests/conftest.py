import datetime
import os
import sys
import uuid
from pathlib import Path

# Environment must be set before the app (and app.common.security) is imported.
os.environ.setdefault("JWT_SECRET", "test-secret-for-notification-service-0123456789")
os.environ.setdefault("INTERNAL_SERVICE_TOKEN", "test-internal-token")
os.environ.setdefault("DATABASE_URL", "sqlite://")
os.environ.pop("RABBITMQ_URL", None)
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import jwt  # noqa: E402
import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.pool import StaticPool  # noqa: E402

from app.common.db import make_session_factory  # noqa: E402
from app.config import Settings  # noqa: E402
from app.main import create_application  # noqa: E402
from app.models import Base  # noqa: E402
from app.service import NotificationProcessor, OutboxFile  # noqa: E402


def make_token(user_id: str, role: str = "CUSTOMER", username: str = "alice") -> str:
    now = datetime.datetime.now(datetime.timezone.utc)
    claims = {"sub": user_id, "username": username, "role": role, "iss": "kestrel-auth",
              "iat": now, "exp": now + datetime.timedelta(minutes=10), "jti": str(uuid.uuid4())}
    return jwt.encode(claims, os.environ["JWT_SECRET"], algorithm="HS256")


@pytest.fixture
def engine():
    eng = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(eng)
    yield eng
    eng.dispose()


@pytest.fixture
def outbox_path(tmp_path):
    return tmp_path / "outbox" / "notifications.jsonl"


@pytest.fixture
def processor(engine, outbox_path):
    return NotificationProcessor(make_session_factory(engine), OutboxFile(str(outbox_path)))


@pytest.fixture
def settings(outbox_path):
    return Settings(database_url="sqlite://", rabbitmq_url=None, log_file=str(outbox_path),
                    consumer_enabled=False, consumer_startup_grace_s=60)


@pytest.fixture
def client(engine, settings):
    app = create_application(settings=settings, engine=engine)
    with TestClient(app) as c:
        yield c


def event(event_type: str, data: dict, event_id: str | None = None) -> dict:
    return {"event_id": event_id or str(uuid.uuid4()), "event_type": event_type,
            "occurred_at": "2026-12-04T10:00:00Z", "source": "test", "correlation_id": "corr-123", "data": data}
