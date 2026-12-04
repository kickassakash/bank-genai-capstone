"""ai-assistant-service entry point: ``uvicorn app.main:app``."""
from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from typing import Callable

from fastapi import FastAPI

from app.api import router
from app.common.app_factory import create_app
from app.common.config import env
from app.common.events import EventConsumer
from app.common.logging import log_fields
from app.config import Settings
from app.container import AppContext, build_context
from app.document_events import BINDINGS, QUEUE, make_handler

log = logging.getLogger("main")
SERVICE_NAME = "ai-assistant-service"


def create_application(context_builder: Callable[[], AppContext] | None = None) -> FastAPI:
    builder = context_builder or (lambda: build_context(Settings.from_env()))

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        ctx = builder()
        app.state.ctx = ctx
        app.state.health_checks.update(ctx.health_checks())
        consumer = None
        if env("AI_AUTO_INGEST_ON_DOCUMENT_EVENTS", False, bool) and ctx.settings.rabbitmq_url:
            consumer = EventConsumer(ctx.settings.rabbitmq_url, QUEUE, BINDINGS, make_handler(ctx.ingestion), prefetch=1)
            consumer.start()
            log_fields(log, "document event consumer started", queue=QUEUE)
        try:
            yield
        finally:
            if consumer is not None:
                consumer.stop()
            ctx.close()

    app = create_app(
        SERVICE_NAME, "Kestrel Bank - AI Assistant", lifespan=lifespan,
        description=("RAG answers over bank documents (Azure OpenAI + Qdrant), transaction explanation via "
                     "function calling, guardrails, audit and cost governance."),
    )
    app.include_router(router)
    return app


app = create_application()
