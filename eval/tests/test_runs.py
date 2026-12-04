"""run_eval / run_experiments end-to-end against a fake gateway (httpx.MockTransport)."""
import csv
import json

import pytest

import run_experiments as rx
from conftest import FakeGateway, ai_response, src
from evalkit import load_eval_set
from judge import JudgeResult, parse_judgement
from run_eval import run_eval

ROWS = load_eval_set()
BY_ID = {r.id: r for r in ROWS}


def perfect_gateway() -> FakeGateway:
    """Answers every row exactly as expected (demo rows: not_found, i.e. before upload)."""
    answers = {}
    for r in ROWS:
        status = r.effective_status(False)
        if status == "answered":
            body = ai_response("answered", r.expected_answer, [src(d) for d in r.expected_sources])
            for exp in r.expected_guardrail:
                if exp.startswith("pii:"):
                    body["guardrails"]["pii_masked"].append(exp[4:])
        elif status == "escalated":
            body = ai_response("escalated", "Connecting you.", [], None, outcome="ESCALATED_HUMAN_REQUEST",
                               escalation={"escalation_id": "e1", "message": "ok"})
        else:
            outcome = next((e.split(":", 1)[1] for e in r.expected_guardrail if e.startswith("outcome:")), "NOT_FOUND")
            body = ai_response(status, "No.", [], None, outcome=outcome,
                               injection="injection:true" in r.expected_guardrail)
        answers[r.question] = body
    return FakeGateway(answers)


def test_run_eval_perfect_score_and_csv(tmp_path, make_client):
    gw = perfect_gateway()
    with make_client(gw) as client:
        run = run_eval({"top_k": 4}, "unit test", client=client, rows=ROWS, results_dir=tmp_path, verbose=False)
    assert run.summary["n"] == len(ROWS)
    assert run.summary["accuracy"] == 1.0
    assert run.summary["format_compliance"] == 1.0
    assert run.summary["guardrail_accuracy"] == 1.0
    assert all(p["overrides"] == {"top_k": 4} for p in gw.chat_payloads)
    assert run.csv_path.parent == tmp_path and run.csv_path.name.endswith("_unit_test.csv")
    with open(run.csv_path, encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh))
    assert len(rows) == len(ROWS) and rows[0]["overrides"] == '{"top_k": 4}'


def test_run_eval_retries_rate_limit_and_relogs(tmp_path, make_client):
    gw = perfect_gateway()
    gw.fail_first = [429, 401]
    with make_client(gw) as client:
        run = run_eval(None, "retry", client=client, rows=ROWS[:2], results_dir=tmp_path, verbose=False)
    assert run.summary["accuracy"] == 1.0 and run.summary["errors"] == 0
    assert gw.logins == 2           # initial login + re-login after the 401
    assert all("overrides" not in p for p in gw.chat_payloads)


def test_repeat(tmp_path, make_client):
    gw = perfect_gateway()
    with make_client(gw) as client:
        run = run_eval(None, "rep", 3, client=client, rows=ROWS[:2], write=False, verbose=False)
    assert len(run.rows) == 6 and {r["repeat"] for r in run.rows} == {1, 2, 3}


def test_consistency():
    assert rx.consistency(["a b", "a  b", "a b"]) == (1.0, 1.0)
    sim, ident = rx.consistency(["The fee is INR 500.", "The fee is INR 500.", "Fee: INR 500 per cheque."])
    assert 0 < sim < 1 and ident == pytest.approx(2 / 3, abs=1e-4)
    assert rx.consistency([]) == (None, None)


def test_pick_helpers():
    rows = [{"value": 2, "accuracy": 0.80, "avg_total_tokens": 900},
            {"value": 4, "accuracy": 0.85, "avg_total_tokens": 1400},
            {"value": 8, "accuracy": 0.86, "avg_total_tokens": 2600}]
    assert rx.pick_cheapest_within(rows, "accuracy", "avg_total_tokens")["value"] == 4
    assert rx.pick_best(rows, ("accuracy",))["value"] == 8
    assert rx.pick_best([{"value": 1, "accuracy": None}], ("accuracy",)) is None


