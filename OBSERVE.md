# Observed session log — autonomous_performance_agent / autonomous-performance-agent

What actually happened, in order.

## Session 1 — scaffolding only, no execution/testing
```
mkdir -p autonomous_performance_agent
mv databases_autonomous_performance_agent.md autonomous_performance_agent/CLAUDE.md
```
`requirements.txt`, `tools.py`, `decision_log.py`, `main.py` written as
pseudocode stubs (all bodies `...`). Nothing run — no Postgres connection,
no Ollama call, no dependencies installed, no tests.

## Session 2 — implemented and verified against a live Postgres (ponytail full)

Brought up a real seeded Postgres via `docker compose up -d`
(`postgres:16`, `pg_stat_statements` preloaded, 5,000 customers / 200,000
orders, `customer_id` deliberately unindexed — same seeding pattern as
`query-plan-visualizer`, including `SELECT setseed(0.42)` for
reproducibility, learned from that project's flaky-test lesson).

Implemented all four files for real against that container, then ran
`test_agent.py` (end-to-end: register a real slow query, detect it via
`pg_stat_statements`, reason, propose + apply an index, benchmark, verify
the win is logged, verify rollback drops the index) and `eval_agent.py`
(8 scored functional cases).

**Bug found during manual testing, before either test file existed:**
`apply_index`/`drop_index` set `conn.autocommit = True` directly, but
`CREATE INDEX CONCURRENTLY` requires autocommit and psycopg2 refuses to
flip that flag while a transaction is already open (which it always was,
since `benchmark()` had just run a `SELECT` on the same connection).
Fixed by calling `conn.commit()` immediately before the flag flip in both
functions.

**Bug found by `eval_agent.py`, first run — 7/8:** "reasoner does nothing
once indexed" failed because the test query was `SELECT * FROM orders
WHERE customer_id = 42` — the heuristic correctly fell through to its
`SELECT *` check and returned a `rewrite` action instead of `none`. Not a
code bug — the test was checking two behaviors (index reasoning +
select-star detection) with one query that triggered both. Fixed the test
to use `SELECT customer_id FROM ...` to isolate what it was actually
checking. Back to 8/8.

**Real design problem found while wiring `main.agent_loop` to
`pg_stat_statements`:** Postgres normalizes every literal constant to
`$1`, `$2`, ... in that view — a captured slow query can never be re-run
as-is. The first fix attempt ("skip anything with `$N`") would have made
the auto-apply path unreachable for almost every realistic WHERE-clause
query, since nearly all of them get parameterized. Replaced it with
`main._make_runnable`: sample a real value for the guessed column and
reconstruct a runnable query via `psycopg2.mogrify` (safe substitution,
not string-splicing) — approximate but real, verified end-to-end in
`test_agent.py`.

**Measured result:** `apply_index` on `orders.customer_id` (200k rows, no
index) — point lookup went from **11.7ms to 1.0ms, an 11.7x speedup**,
measured against the live container in `eval_agent.py`, not simulated.

Deliberate simplifications (see `README.md` "Known limitations" for the
full list): `pg_stat_statements` instead of log-file tailing; heuristic
reasoner as the tested default, a real (untested — no local model
installed) Ollama HTTP call behind `OLLAMA_HOST`; `join_reorder`/
`flatten_subquery` are documented no-ops since Postgres's planner already
does that job; regex-based `guess_target` instead of a real SQL parser.

Moved from `domains/databases/autonomous_performance_agent` to
`C:\Projects\autonomous-performance-agent` (top-level, folder-equals-repo-
name convention) and committed to a local git repo — not pushed to GitHub.
