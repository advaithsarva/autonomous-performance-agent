import os
import re
import statistics
import time

import psycopg2
import psycopg2.extras

DATABASE_URL = os.environ.get(
    "DATABASE_URL", "dbname=perfdemo user=agent password=agent host=localhost port=5433"
)


def get_connection():
    return psycopg2.connect(DATABASE_URL)


def tail_slow_query_log(threshold_ms: float, conn=None) -> list:
    """Every distinct statement in pg_stat_statements averaging over
    threshold_ms. One poll, not a literal `tail -f` — call it again on an
    interval for continuous monitoring (see main.agent_loop).
    """
    own_conn = conn is None
    conn = conn or get_connection()
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(
                """
                SELECT query, calls, mean_exec_time, max_exec_time
                FROM pg_stat_statements
                WHERE mean_exec_time > %s
                  AND query NOT ILIKE '%%pg_stat_statements%%'
                ORDER BY mean_exec_time DESC
                """,
                (threshold_ms,),
            )
            return [dict(r) for r in cur.fetchall()]
    finally:
        if own_conn:
            conn.close()


def explain_analyze(query: str, conn=None) -> dict:
    own_conn = conn is None
    conn = conn or get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(f"EXPLAIN (ANALYZE, FORMAT JSON) {query}")
            return cur.fetchone()[0][0]
    finally:
        if own_conn:
            conn.close()


def get_table_stats(table: str, conn=None) -> dict:
    own_conn = conn is None
    conn = conn or get_connection()
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(
                """
                SELECT relname AS table, n_live_tup, n_dead_tup,
                       seq_scan, seq_tup_read, idx_scan, last_vacuum, last_autovacuum
                FROM pg_stat_user_tables WHERE relname = %s
                """,
                (table,),
            )
            row = cur.fetchone()
            return dict(row) if row else {}
    finally:
        if own_conn:
            conn.close()


def get_index_usage(table: str = None, conn=None) -> list:
    own_conn = conn is None
    conn = conn or get_connection()
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            if table:
                cur.execute(
                    "SELECT relname AS table, indexrelname AS index, idx_scan, "
                    "pg_relation_size(indexrelid) AS size_bytes "
                    "FROM pg_stat_user_indexes WHERE relname = %s",
                    (table,),
                )
            else:
                cur.execute(
                    "SELECT relname AS table, indexrelname AS index, idx_scan, "
                    "pg_relation_size(indexrelid) AS size_bytes "
                    "FROM pg_stat_user_indexes"
                )
            return [dict(r) for r in cur.fetchall()]
    finally:
        if own_conn:
            conn.close()


def has_index_on(table: str, column: str, conn=None) -> bool:
    own_conn = conn is None
    conn = conn or get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT indexdef FROM pg_indexes WHERE tablename = %s", (table,))
            return any(re.search(rf"\({column}[,)]", row[0]) for row in cur.fetchall())
    finally:
        if own_conn:
            conn.close()


def propose_index(table: str, columns: list) -> str:
    name = f"idx_{table}_{'_'.join(columns)}"
    cols = ", ".join(columns)
    return f"CREATE INDEX CONCURRENTLY IF NOT EXISTS {name} ON {table} ({cols})"


_TABLE_RE = re.compile(r"FROM\s+([a-zA-Z_][a-zA-Z0-9_]*)", re.IGNORECASE)
_WHERE_COL_RE = re.compile(r"WHERE\s+([a-zA-Z_][a-zA-Z0-9_]*)\s*[=<>]", re.IGNORECASE)


def guess_target(query: str):
    """Best-effort (table, column) guess from a query's FROM/WHERE clause —
    a regex heuristic, not a real SQL parser. Good enough to point the
    agent at a candidate index; wrong on multi-join/complex queries.
    """
    table_m = _TABLE_RE.search(query)
    col_m = _WHERE_COL_RE.search(query)
    return (table_m.group(1) if table_m else None, col_m.group(1) if col_m else None)


def rewrite_query(query: str, strategy: str) -> dict:
    """Postgres's own planner already does cost-based join reordering and
    subquery flattening (that's its job, and it does it better than a
    hand-rolled rewriter would) — so those two strategies are a no-op with
    a reasoning note, not a fake rewrite. The one textual rewrite that's
    both safe and useful without a real SQL AST is flagging `SELECT *`.
    """
    if strategy == "select_star" and re.search(r"select\s+\*", query, re.IGNORECASE):
        return {"query": query, "changed": False,
                "note": "SELECT * pulls every column — list only the ones you need"}
    if strategy in ("join_reorder", "flatten_subquery"):
        return {"query": query, "changed": False,
                "note": f"Postgres's planner already does {strategy.replace('_', ' ')} "
                        f"cost-based; verify with EXPLAIN rather than rewriting by hand"}
    return {"query": query, "changed": False, "note": "no applicable rewrite"}


def apply_index(ddl: str, conn=None) -> bool:
    if not ddl.strip().upper().startswith("CREATE INDEX"):
        raise ValueError("apply_index only executes CREATE INDEX statements")
    own_conn = conn is None
    conn = conn or get_connection()
    try:
        conn.commit()  # CONCURRENTLY can't run inside a transaction block
        conn.autocommit = True
        with conn.cursor() as cur:
            cur.execute(ddl)
        return True
    finally:
        if own_conn:
            conn.close()


def drop_index(ddl: str, conn=None) -> bool:
    """Rollback for apply_index — parses the index name back out of the DDL."""
    m = re.search(r"INDEX\s+CONCURRENTLY\s+(?:IF NOT EXISTS\s+)?(\S+)", ddl, re.IGNORECASE)
    if not m:
        return False
    own_conn = conn is None
    conn = conn or get_connection()
    try:
        conn.commit()
        conn.autocommit = True
        with conn.cursor() as cur:
            cur.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {m.group(1)}")
        return True
    finally:
        if own_conn:
            conn.close()


def benchmark(query: str, runs: int = 5, conn=None) -> dict:
    own_conn = conn is None
    conn = conn or get_connection()
    try:
        timings = []
        with conn.cursor() as cur:
            for _ in range(runs):
                start = time.perf_counter()
                cur.execute(query)
                cur.fetchall()
                timings.append((time.perf_counter() - start) * 1000)
        return {
            "mean_ms": statistics.mean(timings),
            "p95_ms": statistics.quantiles(timings, n=20)[18] if len(timings) > 1 else timings[0],
            "runs": runs,
        }
    finally:
        if own_conn:
            conn.close()
