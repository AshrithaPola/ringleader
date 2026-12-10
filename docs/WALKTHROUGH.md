# One phone call, end to end

A guided tour for a new engineer: one call to the clinic demo, from the moment Twilio hits our
webhook to the row in the warehouse, with the file and function for each step and the reason
it was built that way. Decision numbers (D24 and so on) point into
[DECISIONS.md](DECISIONS.md), where the longer arguments live.

The caller: Jordan, a seeded patient, calls the Maple Grove Family Clinic to book an
appointment, then asks for a person.

All paths are under `apps/voice-runtime/src/voice_runtime/` unless they say otherwise.

## The map

```
Twilio ──POST /twilio/voice──▶ voice runtime (FastAPI) ──TwiML: open a media stream──▶ Twilio
Twilio ══WS /twilio/stream═══▶ one Pipecat pipeline per call:
          audio in → Deepgram Flux STT → user aggregator → choice shortcut (code)
               → LLM (Groq gpt-oss, with the Flows graph) → output guardrail
               → Deepgram Aura TTS → audio out
                                   │ tool calls
                                   ▼
                     tool gateway (NestJS) ──▶ Postgres (the only door to customer data)
hang-up → transcript saved (redacted) → Temporal workflow:
          load → Presidio → crew (summary, QA, follow-up) → write results → warehouse
```

Everything a customer can vary lives in one file, `deployments/clinic-demo/deployment.yaml`:
the persona, prompts, providers, the conversation graph, escalation rules, business hours,
redaction, rollout mode, QA checklist and warehouse. No Python or TypeScript knows the clinic
exists; the IT helpdesk runs on the same code with a different file (D26).

## 1. The phone rings: `POST /twilio/voice`

Twilio receives the call on the clinic's number and POSTs to our voice webhook.

- **`phone.py`, `twilio_router` → `voice`.** The first thing it does is `signed_form`, which
  checks Twilio's `X-Twilio-Signature` (an HMAC of the URL and form, keyed by the account's
  auth token). Unsigned or wrong: 403. *Why:* the webhook is on the public internet, and
  anyone can POST a form that says "a call is starting".
- If this process is draining for shutdown (`drain.py`, D44), it answers with
  `draining_twiml`: a polite "please call back" and a hang-up. Readiness (`/healthz`) has
  already turned 503 by then, so a load balancer rarely sends us anything.
- Otherwise it returns **`voice_twiml`**: TwiML telling Twilio to open a bidirectional media
  stream to `wss://…/twilio/stream`, with two custom parameters, a **stream token** and the
  caller's number. `stream_token` is an HMAC over the call SID, an expiry and the caller's
  number. *Why:* the WebSocket handshake that follows can't be signature-checked the same way,
  so the signed webhook hands out a short-lived token that only Twilio, for this call, has.
- We never log the `From` number: it's PHI. The number is passed along only so the
  runtime can look up the caller while the greeting plays (step 3).

## 2. The media stream opens: `WS /twilio/stream`

- **`phone.py`, `stream`.** It accepts the socket, reads Twilio's `start` message
  (`read_start`), and checks it with **`authorized_stream`**: the right account SID, a stream
  SID, and a valid, unexpired token for this call and caller. Anything else: close with 1008
  (D19).
- **`media_transport`** wraps the socket in Pipecat's `FastAPIWebsocketTransport` with
  Twilio's serializer (8 kHz mu-law in and out).
- Then `on_stream` (in `server.py`) calls **`session.py`, `run_call`**, wrapped in
  `finish_call`, which absorbs a stray cancellation from Pipecat's teardown after a transfer so
  it isn't reported as a failed request (#33).

## 3. One pipeline per call: `session.run_call` and `pipeline.build_worker`

`run_call` owns the call's lifetime:

- It makes a **`Transcript`** (`transcripts.py`), a **`GatewayClient`** (`gateway.py`) bound
  to this call's id, and the conversation graph (`flows.flow_for`), all inside one OpenTelemetry
  span named `call`. *Why one span:* every later span (STT, LLM, each tool call, the transfer,
  even the post-call workflow) joins this call's trace in Tempo, so one trace id shows the
  whole call (D27). Pipecat's own spans carry prompts and transcripts, so `tracing.py` scrubs
  every span before export.
