# Kestrel Bank sample document corpus (RAG knowledge base)

**Kestrel Bank is a fictional bank.** Every document, product, rate, fee, name, phone number and email
address in this folder is invented for the capstone demonstration (India, INR). Do not treat any of it
as real banking or legal information. Email addresses use the reserved `.example` domain.

The documents are what the AI assistant answers from. They are uploaded to Azure Blob Storage through
document-service and ingested (chunked + embedded) by ai-assistant-service.

## Documents

| File | Format | Pages | Content |
|---|---|---|---|
| `savings-account-terms.pdf` | PDF | 4 | Account variants (Basic / Classic / Plus Savings), minimum average monthly balance by city tier, interest slabs, daily calculation and quarterly credit, non-maintenance charges, dormancy, nomination, closure |
| `fees-and-charges-schedule.docx` | DOCX (tables) | 3 | Cheque books, ATM free limits and charges, debit card fees, foreign-currency mark-up, NEFT/RTGS/IMPS, SMS alerts, statements, cash handling, GST |
| `loan-eligibility-policy.pdf` | PDF | 4 | Personal loan eligibility (age, income, credit score, tenure), amount, pricing bands, processing fee, FOIR, documents, turnaround, home and vehicle loan basics, prepayment, late payment |
| `card-dispute-procedure.txt` | TXT | - | Dispute window, channels, required information, temporary credit, chargeback stages and timelines, card blocking, customer liability, escalation |
| `privacy-policy.docx` | DOCX | 3 | Data collected, purposes, consent, sharing, retention periods, rights, cookies, AI assistant data handling, security, grievance officer |
| `customer-grievance-redressal.txt` | TXT | - | Complaint channels, escalation levels and response times, internal ombudsman, banking ombudsman after 30 days, contacts, compensation |
| `demo/fixed-deposit-and-locker-policy.pdf` | PDF | 3 | **Demo document, not uploaded by default.** FD rates, senior citizen rates, premature withdrawal, locker sizes and rent, access rules |

The demo document is uploaded live during the presentation to show that a question the assistant
could not answer before (for example "What is the annual rent for a medium locker in a metro branch?")
is answered, with a citation, after upload and re-ingestion. None of its facts appear in the other
documents.

`FACTS.md` lists about 10 checkable facts per document with the page (PDF/DOCX) or section (TXT) where
each appears. It is the ground truth for `eval/` and is regenerated, with every location verified,
by the generator. **README.md and FACTS.md must never be uploaded** (the upload script skips them).

## Layout and page numbers

- `src/*.md` are the sources (a small markdown subset with front matter); `src/facts.json` holds the facts.
- PDFs have hard page breaks between logical sections, a header and a "Page X of Y" footer. The
  generator fails if any planned page overflows, so a section's page number is stable.
- DOCX files contain explicit page breaks (`<w:br w:type="page"/>`) at the same section boundaries, so
  a loader can derive page numbers by counting them. Most of the content of the fees schedule is in
  **tables**: a DOCX loader must read table cells, not only paragraphs (`python-docx`
  `Document.paragraphs` alone misses them).
- TXT files are unpaginated; wide tables are written as labelled records
  (`Resolution time: Within 7 working days ...`) so every value keeps its column name after chunking.
- Generation is reproducible: unchanged sources produce byte-identical files (fixed PDF/DOCX timestamps),
  so their sha256 and the blob content do not change on regeneration.

## Regenerate

```bash
pip install reportlab python-docx pypdf
python sample-docs/generate_docs.py
```

## Upload (and ingest)

```bash
python scripts/upload_sample_docs.py --env-file .env --ingest            # the six core documents
python scripts/upload_sample_docs.py --env-file .env --only demo/fixed-deposit-and-locker-policy.pdf --ingest   # during the demo
```

The upload script uses only the Python standard library, logs in through the gateway
(`http://localhost:8080` by default) with `ADMIN_USERNAME` / `ADMIN_PASSWORD`, and prints a table with
the size, ETag and SHA-256 of every upload.
