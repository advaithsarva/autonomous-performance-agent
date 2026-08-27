# Results

Measured 2026-08-21 against the live, seeded PostgreSQL 16 container in
`docker-compose.yml` (5,000 customers / 200,000 orders, `orders.customer_id`
deliberately unindexed). Figures below are from that run and have **not been
re-measured since** — the Docker daemon is not available on the machine this
repo currently lives on. Nothing here is simulated: every number came from a
real database.

## Measured speedup — 11.7x, against a live container

```
$ docker compose up -d
$ python eval_agent.py
```

`apply_index` on the seeded, unindexed `orders.customer_id` (200,000 rows):

| | Point lookup |
|---|---|
| Before | 11.7 ms |
| After agent-proposed index | 1.0 ms |

**11.7x.** Benchmarked by the agent's own `benchmark()` against the running
container, not asserted from a plan estimate.

## Functional eval — 8/8, after starting at 7/8

```
$ python eval_agent.py
8/8 passed
```

The one failure was a **test-design bug, not a code bug**, and is recorded
here because "the test failed" is not the same as "the code is broken": the
"reasoner does nothing once already indexed" case used a `SELECT *` query, so
the heuristic correctly fell through to its separate select-star check instead
of returning `none`. One query was silently checking two behaviors. The test
was isolated to what it actually meant to check.

## End-to-end pass

```
$ python test_agent.py
```

One live path across every layer: register a real slow query against the
unindexed `orders.customer_id`, detect it through `pg_stat_statements`, reason
about it, propose and apply an index, benchmark, verify the win is written to
the decision log, then verify rollback drops the index again.

## Two real bugs found before either test file existed

1. **`CREATE INDEX CONCURRENTLY` needs autocommit, which psycopg2 refuses to
   set mid-transaction** — and the connection always *was* mid-transaction,
   because `benchmark()` had just run a `SELECT` on it. Fixed with an explicit
   `conn.commit()` immediately before the flag flip.
2. **`pg_stat_statements` normalizes every literal to `$1`, `$2`, ...** — so a
   captured slow query can never be re-run as captured. The obvious fix ("skip
   anything containing `$N`") would have made the auto-apply path unreachable
   for nearly every realistic query. Replaced with `main._make_runnable`:
   sample a real value for the guessed `WHERE` column and rebuild a runnable
   query through `psycopg2.mogrify` — safe substitution, not string-splicing.
   Approximate, but real.

## What is *not* measured

- **The Ollama reasoning path is untested.** It is real code — a plain HTTP
  call over `urllib` — but no Ollama model is installed on this machine, so it
  has never run. It falls back to the heuristic reasoner on any error,
  including simply not being configured. Do not read the 8/8 as covering it.
- **`_make_runnable`'s sampled value is representative, not the query's
  original parameter.** Fine for benchmarking, wrong for correctness auditing.
  The 11.7x figure is a benchmark, so this is in scope; a claim about the
  original query's exact behavior would not be.
- **`guess_target` is a regex over `FROM`/`WHERE`, not a SQL parser** —
  single-table, single-condition queries only. Queries whose `WHERE` it cannot
  parse are detected as slow but never targeted for indexing.
- **No `auto_explain` / log-based parameter capture**, so the above gap has no
  fallback path.
- **`join_reorder` and `flatten_subquery` are deliberate no-ops**, each with a
  reasoning note. Postgres's own cost-based planner already does both, better
  than a hand-rolled rewriter would. They are a design decision, not a
  measured capability, and the eval does not credit them as one.
- **No multi-day soak.** The agent loop has not been left running against a
  changing workload; every result comes from bounded runs.
