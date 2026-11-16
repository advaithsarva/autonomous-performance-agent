import os
import re
import statistics
import time
from contextlib import contextmanager

import psycopg2
import psycopg2.extras
from psycopg2 import sql as pgsql

from sql_guard import SqlRejected, validate_single_select

DATABASE_URL = os.environ.get(
    "DATABASE_URL", "dbname=perfdemo user=agent password=agent host=localhost port=5433"
)


# Statements captured from pg_stat_statements are re-run to benchmark them. The
# log holds EVERY statement any client ran (INSERT, UPDATE, DELETE, DDL), so a
# captured statement is untrusted input. It is re-run only if sql_guard accepts
# it as one SELECT, and then inside a read-only transaction, with a statement
# timeout, as a SELECT-only role (seed.sql creates perf_reader). Set
# PERF_ALLOW_NO_ROLE=1 only on a throwaway database that lacks the role.
READER_ROLE = os.environ.get("PERF_READER_ROLE", "perf_reader")
ALLOW_NO_ROLE = os.environ.get("PERF_ALLOW_NO_ROLE") == "1"
STATEMENT_TIMEOUT_MS = int(os.environ.get("PERF_STATEMENT_TIMEOUT_MS", "10000"))

# Identifiers that end up inside generated DDL. Lower-case only, so nothing
# needs quoting and nothing can carry a quote, a space or a semicolon.
_IDENT = r"[a-z_][a-z0-9_]{0,62}"
_IDENT_RE = re.compile(rf"^{_IDENT}$")
_INDEX_DDL_RE = re.compile(
    rf"^CREATE INDEX CONCURRENTLY IF NOT EXISTS ({_IDENT}) ON ({_IDENT}) "
    rf"\(({_IDENT}(?:, {_IDENT})*)\)$")


def get_connection():
    return psycopg2.connect(DATABASE_URL)


@contextmanager
def read_only_cursor(conn):
    """A cursor in a read-only, time-limited transaction as the SELECT-only role.

    Always rolled back, and the connection's autocommit setting is restored, so
    nothing here can commit and nothing leaks into later work on the same
    connection (apply_index used to leave autocommit on for good).
    """
    previous = conn.autocommit
    conn.rollback()
    conn.autocommit = False
    try:
        with conn.cursor() as cur:
            cur.execute("SET TRANSACTION READ ONLY")
            cur.execute("SET LOCAL statement_timeout = %s", (STATEMENT_TIMEOUT_MS,))
            if not ALLOW_NO_ROLE:
                cur.execute(pgsql.SQL("SET LOCAL ROLE {}").format(pgsql.Identifier(READER_ROLE)))
            yield cur
    finally:
        conn.rollback()
        conn.autocommit = previous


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
        statement = validate_single_select(query)
        with read_only_cursor(conn) as cur:
            cur.execute(f"EXPLAIN (ANALYZE, FORMAT JSON) {statement}")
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
    """Build the CREATE INDEX statement. Table and column names come from a
    regex over captured SQL or from an LLM reply, so each must be a plain
    lower-case identifier; anything else raises ValueError."""
    if not isinstance(table, str) or not _IDENT_RE.match(table):
        raise ValueError(f"not a usable table name: {table!r}")
    if (not isinstance(columns, (list, tuple)) or not 1 <= len(columns) <= 8
            or not all(isinstance(c, str) and _IDENT_RE.match(c) for c in columns)):
        raise ValueError(f"not a usable column list: {columns!r}")
    name = f"idx_{table}_{'_'.join(columns)}"[:63]
    cols = ", ".join(columns)
    return f"CREATE INDEX CONCURRENTLY IF NOT EXISTS {name} ON {table} ({cols})"


def index_name_of(ddl: str):
    """The index name in a DDL string made by propose_index, else None."""
    m = _INDEX_DDL_RE.match(ddl.strip())
    return m.group(1) if m else None


def index_exists(name: str, conn=None) -> bool:
    own_conn = conn is None
    conn = conn or get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT 1 FROM pg_indexes WHERE indexname = %s", (name,))
            return cur.fetchone() is not None
    finally:
        if own_conn:
            conn.close()


def column_exists(table: str, column: str, conn=None) -> bool:
    own_conn = conn is None
    conn = conn or get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT 1 FROM information_schema.columns WHERE table_name = %s "
                "AND column_name = %s AND table_schema = ANY (current_schemas(false))",
                (table, column))
            return cur.fetchone() is not None
    finally:
        if own_conn:
            conn.close()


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
    """Run a statement produced by propose_index and nothing else. The whole
    string must match that exact shape, so a second statement or any extra text
    is refused (psycopg2 would otherwise execute a multi-statement string)."""
    ddl = ddl.strip()
    if index_name_of(ddl) is None:
        raise ValueError("apply_index only executes CREATE INDEX statements made by propose_index")
    own_conn = conn is None
    conn = conn or get_connection()
    previous = conn.autocommit
    try:
        conn.commit()  # CONCURRENTLY can't run inside a transaction block
        conn.autocommit = True
        with conn.cursor() as cur:
            cur.execute(ddl)
        return True
    finally:
        if not conn.closed:
            conn.autocommit = previous
        if own_conn:
            conn.close()


def drop_index(ddl: str, conn=None) -> bool:
    """Rollback for apply_index — parses the index name back out of the DDL."""
    name = index_name_of(ddl)
    if not name:
        return False
    own_conn = conn is None
    conn = conn or get_connection()
    previous = conn.autocommit
    try:
        conn.commit()
        conn.autocommit = True
        with conn.cursor() as cur:
            cur.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {name}")
        return True
    finally:
        if not conn.closed:
            conn.autocommit = previous
        if own_conn:
            conn.close()


def benchmark(query: str, runs: int = 5, conn=None) -> dict:
    own_conn = conn is None
    conn = conn or get_connection()
    try:
        query = validate_single_select(query)
        timings = []
        with read_only_cursor(conn) as cur:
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
