# AGENTS.md — project map for AI coding agents

TeamSec case: a multi-tenant financial data integration adapter. A simulated bank publishes
immutable, versioned CSV snapshots; a worker downloads them, a Rust CLI parses/normalizes/
validates them, Python loads them into PostgreSQL staging tables and atomically replaces the
warehouse data per `(tenant_id, loan_type)`.

## Hard rules (read before changing anything)

1. **`tests/scenarios/` assertions mirror the task text. Agents must not change
   them.** If a scenario fails, fix the code. If an assertion contradicts the task text, stop
   and explain it in the PR description instead of editing it.
2. Never commit real data: `data/raw/`, any `*.csv` outside `tests/fixtures/synthetic/` and
   `adapter/contracts/`, or the task `.docx`. Check `git ls-files '*.csv'` before committing.
3. Never commit secrets. Use `.env` (gitignored); document new variables in `.env.example`.
4. ERROR rules only for structure, type/parse, sign/range, required fields and referential
   integrity. Business plausibility and arithmetic rules are WARNING. The real dataset must
   load with **zero ERRORs** (`test_real_dataset_loads_with_zero_errors`). A new ERROR rule
   is added only while that test is green.
5. Financial values are never "fixed"; only formats are normalized. Money and rates are
   `Decimal`/`NUMERIC`, never float.
6. Tenant comes only from the credential (API key or session user). Foreign tenant
   parameter → 403, foreign object id → 404, no credential → 401.
7. Do not copy numbers about the real data into code or tests by hand; they come from
   `scripts/profile_real_data.py` → `tests/fixtures/expected_real.json`.
8. Each of the critical files (`adapter/warehouse.py`, `api/auth.py`, `adapter/tenancy.py`,
   `adapter/sync.py`, `normalize.rs`, `adapter/checks.py`) stays short enough to read in one
   sitting; split it otherwise. Comments starting with `NEDEN` explain *why* a decision was made — keep them.
9. Small PRs on `feat/...` branches, Conventional Commits, CI green before merge.

## Where things live

| Concept | File |
|---|---|
| Field contract (types, units, enums, severities) | `adapter/contracts/fields.toml` |
| Shared normalization test vectors | `adapter/contracts/normalization_cases.csv` |
| Rust normalizer CLI | `adapter/rust/loan-normalizer/` |
| Simulated bank (separate process, port 8001) | `external_bank/`, `config/settings_bank.py` |
| Warehouse publish (atomic replace) | `adapter/warehouse.py`, `adapter/staging.py` (TEMP + COPY) |
| Cross-file SQL rules (X001-X016) | `adapter/checks.py`, `adapter/findings.py` (report shape) |
| Job status transitions | `adapter/jobs.py` |
| Sync pipeline + state machine | `adapter/sync.py`, `adapter/management/commands/sync_worker.py` |
| Optional LLM category mapping | `adapter/llm_mapper.py`, `ctl_llm_mapping`; only `build_request()` decides what is sent |
| Tenant resolution | `adapter/tenancy.py`, `api/auth.py` |
| Profiling metric registry | `adapter/profiling.py` |
| API filters whitelist | `api/filters.py` |
| Dashboard | `dashboard/` |
| The 4 task scenarios | `tests/scenarios/` |

## Commands

```bash
make env                  # once; creates .env with random secrets
make data-link            # link the masked CSVs into data/raw/ (never committed)
make test-fast            # pytest (offline) + cargo test, 1-2 min
make lint                 # ruff + clippy + rustfmt
make up                   # docker compose: db, migrate, bank, web, worker
```

Local development uses a PostgreSQL 16 on `localhost:5432` (see `.env.example`); the compose
database is published on `127.0.0.1:5433`. Rust: `source $HOME/.cargo/env` first.

## Typical change → files

| Request | Touch |
|---|---|
| New category alias (e.g. `Ödendi` → PAID) | `fields.toml` enum + a vector in `normalization_cases.csv` |
| New date format | `normalize.rs` date branch + `fields.toml` `date_formats` + vector |
| Change a rule's severity | `fields.toml` `[rules]` (check the real-data guard test first) |
| New profiling metric | `adapter/profiling.py` registry + `tests/test_profiling.py` |
| New API filter | `api/filters.py::ALLOWED_FILTERS` + test |
