# 00 — Service Contracts (source of truth for all services)

Fictional bank: **Kestrel Bank** (all documents and data are fictional). Currency: INR.
Language/runtime for every service: **Python 3.12, FastAPI, Pydantic v2, uvicorn (1 worker)**.

## 1. Repository layout

```
docker-compose.yml  .env.example  README.md
libs/common/common/           canonical copy of the shared helper package (see §3)
scripts/sync-common.sh        copies libs/common/common -> services/*/app/common
services/<svc>/
  Dockerfile  requirements.txt  app/__init__.py  app/main.py  app/common/ (synced copy, do not edit)
  app/... (service code)       tests/ (pytest, runnable without Docker)
prompts/  sample-docs/  eval/  docs/  postman/
```

Each service is its own codebase with its own image and its own data store. `app/common` is a
*vendored* copy of `libs/common/common` (copied, not imported across services) so each service builds
from its own folder (`build.context: ./services/<svc>`).

## 2. Network, ports, hostnames

All services listen on **port 8000** inside the Compose network. Only the gateway is published.

| Service | Hostname | Store | Host port |
|---|---|---|---|
| api-gateway | api-gateway | none | 8080 → 8000 |
| auth-service | auth-service | Postgres `auth-db` (db `auth`) | – |
| customer-service | customer-service | Postgres `customer-db` (db `customer`) | – |
| account-service | account-service | Postgres `account-db` (db `account`) | – |
| transaction-service | transaction-service | Postgres `transaction-db` (db `transaction`) | – |
| notification-service | notification-service | Postgres `notification-db` (db `notification`) + JSONL file log | – |
| document-service | document-service | Azure Blob container `bank-policies` | – |
| ai-assistant-service | ai-assistant-service | Qdrant `qdrant:6333` + Postgres `ai-db` (db `ai`, audit store) | – |
| rabbitmq | rabbitmq | – | 127.0.0.1:15672 (mgmt UI) |
| qdrant | qdrant | – | 127.0.0.1:6333 (dashboard) |

Env var for each service's DB: `DATABASE_URL=postgresql+psycopg://<user>:<pw>@<svc>-db:5432/<db>`.
Service URLs: `AUTH_SERVICE_URL=http://auth-service:8000`, `CUSTOMER_SERVICE_URL`, `ACCOUNT_SERVICE_URL`,
`TRANSACTION_SERVICE_URL`, `NOTIFICATION_SERVICE_URL`, `DOCUMENT_SERVICE_URL`, `AI_SERVICE_URL`.
Broker: `RABBITMQ_URL=amqp://<user>:<pw>@rabbitmq:5672/%2F`.

## 3. Cross-cutting rules (implemented in `app/common`)

- **App factory**: `common.app_factory.create_app(service_name, title, lifespan=None)` installs JSON
  logging, correlation-ID middleware, access log, structured error handlers and `GET /health`.
  Register dependency checks with `app.state.health_checks["db"] = lambda: db_health(engine)`;
  `/health` returns `200 {"status":"ok","service":..,"checks":{..}}` or `503 {"status":"degraded",..}`.
- **Correlation ID**: header `X-Correlation-ID`; accepted from the caller if it matches
  `^[A-Za-z0-9._:-]{1,100}$`, otherwise generated (uuid4). Echoed in every response, present in every
  log line (`correlation_id` field), forwarded on every outgoing HTTP call (`ServiceClient` does it)
  and copied into every event envelope and consumer log.
- **Errors**: every non-2xx body is
  `{"error":{"code":"UPPER_SNAKE","message":"human readable","correlation_id":"...","details":{}}}`.
  Raise `common.errors.APIError(status, code, message, details=None)`. Validation errors → 422
  `VALIDATION_ERROR` (input values are never echoed back, to avoid reflecting PII).
- **Auth**: JWT HS256 signed with `JWT_SECRET`, issuer `kestrel-auth`, 60 min expiry. Claims:
  `sub` (user_id uuid), `username`, `role` (`CUSTOMER`|`ADMIN`), `iat`, `exp`, `iss`, `jti`.
  Every service verifies the JWT locally (`Depends(get_current_user)`), the gateway additionally
  validates each token with auth-service (`GET /auth/validate`). Admin-only routes use
  `Depends(require_admin)`.
