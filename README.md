# Ring Leader

**A phone-callable voice agent platform for customer service, deployed per customer with one config file.**

Ring Leader answers real phone calls, holds a natural conversation (streaming STT → LLM → TTS with
barge-in), takes actions through typed, audited tools, and hands off to a human when it should.
Each customer is a `deployment.yaml`: persona, voice, providers, hours, tools, caller
verification, escalation, PII redaction and latency budgets. The first customer is a clinic
appointment line. The second, an IT helpdesk, ships with **no runtime code changes**.

```mermaid
flowchart LR
    caller((Caller)) -->|phone| twilio[Twilio] <-->|audio WS| rt[voice-runtime<br/>FastAPI + Pipecat]
    rt <--> ai[STT · LLM · TTS]
    rt <-->|typed tools| gw[tool-gateway] <--> pg[(Postgres)]
    cfg[/deployment.yaml/] --> rt & gw
    rt --> prom[Prometheus/Grafana]
    pg -.->|post-call, redacted| sf[(Snowflake Cortex)]
```

The live path never touches the warehouse: a voice turn has ~300–800 ms, a warehouse query
takes seconds. See [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) and the reasoning behind each
choice in [docs/DECISIONS.md](docs/DECISIONS.md).

## Roadmap

| Phase | Scope | Status |
|---|---|---|
| 0 | Monorepo, `deployment.yaml` schema, Postgres schema + synthetic seed, CI | ✅ |
| 1 | Twilio → Pipecat pipeline, barge-in, per-turn latency metrics, transcripts | ⏳ |
| 2 | TypeScript tool gateway: lookup/book/reschedule/cancel/escalate, auth, audit log | |
| 3 | Evals: simulated callers, p50/p95 time-to-first-audio, task success, escalation P/R | |
| 4 | Snowflake post-call analytics: redacted transcripts, Cortex intent/sentiment | |
| 5 | React dashboard: live calls, transcripts, outcomes, per-customer config | |

## Quickstart

Requires [uv](https://docs.astral.sh/uv/), Docker, and `make` (Windows: `winget install ezwinports.make`).

```bash
make up        # copies .env.example → .env, installs deps, starts Postgres/Prometheus/Grafana
make seed      # applies schema, loads synthetic clinic data
make test      # unit + DB tests
make lint      # ruff, mypy, schema→model drift check, validates every deployment
```

Talk to the clinic agent from your browser (needs `DEEPGRAM_API_KEY` and `ANTHROPIC_API_KEY`
in `.env`; use headphones so the agent doesn't hear itself):

```bash
make talk      # then open http://localhost:7860/client and click Connect
```

While it runs, per-turn latency is logged as JSON (`"msg": "turn timing"` with `ttfa_ms`) and
exported at http://localhost:8000/metrics. With `make up` running, Grafana has a
**Ring Leader: voice runtime** dashboard (TTFA p50/p95 against the budget, stage breakdown,
active calls, errors). TTFA here starts at the caller's final transcript; see DECISIONS D14.

### Latency

Measured with `scripts/test_call.py` (scripted WebRTC calls with synthesized caller speech),
10 calls / 50 turns, browser transport, home connection. Phone (Twilio) numbers come with step 7.

| | p50 | p95 | Budget (p50 / p95) |
|---|---|---|---|
| **Caller-side wait** (end of caller speech → Ava's first audio) | 1,494 ms | 2,350 ms | — |
| Time to first audio (final transcript → first audio, server) | 904 ms | 1,521 ms | 800 / 1,500 ms |
| ↳ LLM first token (`claude-haiku-5-5`) | 526 ms | 1,069 ms | 450 ms |
| ↳ TTS first audio (Deepgram Aura) | 372 ms | 594 ms | 200 ms |
| Flux end-of-turn lag (network + Deepgram) | 131 ms | 766 ms | — |

Clause-first TTS and Flux early end-of-turn are on; LLM effort made no difference once
thinking was off. Over budget on every stage: running next to the providers is the main
remaining lever. Experiments and reasoning: DECISIONS D17.

```bash
make talk                                                  # in one terminal
uv run --env-file .env python scripts/test_call.py --calls 5   # in another
```

Validate a deployment config:

```bash
$ uv run python -m voice_runtime.config deployments/clinic-demo/deployment.yaml
deployments/clinic-demo/deployment.yaml: ok (clinic-demo)
```

An invalid one reports every problem with its path:

```
deployment.yaml: invalid deployment config
  - escalation.handoff_number: String should match pattern '^\+[1-9][0-9]{6,14}$'
  - verification.required_for_tools: not in tools.enabled: delete_everything
```

Local services: Postgres on `localhost:5433` (not 5432, to avoid clashing with a local or WSL
Postgres), Grafana http://localhost:3000 (admin / see `.env`), Prometheus http://localhost:9090.

## Layout

```
apps/voice-runtime/           Python: config loader (Phase 0), call pipeline (Phase 1)
apps/tool-gateway/            TypeScript tools (Phase 2, placeholder)
apps/dashboard/               React UI (Phase 5, placeholder)
packages/deployment-schema/   JSON Schema: single source of truth for deployment.yaml
deployments/clinic-demo/      First customer
infra/                        docker-compose, DB schema, Prometheus, Grafana
scripts/seed/                 Synthetic data generator
docs/                         ARCHITECTURE.md, DECISIONS.md
```

## Data

All people in this repo are fictional (555-01xx phone numbers, `example.com` emails, `DEMO-`
MRNs). No real PHI is ever used. The PHI data flow for a real deployment is in
[ARCHITECTURE.md](docs/ARCHITECTURE.md#phi-data-flow).
