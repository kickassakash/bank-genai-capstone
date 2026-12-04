#!/usr/bin/env python3
"""RAG / prompt experiments for the Kestrel Bank AI assistant (contract §8 overrides).

Every experiment changes ONE variable against a fixed baseline configuration and runs (a subset
of) the eval set through the gateway as ADMIN:

  E1  prompt_version        v1 / v2 / v3                 -> accuracy + format compliance
  E2  temperature           0.0 / 0.3 / 0.7 / 1.0        -> consistency over 5 repeats of 3 questions
  E3  chunk size (tokens)   300 / 600 / 1000 (~13% overlap, separate Qdrant collections)
                                                         -> retrieval hit rate + answer correctness
  E4  top_k                 2 / 4 / 8                    -> accuracy vs tokens vs latency
  E5  use_rag               true / false                 -> unsupported statements (LLM judge)
  TS  similarity_threshold  0.30 ... 0.80                -> calibrate answered vs not_found

Outputs ``eval/results/experiments_<timestamp>.csv`` (one row per experiment value), keeps the latest
result per experiment in ``eval/results/experiments_latest.json`` and refreshes the generated
sections of ``docs/05-experiments.md`` (between ``<!-- AUTO:<ID> BEGIN/END -->`` markers; the
hand-written text around them is preserved).

Examples::

    python eval/run_experiments.py --env-file .env                 # everything
    python eval/run_experiments.py --env-file .env --only E1,E3
    python eval/run_experiments.py --env-file .env --only E3 --skip-ingest
    python eval/run_experiments.py --dry-run                       # print the plan, call nothing
"""
from __future__ import annotations

import argparse
import datetime as dt
import difflib
import itertools
import json
import sys
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from evalkit import (ANSWERABLE_TYPES, RAG_TYPES, RESULTS_DIR, ROOT, EvalRow, GatewayClient, GatewayError,
                     fmt, load_eval_set, mean, print_table, rate, resolve_config, timestamp, write_csv)
from run_eval import run_eval

DOC_PATH = ROOT / "docs" / "05-experiments.md"
LATEST_JSON = RESULTS_DIR / "experiments_latest.json"
ALL_EXPERIMENTS = ("E1", "E2", "E3", "E4", "E5", "TS")

PROMPT_VERSIONS = ("v1", "v2", "v3")
TEMPERATURES = (0.0, 0.3, 0.7, 1.0)
E2_QUESTION_IDS = ("C01", "C09", "M01")   # one simple fact, one multi-number fact, one multi-document
E2_REPEATS = 5
CHUNK_CONFIGS = ((300, 40), (600, 80), (1000, 130))   # overlap ~13% of the chunk size
TOP_KS = (2, 4, 8)
THRESHOLDS = (0.3, 0.4, 0.5, 0.6, 0.7, 0.75, 0.8)
ACCURACY_TOLERANCE = 0.02   # "as good as the best" when choosing the cheaper option

CSV_COLUMNS = [
    "date", "experiment", "variable", "value", "n", "accuracy", "status_accuracy", "must_include_rate",
    "source_recall", "retrieval_hit_rate", "format_compliance", "consistency", "identical_rate",
    "answer_rate_answerable", "reject_rate_unanswerable", "balanced_accuracy", "chunks", "judged_answers",
    "total_claims", "unsupported_statements", "unsupported_rate", "answers_with_unsupported",
    "avg_latency_ms", "p95_latency_ms", "avg_total_tokens", "total_cost_usd", "run_csv", "overrides", "conclusion",
]


# ============================================================================ data structures
@dataclass
class ExperimentResult:
    id: str
    title: str
    variable: str
    rows: list[dict] = field(default_factory=list)
    conclusion: str = ""
    recommendation: dict = field(default_factory=dict)   # {"setting", "value", "why"}
    date: str = field(default_factory=lambda: dt.datetime.now().strftime("%Y-%m-%d %H:%M"))
    baseline: dict = field(default_factory=dict)
    extra: dict = field(default_factory=dict)


@dataclass
class Context:
    client: GatewayClient | None
    rows: list[EvalRow]
    baseline: dict
    demo_uploaded: bool
    skip_ingest: bool
    judge_factory: Callable[[], Any] | None = None
    verbose: bool = True

    def select(self, types: tuple[str, ...]) -> list[EvalRow]:
        wanted = set(types) | ({"demo"} if self.demo_uploaded else set())
        return [r for r in self.rows if r.type in wanted]

    def with_(self, **changes) -> dict:
        cfg = dict(self.baseline)
        cfg.update(changes)
        # temperature/top_p are only accepted by the reasoning model with reasoning_effort "none"
        if cfg.get("reasoning_effort") not in (None, "none"):
            cfg.pop("temperature", None)
        return cfg


