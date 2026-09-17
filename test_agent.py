"""End-to-end smoke test against the live seeded Postgres container
(docker compose up -d before running this). Not a mocked unit suite —
drives the real detect->reason->propose->apply->benchmark->log pipeline.
"""
import decision_log
import main
import tools

TABLE, COLUMN = "orders", "customer_id"


def _reset(conn):
    tools.drop_index(tools.propose_index(TABLE, [COLUMN]), conn=conn)
    # ANALYZE before the pg_stat_statements reset, never after: seed.sql runs
    # it, but the postgres image runs init scripts against a temporary server
    # that is then shut down and replaced, and table statistics collected there
    # do not survive that restart -- a freshly created container reports
    # n_live_tup = 0 for a table holding 200k rows. Ordering matters because
    # ANALYZE is itself a statement: run it after the reset and the agent finds
    # "ANALYZE orders" in the slow-query log, tries to benchmark it, and
    # benchmark() raises because an ANALYZE returns no rows to fetch.
    with conn.cursor() as cur:
        cur.execute("ANALYZE customers")
        cur.execute("ANALYZE orders")
        cur.execute("SELECT pg_stat_statements_reset()")
    conn.commit()


def test_agent():
    conn = tools.get_connection()
    _reset(conn)
    assert not tools.has_index_on(TABLE, COLUMN, conn=conn)

    # register a real slow query in pg_stat_statements (customer_id is unindexed)
    for _ in range(5):
        tools.benchmark(f"SELECT * FROM {TABLE} WHERE {COLUMN} = 42", runs=1, conn=conn)

    # A backend accumulates its pg_stat_user_tables counters locally and flushes
    # them on a timer, so seq_scan can still read 0 the instant after the five
    # queries above ran. main.py's reasoner needs seq_scan > 0 to recommend an
    # index, so without this the agent declines, no index is created, and the
    # assertion below fails for timing reasons with nothing wrong in the agent.
    # pg_stat_force_next_flush (PG15+) flushes this backend's pending stats now,
    # which is exact where a sleep would only be probable.
    with conn.cursor() as cur:
        cur.execute("SELECT pg_stat_force_next_flush()")
    conn.commit()

    slow = tools.tail_slow_query_log(0.5, conn=conn)
    assert any(COLUMN in r["query"] for r in slow), slow

    log_conn = decision_log.init_db(":memory:")
    main.agent_loop(threshold_ms=0.5, auto_approve=True, iterations=1, conn=conn, log_conn=log_conn)

    assert tools.has_index_on(TABLE, COLUMN, conn=conn), "agent should have created the index"

    row = log_conn.execute(
        "SELECT action, approved, rolled_back FROM decisions WHERE action='add_index'"
    ).fetchone()
    assert row is not None and row[1] == 1 and row[2] == 0, row

    report = decision_log.weekly_report(log_conn)
    assert "Wins (1)" in report or "Wins (" in report and "faster" in report, report

    # rollback mechanism, tested directly against the real index it just made
    assert tools.drop_index(tools.propose_index(TABLE, [COLUMN]), conn=conn)
    assert not tools.has_index_on(TABLE, COLUMN, conn=conn)

    print("OK — all assertions passed")


if __name__ == "__main__":
    test_agent()