- **Internal endpoints**: paths under `/internal/...` require header `X-Internal-Token:
  $INTERNAL_SERVICE_TOKEN` (`Depends(require_internal)`). The gateway never forwards `/internal/*`
  (returns 404).
- **Sync calls**: `common.http.ServiceClient(name, base_url, timeout)` (httpx, connect timeout 2s,
  default read timeout 5s). Timeout → 504 `DOWNSTREAM_TIMEOUT`; connection failure → 503
  `DOWNSTREAM_UNAVAILABLE`; downstream error envelopes are propagated with their status and code.
- **Money**: `Numeric(14,2)` in DB, `Decimal` in code. In JSON responses amounts are **strings with 2
  decimals** (`"1500.00"`). Requests accept a number or string; must be `> 0`, `<= 1000000.00`,
  max 2 decimal places, else 422.
- **Timestamps**: ISO-8601 UTC with `Z` or `+00:00`.
- **DB**: SQLAlchemy 2.0 (sync) + psycopg 3. `common.db.make_engine`, `init_db(engine, Base)` (waits for
  DB then `create_all`). No migrations tool (prototype); schema created at startup.

## 4. Event bus

RabbitMQ topic exchange **`bank.events`** (durable). Dead-letter exchange `bank.events.dlx`; each consumer
queue `<queue>` has DLQ `<queue>.dlq`. Messages are persistent JSON, published with
`common.events.EventPublisher`. Envelope:

```json
{"event_id":"uuid","event_type":"transaction.transfer.completed","occurred_at":"2026-12-04T10:00:00Z",
 "source":"transaction-service","correlation_id":"...","data":{...}}
```

| Routing key / event_type | Producer | `data` |
|---|---|---|
| `user.registered` | auth | `{user_id, username, role}` |
| `user.login` | auth | `{user_id, username, role}` |
| `transaction.deposit.completed` | transaction (outbox) | `{transaction_id, request_id, account_number, user_id, amount, currency, balance_after}` |
| `transaction.withdrawal.completed` | transaction (outbox) | same as deposit |
| `transaction.transfer.completed` | transaction (outbox) | `{transaction_id, request_id, from_account, to_account, from_user_id, to_user_id, amount, currency, from_balance_after, to_balance_after}` |
| `document.uploaded` / `document.deleted` | document | `{name, blob_path, size, etag, uploaded_by}` |
| `ai.escalation.requested` | ai-assistant | `{escalation_id, user_id, reason, question_masked}` |

notification-service queue `notification-service.events` binds `transaction.#`, `user.login`,
`document.#`, `ai.escalation.#`. Consumers are idempotent on `event_id`.

## 5. Public API (through the gateway at http://localhost:8080)

Gateway routing (first match wins):

| Path prefix | Upstream |
|---|---|
| `/internal/*` | **blocked → 404** |
| `/auth/*` | auth-service |
| `/customers*` | customer-service |
| `/accounts/{n}/statement` | transaction-service |
| `/accounts*` | account-service |
| `/transactions*` | transaction-service |
| `/notifications*` | notification-service |
| `/documents*` | document-service |
| `/ai/*` | ai-assistant-service |
| `/health` | gateway's own health; `/health/services` aggregates every service's `/health` |
| `/`, `/ui/*` | static web UI served by the gateway |

Public (no token) routes: `POST /auth/register`, `POST /auth/login`, `GET /health*`, UI static files.
Everything else needs `Authorization: Bearer <jwt>` → 401 `UNAUTHORIZED` otherwise.
Gateway rate limit: `GATEWAY_RATE_LIMIT_PER_MINUTE` (default 120) per user (or per IP when anonymous)
→ 429 `RATE_LIMITED` with `Retry-After`. Gateway forwards `Authorization`, `X-Correlation-ID`, and adds
`X-User-Id`, `X-User-Role`, `X-Forwarded-For`.

### auth-service
- `POST /auth/register` `{username (3-32, [a-z0-9_.]), password (>=8), email?}` → 201 `{user_id, username, role:"CUSTOMER", created_at}`; 409 `USERNAME_TAKEN`.
- `POST /auth/login` `{username, password}` → 200 `{access_token, token_type:"bearer", expires_in, user_id, username, role}`; 401 `INVALID_CREDENTIALS`. Publishes `user.login`.
- `GET /auth/validate` (Bearer) → 200 `{valid:true, user_id, username, role}`; 401 otherwise (also if user disabled/deleted).
- `GET /auth/me` → user record. Admin seeded at startup from `ADMIN_USERNAME` / `ADMIN_PASSWORD`.