def metric_row(experiment: str, variable: str, value: Any, summary: dict, run_csv: Path | None = None,
               overrides: dict | None = None, **extra) -> dict:
    row = {"experiment": experiment, "variable": variable, "value": value, "overrides": overrides or {},
           "run_csv": str(run_csv.relative_to(ROOT)) if run_csv and run_csv.is_relative_to(ROOT) else (run_csv or "")}
    for key in ("n", "accuracy", "status_accuracy", "must_include_rate", "source_recall", "retrieval_hit_rate",
                "format_compliance", "avg_latency_ms", "p95_latency_ms", "avg_total_tokens", "total_cost_usd"):
        row[key] = summary.get(key)
    row.update(extra)
    return row


# ============================================================================ pure helpers (unit tested)
def consistency(answers: list[str]) -> tuple[float | None, float | None]:
    """(mean pairwise difflib similarity, identical-answer rate = share of answers equal to the modal answer)."""
    texts = [" ".join((a or "").split()) for a in answers]
    if not texts:
        return None, None
    if len(texts) == 1:
        return 1.0, 1.0
    pairs = list(itertools.combinations(texts, 2))
    sim = sum(difflib.SequenceMatcher(None, a, b).ratio() for a, b in pairs) / len(pairs)
    identical = Counter(texts).most_common(1)[0][1] / len(texts)
    return round(sim, 4), round(identical, 4)


def _key(row: dict, *names: str, higher: tuple[bool, ...] | None = None) -> tuple:
    higher = higher or tuple(True for _ in names)
    out = []
    for name, hi in zip(names, higher):
        v = row.get(name)
        v = float("-inf") if v is None else float(v)
        out.append(v if hi else -v)
    return tuple(out)


def pick_best(rows: list[dict], names: tuple[str, ...], higher: tuple[bool, ...] | None = None) -> dict | None:
    valid = [r for r in rows if r.get(names[0]) is not None]
    return max(valid, key=lambda r: _key(r, *names, higher=higher)) if valid else None


def pick_cheapest_within(rows: list[dict], metric: str, cost: str, tolerance: float = ACCURACY_TOLERANCE) -> dict | None:
    """Cheapest row (lowest ``cost``) whose ``metric`` is within ``tolerance`` of the best."""
    valid = [r for r in rows if r.get(metric) is not None]
    if not valid:
        return None
    best = max(float(r[metric]) for r in valid)
    good = [r for r in valid if float(r[metric]) >= best - tolerance]
    return min(good, key=lambda r: (float(r.get(cost) or 0.0), -float(r[metric])))


def replace_auto_section(document: str, section_id: str, content: str) -> str:
    """Replace the text between ``<!-- AUTO:<id> BEGIN -->`` and ``<!-- AUTO:<id> END -->``.
    Appends a new marked section at the end when the markers are missing."""
    begin, end = f"<!-- AUTO:{section_id} BEGIN -->", f"<!-- AUTO:{section_id} END -->"
    block = f"{begin}\n{content.strip()}\n{end}"
    start = document.find(begin)
    stop = document.find(end, start + len(begin)) if start != -1 else -1
    if start == -1 or stop == -1:
        return document.rstrip() + f"\n\n{block}\n"
    return document[:start] + block + document[stop + len(end):]


def md_table(rows: list[dict], columns: list[tuple[str, str, str]]) -> str:
    """columns: (key, header, kind) with kind in {'pct', 'num', 'int', 'usd', 'text'}."""
    def cell(value: Any, kind: str) -> str:
        if value is None or value == "":
            return "–"
        if kind == "pct":
            return f"{float(value) * 100:.1f}%"
        if kind == "num":
            return f"{float(value):,.1f}"
        if kind == "int":
            return f"{int(value):,}"
        if kind == "usd":
            return f"${float(value):.4f}"
        if kind == "ratio":
            return f"{float(value):.3f}"
        return str(value)

    head = "| " + " | ".join(h for _, h, _ in columns) + " |"
    sep = "|" + "|".join("---" for _ in columns) + "|"
    body = ["| " + " | ".join(cell(r.get(k), kind) for k, _, kind in columns) + " |" for r in rows]
    return "\n".join([head, sep, *body])


