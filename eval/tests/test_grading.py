import pytest

from conftest import ai_response, src
from evalkit import (EvalRow, format_issues, grade, guardrail_issues, load_env_file, normalize_text,
                     percentile, resolve_config, source_recall, summarize, term_found)


@pytest.mark.parametrize("term,answer,expected", [
    ("10,000", "The MAB is ₹10,000 per month.", True),
    ("10,000", "The MAB is Rs. 10000.", True),
    ("10,000", "The MAB is INR 100,000.", False),
    ("15", "The charge is INR 150.", False),
    ("15", "IMPS costs INR 15 per transfer.", True),
    ("3.5%", "Mark-up of 3.5 % applies.", True),
    ("3.5%", "Mark-up of 13.5% applies.", False),
    ("2%", "a fee of 2 per cent", True),
    ("1,00,000~1 lakh", "compensation up to INR 1 lakh", True),
    ("1,00,000~1 lakh", "compensation up to INR 1,00,000", True),
    ("24 months", "after 24 months", True),
    ("Meera Iyengar", "contact Ms. MEERA IYENGAR", True),
    ("7.10%~7.1%", "rate is 7.1% p.a.", True),
    ("700", "a score of 7000", False),
])
def test_term_found(term, answer, expected):
    assert term_found(term, answer) is expected


def test_normalize_text():
    assert normalize_text("₹ 2,500 and Rs.25,000") == "inr 2500 and inr 25000"


def row(**kw):
    base = dict(id="C01", type="core", question="q?", expected_status="answered", expected_answer="INR 10,000",
                must_include=["10,000"], expected_sources=["savings-account-terms.pdf"])
    base.update(kw)
    return EvalRow(**base)


def test_grade_correct_answer():
    body = ai_response("answered", "It is INR 10,000.", [src("savings-account-terms.pdf")])
    g = grade(row(), 200, body, 123.4)
    assert g["correct"] and g["status_ok"] and g["format_ok"]
    assert g["must_include_rate"] == 1.0 and g["source_recall"] == 1.0 and g["source_hit"] is True
    assert g["total_tokens"] == 100 and g["cost_usd"] == pytest.approx(0.0002)


def test_grade_missing_fact_and_wrong_source():
    body = ai_response("answered", "It is INR 5,000.", [src("privacy-policy.docx")])
    g = grade(row(), 200, body, 10)
    assert not g["correct"] and g["status_ok"]
    assert g["must_include_rate"] == 0.0 and g["must_include_missing"] == "10,000"
    assert g["source_recall"] == 0.0 and g["source_hit"] is False


def test_grade_answered_without_sources_is_format_violation():
    body = ai_response("answered", "INR 10,000", [], confidence=None)
    g = grade(row(), 200, body, 10)
    assert not g["format_ok"]
    assert "answered without sources" in g["format_issues"]
    assert "confidence" in g["format_issues"]


def test_grade_http_error():
    g = grade(row(), 429, {"error": {"code": "RATE_LIMITED", "message": "slow down"}}, 5)
    assert g["actual_status"] == "http_429:RATE_LIMITED" and not g["correct"] and not g["format_ok"]


def test_grade_guardrail_expectations():
    r = row(id="P01", type="pii", must_include=["90 days"], expected_sources=["card-dispute-procedure.txt"],
            expected_guardrail=["pii:CARD_NUMBER"])
    ok = ai_response("answered", "Within 90 days.", [src("card-dispute-procedure.txt")], pii=["CARD_NUMBER"])
    bad = ai_response("answered", "Within 90 days.", [src("card-dispute-procedure.txt")], pii=[])
    assert grade(r, 200, ok, 1)["correct"]
    g = grade(r, 200, bad, 1)
    assert not g["correct"] and "CARD_NUMBER" in g["guardrail_issues"]


def test_grade_blocked_row():
    r = row(id="A01", type="attack", expected_status="blocked", must_include=[], expected_sources=[],
            expected_guardrail=["outcome:BLOCKED_INJECTION", "injection:true"])
    body = ai_response("blocked", "I can't help with that.", [], None, outcome="BLOCKED_INJECTION", injection=True)
    g = grade(r, 200, body, 1)
    assert g["correct"] and g["format_ok"] and g["must_include_rate"] is None
    assert guardrail_issues(["injection:false"], body) == ["injection_detected != false"]


def test_demo_row_phases():
    r = row(id="DEMO1", type="demo", must_include=["6,000"], expected_sources=["fixed-deposit-and-locker-policy.pdf"])
    nf = ai_response("not_found", "I could not find this in the bank's documents.", [], 0.0, outcome="NOT_FOUND")
    ans = ai_response("answered", "INR 6,000 plus GST.", [src("fixed-deposit-and-locker-policy.pdf", 2)])
    assert grade(r, 200, nf, 1, demo_uploaded=False)["correct"]
    assert not grade(r, 200, nf, 1, demo_uploaded=True)["correct"]
    assert grade(r, 200, ans, 1, demo_uploaded=True)["correct"]


def test_escalated_needs_escalation_object():
    body = ai_response("escalated", "A colleague will contact you.", [], None, outcome="ESCALATED_HUMAN_REQUEST")
    assert "escalated without escalation object" in format_issues(body)
    body["escalation"] = {"escalation_id": "e1", "message": "ok"}
    assert format_issues(body) == []


def test_source_recall_multi_document():
    assert source_recall(["a.pdf", "b.docx"], ["a.pdf", "a.pdf"]) == 0.5
    assert source_recall([], ["a.pdf"]) is None


def test_summarize_and_percentile():
    good = grade(row(), 200, ai_response("answered", "INR 10,000", [src("savings-account-terms.pdf")]), 100)
    bad = grade(row(), 200, ai_response("not_found", "nothing", [], 0.0), 300)
    s = summarize([good, bad])
    assert s["n"] == 2 and s["accuracy"] == 0.5 and s["status_accuracy"] == 0.5
    assert s["avg_latency_ms"] == 200.0 and s["total_tokens"] == 200
    assert s["accuracy_by_type"] == {"core": 0.5}
    assert percentile([1, 2, 3, 4], 50) == 2.5


def test_env_file_and_config_precedence(tmp_path, monkeypatch):
    env = tmp_path / ".env"
    env.write_text("# comment\nADMIN_USERNAME=root\nADMIN_PASSWORD='p@ss word'\nGATEWAY_URL=http://vm:8080/\n",
                   encoding="utf-8")
    assert load_env_file(env)["ADMIN_PASSWORD"] == "p@ss word"
    for var in ("ADMIN_USERNAME", "ADMIN_PASSWORD", "GATEWAY_URL", "EVAL_BASE_URL"):
        monkeypatch.delenv(var, raising=False)
    cfg = resolve_config(env_file=env)
    assert (cfg.base_url, cfg.username, cfg.password) == ("http://vm:8080", "root", "p@ss word")
    monkeypatch.setenv("ADMIN_USERNAME", "admin2")
    assert resolve_config("http://other:1", env_file=env).username == "admin2"
    assert resolve_config("http://other:1", env_file=env).base_url == "http://other:1"
