"""Ingestion: metadata, deterministic ids, duplicate-free re-ingestion, updates, deletions, experiments."""
import uuid

import pytest
from sqlalchemy import select

from app.common.errors import APIError
from app.models import IngestionState
from app.rag.ingest import point_id
from tests.conftest import rate_limit_error


def _points(ctx, collection="bank_policies"):
    points, _ = ctx.store.client.scroll(collection, limit=1000, with_payload=True)
    return points


def test_first_ingestion_indexes_all_documents_with_metadata(make_ctx, docstore):
    ctx = make_ctx()
    report = ctx.ingestion.run(triggered_by="test")
    assert report["totals"]["ingested"] == 2 and report["totals"]["failed"] == 0
    assert report["usage"]["embedding_tokens"] > 0 and report["usage"]["estimated_cost_usd"] > 0

    points = _points(ctx)
    assert len(points) == report["totals"]["chunks_upserted"] == report["points_in_collection"]
    payload = next(p.payload for p in points if p.payload["document"] == "fees-and-charges.txt" and p.payload["page"] == 2)
    for key in ("document", "blob_path", "page", "chunk_id", "chunk_index", "text", "token_count", "etag", "sha256",
                "last_modified", "uploaded_at", "page_basis", "chunk_size", "chunk_overlap", "embedding_deployment"):
        assert key in payload, key
    assert "NEFT" in payload["text"] and "ATM" not in payload["text"]  # page 2 only (form feed)
    assert payload["page_basis"] == "form_feed"
    sha = docstore.docs["fees-and-charges.txt"]["sha256"]
    assert payload["chunk_id"] == point_id("fees-and-charges.txt", payload["chunk_index"], sha)
    assert uuid.UUID(payload["chunk_id"])  # deterministic uuid5

    states = ctx.ingestion.states()
    assert {s["document"] for s in states} == {"fees-and-charges.txt", "savings-account.txt"}
    assert all(s["sha256"] and s["etag"] and s["chunk_count"] > 0 for s in states)


def test_reingestion_skips_unchanged_documents_without_embedding(make_ctx, docstore, fake_llm):
    ctx = make_ctx()
    ctx.ingestion.run()
    count_before, embeds_before = len(_points(ctx)), len(fake_llm.embed_calls)

    report = ctx.ingestion.run()
    assert report["totals"]["skipped"] == 2 and report["totals"]["ingested"] == 0
    assert len(_points(ctx)) == count_before  # no duplicates
    assert len(fake_llm.embed_calls) == embeds_before  # no embedding cost
    assert docstore.fetches.count("fees-and-charges.txt") == 1  # not even downloaded again


def test_skip_uses_downloaded_sha_when_listing_has_no_hash(make_ctx, docstore, fake_llm):
    docstore.put("plain.txt", b"Locker rent is INR 2000 per year.", include_sha=False)
    ctx = make_ctx()
    ctx.ingestion.run()
    docstore.docs["plain.txt"]["etag"] = '"0xNEWETAG"'  # same bytes re-uploaded -> new etag
    embeds = len(fake_llm.embed_calls)
    report = ctx.ingestion.run(names=["plain.txt"])
    assert report["documents"][0]["action"] == "skipped" and report["documents"][0]["reason"] == "unchanged content"
    assert len(fake_llm.embed_calls) == embeds


def test_changed_document_replaces_old_points(make_ctx, docstore):
    ctx = make_ctx()
    ctx.ingestion.run()
    old_ids = {p.id for p in _points(ctx) if p.payload["document"] == "savings-account.txt"}

    docstore.put("savings-account.txt", b"Savings account minimum balance is now INR 10,000 per month.")
    report = ctx.ingestion.run()
    actions = {d["document"]: d["action"] for d in report["documents"]}
    assert actions == {"fees-and-charges.txt": "skipped", "savings-account.txt": "updated"}

    current = [p for p in _points(ctx) if p.payload["document"] == "savings-account.txt"]
    assert {p.id for p in current}.isdisjoint(old_ids)  # old version fully removed
    assert all("10,000" in p.payload["text"] for p in current)
    assert ctx.ingestion.states()[1]["sha256"] == docstore.docs["savings-account.txt"]["sha256"]