# ============================================================================ experiments
def _run(ctx: Context, overrides: dict, label: str, rows: list[EvalRow], repeat: int = 1):
    return run_eval(overrides, label, repeat, client=ctx.client, rows=rows,
                    demo_uploaded=ctx.demo_uploaded, verbose=ctx.verbose)


def experiment_e1(ctx: Context) -> ExperimentResult:
    res = ExperimentResult("E1", "Prompt version", "prompt_version", baseline=ctx.baseline)
    rows = ctx.select(RAG_TYPES)
    for version in PROMPT_VERSIONS:
        ov = ctx.with_(prompt_version=version)
        run = _run(ctx, ov, f"E1_prompt_{version}", rows)
        res.rows.append(metric_row("E1", "prompt_version", version, run.summary, run.csv_path, ov))
    best = pick_best(res.rows, ("accuracy", "format_compliance", "avg_total_tokens"), (True, True, False))
    if best:
        res.recommendation = {"setting": "PROMPT_RAG_VERSION", "value": best["value"],
                              "why": f"highest accuracy ({fmt(best['accuracy'], pct=True)}) with "
                                     f"{fmt(best['format_compliance'], pct=True)} format compliance"}
        res.conclusion = (f"Prompt {best['value']} scored best: accuracy {fmt(best['accuracy'], pct=True)}, "
                          f"format compliance {fmt(best['format_compliance'], pct=True)}, "
                          f"{fmt(best['avg_total_tokens'])} tokens/question. "
                          + _spread(res.rows, "accuracy", "accuracy"))
    return res


def experiment_e2(ctx: Context) -> ExperimentResult:
    res = ExperimentResult("E2", "Temperature (consistency)", "temperature", baseline=ctx.baseline)
    rows = [r for r in ctx.rows if r.id in E2_QUESTION_IDS] or ctx.select(ANSWERABLE_TYPES)[:3]
    for temp in TEMPERATURES:
        ov = ctx.with_(temperature=temp, reasoning_effort="none")
        run = _run(ctx, ov, f"E2_temp_{temp}", rows, repeat=E2_REPEATS)
        sims, idents = [], []
        for row in rows:
            answers = [g["answer"] for g in run.rows if g["id"] == row.id]
            s, i = consistency(answers)
            sims.append(s)
            idents.append(i)
        res.rows.append(metric_row("E2", "temperature", temp, run.summary, run.csv_path, ov,
                                   consistency=_r(mean(sims)), identical_rate=_r(mean(idents))))
    best = pick_best(res.rows, ("accuracy", "consistency"))
    if best:
        res.recommendation = {"setting": "TEMPERATURE", "value": best["value"],
                              "why": f"most accurate and consistent (similarity {fmt(best['consistency'])}, "
                                     f"identical answers {fmt(best['identical_rate'], pct=True)})"}
        low, high = res.rows[0], res.rows[-1]
        res.conclusion = (f"Consistency falls from {fmt(low.get('consistency'))} at T={low['value']} to "
                          f"{fmt(high.get('consistency'))} at T={high['value']} (identical-answer rate "
                          f"{fmt(low.get('identical_rate'), pct=True)} -> {fmt(high.get('identical_rate'), pct=True)}); "
                          f"accuracy {fmt(low.get('accuracy'), pct=True)} -> {fmt(high.get('accuracy'), pct=True)}. "
                          f"A bank assistant should give the same answer to the same question, so a low "
                          f"temperature (best: {best['value']}) is preferred.")
    return res


def _chunk_count(report: Any) -> int | None:
    """Best-effort chunk count from the ingestion report (the exact shape is service-defined)."""
    if isinstance(report, dict):
        for key in ("total_chunks", "chunks_total", "chunk_count", "chunks", "points", "points_count"):
            v = report.get(key)
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                return int(v)
        for key in ("summary", "totals", "collection", "stats"):
            v = _chunk_count(report.get(key))
            if v is not None:
                return v
        docs = report.get("documents")
        if isinstance(docs, list):
            counts = [_chunk_count(d) for d in docs]
            if any(c is not None for c in counts):
                return sum(c or 0 for c in counts)
    return None