- It registers the call with the drain tracker (`drain.CallTracker`) so a SIGTERM lets this
  call finish (D44), and counts it in `ringleader_active_calls`, the gauge the Helm chart's
  autoscaler uses (D51).

**`pipeline.build_worker`** assembles the pipeline, in this order:

```
transport.input() → stt → aggregators.user() → shortcut → llm → guardrail → tts → transport.output() → aggregators.assistant()
```

- **STT** is Deepgram Flux (`WatchedFluxSTT`), which also decides when the caller has finished
  their turn. *Why Flux:* end-of-turn detection built into the recognizer is faster than a
  separate VAD plus a timer, and the time from the caller stopping to Ava starting is the
  number callers feel (D13; D14 defines how that time is measured).
- **The shortcut** (`ChoiceShortcut`) sits between the caller's finished turn and the LLM. When
  the caller's words settle a booking step on their own (a day to search, an offered time, a
  yes to the read-back), the code takes that step and this turn's LLM run is dropped (step 4,
  "Booking is decided in code"). An emergency phrase drops it too, after the 911 line (step 4,
  "Escalation from anywhere"). It reads the newest caller message even when a line the
  runtime spoke was committed to the context after it; live, that order once sent a clear
  "Yes. Book it." to the model (D77).
  An hours question ("what are your hours?", "are you open Saturday?") is answered there too,
  from `business_hours` (`spoken_hours`, D79); if the turn asked something else as well, the
  model answers the rest.
- **The LLM** is Groq's `openai/gpt-oss-120b` (D53, kept after a live comparison, D54), built
  from config by `build_llm` (`BudgetedGroqLLM`), behind a failover switch to a second LLM
  (`with_fallback`, `llm_failover.py`, D42): Groq's `openai/gpt-oss-20b` by default, switched
  to on timeouts, 5xx and 429s, with a circuit breaker. Every gpt-oss request asks Groq not to
  return its reasoning (`include_reasoning: false`, D68). A Groq 400 for a tool that isn't on
  offer at this step is answered with a correction to the model, not treated as an outage
  (`failures.py`, D61). Claude Haiku 5.5 is one config change away (`provider: anthropic`).
  The stall watchdog in `failures.py` asks the caller to repeat, then hands the call over, if
  STT or TTS stops answering. If no caller audio reached STT either, the line has gone silent
  (the caller hung up), and that is logged, not escalated (D77).
- **The guardrail** sits between the LLM and TTS (step 6).
- **TTS** is Deepgram Aura (`WatchedDeepgramTTS`).
- `user_turn_params` and `turn_taking.InterruptWordsUserTurnStartStrategy` decide when the
  caller may interrupt while Ava speaks: two or more words that aren't fillers, or one of a
  short list like "stop" and "wait", so "mm-hmm" or "yeah, okay" doesn't cut her off (D13,
  D78). The interrupt words are also Flux keyterms. Each decision is logged at INFO (`barge-in:
  Ava interrupted` / `kept talking`, with counts), and so is when Ava starts and stops speaking
  (`SpeechLog`). A turn with no transcript gets no answer. A turn that only says stop or wait
  gets "Sure, go ahead." from the shortcut, and `end_call` is refused while the caller's newest
  words ask Ava to wait (D78).

When the transport connects, **`greet`** runs: `flow.initial_state`, then
`flow.start_prefetch(caller_number)` as a background task, then the first node. *Why a task:*
the caller-context lookup (`lookup_caller` on the gateway, D41) must never delay the greeting.
Its result is held back until the caller verifies (step 4).

**The opening** (`compliance.py`, D45) is spoken first: the greeting's statements, the AI
disclosure and the recording notice, then the greeting's question. While it plays the caller
is muted, so they can't talk over the disclosure, but `OpeningEmergencyWatch` still listens
for escalation keywords, and an emergency cuts the opening short (D50). What they say over it
isn't lost: `OpeningHold`, between STT and the user aggregator, keeps it and replays it as
their first turn once the opening has played (D78). `ComplianceRecord`
stores whether the disclosures were delivered, on the call record.

## 4. The conversation graph: `flows.py`

Ava isn't one big prompt with every tool. She walks a graph declared in the deployment's
`flow:` section (`greet → verify → request → offer_slots → confirm_booking → wrap_up`, plus
cancel and reschedule branches), run by Pipecat Flows. **`ConfigFlow.node`** builds each node:
its task prompt, and only the tools that node lists.

