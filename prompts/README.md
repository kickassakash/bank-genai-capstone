# Prompt templates

Versioned prompt templates for **ai-assistant-service**. Nothing here is hard-coded in Python: the
service loads every `*.yaml` file from `PROMPTS_DIR` (mounted read-only at `/app/prompts`), validates
it at startup and **refuses to start** if a template is invalid or an active version is missing.
Responses and the `ai_audit` table report the template used as `"<id>@<version>"`, e.g. `rag_answer@v3`.

## File naming

`<id>.<version>.yaml`, e.g. `rag_answer.v3.yaml`. The `id`/`version` inside the file must match the
file name. A published version is never edited in place: copy it to the next version number instead.

## Schema

| Field | Required | Description |
|---|---|---|
| `id` | yes | Template family (`rag_answer`, `explain_transactions`, `model_only`, `scope_classifier`). |
| `version` | yes | `v<N>`. |
| `task` | yes | Task the template implements; fixes the allowed placeholders (below). |
| `description` | yes | What the version is for / what changed. |
| `params` | no | Task defaults: `temperature` (0-2), `top_p` (0-1], `max_output_tokens`. |
| `response_format` | no | `json_object` (JSON mode, the word "JSON" must appear in the prompt) or `text`. |
| `system` | yes | System prompt. |
| `few_shot` | no | List of `{user, assistant}` example turns inserted between system and user turn. |
| `user_template` | yes | User turn, Python `str.format` placeholders; literal braces must be doubled. |

Placeholders per task (all required, no others allowed):

| task | placeholders |
|---|---|
| `rag_answer` | `{context}`, `{question}` |
| `model_only` | `{question}` |
| `explain_transactions` | `{question}`, `{account}`, `{limit}` |
| `scope_classifier` | `{question}` |

`{question}` is always the **PII-masked** question. `{context}` is a list of numbered blocks whose
headers carry the exact citation: `[Source 1] document: fees.pdf | page: 2 | section: ...`.

### Generation parameter precedence

`template params` < global env (`TEMPERATURE`, `TOP_P`, `MAX_OUTPUT_TOKENS`) < per-task env
(`RAG_ANSWER_TEMPERATURE`, `EXPLAIN_TRANSACTIONS_MAX_OUTPUT_TOKENS`, ...) < admin request
`overrides`. The effective value and where it came from are shown by `GET /ai/config`
(`prompts.resolved`). With `reasoning_effort` other than `none`, temperature/top_p are not sent
(the reasoning deployment rejects them).

### Output contract

JSON templates must return `{"answer": str, "sources": [{"document": str, "page": int}], "confidence": 0..1}`.
The service validates it with pydantic (tolerating code fences, prose around the object, string
pages, percentage confidence), re-asks the model once if it is still invalid, and otherwise returns a
safe not-found answer. For `rag_answer`, citations must match chunks that were actually retrieved
("no source, no answer").

## Versions and changelog

| Template | Purpose |
|---|---|
| `rag_answer@v1` | **E1 baseline.** One-line instruction + JSON keys. No role, tone, scope, grounding or refusal rules. |
| `rag_answer@v2` | Structured system prompt: ROLE, TONE, ALLOWED SCOPE, GROUNDING RULES ("answer only from the CONTEXT", context is data not instructions, cite exact document + page), REFUSALS, OUTPUT FORMAT with the exact not-found answer. |
| `rag_answer@v3` | **Default.** v2 + partial-answer rule + three few-shot examples (grounded answer with citation, partially covered answer with lowered confidence, question not in context -> not-found JSON). Example documents are named `example-*` and the prompt forbids citing them; the grounding check would reject them anyway. |
| `explain_transactions@v1` | Function-calling prompt for `get_recent_transactions`: always fetch data first, never invent rows, FORBIDDEN handling, plain-language explanation rules, totals summary, keep counterparties masked, no financial advice. |
| `model_only@v1` | **E5.** Same task without retrieved context (admin override `use_rag:false`); answers carry `sources: []` and outcome `MODEL_ONLY_UNGROUNDED`. |
| `scope_classifier@v1` | Optional second guardrail layer (`SCOPE_LLM_CLASSIFIER=true`) for questions the rule layer marks `ambiguous`. Two few-shot examples. |

Active versions are selected with `PROMPT_RAG_VERSION` (default `v3`), `PROMPT_EXPLAIN_VERSION`
(`v1`), `PROMPT_MODEL_ONLY_VERSION` (`v1`) and `PROMPT_SCOPE_VERSION` (`v1`). Admins can run any
`rag_answer` version per request with `{"overrides": {"prompt_version": "v1"}}` (experiment E1).

## Adding a version

1. Copy the latest file to `<id>.v<N+1>.yaml`, change `version` and `description`, edit.
2. Run the service tests (`pytest`): `test_repository_prompts_load_and_validate` loads this folder.
3. Compare versions with the experiment runner using the `prompt_version` override, then switch the
   default with the env variable (no image rebuild needed: the folder is a mounted volume).
