# Kestrel Bank — AI-Enabled Banking Microservices Capstone

**Kestrel Bank** is a prototype retail banking platform built as eight Python 3.12 / FastAPI microservices behind a single API gateway, enriched with a grounded Generative AI Assistant powered by **Azure OpenAI** (`gpt-6.1-terra` chat + `text-embedding-3-large` embeddings), **Azure Blob Storage**, **Qdrant**, **PostgreSQL**, and **RabbitMQ**.

> *Disclaimer: Kestrel Bank is a fictional Indian retail bank created for the EY AI Training Programme (Assessment 2). All policies, fees, accounts, and customer data are fictional.*

---

## Architecture Overview

| Service | Responsibility | Own Data Store |
|---|---|---|
| `api-gateway` | Single entry point (`:8080`), routing, JWT check via `auth-service`, sliding-window rate limit, static web UI (`/ui/`) | None |
| `auth-service` | Registration, login, HS256 JWT issue & validation, `CUSTOMER` / `ADMIN` roles, startup admin seed, `user.login` events | PostgreSQL (`auth-db`) |
| `customer-service` | Customer profile and KYC status (`PENDING` / `VERIFIED` / `REJECTED`) | PostgreSQL (`customer-db`) |
| `account-service` | Open `SAVINGS`/`CURRENT` accounts (`KB10000001`…), balance view, atomic & idempotent internal postings (`SELECT ... FOR UPDATE`) | PostgreSQL (`account-db`) |
| `transaction-service` | Deposit, withdraw, atomic idempotent transfer (`request_id`), date-filtered running-balance statements, transactional outbox | PostgreSQL (`transaction-db`) |
| `notification-service` | Idempotent RabbitMQ consumer (`bank.events` → `notification-service.events` + DLQ) for transfers, logins, documents, escalations | PostgreSQL (`notification-db`) + JSONL log |
| `document-service` | ADMIN-only upload/list/download/delete of policy documents (`.pdf`, `.docx`, `.txt`, `.md`) in Azure Blob Storage | Azure Blob Storage (`bank-policies`) |
| `ai-assistant-service` | RAG Q&A, versioned YAML prompts (`prompts/`), function calling (`get_recent_transactions`), PII/injection/scope/grounding guardrails, audit & escalations | Qdrant (`bank_policies`) + PostgreSQL (`ai-db`) |

See [docs/architecture.md](docs/architecture.md) for full diagrams, data ownership, event flows, and managed-cloud migration notes.

---

## Prerequisites

1. **Docker Engine & Docker Compose v2** (`docker compose version`)
2. **Python 3.12+** (only stdlib is required to run `scripts/smoke_test.py` and `scripts/upload_sample_docs.py`; `eval/requirements.txt` is needed for evaluation/experiments)
3. **Azure OpenAI resource** (Microsoft Foundry / Azure OpenAI) with:
   * A **chat completion deployment** (e.g., `gpt-6.1-terra` — note `AZURE_OPENAI_REASONING_EFFORT=none` is required when using `temperature`, `top_p`, and tool calling)
   * An **embedding deployment** (e.g., `text-embedding-3-large`, 3072 dimensions)
4. **Azure Storage Account** with a Blob container named `bank-policies`

### Creating the Azure Resources (Quick Setup)

1. **Azure OpenAI deployments (Azure Portal / Foundry):**
   * Create or open an Azure OpenAI / Foundry resource and deploy:
     1. Chat model (e.g. `gpt-6.1-terra` or `gpt-4o`) → copy the deployment name to `AZURE_OPENAI_CHAT_DEPLOYMENT`.
     2. Embedding model (`text-embedding-3-large`) → copy the deployment name to `AZURE_OPENAI_EMBEDDING_DEPLOYMENT`.
   * From **Keys and Endpoint**, copy the **Endpoint** (`https://<your-resource>.openai.azure.com/openai/v1` for the v1 API, or `https://<your-resource>.openai.azure.com/` with `AZURE_OPENAI_API_VERSION` set) and **API Key**.
2. **Azure Blob Storage container:**
   * Create a Storage Account (Standard LRS is sufficient), open **Containers** → **+ Container** → name it `bank-policies` (Private access).
   * From **Access keys**, copy the **Connection string** to `AZURE_STORAGE_CONNECTION_STRING`.

---

## Quick Start (Clean Clone → Running Stack)

1. **Clone the repository and create `.env`:**
   ```bash
   git clone https://github.com/kickassakash/bank-genai-capstone.git
   cd bank-genai-capstone
   cp .env.example .env        # or run: bash scripts/init-env.sh
   ```
   Fill in your Azure OpenAI and Azure Storage credentials and local passwords (`POSTGRES_PASSWORD`, `RABBITMQ_PASSWORD`, `ADMIN_PASSWORD`, `JWT_SECRET`, `INTERNAL_SERVICE_TOKEN`) in `.env`. If you are on Linux/macOS, `bash scripts/init-env.sh` auto-generates random local secrets for you. **Never commit `.env`.**

