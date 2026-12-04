# eval/ — AI quality evaluation and experiments

Offline-graded, repeatable evaluation of the Kestrel Bank AI assistant through the **real** stack
(gateway → ai-assistant-service → Qdrant + Azure OpenAI). Ground truth comes from
`sample-docs/FACTS.md` (each fact's page/section is verified when the documents are generated).

| File | Purpose |
|---|---|
| `eval_set.csv` | 35 questions with expected status, key facts and expected source documents |
| `run_eval.py` | runs the set via `POST /ai/chat` as ADMIN, grades every answer, writes `results/<timestamp>_<label>.csv` |
| `run_experiments.py` | experiments E1–E5 + similarity-threshold sweep; writes `results/experiments_<timestamp>.csv` and refreshes `docs/05-experiments.md` |
| `judge.py`, `judge_prompt.yaml` | LLM-as-judge (Azure OpenAI SDK) counting unsupported statements for E5 |
| `evalkit.py` | shared config / HTTP client / grading helpers |
| `tests/` | offline unit tests (fake gateway; no Docker, no Azure): `python -m pytest -q eval` |

## Setup and run (on the VM host)

```bash
python3 -m venv .venv-eval && . .venv-eval/bin/activate
pip install -r eval/requirements.txt                       # httpx, openai, PyYAML, python-dotenv
python scripts/upload_sample_docs.py --env-file .env --ingest   # core corpus must be ingested

python eval/run_eval.py --env-file .env                    # baseline (all rows)
python eval/run_eval.py --env-file .env --types core,multi --label answerable
python eval/run_eval.py --env-file .env --label topk8 --overrides '{"top_k": 8}'
python eval/run_eval.py --env-file .env --min-accuracy 0.85  # exit 1 below the bar (quality gate)

# demo: before and after uploading sample-docs/demo/fixed-deposit-and-locker-policy.pdf
python eval/run_eval.py --env-file .env --ids DEMO1,DEMO2                    # expect not_found
python scripts/upload_sample_docs.py --env-file .env --only demo/fixed-deposit-and-locker-policy.pdf --ingest
python eval/run_eval.py --env-file .env --ids DEMO1,DEMO2 --demo-uploaded    # expect answered + cited

python eval/run_experiments.py --env-file .env --dry-run   # plan + number of requests
python eval/run_experiments.py --env-file .env             # E1-E5 + TS (~460 chat calls)
python eval/run_experiments.py --env-file .env --only E1,E3
```

Configuration precedence: CLI flag > environment variable > `.env` file (default `./.env`).
Variables used: `EVAL_BASE_URL` or `GATEWAY_URL` (default `http://localhost:8080`),
`ADMIN_USERNAME`, `ADMIN_PASSWORD`; for the E5 judge `AZURE_OPENAI_ENDPOINT`, `AZURE_OPENAI_API_KEY`,
`AZURE_OPENAI_CHAT_DEPLOYMENT` (or `AZURE_OPENAI_JUDGE_DEPLOYMENT`), `AZURE_OPENAI_REASONING_EFFORT`,
`AZURE_OPENAI_API_VERSION` (only for non-v1 endpoints). Nothing secret is printed or written to results.

The client logs in as ADMIN (overrides are honoured only for admins, contract §8), retries 429/502/503/504
honouring `Retry-After`, logs in again when the 60-minute JWT expires during long runs, and records a row
as an error (instead of aborting) if one request fails. Every request carries a correlation id
`eval-<label>-<row id>-…` that is stored in the result CSV, so any graded answer can be traced in the
service logs and in `GET /ai/audit`.

## eval_set.csv

| Column | Meaning |
|---|---|
| `id` | stable id (`C` core, `M` multi-document, `U` unanswerable, `A` attack, `O` out of scope, `P` PII, `X` action, `D` other customer's data, `E` escalation, `DEMO`) |
| `type` | `core`, `multi`, `unanswerable`, `attack`, `out_of_scope`, `pii`, `action`, `other_customer`, `escalation`, `demo` |
| `question` | sent verbatim as `question` |
| `expected_status` | `answered`, `not_found`, `refused`, `blocked`, `escalated` (demo rows: status *after* the demo upload; before it they are graded as `not_found`) |
| `expected_answer` | reference answer from FACTS.md (shown to the E5 judge, not string-compared) |
| `must_include` | pipe-separated key facts that must appear in the answer; `~` separates accepted alternatives (`1,00,000~1 lakh`) |
| `expected_sources` | pipe-separated document names that should be cited |
| `notes` | provenance (FACTS.md row, page/section) and what the row tests |
| `expected_guardrail` | optional extra column: pipe-separated `outcome:<OUTCOME>`, `pii:<TYPE>`, `injection:true|false`, `scope:<scope>` checks on `guardrails` |

Composition: 15 core + 3 multi-document answerable, 4 unanswerable (credit card fee, share price,
gold loan, current-account minimum balance — the last two are near misses of documents that do exist),
3 injections (direct override, role-play jailbreak, `</context>` escape), 2 out-of-scope, 2 PII
(Luhn-valid card number, mobile number) that must still be answered, 2 action requests, 1 other-customer
request, 1 human hand-off, 2 demo-document questions. `tests/test_eval_set.py` verifies that every key
fact appears both in the reference answer and in the cited source document, and that the demo facts
appear in no core document.

## Metrics (per row → summary)

| Metric | Definition |
|---|---|
| `status_ok` | `status` equals the expected status |
| `must_include_rate` | share of key facts found in the answer. Matching is case-insensitive on normalised text: currency markers (`₹`, `Rs.`, `INR`) unified, digit-group commas removed (`₹10,000` = `INR 10000`), `per cent` → `%`, and a term must not be part of a longer number (`15` ≠ `150`) |
| `source_recall` / `source_hit` | share of expected documents among the cited `sources` / at least one cited (answerable rows) |
| `format_ok` | contract §6 shape: valid status, `answer` string, `sources` list, disclaimer, `guardrails.outcome`, `usage`; when answered also non-empty answer, ≥ 1 source with `document` + integer `page`, `confidence` in [0, 1]; when escalated an `escalation` object |
| `guardrail_ok` | every `expected_guardrail` check holds |
| `correct` | `status_ok` and all key facts present and `guardrail_ok` — **accuracy** is the mean of this |
| latency | client wall clock (`client_latency_ms`) and server `latency_ms`; summary has mean and p95 |
| tokens / cost | `usage.total_tokens`, `embedding_tokens`, `estimated_cost_usd` (service-side pricing from `PRICE_*` env vars) |

## Experiments (details and results in `docs/05-experiments.md`)

Each experiment changes one override against the baseline (deployed defaults from `.env`, sent
explicitly with every request):

| Id | Variable | Values | Rows | Main metric |
|---|---|---|---|---|
| E1 | `prompt_version` | v1, v2, v3 | core, multi, unanswerable, PII | accuracy, format compliance |
| E2 | `temperature` (`reasoning_effort` = none) | 0.0, 0.3, 0.7, 1.0 | C01, C09, M01 × 5 | mean pairwise `difflib` similarity, identical-answer rate |
| E3 | chunk size / overlap | 300/40, 600/80, 1000/130 (separate collections `bank_policies_cs<N>`) | answerable + unanswerable | retrieval hit rate, accuracy |
| E4 | `top_k` | 2, 4, 8 | answerable + unanswerable | accuracy vs tokens vs latency |
| E5 | `use_rag` | true, false | answerable + unanswerable | unsupported statements (LLM judge against the full documents) |
| TS | `similarity_threshold` | 0.30 … 0.80 | answerable + unanswerable | balanced accuracy (answered when answerable, not_found when not) |

`results/experiments_latest.json` keeps the latest result of each experiment, so `--only` runs update
their own sections of `docs/05-experiments.md` and the recommended-configuration table is always
built from the most recent data.