*Why a graph:* an LLM can't call a tool it was never given. Booking tools simply don't exist
in `greet` or `verify`, so no prompt injection can book before verification. The graph also
keeps each prompt short, which keeps latency down (D26, D31).

**Verification, three layers deep:**

1. **The graph.** Nodes marked `requires_verified` can't even be built for an unverified call:
   `ConfigFlow.node` calls `_require_verified`, which raises `FlowGateError`.
2. **The handler.** Each tool handler (`ConfigFlow._tool` → `handle`) checks
   `fm.state["verified"]` again before calling the gateway.
3. **The gateway** (step 5) checks its own record of who this call verified, in Postgres.

`verify_caller` goes to the gateway; **`_after_verification`** handles the answer. It's the
only place `fm.state["verified"]` is set to true. Wrong details: stay in `verify` and retry.
Locked out (no attempts left): escalate with reason `verification_failed` (or, if the
deployment turned that trigger off, end without a transfer). A call stays with the first
person it verifies; a second verification can't switch identities (D43).

After verifying, **`_release_prefetch`** checks the prefetched context belongs to the same
record (`subject_ref` must match, so a shared or spoofed phone number gets nothing) and, if
so, hands Ava Jordan's upcoming appointments without another round trip (D41).

**Choices are by reference, not by value.** When the gateway offers slots, `_remember` stores
them in `fm.state["offers"]`. The LLM chooses with `choose_slot`, and `_choice` accepts only
an id that was actually offered in this call. Then `book_appointment` takes **no** slot id
from the LLM at all: the `fill:` rule in the deployment copies it from what the caller chose.
*Why:* the LLM can't book a slot nobody offered, or touch an appointment it didn't list.

**Booking is decided in code, not by the model** (D55, D60, D63, D66, D67). Live runs with
gpt-oss showed the model skipping steps a prompt asked for: reading a slot back without
choosing it, asking "morning or afternoon?" before searching, inventing a time, saying
"booked" without calling the tool. So each of those steps is now code:

- **The day is searched in code** (`day_search` in the deployment, `ConfigFlow._search_day`,
  D63). When the caller names a day ("Tuesday, please"), the runtime calls
  `search_open_slots` itself and says the first few times found (`readback.offer_line`). It
  does this even before the model took the `book` choice, if the caller asked to book
  (`_book_on_named_day`, D66).
- **No openings that day: the nearest days are named in code** (`nearest_days`,
  `_nearest_days`, D74). One more search covers a week either side, and the runtime says
  "There's nothing open on Friday, March 8th. The nearest days with openings are Tuesday,
  March 5th and Thursday, March 7th. Would one of those work?" instead of the call stalling on
  "which other day?". The times found join the offers, so "Tuesday then" is offered in code.
- **Only offered times may be said** (`offered_times_only`, D63). In the booking nodes, the
  guardrail refuses any date or time that isn't from a search or an appointment looked up
  in this call (step 6).
- **A named time chooses in code** (`by_time`, `named_choice`, D60). "Eleven is better" picks
  the one offered slot at 11, and "the afternoon one" the only afternoon slot; anything
  ambiguous goes to the model. "Wait no the afternoon one", as speech-to-text writes it
  without commas, is a correction, not "not the afternoon" (`NO_THEN`, D77).
- **The read-back is the system's, not the model's** (`readback:` in the deployment, D55).
  Entering `confirm_booking`, the runtime says "Just to confirm: Tuesday, March 5th at 10:00
  AM with Dr. Okafor. Shall I book that?" from the chosen slot itself. The `confirm` tool
  (`book_appointment`) runs only after the caller's clear yes (`_unconfirmed`, enforced in
  the handler).
