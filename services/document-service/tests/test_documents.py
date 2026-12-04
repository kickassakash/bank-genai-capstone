import hashlib
import logging

import pytest

from conftest import INTERNAL, PDF_BYTES, make_docx_bytes


def upload(client, headers, filename="policy.pdf", data=PDF_BYTES, ctype="application/pdf", name=None):
    form = {"name": name} if name is not None else None
    return client.post("/documents", headers=headers, files={"file": (filename, data, ctype)}, data=form)


# ------------------------------------------------------------------------------ upload
def test_upload_pdf_returns_contract_shape(client, admin_headers, fake_service):
    r = upload(client, admin_headers, "savings-account-terms.pdf")
    assert r.status_code == 201, r.text
    body = r.json()
    assert set(body) == {"name", "blob_path", "size", "content_type", "etag", "sha256", "uploaded_by", "uploaded_at"}
    assert body["name"] == "savings-account-terms.pdf"
    assert body["blob_path"] == "bank-policies/savings-account-terms.pdf"
    assert body["size"] == len(PDF_BYTES)
    assert body["content_type"] == "application/pdf"
    assert body["sha256"] == hashlib.sha256(PDF_BYTES).hexdigest()
    assert body["uploaded_by"] == "admin"
    assert body["etag"] and '"' not in body["etag"]
    assert body["uploaded_at"].endswith("Z")
    stored = fake_service.blobs["savings-account-terms.pdf"]
    assert stored["data"] == PDF_BYTES
    assert stored["metadata"]["sha256"] == body["sha256"]
    assert stored["metadata"]["uploaded_by"] == "admin"
    assert stored["metadata"]["original_name"] == "savings-account-terms.pdf"
    assert "x-correlation-id" in r.headers


def test_upload_publishes_event_with_correlation_id(client, admin_headers, publisher):
    r = client.post("/documents", headers={**admin_headers, "X-Correlation-ID": "corr-123"},
                    files={"file": ("a.txt", b"hello", "text/plain")})
    assert r.status_code == 201
    assert len(publisher.events) == 1
    ev = publisher.events[0]
    assert ev["event_type"] == "document.uploaded"
    assert ev["source"] == "document-service"
    assert ev["correlation_id"] == "corr-123"
    assert ev["data"] == {"name": "a.txt", "blob_path": "bank-policies/a.txt", "size": 5,
                          "etag": r.json()["etag"], "uploaded_by": "admin"}


def test_upload_succeeds_when_broker_is_down(client, admin_headers, publisher):
    publisher.fail = True
    assert upload(client, admin_headers).status_code == 201


def test_overwrite_same_name_changes_etag(client, admin_headers):
    first = upload(client, admin_headers).json()
    second = upload(client, admin_headers, data=PDF_BYTES + b"% v2\n").json()
    assert first["etag"] != second["etag"]
    assert client.get("/documents", headers=admin_headers).json()["count"] == 1


def test_form_name_inherits_extension(client, admin_headers):
    r = upload(client, admin_headers, "local file.pdf", name="loan-policy")
    assert r.status_code == 201
    assert r.json()["name"] == "loan-policy.pdf"


def test_docx_and_markdown_accepted(client, admin_headers):
    r = upload(client, admin_headers, "fees.docx", make_docx_bytes(), "application/octet-stream")
    assert r.status_code == 201, r.text
    assert r.json()["content_type"].startswith("application/vnd.openxmlformats")
    r = upload(client, admin_headers, "notes.md", "# Kestrel ₹ policy\n".encode(), "text/markdown")
    assert r.status_code == 201
    assert r.json()["content_type"].startswith("text/markdown")


@pytest.mark.parametrize("filename,data", [
    ("malware.exe", b"MZ\x90\x00"),
    ("fake.pdf", b"MZ\x90\x00 not a pdf"),
    ("fake.docx", b"%PDF-1.4 not a zip"),
    ("archive.docx", None),  # a zip without word/document.xml
    ("binary.txt", b"abc\x00def"),
    ("latin1.md", "café".encode("latin-1")),
])
def test_unsupported_types_rejected(client, admin_headers, filename, data, fake_service):
    if data is None:
        import io
        import zipfile
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("readme.txt", "x")
        data = buf.getvalue()
    r = upload(client, admin_headers, filename, data, "application/octet-stream")
    assert r.status_code == 415
    assert r.json()["error"]["code"] == "UNSUPPORTED_FILE_TYPE"
    assert fake_service.blobs == {}


def test_extension_mismatch_rejected(client, admin_headers):
    r = upload(client, admin_headers, "terms.pdf", name="terms.txt")
    assert r.status_code == 415