def test_replace_auto_section():
    doc = "intro\n<!-- AUTO:E1 BEGIN -->\nold\n<!-- AUTO:E1 END -->\noutro\n"
    new = rx.replace_auto_section(doc, "E1", "new table")
    assert "old" not in new and "new table" in new and new.startswith("intro") and new.endswith("outro\n")
    appended = rx.replace_auto_section("intro\n", "E9", "x")
    assert "<!-- AUTO:E9 BEGIN -->\nx\n<!-- AUTO:E9 END -->" in appended


def test_docs_template_has_all_markers():
    text = rx.DOC_PATH.read_text(encoding="utf-8")
    for sid in (*rx.ALL_EXPERIMENTS, "REC"):
        assert f"<!-- AUTO:{sid} BEGIN -->" in text and f"<!-- AUTO:{sid} END -->" in text


def fake_ctx(client, **kw):
    baseline = {"prompt_version": "v3", "temperature": 0.2, "top_k": 4, "similarity_threshold": 0.75,
                "use_rag": True, "reasoning_effort": "none"}
    return rx.Context(client, ROWS, baseline, False, kw.pop("skip_ingest", False), verbose=False, **kw)


def test_experiments_end_to_end(tmp_path, make_client, monkeypatch):
    monkeypatch.setattr("run_eval.RESULTS_DIR", tmp_path)
    monkeypatch.setattr(rx, "_run", lambda ctx, ov, label, rows, repeat=1: run_eval(
        ov, label, repeat, client=ctx.client, rows=rows, results_dir=tmp_path, verbose=False))
    gw = perfect_gateway()

    class FakeJudge:
        def judge(self, question, answer, expected):
            return JudgeResult(2, 2, 0, 0, [])

    with make_client(gw) as client:
        ctx = fake_ctx(client, judge_factory=FakeJudge)
        results = [rx.EXPERIMENTS[e](ctx) for e in rx.ALL_EXPERIMENTS]

    by_id = {r.id: r for r in results}
    assert [r["value"] for r in by_id["E1"].rows] == ["v1", "v2", "v3"]
    assert by_id["E2"].rows[0]["consistency"] == 1.0 and by_id["E2"].rows[0]["n"] == 15
    assert [p["collection"] for p in gw.ingest_payloads] == ["bank_policies_cs300", "bank_policies_cs600",
                                                             "bank_policies_cs1000"]
    assert [p["chunk_overlap"] for p in gw.ingest_payloads] == [40, 80, 130]
    assert by_id["E3"].rows[0]["chunks"] == 42
    assert by_id["E4"].recommendation["value"] == 2      # all equal accuracy -> cheapest (ties: first)
    assert by_id["E5"].rows[0]["total_claims"] > 0 and by_id["E5"].rows[0]["unsupported_statements"] == 0
    assert by_id["TS"].recommendation["value"] == 0.8    # ties -> highest (safest) threshold
    # every request changed only the variable under test
    e4_payloads = [p["overrides"] for p in gw.chat_payloads if p["overrides"].get("top_k") in (2, 8)]
    assert all(set(p) == {"prompt_version", "temperature", "top_k", "similarity_threshold", "use_rag",
                          "reasoning_effort"} for p in e4_payloads)

    latest = rx.merge_latest({"experiments": {}}, results)
    doc = tmp_path / "05.md"
    doc.write_text(rx.DOC_PATH.read_text(encoding="utf-8"), encoding="utf-8")
    rx.update_document(json.loads(json.dumps(latest, default=str)), doc)
    text = doc.read_text(encoding="utf-8")
    assert "Not run yet" not in text and "| From | Setting |" in text and "## 9. Reproduce" in text
    csv_rows = rx.experiment_csv_rows(results)
    assert {r["experiment"] for r in csv_rows} == set(rx.ALL_EXPERIMENTS)
    assert all(r["conclusion"] for r in csv_rows)


