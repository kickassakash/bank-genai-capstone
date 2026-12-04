"""Query-time retrieval: embed the (masked) question, top-k cosine search, similarity threshold."""
from __future__ import annotations

import logging

from app.common.logging import log_fields
from app.llm.client import LLMClient
from app.llm.usage import UsageLedger
from app.rag.types import RetrievalResult, RetrievedChunk
from app.rag.vectorstore import CollectionNotFoundError, VectorStore

log = logging.getLogger("retrieve")


class Retriever:
    def __init__(self, llm: LLMClient, store: VectorStore):
        self.llm = llm
        self.store = store

    def retrieve(self, question: str, *, collection: str, top_k: int, threshold: float,
                 ledger: UsageLedger | None = None) -> RetrievalResult:
        result = RetrievalResult(collection=collection, threshold=threshold, top_k=top_k)
        embedded = self.llm.embed([question], purpose="query", ledger=ledger)
        result.embedding_tokens = embedded.tokens
        try:
            points = self.store.search(collection, embedded.vectors[0], top_k)
        except CollectionNotFoundError:
            result.collection_missing = True
            log_fields(log, "retrieval collection missing - run POST /ai/ingest", logging.WARNING, collection=collection)
            return result
        for p in points:
            payload = p.payload or {}
            result.hits.append(RetrievedChunk(
                chunk_id=str(payload.get("chunk_id") or p.id), document=str(payload.get("document", "")),
                page=int(payload.get("page", 0) or 0), score=float(p.score), text=str(payload.get("text", "")),
                chunk_index=int(payload.get("chunk_index", 0) or 0), section=payload.get("section"),
                blob_path=payload.get("blob_path")))
        result.kept = [h for h in result.hits if h.score >= threshold]
        # Logged for every query so SIMILARITY_THRESHOLD can be calibrated from real traffic.
        log_fields(log, "retrieval completed", collection=collection, top_k=top_k, threshold=threshold,
                   top_scores=result.top_scores, kept=len(result.kept),
                   hits=[f"{h.document}#p{h.page}:{h.score:.3f}" for h in result.hits])
        return result


def build_context(chunks: list[RetrievedChunk]) -> str:
    """Numbered context blocks whose headers carry the exact citation (document + page)."""
    blocks = []
    for i, c in enumerate(chunks, start=1):
        header = f"[Source {i}] document: {c.document} | page: {c.page}"
        if c.section:
            header += f" | section: {c.section}"
        blocks.append(f"{header}\n{c.text}")
    return "\n\n".join(blocks)
