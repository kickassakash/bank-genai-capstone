"""ORM models: transactions (idempotency + state machine), ledger_entries (statement lines), outbox (events)."""
import datetime
from decimal import Decimal

from sqlalchemy import (JSON, BigInteger, CheckConstraint, DateTime, ForeignKey, Index, Integer, Numeric, String,
                        Text, UniqueConstraint, Uuid)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from app.money import utcnow

# BIGINT identity on Postgres, INTEGER on SQLite (required there for autoincrement).
BigIntPK = BigInteger().with_variant(Integer(), "sqlite")

PENDING, COMPLETED, FAILED = "PENDING", "COMPLETED", "FAILED"
DEPOSIT, WITHDRAWAL, TRANSFER = "DEPOSIT", "WITHDRAWAL", "TRANSFER"


class Base(DeclarativeBase):
    pass


class Transaction(Base):
    __tablename__ = "transactions"
    __table_args__ = (
        CheckConstraint("type IN ('DEPOSIT', 'WITHDRAWAL', 'TRANSFER')", name="ck_transactions_type"),
        CheckConstraint("status IN ('PENDING', 'COMPLETED', 'FAILED')", name="ck_transactions_status"),
        CheckConstraint("amount > 0", name="ck_transactions_amount_positive"),
    )

    transaction_id: Mapped[str] = mapped_column(Uuid(as_uuid=False), primary_key=True)
    request_id: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    type: Mapped[str] = mapped_column(String(12), nullable=False)
    status: Mapped[str] = mapped_column(String(10), nullable=False, default=PENDING, index=True)
    account_number: Mapped[str | None] = mapped_column(String(12))   # DEPOSIT / WITHDRAWAL
    from_account: Mapped[str | None] = mapped_column(String(12))     # TRANSFER
    to_account: Mapped[str | None] = mapped_column(String(12))       # TRANSFER
    amount: Mapped[Decimal] = mapped_column(Numeric(14, 2), nullable=False)
    currency: Mapped[str] = mapped_column(String(3), nullable=False, default="INR")
    description: Mapped[str | None] = mapped_column(String(140))
    request_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    owner_user_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    counterparty_user_id: Mapped[str | None] = mapped_column(String(64), index=True)
    # Balance of the caller's (debited / deposited) account after the posting - never the counterparty's.
    balance_after: Mapped[Decimal | None] = mapped_column(Numeric(14, 2))
    failure_code: Mapped[str | None] = mapped_column(String(64))
    failure_message: Mapped[str | None] = mapped_column(String(300))
    failure_status: Mapped[int | None] = mapped_column(Integer)
    created_at: Mapped[datetime.datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)
    completed_at: Mapped[datetime.datetime | None] = mapped_column(DateTime(timezone=True))

    @property
    def primary_account(self) -> str:
        return self.from_account if self.type == TRANSFER else self.account_number


class LedgerEntry(Base):
    __tablename__ = "ledger_entries"
    __table_args__ = (
        UniqueConstraint("transaction_id", "account_number", name="uq_ledger_txn_account"),
        Index("ix_ledger_account_created", "account_number", "created_at"),
        CheckConstraint("type IN ('DEPOSIT', 'WITHDRAWAL', 'TRANSFER_IN', 'TRANSFER_OUT')", name="ck_ledger_type"),
    )

    entry_id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    transaction_id: Mapped[str] = mapped_column(Uuid(as_uuid=False), ForeignKey("transactions.transaction_id"),
                                                nullable=False, index=True)
    account_number: Mapped[str] = mapped_column(String(12), nullable=False, index=True)
    type: Mapped[str] = mapped_column(String(12), nullable=False)
    amount: Mapped[Decimal] = mapped_column(Numeric(14, 2), nullable=False)          # signed
    balance_after: Mapped[Decimal] = mapped_column(Numeric(14, 2), nullable=False)   # running balance
    counterparty_account: Mapped[str | None] = mapped_column(String(12))
    description: Mapped[str | None] = mapped_column(String(140))
    # Time the posting was applied by account-service (under the row lock) => true per-account order.
    created_at: Mapped[datetime.datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)


class OutboxEvent(Base):
    __tablename__ = "outbox"

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    event_id: Mapped[str] = mapped_column(String(36), nullable=False, unique=True)
    event_type: Mapped[str] = mapped_column(String(64), nullable=False)
    payload: Mapped[dict] = mapped_column(JSON, nullable=False)   # full event envelope
    created_at: Mapped[datetime.datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)
    published_at: Mapped[datetime.datetime | None] = mapped_column(DateTime(timezone=True), index=True)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    last_error: Mapped[str | None] = mapped_column(Text)
