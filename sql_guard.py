"""Decide whether a string is one read-only SELECT.

(Copy of query-plan-visualizer/backend/sql_guard.py; keep the two in sync until
this becomes a shared package. Here the strings come from pg_stat_statements,
which records every statement any client ran, including INSERT/UPDATE/DELETE.)

WHY THIS EXISTS
---------------
EXPLAIN ANALYZE executes the statement it is given. The previous guard was
`sql.lower().startswith("select")`, which accepts `SELECT 1; DROP TABLE t` (a
second statement), `SELECT ... INTO newtable`, and a `WITH` that hides a DELETE.

This module is the FIRST layer. It rejects, before any database call:
  * more than one statement (a `;` outside strings and comments),
  * anything that is not SELECT or WITH,
  * data-modifying keywords (INSERT, UPDATE, DELETE, MERGE), SELECT INTO and
    row locking (FOR UPDATE/SHARE),
  * functions that run arbitrary SQL, touch files, change roles, or consume
    sequences (query_to_xml, set_config, pg_read_file, lo_*, dblink*, ...).

It is a keyword filter over a proper tokenizer (strings, quoted identifiers,
dollar quotes and comments are skipped), not a SQL parser, so it can still be
wrong in both directions. That is why it is NOT the security boundary: the
database enforces the boundary with a SELECT-only role, a read-only
transaction and a statement timeout (see tools.read_only_cursor). Treat a false negative here
as a reason to tighten the database role, not as acceptable.
"""
import re

MAX_SQL_CHARS = 10_000

_WORD = re.compile(r"[A-Za-z_\u0080-￿][A-Za-z0-9_$\u0080-￿]*")

# Words that must not appear outside a string or comment.
FORBIDDEN_WORDS = frozenset({
    "insert", "update", "delete", "merge", "into", "share",
    "copy", "call", "do", "truncate", "alter", "create", "drop", "grant",
    "revoke", "vacuum", "analyze", "listen", "notify", "lock", "execute",
    "prepare", "deallocate", "discard", "reindex", "cluster", "refresh",
    "comment", "security", "reset", "set", "show",
})
# `analyze`, `set`, `show`, `comment` are statements; none is needed inside a
# plain SELECT. (Postgres allows `analyze` only as a statement or EXPLAIN option.)

# Function names (or prefixes) with side effects or arbitrary reach.
FORBIDDEN_FUNCTION_PREFIXES = (
    "set_config", "query_to_xml", "table_to_xml", "schema_to_xml",
    "database_to_xml", "cursor_to_xml", "dblink", "lo_", "pg_read",
    "pg_ls", "pg_stat_file", "pg_terminate", "pg_cancel", "pg_reload",
    "pg_rotate", "pg_promote", "pg_switch", "pg_create", "pg_drop",
    "pg_logical", "pg_replication", "pg_advisory", "pg_notify",
    "pg_file", "pg_export_snapshot", "nextval", "setval",
    "pg_import", "pg_wal", "pg_backup", "pg_start", "pg_stop",
    "xmlschema", "pg_sleep_for_ever",
)


class SqlRejected(ValueError):
    """The statement is not an acceptable single read-only SELECT."""