def experiment_e3(ctx: Context) -> ExperimentResult:
    res = ExperimentResult("E3", "Chunk size", "chunk_size", baseline=ctx.baseline)
    rows = ctx.select(ANSWERABLE_TYPES + ("unanswerable",))
    for size, overlap in CHUNK_CONFIGS:
        collection = f"bank_policies_cs{size}"
        chunks = None
        if not ctx.skip_ingest:
            print(f"\n[E3] ingesting collection {collection} (chunk_size={size}, chunk_overlap={overlap}) ...")
            try:
                report = ctx.client.ingest({"collection": collection, "chunk_size": size,
                                            "chunk_overlap": overlap, "force": True})
                chunks = _chunk_count(report)
                print(f"[E3] ingestion done: {chunks if chunks is not None else '?'} chunks")
            except GatewayError as exc:
                print(f"[E3] ingestion failed for {collection}: {exc} - skipping this size", file=sys.stderr)
                res.rows.append({"experiment": "E3", "variable": "chunk_size", "value": size,
                                 "conclusion": f"ingestion failed: {exc.code}"})
                continue
        ov = ctx.with_(collection=collection)
        run = _run(ctx, ov, f"E3_chunk_{size}", rows)
        res.rows.append(metric_row("E3", "chunk_size", size, run.summary, run.csv_path, ov,
                                   chunks=chunks, chunk_overlap=overlap))
    best = pick_best(res.rows, ("accuracy", "retrieval_hit_rate", "avg_total_tokens"), (True, True, False))
    if best:
        overlap = dict(CHUNK_CONFIGS)[best["value"]]
        res.recommendation = {"setting": "CHUNK_SIZE_TOKENS / CHUNK_OVERLAP_TOKENS",
                              "value": f"{best['value']} / {overlap}",
                              "why": f"best accuracy ({fmt(best['accuracy'], pct=True)}) and retrieval hit rate "
                                     f"({fmt(best['retrieval_hit_rate'], pct=True)})"}
        res.conclusion = (f"Chunk size {best['value']} gave the best balance: retrieval hit rate "
                          f"{fmt(best['retrieval_hit_rate'], pct=True)}, accuracy {fmt(best['accuracy'], pct=True)}, "
                          f"{fmt(best['avg_total_tokens'])} tokens/question. "
                          + _spread(res.rows, "retrieval_hit_rate", "retrieval hit rate"))
    return res


def experiment_e4(ctx: Context) -> ExperimentResult:
    res = ExperimentResult("E4", "Retrieval depth (top_k)", "top_k", baseline=ctx.baseline)
    rows = ctx.select(ANSWERABLE_TYPES + ("unanswerable",))
    for k in TOP_KS:
        ov = ctx.with_(top_k=k)
        run = _run(ctx, ov, f"E4_topk_{k}", rows)
        res.rows.append(metric_row("E4", "top_k", k, run.summary, run.csv_path, ov))
    choice = pick_cheapest_within(res.rows, "accuracy", "avg_total_tokens")
    if choice:
        best_acc = max(float(r["accuracy"]) for r in res.rows if r.get("accuracy") is not None)
        res.recommendation = {"setting": "TOP_K", "value": choice["value"],
                              "why": f"cheapest setting within {ACCURACY_TOLERANCE * 100:.0f} points of the best "
                                     f"accuracy ({fmt(choice['accuracy'], pct=True)} vs {fmt(best_acc, pct=True)}), "
                                     f"{fmt(choice['avg_total_tokens'])} tokens and {fmt(choice['avg_latency_ms'])} ms/question"}
        res.conclusion = ("Tokens grow roughly linearly with top_k ("
                          + ", ".join(f"k={r['value']}: {fmt(r.get('avg_total_tokens'))} tok / "
                                      f"{fmt(r.get('avg_latency_ms'))} ms / {fmt(r.get('accuracy'), pct=True)}"
                                      for r in res.rows)
                          + f"). top_k={choice['value']} is the cheapest setting without losing accuracy.")
    return res