### customer-service
- `POST /customers` `{full_name, email, phone, date_of_birth?, address?}` → 201 profile (one per user, 409 `PROFILE_EXISTS`). `kyc_status` starts `PENDING`.
- `GET /customers/me`, `PATCH /customers/me`.
- Admin: `GET /customers`, `PUT /customers/{customer_id}/kyc` `{status: PENDING|VERIFIED|REJECTED}`.
- Internal: `GET /internal/customers/by-user/{user_id}` → profile or 404 `PROFILE_NOT_FOUND`.
- Profile JSON: `{customer_id, user_id, full_name, email, phone, date_of_birth, address, kyc_status, created_at, updated_at}`.

### account-service
- `POST /accounts` `{account_type: SAVINGS|CURRENT}` → 201 account. Requires a customer profile (calls customer-service internal; 400 `PROFILE_REQUIRED`). Account number = `KB` + 8 digits from a sequence (e.g. `KB10000001`), balance `"0.00"`, status `ACTIVE`, currency `INR`.
- `GET /accounts` → caller's accounts (admin: all). `GET /accounts/{account_number}` → owner or admin; another customer's → **403 `FORBIDDEN`**; unknown → 404 `ACCOUNT_NOT_FOUND`.
- Account JSON: `{account_number, account_type, currency, balance, status, customer_id, owner_user_id, created_at}`.
- Internal: `GET /internal/accounts/{account_number}` (same JSON); `GET /internal/accounts?owner_user_id=` (list).
- Internal: `POST /internal/postings` `{operation_id, kind: DEPOSIT|WITHDRAWAL|TRANSFER, entries:[{account_number, amount:"-100.00"|"100.00"}]}` → 200 `{operation_id, replayed:bool, balances:[{account_number, balance_after}]}`. All entries applied in **one DB transaction**, rows locked with `SELECT ... FOR UPDATE` in sorted account-number order; debit below zero → 422 `INSUFFICIENT_FUNDS` (nothing applied); unknown account → 404; inactive → 409 `ACCOUNT_NOT_ACTIVE`. `operation_id` is unique: a repeat returns the stored result with `replayed:true` and changes nothing.

### transaction-service
- `POST /transactions/deposit` `{account_number, amount, description?, request_id?}`
- `POST /transactions/withdraw` `{account_number, amount, description?, request_id?}`
- `POST /transactions/transfer` `{request_id (required, 8-64 chars), from_account, to_account, amount, description?}`
- Caller must own the debited/credited own account (deposit/withdraw account, transfer `from_account`); else 403. `to_account` may belong to anyone; same account → 400 `SAME_ACCOUNT`.
- **Idempotency**: `request_id` unique per transaction. Same `request_id` + same payload → 200 with the original result, `idempotent_replay:true`, header `Idempotent-Replayed: true`. Same id + different payload → 409 `IDEMPOTENCY_CONFLICT`. Insufficient funds → 422 `INSUFFICIENT_FUNDS` "Insufficient funds: withdrawal of X exceeds available balance".
- Result JSON: `{transaction_id, request_id, type: DEPOSIT|WITHDRAWAL|TRANSFER, status: COMPLETED|FAILED|PENDING, account_number|from_account,to_account, amount, currency, balance_after (caller's account only), description, created_at, idempotent_replay}`. Never return the counterparty's balance.
- `GET /accounts/{account_number}/statement?from=YYYY-MM-DD&to=YYYY-MM-DD&limit=100` (owner or admin) → `{account_number, from, to, count, entries:[{entry_id, transaction_id, type: DEPOSIT|WITHDRAWAL|TRANSFER_IN|TRANSFER_OUT, amount (signed), balance_after (running balance), counterparty_account, description, created_at}]}` **newest first**.
- `GET /transactions/{transaction_id}` (participant or admin).
- Events via transactional **outbox** table relayed to RabbitMQ by a background thread (transfer API never waits for notifications).

### notification-service
- `GET /notifications/me?limit=50` → `{count, items:[{notification_id, event_id, event_type, audience: USER|ADMIN, user_id, channel: IN_APP, title, message, correlation_id, created_at}]}` newest first.
- Admin: `GET /notifications?user_id=&event_type=&limit=`.

