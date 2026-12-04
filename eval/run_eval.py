#!/usr/bin/env python3
"""Run the Kestrel Bank AI evaluation set through the API gateway and grade every answer.

Each row of ``eval/eval_set.csv`` is sent to ``POST /ai/chat`` as the ADMIN user (so experiment
``overrides`` are honoured, contract §8) and graded on:

* status match (answered / not_found / refused / blocked / escalated)
* must_include hit rate (key facts and numbers present in the answer)
* source recall (expected documents among the returned sources)
* format compliance (contract §6 shape; answer + sources + confidence when answered)
* expected guardrail signals (outcome, masked PII types, injection flag)
* latency, tokens and estimated cost (from the response ``usage`` block)

Results are written to ``eval/results/<timestamp>_<label>.csv`` and a summary is printed.
``run_eval()`` is reused by ``run_experiments.py``.

Examples::

    python eval/run_eval.py --env-file .env
    python eval/run_eval.py --env-file .env --label topk8 --overrides '{"top_k": 8}'
    python eval/run_eval.py --env-file .env --types core,multi --repeat 3
    python eval/run_eval.py --env-file .env --demo-uploaded --ids DEMO1,DEMO2
"""
from __future__ import annotations

import argparse
import json
import sys
from dataclasses import dataclass, field
from pathlib import Path

from evalkit import (DEFAULT_SET, RESULTS_DIR, EvalRow, GatewayClient, GatewayError, fmt, grade,
                     load_eval_set, make_correlation_id, print_table, resolve_config, safe_label, summarize,
                     timestamp, write_csv)

RESULT_COLUMNS = [
    "run_label", "repeat", "id", "type", "question", "expected_status", "actual_status", "status_ok", "correct",
    "must_include_rate", "must_include_missing", "expected_sources", "returned_sources", "source_recall",
    "source_hit", "format_ok", "format_issues", "guardrail_ok", "guardrail_issues", "guardrail_outcome",
    "pii_masked", "confidence", "client_latency_ms", "server_latency_ms", "prompt_tokens", "completion_tokens",
    "reasoning_tokens", "total_tokens", "embedding_tokens", "llm_calls", "cost_usd", "prompt_version", "model",
    "correlation_id", "overrides", "answer",
]


@dataclass
class EvalRun:
    label: str
    overrides: dict
    rows: list[dict] = field(default_factory=list)
    summary: dict = field(default_factory=dict)
    csv_path: Path | None = None


def run_eval(overrides: dict | None = None, label: str = "baseline", repeat: int = 1, *,
             client: GatewayClient | None = None, rows: list[EvalRow] | None = None,
             base_url: str | None = None, env_file: str | Path | None = None,
             eval_set: str | Path = DEFAULT_SET, types: list[str] | None = None, ids: list[str] | None = None,
             demo_uploaded: bool = False, write: bool = True, verbose: bool = True,
             results_dir: Path = RESULTS_DIR) -> EvalRun:
    """Run (a subset of) the eval set ``repeat`` times with the given ``/ai/chat`` overrides.

    Pass an existing ``client`` (and pre-loaded ``rows``) to reuse one login across experiments.
    """
    overrides = dict(overrides or {})
    own_client = client is None
    if client is None:
        client = GatewayClient(resolve_config(base_url, env_file))
        try:
            client.login()  # fail fast on a wrong URL or credentials instead of failing every row
        except BaseException:
            client.close()
            raise
    if rows is None:
        rows = load_eval_set(eval_set, types=types, ids=ids)
    run = EvalRun(label=label, overrides=overrides)
    if verbose:
        print(f"\n=== eval '{label}': {len(rows)} questions x {repeat}  overrides={json.dumps(overrides)}")
    try:
        for rep in range(1, max(1, repeat) + 1):
            for row in rows:
                cid = make_correlation_id("eval", safe_label(label)[:40], row.id, f"r{rep}")
                try:
                    res = client.chat(row.question, overrides or None, correlation_id=cid)
                    status, body, elapsed, echoed = res.status, res.body, res.elapsed_ms, res.correlation_id
                except GatewayError as exc:  # gateway unreachable after retries: record, keep going
                    status, body, elapsed, echoed = exc.status, {"error": {"code": exc.code, "message": exc.message}}, 0.0, cid
                graded = grade(row, status, body, elapsed, demo_uploaded=demo_uploaded)
                graded.update({"run_label": label, "repeat": rep, "overrides": overrides})
                if not graded.get("correlation_id"):
                    graded["correlation_id"] = echoed
                run.rows.append(graded)
                if verbose:
                    mark = "PASS" if graded["correct"] else "FAIL"
                    print(f"  [{mark}] {row.id:<6} {graded['expected_status']:>9} -> {graded['actual_status']:<12} "
                          f"must={fmt(graded['must_include_rate'], pct=True):>6} src={fmt(graded['source_recall'], pct=True):>6} "
                          f"{graded['client_latency_ms']:>8.0f} ms  {graded['total_tokens']:>5} tok"
                          + (f"  missing: {graded['must_include_missing']}" if graded["must_include_missing"] else "")
                          + (f"  {graded['guardrail_issues']}" if graded["guardrail_issues"] else "")
                          + (f"  format: {graded['format_issues']}" if graded["format_issues"] else ""))
    finally:
        if own_client:
            client.close()
    run.summary = summarize(run.rows)
    if write and run.rows:
        run.csv_path = write_csv(results_dir / f"{timestamp()}_{safe_label(label)}.csv", run.rows, RESULT_COLUMNS)
    if verbose:
        print_summary(run)
    return run


