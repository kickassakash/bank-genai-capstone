"""Token-based chunking with overlap (tiktoken ``o200k_base``).

Chunks never cross a page boundary, so the page in a citation is always exact. Within a page the
window advances by ``chunk_size - overlap`` tokens; the final window ends exactly at the page end.
"""
from __future__ import annotations

import logging
import re
from functools import lru_cache

from app.common.logging import log_fields
from app.rag.types import Chunk, Page

log = logging.getLogger("chunker")
ENCODING_NAME = "o200k_base"


class Tokenizer:
    """tiktoken wrapper with a whitespace/punctuation fallback if the BPE file cannot be loaded
    (e.g. no network at first start). The fallback is reported via ``name``."""

    def __init__(self, encoding_name: str = ENCODING_NAME):
        try:
            import tiktoken

            self._enc = tiktoken.get_encoding(encoding_name)
            self.name = encoding_name
        except Exception as exc:  # pragma: no cover - depends on environment
            self._enc = None
            self.name = "fallback-regex"
            log_fields(log, "tiktoken unavailable, using approximate tokenizer", logging.WARNING, error=str(exc)[:200])

    def encode(self, text: str) -> list:
        if self._enc is not None:
            return self._enc.encode(text, disallowed_special=())
        return re.findall(r"\s*\w+|\s*[^\w\s]", text)

    def decode(self, tokens: list) -> str:
        if self._enc is not None:
            return self._enc.decode(tokens)
        return "".join(tokens)

    def count(self, text: str) -> int:
        return len(self.encode(text))


@lru_cache(maxsize=1)
def get_tokenizer() -> Tokenizer:
    return Tokenizer()


def chunk_pages(pages: list[Page], chunk_size: int, overlap: int, tokenizer: Tokenizer | None = None) -> list[Chunk]:
    if chunk_size <= 0:
        raise ValueError("chunk_size must be positive")
    if not 0 <= overlap < chunk_size:
        raise ValueError("chunk_overlap must be >= 0 and smaller than chunk_size")
    tokenizer = tokenizer or get_tokenizer()
    stride = chunk_size - overlap
    chunks: list[Chunk] = []
    for page in pages:
        tokens = tokenizer.encode(page.text)
        if not tokens:
            continue
        start = 0
        while True:
            window = tokens[start:start + chunk_size]
            text = tokenizer.decode(window).strip()
            if text:
                chunks.append(Chunk(page=page.number, chunk_index=len(chunks), text=text,
                                    token_count=len(window), section=page.section))
            if start + chunk_size >= len(tokens):
                break
            start += stride
    return chunks
