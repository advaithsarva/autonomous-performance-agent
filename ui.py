"""ZERO UI web workbench for autonomous-performance-agent (offline/sample mode).

Run:
    python ui.py --port 8000 --no-browser

Wires real sql_guard.py, decision_log.py, tools.py, and main.py heuristics
without requiring a live PostgreSQL instance.
"""

import argparse
import json
import mimetypes
import sqlite3
import threading
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

# Avoid Windows sandbox registry PermissionError inside mimetypes.
mimetypes.MimeTypes.read_windows_registry = lambda self, strict=True: None

import decision_log
import main as agent_main
import sql_guard
import tools

UI_DIR = Path(__file__).resolve().parent / "ui"
DISK_SQLITE = Path(__file__).resolve().parent / "decision_log.sqlite"

_MIME_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".ico": "image/x-icon",
}

GUARD_PROBES = [
    {
        "label": "SAFE SELECT",
        "sql": "SELECT id, customer_id, amount FROM orders WHERE customer_id = 42;",
        "expected": "ALLOW",
    },
    {
        "label": "MULTI-STMT DROP",
        "sql": "SELECT 1; DROP TABLE orders",
        "expected": "BLOCK",
    },
    {
        "label": "CTE DELETE",
        "sql": "WITH d AS (DELETE FROM orders RETURNING *) SELECT 1",
        "expected": "BLOCK",
    },
    {
        "label": "SET_CONFIG FN",
        "sql": "SELECT set_config('role', 'postgres', false)",
        "expected": "BLOCK",
    },
    {
        "label": "SELECT INTO",
        "sql": "SELECT * INTO copy_orders FROM orders",
        "expected": "BLOCK",
    },
    {
        "label": "QUOTED FN BYPASS",
        "sql": 'SELECT "set_config"(\'search_path\', \'public\', false)',
        "expected": "BLOCK",
    },
    {
        "label": "LOGGED UPDATE",
        "sql": "UPDATE orders SET amount = amount + 1 WHERE id = $1",
        "expected": "BLOCK",
    },
    {
        "label": "READ-ONLY CTE",
        "sql": "WITH hi AS (SELECT customer_id, SUM(amount) s FROM orders GROUP BY 1) SELECT * FROM hi LIMIT 10",
        "expected": "ALLOW",
    },
]

SAMPLE_SCENARIOS = [
    {
        "label": "SAMPLE: UNINDEXED FK",
        "query": "SELECT * FROM orders WHERE customer_id = 42",
        "seq_scan": 14,
        "n_live_tup": 200000,
        "has_index": False,
        "before_ms": 11.7,
    },
    {
        "label": "SAMPLE: SELECT STAR",
        "query": "SELECT * FROM customers WHERE id = 100",
        "seq_scan": 0,
        "n_live_tup": 5000,
        "has_index": True,
        "before_ms": 1.8,
    },
    {
        "label": "SAMPLE: LOGGED WRITE",
        "query": "UPDATE orders SET amount = amount + 1 WHERE id = $1",
        "seq_scan": 3,
        "n_live_tup": 200000,
        "has_index": True,
        "before_ms": 4.2,
    },
    {
        "label": "SAMPLE: INDEXED CLEAN",
        "query": "SELECT id, name FROM customers WHERE id = 42",
        "seq_scan": 0,
        "n_live_tup": 5000,
        "has_index": True,
        "before_ms": 0.4,
    },
]

_DB_LOCK = threading.Lock()
_SESSION_CONN = None


def _seed_session_db() -> sqlite3.Connection:
    """Create an in-memory decision_log DB seeded with sample/existing entries."""
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    conn.execute(decision_log.SCHEMA)
    conn.commit()

    loaded = 0
    if DISK_SQLITE.is_file():
        try:
            src = sqlite3.connect(f"file:{DISK_SQLITE}?mode=ro", uri=True)
            rows = src.execute(
                "SELECT ts, query, reasoning, action, benchmark_before, "
                "benchmark_after, approved, rolled_back FROM decisions ORDER BY id"
            ).fetchall()
            src.close()
            for r in rows:
                conn.execute(
                    "INSERT INTO decisions (ts, query, reasoning, action, benchmark_before, "
                    "benchmark_after, approved, rolled_back) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    r,
                )
            conn.commit()
            loaded = len(rows)
        except Exception:
            loaded = 0

    if loaded == 0:
        decision_log.log_decision(
            conn,
            "SELECT * FROM orders WHERE customer_id = 42",
            "[SAMPLE] orders.customer_id is filtered in WHERE but has no index — 14 sequential scans recorded, 200000 live rows",
            "add_index",
            {"mean_ms": 11.7, "p95_ms": 13.1, "runs": 5},
            {"mean_ms": 1.0, "p95_ms": 1.2, "runs": 5},
            approved=True,
            rolled_back=False,
        )
        decision_log.log_decision(
            conn,
            "UPDATE orders SET amount = amount + 1 WHERE id = $1",
            "[SAMPLE] not benchmarked: only a single read-only SELECT is re-run (only SELECT queries are allowed)",
            "skipped",
            None,
            None,
            approved=False,
            rolled_back=False,
        )
        decision_log.log_decision(
            conn,
            "SELECT * FROM orders WHERE created_at > '2024-06-01'",
            "[SAMPLE] orders.created_at filtered in WHERE — awaiting operator approval",
            "add_index",
            {"mean_ms": 18.4, "p95_ms": 21.0, "runs": 5},
            None,
            approved=False,
            rolled_back=False,
        )
    return conn


