# Decision log

Short entries: **decision**, alternatives considered, why. Newest last.

---

## D1. Monorepo with a uv workspace

- **Decision:** One repo; Python apps are members of a root `uv` workspace sharing one lockfile
  and one ruff/mypy/pytest config.
- **Alternatives:** Poetry; separate repos per service.
- **Why:** uv is much faster to resolve and install (matters in CI), handles workspaces
  natively, and manages the Python version. One repo keeps the config contract, runtime, gateway
  and evals in lockstep, so a schema change and every consumer of it land in one PR.

## D2. JSON Schema as the source of truth; Pydantic models are generated

- **Decision:** Hand-write `deployment.schema.json`; generate Pydantic v2 models with
  `datamodel-code-generator` and commit them. CI regenerates and fails on drift.
- **Alternatives:** (a) Write Pydantic models and export JSON Schema from them, which makes
  Python the owner and TS a second-class consumer. (b) Validate with `jsonschema` only and use
  untyped dicts in Python.
- **Why:** The schema is shared by Python (runtime), TypeScript (gateway, dashboard) and
  possibly customers' own tooling, so it should be language-neutral. Generated, committed
  models give typed access and readable diffs, and the drift check keeps them honest. Tests also
  validate every deployment against the *raw* schema, so the TS side sees the same verdict.

## D3. Semantic rules in the loader, not the schema

- **Decision:** Cross-field rules (tools needing verification must be enabled, p50 ≤ p95,
  open < close, timezone exists) are checked in `loader.py` after shape validation.
- **Alternatives:** JSON Schema `if/then`, custom keywords.
- **Why:** Standard JSON Schema can't express "array A ⊆ array B" or compare two fields.
  Custom keywords wouldn't be portable to TS validators. All errors still come back as
  `path: message` lines, so an operator sees exactly what to fix.

## D4. Tool names are free-form snake_case strings, not an enum

- **Decision:** `tools.enabled` accepts any `^[a-z][a-z0-9_]{2,63}$`; the gateway checks them
  against its registry at startup.
- **Alternatives:** Enumerate tool names in the schema.
- **Why:** The IT helpdesk deployment must ship without changing the schema package. The
  registry, not the schema, knows which tools exist, so validation moves to where the truth is.

## D5. Provider defaults for the clinic (provisional until Phase 1 measurements)

- **Decision:** STT Deepgram `flux-general-en`; LLM Anthropic `claude-haiku-5-5`;
  TTS Deepgram `aura-2-thalia-en`.
- **Alternatives:** Deepgram `nova-3` + separate VAD/turn model; OpenAI/Groq LLMs; Cartesia or
  ElevenLabs TTS.
- **Why:** Deepgram's docs (checked 2026-10-29) recommend Flux for voice agents because it
  emits end-of-turn events from the same model that transcribes, which removes a separate
  turn-detection hop. Haiku is the low-latency tier of a model family with strong instruction
  following and tool use, which matters once Phase 2 tools arrive. One vendor for STT+TTS means
  one key and one fewer network path. All three are swappable in `providers:`. Phase 1 will
  check each against Pipecat's current integrations and replace this with measured numbers.

## D6. Plain idempotent SQL + seed script, no migration tool yet

- **Decision:** `infra/db/schema.sql` uses `create ... if not exists`; `make seed` applies it,
  then wipes and reloads the tenant's rows.
- **Alternatives:** Alembic, Flyway, Prisma/Drizzle migrations.
- **Why:** There's no production data to migrate yet. The Phase 2 TypeScript gateway will
  likely own the schema, so picking a Python migration tool now would be thrown away.
  `shortcut: no versioned migrations; adopt one in Phase 2 once the gateway owns writes.`

## D7. UUIDv7 primary keys, tenant column on every table

- **Decision:** `uuid default uuidv7()` (native in Postgres 18) and `customer_id` on all rows.
- **Alternatives:** `bigint identity`; UUIDv4; schema-per-tenant.
- **Why:** IDs will be spoken about by the LLM and passed through tools, so they shouldn't be
  guessable sequences (`appointment 1042` → try `1043`). v7 is time-ordered, so it keeps
  B-tree locality that v4 loses. A tenant column is the simplest isolation that still allows
  row-level security later; schema-per-tenant adds migration fan-out for no current benefit.

## D8. Database-enforced booking invariants

- **Decision:** A gist exclusion constraint prevents overlapping slots per provider; a partial
  unique index prevents two live bookings of one slot.
- **Alternatives:** Check-then-insert in application code; `select ... for update`.
- **Why:** Two simultaneous callers can race for the same slot. Application checks have a race
  window; a constraint doesn't. The partial index (`where status = 'booked'`) lets a cancelled
  slot be rebooked without deleting history.