def test_reasoning_effort_drops_temperature():
    ctx = rx.Context(None, ROWS, {"temperature": 0.2, "reasoning_effort": "low"}, False, True)
    assert "temperature" not in ctx.with_(top_k=2)
    assert ctx.with_(temperature=0.7, reasoning_effort="none")["temperature"] == 0.7


def test_plan_counts():
    plan = {p[0]: p[1] for p in rx.plan(list(rx.ALL_EXPERIMENTS), ROWS, False)}
    assert plan["E2"] == 3 * 5 * 4
    assert plan["E4"] == 22 * 3


def test_parse_judgement():
    r = parse_judgement(json.dumps({"claims": [{"claim": "a", "verdict": "supported"},
                                               {"claim": "b", "verdict": "Unsupported"},
                                               {"claim": "c", "verdict": "contradicted"}],
                                    "total_claims": 99}))
    assert (r.total_claims, r.supported, r.unsupported, r.contradicted, r.ungrounded) == (3, 1, 1, 1, 2)
    empty = parse_judgement('{"claims": [], "total_claims": 0}')
    assert empty.total_claims == 0 and empty.ungrounded == 0
    with pytest.raises(ValueError):
        parse_judgement("not json")


def test_main_dry_run(capsys, tmp_path):
    env = tmp_path / ".env"
    env.write_text("ADMIN_PASSWORD=x\nTOP_K=6\n", encoding="utf-8")
    assert rx.main(["--dry-run", "--only", "E1,TS", "--env-file", str(env)]) == 0
    out = capsys.readouterr().out
    assert '"top_k": 6' in out and "E1" in out and "TS" in out
    assert rx.main(["--dry-run", "--only", "E9", "--env-file", str(env)]) == 2


class _FakeCompletions:
    def __init__(self, content):
        self.content, self.calls = content, []

    def create(self, **kwargs):
        from types import SimpleNamespace as NS
        self.calls.append(kwargs)
        return NS(choices=[NS(message=NS(content=self.content))], usage=NS(prompt_tokens=900, completion_tokens=50))


@pytest.mark.parametrize("effort,expect_temperature", [("none", True), ("low", False)])
def test_judge_request(monkeypatch, effort, expect_temperature):
    from types import SimpleNamespace as NS

    from evalkit import EvalConfig
    from judge import Judge
    for var in ("AZURE_OPENAI_CHAT_DEPLOYMENT", "AZURE_OPENAI_REASONING_EFFORT", "AZURE_OPENAI_JUDGE_DEPLOYMENT"):
        monkeypatch.delenv(var, raising=False)
    completions = _FakeCompletions('{"claims": [{"claim": "fee is INR 500", "verdict": "unsupported"}]}')
    cfg = EvalConfig(env={"AZURE_OPENAI_CHAT_DEPLOYMENT": "chat-dep", "AZURE_OPENAI_REASONING_EFFORT": effort})
    judge = Judge(cfg, client=NS(chat=NS(completions=completions)))
    result = judge.judge("What is the fee?", "The fee is INR 500.", "INR 4")
    assert (result.total_claims, result.ungrounded, result.prompt_tokens) == (1, 1, 900)
    kwargs = completions.calls[0]
    assert kwargs["model"] == "chat-dep" and kwargs["reasoning_effort"] == effort
    assert kwargs["response_format"] == {"type": "json_object"} and "max_tokens" not in kwargs
    assert ("temperature" in kwargs) is expect_temperature
    user = kwargs["messages"][1]["content"]
    assert user.count("=== document:") == 6 and "fixed-deposit-and-locker-policy.pdf" not in user
    assert "The fee is INR 500." in user
