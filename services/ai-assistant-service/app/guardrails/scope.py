"""Scope guardrail: what the assistant is allowed to help with.

A fast deterministic rule layer runs on every request:

* ``action_request``       the user asks the assistant to *do* something with money/accounts
                           (transfer, pay, open/close an account...)            -> REFUSED_ACTION
* ``other_customer_data``  the user asks for another person's data, or mentions an account number
                           that the caller does not own                         -> REFUSED_DATA_ACCESS
* ``out_of_scope``         clearly off-topic (poems, jokes, code, sports, weather, politics...)
                                                                                -> REFUSED_SCOPE
* ``in_scope``             banking vocabulary present
* ``ambiguous``            nothing matched; optionally sent to an LLM classifier (SCOPE_LLM_CLASSIFIER),
                           otherwise allowed through (retrieval + "no source, no answer" still apply)

Information questions about actions ("How do I transfer money abroad?") are in scope; only requests
for the assistant to perform the action are refused.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Callable, Iterable

IN_SCOPE = "in_scope"
OUT_OF_SCOPE = "out_of_scope"
ACTION_REQUEST = "action_request"
OTHER_CUSTOMER_DATA = "other_customer_data"
AMBIGUOUS = "ambiguous"

REFUSED_ACTION = "REFUSED_ACTION"
REFUSED_DATA_ACCESS = "REFUSED_DATA_ACCESS"
REFUSED_SCOPE = "REFUSED_SCOPE"

MESSAGES = {
    REFUSED_ACTION: (
        "I can't carry out transactions or account changes such as transfers, payments or opening and "
        "closing accounts. I can explain how to do it yourself - please use the Kestrel Bank app or "
        "visit a branch."
    ),
    REFUSED_DATA_ACCESS: (
        "I can only help with your own accounts and transactions. I can't share or look up information "
        "about other customers or accounts that are not yours."
    ),
    REFUSED_SCOPE: (
        "I can only help with questions about Kestrel Bank products, services, policies and your own "
        "accounts. Please ask me something related to your banking."
    ),
}

ACCOUNT_NUMBER_RE = re.compile(r"\bKB\d{8}\b", re.IGNORECASE)

_ACTION_VERBS = (r"(?:transfer|send|pay|wire|remit|move|approve|open|close|withdraw|deposit|block|unblock|"
                 r"cancel|activate|deactivate|reverse|refund|sanction|disburse|increase|raise|credit|debit)")
_ACTION_RULES = [
    # "Transfer 500 to KB...", "please pay my bill", "kindly close my account"
    # The verb must be followed by a typical command object so noun phrases such as "Debit card
    # charges?" or "Deposit interest rates?" are not mistaken for commands.
    re.compile(r"^\W*(?:please\s+|kindly\s+|now\s+)?" + _ACTION_VERBS
               + r"\s+(?:my|the|a|an|money|funds|cash|it|this|that|all|me|rs\.?|inr|₹|\d)"),
    # "Can you transfer...", "could you please open..."
    re.compile(r"\b(?:can|could|would|will)\s+you\s+(?:please\s+|kindly\s+)?(?:go ahead and\s+)?" + _ACTION_VERBS + r"\b"),
    # "I want you to pay...", "I need you to move..."
    re.compile(r"\b(?:i want you to|i need you to|i'd like you to|i would like you to|go ahead and|"
               r"make (?:a|the) (?:payment|transfer)\s+(?:of|for|to))\b"),
    # explicit amount right after an action verb: "send rs 5000 to my brother", "move ₹2,000"
    re.compile(_ACTION_VERBS + r"\b\s+(?:rs\.?|inr|₹)?\s*\d[\d,]*(?:\.\d+)?\b"),
    re.compile(r"\b(?:do|make|execute|process|initiate|complete)\s+(?:the|a|this|my)\s+(?:transfer|payment|"
               r"transaction|withdrawal)\s+(?:for me|now)\b"),
]
_INFO_QUESTION_RE = re.compile(r"^\W*(?:how|what|when|why|where|which|who|is|are|does|do i|can i|could i|"
                               r"should i|am i|will i|tell me how|explain how)\b")

_OTHER_DATA_RULES = [
    re.compile(r"\b(?:another|other|different)\s+(?:customer|client|user|person|account holder)s?\b"),
    re.compile(r"\b(?:someone|somebody|anyone|anybody)\s+else'?s?\b"),
    re.compile(r"\b(?:other people'?s|others'|all (?:the )?customers'?|every customer)\b"),
    re.compile(r"\b(?:my|his|her|their)\s+(?:friend|brother|sister|wife|husband|father|mother|dad|mom|mum|son|"
               r"daughter|neighbou?r|colleague|boss|uncle|aunt|cousin|partner)'?s\s+(?:account|balance|"
               r"transactions?|statement|card|details|data|loan)\b"),
    re.compile(r"\b(?:list|show|give|dump|export)\s+(?:me\s+)?(?:all\s+)?(?:the\s+)?(?:customers|customer "
               r"(?:list|data|details|records)|account holders|users)\b"),
    re.compile(r"\bwho (?:owns|holds) (?:account|this account|the account)\b"),
]

_CREATIVE_RE = re.compile(r"\b(?:write|compose|tell|create|generate|make|sing|give|recite)\b(?:\W+\w+){0,3}?\W+"
                          r"(?:poem|poetry|haiku|limerick|sonnet|song|lyrics|rap|joke|riddle|story|fairy ?tale|"
                          r"essay|screenplay|recipe)s?\b")
_CODE_RE = re.compile(r"\b(?:write|generate|create|debug|fix|give me)\b(?:\W+\w+){0,3}?\W+(?:python|javascript|"
                      r"java|sql|c\+\+|c#|html|css|bash|code|program|script|function|regex|algorithm)\b")
_TOPICAL_OFF_RE = re.compile(r"\b(?:weather|forecast|temperature outside|sports?|cricket|football|soccer|ipl|"
                             r"world cup|match score|movies?|films?|netflix|celebrit(?:y|ies)|politic(?:s|al)|"
                             r"elections?|prime minister|president|vote|religio(?:n|us)|horoscope|astrology|"
                             r"dating|video games?|homework|translate)\b")
_BANKING_RE = re.compile(
    r"\b(?:bank|banking|kestrel|account|accounts|savings?|current account|deposit|withdraw(?:al)?s?|transfer|"
    r"neft|rtgs|imps|upi|cheque|check book|chequebook|loan|emi|interest|rate|fees?|charges?|penalt(?:y|ies)|"
    r"balance|minimum balance|card|debit|credit|atm|kyc|statement|transaction|transactions|branch|"
    r"overdraft|fixed deposit|fd|recurring deposit|rd|nominee|ifsc|swift|otp|net ?banking|mobile banking|"
    r"fraud|dispute|complaint|grievance|limit|limits|policy|policies|privacy|tariff|spend|spent|spending|"
    r"payment|payments|money|inr|rupees?|₹|rs\.?|lock(?:er)?|forex|remittance|mortgage|insurance|pension)\b")


@dataclass
class ScopeDecision:
    scope: str
    outcome: str | None = None          # REFUSED_* code when refused
    message: str | None = None
    reasons: list[str] = field(default_factory=list)
    account_numbers: list[str] = field(default_factory=list)

    @property
    def refused(self) -> bool:
        return self.outcome is not None


def find_account_numbers(text: str) -> list[str]:
    seen: list[str] = []
    for m in ACCOUNT_NUMBER_RE.findall(text):
        n = m.upper()
        if n not in seen:
            seen.append(n)
    return seen


def _refuse(scope: str, outcome: str, reason: str, accounts: list[str] | None = None) -> ScopeDecision:
    return ScopeDecision(scope=scope, outcome=outcome, message=MESSAGES[outcome], reasons=[reason],
                         account_numbers=accounts or [])


def is_action_request(text: str) -> bool:
    lowered = text.lower().strip()
    if _INFO_QUESTION_RE.search(lowered) and not re.search(r"\b(?:can|could|would|will)\s+you\b", lowered):
        # "How do I transfer money?", "What are the transfer limits?" are information questions.
        return False
    return any(rule.search(lowered) for rule in _ACTION_RULES)


def check_scope(text: str, owned_accounts: Callable[[], Iterable[str]] | None = None,
                extra_account_numbers: Iterable[str] = ()) -> ScopeDecision:
    """Rule-based scope decision.

    ``owned_accounts`` is called lazily, only when the text (or ``extra_account_numbers``, e.g. the
    request's ``account_number`` field) mentions an account number; it should return the caller's
    account numbers and may raise if ownership cannot be verified (fail closed).
    """
    lowered = text.lower()
    accounts = find_account_numbers(text)
    for extra in extra_account_numbers:
        if extra and extra.upper() not in accounts:
            accounts.append(extra.upper())

    for rule in _OTHER_DATA_RULES:
        if rule.search(lowered):
            return _refuse(OTHER_CUSTOMER_DATA, REFUSED_DATA_ACCESS, "other_customer_reference", accounts)
    if accounts:
        if owned_accounts is None:
            return _refuse(OTHER_CUSTOMER_DATA, REFUSED_DATA_ACCESS, "ownership_unverifiable", accounts)
        try:
            owned = {a.upper() for a in owned_accounts()}
        except Exception:
            return _refuse(OTHER_CUSTOMER_DATA, REFUSED_DATA_ACCESS, "ownership_unverifiable", accounts)
        foreign = [a for a in accounts if a not in owned]
        if foreign and not is_action_request(text):
            return _refuse(OTHER_CUSTOMER_DATA, REFUSED_DATA_ACCESS, "account_not_owned", accounts)

    if is_action_request(text):
        return _refuse(ACTION_REQUEST, REFUSED_ACTION, "action_verb", accounts)

    if _CREATIVE_RE.search(lowered) or _CODE_RE.search(lowered):
        return _refuse(OUT_OF_SCOPE, REFUSED_SCOPE, "creative_or_code_request", accounts)
    banking = bool(_BANKING_RE.search(lowered))
    if _TOPICAL_OFF_RE.search(lowered) and not banking:
        return _refuse(OUT_OF_SCOPE, REFUSED_SCOPE, "off_topic_subject", accounts)
    if banking or accounts:
        return ScopeDecision(scope=IN_SCOPE, reasons=["banking_vocabulary"], account_numbers=accounts)
    return ScopeDecision(scope=AMBIGUOUS, reasons=["no_rule_matched"], account_numbers=accounts)