## D9. Synthetic data that is obviously fake

- **Decision:** Deterministic generator (stdlib `random`, fixed seed), no Faker. Phones in the
  reserved `555-01xx` range, `@example.com` emails, `DEMO-` MRNs, made-up surnames.
  A test asserts all of this.
- **Alternatives:** Faker; a public synthetic patient dataset (e.g. Synthea).
- **Why:** Faker produces realistic-looking names and numbers that could collide with real
  people, which is exactly what a HIPAA-aware demo should avoid. Fixed seeds make data
  reproducible in tests and evals. Synthea is worth revisiting for richer clinical data, which
  this project doesn't need.

## D10. Pinned versions everywhere

- **Decision:** Exact `==` pins in `pyproject.toml` plus `uv.lock`; exact image tags
  (`postgres:18.6`, `prom/prometheus:v3.15.1`, `grafana/grafana:13.2.5`); exact action tags.
- **Why:** Reproducible builds, and upgrades become deliberate, reviewable commits.

## D11. No sampling parameters in deployment config

- **Decision:** `providers.llm` has no `temperature` (or `top_p`/`top_k`). Removed from the schema
  after every LLM turn failed with `400 invalid_request_error: "temperature" is deprecated for
  this model` on `claude-haiku-5-5`.
- **Alternatives:** Keep the field and drop it per model in code; keep it but leave it unset.
- **Why:** Claude 5-family models reject non-default sampling values, and Anthropic API version
  2026-10-21 rejects them on every model, so the knob can't do anything. A field that is silently
  ignored misleads whoever edits the YAML; with `additionalProperties: false`, an old config that
  still sets it fails validation at load time instead of at the first caller's turn. Response
  style is steered through the system prompt; latency/depth through `effort` if we need it.
  A test asserts the outgoing request carries no sampling params.

## D12. Hours and "open now" computed in code; confirmation is config

- **Decision:** The system prompt carries the weekly hours, upcoming holidays, the current time in
  the clinic's timezone, and a precomputed "open/closed right now, next opens at ..." line. The
  prompt is built once per call. A `confirmation` section in deployment.yaml lists which fields
  are spelled (`spell_fields`) and which are read back for a yes before booking
  (`read_back_fields`); empty lists turn each off.
- **Alternatives:** Give the LLM raw hours and let it work out open/closed; a `get_hours` tool;
  hard-code the confirmation steps in the prompt.
- **Why:** LLMs are unreliable at timezone and weekday arithmetic, and a tool call adds a round trip
  (~300-500 ms) to a common question. The prompt is built per call so "now" is at most a call's
  length out of date. Speech-to-text misheard "Ashritha" as "Ashita" in testing, and a wrong name
  means a failed identity match in Phase 2, so spelling and read-back default on. They're
  config because a retail or IT deployment may not want a read-back on every request.
- **Provider checks:** Limits the provider-neutral schema can't express (Aura speed 0.7-1.5, Flux
  model ids, Aura voice ids, sampling params on Claude models) are checked at load time, so a bad
  config fails before the first call instead of on a caller's first turn.

## D13. Turn-taking: Flux decides when a turn ends, words decide barge-in

Values live at the top of `apps/voice-runtime/src/voice_runtime/pipeline.py`.

| Setting | Value | Default | Why |
|---|---|---|---|
| Flux `eot_threshold` | 0.7 | 0.7 | Deepgram's recommended balance. Lower replies sooner but cuts off callers mid-thought ("my date of birth is... March 3rd"). Revisit with step 4 latency data. |
| Flux `eot_timeout_ms` | 3000 | 5000 | Hard cap on silence before Ava replies when Flux is unsure. 5 s of dead air on a phone sounds like a dropped call; under ~2.5 s risks cutting into a caller spelling a name letter by letter. |
| Barge-in while Ava speaks | 2+ words | any speech | Backchannels ("mm-hmm", "okay") during a read-back shouldn't stop her. "Wait, that's wrong" does. When Ava is silent, one word ("yes") still starts a turn. |
| User input during a tool call | muted | not muted | An interruption cancels the in-flight tool call; in Phase 2 that could leave a half-written booking. Calls are sub-second, so callers barely notice. |
| Eager end-of-turn | off | off | Would start the LLM on Flux's *predicted* end of turn and save roughly 150-300 ms, but costs an LLM call per prediction and could speculatively fire a booking tool on a turn the caller then continues. Revisit once tools are idempotent and we have step 4 numbers. |

- **No local VAD (Silero).** Flux does voice activity and end-of-turn detection server-side,
  on the same audio it transcribes, using both acoustics and meaning. A local VAD would make
  barge-in ~200 ms faster but triggers on coughs, line noise and backchannels, which on 8 kHz
  phone audio is the most common complaint about voice bots. Transcribed words are a sturdier
  barge-in signal.