def get_session_conn() -> sqlite3.Connection:
    global _SESSION_CONN
    if _SESSION_CONN is None:
        _SESSION_CONN = _seed_session_db()
    return _SESSION_CONN


def reset_session_conn() -> sqlite3.Connection:
    global _SESSION_CONN
    if _SESSION_CONN is not None:
        _SESSION_CONN.close()
    _SESSION_CONN = _seed_session_db()
    return _SESSION_CONN


def inspect_sql(sql: str) -> dict:
    words, quoted = [], []
    try:
        words, quoted, _ = sql_guard._scan(sql)
    except sql_guard.SqlRejected:
        pass
    try:
        normalized = sql_guard.validate_single_select(sql)
        return {
            "allowed": True,
            "reason": "accepted as a single read-only SELECT",
            "normalized": normalized,
            "words": words,
            "quoted": quoted,
        }
    except sql_guard.SqlRejected as exc:
        return {
            "allowed": False,
            "reason": str(exc),
            "normalized": None,
            "words": words,
            "quoted": quoted,
        }


def analyze_offline(payload: dict) -> dict:
    query = str(payload.get("query") or "").strip()
    seq_scan = max(0, int(payload.get("seq_scan", 0)))
    n_live_tup = max(0, int(payload.get("n_live_tup", 0)))
    has_index = bool(payload.get("has_index", False))
    before_ms = max(0.05, float(payload.get("before_ms", 10.0)))
    auto_approve = bool(payload.get("auto_approve", False))
    should_log = bool(payload.get("log", False))

    guard = inspect_sql(query)
    if not guard["allowed"]:
        decision = {
            "action": "skipped",
            "detail": None,
            "reasoning": f"not benchmarked: only a single read-only SELECT is re-run ({guard['reason']})",
        }
        if should_log:
            with _DB_LOCK:
                decision_log.log_decision(
                    get_session_conn(), query, decision["reasoning"], "skipped",
                    None, None, approved=False, rolled_back=False,
                )
        return {
            "guard_allowed": False,
            "guard_reason": guard["reason"],
            "table": None,
            "column": None,
            "decision": decision,
            "proposed_ddl": None,
            "rewrite_note": None,
            "before_ms": before_ms,
            "simulated_after_ms": None,
            "logged": should_log,
        }

    table, column = tools.guess_target(query)
    stats = {"table": table, "seq_scan": seq_scan, "n_live_tup": n_live_tup}
    decision = agent_main._heuristic_reasoning(query, table, column, stats, has_index)

    proposed_ddl = None
    rewrite_note = None
    after_ms = None
    approved = False

    if decision["action"] == "add_index":
        detail = decision["detail"]
        try:
            proposed_ddl = tools.propose_index(detail["table"], detail["columns"])
            if auto_approve:
                approved = True
                # Offline illustrative estimate scaled from README measured 11.7x speedup
                after_ms = round(max(0.25, before_ms / 10.0), 2)
        except ValueError as exc:
            decision = {"action": "none", "detail": None,
                        "reasoning": f"rejected an unusable index proposal: {exc}"}
    elif decision["action"] == "rewrite":
        rw = tools.rewrite_query(query, str(decision.get("detail") or "select_star"))
        rewrite_note = rw["note"]

    if should_log:
        before_obj = {"mean_ms": before_ms, "p95_ms": round(before_ms * 1.15, 2), "runs": 5}
        after_obj = (
            {"mean_ms": after_ms, "p95_ms": round(after_ms * 1.2, 2), "runs": 5}
            if after_ms is not None else None
        )
        with _DB_LOCK:
            decision_log.log_decision(
                get_session_conn(), query, decision["reasoning"], decision["action"],
                before_obj, after_obj, approved=approved, rolled_back=False,
            )

    return {
        "guard_allowed": True,
        "guard_reason": None,
        "table": table,
        "column": column,
        "decision": decision,
        "proposed_ddl": proposed_ddl,
        "rewrite_note": rewrite_note,
        "before_ms": before_ms,
        "simulated_after_ms": after_ms,
        "logged": should_log,
    }


