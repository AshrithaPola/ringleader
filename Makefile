.PHONY: help up down migrate seed test test-unit lint fmt codegen validate talk serve

SCHEMA := packages/deployment-schema/deployment.schema.json
MODELS := apps/voice-runtime/src/voice_runtime/config/models.py
GATEWAY := apps/tool-gateway
COMPOSE := docker compose --env-file .env -f infra/docker-compose.yml

help:
	@grep -E '^[a-z-]+:.*## ' $(MAKEFILE_LIST) | awk -F':.*## ' '{printf "  %-10s %s\n", $$1, $$2}'

.env:
	cp .env.example .env

up: .env ## Start Postgres, Prometheus and Grafana; wait until Postgres is healthy
	uv sync
	$(COMPOSE) up -d --wait

down: ## Stop local infra (keeps data volume)
	$(COMPOSE) down

migrate: .env ## Apply database migrations (the tool gateway owns the schema)
	npm --prefix $(GATEWAY) ci --no-audit --no-fund --silent
	set -a && . ./.env && set +a && npm --prefix $(GATEWAY) run -s migrate

seed: migrate ## Apply migrations and load synthetic data (idempotent)
	uv run --env-file .env python scripts/seed/seed.py

test: .env ## All tests, including DB tests (needs make up && make seed)
	uv run --env-file .env pytest

test-unit: ## Tests that need no infrastructure
	uv run pytest -m "not db"

lint: ## ruff + mypy + codegen drift + deployment validation
	uv run ruff check .
	uv run ruff format --check .
	uv run mypy
	$(MAKE) codegen
	git diff --exit-code -- $(MODELS)
	$(MAKE) validate

fmt:
	uv run ruff check --fix .
	uv run ruff format .

codegen: ## Regenerate Pydantic models from the JSON Schema
	uv run datamodel-codegen --input $(SCHEMA) --input-file-type jsonschema --output $(MODELS) \
		--output-model-type pydantic_v2.BaseModel --target-python-version 3.12 \
		--use-annotated --field-constraints --use-standard-collections --use-union-operator \
		--extra-fields forbid --disable-timestamp --use-schema-description --use-field-description \
		--enum-field-as-literal all --use-default --collapse-root-models --use-type-alias \
		--formatters ruff-format

validate: ## Validate every deployments/*/deployment.yaml
	uv run python -m voice_runtime.config deployments/*/deployment.yaml

talk: .env ## Talk to the agent from your browser: http://localhost:8000/client
	uv run --env-file .env python -m voice_runtime.server --browser

serve: .env ## Take phone calls through Twilio (see README)
	uv run --env-file .env python -m voice_runtime.server
