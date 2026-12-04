# Kestrel Bank — System Architecture Document

**Version:** 1.0 · **Date:** 2026-12-04 · **Runtime:** Python 3.12, FastAPI, Pydantic v2, PostgreSQL 16, RabbitMQ 3.13, Qdrant v1.20.3, Azure OpenAI, Azure Blob Storage

---

## 1. Architectural Overview & Principles

Kestrel Bank replaces a legacy banking monolith with **eight independently deployable microservices** orchestrated via `docker-compose.yml` (16 containers total: 8 application services, 6 PostgreSQL instances, RabbitMQ, and Qdrant). Only `api-gateway` exposes an HTTP port (`127.0.0.1:8080`); all backend services, databases, and brokers communicate on the private Docker bridge network.

Core design invariants:
1. **Strict database-per-service ownership:** No two services connect to the same database or share tables. Cross-service reads use internal HTTP endpoints (`/internal/*`, protected by `X-Internal-Token` and blocked at the gateway).
2. **Eventual consistency via transactional outbox + RabbitMQ:** Financial state changes commit locally and write an outbox row in the same ACID transaction; `notification-service` consumes domain events asynchronously without blocking the money-movement API.
3. **Zero-trust propagation:** Every request enters through `api-gateway`, receives/echoes an `X-Correlation-ID`, validates its HS256 JWT with `auth-service`, and every backend service re-verifies JWT signatures and resource ownership (`403 FORBIDDEN` on cross-customer access).
4. **Grounded & governed GenAI:** `ai-assistant-service` isolates all Azure OpenAI, Qdrant, prompt versioning, PII masking, injection/scope guardrails, and audit logging behind `/ai/*`.

---

## 2. Service & Data Topology

```mermaid
flowchart TB
    Client["Client / Web UI (/ui/) / Postman"] --> GW["api-gateway (:8080)"]
    GW -->|"JWT validate (/auth/validate)"| AUTH["auth-service"]
    GW --> CUST["customer-service"]
    GW --> ACCT["account-service"]
    GW --> TXN["transaction-service"]
    GW --> NOTIF["notification-service"]
    GW --> DOC["document-service (ADMIN)"]
    GW --> AI["ai-assistant-service"]

    AUTH --- AUTHDB[("auth-db (Postgres)")]
    CUST --- CUSTDB[("customer-db (Postgres)")]
    ACCT --- ACCTDB[("account-db (Postgres)")]
    TXN --- TXNDB[("transaction-db + outbox")]
    NOTIF --- NOTIFDB[("notification-db + JSONL")]
    AI --- AIDB[("ai-db: ai_audit, ingestion_state, escalations")]
    AI --- QDRANT[("Qdrant (bank_policies)")]

    ACCT -->|"/internal/customers/by-user"| CUST
    TXN -->|"/internal/postings & /internal/accounts"| ACCT
    AI -->|"/internal/accounts & /accounts/statement"| ACCT
    AI -->|"/internal/documents (ingest)"| DOC
    AI -->|"/accounts/{id}/statement"| TXN

    DOC --> BLOB["Azure Blob Storage (bank-policies)"]
    AI --> AOAI["Azure OpenAI (gpt-6.1-terra & text-embedding-3-large)"]

    AUTH -->|"user.registered, user.login"| RMQ["RabbitMQ (bank.events + DLX)"]
    TXN -->|"OutboxRelay: transaction.*.completed"| RMQ
    DOC -->|"document.uploaded / deleted"| RMQ
    AI -->|"ai.escalation.requested"| RMQ
    RMQ -->|"notification-service.events"| NOTIF
```

---

## 3. Microservice Boundaries & Data Ownership

