# autonomous-performance-agent

A continuously running agent that watches a PostgreSQL database for slow
queries, reasons about the cause, and fixes it — proposes and (with
approval) applies an index, benchmarks before/after, rolls back on
regression, and logs every decision with its reasoning.

## Setup

```
docker compose up -d          # seeds a Postgres with 200k orders / 5k customers,
                               # customer_id deliberately unindexed
pip install -r requirements.txt
python test_agent.py          # end-to-end smoke test against the live container
python eval_agent.py          # 8-case functional eval
python main.py                # run the agent loop continuously
```

## Architecture

```
tools.py           Postgres access: pg_stat_statements (slow queries),
                    pg_stat_user_tables/indexes (stats), EXPLAIN ANALYZE,
                    propose/apply/drop index, benchmark
decision_log.py     SQLite log of every decision + before/after benchmark
main.py             reason_about_query (heuristic, or a real Ollama HTTP
                    call if OLLAMA_HOST is set) + agent_loop wiring it together
```

Slow-query detection uses `pg_stat_statements` rather than tailing a log
file — Postgres already tracks per-statement timing; no log parser needed.
Query-rewrite strategies `join_reorder` and `flatten_subquery` are
deliberate no-ops: Postgres's own planner already does cost-based join
reordering and subquery flattening, so a hand-rolled rewriter would be
trying to out-guess it, not help it. The one textual rewrite that's both
safe and useful without a real SQL parser is flagging `SELECT *`.

`pg_stat_statements` normalizes every literal constant to `$1`, `$2`, ...
— the original bind values aren't stored, so a captured slow query can't
be re-run as-is. `main._make_runnable` reconstructs a runnable query by
sampling a real value from the guessed WHERE column and substituting it
via `psycopg2.mogrify` (safe from injection, not string-splicing) —
approximate, but a real re-run rather than a skipped query.

## Measured result

`apply_index` on the seeded `orders.customer_id` (200k rows, no index):
point lookup went **11.7ms → 1.0ms, an 11.7x measured speedup** — see
`eval_agent.py`'s "measurably speeds up the target query" case, run
against the live container, not simulated.

## Known limitations

- `guess_target` is a regex over `FROM`/`WHERE`, not a real SQL parser —
  single-table, single-condition queries only; multi-join queries aren't
  targeted for indexing.
- The default reasoner is a rule-based heuristic (add an index when a
  WHERE column has no index and `seq_scan > 0`). The Ollama path is real
  (a plain HTTP call, no `ollama` pip package) but untested here — no
  local model is installed on this machine.
- `_make_runnable`'s sampled value is representative, not the query's
  actual original parameter — fine for benchmarking, not for correctness
  auditing.
- No `auto_explain`/log-based capture, so queries with zero literal
  constants and no WHERE clause the regex can parse are detected (via
  `pg_stat_statements`) but not targeted for indexing.
