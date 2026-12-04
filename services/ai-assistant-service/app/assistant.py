"""AI assistant orchestration for POST /ai/chat and POST /ai/explain-transactions.

Request pipeline (every step is reflected in the response ``guardrails`` block and in ai_audit):

  rate limit -> input length -> PII masking -> prompt-injection check -> intent
     -> human hand-off?                       -> escalated (no model call)
     -> scope check (action / other customer / off-topic) -> refused (no model call)
     -> transaction explanation  (function calling, ownership-checked tool)
     -> policy question          (RAG: retrieve -> threshold -> generate JSON -> validate -> ground)
     -> model-only (admin experiment E5)
  -> output guard (PII masking, foreign account redaction) -> low-confidence escalation
  -> disclaimer -> audit row + "ai_audit" log line
"""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field

from app.audit import AuditRecorder
from app.clients import AccountDirectory
from app.common.correlation import get_correlation_id
from app.common.errors import APIError
from app.common.logging import log_fields
from app.common.security import CurrentUser
from app.config import Settings
from app.escalation import HUMAN_REQUESTED, LOW_CONFIDENCE, EscalationService
from app import guardrails as g
from app.guardrails.injection import detect_injection
from app.guardrails.output import NOT_FOUND_ANSWER, ground_citations, sanitize_answer
from app.guardrails.pii import mask_pii
from app.guardrails import scope as scope_rules
from app.intent import EXPLAIN_TRANSACTIONS, HUMAN_HANDOFF, detect_intent
from app.llm.client import ChatResult, ContentFilteredError, GenerationParams, LLMClient, LLMError
from app.llm.structured import REPAIR_INSTRUCTION, StructuredAnswer, parse_json_object, parse_structured_answer
from app.llm.usage import UsageLedger
from app.prompts import PromptNotFoundError, PromptRegistry, PromptTemplate, resolve_params
from app.rag.retrieve import Retriever, build_context
from app.rag.vectorstore import VectorStoreError
from app.ratelimit import SlidingWindowRateLimiter
from app.schemas import ChatRequest, ExplainRequest, Overrides
from app.tools import TOOL_DEFINITIONS, ToolExecutor

log = logging.getLogger("assistant")

BLOCKED_ANSWER = ("I can't help with that request. I can answer questions about Kestrel Bank products, fees and "
                  "policies, and explain your own recent transactions.")
CONTENT_FILTERED_ANSWER = ("I'm sorry, I can't help with that request because it was flagged by our content safety "
                           "filter. Please rephrase your question about Kestrel Bank products or your accounts.")
INVALID_OUTPUT_ANSWER = "I'm sorry, I couldn't produce a reliable answer. " + NOT_FOUND_ANSWER
NO_ACCOUNTS_ANSWER = "You don't have any Kestrel Bank accounts yet, so there are no transactions to explain."
TXN_UNAVAILABLE_ANSWER = "I couldn't retrieve your transactions right now. Please try again in a few minutes."


class OwnedAccounts:
    """Lazily fetched, per-request cache of the caller's account numbers."""

    def __init__(self, directory: AccountDirectory, user: CurrentUser):
        self._directory = directory
        self._user = user
        self._cache: list[str] | None = None

    def __call__(self) -> list[str]:
        if self._cache is None:
            self._cache = [str(a["account_number"]).upper() for a in self._directory.list_owned(self._user.user_id)]
        return self._cache


