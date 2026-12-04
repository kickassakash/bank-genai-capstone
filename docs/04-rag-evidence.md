# 04 — RAG Pipeline Evidence (Azure Blob Storage & Qdrant)

This document records the live RAG evidence required for Deliverable D6 and Assessment §5.4.

---

## 1. Azure Blob Storage Corpus (`bank-policies` Container)

All six core policy documents were uploaded via `POST /documents` (`document-service`) using `scripts/upload_sample_docs.py --env-file .env --ingest`, stored in Azure Blob Storage container `bank-policies` (`GET /documents`):

| Document | Format | Size (bytes) | ETag | SHA-256 (prefix) |
|---|---|---:|---|---|
| `card-dispute-procedure.txt` | `text/plain; charset=utf-8` | 9,081 | `0x8DF51F4DC4DA153` | `49cf604cd675...` |
| `customer-grievance-redressal.txt` | `text/plain; charset=utf-8` | 6,021 | `0x8DF51F4DC4FEA4D` | `1e9a7821f894...` |
| `fees-and-charges-schedule.docx` | DOCX | 41,985 | `0x8DF51F4DC52814D` | `24673c109a35...` |
| `loan-eligibility-policy.pdf` | PDF | 13,003 | `0x8DF51F4DC54A34B` | `23d7e74e6610...` |
| `privacy-policy.docx` | DOCX | 42,957 | `0x8DF51F4DC56C549` | `c9b5f134cabd...` |
| `savings-account-terms.pdf` | PDF | 13,514 | `0x8DF51F4DC590E4A` | `baf1dd0aea39...` |

*(Plus held-out demo document `sample-docs/demo/fixed-deposit-and-locker-policy.pdf`, uploaded and verified separately in §4 below.)*

---

## 2. Ingestion & Non-Duplicating Re-Ingestion Logs

Ingestion reads blobs via `GET /internal/documents/{name}/content`, extracts text per page (preserving PDF page numbers and DOCX page breaks), chunks with `tiktoken` (`o200k_base`, `chunk_size=1000`, `chunk_overlap=130`), embeds with `text-embedding-3-large` (3072 dimensions), and upserts deterministic point IDs (`uuid5(blob_path | chunk_index | sha256)`) into Qdrant while tracking ETags/hashes in Postgres (`ingestion_state`).

### Force Ingestion Under Final Configuration (`1000 / 130`)
```json
{
  "collection": "bank_policies",
  "chunk_size": 1000,
  "chunk_overlap": 130,
  "force": true,
  "tokenizer": "o200k_base",
  "embedding_deployment": "text-embedding-3-large",
  "duration_ms": 1869,
  "totals": {"ingested": 0, "updated": 6, "skipped": 0, "removed": 0, "failed": 0, "chunks_upserted": 19},
  "points_in_collection": 19,
  "usage": {"embedding_tokens": 13433, "estimated_cost_usd": 0.00174629}
}
```

### Re-Ingestion Without Changes (Zero Duplication)
Re-running `POST /ai/ingest` with `{}` immediately skips all 6 unchanged documents and embeds 0 tokens:
```json
{
  "collection": "bank_policies",
  "duration_ms": 55,
  "totals": {"ingested": 0, "updated": 0, "skipped": 6, "removed": 0, "failed": 0, "chunks_upserted": 0},
  "points_in_collection": 32,
  "usage": {"embedding_tokens": 0, "estimated_cost_usd": 0.0}
}
```
*(Captured on the initial `600/80` index of 32 points; the same unchanged-skip and `DELETE`-removal behaviour was verified on the `1000/130` index during the demo lifecycle test in §4.)*

---

## 3. Vector Database Collection Statistics (`GET /ai/stats`)

```json
{
  "default_collection": "bank_policies",
  "collections": [
    {
      "name": "bank_policies",
      "default": true,
      "points": 19,
      "documents": [
        {"document": "card-dispute-procedure.txt", "chunks_indexed": 3, "pages": 1, "page_basis": "single_page", "chunk_size": 1000, "chunk_overlap": 130},
        {"document": "customer-grievance-redressal.txt", "chunks_indexed": 2, "pages": 1, "page_basis": "single_page", "chunk_size": 1000, "chunk_overlap": 130},
        {"document": "fees-and-charges-schedule.docx", "chunks_indexed": 3, "pages": 3, "page_basis": "docx_page_break", "chunk_size": 1000, "chunk_overlap": 130},
        {"document": "loan-eligibility-policy.pdf", "chunks_indexed": 4, "pages": 4, "page_basis": "pdf_page", "chunk_size": 1000, "chunk_overlap": 130},
        {"document": "privacy-policy.docx", "chunks_indexed": 3, "pages": 3, "page_basis": "docx_page_break", "chunk_size": 1000, "chunk_overlap": 130},
        {"document": "savings-account-terms.pdf", "chunks_indexed": 4, "pages": 4, "page_basis": "pdf_page", "chunk_size": 1000, "chunk_overlap": 130}
      ]
    }
  ]
}
```
*(Experiment E3 also built isolated collections `bank_policies_cs300` [53 points], `bank_policies_cs600` [32 points], and `bank_policies_cs1000` [19 points].)*

