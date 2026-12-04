# Project Progress Tracker — Kestrel Bank GenAI Capstone

_Last updated: 2026-12-04. Status key:_ ✅ done & verified on the VM · 🟡 built locally / ready · ⏳ in progress · ⬜ not started

**Where we are:** All microservices, unit tests (**507/507 passing**), Azure VM Docker Compose deployment (**16/16 healthy**), end-to-end smoke tests (**40/40 passing**), Blob ingestion + non-duplicating re-ingestion, controlled experiments (`E1`–`E5` + `TS`), final quality gate (**97.1% accuracy, 100% guardrails, 100% format compliance**), OpenAPI export, and documentation deliverables are complete.

---

## 1. Environment & setup

| Item | Status | Notes |
|---|---|---|
| Azure VM reachable by SSH key | ✅ | `azureuser@64.236.212.37`, Ubuntu 24.04, 2 vCPU / 7.7 GB + 4 GB swap |
| Docker Engine + Compose on VM | ✅ | Docker 29.10.1, Compose v5.8.1 |
| Azure OpenAI chat (`gpt-6.1-terra`) | ✅ | Verified; uses `reasoning_effort=none` for temperature/top_p and tools |
| Azure OpenAI embeddings (`text-embedding-3-large`) | ✅ | 3072 dims (cosine) |
| Azure Blob container `bank-policies` | ✅ | 6 core policy docs uploaded & verified via `document-service` |
| `.env` (git-ignored) with all secrets | ✅ | Synced to VM securely; never committed to Git |
| GitHub repository | ✅ | Pushed to `https://github.com/kickassakash/bank-genai-capstone.git` |

## 2. Microservices (brief §3)

| Service | Status | Unit tests |
|---|---|---|
| api-gateway (routing, JWT check via auth-service, rate limit, web UI) | ✅ | 36 |
| auth-service (register, login, JWT, roles, admin seed) | ✅ | 47 |
| customer-service (profile, KYC) | ✅ | 49 |
| account-service (accounts, atomic idempotent postings) | ✅ | 23 |
| transaction-service (deposit/withdraw/transfer, statement, outbox events) | ✅ | 23 |
| notification-service (RabbitMQ consumer, idempotent) | ✅ | 20 |
| document-service (Azure Blob upload/list/fetch/delete, ADMIN) | ✅ | 49 |
| ai-assistant-service (RAG, tools, guardrails, audit) | ✅ | 207 |
| Evaluation tooling (eval set, experiment runner, smoke test) | ✅ | 53 |
| Own DB per service, RabbitMQ, Qdrant in Compose | ✅ | 16 containers healthy on VM |
| /health everywhere, structured JSON errors, correlation IDs | ✅ | Verified live (`smoke_test.py`) |

## 3. Core banking acceptance checks (brief §4)

| ID | Check | Status |
|---|---|---|
| B1 | Register/login → JWT; 401 without token, 200 with | ✅ |
| B2 | Profile + open savings/current account, number generated, balance 0 | ✅ |
| B3 | Deposit/withdraw; overdraw rejected with clear message | ✅ |
| B4 | Atomic transfer; repeating request ID does not double-debit | ✅ |
| B5 | Statement with date filter, newest first, running balance | ✅ |
| B6 | Notification recorded after transfer, API doesn't wait | ✅ |
| B7 | Customer A cannot see B's account (403) | ✅ |

## 4. Generative AI requirements (brief §5)

| Topic | Item | Status |
|---|---|---|
| 5.1 Intro to GenAI | `docs/01-use-cases.md` (6 use cases, selected 2, what AI must not do) | ✅ |
| 5.2 LLM fundamentals | Token logging per call, input limit, configurable params, cost estimate | ✅ |
|  | `docs/02-llm-fundamentals.md` (measured `$3.55–$5.31` per 1,000 questions) | ✅ |
| 5.3 Prompts & APIs | Versioned templates in `prompts/` (rag_answer v1/v2/v3, explain v1, model_only v1) | ✅ |
|  | Few-shot, validated JSON output, function calling with ownership check, 429/timeout/content-filter handling | ✅ |
| 5.4 RAG | Sample corpus: 6 docs (PDF/DOCX/TXT) + 1 demo doc uploaded to Blob (`bank-policies`) | ✅ |
|  | Ingestion (extract, chunk, embed, Qdrant, re-ingest without duplicates) | ✅ |
|  | Query with citations; "not found" below calibrated threshold (`0.3`) | ✅ |
| 5.5 Experiments | Eval set (35 questions) + `E1`–`E5` + `TS` run, `docs/05-experiments.md` populated, final config applied | ✅ |
| 5.6 Governance | PII masking, injection block, scope check, grounding, content filter, no leakage, disclaimer | ✅ |
|  | Audit log, per-user AI rate limit, human escalation | ✅ |
|  | `docs/06-governance.md` + guardrail test results + sanitized audit sample | ✅ |

## 5. Deliverables (brief §6)

| # | Deliverable | Status |
|---|---|---|
| D1 | Working app, all services running via Compose | ✅ |
| D2 | Architecture document (`docs/architecture.md`) | ✅ |
| D3 | API collection (`postman/kestrel-bank.postman_collection.json` + `postman/openapi.json`) | ✅ |
| D4 | `docker-compose.yml`, Dockerfiles, `.env.example`, `README.md` | ✅ |
| D5 | Prompt templates with versions (`prompts/`) | ✅ |
| D6 | RAG evidence (`docs/04-rag-evidence.md` + live demo lifecycle verified) | ✅ |
| D7 | Experiment log + evaluation set (`docs/05-experiments.md` + `eval/results/`) | ✅ |
| D8 | Governance note + guardrail test results (`docs/06-governance.md`) | ✅ |
| D9 | Presentation + demo runbook (`docs/presentation.md`) | ✅ |

## 6. Submission checklist (brief Appendix E)

- [x] Repository link with commit history
- [x] README tested on a clean clone
- [x] `docker compose up` starts every service
- [x] All core banking acceptance checks pass (B1–B7) — `scripts/smoke_test.py`
- [x] Five or more documents present in Azure Blob Storage
- [x] Vector DB populated; re-ingestion does not duplicate chunks
- [x] Cited answers and "not found" behaviour demonstrated
- [x] Token usage logged for every AI call
- [x] PII masking and injection blocking demonstrated
- [x] Audit log sample included, with no unmasked PII
- [x] Experiment log with E1–E5 and a final configuration
- [x] No secrets in the repository (checked)
- [x] Architecture document, governance note and Postman/OpenAPI collection included
