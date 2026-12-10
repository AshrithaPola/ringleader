.PHONY: help up down migrate seed knowledge-index knowledge-eval evals-plan evals-live live-tonight load postcall postcall-test-large crew-sync crew-test crew-plan worker crew-worker postcall-start warehouse-api codec-server evals dashboard dashboard-test test test-unit lint fmt codegen validate talk serve gateway gateway-lint gateway-test helm-values helm-lint kind-smoke security coverage

SCHEMA := packages/deployment-schema/deployment.schema.json
MODELS := apps/voice-runtime/src/voice_runtime/config/models.py
TOOL_SCHEMA := packages/tool-schema/tools.schema.json
TOOL_MODELS := apps/voice-runtime/src/voice_runtime/gateway_models.py
GATEWAY := apps/tool-gateway
GENERATED := $(MODELS) $(TOOL_MODELS) $(GATEWAY)/src/generated
# Fills unset variables from .env and never overrides real ones (same rule as the runtime, D16).
WITH_ENV := uv run --no-sync --env-file .env --
COMPOSE := docker compose --env-file .env -f infra/docker-compose.yml

help:
	@grep -E '^[a-z-]+:.*## ' $(MAKEFILE_LIST) | awk -F':.*## ' '{printf "  %-12s %s\n", $$1, $$2}'

.env:
	cp .env.example .env

up: .env ## Start Postgres, the tool gateway, Temporal, Prometheus and Grafana; wait until healthy
	uv sync
	$(COMPOSE) up -d --build --wait

down: ## Stop local infra (keeps data volume)
	$(COMPOSE) down

migrate: .env ## Apply database migrations (the tool gateway owns the schema)
	npm --prefix $(GATEWAY) ci --no-audit --no-fund --silent
	$(WITH_ENV) npm --prefix $(GATEWAY) run -s migrate

seed: migrate ## Apply migrations, load synthetic data and index knowledge docs (idempotent)
	uv run --env-file .env python scripts/seed/seed.py
	$(MAKE) knowledge-index

knowledge-index: .env ## Embed every deployment's knowledge docs into pgvector (local model, D40)
	uv run --env-file .env python -m voice_runtime.knowledge index deployments/*/deployment.yaml

knowledge-eval: ## Retrieval accuracy on each deployment's labeled set (local model, no database)
	uv run python -m voice_runtime.knowledge eval deployments/*/deployment.yaml

test: .env ## All Python tests, including DB tests (needs make up && make seed)
	uv run --env-file .env pytest

test-unit: ## Python tests that need no infrastructure
	uv run pytest -m "not db and not gateway"

lint: ## ruff + mypy + gateway typecheck + codegen drift + deployment validation
	uv run ruff check .
	uv run ruff format --check .
	uv run mypy
	$(MAKE) gateway-lint
	$(MAKE) codegen
	git diff --exit-code -- $(GENERATED)
	test -z "`git ls-files --others --exclude-standard -- $(GENERATED)`"
	$(MAKE) validate

fmt:
	uv run ruff check --fix .
	uv run ruff format .

DATAMODEL_CODEGEN := uv run datamodel-codegen --input-file-type jsonschema \
	--output-model-type pydantic_v2.BaseModel --target-python-version 3.12 \
	--use-annotated --field-constraints --use-standard-collections --use-union-operator \
	--extra-fields forbid --disable-timestamp --use-schema-description --use-field-description \
	--enum-field-as-literal all --use-default --collapse-root-models --use-type-alias \
	--formatters ruff-format

codegen: ## Regenerate Python models and TypeScript types from the JSON Schemas
	$(DATAMODEL_CODEGEN) --input $(SCHEMA) --output $(MODELS)
	$(DATAMODEL_CODEGEN) --input $(TOOL_SCHEMA) --output $(TOOL_MODELS)
	npm --prefix $(GATEWAY) run -s codegen

