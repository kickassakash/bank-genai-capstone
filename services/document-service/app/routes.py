"""Public (ADMIN-only) and internal document endpoints."""
import hashlib
import logging

from fastapi import APIRouter, BackgroundTasks, Depends, File, Form, Request, Response, UploadFile
from fastapi.responses import StreamingResponse

from app.common.errors import APIError
from app.common.logging import log_fields
from app.common.security import CurrentUser, require_admin, require_internal
from app.publisher import DOCUMENT_DELETED, DOCUMENT_UPLOADED, DocumentEvents
from app.schemas import DocumentDetail, DocumentList, DocumentOut, InternalDocumentList
from app.storage import BlobInfo, BlobStore, utcnow_iso
from app.validation import CONTENT_TYPES, extension_of, resolve_upload_name, sniff_content, validate_name

log = logging.getLogger("documents")

public_router = APIRouter(prefix="/documents", tags=["documents (admin)"])
internal_router = APIRouter(prefix="/internal/documents", tags=["internal"],
                            dependencies=[Depends(require_internal)])

_ERRORS = {
    400: {"description": "INVALID_DOCUMENT_NAME"},
    401: {"description": "UNAUTHORIZED / INVALID_TOKEN / TOKEN_EXPIRED"},
    403: {"description": "FORBIDDEN (administrator role required)"},
    404: {"description": "DOCUMENT_NOT_FOUND"},
    502: {"description": "BLOB_STORAGE_ERROR"},
}


def get_store(request: Request) -> BlobStore:
    return request.app.state.store


def get_events(request: Request) -> DocumentEvents:
    return request.app.state.events


def _event_data(info: BlobInfo, actor: str) -> dict:
    return {"name": info.name, "blob_path": info.blob_path, "size": info.size, "etag": info.etag,
            "uploaded_by": info.metadata.get("uploaded_by") or actor}


def _content_type_for(info: BlobInfo) -> str:
    return info.content_type or CONTENT_TYPES.get(extension_of(info.name), "application/octet-stream")


# ---------------------------------------------------------------------------------- public (ADMIN)
@public_router.post("", status_code=201, response_model=DocumentOut, summary="Upload or replace a policy document",
                    responses={**_ERRORS, 413: {"description": "FILE_TOO_LARGE"},
                               415: {"description": "UNSUPPORTED_FILE_TYPE"}})
def upload_document(request: Request, background: BackgroundTasks,
                    file: UploadFile = File(..., description="Document (.pdf .docx .txt .md)"),
                    name: str | None = Form(None, description="Optional stored name; defaults to the file name"),
                    user: CurrentUser = Depends(require_admin),
                    store: BlobStore = Depends(get_store), events: DocumentEvents = Depends(get_events)):
    doc_name, ext = resolve_upload_name(name, file.filename)

    max_bytes = request.app.state.settings.max_upload_bytes
    data = file.file.read(max_bytes + 1)
    if len(data) > max_bytes:
        mb = request.app.state.settings.max_upload_mb
        raise APIError(413, "FILE_TOO_LARGE", f"File exceeds the maximum upload size of {mb} MB", {"max_mb": mb})
    if not data:
        raise APIError(400, "EMPTY_FILE", "The uploaded file is empty")
    sniff_content(ext, data)

    sha256 = hashlib.sha256(data).hexdigest()
    uploaded_at = utcnow_iso()
    info = store.upload(doc_name, data, CONTENT_TYPES[ext], {
        "uploaded_by": user.username or user.user_id,
        "uploaded_at": uploaded_at,
        "sha256": sha256,
        "original_name": (file.filename or doc_name)[:255],
    })
    log_fields(log, "document uploaded", document=doc_name, size=info.size, etag=info.etag, sha256=sha256,
               uploaded_by=user.username)
    background.add_task(events.publish, events.build(DOCUMENT_UPLOADED, _event_data(info, user.username)))
    return info.public()


@public_router.get("", response_model=DocumentList, summary="List policy documents", responses=_ERRORS)
def list_documents(_: CurrentUser = Depends(require_admin), store: BlobStore = Depends(get_store)):
    items = [i.public() for i in store.list(purpose="admin_list")]
    return {"container": store.container, "count": len(items), "items": items}


@public_router.get("/{name}", summary="Download a policy document", response_class=StreamingResponse,
                   responses={**_ERRORS, 200: {"content": {"application/octet-stream": {}}}})
def download_document(name: str, _: CurrentUser = Depends(require_admin), store: BlobStore = Depends(get_store)):
    validate_name(name)
    info, chunks = store.open_stream(name, purpose="admin_download")
    headers = {"Content-Disposition": f'attachment; filename="{name}"', "Content-Length": str(info.size)}
    if info.etag:
        headers["ETag"] = f'"{info.etag}"'
    return StreamingResponse(chunks, media_type=_content_type_for(info), headers=headers)


@public_router.get("/{name}/metadata", response_model=DocumentDetail, summary="Document metadata",
                   responses=_ERRORS)
def document_metadata(name: str, _: CurrentUser = Depends(require_admin), store: BlobStore = Depends(get_store)):
    validate_name(name)
    return store.properties(name).detailed()


@public_router.delete("/{name}", status_code=204, summary="Delete a policy document", responses=_ERRORS)
def delete_document(name: str, background: BackgroundTasks, user: CurrentUser = Depends(require_admin),
                    store: BlobStore = Depends(get_store), events: DocumentEvents = Depends(get_events)):
    validate_name(name)
    info = store.delete(name)
    log_fields(log, "document deleted", document=name, size=info.size, etag=info.etag, deleted_by=user.username)
    data = {**_event_data(info, user.username), "deleted_by": user.username}
    background.add_task(events.publish, events.build(DOCUMENT_DELETED, data))
    return Response(status_code=204)


# ---------------------------------------------------------------------------------- internal
@internal_router.get("", response_model=InternalDocumentList,
                     summary="List documents with etag/last_modified/sha256 (ingestion)")
def internal_list_documents(store: BlobStore = Depends(get_store)):
    items = [i.detailed() for i in store.list(purpose="ingestion_list")]
    return {"container": store.container, "count": len(items), "items": items}


@internal_router.get("/{name}/content", summary="Raw document bytes (ingestion)",
                     responses={200: {"content": {"application/octet-stream": {}}}})
def internal_document_content(name: str, store: BlobStore = Depends(get_store)):
    validate_name(name)
    info, data = store.read(name, purpose="ingestion")
    headers = {"X-Blob-Name": info.name}
    if info.etag:
        headers["ETag"] = f'"{info.etag}"'
    if info.last_modified:
        headers["X-Blob-Last-Modified"] = info.last_modified
    if info.metadata.get("sha256"):
        headers["X-Content-SHA256"] = info.metadata["sha256"]
    return Response(content=data, media_type=_content_type_for(info), headers=headers)