### document-service (ADMIN only)
- `POST /documents` multipart `file` (+ optional form `name`) → 201 `{name, blob_path, size, content_type, etag, sha256, uploaded_by, uploaded_at}`. Allowed: `.pdf .docx .txt .md`, max 10 MB, name `^[A-Za-z0-9._-]{1,120}$`. Overwrites same name (new etag). Publishes `document.uploaded`.
- `GET /documents` → `{container, count, items:[...same shape...]}`; `GET /documents/{name}` → file bytes; `GET /documents/{name}/metadata`; `DELETE /documents/{name}` → 204, publishes `document.deleted`.
- Internal (for ai-assistant ingestion): `GET /internal/documents` (list incl. etag/last_modified/sha256), `GET /internal/documents/{name}/content` (raw bytes, `ETag` + `Content-Type` headers).

### ai-assistant-service
- `POST /ai/chat` `{question, account_number?, overrides?}` → see §6.
- `POST /ai/explain-transactions` `{account_number?, limit: 1-20 = 3}` → tool-calling flow.
- `POST /ai/ingest` (ADMIN) `{force?: bool, names?: [..], chunk_size?, chunk_overlap?, collection?}` → ingestion report.
- `GET /ai/ingest/status`, `GET /ai/stats` (collection + chunk counts), `GET /ai/config`, `GET /ai/usage` (token + cost summary; admin all, customer own), `GET /ai/audit?limit=` (ADMIN), `GET /ai/escalations` (ADMIN).

## 6. AI response shape (`/ai/chat`, `/ai/explain-transactions`)

```json
{"status":"answered|not_found|refused|blocked|escalated",
 "answer":"...", "sources":[{"document":"fees-and-charges.docx","page":2,"chunk_id":"...","score":0.83}],
 "confidence":0.0-1.0, "disclaimer":"AI-generated information, not financial advice. ...",
 "escalation":{"escalation_id":"..","message":".."} | null,
 "tool_calls":[{"name":"get_recent_transactions","arguments":{..},"authorized":true,"rows":3}],
 "guardrails":{"pii_masked":["CARD_NUMBER"],"injection_detected":false,"scope":"in_scope","outcome":"PASSED|BLOCKED_INJECTION|REFUSED_SCOPE|REFUSED_ACTION|NOT_FOUND|..."},
 "usage":{"prompt_tokens":0,"completion_tokens":0,"reasoning_tokens":0,"total_tokens":0,"embedding_tokens":0,"estimated_cost_usd":0.0,"llm_calls":0},
 "prompt_version":"rag_answer@v3","model":"gpt-6.1-terra","correlation_id":"...","latency_ms":0}
```

## 7. Azure OpenAI notes (verified on the target deployment)

- Endpoint is the **v1** API: `OpenAI(base_url=AZURE_OPENAI_ENDPOINT, api_key=AZURE_OPENAI_API_KEY)`;
  `model=AZURE_OPENAI_CHAT_DEPLOYMENT`. Fall back to `AzureOpenAI(azure_endpoint, api_version)` if the
  endpoint does not end in `/openai/v1`.
- `gpt-6.1-terra` is a reasoning model: `temperature`/`top_p` and function tools on
  `/chat/completions` work **only with `reasoning_effort="none"`** (`AZURE_OPENAI_REASONING_EFFORT`).
  Use `max_completion_tokens` (not `max_tokens`). `response_format={"type":"json_object"}` works.
- Embeddings: `text-embedding-3-large`, 3072 dimensions (cosine).

## 8. AI experiment overrides (ADMIN only)

`POST /ai/chat` accepts an optional `overrides` object, honoured **only for ADMIN callers** (ignored with
a warning for customers). Used by `eval/run_experiments.py`:

```json
{"prompt_version":"v1|v2|v3", "temperature":0.0, "top_p":1.0, "max_output_tokens":500,
 "top_k":4, "similarity_threshold":0.75, "collection":"bank_policies_cs300", "use_rag":true,
 "reasoning_effort":"none"}
```

`use_rag:false` = model-only answer (experiment E5), using prompt `prompts/model_only.v1.yaml`.
`POST /ai/ingest` with `{"collection":"bank_policies_cs300","chunk_size":300,"chunk_overlap":40,"force":true}`
builds an alternative collection for experiment E3 without touching the default collection.
