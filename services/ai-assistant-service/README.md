# ai-assistant-service

Kestrel Bank's GenAI assistant: RAG answers over the bank's documents (Azure OpenAI + Qdrant),
transaction explanation with function calling, guardrails, audit and cost governance.
Contract: `docs/00-contracts.md` §5-§8. Prompts: `prompts/` (see `prompts/README.md`).

## Request pipeline (`POST /ai/chat`)

```
rate limit (per user, sliding 60 s) -> MAX_INPUT_CHARS -> PII masking (card/Aadhaar/phone/email/PAN)
 -> prompt-injection rules -> intent
    human hand-off ............ escalated (row + ai.escalation.requested event), no model call
    scope rules ............... refused: REFUSED_ACTION / REFUSED_DATA_ACCESS / REFUSED_SCOPE, no model call
    transaction explanation ... function calling: get_recent_transactions (ownership-checked, caller JWT)
    policy question ........... embed -> Qdrant top-k -> threshold -> (none: not_found, no chat call)
                                 -> prompt rag_answer@vN -> JSON {answer, sources, confidence} (pydantic,
                                 repair/re-ask) -> grounding: citations must match retrieved chunks
 -> output guard (PII masking, foreign account redaction) -> low confidence => escalated
 -> disclaimer -> ai_audit row + "ai_audit" log line (masked text only)
```

## Code map

| Module | Responsibility |
|---|---|
| `app/main.py`, `app/container.py` | app factory, lifespan, dependency wiring, health checks |
| `app/api.py`, `app/schemas.py` | endpoints and request/response models |
| `app/assistant.py` | orchestration of the pipeline above (`Interaction` = response + audit state) |
| `app/llm/client.py` | Azure OpenAI chat/embeddings, retry + back-off (429 Retry-After, timeouts, 5xx), content filter |
| `app/llm/usage.py`, `app/llm/structured.py` | token/cost accounting; JSON output validation and repair |
| `app/prompts.py` | YAML template registry, validation, parameter precedence |
| `app/rag/` | `extract` (per page), `chunker` (tiktoken o200k_base), `ingest`, `vectorstore`, `retrieve` |
| `app/guardrails/` | `pii`, `injection`, `scope`, `output` (grounding, redaction) |
| `app/intent.py`, `app/tools.py` | intent routing; tool schema + ownership-enforcing executor |
| `app/audit.py`, `app/ratelimit.py`, `app/escalation.py` | governance |
| `app/document_events.py` | optional auto-ingest on `document.uploaded` / `document.deleted` |

## Configuration (beyond `docker-compose.yml`)

| Variable | Default | Purpose |
|---|---|---|
| `AI_ADMIN_RATE_LIMIT_PER_MINUTE` | 300 | ADMIN limit (experiment runs) |
| `SCOPE_LLM_CLASSIFIER` | false | LLM classifier for "ambiguous" questions |
| `AI_MAX_TOOL_ROUNDS` | 3 | max function-calling rounds |
| `STRUCTURED_OUTPUT_REPAIR_ATTEMPTS` | 1 | re-asks when JSON output is invalid |
| `PROMPT_MODEL_ONLY_VERSION` / `PROMPT_SCOPE_VERSION` | v1 | active template versions |
| `<TASK>_TEMPERATURE` / `_TOP_P` / `_MAX_OUTPUT_TOKENS` | – | per-task overrides, e.g. `EXPLAIN_TRANSACTIONS_MAX_OUTPUT_TOKENS=800` |
| `AZURE_OPENAI_BACKOFF_BASE_SECONDS` / `_BACKOFF_MAX_SECONDS` / `_RETRY_AFTER_MAX_SECONDS` | 1 / 20 / 30 | retry tuning |
| `EMBEDDING_BATCH_SIZE`, `DOCX_WORDS_PER_PAGE` | 64, 500 | ingestion |
| `AI_AUTO_INGEST_ON_DOCUMENT_EVENTS` | false | consume `document.*` events |
| `AI_DISCLAIMER`, `BANK_EMAIL_DOMAINS`, `QDRANT_API_KEY` | – | misc |

`SIMILARITY_THRESHOLD`: text-embedding-3-large cosine scores for relevant passages are typically
0.35-0.65; every query logs its top scores (`retrieval completed`) so the threshold can be calibrated.

## Tests

```
pip install -r requirements-dev.txt
pytest -q
```
No Docker or network needed: SQLite, in-memory Qdrant, fake Azure OpenAI and fake downstream services.
