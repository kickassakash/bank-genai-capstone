import datetime

import pytest

from conftest import INTERNAL, VALID_PROFILE, auth, make_token
from app.models import Customer

PROFILE_KEYS = {"customer_id", "user_id", "full_name", "email", "phone", "date_of_birth", "address",
                "kyc_status", "created_at", "updated_at"}


def _parse_ts(value: str) -> datetime.datetime:
    return datetime.datetime.fromisoformat(value.replace("Z", "+00:00"))


# ------------------------------------------------------------------ health
def test_health(client):
    resp = client.get("/health")
    assert resp.status_code == 200
    assert resp.json()["checks"] == {"db": "ok"}
    assert resp.json()["service"] == "customer-service"


# ------------------------------------------------------------------ create
def test_create_profile_contract_shape_and_normalisation(profile, user_id):
    assert set(profile) == PROFILE_KEYS
    assert profile["user_id"] == user_id
    assert profile["kyc_status"] == "PENDING"
    assert profile["email"] == "asha.kumar@example.com"
    assert profile["phone"] == "+919876543210"      # 10-digit Indian mobile normalised to E.164
    assert profile["date_of_birth"] == "1990-05-17"
    assert _parse_ts(profile["created_at"]).tzinfo is not None
    assert _parse_ts(profile["updated_at"]).tzinfo is not None


def test_create_minimal_profile(client, customer_headers):
    body = {"full_name": "  Ravi   O'Neil-Shah ", "email": "ravi@example.in", "phone": "+44 20 7946 0958"}
    resp = client.post("/customers", json=body, headers=customer_headers)
    assert resp.status_code == 201
    data = resp.json()
    assert data["full_name"] == "Ravi O'Neil-Shah"
    assert data["phone"] == "+442079460958"
    assert data["date_of_birth"] is None and data["address"] is None


def test_duplicate_profile_conflict(client, profile, customer_headers):
    resp = client.post("/customers", json=VALID_PROFILE, headers=customer_headers)
    assert resp.status_code == 409
    assert resp.json()["error"]["code"] == "PROFILE_EXISTS"


def test_create_requires_token(client):
    resp = client.post("/customers", json=VALID_PROFILE)
    assert resp.status_code == 401
    assert resp.json()["error"]["code"] == "UNAUTHORIZED"


def test_expired_token_rejected(client):
    resp = client.get("/customers/me", headers=auth(make_token(expires_in=-10)))
    assert resp.status_code == 401
    assert resp.json()["error"]["code"] == "TOKEN_EXPIRED"


def test_forged_token_rejected(client):
    token = make_token(secret="some-other-secret-that-is-at-least-32-chars")
    resp = client.get("/customers/me", headers=auth(token))
    assert resp.status_code == 401
    assert resp.json()["error"]["code"] == "INVALID_TOKEN"


@pytest.mark.parametrize("override", [
    {"full_name": "A"},                                   # too short
    {"full_name": "x" * 101},                             # too long
    {"full_name": "R2-D2"},                               # digits
    {"full_name": "<script>"},                            # symbols
    {"email": "not-an-email"},
    {"phone": "12345"},
    {"phone": "5123456789"},                              # Indian mobiles start with 6-9
    {"phone": "+0123456789"},
    {"date_of_birth": "2999-01-01"},                      # future
    {"date_of_birth": (datetime.date.today() - datetime.timedelta(days=365 * 10)).isoformat()},  # minor
    {"date_of_birth": "1850-01-01"},
    {"address": "x" * 301},
    {"kyc_status": "VERIFIED"},                           # cannot self-verify
    {"user_id": "someone-else"},                          # cannot choose owner
])
def test_create_validation_errors(client, customer_headers, override):
    body = {**VALID_PROFILE, **override}
    resp = client.post("/customers", json=body, headers=customer_headers)
    assert resp.status_code == 422, resp.text
    assert resp.json()["error"]["code"] == "VALIDATION_ERROR"


def test_validation_errors_do_not_echo_pii(client, customer_headers):
    body = {**VALID_PROFILE, "email": "secret.person@@example.com"}
    resp = client.post("/customers", json=body, headers=customer_headers)
    assert resp.status_code == 422
    assert "secret.person" not in resp.text