def print_summary(run: EvalRun) -> None:
    s = run.summary
    print(f"\n--- summary '{run.label}' ---")
    print_table([
        ["questions", s["n"]],
        ["accuracy (all checks pass)", fmt(s["accuracy"], pct=True)],
        ["status accuracy", fmt(s["status_accuracy"], pct=True)],
        ["must_include hit rate (answerable)", fmt(s["must_include_rate"], pct=True)],
        ["source recall (answerable)", fmt(s["source_recall"], pct=True)],
        ["format compliance", fmt(s["format_compliance"], pct=True)],
        ["guardrail accuracy", fmt(s["guardrail_accuracy"], pct=True)],
        ["avg / p95 latency (client)", f"{fmt(s['avg_latency_ms'])} / {fmt(s['p95_latency_ms'])} ms"],
        ["avg total tokens / question", fmt(s["avg_total_tokens"])],
        ["total tokens (chat)", s["total_tokens"]],
        ["total estimated cost", f"${s['total_cost_usd']:.6f}"],
        ["HTTP errors", s["errors"]],
    ], ["metric", "value"])
    print("\naccuracy by type: " + ", ".join(f"{t}={fmt(v, pct=True)}" for t, v in s["accuracy_by_type"].items()))
    if run.csv_path:
        print(f"results: {run.csv_path}")


def _csv_list(value: str | None) -> list[str] | None:
    return [v.strip() for v in value.split(",") if v.strip()] if value else None


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Evaluate the Kestrel Bank AI assistant through the gateway.")
    ap.add_argument("--base-url", help="Gateway URL (default $EVAL_BASE_URL / $GATEWAY_URL / http://localhost:8080)")
    ap.add_argument("--env-file", help="Read ADMIN_USERNAME / ADMIN_PASSWORD from this .env (default ./.env if present)")
    ap.add_argument("--label", default="baseline", help="Run label used in the result file name")
    ap.add_argument("--overrides", default=None, help='JSON object of /ai/chat overrides, e.g. \'{"top_k": 8}\'')
    ap.add_argument("--repeat", type=int, default=1, help="Ask every question N times")
    ap.add_argument("--set", dest="eval_set", default=str(DEFAULT_SET), help="Eval set CSV")
    ap.add_argument("--types", help="Comma-separated row types to run (e.g. core,multi,unanswerable)")
    ap.add_argument("--ids", help="Comma-separated row ids to run")
    ap.add_argument("--demo-uploaded", action="store_true",
                    help="The demo document has been uploaded + ingested: demo rows must be answered")
    ap.add_argument("--min-accuracy", type=float, default=None, help="Exit 1 when accuracy is below this (0-1)")
    ap.add_argument("--quiet", action="store_true", help="Only print the summary")
    args = ap.parse_args(argv)

    try:
        overrides = json.loads(args.overrides) if args.overrides else {}
        if not isinstance(overrides, dict):
            raise ValueError("overrides must be a JSON object")
    except ValueError as exc:
        print(f"error: --overrides: {exc}", file=sys.stderr)
        return 2

    try:
        run = run_eval(overrides, args.label, args.repeat, base_url=args.base_url, env_file=args.env_file,
                       eval_set=args.eval_set, types=_csv_list(args.types), ids=_csv_list(args.ids),
                       demo_uploaded=args.demo_uploaded, verbose=not args.quiet)
    except GatewayError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    if args.quiet:
        print_summary(run)
    if args.min_accuracy is not None and (run.summary.get("accuracy") or 0.0) < args.min_accuracy:
        print(f"accuracy {run.summary.get('accuracy')} is below --min-accuracy {args.min_accuracy}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
