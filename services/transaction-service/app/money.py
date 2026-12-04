"""Money helpers: Decimal parsing/formatting with the contract's rules (2 decimals, strings in JSON)."""
import datetime
from decimal import Decimal, InvalidOperation

CENT = Decimal("0.01")
MAX_TRANSACTION_AMOUNT = Decimal("1000000.00")
# Numeric(14,2) upper bound - a credit must never overflow the column.
MAX_BALANCE = Decimal("999999999999.99")


def parse_money(value) -> Decimal:
    """Parse a JSON number or string into a Decimal with at most 2 decimal places (sign allowed)."""
    if isinstance(value, bool) or value is None:
        raise ValueError("amount must be a number or a numeric string")
    if isinstance(value, float):
        value = repr(value)
    if not isinstance(value, (str, int, Decimal)):
        raise ValueError("amount must be a number or a numeric string")
    try:
        amount = Decimal(str(value).strip())
    except (InvalidOperation, ValueError):
        raise ValueError("amount must be a valid decimal number") from None
    if not amount.is_finite():
        raise ValueError("amount must be a finite number")
    if amount != amount.quantize(CENT):
        raise ValueError("amount must have at most 2 decimal places")
    return amount.quantize(CENT)


def fmt_money(amount: Decimal | None) -> str | None:
    """Decimal -> "1500.00"."""
    if amount is None:
        return None
    return f"{Decimal(amount).quantize(CENT):.2f}"


def utcnow() -> datetime.datetime:
    return datetime.datetime.now(datetime.timezone.utc)


def iso(ts: datetime.datetime | None) -> str | None:
    """ISO-8601 UTC with a trailing Z (naive values from SQLite are treated as UTC)."""
    if ts is None:
        return None
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=datetime.timezone.utc)
    return ts.astimezone(datetime.timezone.utc).isoformat().replace("+00:00", "Z")