def _scan(sql: str):
    """Return (code_words, quoted_identifiers, semicolon_positions_in_code).

    Strings, comments and dollar-quoted bodies are skipped; quoted identifiers
    are returned separately so their text can be checked against the function
    denylist (`"set_config"(...)` is still set_config).
    """
    words, quoted, semis = [], [], []
    i, n = 0, len(sql)
    code_after_semicolon = False
    while i < n:
        c = sql[i]
        if c.isspace():
            i += 1
            continue
        if sql.startswith("--", i):
            j = sql.find("\n", i)
            i = n if j == -1 else j + 1
            continue
        if sql.startswith("/*", i):
            depth, i = 1, i + 2
            while i < n and depth:
                if sql.startswith("/*", i):
                    depth, i = depth + 1, i + 2
                elif sql.startswith("*/", i):
                    depth, i = depth - 1, i + 2
                else:
                    i += 1
            if depth:
                raise SqlRejected("unterminated /* comment")
            continue
        if c in "uU" and sql.startswith("&", i + 1) and i + 2 < n and sql[i + 2] in "\"'":
            raise SqlRejected("unicode escape strings/identifiers (U&...) are not allowed")
        if c == "'" or (c in "eE" and i + 1 < n and sql[i + 1] == "'"
                        and (i == 0 or not (sql[i - 1].isalnum() or sql[i - 1] == "_"))):
            escape = c != "'"
            i += 2 if escape else 1
            while True:
                if i >= n:
                    raise SqlRejected("unterminated string literal")
                if escape and sql[i] == "\\":
                    i += 2
                    continue
                if sql[i] == "'":
                    if i + 1 < n and sql[i + 1] == "'":
                        i += 2
                        continue
                    i += 1
                    break
                i += 1
            if code_after_semicolon:
                raise SqlRejected("more than one statement")
            continue
        if c == '"':
            j = i + 1
            buf = []
            while True:
                if j >= n:
                    raise SqlRejected("unterminated quoted identifier")
                if sql[j] == '"':
                    if j + 1 < n and sql[j + 1] == '"':
                        buf.append('"')
                        j += 2
                        continue
                    break
                buf.append(sql[j])
                j += 1
            quoted.append("".join(buf).lower())
            i = j + 1
            if code_after_semicolon:
                raise SqlRejected("more than one statement")
            continue
        if c == "$":
            m = re.match(r"\$([A-Za-z_][A-Za-z0-9_]*)?\$", sql[i:])
            if m:
                tag = m.group(0)
                j = sql.find(tag, i + len(tag))
                if j == -1:
                    raise SqlRejected("unterminated dollar-quoted string")
                i = j + len(tag)
                if code_after_semicolon:
                    raise SqlRejected("more than one statement")
                continue
        if c == ";":
            semis.append(i)
            code_after_semicolon = True
            i += 1
            continue
        m = _WORD.match(sql, i)
        if m:
            if code_after_semicolon:
                raise SqlRejected("more than one statement")
            words.append(m.group(0).lower())
            i = m.end()
            continue
        if code_after_semicolon:
            raise SqlRejected("more than one statement")
        i += 1
    return words, quoted, semis


def validate_single_select(sql) -> str:
    """Return the statement with any trailing `;` removed, or raise SqlRejected."""
    if not isinstance(sql, str):
        raise SqlRejected("query must be a string")
    sql = sql.strip()
    if not sql:
        raise SqlRejected("query is required")
    if len(sql) > MAX_SQL_CHARS:
        raise SqlRejected(f"query is longer than {MAX_SQL_CHARS} characters")
    if "\x00" in sql:
        raise SqlRejected("NUL byte in query")

    words, quoted, semis = _scan(sql)
    if not words:
        raise SqlRejected("query is empty after removing comments")
    if len(semis) > 1:
        raise SqlRejected("more than one statement")
    if semis:
        # the only `;` allowed is the last thing in the string
        tail = sql[semis[0] + 1:]
        if _scan(tail)[0] or _scan(tail)[1]:
            raise SqlRejected("more than one statement")
        sql = sql[:semis[0]].rstrip()

    if words[0] not in ("select", "with"):
        raise SqlRejected("only SELECT queries are allowed (EXPLAIN ANALYZE executes the query)")

    for word in words:
        if word in FORBIDDEN_WORDS:
            raise SqlRejected(f"{word.upper()} is not allowed in an analysed query")
    for name in words + quoted:
        for prefix in FORBIDDEN_FUNCTION_PREFIXES:
            if name.startswith(prefix):
                raise SqlRejected(f"{name} is not allowed in an analysed query")
    return sql
