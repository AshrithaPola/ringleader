# Architecture

## Principle: one platform, many deployments

Every customer-specific choice (prompt, greeting, voice, providers, hours, enabled tools,
verification, escalation, redaction, latency targets) lives in
`deployments/<customer>/deployment.yaml`. The runtime code has no `if customer == ...` branches.
Adding the IT helpdesk customer should be a new YAML file plus any *generic* tools it needs in
the gateway, with no changes to the voice runtime.

```mermaid
flowchart LR
    caller((Caller)) -->|PSTN| twilio[Twilio]
    twilio <-->|Media Streams WS| rt

    subgraph live[Live call path · budget ~300-800 ms per turn]
        rt[voice-runtime<br/>FastAPI + Pipecat]
        rt <--> stt[STT]
        rt <--> llm[LLM]
        rt <--> tts[TTS]
        rt <-->|typed tool calls<br/>bearer token + call id| gw[tool-gateway<br/>NestJS]
        gw <--> pg[(Postgres)]
    end

    cfg[/deployment.yaml/] -->|validated at startup| rt
    cfg --> gw
    rt -->|/metrics| prom[Prometheus] --> graf[Grafana]
    rt -->|transcripts| pg

    subgraph post[Post-call path · minutes, never blocks a call]
        pg -->|redacted batch export| sf[(Snowflake<br/>Cortex)]
    end
    dash[dashboard] --> pg
```

## Components

| Component | Phase | Role |
|---|---|---|
| `packages/deployment-schema` | 0 | JSON Schema for `deployment.yaml`; source for Python and TS types |
| `apps/voice-runtime` | 0–1 | Web server for Twilio webhooks and media streams; runs the Pipecat pipeline per call, transfers to a person, emits metrics, writes redacted transcripts |
| `infra/` | 0 | Postgres, Prometheus, Grafana via Docker Compose |
| `apps/tool-gateway` | 2 | Typed, authenticated, audited tools over Postgres; owns the schema (migrations) |
| `packages/tool-schema` | 2 | JSON Schema for every tool's request/response; source for TS types and Python models |
| `deployments/it-helpdesk-demo` | 2 | Second customer: ticketing tools, conversation graph in YAML (D26) |
| `deployments/clinic-demo` `flow:` | 2 | The clinic's graph, moved from code into YAML (D31); no built-in graph remains |
| evals | 3 | Simulated callers; latency, task success, escalation precision/recall |
| Snowflake | 4 | Post-call analytics only |
| `apps/dashboard` | 5 | Operator UI: calls, redacted transcripts, outcomes, config; reads the gateway's read-only admin API (D30) |

## Why Snowflake is never on the live path

A voice turn has roughly 300–800 ms from the end of caller speech to first agent audio before it
feels laggy. STT finalization, LLM first token and TTS first byte already consume most of that.
Warehouse queries are seconds, not milliseconds. So the live path only touches Postgres
(single-digit ms indexed lookups), and Snowflake receives redacted data after the call ends.

## Data model (Phase 0)

`providers` → `appointment_slots` ← `appointments` → `patients`. All tables carry `customer_id`.

- **Exclusion constraint** on `appointment_slots (provider_id, tstzrange)`: a provider can't
  have overlapping slots, enforced by the database rather than application code.
- **Partial unique index** on `appointments (slot_id) where status = 'booked'`: two concurrent
  booking calls for the same slot can't both succeed. The loser gets a unique violation, which
  the Phase 2 tool turns into "that time was just taken, here are alternatives".
- **`patients_verify_idx`** on `(customer_id, lower(last_name), date_of_birth)` backs caller
  verification (name + DOB).

## PHI data flow

All seed data is synthetic. This section describes where PHI *would* flow in a real deployment
and how each hop is protected. (Designed with HIPAA in mind; not a compliance claim.)

| Where | PHI present | Protection |
|---|---|---|
| Phone audio (Twilio) | Voice, spoken name/DOB | Twilio BAA required; TLS media streams; recording disabled by default; webhooks signature-checked, streams token-checked (D19) |
| STT / LLM / TTS providers | Transcribed speech, prompts | Only use providers under a BAA with zero data retention; TLS; nothing stored provider-side |
| voice-runtime memory | Conversation context | Per-call only, never cached across calls; logs carry `call_id`/`turn_id`, **not transcript text** |
| `patients`, `appointments.reason` | Identity, visit reason | Postgres encryption at rest + TLS in prod; access only through the tool gateway's scoped service token |
| Tool gateway audit log | Who did what to which record | Record IDs, not values: names, DOBs and free text become placeholders before insert; append-only trigger (D23) |
| Gateway call sessions | Which patient a call verified as | A patient id per call id; no names or dates |
| Transcripts table (Phase 1) | Redacted conversation | Rule-based redaction before insert (D18); names said without a cue can slip through, so treat the table as PHI |
| `redacted_transcripts` (Phase 4) | Much less | Transcripts after both passes (rules at insert, Presidio post-call, D28); the only source the Snowflake export will read |
| Snowflake (Phase 4) | **None** | Only redacted transcripts (per `pii_redaction`) and outcome labels |
| Metrics / Grafana | **None** | Labels are `customer_id`, provider, outcome; never caller data |

Verification gates every tool that reads or changes a patient record. The gateway enforces it
in code: the patient comes from the call's verified session, never from the request, and
`verification.required_for_tools` can only add tools to the gated set. An unverified caller can
still hear available slots and FAQ answers, which contain no PHI.

## Conversation graph (Phase 2, D24, D31)

Every graph comes from its deployment's `flow:`; this is the clinic's.

```mermaid
flowchart LR
    greet -->|start_verification| verify
    verify -->|verified, by the gateway| request
    verify -->|locked| esc
    request -->|book| offer[offer_slots]
    request -->|reschedule: a listed appointment| offer2[offer_new_time]
    request -->|cancel: a listed appointment| cc[confirm_cancel]
    offer -->|choose_slot: an offered slot| cb[confirm_booking]
    offer2 -->|choose_slot: an offered slot| cr[confirm_reschedule]
    cb & cr & cc -->|done| wrap[wrap_up] -->|end_call| endn[end]
    cb -->|slot taken / closed| offer
    cr -->|slot taken / closed| offer2
    any((any node)) -->|escalate_to_human,<br/>or a keyword in code| esc{open?}
    esc -->|yes| transfer[warm transfer]
    esc -->|no| after[after_hours]
```

Nodes after `verify` can't be built until the gateway has verified the caller, and each node
exposes only its own tools (plus `escalate_to_human`). "A listed appointment" and "an offered
slot" are config (`offers` + `pick`), enforced in code; the confirm nodes' tools take those ids
from code (`fill`), never from the LLM.

## Tool call path (Phase 2)

```mermaid
sequenceDiagram
    participant LLM as Claude (in voice-runtime)
    participant RT as voice-runtime tools.py
    participant GW as tool-gateway
    participant PG as Postgres
    LLM->>RT: tool_use book_appointment {slot_id}
    RT->>GW: POST /tools/book_appointment<br/>Bearer token, X-Call-Id, idempotency_key = call:tool_call_id
    GW->>GW: token, tool enabled, body valid (shared schema)
    GW->>PG: begin; verified patient for this call?
    GW->>PG: claim idempotency key (or replay the stored answer)
    GW->>PG: slot in future, in hours, not a holiday; insert booking<br/>(partial unique index decides races)
    GW->>PG: audit row (redacted) + stored answer; commit
    GW-->>RT: 200 appointment, or 403/404/409/422 ToolError
    RT-->>LLM: tool_result (refusals in words it can relay)
```
