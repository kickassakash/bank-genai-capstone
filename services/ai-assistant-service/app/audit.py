"""Governance: ai_audit persistence, structured "ai_audit" log line, usage/cost aggregation.

Only masked text is ever stored. If the audit row cannot be written the request still completes,
but an ERROR log is emitted and the structured ai_audit log line remains as a secondary trail.
"""
from __future__ import annotations

import datetime as dt
import logging

from sqlalchemy import func, select
from sqlalchemy.orm import sessionmaker

from app.common.logging import log_fields
from app.models import AiAudit

log = logging.getLogger("ai_audit")
QUESTION_ENDPOINTS = ("/ai/chat", "/ai/explain-transactions")
_LOG_QUESTION_CHARS = 300


def _iso(value: dt.datetime | None) -> str | None:
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=dt.timezone.utc)
    return value.isoformat()


class AuditRecorder:
    def __init__(self, session_factory: sessionmaker):
        self.session_factory = session_factory

    def record(self, entry: dict) -> str | None:
        row = AiAudit(**entry)
        audit_id = None
        try:
            with self.session_factory() as db:
                db.add(row)
                db.commit()
                audit_id = row.id
        except Exception as exc:
            log_fields(log, "audit write failed", logging.ERROR, error=str(exc)[:300])
        fields = {k: v for k, v in entry.items() if k != "question_masked"}
        fields["question_masked"] = (entry.get("question_masked") or "")[:_LOG_QUESTION_CHARS]
        fields["audit_id"] = audit_id
        log_fields(log, "ai_audit", **fields)
        return audit_id

    def list(self, limit: int = 50, user_id: str | None = None, status: str | None = None) -> list[dict]:
        with self.session_factory() as db:
            stmt = select(AiAudit).order_by(AiAudit.timestamp.desc()).limit(limit)
            if user_id:
                stmt = stmt.where(AiAudit.user_id == user_id)
            if status:
                stmt = stmt.where(AiAudit.status == status)
            return [self._row(r) for r in db.scalars(stmt)]

    def usage(self, user_id: str | None = None, since: dt.datetime | None = None) -> dict:
        with self.session_factory() as db:
            conds = []
            if user_id:
                conds.append(AiAudit.user_id == user_id)
            if since:
                conds.append(AiAudit.timestamp >= since)
            agg = db.execute(select(
                func.count(AiAudit.id), func.coalesce(func.sum(AiAudit.prompt_tokens), 0),
                func.coalesce(func.sum(AiAudit.completion_tokens), 0), func.coalesce(func.sum(AiAudit.reasoning_tokens), 0),
                func.coalesce(func.sum(AiAudit.total_tokens), 0), func.coalesce(func.sum(AiAudit.embedding_tokens), 0),
                func.coalesce(func.sum(AiAudit.llm_calls), 0), func.coalesce(func.sum(AiAudit.estimated_cost_usd), 0.0),
            ).where(*conds)).one()
            questions = db.execute(select(func.count(AiAudit.id), func.coalesce(func.sum(AiAudit.estimated_cost_usd), 0.0))
                                   .where(*conds, AiAudit.endpoint.in_(QUESTION_ENDPOINTS))).one()
            llm_requests = db.scalar(select(func.count(AiAudit.id)).where(*conds, AiAudit.llm_calls > 0)) or 0
            by_status = dict(db.execute(select(AiAudit.status, func.count(AiAudit.id)).where(*conds)
                                        .group_by(AiAudit.status)).all())
            by_endpoint = dict(db.execute(select(AiAudit.endpoint, func.count(AiAudit.id)).where(*conds)
                                          .group_by(AiAudit.endpoint)).all())
        requests, prompt, completion, reasoning, total, embedding, llm_calls, cost = agg
        q_count, q_cost = questions
        avg_cost_per_question = (float(q_cost) / q_count) if q_count else 0.0
        return {
            "scope": "user" if user_id else "all",
            "since": _iso(since),
            "requests": requests,
            "questions": q_count,
            "requests_with_llm_calls": llm_requests,
            "llm_calls": int(llm_calls),
            "tokens": {"prompt": int(prompt), "completion": int(completion), "reasoning": int(reasoning),
                       "total": int(total), "embedding": int(embedding)},
            "avg_tokens_per_request": round(int(total) / requests, 1) if requests else 0.0,
            "avg_tokens_per_llm_request": round(int(total) / llm_requests, 1) if llm_requests else 0.0,
            "total_cost_usd": round(float(cost), 6),
            "avg_cost_per_question_usd": round(avg_cost_per_question, 8),
            "projected_cost_per_1000_questions_usd": round(avg_cost_per_question * 1000, 4),
            "by_status": by_status,
            "by_endpoint": by_endpoint,
        }

    @staticmethod
    def _row(r: AiAudit) -> dict:
        return {
            "id": r.id, "timestamp": _iso(r.timestamp), "user_id": r.user_id, "role": r.role,
            "correlation_id": r.correlation_id, "endpoint": r.endpoint, "intent": r.intent,
            "question_masked": r.question_masked, "prompt_template_version": r.prompt_template_version,
            "model_deployment": r.model_deployment, "temperature": r.temperature, "top_p": r.top_p,
            "max_output_tokens": r.max_output_tokens, "top_k": r.top_k, "similarity_threshold": r.similarity_threshold,
            "collection": r.collection, "prompt_tokens": r.prompt_tokens, "completion_tokens": r.completion_tokens,
            "reasoning_tokens": r.reasoning_tokens, "total_tokens": r.total_tokens,
            "embedding_tokens": r.embedding_tokens, "llm_calls": r.llm_calls,
            "estimated_cost_usd": r.estimated_cost_usd, "retrieved_sources": r.retrieved_sources or [],
            "tool_calls": r.tool_calls or [], "guardrail_outcome": r.guardrail_outcome,
            "injection_rules": r.injection_rules or [], "pii_types": r.pii_types or [], "scope": r.scope,
            "status": r.status, "confidence": r.confidence, "latency_ms": r.latency_ms, "error_code": r.error_code,
            "overrides": r.overrides,
        }
