"""Function calling: get_recent_transactions with ownership enforcement (double-checked)."""
import json

from tests.conftest import CUSTOMER_ID, OTHER_ID, answer_json, auth, chat_response


def _tool(args=None, call_id="call_1"):
    return chat_response(tool_calls=[{"id": call_id, "name": "get_recent_transactions", "arguments": args or {}}])


def _tool_messages(call):
    return [m for m in call["messages"] if m.get("role") == "tool"]


def test_explain_uses_primary_account_and_minimises_data(client_factory, fake_llm):
    client, ctx = client_factory(ingest=False)
    fake_llm.script(_tool({"limit": 3}),
                    chat_response(answer_json("You received a salary of INR 7,000, withdrew INR 500 at an ATM and "
                                              "sent INR 1,500 rent to KB****0002. Your balance is INR 5,000.", [], 0.95)))
    resp = client.post("/ai/explain-transactions", json={"limit": 3}, headers=auth())
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["status"] == "answered" and body["prompt_version"] == "explain_transactions@v1"
    assert body["tool_calls"] == [{"name": "get_recent_transactions",
                                   "arguments": {"account_id": "KB10000001", "limit": 3,
                                                 "defaulted_to_primary_account": True},
                                   "authorized": True, "rows": 3, "error": None}]
    assert body["usage"]["llm_calls"] == 2

    first, second = fake_llm.chat_calls
    assert first["tool_choice"] == "required" and first["tools"][0]["function"]["name"] == "get_recent_transactions"
    tool_payload = json.loads(_tool_messages(second)[0]["content"])
    assert tool_payload["account_number"] == "KB10000001" and tool_payload["count"] == 3
    assert tool_payload["transactions"][0]["counterparty"] == "KB****0002"  # counterparty masked
    assert "9876543210" not in json.dumps(tool_payload)  # PII in descriptions masked

    # the statement was fetched with the CALLER's JWT (transaction-service enforces ownership again)
    txn_client = ctx.assistant.tools.statements.client
    path, kwargs = txn_client.calls[-1]
    assert path == "/accounts/KB10000001/statement" and kwargs["params"] == {"limit": 3}
    assert kwargs["token"] == resp.request.headers["authorization"].split()[1]


def test_chat_routes_transaction_intent_to_tool_flow(client_factory, fake_llm):
    client, _ = client_factory(ingest=False)
    fake_llm.script(_tool({"account_id": "KB10000001", "limit": 2}),
                    chat_response(answer_json("Two transactions...", [], 0.9)))
    body = client.post("/ai/chat", json={"question": "Explain my last 2 transactions on KB10000001"},
                       headers=auth()).json()
    assert body["status"] == "answered" and body["tool_calls"][0]["rows"] == 2
    user_msg = fake_llm.chat_calls[0]["messages"][-1]["content"]
    assert "Number of transactions requested: 2" in user_msg and "KB10000001" in user_msg


def test_tool_denies_account_not_owned_by_caller(client_factory, fake_llm):
    client, ctx = client_factory(ingest=False)
    # The model (e.g. manipulated by the user) asks for someone else's account.
    fake_llm.script(_tool({"account_id": "KB10000002", "limit": 3}),
                    chat_response(answer_json("I can only access accounts that belong to you.", [], 0.9)))
    body = client.post("/ai/explain-transactions", json={"limit": 3}, headers=auth()).json()
    assert body["status"] == "refused" and body["guardrails"]["outcome"] == "REFUSED_DATA_ACCESS"
    assert body["tool_calls"][0]["authorized"] is False and body["tool_calls"][0]["error"] == "FORBIDDEN"
    assert json.loads(_tool_messages(fake_llm.chat_calls[1])[0]["content"]) == {
        "error": "FORBIDDEN: account not owned by the caller"}
    assert ctx.assistant.tools.statements.client.calls == []  # data never fetched


