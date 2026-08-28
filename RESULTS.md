# Results

The measurements were taken on **2026-08-21** against the live, seeded PostgreSQL 16 container defined in `docker-compose.yml`. The database contained 5,000 customers and 200,000 orders, with `orders.customer_id` deliberately left unindexed.

These numbers come from that run and **have not been re-measured since**. The Docker daemon is not currently available on the machine where this repository lives. Nothing below is simulated; the reported timings came from a real database.

## Measured speedup: 11.7× on a live container

```bash
$ docker compose up -d
$ python eval_agent.py
```

For the seeded `orders.customer_id` column with 200,000 rows:

|                            | Point lookup |
| -------------------------- | -----------: |
| Before                     |      11.7 ms |
| After agent-proposed index |       1.0 ms |

**Measured speedup: 11.7×.**

The agent measured this with its own `benchmark()` function against the running container. The result was not inferred from an `EXPLAIN` plan or estimated by the planner.

## Functional evaluation: 8/8, after fixing a test issue

```bash
$ python eval_agent.py
8/8 passed
```

The evaluation initially returned 7/8. The remaining failure turned out to be a **test-design issue rather than a code bug**.

The “reasoner does nothing once already indexed” test used a `SELECT *` query. Because of that, the heuristic correctly reached its separate `SELECT *` check instead of returning `none`. In other words, the test was checking two different behaviors at once. The test was changed so that it checks only the behavior it was intended to test.

## End-to-end test

```bash
$ python test_agent.py
```

The end-to-end test exercises the full path against the live database:

1. Register a real slow query against the unindexed `orders.customer_id`.
2. Detect it through `pg_stat_statements`.
3. Reason about the query.
4. Propose and apply an index.
5. Benchmark the query again.
6. Verify that the performance improvement is recorded in the decision log.
7. Roll the change back and verify that the index is removed.

## Two real bugs found before the test files existed

### 1. `CREATE INDEX CONCURRENTLY` and transactions

`CREATE INDEX CONCURRENTLY` requires autocommit, but `psycopg2` does not allow the connection to switch to autocommit while it is already inside a transaction.

The connection was always in a transaction at this point because `benchmark()` had just executed a `SELECT` on it. The fix was to explicitly call `conn.commit()` immediately before changing the autocommit setting.

### 2. Normalized queries could not be executed directly

`pg_stat_statements` replaces literal values with placeholders such as `$1`, `$2`, and so on. That means a slow query captured from `pg_stat_statements` cannot simply be executed again using the captured text.

The straightforward solution would have been to skip queries containing `$N`, but that would make the automatic indexing path unusable for most realistic queries.

Instead, `main._make_runnable` samples an actual value from the guessed `WHERE` column and reconstructs a runnable query using `psycopg2.mogrify`. The value is substituted safely rather than through manual string concatenation.

The resulting query is only an approximation of the original, but it is still a real query that can be benchmarked.

## What is not measured

* **The Ollama reasoning path is untested.** The implementation is real and makes a plain HTTP request through `urllib`, but there is no Ollama model installed on this machine, so that path has never actually run. If the Ollama path fails or is not configured, the agent falls back to the heuristic reasoner. The 8/8 result therefore does **not** cover the Ollama path.

* **`_make_runnable` uses a sampled value rather than the original parameter.** That is acceptable for performance benchmarking, but it is not sufficient for auditing the exact behavior of the original query. The 11.7× result is a benchmark, so this limitation applies to how the benchmark should be interpreted.

* **`guess_target` is a regex, not a SQL parser.** It currently handles single-table, single-condition queries. A query whose `WHERE` clause cannot be parsed by the regex can still be detected as slow, but it will not be targeted for indexing.

* **There is no `auto_explain` or log-based parameter capture.** As a result, there is currently no fallback mechanism for queries that `guess_target` cannot reconstruct.

* **`join_reorder` and `flatten_subquery` are deliberate no-ops.** PostgreSQL's cost-based planner already handles both operations, and a hand-written rewriter would be more likely to second-guess the planner than improve it. These are design decisions, not measured capabilities, and the evaluation does not count them as supported rewrite features.

* **There has been no multi-day soak test.** The agent has not been left running against a changing workload for an extended period. All of the reported results come from bounded test runs.
