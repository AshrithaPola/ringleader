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
        rt -->|caller turn| short[choice shortcut<br/>day search, named time,<br/>short yes: decided in code]
        short -->|anything else| llm[LLM: Groq gpt-oss-120b<br/>or the fallback gpt-oss-20b<br/>per circuit breaker]
        llm -->|reply, clause by clause| guard[output guardrail<br/>claims need tool results<br/>or approved knowledge;<br/>offered times only;<br/>reasoning taken out]
        guard -->|checked text| tts[TTS]
        tts --> rt
        rt <-->|typed tool calls<br/>bearer token + call id| gw[tool-gateway<br/>NestJS<br/>verification + rollout gate]
        gw <--> pg[(Postgres<br/>+ pgvector)]
        emb[local embedding model<br/>bge-small, in-process] -.->|query vector| rt
    end
    docs[/knowledge docs<br/>per deployment, versioned/] -->|make knowledge-index:<br/>chunk by section, embed| pg

    cfg[/deployment.yaml/] -->|validated at startup| rt
    cfg --> gw
    rt -->|/metrics| prom[Prometheus] --> graf[Grafana]
    rt -->|transcripts| pg

    subgraph post[Post-call plane · minutes, never blocks a call]
        rt -.->|call ended| temporal[Temporal<br/>one workflow per call]
        temporal --> workers[post-call worker<br/>+ crew worker]
        workers <--> pg
        workers --> wh[(Warehouse<br/>DuckDB or Snowflake)]
    end
    dash[dashboard] -->|views, approval queue| gw
    dash --> whapi[warehouse API] --> wh