- **A clear yes books in code** (`_confirm_on_yes`, D67, D77). "Yes.", "Yeah, book it." or
  "Yes please, book it, thank you so much." (`only_yes`: courtesy words don't count) runs the
  confirm tool through the same handler the model's call uses. A yes that carries more ("yes,
  and it's for my knee"), a take-back or a question goes to the model. When the code leaves a
  reply to the model, it logs why (`read-back reply left to the LLM`, reason codes only). A
  visit reason the model noted when it took an earlier choice goes with it (`notes` /
  `noted`, D69); optional fields accept null, which `call_tool` drops (D77).
- **Names:** the caller's spelling beats what the model heard (`prefer_spelling`), and if a
  spelling fails verification, the next try is the name as heard (D62).

The model still talks, answers questions and handles anything off the script. It no longer
decides what gets booked.

**Escalation from anywhere.** `escalate_to_human` is a global function, available in every
node. `on_caller_turn` also scans each finished caller turn for the deployment's keywords
("chest pain", "can't breathe", curly apostrophes included) and escalates in code even if the
LLM doesn't (`BaseFlow.emergency`). **The emergency line comes first** (D75): the runtime says
the deployment's `escalation.emergency_line` ("If this is a medical emergency, please hang up
and call 911 right now.") before any verification, booking or transfer, even when a transfer
has already started, once per call. `ChoiceShortcut` drops that turn's LLM run, so nothing is
said before it. Both the turn event and the shortcut call `emergency`, whichever sees the turn
first; it says the line once and transfers once. The escalation runs as a task, so it never
waits on the pipeline (D24).

## 5. Tools go through the gateway: `gateway.py` → `apps/tool-gateway`

**`tools.call_tool`** → **`GatewayClient.call`** POSTs to `/tools/<name>` with the
deployment's bearer token, the call id in `X-Call-Id`, and an **idempotency key** for every
write. *Why a separate service:* the runtime never holds database credentials for customer
records. One audited door, one place for tenant isolation, written once for every customer
(D22, D23, D26).

In the gateway (`apps/tool-gateway/src/`):

- **`auth.guard.ts`, `ServiceTokenGuard`** finds which deployment the token belongs to,
  comparing digests in constant time against every tenant. That deployment scopes every query.
- **`tools/tools.controller.ts`** passes the request to **`tools/tools.service.ts`,
  `ToolsService.run`**, which in order: rejects tools not enabled for this deployment,
  validates the body against the shared JSON Schema contract (`packages/tool-schema`), opens a
  transaction, loads the call's session (`session`: refuses a call id that belongs to another
  deployment), enforces verification for tools that need it, claims the idempotency key
  (`claimKey`: a retry gets the stored answer, never a second booking), runs the handler, and
  writes an audit row (`audit`: field names and outcomes, never values).
- **`tools/handlers.ts`** holds the SQL: `openSlots`, `bookableSlot`, `insertBooking` and so
  on. A slot taken meanwhile returns `slot_unavailable` with alternatives, which the graph
  routes back to `offer_slots` (`on_error` in the deployment).
- **Staged rollout** (D46) changes only writes (`changes_records` in the catalog). `full`
  writes at once. `shadow` dry-runs the write in a savepoint, rolls it back, and queues it for
  a person (Ava tells the caller a team member will take care of it and confirm). `assisted`
  does the same dry run, then holds the request (`awaitDecision`) until an operator approves or
  rejects it on the dashboard's Approvals page, with their own operator token (D50); the caller
  hears a hold line meanwhile. If the caller hangs up, the held write expires as `caller_gone`.

The answer goes back to the handler, which records it as **evidence** (`Evidence.record_tool`)
for the guardrail, then to the LLM.

## 6. Before anything is spoken: `guardrail.py`

**`OutputGuardrail`** sits between the LLM and TTS (D39). It releases the LLM's streamed reply
clause by clause, at the same places TTS would start speaking anyway, and runs **`check`** on
each clause (with the rest of its sentence so far) before it reaches TTS:

- **Action claims** ("I've booked", "it's been cancelled", "you're all set") need a successful
  result in this call from a tool whose contract entry says it backs that claim
  (`backs_claims` in `packages/tool-schema`). The time or id in the claim must match the tool
  result, so "booked for 3 PM" after a 10 AM booking is caught.
