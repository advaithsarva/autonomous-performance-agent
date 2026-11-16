import json
import os
import re
import time
import urllib.request

from psycopg2 import sql as psycopg2_sql

import tools
import decision_log
from sql_guard import SqlRejected, validate_single_select

OLLAMA_HOST = os.environ.get("OLLAMA_HOST")
OLLAMA_MODEL = os.environ.get("OLLAMA_MODEL", "llama3")


def _heuristic_reasoning(query, table, column, stats, has_index) -> dict:
    if column and not has_index and stats.get("seq_scan", 0) > 0:
        return {
            "action": "add_index",
            "detail": {"table": table, "columns": [column]},
            "reasoning": (
                f"{table}.{column} is filtered in WHERE but has no index — "
                f"{stats.get('seq_scan')} sequential scans recorded, "
                f"{stats.get('n_live_tup')} live rows"
            ),
        }
    if "select *" in query.lower():
        return {"action": "rewrite", "detail": "select_star",
                "reasoning": "query selects every column; a narrower projection reads less"}
    return {"action": "none", "detail": None, "reasoning": "no actionable pattern found"}


def _ollama_reasoning(query, table, column, stats, has_index):
    prompt = (
        f"A Postgres query is running slow.\nQuery: {query}\n"
        f"Target table.column: {table}.{column}\nTable stats: {stats}\n"
        f"Already indexed on that column: {has_index}\n"
        'Reply with JSON only: {"action": "add_index"|"rewrite"|"none", '
        '"detail": ..., "reasoning": "..."}'
    )
    body = json.dumps({"model": OLLAMA_MODEL, "prompt": prompt, "stream": False}).encode()
    req = urllib.request.Request(
        f"{OLLAMA_HOST}/api/generate", data=body,
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        text = json.loads(resp.read())["response"]
    return json.loads(text)


def _make_runnable(query: str, table: str, column: str, conn) -> str:
    """pg_stat_statements normalizes every literal to $1, $2, ... — those
    can't be re-run as-is since the original bind values aren't stored.
    Sample a real value from the guessed column and reconstruct a runnable
    query with it (via mogrify, not string-splicing). Approximate — the
    sampled value isn't the original one — but real, not a skipped query.
    Returns None if the query can't safely be made runnable.
    """
    placeholders = re.findall(r"\$\d+", query)
    if not placeholders:
        return query
    if not (table and column):
        return None
    if not (tools._IDENT_RE.match(table) and tools._IDENT_RE.match(column)):
        return None
    with tools.read_only_cursor(conn) as cur:
        cur.execute(psycopg2_sql.SQL("SELECT {} FROM {} ORDER BY random() LIMIT 1").format(
            psycopg2_sql.Identifier(column), psycopg2_sql.Identifier(table)))
        row = cur.fetchone()
        if not row:
            return None
        sql_with_percent_s = re.sub(r"\$\d+", "%s", query)
        return cur.mogrify(sql_with_percent_s, tuple(row[0] for _ in placeholders)).decode()


def reason_about_query(query: str, table: str, column: str, stats: dict, has_index: bool) -> dict:
    if OLLAMA_HOST:
        try:
            return _ollama_reasoning(query, table, column, stats, has_index)
        except Exception:
            pass  # model unreachable/misconfigured — fall through to the heuristic
    return _heuristic_reasoning(query, table, column, stats, has_index)


def _process_statement(query, conn, log_conn, auto_approve):
    """Analyse one captured statement. Everything that is re-run or applied is
    checked first: the statement log contains writes and DDL as well as reads."""
    try:
        validate_single_select(query)
    except SqlRejected as exc:
        decision_log.log_decision(
            log_conn, query,
            f"not benchmarked: only a single read-only SELECT is re-run ({exc})",
            "skipped", None, None, approved=False)
        return

    table, column = tools.guess_target(query)
    stats = tools.get_table_stats(table, conn=conn) if table else {}
    has_index = tools.has_index_on(table, column, conn=conn) if table and column else True
    decision = reason_about_query(query, table, column, stats, has_index)

    runnable_query = _make_runnable(query, table, column, conn)
    before = tools.benchmark(runnable_query, conn=conn) if runnable_query else None
    applied_ddl = None
    if decision["action"] == "add_index" and before is not None:
        try:
            detail = decision["detail"]
            ddl = tools.propose_index(detail["table"], detail["columns"])
        except (ValueError, KeyError, TypeError) as exc:
            decision = {"action": "none", "detail": None,
                        "reasoning": f"rejected an unusable index proposal: {exc}"}
            ddl = None
        if ddl is not None:
            name = tools.index_name_of(ddl)
            targets_exist = all(tools.column_exists(detail["table"], c, conn=conn)
                                for c in detail["columns"])
            if not targets_exist:
                decision = {"action": "none", "detail": None,
                            "reasoning": f"proposed {detail['table']}({detail['columns']}) does not exist"}
            elif tools.index_exists(name, conn=conn):
                # IF NOT EXISTS would make this a silent no-op, and a later
                # rollback would then drop an index somebody else created.
                decision = {"action": "none", "detail": None,
                            "reasoning": f"index {name} already exists; the agent does not own it"}
            elif auto_approve:
                tools.apply_index(ddl, conn=conn)
                applied_ddl = ddl

    after = tools.benchmark(runnable_query, conn=conn) if before is not None else None
    rolled_back = False
    if applied_ddl and after and after["mean_ms"] > before["mean_ms"]:
        tools.drop_index(applied_ddl, conn=conn)
        rolled_back = True

    decision_log.log_decision(
        log_conn, query, decision["reasoning"], decision["action"],
        before, after, approved=bool(applied_ddl), rolled_back=rolled_back,
    )


def agent_loop(threshold_ms=1.0, auto_approve=False, iterations=1, poll_seconds=30, conn=None,
               log_conn=None):
    """Runs `iterations` detect->analyze->reason->propose->apply->benchmark
    passes (default 1, for tests/one-shot runs); pass iterations=None for a
    genuinely continuous loop that sleeps poll_seconds between passes.
    """
    conn = conn or tools.get_connection()
    log_conn = log_conn or decision_log.init_db()
    n = 0
    while iterations is None or n < iterations:
        n += 1
        for row in tools.tail_slow_query_log(threshold_ms, conn=conn):
            query = row["query"]
            try:
                _process_statement(query, conn, log_conn, auto_approve)
            except Exception as exc:  # one bad statement must not stop the loop
                try:
                    conn.rollback()
                except Exception:
                    pass
                decision_log.log_decision(
                    log_conn, query, f"skipped after error: {type(exc).__name__}: {exc}",
                    "error", None, None, approved=False)
        if iterations is None:
            time.sleep(poll_seconds)
    return log_conn


if __name__ == "__main__":
    agent_loop(iterations=None, auto_approve=False)
