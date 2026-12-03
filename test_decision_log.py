"""Offline tests for decision_log (SQLite only: no Postgres, no Docker)."""
import json
import sqlite3
from datetime import datetime, timedelta

import decision_log


def _db():
    return decision_log.init_db(":memory:")


def _bench(ms):
    return {"mean_ms": ms}


def test_log_and_report_win():
    c = _db()
    decision_log.log_decision(c, "SELECT * FROM orders WHERE customer_id = 1", "seq scan",
                              "create_index", _bench(100.0), _bench(10.0), approved=True)
    rep = decision_log.weekly_report(c)
    assert "1 decisions" in rep
    assert "90% faster" in rep and "Wins (1)" in rep
    assert "Open issues (0)" in rep


def test_rolled_back_is_an_open_issue():
    c = _db()
    decision_log.log_decision(c, "SELECT 1", "no gain", "create_index", _bench(5), _bench(6),
                              approved=True, rolled_back=True)
    rep = decision_log.weekly_report(c)
    assert "rolled back" in rep and "Open issues (1)" in rep and "Wins (0)" in rep


def test_unapproved_action_awaits_approval_but_none_does_not():
    c = _db()
    decision_log.log_decision(c, "SELECT a", "slow", "create_index", None, None, approved=False)
    decision_log.log_decision(c, "SELECT b", "fine", "none", None, None, approved=False)
    rep = decision_log.weekly_report(c)
    assert "awaiting approval" in rep and "Open issues (1)" in rep


def test_old_rows_are_excluded_from_weekly_report():
    c = _db()
    old = (datetime.utcnow() - timedelta(days=30)).isoformat()
    c.execute("INSERT INTO decisions (ts, query, reasoning, action, approved) VALUES (?,?,?,?,1)",
              (old, "SELECT old", "x", "create_index"))
    c.commit()
    assert "0 decisions" in decision_log.weekly_report(c)


def test_timestamp_format_is_naive_utc_iso():
    c = _db()
    decision_log.log_decision(c, "q", "r", "none", None, None, approved=False)
    ts = c.execute("SELECT ts FROM decisions").fetchone()[0]
    parsed = datetime.fromisoformat(ts)
    assert parsed.tzinfo is None
    assert abs((datetime.utcnow() - parsed).total_seconds()) < 5


def test_benchmarks_stored_as_json():
    c = _db()
    decision_log.log_decision(c, "q", "r", "create_index", _bench(2.5), _bench(1.0), approved=True)
    before = c.execute("SELECT benchmark_before FROM decisions").fetchone()[0]
    assert json.loads(before) == {"mean_ms": 2.5}
    assert isinstance(c, sqlite3.Connection)