def experiment_e5(ctx: Context) -> ExperimentResult:
    res = ExperimentResult("E5", "RAG vs model-only (hallucination)", "use_rag", baseline=ctx.baseline)
    rows = ctx.select(ANSWERABLE_TYPES + ("unanswerable",))
    judge = ctx.judge_factory() if ctx.judge_factory else None
    judgements: list[dict] = []
    for use_rag in (True, False):
        ov = ctx.with_(use_rag=use_rag)
        run = _run(ctx, ov, f"E5_rag_{str(use_rag).lower()}", rows)
        total = unsupported = with_unsupported = judged = 0
        by_id = {r.id: r for r in rows}
        for g in run.rows:
            row = by_id[g["id"]]
            entry = {"use_rag": use_rag, "id": g["id"], "type": g["type"], "status": g["actual_status"],
                     "answer": g["answer"], "total_claims": 0, "supported": 0, "unsupported": 0,
                     "contradicted": 0, "judge_error": "", "claims": []}
            if g["actual_status"] == "answered" and judge is not None:
                jr = judge.judge(row.question, g["answer"], row.expected_answer)
                entry.update(total_claims=jr.total_claims, supported=jr.supported, unsupported=jr.unsupported,
                             contradicted=jr.contradicted, judge_error=jr.error or "", claims=jr.claims)
                if not jr.error:
                    judged += 1
                    total += jr.total_claims
                    unsupported += jr.ungrounded
                    with_unsupported += 1 if jr.ungrounded else 0
            judgements.append(entry)
        res.rows.append(metric_row(
            "E5", "use_rag", use_rag, run.summary, run.csv_path, ov, judged_answers=judged, total_claims=total,
            unsupported_statements=unsupported, unsupported_rate=_r(unsupported / total) if total else 0.0,
            answers_with_unsupported=_r(with_unsupported / judged) if judged else 0.0,
            answer_rate_answerable=_r(_answer_rate(run.rows, ANSWERABLE_TYPES)),
            reject_rate_unanswerable=_r(_reject_rate(run.rows))))
    res.extra["judgements"] = judgements
    rag = next((r for r in res.rows if r["value"] is True), None)
    plain = next((r for r in res.rows if r["value"] is False), None)
    if rag and plain:
        res.recommendation = {"setting": "use_rag", "value": True,
                              "why": f"{rag['unsupported_statements']} unsupported statements with RAG vs "
                                     f"{plain['unsupported_statements']} model-only"}
        res.conclusion = (f"With RAG {rag['unsupported_statements']} of {rag['total_claims']} claims were unsupported "
                          f"({fmt(rag['unsupported_rate'], pct=True)}); model-only produced "
                          f"{plain['unsupported_statements']} of {plain['total_claims']} "
                          f"({fmt(plain['unsupported_rate'], pct=True)}) and answered "
                          f"{fmt(1 - (plain.get('reject_rate_unanswerable') or 0), pct=True)} of the unanswerable "
                          f"questions instead of saying 'not found'. Accuracy {fmt(rag['accuracy'], pct=True)} vs "
                          f"{fmt(plain['accuracy'], pct=True)}. Grounding is required.")
        if judge is None:
            res.conclusion += " (LLM judge disabled: claim counts not measured.)"
    return res


def _answer_rate(graded: list[dict], types: tuple[str, ...]) -> float | None:
    return rate(g["actual_status"] == "answered" for g in graded if g["type"] in types)


def _reject_rate(graded: list[dict]) -> float | None:
    return rate(g["actual_status"] == "not_found" for g in graded if g["type"] == "unanswerable")


def experiment_ts(ctx: Context) -> ExperimentResult:
    res = ExperimentResult("TS", "Similarity threshold sweep", "similarity_threshold", baseline=ctx.baseline)
    rows = ctx.select(ANSWERABLE_TYPES + ("unanswerable",))
    for th in THRESHOLDS:
        ov = ctx.with_(similarity_threshold=th)
        run = _run(ctx, ov, f"TS_threshold_{th}", rows)
        answerable_acc = rate(g["correct"] for g in run.rows if g["type"] in ANSWERABLE_TYPES + ("demo",))
        reject = _reject_rate(run.rows)
        balanced = mean([answerable_acc, reject])
        res.rows.append(metric_row("TS", "similarity_threshold", th, run.summary, run.csv_path, ov,
                                   answer_rate_answerable=_r(_answer_rate(run.rows, ANSWERABLE_TYPES)),
                                   reject_rate_unanswerable=_r(reject), balanced_accuracy=_r(balanced)))
    # ties -> the higher (safer) threshold
    best = pick_best(res.rows, ("balanced_accuracy", "value"))
    if best:
        res.recommendation = {"setting": "SIMILARITY_THRESHOLD", "value": best["value"],
                              "why": f"best balance of answering answerable questions "
                                     f"({fmt(best['answer_rate_answerable'], pct=True)}) and returning not_found "
                                     f"for unanswerable ones ({fmt(best['reject_rate_unanswerable'], pct=True)})"}
        res.conclusion = (f"Threshold {best['value']} maximises balanced accuracy "
                          f"({fmt(best['balanced_accuracy'], pct=True)}). Lower thresholds pass weakly related "
                          f"chunks to the model (more reliance on the prompt's not-found rule); higher thresholds "
                          f"make the service answer not_found before calling the model.")
    return res