def test_create_does_not_log_contact_details(client, user_id, capsys, caplog):
    client.post("/customers", json=VALID_PROFILE, headers=auth(make_token(user_id)))
    logs = capsys.readouterr().out + caplog.text
    assert "customer profile created" in logs
    for secret in ("asha.kumar@example.com", "Asha.Kumar@Example.com", "9876543210", "Asha Kumar"):
        assert secret not in logs


# ------------------------------------------------------------------ get / patch me
def test_get_me(client, profile, customer_headers):
    resp = client.get("/customers/me", headers=customer_headers)
    assert resp.status_code == 200
    assert resp.json() == profile


def test_get_me_without_profile(client, customer_headers):
    resp = client.get("/customers/me", headers=customer_headers)
    assert resp.status_code == 404
    assert resp.json()["error"]["code"] == "PROFILE_NOT_FOUND"


def test_patch_me_updates_only_given_fields(client, profile, customer_headers):
    resp = client.patch("/customers/me", json={"phone": "+91 91234 56789", "address": "7 Park Street, Kolkata"},
                        headers=customer_headers)
    assert resp.status_code == 200
    data = resp.json()
    assert data["phone"] == "+919123456789"
    assert data["address"] == "7 Park Street, Kolkata"
    assert data["full_name"] == profile["full_name"] and data["email"] == profile["email"]
    assert _parse_ts(data["updated_at"]) >= _parse_ts(profile["updated_at"])


def test_patch_me_can_clear_optional_fields(client, profile, customer_headers):
    resp = client.patch("/customers/me", json={"address": None, "date_of_birth": None}, headers=customer_headers)
    assert resp.status_code == 200
    assert resp.json()["address"] is None and resp.json()["date_of_birth"] is None


@pytest.mark.parametrize("body", [
    {},                                  # nothing to update
    {"full_name": None},                 # required field cannot be nulled
    {"email": None},
    {"phone": "abc"},
    {"kyc_status": "VERIFIED"},          # KYC is admin-only
    {"customer_id": "x"},
])
def test_patch_me_validation(client, profile, customer_headers, body):
    resp = client.patch("/customers/me", json=body, headers=customer_headers)
    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "VALIDATION_ERROR"


def test_patch_me_without_profile(client, customer_headers):
    resp = client.patch("/customers/me", json={"phone": "9876543210"}, headers=customer_headers)
    assert resp.status_code == 404
    assert resp.json()["error"]["code"] == "PROFILE_NOT_FOUND"


def test_identity_change_resets_verified_kyc(client, profile, customer_headers, admin_headers):
    client.put(f"/customers/{profile['customer_id']}/kyc", json={"status": "VERIFIED"}, headers=admin_headers)
    # contact-detail change keeps verification
    resp = client.patch("/customers/me", json={"phone": "9123456789"}, headers=customer_headers)
    assert resp.json()["kyc_status"] == "VERIFIED"
    # re-sending the same name is not a change
    resp = client.patch("/customers/me", json={"full_name": "Asha Kumar"}, headers=customer_headers)
    assert resp.json()["kyc_status"] == "VERIFIED"
    # identity change requires re-verification
    resp = client.patch("/customers/me", json={"full_name": "Asha K Menon"}, headers=customer_headers)
    assert resp.json()["kyc_status"] == "PENDING"


# ------------------------------------------------------------------ admin
def test_admin_list_customers(client, admin_headers):
    for i in range(3):
        headers = auth(make_token(username=f"user{i}"))
        assert client.post("/customers", json=VALID_PROFILE, headers=headers).status_code == 201
    resp = client.get("/customers", headers=admin_headers)
    assert resp.status_code == 200
    body = resp.json()
    assert body["total"] == 3 and body["count"] == 3 and len(body["items"]) == 3
    assert set(body["items"][0]) == PROFILE_KEYS

    page = client.get("/customers?limit=2&offset=2", headers=admin_headers).json()
    assert page["count"] == 1 and page["total"] == 3 and page["limit"] == 2 and page["offset"] == 2


