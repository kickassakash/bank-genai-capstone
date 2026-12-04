"""ORM models: accounts (the balances of record) and postings (the idempotency/audit record)."""
import datetime
from decimal import Decimal

from sqlalchemy import JSON, CheckConstraint, DateTime, Numeric, Sequence, String, func, select
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column

from app.money import fmt_money, iso, utcnow


class Base(DeclarativeBase):
    pass


ACCOUNT_TYPES = ("SAVINGS", "CURRENT")
ACCOUNT_STATUSES = ("ACTIVE", "FROZEN", "CLOSED")
FIRST_ACCOUNT_NUMBER = 10000001

# Created by metadata.create_all on Postgres; dialects without sequences (SQLite in tests) use a fallback.
account_number_seq = Sequence("account_number_seq", start=FIRST_ACCOUNT_NUMBER, metadata=Base.metadata)


class Account(Base):
    __tablename__ = "accounts"
    __table_args__ = (
        # Last line of defence: the database itself refuses a negative balance.
        CheckConstraint("balance >= 0", name="ck_accounts_balance_non_negative"),
        CheckConstraint("account_type IN ('SAVINGS', 'CURRENT')", name="ck_accounts_type"),
        CheckConstraint("status IN ('ACTIVE', 'FROZEN', 'CLOSED')", name="ck_accounts_status"),
    )

    account_number: Mapped[str] = mapped_column(String(12), primary_key=True)
    account_type: Mapped[str] = mapped_column(String(10), nullable=False)
    currency: Mapped[str] = mapped_column(String(3), nullable=False, default="INR")
    balance: Mapped[Decimal] = mapped_column(Numeric(14, 2), nullable=False, default=Decimal("0.00"))
    status: Mapped[str] = mapped_column(String(10), nullable=False, default="ACTIVE")
    customer_id: Mapped[str] = mapped_column(String(64), nullable=False)
    owner_user_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    created_at: Mapped[datetime.datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)
    updated_at: Mapped[datetime.datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow,
                                                          onupdate=utcnow)

    def to_dict(self) -> dict:
        return {
            "account_number": self.account_number,
            "account_type": self.account_type,
            "currency": self.currency,
            "balance": fmt_money(self.balance),
            "status": self.status,
            "customer_id": self.customer_id,
            "owner_user_id": self.owner_user_id,
            "created_at": iso(self.created_at),
        }


class Posting(Base):
    """One row per operation_id. Stores the final outcome (APPLIED or REJECTED) so repeats are replayed."""

    __tablename__ = "postings"

    operation_id: Mapped[str] = mapped_column(String(100), primary_key=True)
    kind: Mapped[str] = mapped_column(String(12), nullable=False)
    status: Mapped[str] = mapped_column(String(10), nullable=False)  # APPLIED | REJECTED
    entries: Mapped[list] = mapped_column(JSON, nullable=False)
    result: Mapped[dict] = mapped_column(JSON, nullable=False)
    created_at: Mapped[datetime.datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)


def next_account_number(session: Session) -> str:
    """KB + 8 digits. Postgres: from the sequence (gap-tolerant, concurrency-safe).

    Fallback for dialects without sequences (SQLite in tests): max + 1. The primary key still guarantees
    uniqueness; the caller retries on a collision.
    """
    if session.get_bind().dialect.supports_sequences:
        number = session.scalar(select(account_number_seq.next_value()))
    else:
        current = session.scalar(select(func.max(Account.account_number)))
        number = int(current[2:]) + 1 if current else FIRST_ACCOUNT_NUMBER
    return f"KB{int(number):08d}"
