"""document-service: stores bank policy documents in Azure Blob Storage for the RAG pipeline.

Public API (ADMIN only, via the gateway): upload / list / download / metadata / delete.
Internal API (X-Internal-Token): list + raw content, used by ai-assistant-service ingestion.
"""
import logging
from contextlib import asynccontextmanager

from starlette.middleware import Middleware

from app.common.app_factory import create_app
from app.common.logging import log_fields
from app.config import SERVICE_NAME, load_settings
from app.middleware import UploadSizeLimitMiddleware
from app.publisher import DocumentEvents
from app.routes import internal_router, public_router
from app.storage import BlobStore, CachedCheck, ContainerInitializer

log = logging.getLogger("startup")


@asynccontextmanager
async def lifespan(app):
    settings = load_settings()
    store = BlobStore.from_connection_string(settings.connection_string, settings.container)
    events = DocumentEvents(settings.rabbitmq_url)
    app.state.settings, app.state.store, app.state.events = settings, store, events

    app.state.health_checks["blob"] = CachedCheck(store.check_reachable, settings.health_cache_seconds)
    if events.enabled:
        app.state.health_checks["broker"] = CachedCheck(events.check, settings.health_cache_seconds)

    # Creating the container must not block or crash startup when Azure is briefly unreachable.
    initializer = ContainerInitializer(store) if store.configured else None
    if initializer:
        initializer.start()
    log_fields(log, "document-service started", container=settings.container,
               max_upload_mb=settings.max_upload_mb, blob_configured=store.configured, events=events.enabled)
    try:
        yield
    finally:
        if initializer:
            initializer.stop()
        events.close()
        store.close()


app = create_app(
    SERVICE_NAME, "Kestrel Bank - Document Service", lifespan=lifespan,
    description="Policy document store (Azure Blob Storage) feeding the AI assistant's RAG ingestion.",
)
# Appended (not add_middleware) so it runs *inside* the correlation-ID middleware and its 413
# responses carry X-Correlation-ID and appear in the access log.
app.user_middleware.append(Middleware(UploadSizeLimitMiddleware, path="/documents"))
app.include_router(public_router)
app.include_router(internal_router)