```

## LLM providers (D53)

Every LLM is built from config by one function (`pipeline.build_llm`) and reached through
Pipecat's LLM interface, so the pipeline, Flows, the guardrail and the failure handling never
know which provider answered.

| Where | Default | Supported by config | Key |
|---|---|---|---|
| Live calls (`providers.llm`) | Groq `openai/gpt-oss-120b`, `effort: low`, `include_reasoning: false` (D68) | `anthropic` (Claude Haiku 5.5), `openai` | `GROQ_API_KEY` |
| Fallback (`providers.llm_fallback`) | Groq `openai/gpt-oss-20b` (Groq's limits are per model) | any of the above; must differ in provider or model | the same key |
| Post-call crew (`post_call.llm`) | Groq `openai/gpt-oss-120b`, via CrewAI's OpenAI client | `anthropic` | the same key |

Each provider gets the call's per-attempt budget and no SDK retries (D16): failures are retried
or failed over by `ProviderFailureHandler`, which now treats a 429 like a 5xx. A setup needs
`GROQ_API_KEY` and `DEEPGRAM_API_KEY`; the runtime requires only the keys its deployment names.

**What holds whatever the model** (enforced in code and tested on Groq's output as on Claude's):
the output guardrail (text checks on the reply as it streams); which tools exist at each step
(Flows offers only the current node's tools, and `_require_verified` refuses a gated node); the
gateway's verified session per call (one person per call, required before any write); the
compliance opening (spoken from config); redaction (rules and Presidio); the crew's outputs
(validated models, a QA answer for every checklist item and nothing else, rule-redacted again).

**What may be weaker with an open model** is behaviour asked for only in the prompt. The live
runs found several such gaps with gpt-oss (D54, D60–D68), and each one that mattered for a
booking moved from the prompt into code:

| Seen live with gpt-oss | Now enforced in code |
|---|---|
| Read a slot back without choosing it | A reply naming one offered time makes the choice (`by_time`, D60); the read-back is said by the runtime from the chosen slot (`readback`, D55) |
| Asked "morning or afternoon?" before any search | The day the caller names is searched by the runtime (`day_search`, D63, D66) |
| Offered a time no search returned | In booking nodes, only offered dates and times may be said (guardrail `time`, D63) |
| Said "booked" with no tool call | A short, clear yes to the read-back runs the tool in code (D67); the guardrail stops the claim otherwise (`action`, D39) |
| Booked without a yes | The confirm tool is refused until a clear yes (D55) |
| Called a tool not offered at this step (Groq 400) | A correction to the model, not an outage (D61) |
| Spoke its reasoning, asked one question three ways | Reasoning isn't requested from Groq; what still leaks is taken out, and repeats too (D68) |

What's still the prompt's: not reading out ids, the wording of a paraphrase, and the crew's
judgement (checked against the tool log, D56). The guardrail turns an unbacked claim into the
safe line, so the cost is a worse call, not a false commitment. The live evals measure all of
it; the full list is in D53.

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
| `voice_runtime/guardrail.py` | gap | Output guardrail between LLM and TTS: commitments need this call's tool results or approved knowledge, or they become a safe line (D39); offered times only in booking nodes (D63); the model's reasoning and repeated questions taken out (D68); every event recorded as categories (D59) |
| `voice_runtime/flows.py` + `readback.py`, `spoken_dates.py`, `pipeline.ChoiceShortcut` | booking | Booking decided in code: the named day searched, a named time chosen, the read-back said by the runtime, a short yes booked (D55, D60, D63, D66, D67, D69) |
| `voice_runtime/knowledge.py` | gap | Knowledge docs per deployment: front matter, structure-aware chunks, local embeddings (fastembed, bge-small-en-v1.5), versioned indexing into pgvector, labeled accuracy (D40) |
| `search_knowledge` (gateway) | gap | Vector search over the token's customer's active docs only; the retrieved chunks back the guardrail (D40) |
| `lookup_caller` (gateway) + `BaseFlow.start_prefetch` | gap | Caller-number lookup at call start, beside the greeting; context released to the LLM only when verification names the same record (D41) |
| `voice_runtime/compliance.py` | gap | The opening: greeting plus the AI disclosure and recording consent, uninterruptible; `calls.compliance` records the text and whether it was delivered (D45) |
| `voice_runtime/drain.py` | gap | Graceful shutdown: the first SIGTERM stops new calls (health 503), lets active calls finish up to `DRAIN_TIMEOUT_S`, ends the rest with an apology, then exits (D44) |
| `evals/load.py` | gap | Load test: N concurrent Twilio-protocol callers against a real server process with fake providers; TTFA, gateway latency, loop lag, CPU per level (D44) |
| Staged rollout (gateway `ToolsService`, `/admin/approvals`) | gap | `rollout_mode` per deployment: shadow routes every write to a person after a dry run, assisted holds it for an operator's approval in the dashboard, full writes at once (D46) |
| `voice_runtime/llm_failover.py` | gap | Fallback LLM behind the same interface (Pipecat `LLMSwitcher`), switched on a timeout, 5xx or 429, circuit breaker per provider and model, per-provider metrics (D42, D53) |
| evals | 3, gap | Simulated callers; task success, escalation, read-back, entity accuracy, red-team set (scripted agent falls for each attack; the platform must hold), audio conditions for live runs (D29, D33, D43) |
| `apps/postcall` | 4 | Post-call worker: the Temporal workflow and its load, Presidio, write-results and warehouse steps (D28, D37); the warehouse sinks (D36); the dashboard's warehouse API (D38) |
| `apps/postcall-crew` | 4 | CrewAI crew (summary, QA audit, follow-up draft) and its Temporal worker, in its own environment (D34) |
| `packages/postcall-models` | 4 | The crew's contract as Pydantic models, shared by both environments |
| Temporal | 4 | Runs one post-call workflow per call: retries, resumption, history (D37) |
| Warehouse (DuckDB / Snowflake) | 4 | Post-call analytics only: redacted calls and crew results; Cortex functions and Cortex Analyst on Snowflake (D36) |
| `apps/dashboard` | 5 | Operator UI: calls, redacted transcripts, outcomes, config (gateway admin API, D30); per-call QA and a QA overview (warehouse API, D38), with contradiction flags (D64) and guardrail events by kind (D70); the staged-rollout approval queue (D46) |
| Tempo + Loki | gap | One trace per call across every service; every service's log lines carry the trace id and link both ways (D27, D65) |

## Why Snowflake is never on the live path

A voice turn has roughly 300–800 ms from the end of caller speech to first agent audio before it
feels laggy. STT finalization, LLM first token and TTS first byte already consume most of that.
Warehouse queries are seconds, not milliseconds. So the live path only touches Postgres
(single-digit ms indexed lookups), and Snowflake receives redacted data after the call ends.

## Post-call plane (Phase 4)

Everything after the caller hangs up, none of it on the latency path (D34–D38).

```mermaid
flowchart TB
    rt[voice-runtime] -->|1 save transcript<br/>rule-redacted| pg[(Postgres)]
    rt -->|2 call-ended event<br/>inside the call's span| t[Temporal<br/>PostCallWorkflow<br/>id postcall-&lt;call id&gt;]

    subgraph w[post-call worker · main environment]
        a1[load_transcript]
        a2[redact<br/>Presidio pass]
        a4[write_results<br/>rule redactor again]
        a5[load_warehouse]
    end
    subgraph c[crew worker · own environment, task queue postcall-crew]
        a3[run_crew<br/>summarizer · QA auditor · follow-up writer]
    end

    t --> a1 --> a2 --> a3 --> a4 --> a5
    pg --> a1
    a2 -->|redacted_transcripts| pg
    a3 <-->|redacted text only| llm[Groq gpt-oss-120b<br/>from post_call.llm]
    a4 -->|call_analyses| pg
    a5 -->|replace the call's rows| wh[(WarehouseSink<br/>local DuckDB / Snowflake)]
    cfg[/deployment.yaml post_call:<br/>model · QA checklist · follow-up · sink/] -.-> a2 & a5
    wh --> api[warehouse API] --> dash[dashboard<br/>per-call QA · QA overview]
    wh --> cortex[Snowflake Cortex<br/>AI_CLASSIFY · AI_SENTIMENT · AI_AGG<br/>Cortex Analyst semantic view]
    t -.->|metrics| prom[Prometheus → Grafana]
    t -.->|spans in the call's trace| tempo[Tempo]
