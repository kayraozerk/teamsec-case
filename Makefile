# TeamSec adapter — developer entry points.
# Every target is safe to run repeatedly. `make clean` only removes THIS compose project's
# volumes (no `docker system prune`, other projects are never touched).

SHELL := /bin/bash
CARGO_DIR := adapter/rust/loan-normalizer
DATA_SRC ?= ../data
COMPOSE := docker compose
UV := uv run
CARGO_ENV := source $$HOME/.cargo/env 2>/dev/null || true;

.PHONY: help up down logs data-link test-fast test test-slow bench lint fmt rust-build clean env db-local

help:
	@grep -E '^[a-z-]+:.*?## ' $(MAKEFILE_LIST) | awk 'BEGIN{FS=":.*?## "}{printf "  %-12s %s\n", $$1, $$2}'

env: ## Create .env from .env.example if missing
	@test -f .env || { (umask 077; python3 -c "import re,secrets,pathlib;s=pathlib.Path('.env.example').read_text();pathlib.Path('.env').write_text(re.sub(r'change-me[\w-]*',lambda m:secrets.token_hex(32),s))") && echo "created .env with random passwords and keys"; }

up: env ## Build and start db, migrate, bank, web, worker; wait for health
	@$(COMPOSE) up -d --build --wait || { \
		if $(COMPOSE) logs --tail=20 migrate 2>/dev/null | grep "password authentication failed"; then \
			echo "Veritabanı eski bir .env ile kurulmuş: eski .env dosyasını geri koyun ya da"; \
			echo "'make clean' ile bu projenin verisini silin."; \
		else \
			echo "Sistem başlamadı; nedeni yukarıda. Docker açık mı? Port doluysa .env içindeki"; \
			echo "WEB_PORT, BANK_PORT veya DB_HOST_PORT değerini değiştirin."; \
		fi; exit 1; }
	@echo "web:  http://$$($(COMPOSE) port web 8000)"
	@echo "bank: http://$$($(COMPOSE) port bank 8001)"

.PHONY: demo scenarios
demo: up ## Stack + users + data for three banks (DATA=masked: the CSVs of data-link)
	@python3 -m scripts.demo $(if $(filter masked,$(DATA)),--masked)

scenarios: ## The 4 task scenarios over HTTP against the running stack, as a PASS/FAIL table
	@python3 -m scripts.scenarios

.PHONY: llm llm-check
LLM_MODEL ?= mlx-community/Qwen3-4B-Instruct-2507-4bit
llm: ## Local model for the optional category mapping (Apple silicon; 2 GB download once)
	uvx --from mlx-lm==0.32.2 mlx_lm.server --model $(LLM_MODEL) --host 127.0.0.1 --port 8091

llm-check: ## Ask the running model about 47 known values and compare (after a model change)
	$(UV) python -m scripts.llm_check

down: ## Stop the stack (keeps volumes)
	$(COMPOSE) down

logs: ## Follow logs
	$(COMPOSE) logs -f --tail=100

data-link: ## Symlink TeamSec's masked CSVs into data/raw/ (gitignored, never committed)
	@mkdir -p data/raw
	@for f in commercial_credit_masked commercial_payment_plan_masked retail_credit_masked retail_payment_plan_masked; do \
		test -f "$(DATA_SRC)/$$f.csv" || { echo "missing $(DATA_SRC)/$$f.csv"; exit 1; }; \
		ln -sf "$(abspath $(DATA_SRC))/$$f.csv" "data/raw/$$f.csv"; \
	done
	@ls -l data/raw

rust-build: ## Build the loan-normalizer release binary
	$(CARGO_ENV) cd $(CARGO_DIR) && cargo build --release --locked

test-fast: rust-build ## Fast, offline suite (1-2 min): pytest (no slow/realdata/perf) + cargo test
	$(UV) pytest -m "not slow and not realdata and not perf" -q
	$(CARGO_ENV) cd $(CARGO_DIR) && cargo test --locked -q

test: test-fast ## test-fast + real-data regression (skipped if data/raw is empty)
	$(UV) pytest -m "realdata" -q || [ $$? -eq 5 ]  # 5 = no tests collected

test-slow: rust-build ## 200 MiB performance tests
	$(UV) pytest -m "slow or perf" -q

bench: rust-build ## Time, memory and disk use at 20, 100 and 200 MiB (docs/performance.md)
	$(UV) python -m scripts.bench --work-dir data/generated/bench --json data/generated/bench.json

lint: ## ruff + clippy + rustfmt
	$(UV) ruff check .
	$(UV) ruff format --check .
	$(CARGO_ENV) cd $(CARGO_DIR) && cargo clippy --locked -- -D warnings && cargo fmt --check

fmt: ## Auto-format Python and Rust
	$(UV) ruff format .
	$(UV) ruff check --fix .
	$(CARGO_ENV) cd $(CARGO_DIR) && cargo fmt

clean: ## Remove this compose project's containers and volumes
	$(COMPOSE) down -v --remove-orphans
