"""Upload validation: document names, allowed file types and content sniffing.

The extension alone is never trusted: every upload is checked against the magic bytes / structure
of its declared type so that, e.g., an executable renamed to .pdf is rejected before it reaches the
RAG ingestion pipeline.
"""
import io
import re
import zipfile

from app.common.errors import APIError

NAME_PATTERN = r"^[A-Za-z0-9._-]{1,120}$"
_NAME_RE = re.compile(NAME_PATTERN)

DOCX_CONTENT_TYPE = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
CONTENT_TYPES: dict[str, str] = {
    ".pdf": "application/pdf",
    ".docx": DOCX_CONTENT_TYPE,
    ".txt": "text/plain; charset=utf-8",
    ".md": "text/markdown; charset=utf-8",
}
ALLOWED_EXTENSIONS = tuple(CONTENT_TYPES)


def extension_of(name: str) -> str:
    """Lower-case extension including the dot ('' when there is none)."""
    base = name.rsplit("/", 1)[-1]
    if "." not in base.strip("."):
        return ""
    return "." + base.rsplit(".", 1)[-1].lower()


def validate_name(name: str | None) -> str:
    """Return the name if it is a safe blob name, else raise 400 INVALID_DOCUMENT_NAME."""
    if not name or not _NAME_RE.match(name) or name.startswith(".") or set(name) <= {"."}:
        raise APIError(400, "INVALID_DOCUMENT_NAME",
                       "Document name must be 1-120 characters of letters, digits, '.', '_' or '-' "
                       "and must not start with '.'", {"pattern": NAME_PATTERN})
    return name


def _basename(filename: str | None) -> str:
    if not filename:
        return ""
    return re.split(r"[\\/]", filename.strip())[-1]


def _unsupported(ext: str) -> APIError:
    return APIError(415, "UNSUPPORTED_FILE_TYPE",
                    f"Unsupported file type '{ext or 'none'}'. Allowed: {', '.join(ALLOWED_EXTENSIONS)}",
                    {"allowed": list(ALLOWED_EXTENSIONS)})


def resolve_upload_name(form_name: str | None, filename: str | None) -> tuple[str, str]:
    """Work out the stored document name and its extension.

    - name defaults to the uploaded file's base name;
    - a supplied name without an allowed extension inherits the uploaded file's extension
      (name="savings-terms" + file "x.pdf" -> "savings-terms.pdf");
    - an explicit extension in the name must match the uploaded file's extension.
    """
    original = _basename(filename)
    file_ext = extension_of(original) if original else ""
    form_name = (form_name or "").strip()

    if form_name:
        name_ext = extension_of(form_name)
        if name_ext in CONTENT_TYPES:
            if file_ext and file_ext != name_ext:
                raise APIError(415, "UNSUPPORTED_FILE_TYPE",
                               f"Name extension '{name_ext}' does not match the uploaded file type '{file_ext}'")
            name = form_name
        else:
            if file_ext not in CONTENT_TYPES:
                raise _unsupported(name_ext or file_ext)
            name = form_name + file_ext
    else:
        name = original

    validate_name(name)
    ext = extension_of(name)
    if ext not in CONTENT_TYPES:
        raise _unsupported(ext)
    return name, ext


def sniff_content(ext: str, data: bytes) -> None:
    """Verify that the bytes really are of the declared type; raise 415 otherwise."""
    if ext == ".pdf":
        if b"%PDF-" not in data[:1024]:
            raise APIError(415, "UNSUPPORTED_FILE_TYPE", "File content is not a valid PDF document")
    elif ext == ".docx":
        if not data.startswith(b"PK\x03\x04"):
            raise APIError(415, "UNSUPPORTED_FILE_TYPE", "File content is not a valid DOCX document")
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as zf:  # only reads the central directory
                names = set(zf.namelist())
        except zipfile.BadZipFile:
            raise APIError(415, "UNSUPPORTED_FILE_TYPE", "File content is not a valid DOCX document")
        if "word/document.xml" not in names:
            raise APIError(415, "UNSUPPORTED_FILE_TYPE", "ZIP archive is not a Word (.docx) document")
    elif ext in (".txt", ".md"):
        if b"\x00" in data:
            raise APIError(415, "UNSUPPORTED_FILE_TYPE", "Text documents must not contain binary data")
        try:
            data.decode("utf-8-sig")
        except UnicodeDecodeError:
            raise APIError(415, "UNSUPPORTED_FILE_TYPE", "Text documents must be UTF-8 encoded")
    else:
        raise _unsupported(ext)