2. **(Optional) Verify Azure connectivity before starting Compose:**
   ```bash
   docker run --rm --env-file .env -v "$PWD/scripts:/s" python:3.12-slim \
     sh -c "pip install -q openai azure-storage-blob && python /s/check_azure.py"
   ```

3. **Start the entire 16-container stack with one command:**
   ```bash
   docker compose up -d --build
   ```
   Wait until all services report healthy:
   ```bash
   docker compose ps
   curl -s http://localhost:8080/health/services | python3 -m json.tool
   ```
   * **Web UI:** [http://localhost:8080/ui/](http://localhost:8080/ui/)
   * **RabbitMQ Management:** [http://localhost:15672](http://localhost:15672) (bound to `127.0.0.1`)
   * **Qdrant Dashboard:** [http://localhost:6333/dashboard](http://localhost:6333/dashboard) (bound to `127.0.0.1`)

4. **Upload the 6 core sample policy documents to Azure Blob & ingest into Qdrant:**
   ```bash
   python3 scripts/upload_sample_docs.py --env-file .env --ingest
   ```

5. **Run the end-to-end smoke tests (Core Banking B1–B7 + GenAI):**
   ```bash
   python3 scripts/smoke_test.py --env-file .env            # Core banking only
   python3 scripts/smoke_test.py --env-file .env --with-ai  # Full core + AI checks
   ```

---

## Evaluation, Experiments & Unit Tests

### Unit Tests (No Docker or Azure required)
Every service uses SQLite in-memory, Qdrant in-memory, and fake HTTP/OpenAI clients in tests:
```bash
python3 -m pytest -q eval
for svc in services/*/; do (cd "$svc" && python3 -m pytest -q); done
```

### Live Evaluation & Controlled Experiments (`E1`–`E5` + `TS`)
```bash
python3 -m venv .venv-eval && . .venv-eval/bin/activate
pip install -r eval/requirements.txt

python eval/run_eval.py --env-file .env --min-accuracy 0.95
python eval/run_experiments.py --env-file .env
```
Results are saved under `eval/results/` and automatically update [docs/05-experiments.md](docs/05-experiments.md).

### Live Demo Document Flow
During a live presentation (Assessment §8), upload the held-out demo document after showing `not_found`:
```bash
python3 scripts/upload_sample_docs.py --env-file .env --only demo/fixed-deposit-and-locker-policy.pdf --ingest
```

---

## Repository Structure

```
bank-genai-capstone/
├── docker-compose.yml              # Full 16-container local deployment
├── .env.example                    # Non-secret configuration template
├── README.md
├── libs/common/                    # Canonical shared helpers (synced into services/*/app/common)
├── services/
│   ├── api-gateway/                # Gateway + static Web UI (app/static/)
│   ├── auth-service/
│   ├── customer-service/
│   ├── account-service/
│   ├── transaction-service/
│   ├── notification-service/
│   ├── document-service/
│   └── ai-assistant-service/
├── prompts/                        # Versioned YAML prompt templates (rag_answer v1..v3, explain v1, etc.)
├── sample-docs/                    # 6 core policy docs + 1 demo doc + FACTS.md ground truth
├── eval/                           # 35-question eval_set.csv, run_eval.py, run_experiments.py, judge.py
├── postman/                        # Postman collection (82 requests), environment, and OpenAPI 3.1 export
├── scripts/                        # check_azure.py, init-env.sh, smoke_test.py, upload_sample_docs.py, etc.
└── docs/                           # Capstone documentation & evidence (00..06, architecture, presentation)
```

---

## Documentation & Deliverables Index

* **Service Contracts:** [docs/00-contracts.md](docs/00-contracts.md)
* **Use Cases (D1 / §5.1):** [docs/01-use-cases.md](docs/01-use-cases.md)
* **LLM Fundamentals & Cost Analysis (§5.2):** [docs/02-llm-fundamentals.md](docs/02-llm-fundamentals.md)
* **RAG Evidence & Citations (D6 / §5.4):** [docs/04-rag-evidence.md](docs/04-rag-evidence.md)
* **Experiment Log & Final Config (D7 / §5.5):** [docs/05-experiments.md](docs/05-experiments.md)
* **Responsible AI, Guardrails & Audit Sample (D8 / §5.6):** [docs/06-governance.md](docs/06-governance.md)
* **Architecture Document (D2):** [docs/architecture.md](docs/architecture.md)
* **API Collection & OpenAPI (D3):** [postman/kestrel-bank.postman_collection.json](postman/kestrel-bank.postman_collection.json), [postman/openapi.json](postman/openapi.json)
* **Presentation & Demo Guide (D9):** [docs/presentation.md](docs/presentation.md)
