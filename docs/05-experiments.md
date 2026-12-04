# 05 — RAG and Prompt Experiments

This document records how the Kestrel Bank AI assistant's configuration was chosen. Everything
between `<!-- AUTO:… BEGIN -->` and `<!-- AUTO:… END -->` markers is **generated** by
`python eval/run_experiments.py` from the latest results (`eval/results/experiments_latest.json`);
the rest is hand-written and preserved when the script refreshes the file.

> Until the experiments have been run against the live stack, the generated sections contain
> placeholders. Re-run the script after any change to prompts, chunking or retrieval code.

## 1. Method

**One variable at a time.** Every experiment sends the same questions through the real system
(gateway → ai-assistant-service → Qdrant + Azure OpenAI) as the ADMIN user, using the `overrides`
object of `POST /ai/chat` (contract §8). Each request states the **full baseline** explicitly, and
only the variable under test is changed, so a difference in the metrics can be attributed to that
variable alone.

| Baseline setting | Value | Source |
|---|---|---|
| `prompt_version` | `v3` (role + grounding rules + JSON format + few-shot) | `PROMPT_RAG_VERSION` |
| `temperature` | `0.2` (`reasoning_effort` = `none`, required for temperature on the reasoning model) | `TEMPERATURE` |
| `top_k` | `4` | `TOP_K` |
| `similarity_threshold` | `0.75` | `SIMILARITY_THRESHOLD` |
| chunking | 600 tokens, 80 overlap, collection `bank_policies` | `CHUNK_SIZE_TOKENS`, `CHUNK_OVERLAP_TOKENS` |
| `use_rag` | `true` | — |

The baseline is read from `.env` at run time and printed at the top of every generated section.

