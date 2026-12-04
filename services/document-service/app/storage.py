"""Azure Blob Storage access for policy documents.

Every blob operation is logged with operation / blob / size / etag / duration so the logs show
exactly which documents were written to and read from Blob Storage (ingestion evidence).
Azure SDK exceptions are mapped to the contract's error envelope; raw SDK messages are never
returned to callers and are redacted before logging (they may contain SAS signatures).
"""
import datetime
import logging
import re
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Iterator
from urllib.parse import quote, unquote

from azure.core.exceptions import AzureError, ResourceExistsError, ResourceNotFoundError
from azure.storage.blob import BlobServiceClient, ContentSettings

from app.common.errors import APIError
from app.common.logging import log_fields

log = logging.getLogger("blob")

_SECRET_PATTERNS = [
    re.compile(r"(AccountKey=)[^;\s]+", re.I),
    re.compile(r"(SharedAccessSignature=)[^;\s]+", re.I),
    re.compile(r"(\bsig=)[^&\s]+", re.I),
]


def redact(text: str) -> str:
    for pattern in _SECRET_PATTERNS:
        text = pattern.sub(r"\1***", text)
    return text[:300]


def iso(ts: datetime.datetime | None) -> str | None:
    if ts is None:
        return None
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=datetime.timezone.utc)
    return ts.astimezone(datetime.timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def utcnow_iso() -> str:
    return iso(datetime.datetime.now(datetime.timezone.utc))


def clean_etag(etag: str | None) -> str | None:
    return etag.strip('"') if etag else None


@dataclass
class BlobInfo:
    name: str
    container: str
    size: int
    content_type: str | None
    etag: str | None
    last_modified: str | None
    metadata: dict = field(default_factory=dict)

    @property
    def blob_path(self) -> str:
        return f"{self.container}/{self.name}"

    def public(self) -> dict:
        md = self.metadata
        return {
            "name": self.name,
            "blob_path": self.blob_path,
            "size": self.size,
            "content_type": self.content_type,
            "etag": self.etag,
            "sha256": md.get("sha256"),
            "uploaded_by": md.get("uploaded_by"),
            # Blobs written outside this service carry no metadata: fall back to last_modified.
            "uploaded_at": md.get("uploaded_at") or self.last_modified,
        }

    def detailed(self) -> dict:
        original = self.metadata.get("original_name")
        return {**self.public(), "last_modified": self.last_modified,
                "original_name": unquote(original) if original else None}


def _info_from_properties(props, container: str) -> BlobInfo:
    settings = getattr(props, "content_settings", None)
    return BlobInfo(
        name=props.name,
        container=container,
        size=int(props.size or 0),
        content_type=getattr(settings, "content_type", None),
        etag=clean_etag(props.etag),
        last_modified=iso(props.last_modified),
        metadata=dict(props.metadata or {}),
    )


def _error_code(exc: Exception) -> str:
    code = getattr(exc, "error_code", None)
    return str(getattr(code, "value", code) or "")


@contextmanager
def azure_errors(operation: str, name: str | None = None):
    """Translate Azure SDK errors into APIError (404 DOCUMENT_NOT_FOUND / 502 BLOB_STORAGE_ERROR)."""
    try:
        yield
    except ResourceNotFoundError as exc:
        if _error_code(exc) == "ContainerNotFound" or "ContainerNotFound" in str(exc):
            log_fields(log, "blob container not found", logging.WARNING, operation=operation, blob=name)
            raise APIError(502, "BLOB_STORAGE_ERROR", "The document container is not available yet")
        raise APIError(404, "DOCUMENT_NOT_FOUND", f"Document '{name}' was not found")
    except AzureError as exc:
        log_fields(log, "blob operation failed", logging.WARNING, operation=operation, blob=name,
                   error_type=type(exc).__name__, status_code=getattr(exc, "status_code", None),
                   error_code=_error_code(exc) or None, error=redact(str(exc)))
        raise APIError(502, "BLOB_STORAGE_ERROR", "Blob storage request failed; please retry later")


def build_service_client(connection_string: str, *, probe: bool = False) -> BlobServiceClient:
    """Create the SDK client. The probe client (health checks) fails fast without retries."""
    if probe:
        return BlobServiceClient.from_connection_string(
            connection_string, retry_total=0, connection_timeout=3, read_timeout=5)
    return BlobServiceClient.from_connection_string(
        connection_string, retry_total=3, connection_timeout=10, read_timeout=60)


class BlobStore:
    def __init__(self, service, container: str, probe_service=None):
        self._service = service
        self._probe = probe_service or service
        self.container = container
        self.container_ready = False

    @classmethod
    def from_connection_string(cls, connection_string: str | None, container: str) -> "BlobStore":
        if not connection_string:
            log_fields(log, "AZURE_STORAGE_CONNECTION_STRING is not set; blob storage disabled", logging.ERROR)
            return cls(None, container)
        try:
            return cls(build_service_client(connection_string),
                       container, build_service_client(connection_string, probe=True))
        except (ValueError, AzureError) as exc:
            # Never log the connection string itself.
            log_fields(log, "invalid blob storage connection string", logging.ERROR,
                       error_type=type(exc).__name__)
            return cls(None, container)

    @property
    def configured(self) -> bool:
        return self._service is not None

    def _container_client(self):
        if self._service is None:
            raise APIError(502, "BLOB_STORAGE_ERROR", "Blob storage is not configured")
        return self._service.get_container_client(self.container)

    # ------------------------------------------------------------------ lifecycle / health
    def ensure_container(self) -> bool:
        """Create the container if missing. Returns True if it was created."""
        client = self._container_client()
        try:
            client.create_container()
            created = True
        except ResourceExistsError:
            created = False
        self.container_ready = True
        log_fields(log, "blob container ready", operation="ensure_container", container=self.container,
                   created=created)
        return created

    def check_reachable(self) -> None:
        """Health probe: raises if the container cannot be reached. Messages never contain secrets."""
        if self._probe is None:
            raise RuntimeError("AZURE_STORAGE_CONNECTION_STRING not configured")
        try:
            self._probe.get_container_client(self.container).get_container_properties()
        except ResourceNotFoundError:
            raise RuntimeError(f"container '{self.container}' does not exist")
        except Exception as exc:
            raise RuntimeError(f"blob storage unreachable ({type(exc).__name__})")

    def close(self) -> None:
        for client in {id(c): c for c in (self._service, self._probe) if c is not None}.values():
            try:
                client.close()
            except Exception:
                pass

    # ------------------------------------------------------------------ operations
    def upload(self, name: str, data: bytes, content_type: str, metadata: dict[str, str]) -> BlobInfo:
        started = time.perf_counter()
        safe_md = {k: quote(str(v), safe="@._-:+ ") for k, v in metadata.items()}  # metadata must be ASCII
        with azure_errors("upload", name):
            blob = self._container_client().get_blob_client(name)
            result = blob.upload_blob(data, overwrite=True,
                                      content_settings=ContentSettings(content_type=content_type),
                                      metadata=safe_md)
        info = BlobInfo(name=name, container=self.container, size=len(data), content_type=content_type,
                        etag=clean_etag(result.get("etag")), last_modified=iso(result.get("last_modified")),
                        metadata=safe_md)
        log_fields(log, "blob uploaded", operation="upload", container=self.container, blob=name,
                   size=info.size, etag=info.etag, sha256=safe_md.get("sha256"), content_type=content_type,
                   duration_ms=round((time.perf_counter() - started) * 1000, 1))
        return info

    def list(self, purpose: str = "public") -> list[BlobInfo]:
        started = time.perf_counter()
        with azure_errors("list"):
            items = [_info_from_properties(p, self.container)
                     for p in self._container_client().list_blobs(include=["metadata"])]
        items.sort(key=lambda i: i.name)
        log_fields(log, "blobs listed", operation="list", container=self.container, count=len(items),
                   purpose=purpose, duration_ms=round((time.perf_counter() - started) * 1000, 1))
        return items

    def properties(self, name: str) -> BlobInfo:
        with azure_errors("get_properties", name):
            props = self._container_client().get_blob_client(name).get_blob_properties()
        info = _info_from_properties(props, self.container)
        log_fields(log, "blob properties read", operation="get_properties", container=self.container,
                   blob=name, size=info.size, etag=info.etag)
        return info

    def read(self, name: str, purpose: str) -> tuple[BlobInfo, bytes]:
        """Download the whole blob (documents are <= MAX_UPLOAD_MB)."""
        started = time.perf_counter()
        with azure_errors("download", name):
            downloader = self._container_client().get_blob_client(name).download_blob()
            data = downloader.readall()
        info = _info_from_properties(downloader.properties, self.container)
        info.size = len(data)
        log_fields(log, "blob downloaded", operation="download", container=self.container, blob=name,
                   size=info.size, etag=info.etag, purpose=purpose,
                   duration_ms=round((time.perf_counter() - started) * 1000, 1))
        return info, data

    def open_stream(self, name: str, purpose: str) -> tuple[BlobInfo, Iterator[bytes]]:
        """Start a download (errors such as 404 surface here) and return a chunk iterator."""
        with azure_errors("download", name):
            downloader = self._container_client().get_blob_client(name).download_blob()
        info = _info_from_properties(downloader.properties, self.container)

        def chunks() -> Iterator[bytes]:
            sent = 0
            started = time.perf_counter()
            try:
                for chunk in downloader.chunks():
                    sent += len(chunk)
                    yield chunk
            except Exception as exc:
                log_fields(log, "blob stream interrupted", logging.WARNING, operation="download", blob=name,
                           bytes_sent=sent, error_type=type(exc).__name__)
                raise
            log_fields(log, "blob downloaded", operation="download", container=self.container, blob=name,
                       size=sent, etag=info.etag, purpose=purpose,
                       duration_ms=round((time.perf_counter() - started) * 1000, 1))

        return info, chunks()

    def delete(self, name: str) -> BlobInfo:
        with azure_errors("delete", name):
            blob = self._container_client().get_blob_client(name)
            info = _info_from_properties(blob.get_blob_properties(), self.container)
            blob.delete_blob(delete_snapshots="include")
        log_fields(log, "blob deleted", operation="delete", container=self.container, blob=name,
                   size=info.size, etag=info.etag)
        return info


class ContainerInitializer(threading.Thread):
    """Creates the container in the background, retrying with backoff while Azure is unreachable."""

    def __init__(self, store: BlobStore, max_delay: float = 60.0):
        super().__init__(daemon=True, name="blob-container-init")
        self.store = store
        self.max_delay = max_delay
        self._stop_event = threading.Event()

    def run(self) -> None:
        delay, attempt = 2.0, 0
        while not self._stop_event.is_set():
            attempt += 1
            try:
                self.store.ensure_container()
                return
            except Exception as exc:
                log_fields(log, "blob container not ready, retrying", logging.WARNING, attempt=attempt,
                           retry_in_s=delay, error_type=type(exc).__name__,
                           error=redact(getattr(exc, "message", "") or type(exc).__name__))
                self._stop_event.wait(delay)
                delay = min(delay * 2, self.max_delay)

    def stop(self) -> None:
        self._stop_event.set()


class CachedCheck:
    """Wrap a health probe so it hits the dependency at most once per `ttl` seconds."""

    def __init__(self, fn, ttl: float):
        self.fn = fn
        self.ttl = ttl
        self._lock = threading.Lock()
        self._at = 0.0
        self._error: Exception | None = None
        self._has_result = False

    def invalidate(self) -> None:
        with self._lock:
            self._has_result = False

    def __call__(self) -> None:
        with self._lock:
            now = time.monotonic()
            if not self._has_result or now - self._at >= self.ttl:
                try:
                    self.fn()
                    self._error = None
                except Exception as exc:
                    self._error = exc
                self._at, self._has_result = now, True
            if self._error is not None:
                raise self._error