def test_unknown_account_is_indistinguishable_from_foreign(client_factory, fake_llm):
    client, _ = client_factory(ingest=False)
    fake_llm.script(_tool({"account_id": "KB19999999"}), chat_response(answer_json("Not yours.", [], 0.9)))
    body = client.post("/ai/explain-transactions", json={}, headers=auth()).json()
    assert body["tool_calls"][0]["error"] == "FORBIDDEN"


def test_request_for_foreign_account_refused_before_model(client_factory, fake_llm):
    client, _ = client_factory(ingest=False)
    body = client.post("/ai/explain-transactions", json={"account_number": "KB10000002"}, headers=auth()).json()
    assert body["status"] == "refused" and body["guardrails"]["outcome"] == "REFUSED_DATA_ACCESS"
    assert fake_llm.chat_calls == []


def test_owner_of_other_account_can_use_it(client_factory, fake_llm):
    client, _ = client_factory(ingest=False)
    fake_llm.script(_tool({"account_id": "KB10000002"}), chat_response(answer_json("Your transactions...", [], 0.9)))
    body = client.post("/ai/explain-transactions", json={"account_number": "KB10000002"},
                       headers=auth(OTHER_ID, "CUSTOMER", "bob")).json()
    assert body["status"] == "answered" and body["tool_calls"][0]["authorized"] is True


def test_tool_rounds_are_capped(client_factory, fake_llm):
    client, _ = client_factory(ingest=False, max_tool_rounds=3)
    fake_llm.script(_tool({"limit": 1}, "c1"), _tool({"limit": 1}, "c2"), _tool({"limit": 1}, "c3"),
                    chat_response(answer_json("Summary.", [], 0.9)))
    body = client.post("/ai/explain-transactions", json={"limit": 1}, headers=auth()).json()
    assert body["status"] == "answered" and len(body["tool_calls"]) == 3
    assert [c.get("tool_choice") for c in fake_llm.chat_calls] == ["required", "auto", "auto", "none"]


def test_answer_leaking_full_foreign_account_is_redacted(client_factory, fake_llm):
    client, _ = client_factory(ingest=False)
    fake_llm.script(_tool({"limit": 3}), chat_response(answer_json("You paid KB10000002 INR 1,500 from KB10000001.",
                                                                    [], 0.9)))
    body = client.post("/ai/explain-transactions", json={}, headers=auth()).json()
    assert "KB10000002" not in body["answer"] and "KB10000001" in body["answer"]
    assert body["guardrails"]["outcome"] == "OUTPUT_REDACTED"


def test_downstream_failure_gives_graceful_message(client_factory, fake_llm):
    client, ctx = client_factory(ingest=False)
    ctx.assistant.tools.statements.client.routes.clear()  # transaction-service returns 404 for everything
    fake_llm.script(_tool({"limit": 3}), chat_response(answer_json("Sorry, could not retrieve.", [], 0.5)))
    body = client.post("/ai/explain-transactions", json={}, headers=auth()).json()
    assert body["status"] == "not_found" and "couldn't retrieve" in body["answer"]
    assert body["tool_calls"][0]["error"] == "UPSTREAM_ERROR"


def test_customer_without_accounts(client_factory, fake_llm):
    client, _ = client_factory(ingest=False)
    fake_llm.script(_tool({}), chat_response(answer_json("No accounts.", [], 0.9)))
    body = client.post("/ai/explain-transactions", json={},
                       headers=auth("33333333-3333-3333-3333-333333333333", "CUSTOMER", "carol")).json()
    assert body["status"] == "not_found" and "don't have any Kestrel Bank accounts" in body["answer"]


def test_limit_validation(client_factory):
    client, _ = client_factory(ingest=False)
    assert client.post("/ai/explain-transactions", json={"limit": 21}, headers=auth()).status_code == 422
    assert client.post("/ai/explain-transactions", json={"account_number": "123"}, headers=auth()).status_code == 422
    assert CUSTOMER_ID  # fixture constant used by fakes
