# Makefile

MUTMUT_CHILDREN ?= 4

.PHONY: all format check validate test test-cov local-test bandit mutation vulture complexity xenon pyright reformat-ruff fix-ruff fix
NSD_CONTROL_PORT ?= 8952

# Default target: runs format and check
all: validate test

# Format the code using ruff
format:
	uv run ruff format --check --diff .

reformat-ruff:
	uv run ruff format .

# Check the code using ruff
check:
	uv run ruff check .

fix-ruff:
	uv run ruff check . --fix

fix: reformat-ruff fix-ruff
	@echo "Updated code."

vulture:
	uv run vulture . --exclude .venv,migrations,tests,mutants --make-whitelist

complexity:
	uv run radon cc src/ tests/ -a -nc

xenon:
	uv run xenon -b D -m B -a B src/

pyright:
	uv run pyright

bandit:
	uv run bandit -c pyproject.toml -r src/

test:
	uv run pytest -m "not integration"

test-cov:
	uv run pytest -m "not integration" --cov --cov-report=xml --cov-report=term-missing

local-test:
	@set -eu; \
	mkdir -p .integration-runtime/certs; \
	mkdir -p .integration-runtime/state; \
	mkdir -p .integration-runtime/zones/dynamic; \
	trap 'NSD_CONTROL_PORT=$(NSD_CONTROL_PORT) docker compose -f docker-compose.integration.yml logs || true; NSD_CONTROL_PORT=$(NSD_CONTROL_PORT) docker compose -f docker-compose.integration.yml down -v || true' EXIT; \
	NSD_CONTROL_PORT=$(NSD_CONTROL_PORT) docker compose -f docker-compose.integration.yml up -d --build; \
	NSD_CONTROL_PORT=$(NSD_CONTROL_PORT) docker compose -f docker-compose.integration.yml exec -T nsd nsd-checkconf /etc/nsd/nsd.conf; \
	for i in $$(seq 1 60); do \
		if NSD_CONTROL_PORT=$(NSD_CONTROL_PORT) docker compose -f docker-compose.integration.yml exec -T nsd nsd-control -c /etc/nsd/nsd.conf status >/tmp/nsd-status.log 2>&1; then \
			break; \
		fi; \
		sleep 1; \
	done; \
	NSD_CONTROL_PORT=$(NSD_CONTROL_PORT) docker compose -f docker-compose.integration.yml exec -T nsd nsd-control -c /etc/nsd/nsd.conf status >/tmp/nsd-status.log 2>&1; \
	cat /tmp/nsd-status.log; \
	PYNSD_TEST_CONTROL_PORT=$(NSD_CONTROL_PORT) uv run pytest -m integration tests/test_integration.py -v --timeout=120

# Mutation testing (mutates src/pynsd/, runs the unit suite per mutant)
mutation:
	uv run mutmut run --max-children $(MUTMUT_CHILDREN)
	uv run mutmut results

# Validate the code (format + check)
validate: format check complexity pyright vulture bandit
	@echo "Validation passed. Your code is ready to push."