def test_document_deleted_from_blob_is_removed(make_ctx, docstore):
    ctx = make_ctx()
    ctx.ingestion.run()
    del docstore.docs["savings-account.txt"]
    report = ctx.ingestion.run()
    assert {"document": "savings-account.txt", "action": "removed", "chunks": 0} in report["documents"]
    assert {p.payload["document"] for p in _points(ctx)} == {"fees-and-charges.txt"}
    assert [s["document"] for s in ctx.ingestion.states()] == ["fees-and-charges.txt"]


def test_force_reembeds_with_same_ids(make_ctx, fake_llm):
    ctx = make_ctx()
    ctx.ingestion.run()
    ids = {p.id for p in _points(ctx)}
    embeds = len(fake_llm.embed_calls)
    report = ctx.ingestion.run(force=True)
    assert report["totals"]["updated"] == 2
    assert {p.id for p in _points(ctx)} == ids  # deterministic ids => idempotent upsert
    assert len(fake_llm.embed_calls) > embeds


def test_alternative_collection_for_experiment_e3(make_ctx):
    ctx = make_ctx()
    ctx.ingestion.run()
    default_count = len(_points(ctx))
    report = ctx.ingestion.run(collection="bank_policies_cs300", chunk_size=60, chunk_overlap=10, force=True)
    assert report["collection"] == "bank_policies_cs300" and report["chunk_size"] == 60
    assert len(_points(ctx)) == default_count  # default collection untouched
    assert all(p.payload["chunk_size"] == 60 for p in _points(ctx, "bank_policies_cs300"))
    assert {s["collection"] for s in ctx.ingestion.states()} == {"bank_policies", "bank_policies_cs300"}


def test_changing_chunk_params_reingests(make_ctx):
    ctx = make_ctx()
    ctx.ingestion.run()
    report = ctx.ingestion.run(chunk_size=50, chunk_overlap=5)
    assert report["totals"]["updated"] == 2


def test_names_filter_and_unknown_document(make_ctx):
    ctx = make_ctx()
    report = ctx.ingestion.run(names=["savings-account.txt", "missing.pdf"])
    actions = {d["document"]: d["action"] for d in report["documents"]}
    assert actions == {"savings-account.txt": "ingested", "missing.pdf": "failed"}


def test_failed_embedding_keeps_previous_version(make_ctx, docstore, fake_llm):
    ctx = make_ctx(llm_max_retries=0)
    ctx.ingestion.run()
    before = {p.id for p in _points(ctx) if p.payload["document"] == "savings-account.txt"}
    docstore.put("savings-account.txt", b"Changed text about savings balance.")
    fake_llm.embed_errors = [rate_limit_error("1")]
    report = ctx.ingestion.run(names=["savings-account.txt"])
    assert report["documents"][0]["action"] == "failed"
    assert {p.id for p in _points(ctx) if p.payload["document"] == "savings-account.txt"} == before


def test_unsupported_and_empty_documents_fail_gracefully(make_ctx, docstore):
    docstore.put("logo.png", b"\x89PNG")
    docstore.put("empty.txt", b"   ")
    ctx = make_ctx()
    report = ctx.ingestion.run()
    actions = {d["document"]: d["action"] for d in report["documents"]}
    assert actions["logo.png"] == "failed" and actions["empty.txt"] == "failed"
    assert actions["fees-and-charges.txt"] == "ingested"


def test_invalid_parameters_and_concurrent_runs(make_ctx):
    ctx = make_ctx()
    with pytest.raises(APIError) as exc:
        ctx.ingestion.run(chunk_size=50, chunk_overlap=50)
    assert exc.value.code == "INVALID_CHUNKING"
    with pytest.raises(APIError) as exc:
        ctx.ingestion.run(collection="bad name!")
    assert exc.value.code == "INVALID_COLLECTION"
    ctx.ingestion._lock.acquire()
    try:
        with pytest.raises(APIError) as exc:
            ctx.ingestion.run()
        assert exc.value.status_code == 409 and exc.value.code == "INGESTION_IN_PROGRESS"
    finally:
        ctx.ingestion._lock.release()


def test_remove_document_via_event_handler(make_ctx):
    from app.document_events import make_handler

    ctx = make_ctx()
    handler = make_handler(ctx.ingestion)
    handler({"event_type": "document.uploaded", "data": {"name": "savings-account.txt"}})
    assert {p.payload["document"] for p in _points(ctx)} == {"savings-account.txt"}
    handler({"event_type": "document.deleted", "data": {"name": "savings-account.txt"}})
    assert _points(ctx) == []
    with ctx.session_factory() as db:
        assert db.scalars(select(IngestionState)).all() == []