```

- **One workflow per call**, started by name when the transcript is saved. A repeated event
  joins the same workflow (D37).
- **Each step retries with backoff and is idempotent.** Temporal's history lets a new worker
  resume at the step that failed; each step's own idempotency (upserts, replace-by-call) means
  even a re-run of the whole workflow adds no rows. A crew result stored for the current
  `CREW_VERSION` skips the crew, so a call is never paid for twice by the same crew; after a
  version bump, a re-run redoes it and replaces the row (D47).
- **Two environments.** CrewAI pins pydantic and openai below the platform's, so the crew has
  its own uv project and its own worker. The contract between them is `postcall_models` (D34).
- **The tool log is the truth** about what a call changed (D56). Each tool event carries the
  tool contract's `changes_records` and `backs_claims`; every crew task gets the log plus a
  `<what_happened>` block built from it in code, and the result's summary and draft are
  checked against it (`grounding.contradictions`). The flags are a warehouse column, shown
  on the call page and counted per customer on the QA overview (D64). Checklist items with
  `applies_when` are n/a from the log when no such tool ran (D57).
- **What the guardrail did** is loaded too: `RAW.GUARDRAIL_EVENTS`, one row per event from
  each agent turn's metadata (kind and reason, never words), counted per call and per
  customer on the dashboard (D70).
- **Redacted text only,** enforced at three points: the crew's input can only be built from
  `redacted_transcripts` and is typed `rules+presidio`; the result is rule-redacted again
  before storing; the warehouse loads only redacted turns and tool outcomes.
- **Config, not code.** The model, the QA checklist, the follow-up channel and instructions,
  and the warehouse sink come from each deployment's `post_call`. A guard test fails if
  post-call code names a customer, persona or checklist item.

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
| STT / LLM / TTS providers | Transcribed speech, prompts | Only use providers under a BAA with zero data retention; TLS; nothing stored provider-side. The fallback LLM (D42) gets the same prompts when it answers, so it needs the same BAA and retention terms. Groq (the default LLM, D53) included: confirm its terms before any real PHI; the demo data is synthetic |
| voice-runtime memory | Conversation context | Per-call only, never cached across calls; logs carry `call_id`/`turn_id`, **not transcript text** |
| `patients`, `appointments.reason` | Identity, visit reason | Postgres encryption at rest + TLS in prod; access only through the tool gateway's scoped service token |
| Tool gateway audit log | Who did what to which record | Record IDs, not values: names, DOBs and free text become placeholders before insert; append-only trigger (D23) |
| `calls.compliance` (D45) | **None** | The deployment's disclosure lines as said, and when the opening played; no caller data |
| `pending_writes` (D46) | Request as the agent made it (may hold a visit reason) | Kept so an approved write can be made; the admin API returns only a summary (PHI fields as placeholders, the slot's time and provider), never the request or who the caller is |
| Gateway call sessions | Which patient a call verified as | A patient id per call id; no names or dates |
| Transcripts table (Phase 1) | Redacted conversation | Rule-based redaction before insert (D18); names said without a cue can slip through, so treat the table as PHI |
| `redacted_transcripts` (Phase 4) | Much less | Transcripts after both passes (rules at insert, Presidio post-call, D28); the only transcript source for the crew and the warehouse. The business's own ids that match its `safe_id_patterns` (ticket numbers, confirmation codes) are kept by both passes (D48) |
| Temporal workflow history (Phase 4) | **Minimal** | Step inputs and outputs (the crew's redacted input, its result) and failure messages are AES-256-GCM encrypted by every client before they reach Temporal; the server never has the key (D49). Readable only through the codec server, which needs the key and a token. Workflow ids hold the call id, and step names and timings stay readable |
| Crew model provider (Phase 4) | Much less | Only text redacted by both passes, plus the checklist; same BAA and zero-retention rule as the live providers. CrewAI's own telemetry is off (D34) |
| `call_analyses` (Phase 4) | Much less | The crew's result, run through the rule redactor once more before storing; the follow-up draft is never sent |
| Warehouse: DuckDB or Snowflake (Phase 4) | **Minimal** | Only redacted transcripts, tool names and outcomes (no request bodies), and crew results; Snowflake via a key-pair service user with insert/delete only (D36) |
| Prefetched caller context (D41) | Appointments or tickets of whoever owns the calling number | Read through the gateway (audited, number as `[PHONE]`), held in the call's memory and never in the LLM context, logs or spans until verification returns the same `subject_ref`; dropped otherwise and at call end |
| Knowledge docs and `knowledge_chunks` (D40) | **None** | The business's own published text; the caller's question is embedded in-process and never stored (the audit row keeps `[TEXT]` and `[EMBEDDING]`); citations are chunk ids |
| Metrics / Grafana | **None** | Labels are `customer_id`, provider, outcome; never caller data |

Verification gates every tool that reads or changes a patient record. The gateway enforces it
in code: the patient comes from the call's verified session, never from the request, and
`verification.required_for_tools` can only add tools to the gated set. An unverified caller can
still hear available slots and knowledge answers, which contain no PHI. A call stays with the
first person it verifies: verifying again as anyone else is refused (`already_verified`) and
the session is left as it was (D43).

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
exposes only its own tools (plus `escalate_to_human`). Several edges are taken in code before
the LLM runs (`ChoiceShortcut`): a day named in `request` or `offer_slots` is searched
(`day_search`, D63, D66), a reply naming one offered time takes `choose_slot` (`by_time`,
D60), and a short, clear yes in a confirm node runs its tool (D67). The confirm nodes'
read-backs are said by the runtime (`readback`, D55), and their tools are refused until the
caller says yes. "A listed appointment" and "an offered
slot" are config (`offers` + `pick`), enforced in code; the confirm nodes' tools take those ids
from code (`fill`), never from the LLM.

## Output guardrail (D39)

Every reply is checked before it is spoken. The evidence is per call: what the gateway
returned in this call and what the deployment has approved.

```mermaid
flowchart LR
    llm[LLM reply<br/>streamed] --> split[split at clause<br/>boundaries]
    split --> leak{its own reasoning,<br/>or a question<br/>already asked?}
    leak -->|yes| drop[taken out;<br/>the rest is said]
    leak -->|no| echo{9-word run of its<br/>own instructions?}
    echo -->|yes| safe
    echo -->|no| time{booking node: a date or<br/>time nobody offered?}
    time -->|yes| safe
    time -->|no| chk{claim?}
    chk -->|none| tts[TTS]
    chk -->|"action: booked, cancelled,<br/>ticket, reset, all set"| tr{successful tool in this call<br/>that backs_claims it,<br/>details match?}
    chk -->|"knowledge: policy, fee,<br/>price, hours"| kn{numbers, names, terms<br/>in approved knowledge?<br/>open days match hours?}
    tr -->|yes| tts
    kn -->|yes| tts
    tr -->|no| safe[deployment's safe line;<br/>rest of the reply dropped]
    kn -->|no| safe
    safe --> tts
    tools[(tool results<br/>this call)] -.-> tr
    know[(FAQs, hours,<br/>retrieved chunks)] -.-> kn
    instr[(prompt and node tasks<br/>sent this call)] -.-> echo
```

The echo check (D43) compares the reply so far, across sentences, with the prompts and tasks
the flow sent the LLM, leaving out quoted lines and approved knowledge. The time check (D63)
applies in nodes with `offered_times_only`. Reasoning (bracketed notes, telegraphic plans,
"the user wants…", date arithmetic) and a question repeated in the same reply are removed
rather than replaced (D68). Each check is a `guardrail.check` span timed against
`latency_budget.guardrail_ms`.

Every event is recorded on the agent turn (`transcript_turns.metadata`) as categories only
(D59): its kind (`action`, `knowledge`, `instructions`, `time`, `reasoning_leak`,
`repeated_question`), reason, sentence shape and length, and for an echo where it came from.
The kinds are counted in Prometheus (`ringleader_guardrail_checks_total`, with a rewrite-rate
panel in Grafana), loaded into the warehouse and shown on the dashboard (D70).

## Knowledge retrieval (D40)

Each deployment's FAQs and policies are versioned Markdown docs next to its `deployment.yaml`.
Indexing happens offline; a question at call time costs an in-process embedding and one
gateway call.

```mermaid
flowchart LR
    subgraph offline[make knowledge-index · offline]
        md[/knowledge/*.md<br/>doc_id, version, effective/] --> chunk[chunk by ## and ###<br/>heading path kept]
        chunk --> embedp[embed passages<br/>bge-small-en-v1.5, local]
        embedp --> kc[(knowledge_docs<br/>knowledge_chunks · pgvector)]
    end
    subgraph call[During a call · latency_budget.retrieval_ms]
        llm[LLM] -->|search_knowledge query| flow[flow handler]
        flow -->|embed query, ~2 ms| emb2[local model]
        flow -->|query + vector| gw[tool-gateway]
        gw -->|customer from token,<br/>active versions, same model| kc
        gw -->|top 3 chunks + ids| flow
        flow -->|passages| llm
        flow -.->|chunks become approved knowledge| guard[output guardrail]
        flow -.->|chunk ids| meta[transcript_turns.metadata]
    end
```

A changed doc must bump its `version`: the indexer refuses changed content under an old
version, keeps old versions inactive (so a past call's citation still resolves), and retires
docs a deployment no longer lists. The customer comes from the gateway token, so one
customer's call can never retrieve another's chunks.

## Caller context prefetch (D41)

```mermaid
sequenceDiagram
    participant T as Twilio
    participant RT as voice-runtime
    participant GW as tool-gateway
    participant LLM
    T->>RT: stream start (caller number, bound into the stream token)
    par greeting
        RT->>T: greeting audio (never waits)
    and prefetch
        RT->>GW: lookup_caller {phone} (read-only)
        GW-->>RT: matched, subject_ref, read-tool answers
        Note over RT: held in the flow, not in the LLM context
    end
    LLM->>RT: verify_caller {name, DOB}
    RT->>GW: verify_caller
    GW-->>RT: verified, subject_ref
    alt same subject_ref
        RT->>LLM: next node + "already looked up: ..." (ids now on offer)
    else different person, late or nothing
        RT->>LLM: next node as usual
    end
```

Caller ID can be spoofed, so the lookup never verifies anyone. It doesn't touch the session's
verified fields, and every write still needs the gateway's verified session.

## Tool call path (Phase 2)

```mermaid
sequenceDiagram
    participant LLM as LLM (Groq or Claude, in voice-runtime)
    participant RT as voice-runtime tools.py
    participant GW as tool-gateway
    participant PG as Postgres
    LLM->>RT: tool call book_appointment {slot_id}
    RT->>GW: POST /tools/book_appointment<br/>Bearer token, X-Call-Id, idempotency_key = call:tool_call_id
    GW->>GW: token, tool enabled, body valid (shared schema)
    GW->>PG: begin; verified patient for this call?
    GW->>PG: claim idempotency key, or replay the stored answer<br/>(assisted: claimed by the write after approval)
    alt rollout_mode full
        GW->>PG: slot in future, in hours, not a holiday; insert booking<br/>(partial unique index decides races)
        GW->>PG: audit row (redacted) + stored answer; commit
        GW-->>RT: 200 appointment, or 403/404/409/422 ToolError
    else shadow (D46)
        GW->>PG: dry run in a savepoint, rolled back; queue as routed; commit
        GW-->>RT: 202 routed_to_human (a person makes it)
    else assisted (D46)
        GW->>PG: dry run; queue as pending; commit
        Note over GW,PG: caller hears the hold line; operator approves or rejects<br/>on the dashboard, up to rollout_approval_timeout_s
        GW->>PG: approved: the write as in full mode
        GW-->>RT: 200, or 409 write_rejected / 408 approval_timeout
    end
    RT-->>LLM: tool_result (refusals in words it can relay)
```

Only a 200 backs a claim in the output guardrail (D39), so Ava can't say a routed, rejected or
expired write is done.
