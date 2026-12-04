"""Guardrails: input PII masking, prompt-injection detection, scope checks and output checks."""
from app.guardrails.injection import InjectionResult, detect_injection
from app.guardrails.output import NOT_FOUND_ANSWER, ground_citations, sanitize_answer
from app.guardrails.pii import MaskResult, mask_pii
from app.guardrails.scope import ScopeDecision, check_scope, find_account_numbers

# Values reported in responses ("guardrails.outcome") and in ai_audit.guardrail_outcome.
PASSED = "PASSED"
BLOCKED_INJECTION = "BLOCKED_INJECTION"
REFUSED_SCOPE = "REFUSED_SCOPE"
REFUSED_ACTION = "REFUSED_ACTION"
REFUSED_DATA_ACCESS = "REFUSED_DATA_ACCESS"
NOT_FOUND = "NOT_FOUND"
UNGROUNDED_ANSWER = "UNGROUNDED_ANSWER"
INVALID_MODEL_OUTPUT = "INVALID_MODEL_OUTPUT"
CONTENT_FILTERED = "CONTENT_FILTERED"
OUTPUT_REDACTED = "OUTPUT_REDACTED"
ESCALATED_HUMAN_REQUEST = "ESCALATED_HUMAN_REQUEST"
ESCALATED_LOW_CONFIDENCE = "ESCALATED_LOW_CONFIDENCE"
MODEL_ONLY_UNGROUNDED = "MODEL_ONLY_UNGROUNDED"
RATE_LIMITED = "RATE_LIMITED"
INPUT_TOO_LONG = "INPUT_TOO_LONG"

__all__ = [
    "InjectionResult", "detect_injection", "NOT_FOUND_ANSWER", "ground_citations", "sanitize_answer",
    "MaskResult", "mask_pii", "ScopeDecision", "check_scope", "find_account_numbers",
]
