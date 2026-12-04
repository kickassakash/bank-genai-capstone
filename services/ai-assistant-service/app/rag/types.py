"""Plain data types shared by extraction, chunking, ingestion and retrieval."""
from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class Page:
    number: int          # 1-based page number used for citations
    text: str
    section: str | None = None   # first/carried heading on that page (DOCX/MD), informational


@dataclass(frozen=True)
class ExtractedDocument:
    pages: list[Page]
    page_basis: str      # "pdf_page" | "docx_page_break" | "docx_estimated_500_words" | "form_feed" | "single_page"


@dataclass(frozen=True)
class Chunk:
    page: int
    chunk_index: int     # position within the document (0-based, across pages)
    text: str
    token_count: int
    section: str | None = None


@dataclass(frozen=True)
class RetrievedChunk:
    chunk_id: str
    document: str
    page: int
    score: float
    text: str
    chunk_index: int = 0
    section: str | None = None
    blob_path: str | None = None

    def source_dict(self) -> dict:
        return {"document": self.document, "page": self.page, "chunk_id": self.chunk_id,
                "score": round(self.score, 4)}


@dataclass
class RetrievalResult:
    collection: str
    hits: list[RetrievedChunk] = field(default_factory=list)       # everything returned by top-k
    kept: list[RetrievedChunk] = field(default_factory=list)       # hits >= similarity threshold
    threshold: float = 0.0
    top_k: int = 0
    embedding_tokens: int = 0
    collection_missing: bool = False

    @property
    def top_scores(self) -> list[float]:
        return [round(h.score, 4) for h in self.hits]
