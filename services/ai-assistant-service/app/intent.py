"""Lightweight intent routing for POST /ai/chat (rules, no model call)."""
from __future__ import annotations

import re
from dataclasses import dataclass

HUMAN_HANDOFF = "human_handoff"
EXPLAIN_TRANSACTIONS = "explain_transactions"
POLICY_QUESTION = "policy_question"

DEFAULT_TXN_LIMIT = 3
MAX_TXN_LIMIT = 20

_HUMAN_RE = re.compile(
    r"\b(?:talk|speak|chat|connect(?: me)?|transfer me|escalate|put me through)\b(?:\W+\w+){0,2}?\W+(?:to|with)\W+(?:a\W+|an\W+|the\W+|some\W+)?"
    r"(?:real\W+|live\W+)?(?:human|person|agent|advisor|adviser|representative|banker|manager|staff|someone|"
    r"somebody|customer care|customer service|support team)\b"
    r"|\b(?:human|live|real)\s+(?:agent|advisor|adviser|person|representative|support)\b"
    r"|\bcall me back\b|\brequest a call ?back\b|\bescalate (?:this|my)\b"
)
_TXN_NOUN = r"(?:transactions?|payments?|debits?|credits?|spend(?:ing)?|expenses?|entries|purchases?|withdrawals?|deposits?|transfers?)"
# A transaction noun used as an adjective ("debit card charges", "deposit interest rates") is a policy question.
_NOT_TXN_CONTEXT = r"(?!\s+(?:cards?|limits?|charges?|fees?|interest|rates?|polic(?:y|ies)|insurance|accounts?|slips?))"
# Requires a personal/recency marker ("my", "last", "recent"...) so "What are the charges for NEFT
# transfers?" stays a policy question while "Explain my last 5 transactions" is routed to the tool flow.
_EXPLAIN_RE = re.compile(
    r"\b(?:explain|summari[sz]e|describe|show|list|review|walk me through|break ?down|tell me about|what (?:are|were)"
    r"|help me understand)\b(?:\W+\w+){0,3}?\W+(?:my|last|recent|latest|past|previous)\b(?:\W+\w+){0,3}?\W+"
    + _TXN_NOUN + r"\b" + _NOT_TXN_CONTEXT
    + r"|\bwhat did i (?:spend|pay|buy)\b|\bwhere did my money go\b"
    r"|^\W*my (?:last|recent|latest)\b(?:\W+\w+){0,2}?\W+" + _TXN_NOUN + r"\b" + _NOT_TXN_CONTEXT
)
_LIMIT_RE = re.compile(r"\b(?:last|recent|latest|past|previous)\s+(\d{1,2})\b|\b(\d{1,2})\s+(?:\w+\s+)?" + _TXN_NOUN + r"\b")


@dataclass(frozen=True)
class Intent:
    name: str
    limit: int = DEFAULT_TXN_LIMIT


def detect_intent(text: str) -> Intent:
    lowered = text.lower()
    if _HUMAN_RE.search(lowered):
        return Intent(HUMAN_HANDOFF)
    if _EXPLAIN_RE.search(lowered):
        return Intent(EXPLAIN_TRANSACTIONS, parse_limit(lowered))
    return Intent(POLICY_QUESTION)


def parse_limit(text: str) -> int:
    m = _LIMIT_RE.search(text.lower())
    if not m:
        return DEFAULT_TXN_LIMIT
    value = int(m.group(1) or m.group(2))
    return max(1, min(MAX_TXN_LIMIT, value))