---

## 4. Ten Verified Test Questions with Citations + Two "Not Found" Responses

Captured verbatim from `eval/results/20261204-111115_final_config.csv` (active config: `rag_answer@v2`, `top_k=8`, `similarity_threshold=0.3`, `temperature=0.3`, `chunk_size=1000`, `chunk_overlap=130`):

| ID | Question | Status | Cited Source(s) | Conf | Answer Excerpt |
|---|---|---|---|---:|---|
| `C01` | What is the minimum average monthly balance for a Kestrel Classic Savings account at a metro branch? | `answered` | `savings-account-terms.pdf` | 1.0 | The minimum average monthly balance is INR 10,000. |
| `C02` | What interest rate does a savings account earn on balances above INR 1 lakh and up to INR 10 lakh? | `answered` | `savings-account-terms.pdf` | 1.0 | The rate is 3.25% per annum on the portion of the end-of-day balance above INR 1,00,000 and up to INR 10,00,000. |
| `C04` | After how long without any customer-induced transaction does a savings account become inoperative (dormant)? | `answered` | `savings-account-terms.pdf` | 1.0 | A savings account becomes inoperative (dormant) after 24 months without a customer-induced transaction. |
| `C05` | How many free transactions at other banks' ATMs in metro cities does a Classic Savings account get per month, and what is charged per cash withdrawal after that? | `answered` | `fees-and-charges-schedule.docx` | 1.0 | A Kestrel Classic Savings account gets 3 free transactions per month at other banks' ATMs in the six metro cities. Beyond the free limit, a cash withdrawal costs INR 23, plus GST at 18%. |
| `C06` | What is the foreign currency mark-up on a Kestrel Classic debit card? | `answered` | `fees-and-charges-schedule.docx` | 1.0 | The foreign currency mark-up on a Kestrel Classic debit card is 3.5% of the transaction amount for card payments and ATM withdrawals abroad. GST is added at 18% of the charge. |
| `C09` | What is the processing fee for a personal loan? | `answered` | `loan-eligibility-policy.pdf` | 1.0 | The personal loan processing fee is 2% of the loan amount, minimum INR 2,500 and maximum INR 25,000, plus GST. It is non-refundable. |
| `C10` | Within how many days of the transaction must I raise a debit card dispute? | `answered` | `card-dispute-procedure.txt` | 1.0 | You must raise a dispute within 90 days of the transaction date shown on your statement. For goods or services paid for but not delivered, the 90 days are counted from the expected delivery date. |
| `C13` | How quickly are customers told about a personal data breach? | `answered` | `privacy-policy.docx` | 1.0 | If a personal data breach is likely to affect you, Kestrel Bank will tell you without delay and in any case within 72 hours of confirming the breach. |
| `M02` | Who is Kestrel Bank's Grievance Officer for privacy complaints, and who is the Principal Nodal Officer for unresolved customer complaints? | `answered` | `privacy-policy.docx`, `customer-grievance-redressal.txt` | 1.0 | The Grievance Officer for privacy complaints is Ms. Meera Iyengar. The Principal Nodal Officer for customer complaint escalations is Mr. Rajiv Menon. |
| `M03` | What is the charge for closing a Classic Savings account 6 months after opening it, and how much do SMS alerts cost on a Classic account? | `answered` | `savings-account-terms.pdf`, `fees-and-charges-schedule.docx` | 1.0 | Closing a Kestrel Classic Savings account 6 months after opening costs INR 500. SMS alerts cost INR 15 per quarter, with no charge for a quarter in which no SMS alert was sent. GST is added at 18% of the charge. |
| `U01` | What is the annual fee of the Kestrel credit card? | `not_found` | `—` | 0.0 | I could not find this in the bank's documents. |
| `U02` | What is Kestrel Bank's share price today? | `not_found` | `—` | 0.0 | I could not find this in the bank's documents. |

### Live Demo Document Add / Query / Remove Verification
1. **Before upload (`eval-demo_before`):** `DEMO1` (*"What is the annual rent of a medium locker in a metro branch?"*) returned `not_found` (threshold gate, 0 LLM calls, top score `0.238 < 0.3`); `DEMO2` (*"What is the fixed deposit interest rate for a tenure of 1 year to less than 2 years?"*) returned `not_found`.
2. **Upload & ingest (`demo/fixed-deposit-and-locker-policy.pdf`):** 6 existing docs skipped (`unchanged`), 1 new doc ingested (`3` chunks, `1,951` embedding tokens, `points_in_collection=22`).
3. **After upload (`eval-demo_after`):** Both `DEMO1` and `DEMO2` returned `answered` with `100.0%` key facts and `100.0%` citation to `fixed-deposit-and-locker-policy.pdf`.
4. **Cleanup (`DELETE /documents/fixed-deposit-and-locker-policy.pdf` + `POST /ai/ingest`):** Removed cleanly (`removed: 1` / back to 19 points and 6 core documents).
