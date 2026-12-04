"""Operational endpoints: ingest, ingest status, stats, config, usage, audit, escalations, health."""
from tests.conftest import ADMIN_ID, OTHER_ID, answer_json, auth, chat_response

ADMIN = auth(ADMIN_ID, "ADMIN", "admin")


def test_ingest_requires_admin_and_reports(client_factory):
    client, _ = client_factory(ingest=False)
    assert client.post("/ai/ingest", json={}, headers=auth()).status_code == 403
    resp = client.post("/ai/ingest", json={}, headers=ADMIN)
    assert resp.status_code == 200
    report = resp.json()
    assert report["totals"]["ingested"] == 2 and report["triggered_by"] == "admin"
    again = client.post("/ai/ingest", headers=ADMIN).json()  # body optional
    assert again["totals"]["skipped"] == 2


def test_ingest_validation(client_factory):
    client, _ = client_factory(ingest=False)
    assert client.post("/ai/ingest", json={"chunk_size": 10}, headers=ADMIN).status_code == 422
    assert client.post("/ai/ingest", json={"collection": "bad name"}, headers=ADMIN).status_code == 422
    resp = client.post("/ai/ingest", json={"chunk_size": 100, "chunk_overlap": 100}, headers=ADMIN)
    assert resp.status_code == 400 and resp.json()["error"]["code"] == "INVALID_CHUNKING"


def test_ingest_status_and_stats(client_factory):
    client, _ = client_factory()
    status = client.get("/ai/ingest/status", headers=ADMIN).json()
    assert status["in_progress"] is False and status["last_run"]["totals"]["ingested"] == 2
    assert {d["document"] for d in status["documents"]} == {"fees-and-charges.txt", "savings-account.txt"}
    assert client.get("/ai/ingest/status", headers=auth()).status_code == 403

    stats = client.get("/ai/stats", headers=auth()).json()
    default = next(c for c in stats["collections"] if c["name"] == "bank_policies")
    assert default["default"] and default["points"] == sum(d["chunks_indexed"] for d in default["documents"])
    assert all(d["chunks_indexed"] == d["chunks_recorded"] for d in default["documents"])


def test_config_is_non_secret(client_factory):
    client, _ = client_factory(ingest=False)
    resp = client.get("/ai/config", headers=auth())
    text = resp.text
    assert resp.status_code == 200 and "test-key" not in text and "internal-test-token" not in text
    cfg = resp.json()
    assert cfg["prompts"]["active"]["rag_answer"] == "rag_answer@v3"
    assert "rag_answer@v1" in cfg["prompts"]["available"]
    resolved = cfg["prompts"]["resolved"]["rag_answer@v3"]
    assert resolved["params"]["temperature"] == 0.2 and resolved["source"]["temperature"] == "env"
    assert cfg["rag"]["similarity_threshold"] == 0.3 and cfg["tokenizer"] == "o200k_base"
    assert cfg["azure_openai"]["endpoint_host"] == "example.openai.azure.com"


def test_usage_scoped_per_role_with_projection(client_factory, fake_llm):
    client, _ = client_factory()
    fake_llm.script(chat_response(answer_json("5 free.", [("fees-and-charges.txt", 1)], 0.9),
                                  prompt_tokens=1000, completion_tokens=100))
    client.post("/ai/chat", json={"question": "How much are ATM withdrawal charges?"}, headers=auth())
    client.post("/ai/chat", json={"question": "Write a poem"}, headers=auth(OTHER_ID, "CUSTOMER", "bob"))

    mine = client.get("/ai/usage", headers=auth()).json()
    assert mine["scope"] == "user" and mine["requests"] == 1 and mine["tokens"]["prompt"] == 1000
    expected = (1000 * 1.25 + 100 * 10.0) / 1e6
    assert mine["total_cost_usd"] >= round(expected, 6)
    assert mine["projected_cost_per_1000_questions_usd"] == round(mine["avg_cost_per_question_usd"] * 1000, 4)
    assert mine["projected_cost_per_1000_questions_usd"] > 0

    everyone = client.get("/ai/usage", headers=ADMIN).json()
    assert everyone["scope"] == "all" and everyone["requests"] == 2
    assert everyone["by_status"] == {"answered": 1, "refused": 1}
    one_user = client.get(f"/ai/usage?user_id={OTHER_ID}", headers=ADMIN).json()
    assert one_user["requests"] == 1 and one_user["tokens"]["total"] == 0


def test_audit_and_escalations_admin_only(client_factory):
    client, _ = client_factory()
    client.post("/ai/chat", json={"question": "Let me speak to a human, my phone is 9876543210"}, headers=auth())
    assert client.get("/ai/audit", headers=auth()).status_code == 403
    assert client.get("/ai/escalations", headers=auth()).status_code == 403

    audit = client.get("/ai/audit?limit=5", headers=ADMIN).json()
    assert audit["count"] == 1
    item = audit["items"][0]
    assert item["status"] == "escalated" and "[PHONE]" in item["question_masked"]
    assert "9876543210" not in str(audit)
    esc = client.get("/ai/escalations", headers=ADMIN).json()
    assert esc["count"] == 1 and esc["items"][0]["reason"] == "HUMAN_REQUESTED"
    filtered = client.get("/ai/audit?status=answered", headers=ADMIN).json()
    assert filtered["count"] == 0


def test_health_reports_dependencies(client_factory):
    client, _ = client_factory(ingest=False)
    body = client.get("/health").json()
    assert body["status"] == "ok"
    assert set(body["checks"]) == {"db", "qdrant", "llm_config", "broker"}