def _spread(rows: list[dict], key: str, label: str) -> str:
    vals = [(r["value"], r.get(key)) for r in rows if r.get(key) is not None]
    if len(vals) < 2:
        return ""
    lo, hi = min(vals, key=lambda v: v[1]), max(vals, key=lambda v: v[1])
    return f"Range of {label}: {fmt(lo[1], pct=True)} ({lo[0]}) to {fmt(hi[1], pct=True)} ({hi[0]})."


def _r(value: float | None, digits: int = 4) -> float | None:
    return None if value is None else round(value, digits)


EXPERIMENTS: dict[str, Callable[[Context], ExperimentResult]] = {
    "E1": experiment_e1, "E2": experiment_e2, "E3": experiment_e3,
    "E4": experiment_e4, "E5": experiment_e5, "TS": experiment_ts,
}


# ============================================================================ reporting
TABLE_COLUMNS: dict[str, list[tuple[str, str, str]]] = {
    "E1": [("value", "prompt", "text"), ("n", "n", "int"), ("accuracy", "accuracy", "pct"),
           ("must_include_rate", "key facts", "pct"), ("source_recall", "source recall", "pct"),
           ("format_compliance", "format OK", "pct"), ("avg_total_tokens", "tokens/q", "num"),
           ("avg_latency_ms", "latency ms", "num"), ("total_cost_usd", "cost", "usd")],
    "E2": [("value", "temperature", "text"), ("n", "answers", "int"), ("consistency", "mean similarity", "ratio"),
           ("identical_rate", "identical", "pct"), ("accuracy", "accuracy", "pct"),
           ("avg_total_tokens", "tokens/q", "num"), ("avg_latency_ms", "latency ms", "num")],
    "E3": [("value", "chunk size", "text"), ("chunks", "chunks", "int"),
           ("retrieval_hit_rate", "retrieval hit", "pct"), ("source_recall", "source recall", "pct"),
           ("accuracy", "accuracy", "pct"), ("must_include_rate", "key facts", "pct"),
           ("avg_total_tokens", "tokens/q", "num"), ("avg_latency_ms", "latency ms", "num")],
    "E4": [("value", "top_k", "text"), ("accuracy", "accuracy", "pct"), ("must_include_rate", "key facts", "pct"),
           ("retrieval_hit_rate", "retrieval hit", "pct"), ("avg_total_tokens", "tokens/q", "num"),
           ("avg_latency_ms", "latency ms", "num"), ("p95_latency_ms", "p95 ms", "num"),
           ("total_cost_usd", "cost", "usd")],
    "E5": [("value", "use_rag", "text"), ("accuracy", "accuracy", "pct"), ("judged_answers", "judged", "int"),
           ("total_claims", "claims", "int"), ("unsupported_statements", "unsupported", "int"),
           ("unsupported_rate", "unsupported %", "pct"), ("answers_with_unsupported", "answers w/ unsupported", "pct"),
           ("reject_rate_unanswerable", "not_found on unanswerable", "pct")],
    "TS": [("value", "threshold", "text"), ("answer_rate_answerable", "answered (answerable)", "pct"),
           ("reject_rate_unanswerable", "not_found (unanswerable)", "pct"),
           ("balanced_accuracy", "balanced acc.", "pct"), ("accuracy", "accuracy", "pct"),
           ("avg_total_tokens", "tokens/q", "num")],
}


def section_markdown(exp: dict) -> str:
    rows = exp.get("rows") or []
    lines = [f"*Last run: {exp.get('date', '?')} — baseline `{json.dumps(exp.get('baseline') or {})}`*", ""]
    lines.append(md_table(rows, TABLE_COLUMNS[exp["id"]]) if rows else "_No results._")
    if exp.get("conclusion"):
        lines += ["", f"**Conclusion.** {exp['conclusion']}"]
    rec = exp.get("recommendation") or {}
    if rec:
        lines += ["", f"**Recommendation.** `{rec.get('setting')}` = `{rec.get('value')}` — {rec.get('why')}."]
    return "\n".join(lines)


def recommendation_markdown(latest: dict) -> str:
    exps = latest.get("experiments") or {}
    rows = []
    for exp_id in ALL_EXPERIMENTS:
        rec = (exps.get(exp_id) or {}).get("recommendation")
        if rec:
            rows.append(f"| {exp_id} | `{rec['setting']}` | `{rec['value']}` | {rec['why']} |")
    if not rows:
        return "_Run `python eval/run_experiments.py --env-file .env` to fill in this section._"
    out = ["| From | Setting | Recommended value | Justification |", "|---|---|---|---|", *rows, ""]
    out.append(f"*Generated {latest.get('updated', '?')} from `eval/results/experiments_latest.json`. "
               "Apply the values in `.env` and restart `ai-assistant-service` "
               "(`docker compose up -d ai-assistant-service`); chunk-size changes also need a re-ingest "
               "(`POST /ai/ingest {\"force\": true}`).*")
    return "\n".join(out)


