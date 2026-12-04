"""ORM models. One table: notifications (in-app inbox + idempotency record per event/recipient)."""
import datetime
import uuid

from sqlalchemy import JSON, DateTime, Index, String, Text, UniqueConstraint
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

AUDIENCE_USER = "USER"
AUDIENCE_ADMIN = "ADMIN"
CHANNEL_IN_APP = "IN_APP"


class Base(DeclarativeBase):
    pass


def _utcnow() -> datetime.datetime:
    return datetime.datetime.now(datetime.timezone.utc)


class Notification(Base):
    __tablename__ = "notifications"
    __table_args__ = (
        # Idempotent consumer: a redelivered event can never create a second notification for the
        # same recipient. NULLS NOT DISTINCT (Postgres 15+) makes ADMIN-audience rows (user_id NULL)
        # unique too; the service additionally checks for an existing event_id before inserting.
        UniqueConstraint("event_id", "audience", "user_id", name="uq_notifications_event_recipient",
                         postgresql_nulls_not_distinct=True),
        Index("ix_notifications_user_created", "user_id", "created_at"),
        Index("ix_notifications_audience_created", "audience", "created_at"),
    )

    notification_id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    event_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    event_type: Mapped[str] = mapped_column(String(80), nullable=False, index=True)
    audience: Mapped[str] = mapped_column(String(10), nullable=False)
    user_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    channel: Mapped[str] = mapped_column(String(16), nullable=False, default=CHANNEL_IN_APP)
    title: Mapped[str] = mapped_column(String(200), nullable=False)
    message: Mapped[str] = mapped_column(Text, nullable=False)
    data: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    correlation_id: Mapped[str | None] = mapped_column(String(100), nullable=True)
    created_at: Mapped[datetime.datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow)
