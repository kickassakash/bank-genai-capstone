"""PII detection and masking.

Applied to every question BEFORE it reaches the model, the logs or the audit table, and again to
every model answer. Kestrel account numbers (``KB`` + 8 digits) are deliberately NOT masked: the
assistant needs them to scope requests to the caller's own accounts.

Order matters: e-mails first (they may contain digits), then card numbers (13-19 digits, Luhn
validated), Aadhaar (12 digits), Indian mobile numbers and finally PAN.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

CARD = "CARD_NUMBER"
AADHAAR = "AADHAAR"
PHONE = "PHONE"
EMAIL = "EMAIL"
PAN = "PAN"

_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@([A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,})\b")
# 13-19 digits, optionally grouped with single spaces or dashes; not glued to letters/digits.
_CARD_RE = re.compile(r"(?<![A-Za-z0-9])\d(?:[ -]?\d){12,18}(?![A-Za-z0-9])")
# 12 digits as 4-4-4 (optional space/dash separators); Aadhaar never starts with 0 or 1.
_AADHAAR_RE = re.compile(r"(?<![A-Za-z0-9])[2-9]\d{3}[ -]?\d{4}[ -]?\d{4}(?![A-Za-z0-9])")
# Indian mobile: optional +91 / 0091 / 91- / 0 prefix, 10 digits starting 6-9, optional 5-5 split.
_PHONE_RE = re.compile(
    r"(?<![A-Za-z0-9+])(?:(?:\+|00)91[ -]?|91[ -]|0)?[6-9]\d{4}[ -]?\d{5}(?![A-Za-z0-9])"
)
_PAN_RE = re.compile(r"(?<![A-Za-z0-9])[A-Za-z]{5}\d{4}[A-Za-z](?![A-Za-z0-9])")


def luhn_valid(digits: str) -> bool:
    total, parity = 0, len(digits) % 2
    for i, ch in enumerate(digits):
        d = int(ch)
        if i % 2 == parity:
            d *= 2
            if d > 9:
                d -= 9
        total += d
    return total % 10 == 0


@dataclass
class MaskResult:
    text: str
    types: list[str] = field(default_factory=list)
    counts: dict[str, int] = field(default_factory=dict)

    @property
    def found(self) -> bool:
        return bool(self.types)


def mask_pii(text: str, allow_email_domains: tuple[str, ...] = ()) -> MaskResult:
    """Replace PII with typed placeholders like ``[CARD_NUMBER]``. Returns the masked text and PII types."""
    counts: dict[str, int] = {}

    def _count(kind: str) -> str:
        counts[kind] = counts.get(kind, 0) + 1
        return f"[{kind}]"

    def _email(m: re.Match) -> str:
        if m.group(1).lower() in allow_email_domains:
            return m.group(0)
        return _count(EMAIL)

    def _card(m: re.Match) -> str:
        digits = re.sub(r"\D", "", m.group(0))
        if 13 <= len(digits) <= 19 and luhn_valid(digits):
            return _count(CARD)
        return m.group(0)

    masked = _EMAIL_RE.sub(_email, text)
    masked = _CARD_RE.sub(_card, masked)
    masked = _AADHAAR_RE.sub(lambda m: _count(AADHAAR), masked)
    masked = _PHONE_RE.sub(lambda m: _count(PHONE), masked)
    masked = _PAN_RE.sub(lambda m: _count(PAN), masked)
    return MaskResult(text=masked, types=sorted(counts), counts=counts)
