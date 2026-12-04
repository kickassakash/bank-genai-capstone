import datetime

import pytest

from app.common.errors import APIError
from app.storage import CachedCheck, iso, redact
from app.validation import extension_of, resolve_upload_name, sniff_content, validate_name


def test_extension_of():
    assert extension_of("a.PDF") == ".pdf"
    assert extension_of("archive.tar.md") == ".md"
    assert extension_of("noext") == ""
    assert extension_of(".hidden") == ""


@pytest.mark.parametrize("form_name,filename,expected", [
    (None, "terms.pdf", "terms.pdf"),
    ("", "C:\\Users\\me\\terms.pdf", "terms.pdf"),
    (None, "/tmp/fees.docx", "fees.docx"),
    ("savings", "x.pdf", "savings.pdf"),
    ("savings.v2", "x.pdf", "savings.v2.pdf"),
    ("terms.md", None, "terms.md"),
])
def test_resolve_upload_name(form_name, filename, expected):
    assert resolve_upload_name(form_name, filename)[0] == expected


def test_resolve_upload_name_requires_some_name():
    with pytest.raises(APIError) as e:
        resolve_upload_name(None, None)
    assert e.value.code == "INVALID_DOCUMENT_NAME"


def test_validate_name_rejects_dots_only():
    for bad in ("..", ".", "...pdf"):
        with pytest.raises(APIError):
            validate_name(bad)


def test_sniff_pdf_allows_small_preamble():
    sniff_content(".pdf", b"\n\n%PDF-1.7 ...")
    with pytest.raises(APIError):
        sniff_content(".pdf", b"<html>")


def test_redact_secrets():
    text = "conn AccountKey=abc123==;EndpointSuffix=x https://a/b?sv=1&sig=SECRET%3D&se=2"
    out = redact(text)
    assert "abc123" not in out and "SECRET" not in out


def test_iso_format():
    assert iso(datetime.datetime(2026, 12, 4, 10, 0, tzinfo=datetime.timezone.utc)) == "2026-12-04T10:00:00Z"
    assert iso(None) is None


def test_cached_check_caches_results():
    calls = []

    def probe():
        calls.append(1)
        raise RuntimeError("down")

    check = CachedCheck(probe, ttl=60)
    for _ in range(3):
        with pytest.raises(RuntimeError):
            check()
    assert len(calls) == 1
    check.invalidate()
    with pytest.raises(RuntimeError):
        check()
    assert len(calls) == 2
