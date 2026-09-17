"""Functional eval: realistic scenarios scored pass/fail against the live
seeded Postgres container, beyond the single pipeline path test_agent.py covers.
"""
import tools
import decision_log
import main

CASES = []


def case(name):
    def wrap(fn):
        CASES.append((name, fn))
        return fn
    return wrap


def _reset(conn):
    tools.drop_index(tools.propose_index("orders", ["customer_id"]), conn=conn)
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


@case("guess_target parses table/column out of a real WHERE clause")
def _(conn):
    table, column = tools.guess_target("SELECT * FROM orders WHERE customer_id = 42")
    assert (table, column) == ("orders", "customer_id"), (table, column)


@case("get_table_stats returns real seeded row counts")
def _(conn):
    stats = tools.get_table_stats("orders", conn=conn)
    assert stats["n_live_tup"] == 200000, stats


@case("heuristic reasoner recommends add_index for an unindexed, scanned column")
def _(conn):
    stats = tools.get_table_stats("orders", conn=conn)
    decision = main.reason_about_query(
        "SELECT * FROM orders WHERE customer_id = 42", "orders", "customer_id", stats, has_index=False
    )
    assert decision["action"] == "add_index", decision


@case("heuristic reasoner does nothing once the column is already indexed")
def _(conn):
    stats = tools.get_table_stats("orders", conn=conn)
    decision = main.reason_about_query(
        "SELECT customer_id FROM orders WHERE customer_id = 42", "orders", "customer_id",
        stats, has_index=True,
    )
    assert decision["action"] == "none", decision


@case("apply_index measurably speeds up the target query (real, not simulated)")
def _(conn):
    q = "SELECT * FROM orders WHERE customer_id = 42"
    before = tools.benchmark(q, runs=5, conn=conn)
    ddl = tools.propose_index("orders", ["customer_id"])
    tools.apply_index(ddl, conn=conn)
    after = tools.benchmark(q, runs=5, conn=conn)
    tools.drop_index(ddl, conn=conn)
    assert after["mean_ms"] < before["mean_ms"], (before, after)


@case("apply_index only ever executes CREATE INDEX (trust boundary)")
def _(conn):
    try:
        tools.apply_index("DROP TABLE orders", conn=conn)
        assert False, "expected a ValueError"
    except ValueError:
        pass


@case("rewrite_query defers join_reorder to the planner instead of faking a rewrite")
def _(conn):
    result = tools.rewrite_query("SELECT * FROM a JOIN b ON a.id=b.a_id", "join_reorder")
    assert result["changed"] is False and "planner" in result["note"], result


@case("decision_log + weekly_report round-trip a real win")
def _(conn):
    log_conn = decision_log.init_db(":memory:")
    decision_log.log_decision(
        log_conn, "SELECT 1", "test", "add_index",
        {"mean_ms": 10.0}, {"mean_ms": 1.0}, approved=True,
    )
    report = decision_log.weekly_report(log_conn)
    assert "90% faster" in report, report


def main_eval():
    conn = tools.get_connection()
    _reset(conn)
    passed = 0
    for name, fn in CASES:
        try:
            fn(conn)
            print(f"PASS  {name}")
            passed += 1
        except Exception as e:
            print(f"FAIL  {name} -- {e!r}")
    _reset(conn)
    print(f"\n{passed}/{len(CASES)} passed")
    return passed == len(CASES)


if __name__ == "__main__":
    import sys
    sys.exit(0 if main_eval() else 1)
