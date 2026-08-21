# Autonomous Database Performance Agent
**Domain:** Databases · **Tier:** Agentic (2026)  
**Estimated build time:** 4–6 weeks

## What it is
A continuously running agent that monitors your PostgreSQL database, identifies performance problems, and fixes them autonomously. Watches the slow query log, reasons about root causes, rewrites queries, proposes and applies indexes, and explains every decision with before/after benchmarks.

## Why it's 2026
Database performance tuning has always required deep expertise. This agent has that expertise encoded as tools and uses a local LLM to reason about tradeoffs — "should I add a composite index or rewrite the join order?" — the way a senior DBA would, running its analysis in a continuous loop.

## Architecture
```
PostgreSQL slow query log (continuous tail)
    ↓
Performance Agent (local LLM reasoning core)
    ├── Tool: explain_analyze(query)
    ├── Tool: get_table_stats(table)
    ├── Tool: get_index_usage()
    ├── Tool: propose_index(table, columns)
    ├── Tool: rewrite_query(query, strategy)
    ├── Tool: apply_index(ddl)  ← requires human approval
    └── Tool: benchmark(query, before, after)
    ↓
Decision log: reasoning trace + benchmark results for every action
    ↓
Weekly performance report (trends, wins, open issues)
```

## Core features
- Slow query log tail with configurable threshold
- Agentic loop: detect → analyze → reason → propose → (approve) → apply → benchmark
- Human approval gate before any schema changes
- Query rewrite strategies: join reordering, subquery flattening, index hints
- Index advisor: composite vs partial vs covering indexes
- Full decision log — every action has a reasoning trace and benchmark result
- Rollback support if benchmark shows regression

## Tech stack
Python · PostgreSQL · Ollama · MCP tools · SQLite (decision log)
