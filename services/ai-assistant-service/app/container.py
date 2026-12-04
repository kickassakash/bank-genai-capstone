"""Composition root: builds every component once at startup (tests inject fakes via keyword args)."""
from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Callable

import httpx

from qdrant_client import QdrantClient
from sqlalchemy.engine import Engine
from sqlalchemy.orm import sessionmaker

from app.assistant import AssistantService
from app.audit import AuditRecorder
from app.clients import AccountDirectory, DocumentServiceSource, StatementClient
from app.common.db import db_health, init_db, make_engine, make_session_factory
from app.common.events import EventPublisher
from app.common.http import ServiceClient
from app.common.logging import log_fields
from app.config import Settings
from app.escalation import EscalationService
from app.llm.client import LLMClient
from app.llm.usage import Pricing
from app.models import Base
from app.prompts import PromptRegistry
from app.rag.chunker import Tokenizer, get_tokenizer
from app.rag.ingest import IngestionService
from app.rag.retrieve import Retriever
from app.rag.vectorstore import VectorStore
from app.ratelimit import SlidingWindowRateLimiter
from app.tools import ToolExecutor

log = logging.getLogger("startup")


@dataclass
class AppContext:
    settings: Settings
    engine: Engine
    session_factory: sessionmaker
    prompts: PromptRegistry
    llm: LLMClient
    store: VectorStore
    ingestion: IngestionService
    assistant: AssistantService
    audit: AuditRecorder
    escalations: EscalationService
    tokenizer: Tokenizer
    publisher: Any | None = None
    clients: tuple = ()
    qdrant_health: Callable[[], None] | None = None

    def health_checks(self) -> dict:
        checks = {
            "db": lambda: db_health(self.engine),
            "qdrant": self.qdrant_health or self.store.health,
            # Configuration only: calling Azure OpenAI from a 10 s health probe would cost money.
            "llm_config": self._llm_configured,
        }
        if self.publisher is not None:
            checks["broker"] = self.publisher.healthy
        return checks

    def _llm_configured(self) -> None:
        if not self.llm.configured:
            raise RuntimeError("Azure OpenAI endpoint/key not configured")

    def close(self) -> None:
        for client in self.clients:
            try:
                client.close()
            except Exception:
                pass
        if self.publisher is not None:
            self.publisher.close()


def _qdrant_ready_probe(settings: Settings) -> Callable[[], None]:
    """Cheap readiness probe with a short timeout (the Docker health check allows 5 s)."""
    headers = {"api-key": settings.qdrant_api_key} if settings.qdrant_api_key else {}
    url = settings.qdrant_url.rstrip("/") + "/readyz"

    def probe() -> None:
        httpx.get(url, headers=headers, timeout=2.0).raise_for_status()

    return probe


def build_context(settings: Settings, *, engine: Engine | None = None, qdrant: QdrantClient | None = None,
                  llm_sdk: Any | None = None, document_client: Any | None = None, account_client: Any | None = None,
                  transaction_client: Any | None = None, publisher: Any | None = None,
                  llm_sleep=None) -> AppContext:
    settings.validate()
    prompts = PromptRegistry.load(settings.prompts_dir)
    prompts.require(("rag_answer", settings.prompt_rag_version), ("explain_transactions", settings.prompt_explain_version),
                    ("model_only", settings.prompt_model_only_version))
    if settings.scope_llm_classifier:
        prompts.require(("scope_classifier", settings.prompt_scope_version))

    engine = engine or make_engine(settings.database_url)
    init_db(engine, Base)
    session_factory = make_session_factory(engine)

    pricing = Pricing(settings.price_chat_input_per_1m, settings.price_chat_output_per_1m, settings.price_embedding_per_1m)
    llm_kwargs = {"sleep": llm_sleep} if llm_sleep else {}
    llm = LLMClient(settings, pricing, sdk_client=llm_sdk, **llm_kwargs)
    qdrant_health = None
    if qdrant is None:
        qdrant = QdrantClient(url=settings.qdrant_url, api_key=settings.qdrant_api_key, timeout=30,
                              check_compatibility=False)
        qdrant_health = _qdrant_ready_probe(settings)
    store = VectorStore(qdrant, settings.embedding_dimensions)
    try:
        store.ensure_collection(settings.qdrant_collection)
    except Exception as exc:  # Qdrant briefly unavailable: degrade, reported via /health; retried at ingest
        log_fields(log, "could not ensure qdrant collection at startup", logging.WARNING, error=str(exc)[:200])

    document_client = document_client or ServiceClient("document-service", settings.document_service_url, timeout=10)
    account_client = account_client or ServiceClient("account-service", settings.account_service_url)
    transaction_client = transaction_client or ServiceClient("transaction-service", settings.transaction_service_url)
    if publisher is None and settings.rabbitmq_url:
        publisher = EventPublisher(settings.rabbitmq_url)

    tokenizer = get_tokenizer()
    accounts = AccountDirectory(account_client)
    audit = AuditRecorder(session_factory)
    escalations = EscalationService(session_factory, publisher)
    ingestion = IngestionService(settings, llm, store, DocumentServiceSource(document_client), session_factory, tokenizer)
    assistant = AssistantService(
        settings=settings, prompts=prompts, llm=llm, retriever=Retriever(llm, store),
        tools=ToolExecutor(accounts, StatementClient(transaction_client)), accounts=accounts, audit=audit,
        escalations=escalations, rate_limiter=SlidingWindowRateLimiter(60.0),
    )
    log_fields(log, "ai assistant ready", prompts=prompts.refs(), collection=settings.qdrant_collection,
               chat_deployment=settings.chat_deployment, embedding_deployment=settings.embedding_deployment,
               tokenizer=tokenizer.name)
    return AppContext(settings=settings, engine=engine, session_factory=session_factory, prompts=prompts, llm=llm,
                      store=store, ingestion=ingestion, assistant=assistant, audit=audit, escalations=escalations,
                      tokenizer=tokenizer, publisher=publisher, qdrant_health=qdrant_health,
                      clients=tuple(c for c in (document_client, account_client, transaction_client)
                                    if hasattr(c, "close")))