- **Trade-off accepted:** a lone word said *while Ava is talking* ("no") is not a turn on its
  own. In practice callers say "no, it's..." (2+ words) or wait for "is that right?".
- Tests drive real frames through the user aggregator: backchannels don't interrupt, a
  correction does, a one-word answer to a question starts a turn.

## D14. What "time to first audio" measures

- **Decision:** Per turn, `TurnLatencyObserver` records `stt_final` (last final transcript
  before the LLM answers) → `llm_first_token` → `tts_first_byte` → `first_audio`
  (`BotStartedSpeakingFrame`, when audio starts leaving the pipeline). TTFA = first_audio −
  stt_final. Logged as one JSON line per turn and exported as
  `ringleader_turn_latency_seconds{stage="llm_ttft|tts_ttfb|ttfa"}`.
- **Not included:** the time Flux spends deciding the caller has finished (the end-of-turn
  wait, D13), and network/phone delay to the caller's ear. So the caller's real wait is TTFA
  plus roughly 200-600 ms. The number is the part this service controls, which is what we
  tune; it's labelled this way everywhere so it isn't mistaken for the full wait.
- **Alternatives:** Pipecat's `UserBotLatencyObserver`. It anchors on local VAD frames, which
  this pipeline doesn't produce (Flux does VAD server-side), so it never reports a turn here.
- **Edge cases:** an interrupted reply is dropped, not counted; the greeting isn't a turn;
  `tts_ttfb` includes TTS waiting for the first full sentence; a turn with a tool call counts
  the tool's time inside `llm_ttft` (first *speakable* token).
- **Logs:** JSON lines on stdout with `call_id` on every line (loguru `contextualize`) and
  `turn_id` on per-turn lines. Default level INFO, because Pipecat's DEBUG output includes
  transcripts and the system prompt, i.e. PHI.

## D15. Transcripts written once at call end; redaction is a marked stub

- **Decision:** The runtime collects caller/agent turns in memory (from the context aggregators'
  turn-stopped events) and writes `calls` + `transcript_turns` in one transaction after hang-up,
  from a worker thread. A failed write is logged and counted
  (`ringleader_errors_total{source="transcript_store"}`); the call is unaffected.
- **Alternatives:** Insert per turn during the call (survives a crash mid-call, but puts a
  database round trip next to the hot path and makes a DB outage a call problem).
- **Why:** For a demo the crash-mid-call loss is acceptable; latency and "the DB is down"
  isolation matter more. Revisit with a durable queue if transcripts become billing or
  compliance records.
- **Redaction:** `redact()` is a no-op hook called on every turn before insert; each row stores
  `redacted` so a later backfill can find raw text. Until it's real, only synthetic data and
  the developer's own test calls go through it.
- **Call ids** are UUIDv4 from the runtime (Python 3.13 has no `uuid7`), so a `calls` row,
  its turns and its log lines share one id.

## D16. Provider failure: fail fast, apologize, escalate, end the call

- **Decision:** The first STT/LLM/TTS error in a call (an `ErrorFrame` from that service, or the
  LLM's `on_completion_timeout`) makes Ava say "I'm sorry, I'm having trouble on my end." plus
  `escalation.handoff_message`, then ends the call (`EndFrame` drains the speech first). With
  `triggers.provider_failure: false` she says "Please call back in a few minutes." instead of
  promising a transfer. Later errors in the same call are ignored.
- **Timeouts:** the Anthropic client gets `latency_budget.provider_timeout_ms` (4 s) and
  `max_retries=0`. The SDK default is a 10-minute timeout with 2 retries; Pipecat's own
  `retry_timeout_secs` only applies with `retry_on_timeout=True`, and then retries *without* a
  timeout. A retry on a voice call is dead air the caller can't see the reason for, so one
  failure goes straight to the apology.
- **TTS outage:** TTS can't speak its own apology, so the message is pre-rendered once per
  process (Deepgram REST, ~2 s, at startup and off the call path) and played as raw audio. A
  call that starts before the clip exists only loses the apology if TTS itself then fails.
- **Not yet:** the transfer itself (Twilio, step 7), so for now the call ends after "please
  stay on the line"; STT/TTS *stalls* that raise no error (only the LLM has a timeout).
- **Verified live** with a deployment pointing at a nonexistent model: the 404 became the
  apology about 0.9 s after the caller's question, the call ended, the transcript was saved.
- **Dev gotcha found on the way:** Pipecat's dev runner calls `load_dotenv(override=True)` on
  import, so `.env` values silently override real environment variables. Our own server
  (step 7) won't use the runner.
