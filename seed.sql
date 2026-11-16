CREATE EXTENSION IF NOT EXISTS pg_stat_statements;

SELECT setseed(0.42);

CREATE TABLE customers (
    id SERIAL PRIMARY KEY,
    name TEXT NOT NULL,
    signup_date DATE NOT NULL
);

-- customer_id has NO index — deliberately, so there is always a real
-- performance problem for the agent to find and fix.
CREATE TABLE orders (
    id SERIAL PRIMARY KEY,
    customer_id INTEGER NOT NULL REFERENCES customers(id),
    amount NUMERIC(10, 2) NOT NULL,
    created_at TIMESTAMP NOT NULL
);

INSERT INTO customers (name, signup_date)
SELECT 'customer_' || i, DATE '2024-01-01' + (random() * 600)::int
FROM generate_series(1, 5000) AS i;

INSERT INTO orders (customer_id, amount, created_at)
SELECT (random() * 4999 + 1)::int,
       (random() * 500)::numeric(10, 2),
       TIMESTAMP '2024-01-01' + (random() * 600) * INTERVAL '1 day'
FROM generate_series(1, 200000);

ANALYZE customers;
ANALYZE orders;

-- discard stats from the seed load itself so the agent only ever sees
-- queries the *test/eval suite* runs
SELECT pg_stat_statements_reset();

-- Statements captured from pg_stat_statements are re-run to benchmark them, but
-- only as this SELECT-only role (see tools.read_only_cursor). The agent itself
-- needs CREATE INDEX, so it is a member of the role rather than the role.
CREATE ROLE perf_reader NOLOGIN;
GRANT USAGE ON SCHEMA public TO perf_reader;
GRANT SELECT ON ALL TABLES IN SCHEMA public TO perf_reader;
GRANT perf_reader TO agent;
