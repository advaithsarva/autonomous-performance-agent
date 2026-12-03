"""pytest setup: the end-to-end test needs the seeded Postgres container.

When Postgres is unreachable (container not started), skip it with a clear
reason instead of failing with a connection error. Offline tests always run.
Start the database with: docker compose up -d --wait
"""
import pytest

DB_TESTS = {"test_agent.py"}


def _db_reachable():
    try:
        import psycopg2
        import tools
        psycopg2.connect(tools.DATABASE_URL, connect_timeout=3).close()
        return True
    except Exception:
        return False


def pytest_collection_modifyitems(config, items):
    needs_db = [i for i in items if i.path.name in DB_TESTS]
    if needs_db and not _db_reachable():
        skip = pytest.mark.skip(reason="Postgres not reachable: run `docker compose up -d --wait` first")
        for i in needs_db:
            i.add_marker(skip)
