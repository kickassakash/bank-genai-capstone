"""Text extraction per page, so every chunk can cite an exact page.

* PDF  -> pypdf, one Page per physical page (empty/scanned pages are skipped).
* DOCX -> python-docx, paragraphs and tables in body order. Explicit page breaks (hard breaks or
          "page break before") start a new page. Word files carry no reliable page layout, so if a
          document has no explicit breaks, pages are estimated every ~DOCX_WORDS_PER_PAGE words
          (default 500) at paragraph boundaries. The basis is recorded in each chunk's payload.
* TXT/MD -> page 1, or one page per form-feed (\\f) separated part.
"""
from __future__ import annotations

import io
import re
from pathlib import PurePosixPath

from app.rag.types import ExtractedDocument, Page

SUPPORTED_EXTENSIONS = {".pdf", ".docx", ".txt", ".md"}
_W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"


class UnsupportedDocumentError(ValueError):
    pass


def _clean(text: str) -> str:
    text = text.replace("\x00", "").replace(" ", " ")
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r" *\n *", "\n", text)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def extract_document(name: str, data: bytes, words_per_page: int = 500) -> ExtractedDocument:
    ext = PurePosixPath(name.lower()).suffix
    if ext == ".pdf":
        return _extract_pdf(data)
    if ext == ".docx":
        return _extract_docx(data, words_per_page)
    if ext in (".txt", ".md"):
        return _extract_text(data, markdown=ext == ".md")
    raise UnsupportedDocumentError(f"Unsupported document type: {ext or 'none'}")


# ---------------------------------------------------------------------------------------- PDF
def _extract_pdf(data: bytes) -> ExtractedDocument:
    from pypdf import PdfReader

    reader = PdfReader(io.BytesIO(data))
    if reader.is_encrypted:
        reader.decrypt("")
    pages = []
    for index, page in enumerate(reader.pages, start=1):
        text = _clean(page.extract_text() or "")
        if text:
            pages.append(Page(number=index, text=text))
    return ExtractedDocument(pages=pages, page_basis="pdf_page")


# ---------------------------------------------------------------------------------------- DOCX
def _paragraph_segments(paragraph) -> tuple[list[str], bool]:
    """Split a paragraph's text at hard page breaks. Returns (segments, starts_new_page)."""
    segments, current = [], []
    for el in paragraph._p.iter():
        tag = el.tag
        if tag == f"{_W}t":
            current.append(el.text or "")
        elif tag == f"{_W}tab":
            current.append(" ")
        elif tag in (f"{_W}br", f"{_W}cr"):
            if el.get(f"{_W}type") == "page":
                segments.append("".join(current))
                current = []
            else:
                current.append("\n")
    segments.append("".join(current))
    starts_new_page = bool(paragraph.paragraph_format.page_break_before)
    return segments, starts_new_page


def _table_text(table) -> str:
    rows = []
    for row in table.rows:
        cells, previous = [], None
        for cell in row.cells:
            text = " ".join(cell.text.split())
            if text and text != previous:  # merged cells repeat their text
                cells.append(text)
            previous = text
        if cells:
            rows.append(" | ".join(cells))
    return "\n".join(rows)


def _extract_docx(data: bytes, words_per_page: int) -> ExtractedDocument:
    import docx
    from docx.table import Table

    document = docx.Document(io.BytesIO(data))
    # Each block: (text, heading or None, page_break_before_block)
    blocks: list[tuple[str, str | None, bool]] = []
    explicit_breaks = False
    for item in document.iter_inner_content():
        if isinstance(item, Table):
            text = _table_text(item)
            if text:
                blocks.append((text, None, False))
            continue
        segments, break_before = _paragraph_segments(item)
        style = (item.style.name if item.style is not None else "") or ""
        heading = " ".join(item.text.split()) if style.lower().startswith(("heading", "title")) else None
        explicit_breaks = explicit_breaks or break_before or len(segments) > 1
        for i, segment in enumerate(segments):
            blocks.append((segment, heading if i == 0 else None, break_before if i == 0 else True))

    pages: list[Page] = []
    current: list[str] = []
    current_section: str | None = None
    carried_heading: str | None = None
    words = 0

    def flush():
        nonlocal current, words, current_section
        text = _clean("\n".join(current))
        if text:
            pages.append(Page(number=len(pages) + 1, text=text, section=current_section or carried_heading))
        current, words, current_section = [], 0, None

    for text, heading, new_page in blocks:
        block_words = len(text.split())
        if explicit_breaks:
            if new_page and current:
                flush()
        elif current and words + block_words > words_per_page and words > 0:
            flush()
        if heading:
            if current_section is None and not current:
                current_section = heading
            carried_heading = heading
        if text.strip():
            current.append(text)
            words += block_words
    flush()
    basis = "docx_page_break" if explicit_breaks else f"docx_estimated_{words_per_page}_words"
    return ExtractedDocument(pages=pages, page_basis=basis)


# ---------------------------------------------------------------------------------------- TXT / MD
def _extract_text(data: bytes, markdown: bool) -> ExtractedDocument:
    text = data.decode("utf-8-sig", errors="replace")
    parts = text.split("\f")
    pages = []
    for index, part in enumerate(parts, start=1):
        cleaned = _clean(part)
        if not cleaned:
            continue
        section = None
        if markdown:
            m = re.search(r"^#{1,6}\s+(.+)$", cleaned, re.MULTILINE)
            section = m.group(1).strip() if m else None
        pages.append(Page(number=index, text=cleaned, section=section))
    return ExtractedDocument(pages=pages, page_basis="form_feed" if len(parts) > 1 else "single_page")