@pytest.mark.parametrize("name", ["bad name.pdf", "../etc/passwd.pdf", ".hidden.pdf", "x" * 121 + ".pdf", "a/b.pdf"])
def test_invalid_names_rejected(client, admin_headers, name):
    r = upload(client, admin_headers, "ok.pdf", name=name)
    assert r.status_code == 400
    assert r.json()["error"]["code"] == "INVALID_DOCUMENT_NAME"


def test_empty_file_rejected(client, admin_headers):
    r = upload(client, admin_headers, "empty.txt", b"", "text/plain")
    assert r.status_code == 400
    assert r.json()["error"]["code"] == "EMPTY_FILE"


def test_file_too_large_after_parsing(client, admin_headers, fake_service):
    data = PDF_BYTES + b"0" * (1024 * 1024)  # just over the 1 MB test limit, under the header allowance
    r = upload(client, admin_headers, "big.pdf", data)
    assert r.status_code == 413
    assert r.json()["error"]["code"] == "FILE_TOO_LARGE"
    assert fake_service.blobs == {}


def test_file_too_large_rejected_from_content_length(client, admin_headers):
    data = PDF_BYTES + b"0" * (2 * 1024 * 1024)
    r = client.post("/documents", headers={**admin_headers, "X-Correlation-ID": "big-1"},
                    files={"file": ("big.pdf", data, "application/pdf")})
    assert r.status_code == 413
    body = r.json()["error"]
    assert body["code"] == "FILE_TOO_LARGE" and body["correlation_id"] == "big-1"
    assert r.headers["x-correlation-id"] == "big-1"


# ------------------------------------------------------------------------------ auth
def test_customer_forbidden(client, customer_headers):
    assert upload(client, customer_headers).status_code == 403
    r = client.get("/documents", headers=customer_headers)
    assert r.status_code == 403 and r.json()["error"]["code"] == "FORBIDDEN"


def test_missing_token_unauthorized(client):
    r = client.get("/documents")
    assert r.status_code == 401 and r.json()["error"]["code"] == "UNAUTHORIZED"


# ------------------------------------------------------------------------------ list / read / delete
def test_list_metadata_and_download(client, admin_headers):
    up = upload(client, admin_headers, "card-dispute-procedure.txt", b"Dispute window: 60 days.", "text/plain").json()
    upload(client, admin_headers, "a-first.pdf")

    listing = client.get("/documents", headers=admin_headers).json()
    assert listing["container"] == "bank-policies"
    assert listing["count"] == 2
    assert [i["name"] for i in listing["items"]] == ["a-first.pdf", "card-dispute-procedure.txt"]
    assert listing["items"][1] == up

    meta = client.get("/documents/card-dispute-procedure.txt/metadata", headers=admin_headers).json()
    assert meta["sha256"] == up["sha256"] and meta["etag"] == up["etag"]
    assert meta["original_name"] == "card-dispute-procedure.txt" and meta["last_modified"]

    r = client.get("/documents/card-dispute-procedure.txt", headers=admin_headers)
    assert r.status_code == 200
    assert r.content == b"Dispute window: 60 days."
    assert r.headers["content-disposition"] == 'attachment; filename="card-dispute-procedure.txt"'
    assert r.headers["content-type"].startswith("text/plain")
    assert r.headers["etag"] == f'"{up["etag"]}"'


def test_unknown_document_404(client, admin_headers):
    for path in ("/documents/nope.pdf", "/documents/nope.pdf/metadata"):
        r = client.get(path, headers=admin_headers)
        assert r.status_code == 404 and r.json()["error"]["code"] == "DOCUMENT_NOT_FOUND"
    r = client.delete("/documents/nope.pdf", headers=admin_headers)
    assert r.status_code == 404


def test_invalid_name_in_path(client, admin_headers):
    r = client.get("/documents/bad%20name.pdf", headers=admin_headers)
    assert r.status_code == 400 and r.json()["error"]["code"] == "INVALID_DOCUMENT_NAME"


def test_delete_publishes_event(client, admin_headers, publisher):
    up = upload(client, admin_headers, "old.pdf").json()
    r = client.delete("/documents/old.pdf", headers=admin_headers)
    assert r.status_code == 204 and r.content == b""
    assert client.get("/documents/old.pdf/metadata", headers=admin_headers).status_code == 404
    ev = publisher.events[-1]
    assert ev["event_type"] == "document.deleted"
    assert ev["data"]["name"] == "old.pdf" and ev["data"]["etag"] == up["etag"]
    assert ev["data"]["deleted_by"] == "admin"