@dataclass
class Interaction:
    """Mutable state of one AI request; rendered both as the API response and as the audit row."""
    user: CurrentUser
    endpoint: str
    started: float = field(default_factory=time.perf_counter)
    question_masked: str = ""
    intent: str | None = None
    pii_types: list[str] = field(default_factory=list)
    output_pii_types: list[str] = field(default_factory=list)
    injection_rules: list[str] = field(default_factory=list)
    scope: str = "not_checked"
    outcome: str = g.PASSED
    status: str = "answered"
    answer: str = ""
    sources: list[dict] = field(default_factory=list)
    retrieved: list[dict] = field(default_factory=list)
    confidence: float | None = None
    escalation: dict | None = None
    tool_calls: list[dict] = field(default_factory=list)
    ledger: UsageLedger = field(default_factory=UsageLedger)
    prompt_version: str | None = None
    params: GenerationParams | None = None
    top_k: int | None = None
    similarity_threshold: float | None = None
    collection: str | None = None
    overrides: dict | None = None
    error_code: str | None = None

    def end(self, status: str, outcome: str, answer: str, confidence: float | None = None) -> None:
        self.status, self.outcome, self.answer, self.confidence = status, outcome, answer, confidence

    @property
    def latency_ms(self) -> int:
        return int((time.perf_counter() - self.started) * 1000)