| Service | Own Store & Tables / Collections | Public Endpoints (via Gateway) | Internal Endpoints (`X-Internal-Token`) |
|---|---|---|---|
| **api-gateway** | None (in-memory auth cache & rate limiter) | `/health`, `/health/services`, `/ui/*`, proxy to all public prefixes | Blocks `/internal/*` with `404` |
| **auth-service** | `auth-db`: `users` | `POST /auth/register`, `POST /auth/login`, `GET /auth/validate`, `GET /auth/me` | — |
| **customer-service** | `customer-db`: `customers` | `POST /customers`, `GET/PATCH /customers/me`, `GET /customers`, `PUT /customers/{id}/kyc` | `GET /internal/customers/by-user/{user_id}` |
| **account-service** | `account-db`: `accounts`, `postings`, `account_number_seq` | `POST /accounts`, `GET /accounts`, `GET /accounts/{account_number}`, `PUT /accounts/{id}/status` | `GET /internal/accounts`, `GET /internal/accounts/{id}`, `POST /internal/postings` |
| **transaction-service** | `transaction-db`: `transactions`, `ledger_entries`, `outbox` | `POST /transactions/{deposit,withdraw,transfer}`, `GET /transactions/{id}`, `GET /accounts/{id}/statement` | — |
| **notification-service** | `notification-db`: `notifications` + `/data/notifications.jsonl` | `GET /notifications/me`, `GET /notifications` (ADMIN) | — |
| **document-service** | Azure Blob Storage container `bank-policies` | `POST /documents`, `GET /documents`, `GET /documents/{name}`, `GET /documents/{name}/metadata`, `DELETE /documents/{name}` | `GET /internal/documents`, `GET /internal/documents/{name}/content` |
| **ai-assistant-service** | `ai-db` (`ai_audit`, `ingestion_state`, `escalations`) + Qdrant (`bank_policies`) | `POST /ai/chat`, `POST /ai/explain-transactions`, `POST /ai/ingest`, `GET /ai/ingest/status`, `GET /ai/stats`, `GET /ai/config`, `GET /ai/usage`, `GET /ai/audit`, `GET /ai/escalations` | — |

### Why Separate Databases?
Sharing one database invites cross-service SQL joins, implicit coupling to another team's schema, and lock contention between banking ledgers and AI audit logs. With separate databases, `account-service` can hold strict `SELECT ... FOR UPDATE` locks on `accounts` and enforce a database-level `CHECK (balance >= 0)` constraint without ever competing with AI logging or notification writes, and each service can scale or migrate storage independently.

---

## 4. Core Banking & Event-Driven Flows

### Atomic & Idempotent Money Transfer (`B3`, `B4`, `B6`)

```mermaid
sequenceDiagram
    participant C as Client
    participant GW as api-gateway
    participant TXN as transaction-service
    participant ACCT as account-service
    participant RMQ as RabbitMQ (bank.events)
    participant NOTIF as notification-service

    C->>GW: POST /transactions/transfer (request_id, from, to, amount)
    GW->>TXN: Forward + Bearer JWT + X-Correlation-ID
    TXN->>TXN: Verify request_id (replay -> 200; hash mismatch -> 409)
    TXN->>ACCT: POST /internal/postings (operation_id, entries)
    Note over ACCT: Single DB txn: lock accounts sorted by account_number<br/>check balance >= 0, record Posting(operation_id)
    ACCT-->>TXN: 200 {balances} (or 422 INSUFFICIENT_FUNDS)
    Note over TXN: Single DB txn: mark COMPLETED,<br/>write 2 LedgerEntries + 1 OutboxEvent
    TXN-->>GW: 201 {transaction_id, balance_after (caller only), idempotent_replay: false}
    GW-->>C: 201 + X-Correlation-ID
    TXN->>RMQ: OutboxRelay (FOR UPDATE SKIP LOCKED) publishes transaction.transfer.completed
    RMQ->>NOTIF: Deliver to notification-service.events
    NOTIF->>NOTIF: Dedupe on (event_id, audience, user_id), insert inbox + JSONL
```

* **Idempotency at two layers:** `transaction-service` hashes the normalized payload (`request_hash`) against unique `request_id` (returning `200` + `Idempotent-Replayed: true` on identical retry, `409 IDEMPOTENCY_CONFLICT` on payload mismatch). Downstream, `account-service` stores `Posting(operation_id)` atomically with the balance updates so a network timeout cannot double-debit.
* **Resilience if `notification-service` or RabbitMQ is down:** Transfers still complete immediately (`201`) because `OutboxEvent` rows sit safely in `transaction-db`. `OutboxRelay` retries with exponential backoff (up to `30s`), and RabbitMQ persists messages in durable queues with a dead-letter exchange (`bank.events.dlx` → `notification-service.events.dlq`) for malformed events.

---

## 5. Generative AI & RAG Architecture

