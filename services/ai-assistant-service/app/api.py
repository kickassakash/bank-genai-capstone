"""HTTP API of the AI assistant (contract §5 ai-assistant-service, §6 response shape, §8 overrides)."""
from __future__ import annotations

import datetime as dt

from fastapi import APIRouter, Depends, Query, Request

from app.common.errors import APIError
from app.common.security import CurrentUser, get_current_user, require_admin
from app.config import PROMPT_TASKS
from app.container import AppContext
from app.prompts import PromptNotFoundError, resolve_params
from app.schemas import AIResponse, ChatRequest, ExplainRequest, IngestRequest

router = APIRouter(prefix="/ai", tags=["ai"])


def get_ctx(request: Request) -> AppContext:
    ctx = getattr(request.app.state, "ctx", None)
    if ctx is None:
        raise APIError(503, "SERVICE_STARTING", "The AI assistant is still starting")
    return ctx


@router.post("/chat", response_model=AIResponse, summary="Ask the assistant (RAG policy Q&A or transaction explanation)")
def chat(body: ChatRequest, user: CurrentUser = Depends(get_current_user), ctx: AppContext = Depends(get_ctx)):
    return ctx.assistant.chat(user, body)


@router.post("/explain-transactions", response_model=AIResponse,
             summary="Explain the caller's recent transactions (function calling)")
def explain_transactions(body: ExplainRequest, user: CurrentUser = Depends(get_current_user),
                         ctx: AppContext = Depends(get_ctx)):
    return ctx.assistant.explain(user, body)


@router.post("/ingest", summary="Ingest bank documents into the vector store (ADMIN)")
def ingest(body: IngestRequest | None = None, user: CurrentUser = Depends(require_admin),
           ctx: AppContext = Depends(get_ctx)):
    body = body or IngestRequest()
    return ctx.ingestion.run(collection=body.collection, chunk_size=body.chunk_size, chunk_overlap=body.chunk_overlap,
                             force=body.force, names=body.names, triggered_by=user.username or user.user_id)


@router.get("/ingest/status", summary="Ingestion state per document and the last run report (ADMIN)")
def ingest_status(collection: str | None = Query(default=None, pattern=r"^[A-Za-z0-9_-]{1,64}$"),
                  _: CurrentUser = Depends(require_admin), ctx: AppContext = Depends(get_ctx)):
    return {"in_progress": ctx.ingestion.in_progress, "last_run": ctx.ingestion.last_report,
            "documents": ctx.ingestion.states(collection)}


@router.get("/stats", summary="Vector store statistics: points per collection and chunks per document")
def stats(_: CurrentUser = Depends(get_current_user), ctx: AppContext = Depends(get_ctx)):
    states = ctx.ingestion.states()
    try:
        names = ctx.store.collections()
    except Exception:
        raise APIError(503, "VECTOR_STORE_UNAVAILABLE", "The document index is unavailable")
    collections = []
    for name in sorted(set(names) | {s["collection"] for s in states}):
        docs = [{"document": s["document"], "chunks_indexed": ctx.store.count(name, s["document"]),
                 "chunks_recorded": s["chunk_count"], "pages": s["page_count"], "page_basis": s["page_basis"],
                 "chunk_size": s["chunk_size"], "chunk_overlap": s["chunk_overlap"], "ingested_at": s["ingested_at"]}
                for s in states if s["collection"] == name]
        collections.append({"name": name, "default": name == ctx.settings.qdrant_collection,
                            "points": ctx.store.count(name), "documents": docs})
    return {"default_collection": ctx.settings.qdrant_collection, "collections": collections}


@router.get("/config", summary="Effective non-secret configuration and active prompt versions")
def config(_: CurrentUser = Depends(get_current_user), ctx: AppContext = Depends(get_ctx)):
    s = ctx.settings
    active = {"rag_answer": s.prompt_rag_version, "explain_transactions": s.prompt_explain_version,
              "model_only": s.prompt_model_only_version, "scope_classifier": s.prompt_scope_version}
    resolved = {}
    for task in PROMPT_TASKS:
        try:
            template = ctx.prompts.get(task, active[task])
        except PromptNotFoundError:
            continue
        params, origin = resolve_params(template, s)
        resolved[template.ref] = {"params": params.as_dict(), "source": origin,
                                  "response_format": template.response_format, "few_shot_examples": len(template.few_shot)}
    return {**s.public_view(), "tokenizer": ctx.tokenizer.name,
            "prompts": {"active": {k: f"{k}@{v}" for k, v in active.items()}, "available": ctx.prompts.refs(),
                        "resolved": resolved}}


@router.get("/usage", summary="Token and cost summary (admin: all users, customer: own requests)")
def usage(since_hours: int | None = Query(default=None, ge=1, le=24 * 365),
          user_id: str | None = Query(default=None, max_length=64),
          user: CurrentUser = Depends(get_current_user), ctx: AppContext = Depends(get_ctx)):
    since = dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=since_hours) if since_hours else None
    scope_user = (user_id if user.is_admin else user.user_id)
    summary = ctx.audit.usage(user_id=scope_user, since=since)
    summary["pricing_usd_per_1m_tokens"] = ctx.settings.public_view()["pricing_usd_per_1m_tokens"]
    return summary


@router.get("/audit", summary="Recent AI audit records (ADMIN)")
def audit(limit: int = Query(default=50, ge=1, le=500), status: str | None = Query(default=None, max_length=20),
          user_id: str | None = Query(default=None, max_length=64),
          _: CurrentUser = Depends(require_admin), ctx: AppContext = Depends(get_ctx)):
    items = ctx.audit.list(limit=limit, user_id=user_id, status=status)
    return {"count": len(items), "items": items}


@router.get("/escalations", summary="Human escalation requests (ADMIN)")
def escalations(limit: int = Query(default=50, ge=1, le=500), status: str | None = Query(default=None, max_length=20),
                _: CurrentUser = Depends(require_admin), ctx: AppContext = Depends(get_ctx)):
    items = ctx.escalations.list(limit=limit, status=status)
    return {"count": len(items), "items": items}