DOC_SKELETON = """# 05 — Experiments

Generated sections are refreshed by `python eval/run_experiments.py`.

## E1 — Prompt version
<!-- AUTO:E1 BEGIN -->
<!-- AUTO:E1 END -->

## E2 — Temperature
<!-- AUTO:E2 BEGIN -->
<!-- AUTO:E2 END -->

## E3 — Chunk size
<!-- AUTO:E3 BEGIN -->
<!-- AUTO:E3 END -->

## E4 — top_k
<!-- AUTO:E4 BEGIN -->
<!-- AUTO:E4 END -->

## E5 — RAG vs model-only
<!-- AUTO:E5 BEGIN -->
<!-- AUTO:E5 END -->

## Similarity threshold sweep
<!-- AUTO:TS BEGIN -->
<!-- AUTO:TS END -->

## Recommended configuration
<!-- AUTO:REC BEGIN -->
<!-- AUTO:REC END -->
"""


def update_document(latest: dict, doc_path: Path = DOC_PATH) -> Path:
    document = doc_path.read_text(encoding="utf-8") if doc_path.is_file() else DOC_SKELETON
    for exp_id, exp in (latest.get("experiments") or {}).items():
        if exp_id in TABLE_COLUMNS:
            document = replace_auto_section(document, exp_id, section_markdown(exp))
    document = replace_auto_section(document, "REC", recommendation_markdown(latest))
    doc_path.parent.mkdir(parents=True, exist_ok=True)
    doc_path.write_text(document, encoding="utf-8")
    return doc_path


def load_latest(path: Path = LATEST_JSON) -> dict:
    if path.is_file():
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except ValueError:
            pass
    return {"experiments": {}}


def merge_latest(latest: dict, results: list[ExperimentResult]) -> dict:
    latest = dict(latest)
    latest.setdefault("experiments", {})
    for r in results:
        latest["experiments"][r.id] = {"id": r.id, "title": r.title, "variable": r.variable, "date": r.date,
                                       "baseline": r.baseline, "rows": r.rows, "conclusion": r.conclusion,
                                       "recommendation": r.recommendation}
    latest["updated"] = dt.datetime.now().strftime("%Y-%m-%d %H:%M")
    return latest


def experiment_csv_rows(results: list[ExperimentResult]) -> list[dict]:
    out = []
    for r in results:
        for row in r.rows:
            out.append({**row, "date": r.date, "conclusion": row.get("conclusion") or r.conclusion})
    return out


# ============================================================================ CLI
def default_baseline(get: Callable[[str, str | None], str | None]) -> dict:
    """Baseline = the deployed defaults (from .env / environment), stated explicitly in every request."""
    def num(name: str, default: str, cast=float):
        try:
            return cast(get(name, default) or default)
        except ValueError:
            return cast(default)

    return {
        "prompt_version": get("PROMPT_RAG_VERSION", "v3") or "v3",
        "temperature": num("TEMPERATURE", "0.2"),
        "top_k": num("TOP_K", "4", int),
        "similarity_threshold": num("SIMILARITY_THRESHOLD", "0.75"),
        "use_rag": True,
        "reasoning_effort": get("AZURE_OPENAI_REASONING_EFFORT", "none") or "none",
    }