# ------------------------------------------------------------------------------ internal API
def test_internal_requires_token(client, admin_headers):
    r = client.get("/internal/documents", headers=admin_headers)
    assert r.status_code == 403 and r.json()["error"]["code"] == "INTERNAL_ONLY"
    r = client.get("/internal/documents", headers={"X-Internal-Token": "wrong"})
    assert r.status_code == 403


def test_internal_list_and_content(client, admin_headers):
    up = upload(client, admin_headers, "fees.docx", make_docx_bytes()).json()
    listing = client.get("/internal/documents", headers=INTERNAL).json()
    assert listing["count"] == 1
    item = listing["items"][0]
    assert item["etag"] == up["etag"] and item["sha256"] == up["sha256"]
    assert item["last_modified"] and item["size"] == up["size"]
    assert item["content_type"] == up["content_type"]

    r = client.get("/internal/documents/fees.docx/content", headers=INTERNAL)
    assert r.status_code == 200
    assert r.content == make_docx_bytes()
    assert r.headers["etag"] == f'"{up["etag"]}"'
    assert r.headers["content-type"] == up["content_type"]
    assert r.headers["x-blob-last-modified"] == item["last_modified"]
    assert r.headers["x-content-sha256"] == up["sha256"]

    r = client.get("/internal/documents/missing.pdf/content", headers=INTERNAL)
    assert r.status_code == 404 and r.json()["error"]["code"] == "DOCUMENT_NOT_FOUND"


def test_blob_without_metadata_listed(client, fake_service):
    import datetime
    fake_service.blobs["external.txt"] = {"data": b"x", "etag": '"0xABC"', "metadata": {},
                                          "last_modified": datetime.datetime(2026, 1, 2, tzinfo=datetime.timezone.utc),
                                          "content_type": None}
    item = client.get("/internal/documents", headers=INTERNAL).json()["items"][0]
    assert item["sha256"] is None and item["uploaded_at"] == "2026-01-02T00:00:00Z"
    r = client.get("/internal/documents/external.txt/content", headers=INTERNAL)
    assert r.headers["content-type"].startswith("text/plain")


# ------------------------------------------------------------------------------ failures, logging, health
def test_storage_failure_maps_to_502_without_leaking_secrets(client, admin_headers, fake_service, caplog):
    fake_service.fail = True
    with caplog.at_level(logging.WARNING):
        r = upload(client, admin_headers)
    assert r.status_code == 502
    assert r.json()["error"]["code"] == "BLOB_STORAGE_ERROR"
    assert "c2VjcmV0" not in r.text and "AccountKey" not in r.text
    logged = " ".join(str(getattr(rec, "fields", "")) + rec.getMessage() for rec in caplog.records)
    assert "c2VjcmV0" not in logged and "abcdef" not in logged


def test_missing_container_maps_to_502(client, admin_headers, fake_service):
    fake_service.container_exists = False
    r = client.get("/documents", headers=admin_headers)
    assert r.status_code == 502 and r.json()["error"]["code"] == "BLOB_STORAGE_ERROR"


def test_blob_operations_are_logged(client, admin_headers, caplog):
    with caplog.at_level(logging.INFO, logger="blob"):
        upload(client, admin_headers, "x.pdf")
        client.get("/internal/documents/x.pdf/content", headers=INTERNAL)
    ops = [getattr(rec, "fields", {}) for rec in caplog.records if rec.name == "blob"]
    up = next(f for f in ops if f.get("operation") == "upload")
    assert up["blob"] == "x.pdf" and up["size"] == len(PDF_BYTES) and up["etag"]
    down = next(f for f in ops if f.get("operation") == "download")
    assert down["purpose"] == "ingestion" and down["blob"] == "x.pdf"


def test_container_created_at_startup_and_health_ok(client, fake_service):
    assert fake_service.container_exists
    r = client.get("/health")
    assert r.status_code == 200
    assert r.json()["checks"]["blob"] == "ok"


def test_health_degraded_when_blob_unreachable(client, fake_service):
    from app.main import app
    fake_service.fail = True
    app.state.health_checks["blob"].invalidate()
    r = client.get("/health")
    assert r.status_code == 503
    assert r.json()["checks"]["blob"].startswith("error: blob storage unreachable")
    assert "c2VjcmV0" not in r.text


def test_startup_survives_unreachable_storage(fake_service):
    from fastapi.testclient import TestClient

    from app.main import app
    fake_service.fail = True
    with TestClient(app) as c:
        assert c.get("/health").status_code == 503
        fake_service.fail = False
        app.state.health_checks["blob"].invalidate()
        # The initializer keeps retrying in the background; health recovers once storage is back.
        assert not app.state.store.container_ready
