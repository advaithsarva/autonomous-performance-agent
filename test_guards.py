# Offline tests (no database, no Docker): python test_guards.py
# Regression tests for audit findings P-perf-01 (re-running logged writes) and
# P-perf-02 (identifier injection into generated DDL).
import tools, main, decision_log
from sql_guard import SqlRejected


class Cur:
    def __init__(self, log): self.log = log
    def __enter__(self): return self
    def __exit__(self, *a): return False
    def execute(self, q, p=None): self.log.append(str(getattr(q, "as_string", lambda c: q)(None)) if hasattr(q, "as_string") and False else q)
    def fetchall(self): return []
    def fetchone(self): return None


class Conn:
    def __init__(self): self.log = []; self.autocommit = False; self.closed = 0; self.rollbacks = 0
    def cursor(self, **k): return Cur(self.log)
    def rollback(self): self.rollbacks += 1
    def commit(self): pass
    def close(self): self.closed = 1


def raises(f, exc, *a):
    try: f(*a)
    except exc: return True
    return False


def main_():
    # identifiers
    assert tools.propose_index("orders", ["customer_id"]).endswith("ON orders (customer_id)")
    for bad_t, bad_c in [("orders; DROP TABLE x", ["a"]), ("orders", ["a); DROP TABLE x; --"]),
                         ('"orders"', ["a"]), ("Orders", ["a"]), ("orders", []), ("orders", ["a b"]),
                         ("orders", "customer_id"), (None, ["a"]), ("", ["a"])]:
        assert raises(tools.propose_index, ValueError, bad_t, bad_c), (bad_t, bad_c)

    # apply_index only runs the exact shape propose_index makes
    c = Conn()
    ddl = tools.propose_index("orders", ["customer_id"])
    assert tools.apply_index(ddl, conn=c) and c.autocommit is False  # autocommit restored
    for evil in (ddl + "; DROP TABLE orders", "CREATE INDEX x ON t (a); DROP TABLE t",
                 "CREATE INDEX CONCURRENTLY IF NOT EXISTS i ON t (a) WHERE (SELECT 1)=1",
                 "DROP TABLE orders", "CREATE INDEX ON t (a)"):
        assert raises(tools.apply_index, ValueError, evil, Conn()), evil
    assert tools.drop_index("DROP TABLE orders", conn=Conn()) is False

    # benchmark / explain refuse anything but one SELECT, before touching the DB
    for sql in ("UPDATE orders SET amount = 0", "DELETE FROM orders", "SELECT 1; DROP TABLE t",
                "INSERT INTO t VALUES (1)", "WITH d AS (DELETE FROM t RETURNING *) SELECT 1",
                "SELECT * INTO x FROM t", "CREATE INDEX i ON t(a)", "SELECT set_config('role','x',false)"):
        c = Conn()
        assert raises(tools.benchmark, SqlRejected, sql, 1, c), sql
        assert raises(tools.explain_analyze, SqlRejected, sql, c), sql
        assert c.log == [], ("reached the database", sql, c.log)

    # a valid SELECT runs inside a read-only, time-limited transaction as perf_reader
    c = Conn()
    tools.benchmark("SELECT * FROM orders WHERE customer_id = 1", runs=2, conn=c)
    joined = " | ".join(str(x) for x in c.log)
    assert "READ ONLY" in joined and "statement_timeout" in joined, c.log
    assert c.rollbacks >= 1 and c.autocommit is False

    # the loop skips and logs a logged write instead of replaying it
    c = Conn(); log = decision_log.init_db(":memory:")
    main._process_statement("UPDATE orders SET amount = amount + 1 WHERE id = $1", c, log, True)
    main._process_statement("SELECT 1; DELETE FROM orders", c, log, True)
    rows = log.execute("SELECT action, approved FROM decisions").fetchall()
    assert rows == [("skipped", 0), ("skipped", 0)], rows
    assert c.log == [], c.log

    print("guard assertions passed")


def test_guards_offline():
    main_()  # lets pytest collect this script-style suite


if __name__ == "__main__":
    main_()