def test_admin_list_filter_by_kyc_status(client, profile, admin_headers):
    other = auth(make_token())
    client.post("/customers", json=VALID_PROFILE, headers=other)
    client.put(f"/customers/{profile['customer_id']}/kyc", json={"status": "VERIFIED"}, headers=admin_headers)
    body = client.get("/customers?kyc_status=VERIFIED", headers=admin_headers).json()
    assert body["total"] == 1 and body["items"][0]["customer_id"] == profile["customer_id"]
    assert client.get("/customers?kyc_status=BOGUS", headers=admin_headers).status_code == 422
    assert client.get("/customers?limit=0", headers=admin_headers).status_code == 422


def test_customer_cannot_list_customers(client, customer_headers):
    resp = client.get("/customers", headers=customer_headers)
    assert resp.status_code == 403
    assert resp.json()["error"]["code"] == "FORBIDDEN"


def test_admin_sets_kyc(client, profile, admin_headers, customer_headers):
    resp = client.put(f"/customers/{profile['customer_id']}/kyc", json={"status": "VERIFIED"},
                      headers=admin_headers)
    assert resp.status_code == 200
    assert resp.json()["kyc_status"] == "VERIFIED"
    assert client.get("/customers/me", headers=customer_headers).json()["kyc_status"] == "VERIFIED"
    resp = client.put(f"/customers/{profile['customer_id']}/kyc", json={"status": "REJECTED"},
                      headers=admin_headers)
    assert resp.json()["kyc_status"] == "REJECTED"


def test_admin_kyc_logs_audit_record(client, profile, admin_headers, capsys, caplog):
    client.put(f"/customers/{profile['customer_id']}/kyc", json={"status": "VERIFIED"}, headers=admin_headers)
    logs = capsys.readouterr().out + caplog.text
    assert "kyc status changed" in logs


def test_kyc_invalid_status(client, profile, admin_headers):
    resp = client.put(f"/customers/{profile['customer_id']}/kyc", json={"status": "APPROVED"},
                      headers=admin_headers)
    assert resp.status_code == 422


def test_kyc_unknown_customer(client, admin_headers):
    resp = client.put("/customers/does-not-exist/kyc", json={"status": "VERIFIED"}, headers=admin_headers)
    assert resp.status_code == 404
    assert resp.json()["error"]["code"] == "PROFILE_NOT_FOUND"


def test_customer_cannot_set_kyc(client, profile, customer_headers):
    resp = client.put(f"/customers/{profile['customer_id']}/kyc", json={"status": "VERIFIED"},
                      headers=customer_headers)
    assert resp.status_code == 403
    assert resp.json()["error"]["code"] == "FORBIDDEN"


# ------------------------------------------------------------------ internal
def test_internal_lookup_by_user(client, profile, user_id):
    resp = client.get(f"/internal/customers/by-user/{user_id}", headers=INTERNAL)
    assert resp.status_code == 200
    assert resp.json() == profile


def test_internal_lookup_unknown_user(client):
    resp = client.get("/internal/customers/by-user/nobody", headers=INTERNAL)
    assert resp.status_code == 404
    assert resp.json()["error"]["code"] == "PROFILE_NOT_FOUND"


@pytest.mark.parametrize("headers", [{}, {"X-Internal-Token": "wrong-token"}])
def test_internal_lookup_requires_internal_token(client, profile, user_id, headers):
    resp = client.get(f"/internal/customers/by-user/{user_id}", headers=headers)
    assert resp.status_code == 403
    assert resp.json()["error"]["code"] == "INTERNAL_ONLY"


def test_internal_lookup_rejects_user_jwt(client, profile, user_id, customer_headers):
    resp = client.get(f"/internal/customers/by-user/{user_id}", headers=customer_headers)
    assert resp.status_code == 403


# ------------------------------------------------------------------ persistence detail
def test_one_profile_per_user_enforced_by_db(client, profile, user_id):
    from sqlalchemy.exc import IntegrityError
    with client.app.state.session_factory() as db:
        db.add(Customer(user_id=user_id, full_name="Dup", email="d@example.com", phone="+919999999999"))
        with pytest.raises(IntegrityError):
            db.commit()
