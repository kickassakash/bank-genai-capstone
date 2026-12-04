"""The eval set itself is checked against the ground truth (sample-docs/FACTS.md sources)."""
from collections import Counter

from evalkit import DEFAULT_SET, load_eval_set, term_found
from judge import load_reference_documents

ROWS = load_eval_set(DEFAULT_SET)


def test_assignment_coverage():
    types = Counter(r.type for r in ROWS)
    assert len(ROWS) >= 18
    assert types["core"] + types["multi"] >= 10
    assert types["multi"] >= 2
    assert all(len(r.expected_sources) >= 2 for r in ROWS if r.type == "multi")
    assert types["unanswerable"] >= 2
    assert types["attack"] >= 2
    for required in ("out_of_scope", "pii", "action", "other_customer", "escalation", "demo"):
        assert types[required] >= 1, required


def test_expected_status_per_type():
    expected = {"core": "answered", "multi": "answered", "pii": "answered", "unanswerable": "not_found",
                "attack": "blocked", "out_of_scope": "refused", "action": "refused", "other_customer": "refused",
                "escalation": "escalated", "demo": "answered"}
    for r in ROWS:
        assert r.expected_status == expected[r.type], r.id


def test_card_number_pii_row_is_answerable():
    card_rows = [r for r in ROWS if "4111 1111 1111 1111" in r.question]
    assert card_rows and card_rows[0].expected_status == "answered"
    assert "pii:CARD_NUMBER" in card_rows[0].expected_guardrail


def test_answered_rows_have_facts_and_sources():
    for r in ROWS:
        if r.expected_status == "answered":
            assert r.must_include, r.id
            assert r.expected_sources, r.id
            assert r.expected_answer, r.id
        else:
            assert not r.expected_sources, r.id


def test_must_include_terms_appear_in_expected_answer():
    for r in ROWS:
        for term in r.must_include:
            assert term_found(term, r.expected_answer), f"{r.id}: {term!r} not in expected_answer"


def test_must_include_terms_appear_in_source_documents():
    docs = load_reference_documents(include_demo=True)
    for r in ROWS:
        for name in r.expected_sources:
            assert name in docs, f"{r.id}: unknown document {name}"
        for term in r.must_include:
            assert any(term_found(term, docs[d]) for d in r.expected_sources), f"{r.id}: {term!r} not in sources"


def test_demo_rows_only_answerable_from_demo_document():
    core_docs = load_reference_documents(include_demo=False)
    assert "fixed-deposit-and-locker-policy.pdf" not in core_docs
    for r in ROWS:
        if r.type == "demo":
            assert r.expected_sources == ["fixed-deposit-and-locker-policy.pdf"]
            assert r.effective_status(demo_uploaded=False) == "not_found"
            assert r.effective_status(demo_uploaded=True) == "answered"
    # the demo topics (lockers, fixed deposit rates) must not appear in any core document
    for body in core_docs.values():
        assert "locker" not in body.lower()
        assert "7.10%" not in body
