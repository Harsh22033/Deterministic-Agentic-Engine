# Demo and Verification Guide

## 1. Offline Verification (No PostgreSQL or Qwen Required)

```bash
uv sync --frozen --dev

# Lint all packages
uv run ruff check engine_core/ reference_domains/ industrial/ tests/ acceptance/ streamlit_app.py

# Full offline test suite (includes semantic mutation, oracle mutation, security & library portability tests)
IAE_PG_TEST=0 uv run pytest tests/ -q

# Functional acceptance (deterministic offline subset)
uv run python -m acceptance.offline

# Independent raw-SQL stabilization_v2 suite
uv run python -m acceptance.stabilization_runner_v2 --split dev
uv run python -m acceptance.stabilization_runner_v2 --split heldout
```

## 2. Environment Setup for Live Services (WSL / Linux)

```bash
cp .env.example .env
# Generate independent >=32-byte secrets (never reuse across variables):
python -c "import secrets; print(secrets.token_urlsafe(32))"
```

Set in `.env` (keep private, never commit):
- `DATABASE_URL=postgresql://agent_user@127.0.0.1:5432/industrial_agent`
- `PGPASSWORD=<db-password>`
- `READER_API_KEY=<random-32+>`
- `OPERATOR_API_KEY=<random-32+>`
- `APPROVAL_SIGNING_SECRET=<random-32+>`
- `LOCAL_PLANNER_URL=http://127.0.0.1:8081`

## 3. Live Database, API, and Dashboard Startup

```bash
# Run migrations
uv run alembic upgrade head

# Start FastAPI backend
uv run uvicorn industrial.api:app --host 127.0.0.1 --port 8000

# In a second terminal, start Streamlit dashboard
uv run streamlit run streamlit_app.py --server.address 127.0.0.1 --server.port 8501
```

## 4. Live PostgreSQL Transaction & Concurrency Tests (Isolated `industrial_agent_test` ONLY)

```bash
IAE_PG_TEST=1 uv run pytest tests/test_stabilization_m6.py tests/test_po_acceptance.py -v
```

## 5. Live Qwen Baseline on Frozen `m7_fresh_v1.jsonl`

With local `llama.cpp` serving on `127.0.0.1:8081`:

```bash
curl -sf http://127.0.0.1:8081/health
PYTHONPATH=. uv run python evaluation/phase11_m7/run_m7_live.py
```

*(Note: verify hash paths inside `evaluation/phase11_m7/` if running from the release directory rather than the original workspace `.acceptance/phase11_m7/`.)*
