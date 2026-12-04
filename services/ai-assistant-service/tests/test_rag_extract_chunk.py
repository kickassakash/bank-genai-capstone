import io

import docx
import pytest
from docx.enum.text import WD_BREAK

from app.rag.chunker import chunk_pages, get_tokenizer
from app.rag.extract import UnsupportedDocumentError, extract_document
from app.rag.types import Page


def _words(n, prefix="word"):
    return " ".join(f"{prefix}{i}" for i in range(n))


# ------------------------------------------------------------------ chunker
def test_chunks_respect_size_and_overlap():
    tok = get_tokenizer()
    text = _words(400)
    chunks = chunk_pages([Page(1, text)], chunk_size=100, overlap=20, tokenizer=tok)
    tokens = tok.encode(text)
    assert len(chunks) > 1
    assert all(c.token_count <= 100 for c in chunks)
    # window i covers tokens [i*stride, i*stride + size): consecutive chunks share exactly `overlap` tokens
    stride = 100 - 20
    for i, chunk in enumerate(chunks):
        assert chunk.text == tok.decode(tokens[i * stride:i * stride + 100]).strip()
    assert tok.decode(tokens[80:100]).strip() in chunks[0].text and tok.decode(tokens[80:100]).strip() in chunks[1].text
    # the last chunk ends exactly at the end of the page
    assert chunks[-1].text.endswith("word399")
    assert [c.chunk_index for c in chunks] == list(range(len(chunks)))


def test_chunks_never_cross_page_boundaries():
    pages = [Page(1, _words(150, "alpha")), Page(2, _words(30, "beta")), Page(5, _words(150, "gamma"))]
    chunks = chunk_pages(pages, chunk_size=80, overlap=10)
    for c in chunks:
        if c.page == 1:
            assert "beta" not in c.text and "gamma" not in c.text
        if c.page == 2:
            assert "alpha" not in c.text and "gamma" not in c.text
    assert {c.page for c in chunks} == {1, 2, 5}
    assert sum(1 for c in chunks if c.page == 2) == 1  # short page -> single chunk


def test_chunk_index_is_global_across_pages():
    chunks = chunk_pages([Page(1, _words(10)), Page(2, _words(10))], chunk_size=50, overlap=5)
    assert [(c.page, c.chunk_index) for c in chunks] == [(1, 0), (2, 1)]


@pytest.mark.parametrize("size,overlap", [(100, 100), (100, 150), (0, 0), (10, -1)])
def test_invalid_chunk_params_rejected(size, overlap):
    with pytest.raises(ValueError):
        chunk_pages([Page(1, "text")], chunk_size=size, overlap=overlap)


def test_tokenizer_is_o200k():
    assert get_tokenizer().name == "o200k_base"


# ------------------------------------------------------------------ extraction
def test_txt_form_feed_pages():
    doc = extract_document("fees.txt", b"Page one text\fPage two text\f\fPage four")
    assert [(p.number, p.text) for p in doc.pages] == [(1, "Page one text"), (2, "Page two text"), (4, "Page four")]
    assert doc.page_basis == "form_feed"


def test_txt_single_page_and_bom():
    doc = extract_document("a.txt", "﻿Hello\n\n\n\nWorld".encode("utf-8"))
    assert len(doc.pages) == 1 and doc.pages[0].text == "Hello\n\nWorld" and doc.page_basis == "single_page"


def test_markdown_section_heading():
    doc = extract_document("guide.md", b"# Card Services\nLost cards must be reported.")
    assert doc.pages[0].section == "Card Services"


def _docx_bytes(build) -> bytes:
    d = docx.Document()
    build(d)
    buf = io.BytesIO()
    d.save(buf)
    return buf.getvalue()


def test_docx_explicit_page_breaks_and_tables():
    def build(d):
        d.add_heading("Fees and Charges", level=1)
        d.add_paragraph("ATM withdrawals are free up to five per month.")
        d.add_paragraph().add_run().add_break(WD_BREAK.PAGE)
        d.add_heading("Transfers", level=1)
        d.add_paragraph("NEFT online transfers are free.")
        table = d.add_table(rows=2, cols=2)
        table.cell(0, 0).text, table.cell(0, 1).text = "Service", "Fee"
        table.cell(1, 0).text, table.cell(1, 1).text = "RTGS", "INR 25"

    doc = extract_document("fees.docx", _docx_bytes(build))
    assert doc.page_basis == "docx_page_break"
    assert len(doc.pages) == 2
    assert "ATM withdrawals" in doc.pages[0].text and "NEFT" not in doc.pages[0].text
    assert doc.pages[0].section == "Fees and Charges"
    assert doc.pages[1].section == "Transfers"
    assert "RTGS | INR 25" in doc.pages[1].text


def test_docx_without_breaks_estimates_pages_by_words():
    def build(d):
        for i in range(12):
            d.add_paragraph(_words(100, f"p{i}w"))

    doc = extract_document("long.docx", _docx_bytes(build), words_per_page=500)
    assert doc.page_basis == "docx_estimated_500_words"
    assert len(doc.pages) == 3  # 1200 words -> 500 / 500 / 200, split on paragraph boundaries
    assert all(len(p.text.split()) <= 500 for p in doc.pages)


def test_pdf_pages():
    from reportlab.pdfgen import canvas

    buf = io.BytesIO()
    c = canvas.Canvas(buf)
    c.drawString(72, 720, "Savings account minimum balance is INR 5000")
    c.showPage()
    c.showPage()  # blank page 2 is skipped
    c.drawString(72, 720, "Loan prepayment charges are 2 percent")
    c.showPage()
    c.save()
    doc = extract_document("policy.pdf", buf.getvalue())
    assert doc.page_basis == "pdf_page"
    assert [p.number for p in doc.pages] == [1, 3]
    assert "minimum balance" in doc.pages[0].text and "prepayment" in doc.pages[1].text


def test_unsupported_type():
    with pytest.raises(UnsupportedDocumentError):
        extract_document("image.png", b"\x89PNG")