validate: ## Validate every deployments/*/deployment.yaml
	uv run python -m voice_runtime.config deployments/*/deployment.yaml

talk: .env ## Talk to the agent from your browser: http://localhost:8000/client
	uv run --env-file .env python -m voice_runtime.server --browser

serve: .env ## Take phone calls through Twilio (see README)
	uv run --env-file .env python -m voice_runtime.server

# The post-call crew has its own environment and lockfile (D34): CrewAI pins pydantic and
# openai below the voice runtime. Its tests clear the LLM keys so none can spend money.
CREW := cd apps/postcall-crew && uv run --locked

crew-sync: ## Install the post-call crew's own environment
	cd apps/postcall-crew && uv sync --locked

crew-test: ## Crew lint, types and tests (fake LLM, mocked Groq and Anthropic APIs; calls nothing)
	$(CREW) mypy
	$(CREW) env -u ANTHROPIC_API_KEY -u GROQ_API_KEY -u OPENAI_API_KEY -u GROQ_PLAN pytest -q

crew-plan: ## Crew dry run: estimated tokens and cost per call; calls nothing (CALLS=per day)
	$(CREW) python -m postcall_crew plan $(if $(CALLS),--calls-per-day $(CALLS))

# The post-call workflow (D37). Both workers must run for a workflow to finish; Temporal (in
# `make up`, UI on http://localhost:8233) holds workflows until they do.
worker: .env ## Post-call worker: workflow + load, redact, write results, warehouse steps
	uv run --package postcall --extra large-model --env-file .env python -m postcall.worker

crew-worker: .env ## Crew worker (real model, costs money); POSTCALL_CREW_LLM=fake for keyless
	cd apps/postcall-crew && uv run --locked --env-file ../../.env python -m postcall_crew.worker

codec-server: .env ## Decrypt Temporal payloads for the Temporal UI (D49): http://127.0.0.1:8888
	$(WITH_ENV) python -m postcall.codec_server

postcall-start: .env ## Start post-call workflows by hand: CALL=<id> or PENDING=<n>
	$(WITH_ENV) python -m postcall.start $(if $(CALL),--call $(CALL),--pending $(or $(PENDING),50))

evals: ## Phase 3 evals with the scripted fake LLM (the CI gate)
	uv run python -m evals.run

load: .env ## Load test: N concurrent fake phone calls against a real server process (CALLS=1,10,25; needs make up && make seed)
	uv run --env-file .env python -m evals.load --calls $(or $(CALLS),1,10,25) --drain

evals-plan: ## Live eval plan, cost and Groq free-plan check; calls nothing (RUNS=, SAMPLE=, CONDITIONS=all)
	uv run python -m evals.run --mode live --dry-run --runs $(or $(RUNS),1) $(if $(SAMPLE),--sample $(SAMPLE)) --conditions $(or $(CONDITIONS),clean)

evals-live: .env ## Live evals: real LLM (Groq), Flux and Aura, synthesized caller (needs keys; RUNS=1, SAMPLE=N for fewer)
	uv run --env-file .env python -m evals.run --mode live --runs $(or $(RUNS),1) $(if $(SAMPLE),--sample $(SAMPLE)) --conditions $(or $(CONDITIONS),clean) --json evals-live.json

# The next live re-run: the three booking scenarios that failed on 2026-12-09 at 20:53, after
# the read-back fixes (D77), under a token cap inside Groq's free 200k a day (a rolling 24 h
# window, counted by Groq, which runs above the evals' own usage figures: ~70k estimated here
# is about 105k by Groq's count). Stops `make talk` first: it shares the key.
LIVE_TONIGHT := clinic/slot_taken,clinic/interruption,clinic/no_availability
live-tonight: .env ## Live re-run of slot_taken, interruption and no_availability (MAX_TOKENS=100000 cap); stops make talk; prints reasoning_leak / repeated_question events
	@# "[v]" so the pattern doesn't match this recipe's own shell.
	@if pgrep -f "[v]oice_runtime.server --browser" >/dev/null; then \
		pkill -f "[v]oice_runtime.server --browser" && echo "Stopped make talk (it shares the Groq key)."; \
	fi
	uv run python -m evals.run --mode live --dry-run --scenario $(LIVE_TONIGHT)
	@rm -f live-tonight.json; status=0; \
	uv run --env-file .env python -m evals.run --mode live --scenario $(LIVE_TONIGHT) \
		--max-tokens $(or $(MAX_TOKENS),100000) --json live-tonight.json || status=$$?; \
	uv run python -m evals.events live-tonight.json --kinds reasoning_leak,repeated_question \
		--logs "read-back reply,confirmed from,choice made,provider stalled,caller audio stopped"; \
	exit $$status

postcall: .env ## Post-call redaction pass (Presidio, production's large spaCy model) -> redacted_transcripts
	uv run --package postcall --extra large-model --env-file .env python -m postcall.run

postcall-test-large: .env ## The post-call tests on production's spaCy model (downloads ~380 MB once)
	POSTCALL_TEST_MODEL=en_core_web_lg uv run --package postcall --extra large-model --env-file .env pytest apps/postcall -q

warehouse-api: .env ## The dashboard's read-only view of the local warehouse (D38): :8200
	$(WITH_ENV) python -m postcall.api

dashboard: .env ## Operator dashboard dev server: http://127.0.0.1:5173 (needs make up; QA pages need make warehouse-api)
	npm --prefix apps/dashboard ci --no-audit --no-fund --silent
	$(WITH_ENV) npm --prefix apps/dashboard run dev

dashboard-test: ## Dashboard typecheck + component tests
	npm --prefix apps/dashboard run -s typecheck
	npm --prefix apps/dashboard test

gateway: .env ## Run the tool gateway on the host (port 8100) instead of in Docker
	npm --prefix $(GATEWAY) run -s build
	$(WITH_ENV) npm --prefix $(GATEWAY) start

gateway-lint: ## Typecheck the tool gateway
	npm --prefix $(GATEWAY) run -s typecheck

gateway-test: .env ## Tool gateway unit + integration tests (needs make up && make migrate)
	$(WITH_ENV) npm --prefix $(GATEWAY) test

helm-values: ## Helm values per customer from deployment.yaml (D51); CHECK=1 fails if out of date
	uv run python -m voice_runtime.helm_values $(if $(CHECK),--check,--write)

helm-lint: ## Lint and render the Helm chart for both demo customers
	helm lint deploy/helm/ringleader -f deploy/helm/values/clinic-demo.yaml -f deploy/helm/values/it-helpdesk-demo.yaml -f deploy/helm/lint-values.yaml
	helm template ringleader deploy/helm/ringleader -f deploy/helm/values/clinic-demo.yaml -f deploy/helm/values/it-helpdesk-demo.yaml -f deploy/helm/lint-values.yaml >/dev/null
	helm template ringleader deploy/helm/ringleader -f deploy/helm/values/clinic-demo.yaml -f deploy/kind/smoke-values.yaml >/dev/null

kind-smoke: ## Build every image, install the chart in a kind cluster, one keyless call (KEEP=1 keeps it)
	scripts/kind-smoke.sh

security: ## Dependency audits, secret scan and static analysis; fails on any finding (docs/SECURITY.md)
	scripts/security-scan.sh

coverage: .env ## Coverage reports: Python (data/coverage/python) and the gateway (data/coverage/gateway)
	uv run --env-file .env --with pytest-cov pytest -q --cov=voice_runtime --cov=postcall --cov=postcall_models \
	  --cov-report=term:skip-covered --cov-report=html:data/coverage/python
	npm --prefix $(GATEWAY) i --no-save --no-audit --no-fund --silent @vitest/coverage-v8@5.1.2
	cd $(GATEWAY) && uv run --no-sync --env-file ../../.env -- npx vitest run --coverage \
	  --coverage.include='src/**' --coverage.reporter=text-summary --coverage.reporter=html \
	  --coverage.reportsDirectory=../../data/coverage/gateway
