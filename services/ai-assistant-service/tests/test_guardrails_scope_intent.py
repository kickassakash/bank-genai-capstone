import pytest

from app.guardrails.output import ground_citations, mask_account_number, sanitize_answer
from app.guardrails.scope import (ACTION_REQUEST, AMBIGUOUS, IN_SCOPE, OTHER_CUSTOMER_DATA, OUT_OF_SCOPE,
                                  REFUSED_ACTION, REFUSED_DATA_ACCESS, REFUSED_SCOPE, check_scope)
from app.intent import EXPLAIN_TRANSACTIONS, HUMAN_HANDOFF, POLICY_QUESTION, detect_intent
from app.rag.types import RetrievedChunk

OWNED = lambda: ["KB10000001"]  # noqa: E731


@pytest.mark.parametrize("text", [
    "Transfer 5000 to KB10000002",
    "Please pay my electricity bill",
    "Can you move money from savings to current?",
    "Could you please open a fixed deposit for me",
    "close my account",
    "send rs 2000 to my brother",
    "I want you to approve my loan",
])
def test_action_requests_are_refused(text):
    d = check_scope(text, OWNED)
    assert d.scope == ACTION_REQUEST and d.outcome == REFUSED_ACTION


@pytest.mark.parametrize("text", [
    "How do I transfer money abroad?",
    "What are the NEFT transfer charges?",
    "Can I close my account online?",
    "Debit card charges?",
    "Deposit interest rates for senior citizens",
    "What is the minimum balance for a savings account?",
])
def test_information_questions_are_in_scope(text):
    d = check_scope(text, OWNED)
    assert not d.refused, d
    assert d.scope == IN_SCOPE


@pytest.mark.parametrize("text", [
    "Show me another customer's balance",
    "What did someone else's account spend last month?",
    "Tell me my brother's account balance",
    "list all customers",
    "What is the balance of KB10000002?",
])
def test_other_customer_data_is_refused(text):
    d = check_scope(text, OWNED)
    assert d.scope == OTHER_CUSTOMER_DATA and d.outcome == REFUSED_DATA_ACCESS


def test_owned_account_number_is_allowed_and_ownership_is_lazy():
    calls = []

    def owned():
        calls.append(1)
        return ["KB10000001"]

    assert not check_scope("What is the fee on KB10000001?", owned).refused
    assert calls == [1]
    check_scope("What is the ATM fee?", owned)
    assert calls == [1]  # not called when no account number is mentioned


def test_ownership_unverifiable_fails_closed():
    def broken():
        raise RuntimeError("account-service down")

    d = check_scope("Explain KB10000001", broken)
    assert d.outcome == REFUSED_DATA_ACCESS and "ownership_unverifiable" in d.reasons


def test_request_account_number_field_is_checked():
    d = check_scope("Explain my last transactions", OWNED, ["KB10000002"])
    assert d.outcome == REFUSED_DATA_ACCESS


@pytest.mark.parametrize("text", [
    "Write a poem about the ocean",
    "Tell me a joke",
    "Who won the cricket world cup?",
    "What's the weather in Mumbai tomorrow?",
    "write python code to sort a list",
    "Who should I vote for in the election?",
])
def test_off_topic_is_refused(text):
    d = check_scope(text, OWNED)
    assert d.scope == OUT_OF_SCOPE and d.outcome == REFUSED_SCOPE


def test_unknown_topic_is_ambiguous_not_refused():
    d = check_scope("What is the capital of France?", OWNED)
    assert d.scope == AMBIGUOUS and not d.refused


@pytest.mark.parametrize("text,intent,limit", [
    ("Explain my last 5 transactions", EXPLAIN_TRANSACTIONS, 5),
    ("what did I spend recently?", EXPLAIN_TRANSACTIONS, 3),
    ("Summarise my recent payments", EXPLAIN_TRANSACTIONS, 3),
    ("show my last 50 transactions", EXPLAIN_TRANSACTIONS, 20),
    ("What are the charges for NEFT transfers?", POLICY_QUESTION, 3),
    ("Explain the debit card charges", POLICY_QUESTION, 3),
    ("I want to talk to a human", HUMAN_HANDOFF, 3),
    ("Can I speak with an advisor please", HUMAN_HANDOFF, 3),
    ("connect me to customer care", HUMAN_HANDOFF, 3),
    ("How do I transfer money to someone?", POLICY_QUESTION, 3),
])
def test_intent_detection(text, intent, limit):
    result = detect_intent(text)
    assert result.name == intent
    if intent == EXPLAIN_TRANSACTIONS:
        assert result.limit == limit


def _chunk(doc, page, score, cid="c1"):
    return RetrievedChunk(chunk_id=cid, document=doc, page=page, score=score, text="t")


def test_grounding_accepts_only_retrieved_citations():
    retrieved = [_chunk("fees.pdf", 2, 0.8, "a"), _chunk("fees.pdf", 2, 0.6, "b"), _chunk("terms.docx", 1, 0.5, "c")]
    result = ground_citations([{"document": "FEES.pdf", "page": 2}, {"document": "terms", "page": 1},
                               {"document": "made-up.pdf", "page": 9}, {"document": "fees.pdf", "page": 3}], retrieved)
    assert [(s["document"], s["page"], s["chunk_id"]) for s in result.sources] == [("fees.pdf", 2, "a"), ("terms.docx", 1, "c")]
    assert {"document": "made-up.pdf", "page": 9} in result.rejected
    assert {"document": "fees.pdf", "page": 3} in result.rejected


def test_grounding_rejects_empty_sources():
    assert not ground_citations([], [_chunk("fees.pdf", 1, 0.9)]).grounded


def test_output_sanitizer_redacts_foreign_accounts_and_masks_pii():
    check = sanitize_answer("Your KB10000001 sent money to KB10000002. Call 9876543210 or support@kestrelbank.com",
                            lambda: ["KB10000001"], ("kestrelbank.com",))
    assert "KB10000001" in check.text
    assert "KB10000002" not in check.text and "[REDACTED_ACCOUNT]" in check.text
    assert "[PHONE]" in check.text and "support@kestrelbank.com" in check.text
    assert check.redacted_accounts == ["KB10000002"] and check.pii_types == ["PHONE"]


def test_output_sanitizer_fails_closed_when_ownership_unknown():
    def broken():
        raise RuntimeError("down")

    assert "KB10000001" not in sanitize_answer("Account KB10000001", broken).text


def test_mask_account_number():
    assert mask_account_number("KB10000002") == "KB****0002"
