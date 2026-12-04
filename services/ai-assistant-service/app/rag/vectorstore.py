"""Qdrant access (cosine distance, payload index on ``document``)."""
from __future__ import annotations

import logging
import re

from qdrant_client import QdrantClient, models

from app.common.logging import log_fields

log = logging.getLogger("vectorstore")
COLLECTION_NAME_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
UPSERT_BATCH = 128


class VectorStoreError(RuntimeError):
    pass


class CollectionNotFoundError(VectorStoreError):
    pass


def _document_filter(document: str) -> models.Filter:
    return models.Filter(must=[models.FieldCondition(key="document", match=models.MatchValue(value=document))])


class VectorStore:
    def __init__(self, client: QdrantClient, dimensions: int):
        self.client = client
        self.dimensions = dimensions

    def ensure_collection(self, name: str) -> bool:
        """Create the collection (and its payload indexes) if missing. Returns True if created."""
        if not COLLECTION_NAME_RE.match(name):
            raise VectorStoreError(f"Invalid collection name {name!r}")
        if self.client.collection_exists(name):
            info = self.client.get_collection(name)
            vectors = info.config.params.vectors
            size = getattr(vectors, "size", None)
            if size is not None and size != self.dimensions:
                raise VectorStoreError(f"Collection {name} has vector size {size}, expected {self.dimensions}")
            return False
        self.client.create_collection(
            collection_name=name,
            vectors_config=models.VectorParams(size=self.dimensions, distance=models.Distance.COSINE),
        )
        for field, schema in (("document", models.PayloadSchemaType.KEYWORD),
                              ("page", models.PayloadSchemaType.INTEGER)):
            try:
                self.client.create_payload_index(collection_name=name, field_name=field, field_schema=schema)
            except Exception as exc:  # index creation is an optimisation, never fatal
                log_fields(log, "payload index creation failed", logging.WARNING, collection=name, field=field,
                           error=str(exc)[:200])
        log_fields(log, "qdrant collection created", collection=name, dimensions=self.dimensions, distance="cosine")
        return True

    def upsert(self, name: str, points: list[models.PointStruct]) -> None:
        for start in range(0, len(points), UPSERT_BATCH):
            self.client.upsert(collection_name=name, points=points[start:start + UPSERT_BATCH], wait=True)

    def delete_document(self, name: str, document: str) -> None:
        if not self.client.collection_exists(name):
            return
        self.client.delete(collection_name=name, points_selector=models.FilterSelector(filter=_document_filter(document)),
                           wait=True)

    def search(self, name: str, vector: list[float], limit: int) -> list[models.ScoredPoint]:
        try:
            if not self.client.collection_exists(name):
                raise CollectionNotFoundError(name)
            result = self.client.query_points(collection_name=name, query=vector, limit=limit, with_payload=True)
        except VectorStoreError:
            raise
        except Exception as exc:
            log_fields(log, "qdrant search failed", logging.ERROR, collection=name, error=str(exc)[:200])
            raise VectorStoreError(f"vector search failed: {exc}") from exc
        return list(result.points)

    def count(self, name: str, document: str | None = None) -> int:
        if not self.client.collection_exists(name):
            return 0
        flt = _document_filter(document) if document else None
        return self.client.count(collection_name=name, count_filter=flt, exact=True).count

    def collections(self) -> list[str]:
        return sorted(c.name for c in self.client.get_collections().collections)

    def health(self) -> None:
        self.client.get_collections()
