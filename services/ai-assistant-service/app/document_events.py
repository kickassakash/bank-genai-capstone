"""Optional event-driven ingestion (AI_AUTO_INGEST_ON_DOCUMENT_EVENTS=true).

Consumes ``document.uploaded`` / ``document.deleted`` from the ``bank.events`` exchange so the
vector index follows the Blob container without a manual POST /ai/ingest. Handlers are idempotent:
re-ingesting an unchanged document is skipped by the sha256/etag check.
"""
from __future__ import annotations

import logging

from app.common.logging import log_fields
from app.rag.ingest import IngestionService

log = logging.getLogger("document-events")
QUEUE = "ai-assistant-service.documents"
BINDINGS = ["document.uploaded", "document.deleted"]


def make_handler(ingestion: IngestionService):
    def handle(event: dict) -> None:
        event_type = event.get("event_type")
        name = (event.get("data") or {}).get("name")
        if not name:
            log_fields(log, "document event without name ignored", logging.WARNING, event_type=event_type)
            return
        if event_type == "document.uploaded":
            report = ingestion.run(names=[name], triggered_by="event:document.uploaded", wait_seconds=300)
            log_fields(log, "document event ingested", document=name, totals=report["totals"])
        elif event_type == "document.deleted":
            removed = ingestion.remove_document(name)
            log_fields(log, "document event removed", document=name, removed=removed)

    return handle
