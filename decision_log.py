import json
import sqlite3
from datetime import datetime, timedelta, timezone


def _utcnow():
    # naive UTC, same stored format as the old _utcnow() (which is deprecated)
    return datetime.now(timezone.utc).replace(tzinfo=None)


SCHEMA = """
CREATE TABLE IF NOT EXISTS decisions (
    id INTEGER PRIMARY KEY,
    ts TEXT,
    query TEXT,
    reasoning TEXT,
    action TEXT,
    benchmark_before TEXT,
    benchmark_after TEXT,
    approved INTEGER,
    rolled_back INTEGER DEFAULT 0
)
"""


def init_db(path="decision_log.sqlite"):
    conn = sqlite3.connect(path)
    conn.execute(SCHEMA)
    conn.commit()
    return conn


def log_decision(conn, query, reasoning, action, before, after, approved, rolled_back=False):
    conn.execute(
        "INSERT INTO decisions (ts, query, reasoning, action, benchmark_before, "
        "benchmark_after, approved, rolled_back) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (
            _utcnow().isoformat(),
            query,
            reasoning,
            action,
            json.dumps(before) if before else None,
            json.dumps(after) if after else None,
            int(bool(approved)),
            int(bool(rolled_back)),
        ),
    )
    conn.commit()


def weekly_report(conn) -> str:
    since = (_utcnow() - timedelta(days=7)).isoformat()
    rows = conn.execute(
        "SELECT query, action, reasoning, benchmark_before, benchmark_after, "
        "approved, rolled_back FROM decisions WHERE ts >= ? ORDER BY ts",
        (since,),
    ).fetchall()

    wins, open_issues = [], []
    for query, action, reasoning, before_json, after_json, approved, rolled_back in rows:
        before = json.loads(before_json) if before_json else None
        after = json.loads(after_json) if after_json else None
        if rolled_back:
            open_issues.append(f"- rolled back ({action}): {query[:80]} — {reasoning}")
        elif before and after and after["mean_ms"] < before["mean_ms"]:
            pct = 100 * (1 - after["mean_ms"] / before["mean_ms"])
            wins.append(f"- {query[:80]}: {before['mean_ms']:.2f}ms -> "
                        f"{after['mean_ms']:.2f}ms ({pct:.0f}% faster, {action})")
        elif action != "none" and not approved:
            open_issues.append(f"- awaiting approval ({action}): {query[:80]} — {reasoning}")

    lines = [f"Weekly performance report — {len(rows)} decisions since {since[:10]}", ""]
    lines.append(f"Wins ({len(wins)}):")
    lines += wins or ["  (none)"]
    lines.append("")
    lines.append(f"Open issues ({len(open_issues)}):")
    lines += open_issues or ["  (none)"]
    return "\n".join(lines)
