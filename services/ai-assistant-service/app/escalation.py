"""Human escalation: persisted hand-off requests + best-effort ``ai.escalation.requested`` event."""
from __future__ import annotations

import logging

from sqlalchemy import select
from sqlalchemy.orm import sessionmaker

from app.common.correlation import get_correlation_id
from app.common.events import make_event
from app.common.logging import log_fields
from app.models import Escalation

log = logging.getLogger("escalation")

HUMAN_REQUESTED = "HUMAN_REQUESTED"
LOW_CONFIDENCE = "LOW_CONFIDENCE"
EVENT_TYPE = "ai.escalation.requested"
SOURCE = "ai-assistant-service"

_MESSAGES = {
    HUMAN_REQUESTED: ("I've passed your request to a Kestrel Bank advisor, who will contact you through your "
                      "registered contact details. Your reference is {ref}."),
    LOW_CONFIDENCE: ("I'm not fully certain about this answer, so I've asked a Kestrel Bank advisor to review "
                     "your question. Your reference is {ref}."),
}


class EscalationService:
    def __init__(self, session_factory: sessionmaker, publisher=None):
        self.session_factory = session_factory
        self.publisher = publisher

    def create(self, user_id: str, reason: str, question_masked: str, confidence: float | None = None) -> dict:
        esc = Escalation(user_id=user_id, correlation_id=get_correlation_id(), reason=reason,
                         question_masked=question_masked, confidence=confidence)
        with self.session_factory() as db:
            db.add(esc)
            db.commit()
            escalation_id = esc.id
            published = self._publish(escalation_id, user_id, reason, question_masked)
            if published:
                esc.event_published = True
                db.commit()
        log_fields(log, "escalation created", escalation_id=escalation_id, reason=reason, event_published=published)
        return {"escalation_id": escalation_id, "reason": reason,
                "message": _MESSAGES[reason].format(ref=escalation_id[:8].upper())}

    def _publish(self, escalation_id: str, user_id: str, reason: str, question_masked: str) -> bool:
        if self.publisher is None:
            return False
        event = make_event(EVENT_TYPE, {"escalation_id": escalation_id, "user_id": user_id, "reason": reason,
                                        "question_masked": question_masked}, source=SOURCE)
        try:
            self.publisher.publish(event)
            return True
        except Exception as exc:  # best effort: the escalation row is the system of record
            log_fields(log, "escalation event publish failed", logging.WARNING, escalation_id=escalation_id,
                       error=str(exc)[:200])
            return False

    def list(self, limit: int = 50, status: str | None = None) -> list[dict]:
        with self.session_factory() as db:
            stmt = select(Escalation).order_by(Escalation.created_at.desc()).limit(limit)
            if status:
                stmt = stmt.where(Escalation.status == status)
            return [{"escalation_id": e.id, "created_at": e.created_at.isoformat() if e.created_at else None,
                     "user_id": e.user_id, "correlation_id": e.correlation_id, "reason": e.reason,
                     "question_masked": e.question_masked, "confidence": e.confidence, "status": e.status,
                     "event_published": e.event_published} for e in db.scalars(stmt)]