- **Knowledge claims** (a fee, a policy, an address) must be backed by approved text: the
  deployment's FAQs and hours, and knowledge chunks retrieved in this call (D40). Every number
  and proper noun has to appear there. A policy said without the word ("we don't accept
  walk-ins", "we only see adults") counts too, and most of its words must come from that text
  (D79). Search scores can't tell a miss from a hit, so this is where an invented policy is
  stopped. "Feel free to call back" isn't a price.
- **Opening hours are the runtime's** (D79): the model's statement of them ("we're open until
  5") is replaced with `spoken_hours`, said from `business_hours`, or left out if the runtime
  said the hours this turn already.
- **Instruction echo:** a reply that repeats nine or more words of the system prompt
  (`shingles`) is refused, so Ava can't read out her instructions (D43).
- **Times nobody offered** (`offered_times_only`, D63): in the booking nodes, a date or clock
  time must belong to a slot searched or an appointment looked up in this call.
- **The model's own reasoning** (`reasoning_in`, D68): gpt-oss sometimes writes notes to itself
  into the reply ("(need date). Today is Monday March 4th, so Tuesday is March 5th. Ask
  time."). Bracketed notes, telegraphic plans, "the user wants…" and date arithmetic are taken
  out, and the rest of the reply is said. **A question asked again** in the same reply
  (`same_question`) is taken out too, so the caller hears one clear question.
- The evidence is the call's **`Evidence`** object, filled by `record_tool` and
  `add_knowledge` as the call goes. A failing clause is replaced by the deployment's safe line
  for its kind (`_rewrite`); reasoning and repeats are just removed. Either way the event is
  noted on the transcript turn (`note_guardrail`) as categories: kind, reason, sentence shape
  and length, where an echo came from, never the words (D59). Those events go to the
  warehouse and are counted on the dashboard (step 9, D70).

The seven kinds a reply can trip are `action`, `knowledge`, `hours`, `instructions`, `time`,
`reasoning_leak` and `repeated_question`.

*Why after the LLM and not only in the prompt:* a prompt asks; this enforces. It's string
matching, not another model call, so the added wait is the check itself.

## 7. "Can I talk to someone?": the warm transfer

Jordan asks for a person. The LLM calls `escalate_to_human`, which runs
**`BaseFlow._escalate`**:

- It records the escalation at the gateway (audited), then checks business hours (`hours.py`).
  Closed: `after_hours` (and for an emergency, "hang up and call 911").
- Open: it builds a **briefing** (`briefing`) from what the code knows (verified or not, what
  they wanted) plus the LLM's one-line summary, with names, birth dates and numbers removed
  by the rule redactor. Then `_run_transfer` starts as a task and the call moves to the
  `transfer` node, which runs no inference: Ava stops talking.
- **`warm.py`, `WarmTransfers`** (D24, D25): the caller's call is moved into a Twilio
  conference named after the call (`room_name`) with hold music; Twilio calls the front desk,
  reads the briefing with its own TTS, and asks them to press 1. Pressing 1 (`accept`) joins
  them to the caller. No answer, a decline or a failure falls back to a cold transfer, once.
  If the caller hangs up on hold, the front desk call is cancelled or told so.
- Every step is a signed Twilio callback (`/twilio/warm/*`), possibly hitting a different
  runtime pod. So the state lives in Postgres (`PostgresWarmStore`), and every transition is
  one conditional `update … returning`, so duplicates and races connect at most once and fall
  back at most once.

*Why warm:* the front desk hears who's calling and why before picking up, so the caller
doesn't repeat themselves. *Why Ava's voice stops at hold:* once the caller is in the
conference, our media stream is gone; Twilio's TTS reads the briefing instead.

## 8. The call ends: transcript and the call-ended event

When the caller hangs up, the transport disconnects, `hang_up` cancels the worker, and
`run_call`'s `finally` block runs:

- **`_save`** → **`transcripts.save_transcript`** writes the transcript to Postgres. A
  caller turn is placed by when it started (`add_caller`, D77), so a line Ava said while the
  caller was still talking (the 911 line) comes after it. With it go the call's **events**
  (`calls.events`, D76): each tool result and each transfer (started, failed or not
  started), names and outcomes only, recorded by `BaseFlow._event`. Every turn goes through
  the **rule redactor** first (`redaction.py`, `redactor_for`): names, birth
  dates, phone numbers, MRNs, card numbers and addresses become placeholders like `[NAME]`,
  except the deployment's safe ids, such as the clinic's confirmation codes (D48). *Why redact
  at write time (D15, D18):* the raw text never lands anywhere that's queried later. The rule redactor is
  fast and deterministic; a slower statistical pass comes next.
- Only if the save worked, **`_post_call`** sends a `CallEnded` event: **`postcall.py`,
  `TemporalCallEvents.call_ended`** starts a Temporal workflow with the call id as the
  workflow id. *Why that id:* a duplicate event joins the running workflow, and a failed one can
  be retried, but a finished call is never processed twice.
- Every payload sent to Temporal is **encrypted** with AES-256-GCM
  (`packages/postcall-models/src/postcall_models/codec.py`, D49), so Temporal's history,
  which stores every step's input and output, never holds readable call text.

## 9. The post-call workflow: `apps/postcall`

**`workflow.py`, `PostCallWorkflow.run`** runs five steps, each a Temporal activity with its
own retry policy:

1. **`load_transcript`** (`activities.py`) reads the saved call. If a crew result already exists
   for the current `CREW_VERSION`, the crew is skipped (D47), so a retry never pays twice.
2. **`redact`**: the **Presidio pass** (`presidio_pass.py`, spaCy's large model, D28, D32)
   catches what the rules missed (unusual names, free-form addresses), keeping safe ids.
3. **The crew** (`apps/postcall-crew`, its own environment and worker because CrewAI pins
   older pydantic and openai, D34): `crew.py`, `build` and `run` make three tasks: a summary,
   an **independent QA audit** against the deployment's checklist (it doesn't see the
   summary, so it can't just agree with it), and a follow-up draft that is stored and never
   sent. **The tool log is the truth** about what the call changed (D56): every task gets it,
   plus a `<what_happened>` block built from it in code. Every task also gets the runtime's
   **call events** (`CrewInput.call_events`, D76), because a warm transfer leaves no line in
   the transcript. A QA fail whose evidence says "did not transfer" is set to n/a in code
   when the events show a transfer started (`QAScore.against`). A checklist item with `applies_when`
   is set to n/a from the log when no such tool was called, whatever the model answered (D57). The summary and draft
   are then checked against the log in code (`grounding.contradictions`), and a summary that
   says "booked" when nothing was booked is flagged.
4. **`write_results`** stores the results in Postgres, through the rule redactor again
   (`scrub`), in case the crew quoted something.
5. **`load_warehouse`** loads the call and its results into the deployment's warehouse:
   DuckDB locally (`warehouse/local.py`) or Snowflake (`warehouse/snowflake.py`, D36). A load
   replaces the call's rows, so a retry is safe. Besides the turns, tool events and crew
   results, it carries the contradiction flags (`CONTRADICTIONS`, D64) and the guardrail's
   events from each turn's metadata (`RAW.GUARDRAIL_EVENTS`, D70).

The **dashboard** (`apps/dashboard`) then shows the call, its redacted transcript, the QA
score per checklist item, the follow-up draft, any contradiction flags at the top of the
summary, and the guardrail's events by kind, through the gateway's admin API and the
warehouse API (`apps/postcall/src/postcall/api.py`). The QA page counts contradicted calls
and guardrail events per customer, and Grafana charts the guardrail's rewrite rate.

**Logs** from every service in the call, the voice runtime, the gateway and both post-call
workers, go to Loki with the call's `trace_id`, so a span in Tempo opens its logs and a log
line opens its trace (D65).

## What makes this hold together

- **One file per customer.** Everything a customer can vary is validated by one schema
  (`packages/deployment-schema`) and loaded the same way by every service.
- **Defence in depth on the things that matter.** Verification is enforced by the graph, the
  handler and the gateway. What gets booked is decided in code from what the caller said,
  and confirmed by a read-back the system speaks. What Ava says is checked against evidence. Redaction happens at
  write time, again with Presidio, and again on the crew's output.
- **Idempotent everywhere a retry can happen.** Gateway writes (idempotency keys), warm
  transfers (conditional updates), the workflow (call id as workflow id, a crew version check,
  replace-on-load).
- **Nothing a caller says is logged.** Logs carry ids, outcomes and latencies; spans are
  scrubbed; Temporal payloads are encrypted.

## Where to go next

- Run it: README "Quickstart", then `make talk` with your own keys.
- Change a customer: edit `deployments/*/deployment.yaml`, `make validate`, and the tests that
  cover the graph (`apps/voice-runtime/tests/test_flows.py`).
- Deploy it: [DEPLOYMENT.md](DEPLOYMENT.md). Its security posture: [SECURITY.md](SECURITY.md).
- The latency budget and how it's measured: DECISIONS D14 and README "Latency".