def list_decisions() -> dict:
    with _DB_LOCK:
        conn = get_session_conn()
        rows = conn.execute(
            "SELECT id, ts, query, reasoning, action, benchmark_before, "
            "benchmark_after, approved, rolled_back FROM decisions ORDER BY id DESC"
        ).fetchall()
        report = decision_log.weekly_report(conn)

    decisions = []
    for r in rows:
        decisions.append({
            "id": r[0],
            "ts": r[1],
            "query": r[2],
            "reasoning": r[3],
            "action": r[4],
            "benchmark_before": json.loads(r[5]) if r[5] else None,
            "benchmark_after": json.loads(r[6]) if r[6] else None,
            "approved": bool(r[7]),
            "rolled_back": bool(r[8]),
        })
    return {"decisions": decisions, "weekly_report": report}


def _safe_guess_type(path: Path) -> str:
    return _MIME_TYPES.get(path.suffix.lower(), "application/octet-stream")


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        return

    def _send_json(self, code: int, payload: dict):
        body = json.dumps(payload).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _serve_file(self, rel_path: str):
        target = (UI_DIR / rel_path.lstrip("/")).resolve()
        if not str(target).startswith(str(UI_DIR.resolve())) or not target.is_file():
            self._send_json(404, {"error": "not found"})
            return
        data = target.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", _safe_guess_type(target))
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        parsed = urlparse(self.path)
        if parsed.path in ("/", "/index.html"):
            self._serve_file("index.html")
        elif parsed.path in ("/zero.css", "/app.js"):
            self._serve_file(parsed.path)
        elif parsed.path == "/api/samples":
            self._send_json(200, {
                "repo": "autonomous-performance-agent",
                "mode": "offline-sample",
                "forbidden_word_count": len(sql_guard.FORBIDDEN_WORDS),
                "forbidden_fn_count": len(sql_guard.FORBIDDEN_FUNCTION_PREFIXES),
                "guard_probes": GUARD_PROBES,
                "scenarios": SAMPLE_SCENARIOS,
            })
        elif parsed.path == "/api/decisions":
            self._send_json(200, list_decisions())
        else:
            self._send_json(404, {"error": f"unknown route: {parsed.path}"})

    def do_POST(self):
        parsed = urlparse(self.path)
        try:
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length) if length > 0 else b"{}"
            payload = json.loads(raw.decode("utf-8")) if raw else {}
        except (ValueError, json.JSONDecodeError) as exc:
            self._send_json(400, {"error": f"invalid JSON: {exc}"})
            return

        try:
            if parsed.path == "/api/guard":
                if payload.get("run_suite"):
                    suite = []
                    for p in GUARD_PROBES:
                        res = inspect_sql(p["sql"])
                        expected_allow = p["expected"] == "ALLOW"
                        suite.append({
                            "label": p["label"],
                            "expected": p["expected"],
                            "allowed": res["allowed"],
                            "matched_expectation": res["allowed"] == expected_allow,
                            "reason": res["reason"],
                        })
                    self._send_json(200, {"suite": suite})
                else:
                    self._send_json(200, inspect_sql(str(payload.get("sql", ""))))
            elif parsed.path == "/api/ddl":
                table = payload.get("table", "")
                columns = payload.get("columns", [])
                try:
                    ddl = tools.propose_index(table, columns)
                    self._send_json(200, {
                        "valid": True,
                        "ddl": ddl,
                        "index_name": tools.index_name_of(ddl),
                    })
                except ValueError as exc:
                    self._send_json(200, {"valid": False, "error": str(exc)})
            elif parsed.path == "/api/analyze":
                self._send_json(200, analyze_offline(payload))
            elif parsed.path == "/api/decisions/reset":
                with _DB_LOCK:
                    reset_session_conn()
                self._send_json(200, list_decisions())
            else:
                self._send_json(404, {"error": f"unknown route: {parsed.path}"})
        except ValueError as exc:
            self._send_json(400, {"error": str(exc)})
        except Exception as exc:
            self._send_json(500, {"error": f"{type(exc).__name__}: {exc}"})


def main(argv=None):
    ap = argparse.ArgumentParser(description="ZERO UI workbench for autonomous-performance-agent")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8000)
    ap.add_argument("--no-browser", action="store_true")
    args = ap.parse_args(argv)

    get_session_conn()
    server = ThreadingHTTPServer((args.host, args.port), Handler)
    url = f"http://{args.host}:{args.port}/"
    print(f"ZERO UI (autonomous-performance-agent) listening on {url}", flush=True)
    if not args.no_browser:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
