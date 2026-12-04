from app.common.errors import APIError

from .conftest import INTERNAL, auth


def test_open_account_requires_profile(client):
    resp = client.post("/accounts", json={"account_type": "SAVINGS"}, headers=auth("u-noprofile"))
    assert resp.status_code == 400
    assert resp.json()["error"]["code"] == "PROFILE_REQUIRED"


def test_open_account_requires_token(client):
    resp = client.post("/accounts", json={"account_type": "SAVINGS"})
    assert resp.status_code == 401


def test_open_account_shape_and_sequence(client, customers):
    customers.add("u1")
    first = client.post("/accounts", json={"account_type": "SAVINGS"}, headers=auth("u1"))
    second = client.post("/accounts", json={"account_type": "CURRENT"}, headers=auth("u1"))
    assert first.status_code == 201 and second.status_code == 201
    body = first.json()
    assert body["account_number"] == "KB10000001"
    assert second.json()["account_number"] == "KB10000002"
    assert body["balance"] == "0.00"
    assert body["status"] == "ACTIVE"
    assert body["currency"] == "INR"
    assert body["customer_id"] == "cust-u1"
    assert body["owner_user_id"] == "u1"
    assert body["created_at"].endswith("Z")
    assert set(body) == {"account_number", "account_type", "currency", "balance", "status",
                         "customer_id", "owner_user_id", "created_at"}


def test_open_account_invalid_type(client, customers):
    customers.add("u1")
    resp = client.post("/accounts", json={"account_type": "GOLD"}, headers=auth("u1"))
    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "VALIDATION_ERROR"


def test_customer_service_down_propagates(client, customers):
    customers.error = APIError(503, "DOWNSTREAM_UNAVAILABLE", "customer-service is unavailable")
    resp = client.post("/accounts", json={"account_type": "SAVINGS"}, headers=auth("u1"))
    assert resp.status_code == 503
    assert resp.json()["error"]["code"] == "DOWNSTREAM_UNAVAILABLE"


def test_list_accounts_own_only_admin_all(client, open_account):
    a1 = open_account("alice")
    b1 = open_account("bob")
    mine = client.get("/accounts", headers=auth("alice")).json()
    assert [a["account_number"] for a in mine] == [a1]
    everything = client.get("/accounts", headers=auth("admin-1", "ADMIN")).json()
    assert {a["account_number"] for a in everything} == {a1, b1}


def test_get_account_owner_admin_forbidden_notfound(client, open_account):
    a1 = open_account("alice", balance="250.50")
    own = client.get(f"/accounts/{a1}", headers=auth("alice"))
    assert own.status_code == 200 and own.json()["balance"] == "250.50"
    assert client.get(f"/accounts/{a1}", headers=auth("admin-1", "ADMIN")).status_code == 200

    other = client.get(f"/accounts/{a1}", headers=auth("mallory"))
    assert other.status_code == 403
    assert other.json()["error"]["code"] == "FORBIDDEN"

    missing = client.get("/accounts/KB99999999", headers=auth("alice"))
    assert missing.status_code == 404
    assert missing.json()["error"]["code"] == "ACCOUNT_NOT_FOUND"


def test_internal_endpoints_require_token(client, open_account):
    a1 = open_account("alice")
    assert client.get(f"/internal/accounts/{a1}").status_code == 403
    assert client.get(f"/internal/accounts/{a1}", headers={"X-Internal-Token": "wrong"}).status_code == 403
    ok = client.get(f"/internal/accounts/{a1}", headers=INTERNAL)
    assert ok.status_code == 200 and ok.json()["owner_user_id"] == "alice"
    assert client.get("/internal/accounts/KB12345678", headers=INTERNAL).json()["error"]["code"] == "ACCOUNT_NOT_FOUND"


def test_internal_list_by_owner(client, open_account):
    a1 = open_account("alice")
    a2 = open_account("alice")
    open_account("bob")
    resp = client.get("/internal/accounts", params={"owner_user_id": "alice"}, headers=INTERNAL)
    assert resp.status_code == 200
    assert [a["account_number"] for a in resp.json()] == [a1, a2]


def test_admin_status_change_and_close_rules(client, open_account):
    a1 = open_account("alice", balance="10.00")
    assert client.put(f"/accounts/{a1}/status", json={"status": "FROZEN"}, headers=auth("alice")).status_code == 403
    frozen = client.put(f"/accounts/{a1}/status", json={"status": "FROZEN"}, headers=auth("adm", "ADMIN"))
    assert frozen.status_code == 200 and frozen.json()["status"] == "FROZEN"
    close = client.put(f"/accounts/{a1}/status", json={"status": "CLOSED"}, headers=auth("adm", "ADMIN"))
    assert close.status_code == 409 and close.json()["error"]["code"] == "ACCOUNT_BALANCE_NOT_ZERO"


def test_health(client):
    resp = client.get("/health")
    assert resp.status_code == 200
    assert resp.json()["checks"]["db"] == "ok"
