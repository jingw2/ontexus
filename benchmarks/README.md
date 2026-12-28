# Benchmark harness

Shared runner for BIRD Mini-Dev, InsightBench and DDR-Bench 10-K. It drives
the current product through a published Ontexus ontology, keeps request
generation time separate from external scoring time, and checkpoints one
result per case.

## Requirements

- Isolated PostgreSQL database with `pgcrypto` available (schema migrations
  create one fresh schema per process).
- Dataset files under a persistent data root (default
  `~/ontexus-bench-data`). No dataset, database or secret is stored in Git.
- `DEEPSEEK_API_KEY` in the repository `.env`.
- Optional env: `ONTEXUS_BENCH_DATABASE_URL`, `ONTEXUS_BENCH_MODEL`
  (default `deepseek-flash`), `ONTEXUS_BENCH_API_BASE`,
  `ONTEXUS_BENCH_EVO_ROOT`, `ONTEXUS_BENCH_JUDGE_DEPS`,
  `ONTEXUS_BENCH_SQLITE_TIMEOUT_S` (default 30, raw SQLite tool timeout),
  `ONTEXUS_BENCH_SQL_HINT` (default 0; ablation only, unproven quality impact),
  `ONTEXUS_BENCH_SQL_PLAN` (default 0; generic SQL planning checklist),
  `ONTEXUS_BENCH_DDR_EVIDENCE` (default 0; opt in with 1 for typed financial
  evidence in the research prompt).

## Run

```sh
backend/.venv/bin/python -m benchmarks.runner run \
  --dataset bird --run-id RUN_ID --out ~/ontexus-bench-data/runs \
  --split-file ~/ontexus-bench-data/splits/L1_bird.json \
  --prepare --fresh --workers 4
```

`--prepare` publishes each ontology before timing requests. `--fresh`
ignores cached case results; use it for every formal timing batch. Without
`--fresh`, completed cases are reused for quality continuation and marked
`resumed=true`; resumed rows are excluded from latency statistics.

Each run directory contains `manifest.json` (git head, working-tree patch
hash, runner hash, dataset hashes, model, paths), `split.json`,
`cold_start.json` when prepared, per-case `cases/<id>/result.json`, plus
`timings.jsonl`, `scores.jsonl` and `summary.json`.

## Timing contract

- `request_seconds`: generation only, from bridge call start until the final
  answer returns. Never includes external scoring.
- `end_to_end_seconds`: full fresh-case adapter/service time, from adapter
  entry through the final answer/result. It is the latency metric for final
  acceptance comparisons on BIRD, InsightBench and DDR-Bench.
- `scoring_seconds`: all external scoring and judging.
- `elapsed_seconds`: sum of the two.

Older limited diagnostic runs may use `request_seconds` when both sides lack
`end_to_end_seconds`. A final-scope comparison must provide finite,
per-case `end_to_end_seconds` on both sides; a one-sided field is rejected.

## Offline final acceptance

The final gate is offline: it consumes completed run directories and never
calls a model. A declaration contains three baseline/candidate pairs and one
quality-reference (Q) run for each dataset and repetition:

```json
{
  "historical_floors": {
    "bird": {"exact_match_percent": 72.4},
    "insight": {"insight_percent": 54.2, "summary_percent": 42.2},
    "ddr": {"trajectory_percent": 89.5, "message_percent": 31.526984}
  },
  "pairs": {
    "bird": [{"baseline": "B0", "candidate": "F0"}, {"baseline": "B1", "candidate": "F1"}, {"baseline": "B2", "candidate": "F2"}],
    "insight": [{"baseline": "I0", "candidate": "J0"}, {"baseline": "I1", "candidate": "J1"}, {"baseline": "I2", "candidate": "J2"}],
    "ddr": [{"baseline": "D0", "candidate": "E0"}, {"baseline": "D1", "candidate": "E1"}, {"baseline": "D2", "candidate": "E2"}]
  },
  "quality_reference": {
    "bird": ["Q0", "Q1", "Q2"],
    "insight": ["Q3", "Q4", "Q5"],
    "ddr": ["Q6", "Q7", "Q8"]
  }
}
```

Use exactly three entries per dataset in both `pairs` and
`quality_reference`. Q is a frozen, real quality run: the gate compares each
Q to its F run for scope, data hashes, fingerprints, model identity and every
quality component. Q supplies no speed denominator and is not subject to the
100x speed gate. Its product hash must be consistent across the suite, but an
independent fresh Q run may share the candidate product hash.

```sh
backend/.venv/bin/python -m benchmarks.acceptance DECLARATION.json
```

## Product fast-path switches

The bridge records `task_kind` (`sql_query`, `data_analysis`,
`financial_research`) and structured `task_input` in the turn context so the
product can route deterministically. For ablations, set
`ONTEXUS_BENCH_FACET_PREFETCH=1`, `ONTEXUS_BENCH_ENTITY_FIELDS=0` or
`ONTEXUS_BENCH_RELATION_JOINS=0`.

## Tests

```sh
backend/.venv/bin/python -m pytest benchmarks/tests -q
```

## Compare two runs

```sh
backend/.venv/bin/python -m benchmarks.runner.compare RUN_A_DIR RUN_B_DIR
```