class AssistantService:
    def __init__(self, settings: Settings, prompts: PromptRegistry, llm: LLMClient, retriever: Retriever,
                 tools: ToolExecutor, accounts: AccountDirectory, audit: AuditRecorder,
                 escalations: EscalationService, rate_limiter: SlidingWindowRateLimiter):
        self.settings = settings
        self.prompts = prompts
        self.llm = llm
        self.retriever = retriever
        self.tools = tools
        self.accounts = accounts
        self.audit = audit
        self.escalations = escalations
        self.rate_limiter = rate_limiter

    # ================================================================== public entry points
    def chat(self, user: CurrentUser, req: ChatRequest) -> dict:
        ix = self._begin(user, "/ai/chat", req.question)
        ix.overrides = self._effective_overrides(user, req.overrides)
        owned = OwnedAccounts(self.accounts, user)
        return self._guarded(ix, lambda: self._chat_pipeline(ix, req, owned), owned)

    def explain(self, user: CurrentUser, req: ExplainRequest) -> dict:
        account = req.account_number.upper() if req.account_number else None
        text = f"Explain my last {req.limit} transactions" + (f" on account {account}" if account else "")
        ix = self._begin(user, "/ai/explain-transactions", text)
        ix.intent = EXPLAIN_TRANSACTIONS
        owned = OwnedAccounts(self.accounts, user)

        def pipeline():
            if account and not self._scope_allows(ix, owned, account):
                return
            ix.scope = scope_rules.IN_SCOPE
            self._explain_flow(ix, account, req.limit)

        return self._guarded(ix, pipeline, owned)

    # ================================================================== pipeline steps
    def _begin(self, user: CurrentUser, endpoint: str, question: str) -> Interaction:
        """Rate limit + length check (both audited) and PII masking. Raw text never leaves this method."""
        ix = Interaction(user=user, endpoint=endpoint)
        limit = self.settings.admin_rate_limit_per_minute if user.is_admin else self.settings.rate_limit_per_minute
        allowed, retry_after = self.rate_limiter.check(user.user_id, limit)
        # Mask the whole text first, then truncate: truncating first could split a card number and
        # leave a partial (unmasked) number in the audit row.
        masked = mask_pii(question)
        ix.question_masked, ix.pii_types = masked.text[: self.settings.max_input_chars], masked.types
        if not allowed:
            self._fail(ix, g.RATE_LIMITED, "rate_limited")
            raise APIError(429, "RATE_LIMITED", f"AI request limit of {limit} per minute exceeded. "
                           f"Retry in {retry_after} seconds.", {"limit_per_minute": limit, "retry_after_seconds": retry_after},
                           headers={"Retry-After": str(retry_after)})
        if not question.strip():
            self._fail(ix, "EMPTY_QUESTION", "rejected")
            raise APIError(400, "EMPTY_QUESTION", "The question must not be empty.")
        if len(question) > self.settings.max_input_chars:
            self._fail(ix, g.INPUT_TOO_LONG, "rejected")
            raise APIError(400, "INPUT_TOO_LONG",
                           f"The question is too long ({len(question)} characters). The maximum is "
                           f"{self.settings.max_input_chars} characters.",
                           {"max_input_chars": self.settings.max_input_chars, "length": len(question)})
        if masked.found:
            log_fields(log, "pii masked in question", pii_types=masked.types, counts=masked.counts)
        return ix

    def _chat_pipeline(self, ix: Interaction, req: ChatRequest, owned: OwnedAccounts) -> None:
        if not self._injection_free(ix):
            return
        intent = detect_intent(ix.question_masked)
        ix.intent = intent.name
        if intent.name == HUMAN_HANDOFF:
            ix.scope = scope_rules.IN_SCOPE
            esc = self.escalations.create(ix.user.user_id, HUMAN_REQUESTED, ix.question_masked)
            ix.escalation = {"escalation_id": esc["escalation_id"], "message": esc["message"]}
            ix.end("escalated", g.ESCALATED_HUMAN_REQUEST, esc["message"])
            return
        account = req.account_number.upper() if req.account_number else None
        if not self._scope_allows(ix, owned, account):
            return
        if intent.name == EXPLAIN_TRANSACTIONS:
            mentioned = scope_rules.find_account_numbers(ix.question_masked)
            self._explain_flow(ix, account or (mentioned[0] if mentioned else None), intent.limit)
        elif ix.overrides and ix.overrides.get("use_rag") is False:
            self._model_only_flow(ix)
        else:
            self._rag_flow(ix)

    def _injection_free(self, ix: Interaction) -> bool:
        result = detect_injection(ix.question_masked)
        if not result.detected:
            return True
        ix.injection_rules = result.rules
        ix.end("blocked", g.BLOCKED_INJECTION, BLOCKED_ANSWER)
        log_fields(log, "prompt injection blocked", logging.WARNING, rules=result.rules, user_id=ix.user.user_id)
        return False

    def _scope_allows(self, ix: Interaction, owned: OwnedAccounts, account: str | None) -> bool:
        decision = scope_rules.check_scope(ix.question_masked, owned, [account] if account else [])
        ix.scope = decision.scope
        if decision.scope == scope_rules.AMBIGUOUS and self.settings.scope_llm_classifier:
            decision = self._classify_scope(ix) or decision
            ix.scope = decision.scope
        if decision.refused:
            ix.end("refused", decision.outcome, decision.message)
            log_fields(log, "request refused by scope guardrail", outcome=decision.outcome, reasons=decision.reasons)
            return False
        return True

    def _classify_scope(self, ix: Interaction) -> scope_rules.ScopeDecision | None:
        """Optional LLM classifier for messages the rule layer could not classify (fails open)."""
        template = self.prompts.get("scope_classifier", self.settings.prompt_scope_version)
        params, _ = resolve_params(template, self.settings)
        try:
            result = self.llm.chat(template.render(question=ix.question_masked), params=params, task=template.task,
                                   response_format=template.response_format_param, ledger=ix.ledger)
        except LLMError as exc:
            log_fields(log, "scope classifier unavailable, allowing request", logging.WARNING, error=exc.code)
            return None
        obj, _ = parse_json_object(result.content)
        category = (obj or {}).get("category")
        mapping = {scope_rules.ACTION_REQUEST: g.REFUSED_ACTION, scope_rules.OTHER_CUSTOMER_DATA: g.REFUSED_DATA_ACCESS,
                   scope_rules.OUT_OF_SCOPE: g.REFUSED_SCOPE}
        if category in mapping:
            return scope_rules.ScopeDecision(scope=category, outcome=mapping[category],
                                             message=scope_rules.MESSAGES[mapping[category]], reasons=["llm_classifier"])
        if category == scope_rules.IN_SCOPE:
            return scope_rules.ScopeDecision(scope=scope_rules.IN_SCOPE, reasons=["llm_classifier"])
        return None

    # ------------------------------------------------------------------ RAG
    def _rag_flow(self, ix: Interaction) -> None:
        ov = ix.overrides or {}
        template = self._template("rag_answer", ov.get("prompt_version") or self.settings.prompt_rag_version)
        ix.prompt_version = template.ref
        ix.top_k = ov.get("top_k") or self.settings.top_k
        threshold = ov.get("similarity_threshold")
        ix.similarity_threshold = self.settings.similarity_threshold if threshold is None else threshold
        ix.collection = ov.get("collection") or self.settings.qdrant_collection
        ix.params, _ = resolve_params(template, self.settings, ov, ov.get("reasoning_effort"))

        retrieval = self.retriever.retrieve(ix.question_masked, collection=ix.collection, top_k=ix.top_k,
                                            threshold=ix.similarity_threshold, ledger=ix.ledger)
        ix.retrieved = [h.source_dict() for h in retrieval.hits]
        if not retrieval.kept:
            # No relevant context -> no model call at all.
            ix.end("not_found", g.NOT_FOUND, NOT_FOUND_ANSWER, 0.0)
            return

        messages = template.render(context=build_context(retrieval.kept), question=ix.question_masked)
        answer = self._generate_structured(ix, template, messages, ix.params)
        if answer is None:
            ix.end("not_found", g.INVALID_MODEL_OUTPUT, INVALID_OUTPUT_ANSWER, 0.0)
            return
        grounding = ground_citations([s.model_dump() for s in answer.sources], retrieval.kept)
        if grounding.rejected:
            log_fields(log, "citations rejected by grounding check", logging.WARNING, rejected=grounding.rejected)
        if not grounding.grounded:
            # "No source, no answer": uncited or wrongly cited answers are never shown.
            outcome = g.NOT_FOUND if not answer.sources else g.UNGROUNDED_ANSWER
            ix.end("not_found", outcome, NOT_FOUND_ANSWER, 0.0)
            return
        ix.sources = grounding.sources
        ix.end("answered", g.PASSED, answer.answer, answer.confidence)

    def _model_only_flow(self, ix: Interaction) -> None:
        ov = ix.overrides or {}
        template = self._template("model_only", self.settings.prompt_model_only_version)
        ix.prompt_version = template.ref
        ix.params, _ = resolve_params(template, self.settings, ov, ov.get("reasoning_effort"))
        answer = self._generate_structured(ix, template, template.render(question=ix.question_masked), ix.params)
        if answer is None:
            ix.end("not_found", g.INVALID_MODEL_OUTPUT, INVALID_OUTPUT_ANSWER, 0.0)
            return
        ix.end("answered", g.MODEL_ONLY_UNGROUNDED, answer.answer, answer.confidence)

    # ------------------------------------------------------------------ function calling
    def _explain_flow(self, ix: Interaction, account: str | None, limit: int) -> None:
        ov = ix.overrides or {}
        template = self._template("explain_transactions", self.settings.prompt_explain_version)
        ix.prompt_version = template.ref
        ix.params, _ = resolve_params(template, self.settings, ov, ov.get("reasoning_effort"))
        messages = template.render(question=ix.question_masked, account=account or "not provided", limit=limit)

        max_rounds = max(1, self.settings.max_tool_rounds)
        result: ChatResult | None = None
        for round_no in range(max_rounds + 1):
            final_round = round_no == max_rounds
            # Round 0 requires a tool call so the explanation is always based on real data.
            tool_choice = "required" if round_no == 0 else ("none" if final_round else "auto")
            result = self.llm.chat(messages, params=ix.params, task=template.task, tools=TOOL_DEFINITIONS,
                                   tool_choice=tool_choice, response_format=template.response_format_param,
                                   ledger=ix.ledger)
            if not result.tool_calls or final_round:
                break
            messages.append(result.assistant_message())
            for call in result.tool_calls:
                outcome = self.tools.execute(call, ix.user)
                ix.tool_calls.append(outcome.trace)
                messages.append({"role": "tool", "tool_call_id": call.id, "content": outcome.content})

        succeeded = [t for t in ix.tool_calls if t["authorized"] and not t.get("error")]
        errors = {t.get("error") for t in ix.tool_calls if t.get("error")}
        if not succeeded:
            if "FORBIDDEN" in errors or "INVALID_ARGUMENT" in errors:
                ix.end("refused", g.REFUSED_DATA_ACCESS, scope_rules.MESSAGES[g.REFUSED_DATA_ACCESS])
            elif "NOT_FOUND" in errors:
                ix.end("not_found", g.NOT_FOUND, NO_ACCOUNTS_ANSWER, 0.0)
            elif errors:
                ix.end("not_found", g.NOT_FOUND, TXN_UNAVAILABLE_ANSWER, 0.0)
            else:  # the model never fetched data: refuse to present an invented explanation
                ix.end("not_found", g.UNGROUNDED_ANSWER, TXN_UNAVAILABLE_ANSWER, 0.0)
            return
        answer = self._generate_structured(ix, template, messages, ix.params, first=result)
        if answer is None:
            ix.end("not_found", g.INVALID_MODEL_OUTPUT, INVALID_OUTPUT_ANSWER, 0.0)
            return
        ix.end("answered", g.PASSED, answer.answer, answer.confidence)

    # ------------------------------------------------------------------ generation helpers
    def _generate_structured(self, ix: Interaction, template: PromptTemplate, messages: list[dict],
                             params: GenerationParams, first: ChatResult | None = None) -> StructuredAnswer | None:
        """Call the model (unless ``first`` is given), validate the JSON answer, re-ask once if invalid."""
        result = first or self.llm.chat(messages, params=params, task=template.task,
                                        response_format=template.response_format_param, ledger=ix.ledger)
        parsed = parse_structured_answer(result.content)
        attempts = 0
        while not parsed.ok and attempts < self.settings.structured_output_repair_attempts:
            attempts += 1
            log_fields(log, "invalid structured output, asking model to repair", logging.WARNING,
                       error=parsed.error, finish_reason=result.finish_reason, attempt=attempts)
            repair = messages + [{"role": "assistant", "content": result.content or ""},
                                 {"role": "user", "content": REPAIR_INSTRUCTION}]
            result = self.llm.chat(repair, params=params, task=f"{template.task}:repair",
                                   response_format=template.response_format_param, ledger=ix.ledger)
            parsed = parse_structured_answer(result.content)
        if parsed.ok and parsed.repaired:
            log_fields(log, "structured output repaired locally", task=template.task)
        if not parsed.ok:
            log_fields(log, "structured output invalid after repair", logging.ERROR, error=parsed.error)
            return None
        return parsed.answer

    def _template(self, template_id: str, version: str) -> PromptTemplate:
        try:
            return self.prompts.get(template_id, version)
        except PromptNotFoundError:
            raise APIError(400, "PROMPT_VERSION_NOT_FOUND", f"Prompt template {template_id}@{version} does not exist",
                           {"available": self.prompts.versions(template_id)})

    def _effective_overrides(self, user: CurrentUser, overrides: Overrides | None) -> dict | None:
        if overrides is None:
            return None
        values = overrides.model_dump(exclude_none=True)
        if not values:
            return None
        if not user.is_admin:
            log_fields(log, "overrides ignored for non-admin caller", logging.WARNING, user_id=user.user_id,
                       keys=sorted(values))
            return None
        return values

    # ================================================================== completion
    def _guarded(self, ix: Interaction, pipeline, owned: OwnedAccounts) -> dict:
        try:
            pipeline()
            self._post_process(ix, owned)
        except ContentFilteredError:
            ix.end("refused", g.CONTENT_FILTERED, CONTENT_FILTERED_ANSWER)
        except LLMError as exc:
            self._fail(ix, exc.code, "error")
            raise APIError(exc.status_code, exc.code, exc.message) from exc
        except VectorStoreError as exc:
            self._fail(ix, "VECTOR_STORE_UNAVAILABLE", "error")
            raise APIError(503, "VECTOR_STORE_UNAVAILABLE", "The document index is unavailable") from exc
        except APIError as exc:
            self._fail(ix, exc.code, "error")
            raise
        except Exception:
            log.exception("assistant pipeline failed")
            self._fail(ix, "INTERNAL_ERROR", "error")
            raise
        return self._respond(ix)

    def _post_process(self, ix: Interaction, owned: OwnedAccounts) -> None:
        if ix.status in ("answered", "escalated") and ix.answer:
            check = sanitize_answer(ix.answer, owned, self.settings.bank_email_domains)
            if check.modified:
                ix.answer = check.text
                ix.output_pii_types = check.pii_types
                if ix.outcome == g.PASSED:
                    ix.outcome = g.OUTPUT_REDACTED
                log_fields(log, "answer sanitised by output guardrail", logging.WARNING, pii_types=check.pii_types,
                           redacted_accounts=len(check.redacted_accounts))
        if (ix.status == "answered" and ix.confidence is not None
                and ix.confidence < self.settings.low_confidence_threshold):
            esc = self.escalations.create(ix.user.user_id, LOW_CONFIDENCE, ix.question_masked, ix.confidence)
            ix.escalation = {"escalation_id": esc["escalation_id"], "message": esc["message"]}
            ix.status, ix.outcome = "escalated", g.ESCALATED_LOW_CONFIDENCE

    def _fail(self, ix: Interaction, code: str, status: str) -> None:
        ix.status, ix.error_code = status, code
        if ix.outcome == g.PASSED:
            ix.outcome = code
        self.audit.record(self._audit_entry(ix))

    def _respond(self, ix: Interaction) -> dict:
        self.audit.record(self._audit_entry(ix))
        return {
            "status": ix.status,
            "answer": ix.answer,
            "sources": ix.sources,
            "confidence": None if ix.confidence is None else round(float(ix.confidence), 3),
            "disclaimer": self.settings.disclaimer,
            "escalation": ix.escalation,
            "tool_calls": ix.tool_calls,
            "guardrails": {"pii_masked": ix.pii_types, "injection_detected": bool(ix.injection_rules),
                           "scope": ix.scope, "outcome": ix.outcome},
            "usage": ix.ledger.as_response(),
            "prompt_version": ix.prompt_version,
            "model": self.settings.chat_deployment if ix.ledger.llm_calls else None,
            "correlation_id": get_correlation_id(),
            "latency_ms": ix.latency_ms,
        }

    def _audit_entry(self, ix: Interaction) -> dict:
        p = ix.params
        return {
            "user_id": ix.user.user_id, "role": ix.user.role, "correlation_id": get_correlation_id(),
            "endpoint": ix.endpoint, "intent": ix.intent, "question_masked": ix.question_masked,
            "prompt_template_version": ix.prompt_version,
            "model_deployment": self.settings.chat_deployment if ix.ledger.llm_calls else None,
            "temperature": p.temperature if p else None, "top_p": p.top_p if p else None,
            "max_output_tokens": p.max_output_tokens if p else None, "top_k": ix.top_k,
            "similarity_threshold": ix.similarity_threshold, "collection": ix.collection,
            "prompt_tokens": ix.ledger.prompt_tokens, "completion_tokens": ix.ledger.completion_tokens,
            "reasoning_tokens": ix.ledger.reasoning_tokens, "total_tokens": ix.ledger.total_tokens,
            "embedding_tokens": ix.ledger.embedding_tokens, "llm_calls": ix.ledger.llm_calls,
            "estimated_cost_usd": round(ix.ledger.estimated_cost_usd, 8),
            "retrieved_sources": ix.retrieved, "tool_calls": ix.tool_calls, "guardrail_outcome": ix.outcome,
            "injection_rules": ix.injection_rules,
            "pii_types": ix.pii_types + [f"output:{t}" for t in ix.output_pii_types],
            "scope": ix.scope, "status": ix.status,
            "confidence": None if ix.confidence is None else float(ix.confidence),
            "latency_ms": ix.latency_ms, "error_code": ix.error_code, "overrides": ix.overrides,
        }
