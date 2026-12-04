# 02 — LLM Fundamentals, Token Accounting & Cost Estimate

## 1. Context Window, Tokens, Hallucination, and Why Grounding Is Required

Large Language Models process text as sub-word **tokens** rather than characters or whole words. For English banking text and INR figures, Kestrel Bank's `o200k_base` BPE tokenizer (`tiktoken`) averages roughly 3.5–4.5 characters per token, though structured tables and numbers tokenize more densely. Every API request shares a finite **context window** across the system prompt, few-shot examples, retrieved document chunks (or tool outputs), the user's question, and the generated completion. Packing too many chunks raises latency and input cost and can dilute relevant details; sizing chunks too small breaks tables away from their headers.

**Hallucination** happens when a model predicts plausible-sounding text from pretraining priors rather than verified facts. In a retail bank, hallucinating an interest rate, minimum-balance penalty, loan fee, or card-dispute deadline creates direct financial harm, customer complaints, and regulatory exposure. That is why Kestrel Bank enforces strict **grounding**: policy answers must be generated only from retrieved chunks stored in Azure Blob Storage (`bank-policies`), citations are verified against the retrieved chunk list before returning to the user, and when retrieval falls below `SIMILARITY_THRESHOLD` the service returns *"I could not find this in the bank's documents."* without asking the model to guess. Experiment E5 confirmed this empirically: RAG produced **0 of 46 unsupported claims (0.0%)**, whereas the same model without RAG produced **6 of 17 unsupported claims (35.3%)** and fabricated answers to all 4 unanswerable questions.

---

## 2. Input Limits, Token Logging, and Parameter Configuration

### Input Size Enforcement
* `MAX_INPUT_CHARS=2000` (enforced in `AssistantService._begin` in `services/ai-assistant-service/app/assistant.py`).
* Questions exceeding `MAX_INPUT_CHARS` are rejected **after PII masking** (so an oversized input cannot leave partial unmasked PII in an audit row) with HTTP `422 INPUT_TOO_LONG` and logged in `ai_audit`.
* Choosing `2000` characters (~450–550 tokens) comfortably accommodates detailed customer queries while bounding prompt injection surface and input token spend.

### Token Counting & Logging
* `ChatUsage.from_api` (`services/ai-assistant-service/app/llm/usage.py`) reads `prompt_tokens`, `completion_tokens`, `completion_tokens_details.reasoning_tokens`, and `total_tokens` directly from the Azure OpenAI `usage` response field, alongside embedding token counts from `embeddings.create`.
* `UsageLedger` aggregates tokens across multi-step flows (e.g. embedding + chat, structured-output repair, or multi-round tool calling), logs each call under logger `"llm"`, persists totals in the `ai_audit` PostgreSQL table, and returns the `usage` object in every `/ai/chat` and `/ai/explain-transactions` response.

### Configurable Generation Parameters (`temperature`, `top_p`, `max_tokens`)
Parameters follow explicit precedence (`template < global env < per-task env < admin overrides`) and are inspectable via `GET /ai/config`:

| Task | `temperature` | `top_p` | `max_output_tokens` | `reasoning_effort` | Rationale |
|---|---|---|---|---|---|
| `rag_answer@v2` | `0.3` | `1.0` | `500` | `none` | Policy Q&A needs deterministic, consistent answers (E2 showed consistency `0.989` at `0.3` vs `0.919` at `1.0`). `500` tokens suffices for concise 2–5 sentence JSON answers. |
| `explain_transactions@v1` | `0.3` | `1.0` | `500` | `none` | Keeps transaction summaries factual and concise without inventing figures. |
| `model_only@v1` | `0.3` | `1.0` | `500` | `none` | Held constant for controlled Experiment E5 comparison against RAG. |

> **Reasoning model compatibility note:** `gpt-6.1-terra` is a reasoning model that rejects `temperature`, `top_p`, and function tools on `/chat/completions` unless `AZURE_OPENAI_REASONING_EFFORT=none` is set, and requires `max_completion_tokens` instead of `max_tokens` (`services/ai-assistant-service/app/llm/client.py`).

---

## 3. Cost Estimate per 1,000 Questions (From Live Token Logs)

Configured pricing rates (USD per 1M tokens, `.env` / `GET /ai/config`):
* Chat input (`gpt-6.1-terra`): **`$1.25` / 1M tokens** (`PRICE_CHAT_INPUT_PER_1M`)
* Chat output (`gpt-6.1-terra`): **`$10.00` / 1M tokens** (`PRICE_CHAT_OUTPUT_PER_1M`)
* Embeddings (`text-embedding-3-large`): **`$0.13` / 1M tokens** (`PRICE_EMBEDDING_PER_1M`)

### Measured Cost from `GET /ai/usage` (Cumulative Evaluation + Smoke Traffic)
Across **554 logged requests** (`436` reaching the LLM, `439` total chat completions):
* Prompt tokens: `1,329,910` (`$1.6624`)
* Completion tokens: `30,493` (`$0.3049`)
* Query embedding tokens: `9,626` (`$0.0013`)
* Total measured cost: **`$1.968569`** (`$0.003553` average per question across all requests)
* **Projected cost per 1,000 questions (live `/ai/usage`):** **`$3.5534`**

### Measured Cost Under Final Production Configuration (`chunk=1000/130`, `top_k=8`, `threshold=0.3`, `rag_answer@v2`)
From `eval/results/20261204-111115_final_config.csv` (35 mixed evaluation questions including guardrail blocks, unanswerable queries, PII, and multi-document RAG):
* Total tokens (35 questions): `137,176` chat tokens (`3,919.3` average tokens/question)
* Total cost (35 questions): **`$0.185734`** (`$0.005307` average per question)
* **Estimated cost per 1,000 questions (final config):** **`$5.31`** (and for pure `top_k=8` RAG queries without pre-LLM guardrail blocks, `$0.149920 / 22 = $6.81` per 1,000 queries; choosing `rag_answer@v2` over `v3` saves ~527 prompt tokens per call, and pre-LLM guardrails cost `$0.00` per blocked/refused request).