### Ingestion Pipeline (Blob → Qdrant)
1. An ADMIN uploads `.pdf`, `.docx`, `.txt`, or `.md` files via `POST /documents` (`document-service` validates MIME/magic bytes and size ≤ 10 MB, computes SHA-256, uploads to Azure Blob `bank-policies`, and emits `document.uploaded`).
2. `POST /ai/ingest` lists blobs via `/internal/documents`, skips any blob whose `(etag, sha256, chunk_size, chunk_overlap)` matches Postgres `ingestion_state` (zero duplicate vectors and zero unnecessary embedding calls), extracts text page-by-page (`pypdf`, `python-docx` paragraphs + tables), chunks with `tiktoken` (`o200k_base`, `1000` tokens, `130` overlap, never crossing page boundaries), embeds via Azure OpenAI `text-embedding-3-large` (3072-dim cosine), and upserts deterministic UUIDv5 point IDs into Qdrant (`bank_policies`).
3. Deleted blobs are automatically purged from Qdrant and `ingestion_state`.

### Query & Guardrail Pipeline (`POST /ai/chat` & `POST /ai/explain-transactions`)

```mermaid
flowchart LR
    Q["User Question"] --> RL["Per-user Rate Limit (10/min)"]
    RL --> LEN["Length <= 2000 chars"]
    LEN --> PII["PII Masking (Card, Aadhaar, Phone, Email, PAN)"]
    PII --> INJ["Prompt Injection Rules (11 regex + squashed + base64)"]
    INJ -->|detected| BLK["BLOCKED_INJECTION (0 LLM calls)"]
    INJ -->|clean| INT["Intent + Scope Check"]
    INT -->|human handoff| ESC["Escalation DB + RabbitMQ event"]
    INT -->|action / other user / off-topic| REF["REFUSED_* (0 LLM calls)"]
    INT -->|explain_transactions| TOOL["Azure OpenAI Tool Calling: get_recent_transactions(account_id)"]
    INT -->|policy_question| RET["Embed + Qdrant Top-K (8) >= 0.30"]
    RET -->|0 chunks above 0.30| NF["not_found (0 chat calls)"]
    RET -->|chunks found| LLM["Azure OpenAI gpt-6.1-terra (rag_answer@v2, JSON)"]
    LLM --> VAL["Pydantic JSON + Grounding Check (chunk match)"]
    TOOL --> OUT["Output PII Mask + Foreign Account Redaction + Disclaimer"]
    VAL --> OUT
    OUT --> AUD["ai_audit Postgres row + JSON log"]
```

* **Why function calling instead of injecting all transactions into the prompt:** `explain_transactions@v1` only declares `get_recent_transactions(account_id, limit)`. When the model requests the tool, `ToolExecutor` validates the authenticated caller's ownership via `account-service` and queries `transaction-service` with the caller's own JWT—guaranteeing the model never receives unauthorized accounts and only receives the exact slice requested.

---

## 6. Cross-Cutting Concerns & Moving to a Managed Cloud Environment

* **Correlation IDs & Structured Errors:** `libs/common` (synced into every service via `scripts/sync-common.sh`) propagates `X-Correlation-ID` across every HTTP hop (`ServiceClient`), RabbitMQ message envelope, and JSON log line (`{"ts","level","service","correlation_id","msg",...}`). Every non-2xx response uses `{"error":{"code","message","correlation_id","details"}}` without echoing raw inputs.
* **Moving from Docker Compose to Managed Cloud (AKS / Azure Container Apps):**
  * **Secrets:** Replace `.env` with **Azure Key Vault** + Managed Identity (eliminating static storage connection strings and OpenAI keys from environment files).
  * **Data & State:** Replace container Postgres instances with **Azure Database for PostgreSQL Flexible Server** (one logical database per microservice), container RabbitMQ with **Azure Service Bus**, and single-node Qdrant with managed Qdrant Cloud or Azure AI Search; move rate limiters to **Azure Managed Redis**.
  * **Scaling & Monitoring:** Deploy stateless FastAPI services behind Azure Application Gateway / Container Apps ingress with HPA on CPU/request latency, ship structured JSON logs and OpenTelemetry traces (keyed by `correlation_id`) to **Azure Monitor / Log Analytics**, and alert on 5xx spikes, RabbitMQ DLQ depth, `ai_audit` cost/token anomalies, and injection/escalation rates.
