"""Document ingestion: document-service (Blob) -> extract per page -> chunk -> embed -> Qdrant.

Re-ingestion is idempotent and duplicate-free:
* Point ids are deterministic: ``uuid5(blob_path | chunk_index | sha256)``.
* ``ingestion_state`` stores (collection, document, etag, sha256, chunk params, chunk_count...).
  - unchanged document (same sha256/etag and chunk params) -> skipped, no embedding cost
  - changed document -> embed new chunks FIRST, then delete the document's old points and upsert
    (a failure while embedding leaves the previous version searchable)
  - document deleted from Blob -> its points and state row are removed
* ``force=true`` re-embeds everything; ``names`` restricts the run to some documents;
  ``collection``/``chunk_size``/``chunk_overlap`` build an alternative collection (experiment E3)
  without touching the default one.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import logging
import threading
import time
import uuid
from typing import Protocol

from qdrant_client import models
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.common.errors import APIError
from app.common.logging import log_fields
from app.config import Settings
from app.llm.client import LLMClient
from app.llm.usage import UsageLedger
from app.models import IngestionState
from app.rag.chunker import Tokenizer, chunk_pages
from app.rag.extract import SUPPORTED_EXTENSIONS, UnsupportedDocumentError, extract_document
from app.rag.vectorstore import COLLECTION_NAME_RE, VectorStore

log = logging.getLogger("ingest")
POINT_NAMESPACE = uuid.UUID("6f1c2a52-8a39-4c43-9d55-6b0e3f6f9a11")


class DocumentSource(Protocol):
    def list_documents(self) -> list[dict]: ...
    def fetch(self, name: str) -> tuple[bytes, dict]: ...


def point_id(blob_path: str, chunk_index: int, sha256: str) -> str:
    return str(uuid.uuid5(POINT_NAMESPACE, f"{blob_path}|{chunk_index}|{sha256}"))


def embedding_text(document: str, page: int, section: str | None, text: str) -> str:
    """Text sent to the embedding model: a short header improves retrieval for terse chunks."""
    header = f"Document: {document} | Page {page}" + (f" | Section: {section}" if section else "")
    return f"{header}\n{text}"


def _now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


class IngestionService:
    def __init__(self, settings: Settings, llm: LLMClient, store: VectorStore, source: DocumentSource,
                 session_factory: sessionmaker, tokenizer: Tokenizer):
        self.settings = settings
        self.llm = llm
        self.store = store
        self.source = source
        self.session_factory = session_factory
        self.tokenizer = tokenizer
        self._lock = threading.Lock()
        self.last_report: dict | None = None

    @property
    def in_progress(self) -> bool:
        return self._lock.locked()

    # ------------------------------------------------------------------ public API
    def run(self, *, collection: str | None = None, chunk_size: int | None = None, chunk_overlap: int | None = None,
            force: bool = False, names: list[str] | None = None, triggered_by: str = "system",
            wait_seconds: float = 0.0) -> dict:
        collection = collection or self.settings.qdrant_collection
        chunk_size = chunk_size or self.settings.chunk_size_tokens
        chunk_overlap = self.settings.chunk_overlap_tokens if chunk_overlap is None else chunk_overlap
        if not COLLECTION_NAME_RE.match(collection):
            raise APIError(400, "INVALID_COLLECTION", "Collection name must match ^[A-Za-z0-9_-]{1,64}$")
        if chunk_overlap >= chunk_size:
            raise APIError(400, "INVALID_CHUNKING", "chunk_overlap must be smaller than chunk_size")
        acquired = self._lock.acquire(timeout=wait_seconds) if wait_seconds > 0 else self._lock.acquire(blocking=False)
        if not acquired:
            raise APIError(409, "INGESTION_IN_PROGRESS", "An ingestion run is already in progress")
        try:
            return self._run(collection, chunk_size, chunk_overlap, force, names, triggered_by)
        finally:
            self._lock.release()

    def remove_document(self, name: str, collection: str | None = None) -> bool:
        """Remove one document's points and state (document deleted from Blob storage)."""
        collection = collection or self.settings.qdrant_collection
        with self._lock:
            self.store.delete_document(collection, name)
            with self.session_factory() as db:
                state = db.scalar(select(IngestionState).where(IngestionState.collection == collection,
                                                               IngestionState.document == name))
                if state is None:
                    return False
                db.delete(state)
                db.commit()
        log_fields(log, "document removed from index", document=name, collection=collection)
        return True

    def states(self, collection: str | None = None) -> list[dict]:
        with self.session_factory() as db:
            stmt = select(IngestionState).order_by(IngestionState.collection, IngestionState.document)
            if collection:
                stmt = stmt.where(IngestionState.collection == collection)
            return [self._state_dict(s) for s in db.scalars(stmt)]

    # ------------------------------------------------------------------ implementation
    def _run(self, collection: str, chunk_size: int, chunk_overlap: int, force: bool, names: list[str] | None,
             triggered_by: str) -> dict:
        started, t0 = _now(), time.perf_counter()
        ledger = UsageLedger()
        log_fields(log, "ingestion started", collection=collection, chunk_size=chunk_size,
                   chunk_overlap=chunk_overlap, force=force, names=names, triggered_by=triggered_by)
        self.store.ensure_collection(collection)
        listing = {d["name"]: d for d in self.source.list_documents() if d.get("name")}
        wanted = names if names else sorted(listing)
        results: list[dict] = []

        with self.session_factory() as db:
            states = {s.document: s for s in db.scalars(select(IngestionState).where(IngestionState.collection == collection))}
            for name in wanted:
                meta = listing.get(name)
                if meta is None:
                    results.append({"document": name, "action": "failed", "reason": "not found in document store"})
                    continue
                try:
                    results.append(self._ingest_one(db, collection, meta, states.get(name), chunk_size, chunk_overlap,
                                                    force, ledger))
                    db.commit()
                except Exception as exc:
                    db.rollback()
                    reason = getattr(exc, "message", None) or str(exc)
                    log_fields(log, "document ingestion failed", logging.ERROR, document=name, error=reason[:300])
                    results.append({"document": name, "action": "failed", "reason": reason[:300]})
            if not names:  # full sync: drop documents that no longer exist in Blob storage
                for name, state in states.items():
                    if name not in listing:
                        self.store.delete_document(collection, name)
                        db.delete(state)
                        db.commit()
                        log_fields(log, "document removed from index", document=name, collection=collection)
                        results.append({"document": name, "action": "removed", "chunks": 0})

        totals = {action: sum(1 for r in results if r["action"] == action)
                  for action in ("ingested", "updated", "skipped", "removed", "failed")}
        totals["chunks_upserted"] = sum(r.get("chunks", 0) for r in results if r["action"] in ("ingested", "updated"))
        report = {
            "collection": collection, "chunk_size": chunk_size, "chunk_overlap": chunk_overlap, "force": force,
            "tokenizer": self.tokenizer.name, "embedding_deployment": self.settings.embedding_deployment,
            "triggered_by": triggered_by, "started_at": started.isoformat(), "finished_at": _now().isoformat(),
            "duration_ms": int((time.perf_counter() - t0) * 1000), "documents": results, "totals": totals,
            "points_in_collection": self.store.count(collection),
            "usage": {"embedding_tokens": ledger.embedding_tokens,
                      "estimated_cost_usd": round(ledger.estimated_cost_usd, 8)},
        }
        self.last_report = report
        log_fields(log, "ingestion finished", collection=collection, duration_ms=report["duration_ms"],
                   embedding_tokens=ledger.embedding_tokens, **totals)
        return report

    def _ingest_one(self, db: Session, collection: str, meta: dict, state: IngestionState | None, chunk_size: int,
                    chunk_overlap: int, force: bool, ledger: UsageLedger) -> dict:
        name = meta["name"]
        blob_path = meta.get("blob_path") or name
        etag = meta.get("etag")
        listed_sha = meta.get("sha256")
        same_params = state is not None and state.chunk_size == chunk_size and state.chunk_overlap == chunk_overlap \
            and state.embedding_deployment == self.settings.embedding_deployment

        def unchanged(sha: str | None, tag: str | None) -> bool:
            if force or not same_params:
                return False
            if sha:
                return sha == state.sha256
            return bool(tag) and tag == state.etag

        if unchanged(listed_sha, etag):
            if etag and state.etag != etag:
                state.etag = etag
            return {"document": name, "action": "skipped", "reason": "unchanged", "chunks": state.chunk_count}

        if not name.lower().endswith(tuple(SUPPORTED_EXTENSIONS)):
            raise UnsupportedDocumentError(f"unsupported file type for {name}")
        data, headers = self.source.fetch(name)
        sha256 = hashlib.sha256(data).hexdigest()
        etag = etag or headers.get("etag")
        if unchanged(sha256, None):
            state.etag = etag
            return {"document": name, "action": "skipped", "reason": "unchanged content", "chunks": state.chunk_count}

        extracted = extract_document(name, data, self.settings.docx_words_per_page)
        chunks = chunk_pages(extracted.pages, chunk_size, chunk_overlap, self.tokenizer)
        if not chunks:
            raise ValueError("no extractable text (scanned or empty document?)")
        embedded = self.llm.embed([embedding_text(name, c.page, c.section, c.text) for c in chunks],
                                  purpose="ingest", ledger=ledger)

        ingested_at = _now().isoformat()
        last_modified = meta.get("last_modified") or meta.get("uploaded_at")
        points = []
        for chunk, vector in zip(chunks, embedded.vectors):
            pid = point_id(blob_path, chunk.chunk_index, sha256)
            points.append(models.PointStruct(id=pid, vector=vector, payload={
                "document": name, "blob_path": blob_path, "page": chunk.page, "chunk_id": pid,
                "chunk_index": chunk.chunk_index, "text": chunk.text, "token_count": chunk.token_count,
                "section": chunk.section, "page_basis": extracted.page_basis, "etag": etag, "sha256": sha256,
                "last_modified": last_modified, "uploaded_at": meta.get("uploaded_at"),
                "content_type": meta.get("content_type") or headers.get("content_type"),
                "chunk_size": chunk_size, "chunk_overlap": chunk_overlap,
                "embedding_deployment": self.settings.embedding_deployment, "ingested_at": ingested_at,
            }))
        self.store.delete_document(collection, name)
        self.store.upsert(collection, points)

        action = "updated" if state is not None else "ingested"
        if state is None:
            state = IngestionState(collection=collection, document=name)
            db.add(state)
        state.blob_path = blob_path
        state.etag = etag
        state.sha256 = sha256
        state.last_modified = str(last_modified) if last_modified else None
        state.content_type = meta.get("content_type") or headers.get("content_type")
        state.page_count = len(extracted.pages)
        state.page_basis = extracted.page_basis
        state.chunk_count = len(chunks)
        state.token_count = sum(c.token_count for c in chunks)
        state.chunk_size = chunk_size
        state.chunk_overlap = chunk_overlap
        state.embedding_deployment = self.settings.embedding_deployment
        state.ingested_at = _now()
        log_fields(log, "document ingested", document=name, collection=collection, action=action,
                   pages=len(extracted.pages), page_basis=extracted.page_basis, chunks=len(chunks),
                   embedding_tokens=embedded.tokens)
        return {"document": name, "action": action, "pages": len(extracted.pages), "page_basis": extracted.page_basis,
                "chunks": len(chunks), "tokens": state.token_count, "embedding_tokens": embedded.tokens}

    @staticmethod
    def _state_dict(s: IngestionState) -> dict:
        return {"collection": s.collection, "document": s.document, "blob_path": s.blob_path, "etag": s.etag,
                "sha256": s.sha256, "last_modified": s.last_modified, "page_count": s.page_count,
                "page_basis": s.page_basis, "chunk_count": s.chunk_count, "token_count": s.token_count,
                "chunk_size": s.chunk_size, "chunk_overlap": s.chunk_overlap,
                "embedding_deployment": s.embedding_deployment,
                "ingested_at": s.ingested_at.isoformat() if s.ingested_at else None}