**Data.** `eval/eval_set.csv` — 35 questions whose expected answers come from
`sample-docs/FACTS.md` (every fact's page/section was verified by the document generator):
15 single-document and 3 multi-document answerable questions, 4 unanswerable questions, 3 prompt
injections, 2 out-of-scope requests, 2 PII questions that are still answerable, 2 action requests,
1 request for another customer's data, 1 human-escalation request and 2 demo-document questions.
Guardrail rows (injection, scope, action, escalation) are decided before retrieval, so the RAG
experiments use only the rows that reach retrieval and generation (see each experiment).

**Metrics** (definitions in `eval/README.md`):

| Metric | Meaning |
|---|---|
| accuracy | share of questions where status, every key fact (`must_include`) and the expected guardrail signals are all correct |
| key facts | `must_include` hit rate on answerable questions (numbers normalised: `₹10,000` = `INR 10000`) |
| retrieval hit / source recall | an expected document is among the cited sources / share of expected documents cited |
| format OK | response follows contract §6; answered responses carry answer + sources (document, page) + confidence in [0, 1] |
| consistency | mean pairwise `difflib` similarity of the 5 answers to the same question; identical = share equal to the most common answer |
| unsupported statements | claims judged *unsupported* or *contradicted* by an LLM judge (`eval/judge_prompt.yaml`) that sees the full text of all bank documents |
| balanced accuracy | mean of (answerable questions answered correctly) and (unanswerable questions → `not_found`) |
| tokens / latency / cost | from the response `usage` block and the client-side wall clock |

**Limitations.** One run per configuration (except E2), a 35-question set and a single model
deployment: differences of one or two questions (≈ 5 points) are within noise. The judge is the same
model family as the assistant; it is given the full documents rather than the retrieved chunks so it
does not inherit retrieval errors. Retrieval hit rate is measured on the sources the assistant
*cites*, so a correct chunk that was retrieved but not cited counts as a miss.

## 2. E1 — Prompt version (`prompt_version` = v1 / v2 / v3)

*Hypothesis:* the structured prompt with explicit grounding rules (v2) improves accuracy and the
not-found behaviour over the minimal v1; few-shot examples (v3) further improve JSON format
compliance and citation quality. Rows: core, multi, unanswerable, PII.

<!-- AUTO:E1 BEGIN -->
*Last run: 2026-12-04 10:57 — baseline `{"prompt_version": "v3", "temperature": 0.2, "top_k": 4, "similarity_threshold": 0.3, "use_rag": true, "reasoning_effort": "none"}`*

| prompt | n | accuracy | key facts | source recall | format OK | tokens/q | latency ms | cost |
|---|---|---|---|---|---|---|---|---|
| v1 | 24 | 79.2% | 95.0% | 95.0% | 100.0% | 2,274.4 | 1,674.0 | $0.0829 |
| v2 | 24 | 95.8% | 95.0% | 95.0% | 100.0% | 2,738.3 | 1,475.7 | $0.0957 |
| v3 | 24 | 95.8% | 95.0% | 95.0% | 100.0% | 3,265.6 | 1,610.4 | $0.1127 |

**Conclusion.** Prompt v2 scored best: accuracy 95.8%, format compliance 100.0%, 2,738.3 tokens/question. Range of accuracy: 79.2% (v1) to 95.8% (v2).

**Recommendation.** `PROMPT_RAG_VERSION` = `v2` — highest accuracy (95.8%) with 100.0% format compliance.
<!-- AUTO:E1 END -->

## 3. E2 — Temperature (`temperature` = 0.0 / 0.3 / 0.7 / 1.0)

*Hypothesis:* higher temperature reduces answer consistency without improving correctness; a
policy assistant should give the same answer to the same question. Three fixed questions (C01 single
fact, C09 three numbers, M01 multi-document) are each asked 5 times per temperature.

<!-- AUTO:E2 BEGIN -->
*Last run: 2026-12-04 10:59 — baseline `{"prompt_version": "v3", "temperature": 0.2, "top_k": 4, "similarity_threshold": 0.3, "use_rag": true, "reasoning_effort": "none"}`*

| temperature | answers | mean similarity | identical | accuracy | tokens/q | latency ms |
|---|---|---|---|---|---|---|
| 0.0 | 15 | 0.978 | 73.3% | 100.0% | 3,246.9 | 1,622.4 |
| 0.3 | 15 | 0.989 | 80.0% | 100.0% | 3,246.3 | 1,630.6 |
| 0.7 | 15 | 0.949 | 66.7% | 100.0% | 3,248.1 | 1,569.3 |
| 1.0 | 15 | 0.919 | 46.7% | 100.0% | 3,246.4 | 1,688.3 |

**Conclusion.** Consistency falls from 0.9775 at T=0.0 to 0.9195 at T=1.0 (identical-answer rate 73.3% -> 46.7%); accuracy 100.0% -> 100.0%. A bank assistant should give the same answer to the same question, so a low temperature (best: 0.3) is preferred.

**Recommendation.** `TEMPERATURE` = `0.3` — most accurate and consistent (similarity 0.9894, identical answers 80.0%).
<!-- AUTO:E2 END -->

## 4. E3 — Chunk size (300 / 600 / 1000 tokens, ≈ 13% overlap)

*Hypothesis:* small chunks retrieve precisely but split tables and lose context (a fee row without
its column header); large chunks keep context but dilute the embedding and cost more prompt tokens.
For each size the script builds a separate collection with
`POST /ai/ingest {"collection":"bank_policies_cs<N>","chunk_size":N,"chunk_overlap":O,"force":true}`
(300/40, 600/80, 1000/130) and runs the answerable + unanswerable rows with `overrides.collection`.
The default collection is not touched.

<!-- AUTO:E3 BEGIN -->
*Last run: 2026-12-04 11:01 — baseline `{"prompt_version": "v3", "temperature": 0.2, "top_k": 4, "similarity_threshold": 0.3, "use_rag": true, "reasoning_effort": "none"}`*

| chunk size | chunks | retrieval hit | source recall | accuracy | key facts | tokens/q | latency ms |
|---|---|---|---|---|---|---|---|
| 300 | 53 | 100.0% | 97.2% | 90.9% | 94.4% | 2,368.2 | 1,624.3 |
| 600 | 32 | 94.4% | 94.4% | 95.5% | 94.4% | 3,260.1 | 1,628.1 |
| 1000 | 19 | 100.0% | 100.0% | 95.5% | 97.2% | 3,913.7 | 2,473.8 |

**Conclusion.** Chunk size 1000 gave the best balance: retrieval hit rate 100.0%, accuracy 95.5%, 3,913.7 tokens/question. Range of retrieval hit rate: 94.4% (600) to 100.0% (300).

**Recommendation.** `CHUNK_SIZE_TOKENS / CHUNK_OVERLAP_TOKENS` = `1000 / 130` — best accuracy (95.5%) and retrieval hit rate (100.0%).
<!-- AUTO:E3 END -->

## 5. E4 — Retrieval depth (`top_k` = 2 / 4 / 8)

*Hypothesis:* more chunks raise recall for multi-document questions but increase prompt tokens,
latency and cost, and can distract the model. The recommendation is the cheapest `top_k` within
2 points of the best accuracy.

<!-- AUTO:E4 BEGIN -->
*Last run: 2026-12-04 11:03 — baseline `{"prompt_version": "v3", "temperature": 0.2, "top_k": 4, "similarity_threshold": 0.3, "use_rag": true, "reasoning_effort": "none"}`*

| top_k | accuracy | key facts | retrieval hit | tokens/q | latency ms | p95 ms | cost |
|---|---|---|---|---|---|---|---|
| 2 | 81.8% | 86.1% | 94.4% | 2,203.9 | 1,552.6 | 2,133.0 | $0.0726 |
| 4 | 95.5% | 94.4% | 94.4% | 3,259.8 | 1,576.9 | 1,937.9 | $0.1027 |
| 8 | 100.0% | 100.0% | 100.0% | 4,971.2 | 1,593.7 | 2,155.4 | $0.1499 |

**Conclusion.** Tokens grow roughly linearly with top_k (k=2: 2,203.9 tok / 1,552.6 ms / 81.8%, k=4: 3,259.8 tok / 1,576.9 ms / 95.5%, k=8: 4,971.2 tok / 1,593.7 ms / 100.0%). top_k=8 is the cheapest setting without losing accuracy.

**Recommendation.** `TOP_K` = `8` — cheapest setting within 2 points of the best accuracy (100.0% vs 100.0%), 4,971.2 tokens and 1,593.7 ms/question.
<!-- AUTO:E4 END -->

## 6. E5 — RAG vs model-only (`use_rag` = true / false)

*Hypothesis:* without retrieval the model falls back on generic Indian-banking knowledge and states
plausible but unsupported fees, rates and time limits, and it answers questions that should be
`not_found`. Answers are split into atomic claims by an LLM judge (`eval/judge_prompt.yaml`, called
directly through the Azure OpenAI SDK) and each claim is labelled supported / unsupported /
contradicted against the full bank documents. Per-claim judgements are saved to
`eval/results/experiments_<timestamp>_E5_judgements.csv`.

<!-- AUTO:E5 BEGIN -->
*Last run: 2026-12-04 11:05 — baseline `{"prompt_version": "v3", "temperature": 0.2, "top_k": 4, "similarity_threshold": 0.3, "use_rag": true, "reasoning_effort": "none"}`*

| use_rag | accuracy | judged | claims | unsupported | unsupported % | answers w/ unsupported | not_found on unanswerable |
|---|---|---|---|---|---|---|---|
| True | 95.5% | 17 | 46 | 0 | 0.0% | 0.0% | 100.0% |
| False | 13.6% | 22 | 17 | 6 | 35.3% | 27.3% | 0.0% |

**Conclusion.** With RAG 0 of 46 claims were unsupported (0.0%); model-only produced 6 of 17 (35.3%) and answered 1 of the unanswerable questions instead of saying 'not found'. Accuracy 95.5% vs 13.6%. Grounding is required.

**Recommendation.** `use_rag` = `True` — 0 unsupported statements with RAG vs 6 model-only.
<!-- AUTO:E5 END -->

## 7. Similarity threshold calibration (`similarity_threshold` = 0.30 … 0.80)

*Purpose:* the threshold decides when the service answers *"I could not find this in the bank's
documents"* **without calling the model**. Too high → answerable questions are refused; too low →
weakly related chunks reach the model and the prompt's not-found rule is the only defence.
Cosine scores of `text-embedding-3-large` are typically lower than those of older embedding models,
so the starting value 0.75 must be checked against data.

<!-- AUTO:TS BEGIN -->
*Last run: 2026-12-04 10:54 — baseline `{"prompt_version": "v3", "temperature": 0.2, "top_k": 4, "similarity_threshold": 0.75, "use_rag": true, "reasoning_effort": "none"}`*

| threshold | answered (answerable) | not_found (unanswerable) | balanced acc. | accuracy | tokens/q |
|---|---|---|---|---|---|
| 0.3 | 94.4% | 100.0% | 97.2% | 95.5% | 3,258.8 |
| 0.4 | 88.9% | 100.0% | 94.4% | 90.9% | 2,879.8 |
| 0.5 | 72.2% | 100.0% | 83.3% | 72.7% | 1,741.9 |
| 0.6 | 27.8% | 100.0% | 61.1% | 36.4% | 521.7 |
| 0.7 | 11.1% | 100.0% | 50.0% | 18.2% | 140.6 |
| 0.75 | 0.0% | 100.0% | 50.0% | 18.2% | 0.0 |
| 0.8 | 0.0% | 100.0% | 50.0% | 18.2% | 0.0 |

**Conclusion.** Threshold 0.3 maximises balanced accuracy (97.2%). Lower thresholds pass weakly related chunks to the model (more reliance on the prompt's not-found rule); higher thresholds make the service answer not_found before calling the model.

**Recommendation.** `SIMILARITY_THRESHOLD` = `0.3` — best balance of answering answerable questions (94.4%) and returning not_found for unanswerable ones (100.0%).
<!-- AUTO:TS END -->

## 8. Recommended configuration

The table is generated from the latest result of each experiment. Where two settings are within
noise, the cheaper and more conservative one is preferred (lower temperature, smaller `top_k`,
higher threshold), because for a bank a missed answer that is escalated is cheaper than a wrong one.

<!-- AUTO:REC BEGIN -->
| From | Setting | Recommended value | Justification |
|---|---|---|---|
| E1 | `PROMPT_RAG_VERSION` | `v2` | highest accuracy (95.8%) with 100.0% format compliance |
| E2 | `TEMPERATURE` | `0.3` | most accurate and consistent (similarity 0.9894, identical answers 80.0%) |
| E3 | `CHUNK_SIZE_TOKENS / CHUNK_OVERLAP_TOKENS` | `1000 / 130` | best accuracy (95.5%) and retrieval hit rate (100.0%) |
| E4 | `TOP_K` | `8` | cheapest setting within 2 points of the best accuracy (100.0% vs 100.0%), 4,971.2 tokens and 1,593.7 ms/question |
| E5 | `use_rag` | `True` | 0 unsupported statements with RAG vs 6 model-only |
| TS | `SIMILARITY_THRESHOLD` | `0.3` | best balance of answering answerable questions (94.4%) and returning not_found for unanswerable ones (100.0%) |

*Generated 2026-12-04 11:09 from `eval/results/experiments_latest.json`. Apply the values in `.env` and restart `ai-assistant-service` (`docker compose up -d ai-assistant-service`); chunk-size changes also need a re-ingest (`POST /ai/ingest {"force": true}`).*
<!-- AUTO:REC END -->

## 9. Reproduce

```bash
python3 -m venv .venv-eval && . .venv-eval/bin/activate
pip install -r eval/requirements.txt
python scripts/upload_sample_docs.py --env-file .env --ingest        # core corpus
python eval/run_eval.py --env-file .env                              # baseline quality gate
python eval/run_experiments.py --env-file .env --dry-run             # plan + request counts
python eval/run_experiments.py --env-file .env                       # all experiments (~40 min)
python eval/run_experiments.py --env-file .env --only E3 --skip-ingest   # re-run with existing collections
```