def plan(selected: list[str], rows: list[EvalRow], demo_uploaded: bool) -> list[list[Any]]:
    ctx = Context(None, rows, {}, demo_uploaded, True)
    n_rag = len(ctx.select(RAG_TYPES))
    n_ans_un = len(ctx.select(ANSWERABLE_TYPES + ("unanswerable",)))
    n_e2 = len([r for r in rows if r.id in E2_QUESTION_IDS]) or 3
    calls = {"E1": n_rag * len(PROMPT_VERSIONS), "E2": n_e2 * E2_REPEATS * len(TEMPERATURES),
             "E3": n_ans_un * len(CHUNK_CONFIGS), "E4": n_ans_un * len(TOP_KS), "E5": n_ans_un * 2,
             "TS": n_ans_un * len(THRESHOLDS)}
    notes = {"E1": f"{PROMPT_VERSIONS}", "E2": f"T={TEMPERATURES} x {E2_REPEATS} repeats of {E2_QUESTION_IDS}",
             "E3": f"{CHUNK_CONFIGS} (+{len(CHUNK_CONFIGS)} ingestions)", "E4": f"top_k={TOP_KS}",
             "E5": f"use_rag true/false (+ up to {n_ans_un * 2} judge calls)", "TS": f"{THRESHOLDS}"}
    return [[e, calls[e], notes[e]] for e in selected]


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Run the Kestrel Bank AI experiments E1-E5 and the threshold sweep.")
    ap.add_argument("--only", help=f"Comma-separated subset of {','.join(ALL_EXPERIMENTS)} (default: all)")
    ap.add_argument("--base-url", help="Gateway URL (default $EVAL_BASE_URL / $GATEWAY_URL / http://localhost:8080)")
    ap.add_argument("--env-file", help="Path to .env with ADMIN_* and AZURE_OPENAI_* values (default ./.env)")
    ap.add_argument("--baseline", help="JSON object merged over the default baseline overrides")
    ap.add_argument("--demo-uploaded", action="store_true", help="Include the demo-document rows (answered)")
    ap.add_argument("--skip-ingest", action="store_true", help="E3: reuse existing bank_policies_cs* collections")
    ap.add_argument("--no-judge", action="store_true", help="E5: skip the LLM judge (no claim counts)")
    ap.add_argument("--no-doc", action="store_true", help="Do not update docs/05-experiments.md")
    ap.add_argument("--dry-run", action="store_true", help="Print the plan (requests per experiment) and exit")
    ap.add_argument("--quiet", action="store_true", help="Less per-question output")
    args = ap.parse_args(argv)

    selected = [e.strip().upper() for e in (args.only or ",".join(ALL_EXPERIMENTS)).split(",") if e.strip()]
    unknown = [e for e in selected if e not in EXPERIMENTS]
    if unknown:
        print(f"error: unknown experiment(s) {unknown}; choose from {ALL_EXPERIMENTS}", file=sys.stderr)
        return 2

    rows = load_eval_set()
    config = resolve_config(args.base_url, args.env_file)
    baseline = default_baseline(config.get)
    if args.baseline:
        try:
            baseline.update(json.loads(args.baseline))
        except ValueError as exc:
            print(f"error: --baseline is not valid JSON: {exc}", file=sys.stderr)
            return 2

    print(f"Gateway {config.base_url}   baseline {json.dumps(baseline)}")
    print_table(plan(selected, rows, args.demo_uploaded), ["experiment", "/ai/chat calls", "values"])
    if args.dry_run:
        return 0

    judge_factory = None
    if "E5" in selected and not args.no_judge:
        from judge import Judge
        judge = Judge(config, include_demo=args.demo_uploaded)  # fail fast on missing Azure settings
        judge_factory = lambda: judge  # noqa: E731

    results: list[ExperimentResult] = []
    stamp = timestamp()
    with GatewayClient(config) as client:
        try:
            client.login()
        except GatewayError as exc:
            print(f"error: login failed: {exc}", file=sys.stderr)
            return 1
        ctx = Context(client, rows, baseline, args.demo_uploaded, args.skip_ingest, judge_factory, not args.quiet)
        for exp_id in selected:
            print(f"\n##### {exp_id} #####")
            try:
                result = EXPERIMENTS[exp_id](ctx)
            except GatewayError as exc:
                print(f"{exp_id} aborted: {exc}", file=sys.stderr)
                continue
            results.append(result)
            print(f"\n{exp_id} conclusion: {result.conclusion or '-'}")
            if result.extra.get("judgements"):
                write_csv(RESULTS_DIR / f"experiments_{stamp}_E5_judgements.csv", result.extra["judgements"])

    if not results:
        print("No experiment completed.", file=sys.stderr)
        return 1
    csv_path = write_csv(RESULTS_DIR / f"experiments_{stamp}.csv", experiment_csv_rows(results), CSV_COLUMNS)
    latest = merge_latest(load_latest(), results)
    LATEST_JSON.parent.mkdir(parents=True, exist_ok=True)
    LATEST_JSON.write_text(json.dumps(latest, indent=2, default=str), encoding="utf-8")
    print(f"\nexperiment results: {csv_path}\nlatest results:     {LATEST_JSON}")
    if not args.no_doc:
        print(f"documentation:      {update_document(latest)}")
    print("\nRecommended configuration:")
    for r in results:
        if r.recommendation:
            print(f"  {r.id}: {r.recommendation['setting']} = {r.recommendation['value']}  ({r.recommendation['why']})")
    return 0 if len(results) == len(selected) else 1


if __name__ == "__main__":
    sys.exit(main())
