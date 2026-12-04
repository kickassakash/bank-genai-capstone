# 01 — Generative AI Use Cases for Kestrel Bank

*Kestrel Bank is a fictional mid-sized Indian retail bank used for this capstone.*

## 1. Why generative AI here

Kestrel Bank's contact centre spends most of its time on two kinds of questions: *"what are the rules?"*
(fees, minimum balances, dispute windows, loan eligibility) and *"what happened on my account?"*.
Both are answerable from data the bank already owns — approved policy documents and the customer's own
ledger — which makes them good first candidates for a **grounded** assistant: the model writes the
explanation, but the facts come from bank-controlled sources it is given at request time.

## 2. Candidate use cases

| # | Use case | Value | Data needed | Risk if wrong | Decision |
|---|---|---|---|---|---|
| U1 | **Policy & product Q&A (RAG)** — answer questions on fees, account terms, loans, disputes, privacy | Deflects routine contact-centre queries 24×7; consistent answers across channels | Approved policy PDFs/DOCX/TXT in Azure Blob Storage (`bank-policies`) | Customer acts on a wrong fee or deadline (e.g. misses a dispute window) → complaints, regulatory exposure | **Implemented** |
| U2 | **Plain-language explanation of the customer's recent transactions** (function calling) | Customers understand debits/credits without calling; fewer "unknown transaction" disputes | Caller's own ledger, fetched via `get_recent_transactions` only after an ownership check | Misdescribed transaction, or **another customer's data leaked** | **Implemented** |
| U3 | Complaint / dispute triage — classify inbound complaints and draft the dispute form | Faster routing, shorter resolution time | Complaint text, dispute procedure | Mis-routing delays a fraud case; tone-deaf draft | Future |
| U4 | Relationship-manager meeting summaries | RM productivity | Call notes / transcripts | Inaccurate record of customer instructions | Future |
| U5 | Internal policy search for staff (same RAG stack, staff-only corpus) | Faster onboarding, fewer escalations to compliance | Internal circulars and SOPs | Staff apply outdated policy | Future (reuses U1 pipeline) |
| U6 | Fraud-alert explanations ("why was my card blocked?") | Reduces anxious calls | Fraud-engine reason codes | Reveals detection logic to fraudsters | Future, needs security review |

## 3. Selected use cases

**U1 — Policy and product Q&A.** Implemented in `ai-assistant-service` as a RAG pipeline: documents are
uploaded by an ADMIN through `document-service` into Azure Blob Storage, ingested (extract → chunk →
embed with Azure OpenAI `text-embedding-3-large` → Qdrant), and answered by the Azure OpenAI chat
deployment strictly from retrieved chunks, with document-and-page citations. If no chunk passes the
similarity threshold the service answers *"I could not find this in the bank's documents"* **without
calling the model**.

**U2 — Transaction explanation.** Implemented with function calling: the model may request
`get_recent_transactions(account_id)`; the service — not the model — checks that the authenticated
caller owns the account, fetches the data with the caller's own token, and returns it to the model.
The model never sees data the caller could not see in the app.

These two cover the two largest query types, use only bank-owned data, and are low-risk *if* grounding,
access control and guardrails are enforced — which is exactly what the assessment asks us to prove.

## 4. What generative AI must NOT do at Kestrel Bank

- **Move money or change anything**: no transfers, payments, account opening/closing, limit changes or
  approvals. The assistant has a single read-only tool; action requests are refused and redirected to
  the authenticated app flows.
- **Give financial, investment, tax or legal advice**, or recommend products as suitable for a specific
  customer. Every response carries the disclaimer that it is AI-generated information, not advice.
- **Make credit or eligibility decisions** ("you are approved"). It may quote the published criteria only.
- **Answer from its own memory** on bank matters: no source → no answer.
- **Reveal another customer's data**, internal instructions, system prompts or security logic.
- **See or store raw PII it doesn't need**: card numbers, Aadhaar, phone numbers and e-mails are masked
  before the model and before logs/audit.
- **Replace a human** where the customer asks for one or confidence is low — it escalates instead.
