"""Output guardrails: grounding ("no source, no answer"), PII masking and account-number leakage."""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import Callable, Iterable

from app.guardrails.pii import mask_pii
from app.guardrails.scope import ACCOUNT_NUMBER_RE
from app.rag.types import RetrievedChunk

NOT_FOUND_ANSWER = "I could not find this in the bank's documents."
REDACTED_ACCOUNT = "[REDACTED_ACCOUNT]"


def _doc_key(name: str) -> str:
    return name.strip().lower()


def _doc_stem(name: str) -> str:
    return PurePosixPath(_doc_key(name)).stem


@dataclass
class GroundingResult:
    sources: list[dict] = field(default_factory=list)    # valid citations, enriched with chunk_id + score
    rejected: list[dict] = field(default_factory=list)   # citations that do not match retrieved chunks

    @property
    def grounded(self) -> bool:
        return bool(self.sources)


def ground_citations(cited: Iterable[dict], retrieved: list[RetrievedChunk]) -> GroundingResult:
    """Keep only citations (document + page) that refer to a chunk actually given to the model.

    Document names match case-insensitively, with or without the file extension. Each accepted
    citation is enriched with the best-scoring retrieved chunk for that document/page.
    """
    result = GroundingResult()
    seen: set[tuple[str, int]] = set()
    for ref in cited:
        doc, page = str(ref.get("document", "")), ref.get("page")
        candidates = [c for c in retrieved
                      if c.page == page and (_doc_key(c.document) == _doc_key(doc) or _doc_stem(c.document) == _doc_stem(doc))]
        if not doc or not candidates:
            result.rejected.append({"document": doc, "page": page})
            continue
        best = max(candidates, key=lambda c: c.score)
        key = (best.document, best.page)
        if key not in seen:
            seen.add(key)
            result.sources.append(best.source_dict())
    return result


@dataclass
class OutputCheck:
    text: str
    pii_types: list[str] = field(default_factory=list)
    redacted_accounts: list[str] = field(default_factory=list)

    @property
    def modified(self) -> bool:
        return bool(self.pii_types or self.redacted_accounts)


def sanitize_answer(text: str, owned_accounts: Callable[[], Iterable[str]],
                    allow_email_domains: tuple[str, ...] = ()) -> OutputCheck:
    """Mask PII in a model answer and redact any full account number that is not the caller's.

    ``owned_accounts`` is only called when the answer contains an account number; if ownership
    cannot be verified every account number is redacted (fail closed).
    """
    masked = mask_pii(text, allow_email_domains=allow_email_domains)
    out = masked.text
    redacted: list[str] = []
    found = {m.upper() for m in ACCOUNT_NUMBER_RE.findall(out)}
    if found:
        try:
            owned = {a.upper() for a in owned_accounts()}
        except Exception:
            owned = set()
        foreign = sorted(found - owned)
        for number in foreign:
            out = re.sub(rf"\b{number}\b", REDACTED_ACCOUNT, out, flags=re.IGNORECASE)
        redacted = foreign
    return OutputCheck(text=out, pii_types=masked.types, redacted_accounts=redacted)


def mask_account_number(number: str) -> str:
    """KB10000002 -> KB****0002 (used for counterparties inside the caller's own statement)."""
    number = number.upper()
    return number[:2] + "****" + number[-4:] if len(number) >= 6 else "****"
