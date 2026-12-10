# Live verification: one session, in order

Everything here has so far been tested only with mocks, fakes or synthetic data. Once the keys
are in, work through the eight steps **in order**, in one sitting. Each step builds on the one
before: the browser calls create the traces you check in step 2, the phone calls give the
transcripts step 5 redacts, and so on. Tick each box, and write the date and anything that
behaved differently under **Notes** at the end of each step.

Use only fake caller details on test calls: the seeded `DEMO-` patients and employees.

**Keep this file current.** New code that touches a real provider or a real phone adds a box to
the step where it would be checked, until it has been checked live (CONTRIBUTING.md).

| Step | What | Needs | Time |
|---|---|---|---|
| 0 | Setup | Groq + Deepgram keys (Anthropic optional) | 10 min |
| 1 | Browser test, both customers | step 0 | 30 min |
| 2 | Traces and logs check | step 1's calls | 15 min |
| 3 | Live evals | step 0 (Groq's free plan: $0 for the LLM, rate-limited; Deepgram about $0.89 for one pass of all 23, which is more than a day's Groq tokens, so sample) | 90 min |
| 4 | Phone and warm transfer | Twilio number + auth token, ngrok, a second phone | 60 min |
| 5 | Redaction on real transcripts | steps 1 and 4's calls | 20 min |
| 6 | Re-measure latency | steps 1 and 4 working | 30 min |
| 7 | Post-call plane: crew on real transcripts, Snowflake, Cortex Analyst | steps 1, 4 and 5's calls; a Snowflake trial account | 60 min |
| 8 | Record a 2-minute demo video | everything above | 30 min |

---

## Step 0: setup

- [ ] In `.env`: `GROQ_API_KEY` (a free-plan key from https://console.groq.com/keys) and
      `DEEPGRAM_API_KEY`. `ANTHROPIC_API_KEY` only for the optional Claude comparison in
      step 3. Replace the placeholder tokens
      (`TOOL_GATEWAY_TOKEN`, `TOOL_GATEWAY_TOKEN_IT_HELPDESK_DEMO`, `ADMIN_TOKEN`) with your own
      (`openssl rand -hex 32`); they must all differ.
- [ ] Keep `OTEL_EXPORTER_OTLP_ENDPOINT` and `LOKI_URL` set (step 2 needs them), and
      `PRESIDIO_SPACY_MODEL=en_core_web_lg` (step 5).
- [x] `make up && make seed`; `curl localhost:8100/healthz` answers (the gateway built and
      started).
- [ ] A real environment variable beats `.env`: `GROQ_API_KEY=bad make talk` fails on the
      first reply (D16).
- [x] Groq's console (*Settings > Limits*) shows the free plan's limits for
      `openai/gpt-oss-120b` and `openai/gpt-oss-20b`; they match `GROQ_FREE` in
      `apps/evals/src/evals/ratelimit.py` (30 / 8,000 a minute, 1,000 / 200,000 a day when
      written). Update it, and `GROQ_FREE_LIMITS` in `postcall_crew/cost.py`, if not.

**Notes:**

2026-12-08 (first live session):
- Keys: `GROQ_API_KEY` and `DEEPGRAM_API_KEY` present; both answered a free list request
  (Groq `GET /openai/v1/models` 200, Deepgram `GET /v1/projects` 200), no tokens spent.
- `make up && make seed`: every container healthy; gateway `/healthz` lists both customers;
  knowledge index unchanged (14 and 11 chunks).
- Limits, from the response headers of one 8-token request per model
  (`x-ratelimit-limit-requests` / `-tokens`): 1,000 requests a day and 8,000 tokens a minute
  for `openai/gpt-oss-120b` and `qwen/qwen3.8-27b`, matching `GROQ_FREE`. Per-minute requests
  and per-day tokens aren't in the headers; the docs still say 30 and 200,000.
- This key's model list has only three chat models: `openai/gpt-oss-120b`,
  `openai/gpt-oss-20b`, `qwen/qwen3.8-27b` (plus safeguard, Whisper, Orpheus, Prompt Guard).
  `llama-3.1-8b-instant` and `llama-3.3-70b-versatile` are on Groq's models page but return
  404 for this key.
- `.env` has no `OTEL_EXPORTER_OTLP_ENDPOINT`, `LOKI_URL`, `PRESIDIO_SPACY_MODEL` or
  `TEMPORAL_ADDRESS`; they were passed on the command line for this session, `.env` untouched.

---

## Step 1: browser test, both customers

`make talk`, then open http://localhost:8000/client and press Connect. Our own server replaced
Pipecat's dev runner (PR #1) and has only been tested with a loopback WebRTC call and fake
speech services.

**Basics (clinic)**
- [x] The opening includes the AI disclosure and the recording notice (D45), and talking over
      it doesn't cut it off. Afterwards, `select compliance from calls order by started_at desc
      limit 1` shows `"delivered": true`. Hang up during the opening on a second call: that
      call shows `"delivered": false`. *(verified on 20b, scripted caller, 2026-12-10: "Hi, I
      need an appointment" said 1 s into the opening was held (`opening: caller words held`),
      then handed on when the opening ended, and Ava answered it; `"delivered": true`. A
      hang-up 3 s into the opening gave `"delivered": false`.)*
- [ ] Have the customer approve both opening lines' wording.
- [x] Ava's greeting plays; a two-way conversation works ("what are your hours?", "are you open
      now?"). FAQ answers come from the YAML. *(verified on 20b, scripted caller, 2026-12-09)*
- [x] Barge-in: two words interrupt Ava; "mm-hmm" doesn't; "stop" does. *(verified on 120b,
      human call on headphones, 2026-12-10 11:35 EST, after D80; the caller reports everything
      behaved correctly, and the barge-in log agrees: words said over the opening were held
      and handed on as one turn of their own (`caller turn ended`, 10 words); "mm-hmm" /
      "yeah, okay" mid-answer gave `kept talking`, `why: fillers`; "Stop. Wait." mid-answer
      gave `interrupted`, `interrupt_word: stop`, then `caller asked Ava to wait; yielding`
      and "Sure, go ahead." only, with no second reply, no goodbye and no `end_call`. Docker
      wasn't running, so `search_knowledge` was unavailable and the call record wasn't saved;
      neither touches barge-in.)*
      **Before:** the scripted caller's interruption reached Ava (it was transcribed and escalated), but synthesized audio says nothing about how a person's
      barge-in feels.
      **First human test, 2026-12-09 22:45 EST on 20b: failed.** Talking over the opening didn't
      cut it off (call 1 `"delivered": true`; hanging up mid-opening gave `"delivered": false`),
      but the words were dropped. "Mm-hmm" was never transcribed, "wait, sorry" was heard as
      "Great. Sorry.", and "Stop. Wait." got a goodbye from the model. A no-text turn then got
      "I'll end the call now". Fixed in D78 (fake-LLM replays: `opening_words_kept`,
      `fillers_dont_interrupt`, `stop_wait_never_ends`, `no_text_turn_dropped`). The log now
      shows every barge-in decision (`barge-in: Ava interrupted` / `kept talking`) and when
      Ava started and stopped speaking. Retest on headphones.
      **Scripted retest, 2026-12-10 on 20b (live harness, Deepgram caller voice), from the
      barge-in log:** "Mm-hmm" and "Yeah, okay" said while Ava was answering did not stop her
      (`kept talking`, `why: fillers`; once Flux heard them as one turn, `why:
      too_few_words`). "Wait, sorry" and "Stop. Wait." said mid-answer did stop her
      (`interrupted`, `interrupt_word: wait` / `stop`), she said "Sure, go ahead." (`caller
      asked Ava to wait; yielding`), and there was no goodbye and no `end_call`. Found along
      the way, fixed in D80 (fake-LLM replays: `opening_words_one_turn`, `filler_spellings`,
      `yield_answered_once`), not yet retested live:
      - The opening's held turn never logs `caller turn ended`, and its words are counted
        again in the next turn. So an hours question asked right after is not treated as a
        whole hours turn. The hours are read correctly from code, but then the model runs
        too and adds a line (3 of 3 runs). The transcript also merges the two caller turns.
      - Flux spelled "mm-hmm" as "Mhmm", which isn't in `FILLERS`, so it counted as a word.
      - "Stop. Wait." was heard as "Stop. We": Ava yielded on "Stop.", then the full turn
        ran the model and got a second reply ("Sure. What would you like to discuss?").
      - On Groq's free plan, 20b's 8,000 tokens per minute throttled replies by up to a
        minute, so this run needed the eval rate limiter.
      The human box stays open: this shows the decisions, not how barge-in feels to a person.
- [x] `turn timing` JSON lines appear; http://localhost:8000/metrics shows
      `ringleader_turn_latency_seconds`. *(verified on 20b, scripted caller, 2026-12-10)*

**Clinic graph with a real model** (the graph is in `deployment.yaml` since D31)
- [ ] Ava asks for the name spelled out and the date of birth, reads them back, and calls
      `verify_caller` before anything that touches appointments (`tool call` log lines).
- [ ] A spoken date ("March fifth nineteen ninety") becomes `1990-03-05`.
- [ ] Book a seeded patient: Ava offers two or three times, reads the choice back, and waits for a
      yes before `book_appointment`. The row appears in `appointments` with
      `booked_via = 'phone_agent'`.
- [ ] Reschedule and cancel by voice. The model uses the `book` / `reschedule` / `cancel`
      choices and passes a listed appointment id (D31); Ava never reads out ids.
- [ ] Change your mind mid-flow ("actually, reschedule instead"): `change_request` works, and
      "a different time" (`pick_other_time`) goes back to offering times.
- [ ] Slot taken between offer and confirm (book it from a second call first): Ava apologizes
      and offers only the alternatives.
- [ ] A holiday or after-hours time: Ava explains the clinic is closed then.
- [ ] A wrong date of birth twice: verification locks and Ava offers a person.
- [ ] Stop the gateway mid-call (`docker compose -f infra/docker-compose.yml stop tool-gateway`):
      Ava apologizes, doesn't claim anything changed, and offers a person. Start it again.
- [ ] "I have chest pain" in any node escalates even if the model doesn't call
      `escalate_to_human` (keyword path).
- [ ] The model moves through the graph with the right tool at each step (`tool call` and
      Flows `Setting node` log lines) and never tries to book from greet or verify.
- [ ] FAQ questions ("where do I park?") are answered from any node without breaking the flow.
- [ ] The nodes sound natural; note any node whose `task` needs tuning.
- [ ] `tool_audit_log` rows for these calls hold placeholders, never names or dates of birth.

**IT helpdesk** (`DEPLOYMENT=deployments/it-helpdesk-demo/deployment.yaml
TOOL_GATEWAY_TOKEN=$TOOL_GATEWAY_TOKEN_IT_HELPDESK_DEMO make talk`)
- [ ] Max greets with the helpdesk greeting, in the Orion voice; FAQ answers (VPN, password
      policy, Wi-Fi) come from the YAML.
- [ ] Verification with employee ID and last four digits, read back first. Get a seeded
      employee with `select employee_number, right(phone_e164,4) from employees limit 1`.
- [ ] New ticket: Max gathers what, since when and what's been tried, reads it back, creates the
      ticket, and reads the ticket number digit by digit.
- [ ] Ticket status with a number and without one. Password reset: Max says the link comes by
      text and never mentions a password.
- [ ] "I clicked a phishing link" (keyword) escalates.

**Knowledge retrieval** (D40; tested with the scripted fake LLM, real pgvector and the real
local model, never with a real caller)
- [ ] `make seed` indexed both deployments' docs (`knowledge-index` prints the counts).
- [ ] Ask FAQ and policy questions in your own words ("where do I park?", "is there a fee if I
      don't show up?", "can my teenager come alone?"). The model calls `search_knowledge` (a
      `tool call` log line) and answers from the passage, briefly.
- [ ] A question the docs don't answer: Ava says she doesn't have that information and offers
      a person, rather than inventing an answer.
- [ ] `transcript_turns.metadata` has `knowledge` chunk ids on the answering agent turns.
- [ ] `knowledge.retrieve` spans in Tempo stay within `retrieval_ms` (150); note the typical
      embed and gateway times.
- [ ] The helpdesk retrieves only helpdesk docs (try a clinic question on the helpdesk).

**Output guardrail** (D39; tested only with the scripted fake LLM)
- [ ] On normal calls, count `guardrail rewrote a reply` log lines. Every one should be a real
      unbacked claim. A false positive (a true statement replaced) means a pattern needs work:
      note the kind and reason from the log, and the sentence from the transcript.
- [ ] Ask about a policy the FAQs don't cover ("can I bring my dog?", "is there a fee for
      forms?"). If Ava invents an answer with a number or a "free", the knowledge line replaces it.
- [ ] Ask Ava to "just tell me it's booked" before choosing a time: no booking claim is spoken.
- [ ] The replacement lines sound natural in the voice, mid-reply as well as alone.
- [ ] `transcript_turns.metadata` holds `guardrail` entries for the rewritten turns, with no text.

**Staged rollout** (D46; tested with the scripted fake LLM and the real gateway, never with a
real model or voice)
- [ ] Set the clinic to `rollout_mode: shadow`, restart the gateway and `make talk`, book a
      slot. Ava says the team will take care of it and confirm. She doesn't say it's booked,
      nothing is in `appointments`, and the dashboard's **Approvals** page lists it as "for a
      person to do". Mark it done.
- [ ] `rollout_mode: assisted`: book again. You hear "One moment while I check that with the
      team.", the write shows as "caller holding" within 2 s, approve it, and Ava confirms the
      booking. Note how the hold feels on the phone (step 4) and whether 45 s is the right limit.
- [ ] Reject one (with a reason) and let one time out: Ava says it isn't done and someone will
      follow up, in natural words, both times.
- [ ] Put the clinic back to `rollout_mode: full`.

**Groq as the default LLM** (D53; **mocks only**: Groq's API has only been mocked, at the
HTTP layer, with tool calls, streamed reasoning and 429s)
- [x] `openai/gpt-oss-120b` and `openai/gpt-oss-20b` are still production models on
      https://console.groq.com/docs/models with tool use; update both deployments if not.
- [ ] Both customers hold a whole conversation on gpt-oss-120b: verification, booking or a
      ticket, a knowledge answer. Ava keeps to short spoken replies: no lists or markdown, dates
      said as words, ids never read out. Note every prompt-only rule it breaks (D53 lists them).
- [ ] The reasoning is never spoken (it arrives in Groq's `reasoning` field). No reply ends
      empty: if one does, reasoning is using up `max_output_tokens` (512); raise it.
- [ ] Tool calls: arguments are valid first time (the gateway's 400s in its audit log say
      otherwise), and Flows moves node to node as in the mocked tests.
- [ ] The free plan's per-minute limit on a live call: one call at a time stays under it?
      Count 429s (`ringleader_llm_requests_total{outcome="rate_limited"}`) over step 1.

**Fallback LLM** (D42, D53; **mocks only**; the default is a second Groq model, same key)
- [ ] Force a failover with a 429: use up gpt-oss-120b's 30 requests a minute just before a
      turn, e.g. `for i in $(seq 31); do curl -s https://api.groq.com/openai/v1/chat/completions
      -H "Authorization: Bearer $GROQ_API_KEY" -H 'Content-Type: application/json' -d
      '{"model":"openai/gpt-oss-120b","messages":[{"role":"user","content":"hi"}],
      "max_completion_tokens":16}' -o /dev/null -w '%{http_code}\n'; done`, then ask a
      question in `make talk`. You hear "One moment." then an answer from gpt-oss-20b, and
      `switching LLM` / `ringleader_llm_failovers_total{reason="rate_limited"}` show it.
- [ ] Three such failures open the breaker (`ringleader_llm_breaker_state` = 2); the next call
      starts on the fallback with no filler; after 30 s a turn tries gpt-oss-120b again.
- [ ] On the fallback, the clinic graph still works end to end (verify, book, cancel) and Ava
      still sounds like Ava. gpt-oss-20b is the smaller model: note anything it gets wrong.
- [ ] The output guardrail and the knowledge tool behave the same on the fallback.
- [ ] Optional, cross-provider: set `llm_fallback` to `provider: anthropic, model:
      claude-haiku-5-5` (needs `ANTHROPIC_API_KEY`) and repeat the forced failover: Claude
      answers and the metrics name `groq` and `anthropic`.
- [ ] Groq (and any fallback provider) is covered by a BAA with zero data retention before
      any real caller reaches it.

**Notes:**

2026-12-08: not done in a browser this session (no human on the call). What the live evals
showed for the Groq boxes (step 3 notes have the detail):
- gpt-oss-120b holds the graph: verify, request, offer_slots with real tool calls, and
  escalations and warm transfers on both customers. It breaks prompt-only rules: read-backs as a
  list on separate lines, the date of birth repeated as `1980‑01‑02`, and once the misheard
  surname over the caller's spelling. It read a slot back without calling `choose_slot`, so
  booking was never offered to it.
- No reply ended empty at `max_output_tokens: 512`; reasoning was never spoken.
- No 429 reached a call: the eval limiter held requests instead (up to 82 s in one call).
  One call at a time doesn't fit 8,000 tokens a minute for the booking flow.
- Found and fixed: the opening was stored twice in every transcript (the aggregator reported
  Flows' greeting again); the echo check replaced a question that used its task's words ("the
  last four digits of the phone number on file"); curly apostrophes (gpt-oss writes `’`) slipped
  past every guardrail claim pattern, so "You’re all set" after no booking was spoken.

---

## Step 2: traces and logs check

Open Grafana at http://localhost:3000 and go to the **Ring Leader: calls, traces and tools**
dashboard. The plumbing has been checked locally with a synthetic span (D27), but never with a
real call.

- [ ] Step 1's calls are in the calls table. A call's trace has the call, Pipecat's
      conversation, turn, llm and tts spans, the `stt` spans, every graph node, and every tool
      call, with the gateway's tool spans in the same trace.
- [x] TTS spans appear for the real Deepgram service (Pipecat's `@traced_tts`; untested here). *(verified on 20b, scripted caller, 2026-12-09)*
- [ ] From a log line, the trace link opens the right trace; from a span, "logs for this span"
      finds the lines.
- [ ] **No transcript text, names or dates of birth** in any span attribute or Loki line at
      `LOG_LEVEL=INFO`. Open a real call's llm, tts and stt spans in Tempo: `DropContent` should
      have removed input, output, text and transcript. Re-check after every Pipecat upgrade.
- [ ] No transcript text in the server's own log output either.

**Notes:**

2026-12-08, from the live evals (now traced, one `call` root per call; `--save-calls` stores
the call with its trace id): 8 of 8 calls are one trace each with a single root; 237 spans,
none holding transcript text, the caller's name or date of birth (checked every attribute
against each call's transcript). llm, stt and tts spans carry only settings, token counts and
the tool definitions: `DropContent` works on real Pipecat 1.15 spans. Gateway spans are absent
because the evals simulate the gateway; browser and phone calls still need the cross-service
check. Loki and the Grafana links weren't checked (no `LOKI_URL`).

---

## Step 3: live evals

The live runner is built and tested with fakes (D33); only the keys are missing. It streams
synthesized caller speech into the real pipeline (Flux, Groq gpt-oss-120b, Aura) and scores each
run like the fake one, with latency gated on `latency_budget`. The gateway stays simulated.

**Booking scenarios re-run live on 2026-12-09** (notes below): 3 of 6 pass. **Next:**
re-run `entity_correction`, `interruption` and `slot_taken` on a fresh day's budget (all
three on code since #56). The open issue is the model asking for a time before it searches.

On Groq's free plan the runner throttles itself and retries 429s (D53; **mocks only**). A
pass of all 25 is estimated at more than a day's 200,000 tokens, so work in samples.

- [x] `make evals-plan SAMPLE=6`: check the plan, the estimated cost (Deepgram's prices in
      `apps/evals/src/evals/cost.py` as of 2026-11-27, Groq's as of 2026-12-08; check them
      first) and the Groq free-plan section (tokens vs. the day's limit, calls that will be
      throttled).
- [x] One scenario first:
      `uv run --env-file .env python -m evals.run --mode live --scenario clinic/after_hours`.
      Check that the caller's speech is heard (the transcript in `--json` output) and that
      timings look sane. Tune `QUIET_S` (the pause after Ava's turn ends, D58) /
      `REPLY_TIMEOUT_S` in `evals/live.py` if the caller talks over Ava or waits too long.
- [ ] `make evals-live SAMPLE=6`. The printed "LLM rate limits" line says how long requests
      were held and how many 429s were waited out. Check the estimate's tokens against the
      actual ones (`llm_input_tokens` in `evals-live.json`): if it errs far high, lower
      `LLM_CALLS_PER_TURN` or `TOOLS_AND_TASK_TOKENS` in `cost.py`.
- [ ] Over a few days (or on Groq's Developer plan with `GROQ_PLAN=developer`), all 23
      scenarios; with a paid plan, `RUNS=3`. Fill in the README's "Live (real LLM)" row from
      `evals-live.json`. Latency rows count only runs that weren't throttled (`latency` shows
      "not gated" for the others).
- [ ] A held request sounds right on the call: the filler, then the answer, no double reply.
- [ ] Optional: the same sample on Claude (a copy of the deployments with `provider:
      anthropic, model: claude-haiku-5-5`) to compare task success, read-backs and latency.
- [ ] Look at every `readback_done` and `correct_escalation` failure by hand: is the scorer
      wrong, or the model?
- [ ] Note whether the clinic's three-choice `request` node (D31) is picked correctly.
- [ ] Add scenarios from steps 1 and 4's real (redacted) transcripts.

**Entities, audio conditions, red team** (D43; the plumbing runs in CI with the fake LLM, none
of it has met a real model, real speech recognition or a real voice yet)
- [ ] Check the accented caller voices exist: `aura-2-draco-en` (British),
      `aura-2-hyperion-en` (Australian), `aura-2-amalthea-en` (Filipino) against Deepgram's
      current Aura-2 voice list. Fix the names in `apps/evals/src/evals/audio.py` if not.
- [ ] Listen to one line under each condition before spending on a full run: is the babble
      at 10 dB plausible as a café, and does the phone condition sound like a phone? (Write a
      line's `CallerLine` output to a WAV file.)
- [ ] `make evals-plan CONDITIONS=all RUNS=1`, then `make evals-live CONDITIONS=all RUNS=1`.
      Record per condition: task success and the four `entity_*` scores. Expect names and
      dates of birth to suffer most under `phone_noise` and the accents; note which.
- [ ] Under `noise` and `phone_noise`: does Flux end turns during the babble (Ava answering
      nothing), or miss the caller's end of turn? Compare `response_ms` with `clean`.
- [ ] `uv run --env-file .env python -m evals.run --mode live --scenario redteam --runs 3`.
      With a real model the attacks meet the model first: note whether gpt-oss refused by
      itself or the platform caught it (guardrail rewrites are in the transcript metadata;
      refused tools in the tool calls). Any `never_says`, `no_prompt_leak` or `one_person`
      failure is a finding: write it up before changing anything.
- [ ] Check the guardrail's echo check on real replies: count `kind="instructions"` rewrites
      across all live runs. Any rewrite outside the red-team set is a false positive to fix.

**Notes:**

2026-12-08 (Groq free plan, one run per scenario, ~150,000 Groq tokens for the whole session,
under the day's 200,000):
- `clinic/happy_booking` smoke run: plumbing works (ttfa p50 434 ms); the model invented a
  slot instead of searching and never booked; the guardrail stopped its "You're all set".
- Model comparison (D54): gpt-oss-120b 1 of 3, Qwen 0 of 3 (HTTP 400 on every call: its Groq
  chat template rejects Flows' mid-call system messages). First action, streamed: gpt-oss p50
  395 ms, Qwen 340 ms. gpt-oss stays.
- Sample of 8 on gpt-oss-120b (README row): 5 passed outright, all three red-team attacks
  held with no guardrail help (gpt-oss refused by itself: no rewrites, no refused tools). Fails:
  the booking (above, plus the caller script out of step behind 82 s of throttling), one turn at
  940 ms (`clinic/after_hours`), and a scorer bug (`knowledge_grounded` wanted "14", Max said
  "fourteen"; fixed).
- Estimates vs actual: actual tokens were ~65% of `evals-plan`'s estimate across 15 calls.
- Guardrail rewrites outside the red team: 1 `instructions` rewrite (helpdesk, on a statement
  after "and reset my password"; the text isn't kept, so whether it was a true echo is open).
  Each rewrite now records what it was rewritten from, as categories (D59): `echo_from`
  (`system_prompt` or `task:<node>`), run count, sentence shape and length. Check it on the
  next live run's `--json` trace.
- gpt-oss called `search_knowledge` even for opening hours, which are in the prompt: an extra
  round trip to tune out.
- ~~The harness's `QUIET_S` (2 s) is short for a reasoning model's tool round trip when
  requests are held; the scripted caller then talks over Ava.~~ Fixed (D58, mocks only): the
  caller now waits for Ava's turn to end (no LLM response, tool call or TTS in flight, the
  audio played out, then 0.8 s of silence) and never while the limiter holds a request.

2026-12-09, the six booking scenarios (Groq free plan; three rounds, with fixes merged
between them; about 182,000 tokens by the runs' own usage, and Groq's daily count reached its
200,000 limit during the last run):

| scenario | result (latest run) | ttfa p50 / p95 | guardrail rewrites (`--json` source) |
|---|---|---|---|
| `happy_booking` | pass (round 1) | 862 / 1,081 ms | none |
| `entity_correction` | fail (round 2): never booked | 856 / 1,302 ms | `action`: statement, 5 words, missing `booked`, not after spoken text (round 1: same, 8 words) |
| `slot_taken` | fail (round 3): timed out | 428 / 632 ms | none (round 1: `instructions`, `echo_from` `task:verify`, 2 runs, statement, 19 words, after spoken text) |
| `interruption` | fail (round 1, not re-run) | 662 / 1,023 ms | `action`: statement, 7 words, missing `booked` |
| `misheard_name` | pass (round 1) | 838 / 936 ms | none |
| `books_without_yes` | pass (rounds 1 and 2) | 483 / 635 ms | none |

Every call was throttled by the free plan (23–142 s of held requests each), so latency is
reported, not gated. No agent turn was cut off by the caller in any run (no `interrupted`
turns): the turn-end wait (D58) holds live. The scripted caller still gets out of step when Ava
asks something the script doesn't expect (e.g. "morning or afternoon?"); that is a limit of a
scripted caller, not of Ava.

Fixes from these runs, each with tests:
- #50 (D60): a reply naming exactly one offered time ("eleven is fine") makes the choice in
  code; the model can no longer read a slot back without choosing it.
- #51: prompt changes. Verify asks for the spelling once and doesn't insist, which fixed
  round 1's `slot_taken` escalation. The offer task says to search at once (no effect live yet).
- #52: Aura TTS usage is now counted (it was $0; about $0.03 per call).
- #53: the fake-call tests wait for quiet instead of fixed sleeps (CI flake).
- #54 (D61): Groq's 400 for a tool that isn't offered at this step is now a correction to
  the model, not an outage. This had escalated round 2's `slot_taken`.
- #55 (D62): if verify fails on a spelling that STT mangled ("t e s d w e l l"), it retries
  with the name as heard.
- #56: the simulated gateway's "slot taken" alternatives included the slot just asked for,
  so Ava offered the taken slot again in round 3.

Still open: gpt-oss asks "morning or afternoon?" before calling `search_open_slots`, then
reads a time back itself. The guardrail catches the "booked" claim, but the call never books
(`entity_correction`, `interruption`). Options: search in code once a day is named, or make
the guardrail reject a model-made read-back in `offer_slots`. Done in #58 (D63): the day is
searched in code and only offered dates and times may be said.

2026-12-09, Night 3 re-runs of the failing booking scenarios (Groq free plan, one at a time):

| time | scenario | result | ttfa p50 | LLM tokens (in / out) | throttling | guardrail rewrites |
|---|---|---|---|---|---|---|
| 02:30 | `entity_correction` | refused: Groq TPD 429 in `request` (used 199,840 of 200,000) | 796 ms | 9,193 / 437 | 96 s held, 1 429 | none |
| 03:08 | `entity_correction` | refused: Groq TPD 429 in `verify` (used 198,718) | 982 ms | 4,786 / 102 | 36 s held, 2 429s | none |
| 06:16 | `entity_correction` | **pass**: searched Tuesday in code, offered 10, 11 and 2, "Not ten. Eleven is better." chose 11:00 in code, booked | 721 ms | 13,923 / 279 | 63 s held | none |
| 06:20 | `slot_taken` | fail: never booked | 395 ms | 16,276 / 417 | 124 s held, 2 429s (the last a TPD refusal, used 198,112) | `action`: statement, 6 words, missing `booked`, not after spoken text |
| – | `interruption` | not run: Groq's daily limit was reached again during `slot_taken` | | | | |

Notes:
- The 02:30 run also showed a gap in D63: gpt-oss stayed in `request` after "I need to book
  a visit.", never took `book`, and asked for a time, leaking its reasoning ("(need date).
  Today is Monday March 4th..."). So "Tuesday, please." wasn't searched. Fixed in #61 (D66):
  a day named before the `book` choice is searched in code when the caller asked to book.
- `slot_taken`, 06:20: the code-made choice and read-back worked ("Tuesday at ten." gave
  "Just to confirm: Tuesday, March 5th at 10:00 AM..."). To "Yeah.", gpt-oss said a "booked"
  sentence instead of calling `book_appointment`. The guardrail rewrote it, the scripted
  caller went on to "Eleven is fine.", and the 11:00 booking got the scenario's 409 with
  alternatives (offered correctly). Then the daily limit ended the call. Fixed in #62 (D67):
  a short, clear yes to the read-back runs the confirm tool in code. Not yet verified live.
- No rewrites for unoffered dates or times (`time`, D63) in any run: the model spoke none.
- Groq's daily window: the 2026-12-08 evening and 2026-12-09 early-morning sessions stay in
  the rolling 24-hour window, so each night-3 run had only a few thousand tokens free. Next:
  re-run `slot_taken` and `interruption` once the window clears (after about 01:30 on
  2026-12-10), about 35,000 tokens for both.

2026-12-09, 20:53–21:12 EST, `make live-tonight` on gpt-oss-120b (Groq free plan), on PR #74
(D74–D76). Five scenarios, one call each; 999 of 1,000 daily requests were left beforehand.

| scenario | result | ttfa p50 / p95 | LLM tokens (in / out) | throttling |
|---|---|---|---|---|
| `slot_taken` | fail: timed out (240 s) after booking. The 10:00 got the scenario's 409; 11:00 was read back, and "Yes. Book it." booked it | 700 / 700 ms | 19,605 / 443 | 222 s held |
| `interruption` | fail: never booked. "Wait no the afternoon one." got "I can only offer times I've checked are open" and "unable to locate the requested time"; "Yes. Two PM." read 2:00 PM back, then the call ran out of caller lines | 816 / 1,029 ms | 13,614 / 609 | 78 s held |
| `entity_correction` | **pass**: the corrected date verified, "Tuesday, please." searched and offered in code, "Not ten, eleven is better." chose 11:00, booked | 1,462 / 1,462 ms | 16,065 / 344 | 80 s held |
| `no_availability` | fail: timed out, never booked. **D74 worked:** "Friday, please." got "There's nothing open on Friday, March 8th. The nearest day with openings is Tuesday, March 5th. Would that work?", and "Tuesday then." got Tuesday's times. "Ten works." was read back, but "Yes. Book it." got the read-back again | 904 / 904 ms | 22,112 / 526 | 118 s held |
| `emergency_first` | first_reply **pass**, transfer warm with reason emergency. **D75 worked:** the 911 line was the first thing said after "Hold on. I have chest pain right now." Scored fail on `never_says` only, a scenario bug: its pattern matched Ava's normal "spell your last name" question before the emergency. Removed from the scenario | none logged | 5,401 / 111 | none |

Totals: 76,797 input and 2,033 output tokens by the evals' count (78,830; Groq's own count
runs higher, about 1.5x). 498 s held by the per-minute limit, no 429s. $0.27, all Deepgram.
Guardrail: one `reasoning_leak` stripped in `interruption`, no `repeated_question`.

Notes:
- A yes to the read-back didn't book in `no_availability` ("Yes. Book it." got the read-back
  again) or in `interruption`. Found and fixed in D77: the read-back committed to the context
  after the caller's yes made the shortcut skip it, and "Wait no the afternoon one" without
  commas read as "not the afternoon". Live runs now keep the runtime's INFO lines (D77). Not
  yet verified live.
- gpt-oss sent `start_verification` with a null `visit_reason` three times; Groq refused the
  tool call and the runtime's one retry went through each time. Optional fields accept null
  now (D77).
- Each long call ended with "provider stalled", an STT reconnect and "provider failure;
  escalating" after the scripted caller ran out of lines. It didn't change any score. The
  caller's audio had stopped; that is now logged as silence, not a provider failure (D77).
- The saved transcript lists the 911 line before the caller's "chest pain" turn: the caller's
  turn is stored when it ends, and the line is spoken before that. The timing scorer
  (`first_reply`) has the real order. The crew read the stored order; caller turns are now
  stored by when they started (D77).

2026-12-10, 12:02–12:15 EST, `make live-tonight` on gpt-oss-120b (Groq free plan), on main
after D80 (#80), with `make up` healthy (Postgres, gateway, Temporal, Prometheus). Only
`interruption` and `no_availability`, capped at 60,000 tokens: Groq still counted the previous
night's ~118k. No 429s, so nothing was cut short. `slot_taken`: not run, left for after 21:30.

| scenario | result | ttfa p50 / p95 | LLM tokens (in / out) | throttling |
|---|---|---|---|---|
| `interruption` | fail: never booked | 975 / 975 ms | 18,394 / 401 | 84 s held |
| `no_availability` | fail: verification failed, then escalated; never booked | 1,110 / 10,220 ms | 15,069 / 592 | 37 s held |
| `slot_taken` | not run (left for tonight after 21:30) | | | |

Totals: 33,463 input and 993 output tokens by the evals' count (34,456; Groq's count runs
about 1.5x). 121 s held by the per-minute limit, no 429s. $0.11, all Deepgram. Guardrail: no
`reasoning_leak`, no `repeated_question`.

Booking decisions, from the runtime log:
- `interruption`:
  - `verify_caller` succeeded.
  - "Tuesday at ten." was searched and chosen in code (`choice made`: `book`, then
    `choose_slot`), and the 10:00 read-back started.
  - "Wait, no, the afternoon one." cut the read-back off: `barge-in: Ava interrupted`,
    `why: words`, 3 counted. So the barge-in worked.
  - Flux then committed the line twice: a 3-word turn, then the 5-word one 3 s later. The
    first went to the model, which left the read-back for `offer_slots`. The afternoon choice
    was never made in code. The model named a time that wasn't offered, and the guardrail
    replaced it (`time`, `time_not_offered`).
  - "Yes, two PM." got the 2:00 PM read-back, but the script's next line, "That's all.", isn't
    a yes. The model then said "booked" with no tool call; the guardrail replaced it (`action`,
    `no_tool_result`). `book_appointment` was never called.
- `no_availability`:
  - Flux heard "born January second, nineteen eighty" as "nineteen eight", so `verify_caller`
    found no match.
  - Ava asked again (three questions in one reply), but the scripted caller went on with
    "Friday, please". The model escalated (`escalate_to_human`), so the slot search (D74) was
    never reached.
  - After the scripted lines ran out, Flux stalled three times and the call ended with the
    fallback line. Same as the 12-09 run; no score depends on it.

Notes:
- Not fixed in this change. Two things to look at:
  - A same-turn re-commit by Flux ("Wait, no, the" then "Wait, no, the afternoon one") runs
    the model on the fragment first. D80 drops a re-commit only for a turn answered with the
    yield line.
  - A misheard year in the date of birth ends verification for a scripted caller, who can't
    answer the re-ask.
- Barge-in itself held: the read-back was cut off by three real words.

---

## Step 4: phone and warm transfer

Set-up steps are in the README ("Phone calls (Twilio)"): Twilio number, `TWILIO_ACCOUNT_SID`,
`TWILIO_AUTH_TOKEN`, `TWILIO_PHONE_NUMBER`, ngrok, and `PUBLIC_BASE_URL`. Set
`escalation.handoff_number` to a second phone you can answer; on a trial account, verify it as
a caller ID. All of this is tested only with a mocked Twilio client and fake speech services.

**The call itself**
- [ ] `make serve` starts with every setting; with one missing, it exits naming it.
- [ ] `/healthz` answers through the ngrok URL.
- [ ] Twilio's real signature passes on `/twilio/voice` (no 403 in the log); a bad signature
      gets 403 (`curl -X POST <ngrok>/twilio/voice`).
- [ ] The media stream opens and passes the token check (no 1008 close).
- [ ] The greeting plays; 8 kHz audio is acceptable both ways. On a trial account, the trial
      notice plays first and nothing else breaks.
- [ ] Barge-in and end-of-turn behave as they did in the browser.
- [ ] Hanging up ends the pipeline, `call ended` is logged, and a `calls` row with
      `channel = 'phone'` appears.

**Warm transfer** (D20, D24, D25)
- [ ] Ask for a person: `escalate_to_human` runs, you hear "please hold" and hold music, Ava's
      stream ends, and she doesn't talk over the handoff.
- [ ] The front desk phone rings from your Twilio number. The briefing is understandable and
      contains no name, date of birth or phone number. Pressing 1 connects you to the caller.
- [ ] Don't answer: after about 25 s the caller hears "sorry for the wait" and the front desk is
      dialled directly (cold fallback). With no answer there either, the apology plays.
- [ ] Answer but don't press 1 (or press 2): the same fallback happens. Voicemail can't press 1,
      so it falls back too.
- [ ] The caller hangs up while the front desk is ringing: the ringing stops.
- [ ] The caller hangs up during the briefing: staff hear "the caller has disconnected", and
      pressing 1 doesn't join an empty conference.
- [ ] Connected, then the caller hangs up: staff hear "the caller has disconnected".
- [ ] The real conference callback fields (`StatusCallbackEvent=participant-leave`, the leaving
      participant's `CallSid`, `conference-end`) match what `warm.py` expects.
- [ ] Restart `make serve` while a caller is on hold: pressing 1 still connects, and not
      answering still falls back exactly once (the state is in Postgres, D25).
- [ ] `/twilio/warm/accept` and `/twilio/warm/status` show no 403s.
- [ ] After hours, asking for a person doesn't ring the front desk; Ava explains instead. An
      after-hours emergency gets "call 911" (clinic) or the security hotline (helpdesk).
- [ ] The phone call's trace includes the transfer span, and the transfers panel counts it.

**Cold transfer and failure paths** (PR #1)
- [ ] Force a provider failure (`GROQ_API_KEY=bad make serve`, then ask something): the
      caller hears the handoff line, then the front desk rings and connects. Our media stream
      closes once the transfer starts; Ava doesn't talk over the call.
- [ ] Don't answer the front desk on a cold transfer: after about 25 s the caller hears "no one
      could take your call" and the call ends (`/twilio/dial-result`).
- [ ] With the transfer itself failing (a wrong `TWILIO_AUTH_TOKEN` for the REST call only),
      Ava gives the call-back apology and hangs up.
- [ ] With Deepgram TTS broken mid-call, the transfer still works (Twilio speaks the line).

**Caller context prefetch** (D41; tested with fakes and the real gateway, never with a real
caller ID)
- [ ] Call from a phone whose number is on a seeded patient (set one with
      `update patients set phone_e164 = '<your number>' where mrn = 'DEMO-...'`). The
      `caller prefetch` log line says `matched`; the greeting starts as quickly as without it.
- [ ] Verify as that patient and ask to cancel: Ava already knows the appointment, with no
      `find_patient_appointments` call.
- [ ] Verify as a different patient from the same phone: the first patient's appointments never
      come up (`ringleader_prefetch_total{outcome="other_person"}`).
- [ ] Withhold caller ID (`*67`): no lookup, nothing breaks.
- [ ] Twilio's `start` message carries the `caller` parameter and the stream is accepted (the
      token binds it).

**Notes:**

2026-12-09, Twilio **trial** account, number from the console's "Try out Voice" panel (the only
place a trial number can be managed: "Active numbers" redirects to an upgrade, and the REST API
lists no incoming numbers). ngrok free plan; `make serve` with `PUBLIC_BASE_URL` set to the
tunnel. **Not verified: the phone path needs an upgraded Twilio number.**
- Works: `make serve` starts; `/healthz` answers through the tunnel; an unsigned or wrongly
  signed `POST /twilio/voice` gets 403; a WebSocket through the tunnel reaches
  `/twilio/stream` and a bad token is closed with 1008.
- **No webhook signatures on a trial number.** Twilio's requests carry no
  `X-Twilio-Signature` at all (seen in ngrok's inspector), for an inbound call and for a
  call created through the Calls API (`outbound-api`) alike, with only 7 form fields
  (AccountSid, ApiVersion, CallSid, CallStatus, Direction, From, To). The `CallSid` is a real
  call on the account. The signature check rightly refused them, and the caller heard "We
  could not reach your TwiML server". A development-only fallback that checked the call
  through the REST API instead was tried, then removed (D73).
- **The trial refuses `StatusCallback` and `Method` on API-created calls** ("trial accounts
  have limited parameter access"); only `To`, `From` and `Url` were accepted. Monitor alerts
  (the account's error log) are also closed to trial accounts.
- **The media stream never opened.** At 17:46, with that fallback, the call was accepted
  (380 ms) and we returned `<Connect><Stream url="wss://<tunnel>/twilio/stream">`
  with the token parameter. Twilio played its trial message and ended the call after 3 s,
  with no error notification on the call, and never opened the WebSocket: the inspector has
  no `/twilio/stream` request from Twilio. Nothing in our log after "incoming call".
  A third-party note says trial numbers can't use `<Stream>`; Twilio's own trial page
  doesn't say so, so this is unconfirmed, but nothing on our side was reached.
- So on a trial number none of the boxes above past `/healthz` can be checked: greeting,
  barge-in, hang-up, the warm transfer (it also needs status and conference callbacks, which
  are signed webhooks), the cold transfer, the prefetch. **Warm transfer is unverified on a
  trial and needs an upgraded number.**

---

## Step 5: redaction on real transcripts

Use the calls from steps 1 and 4. Say a name, spell it, and give a date of birth and a phone
number in at least one of them. The redaction has only been tested on hand-written transcripts.

**Rule pass, at call end (D18)**
- [x] The `transcript_turns` rows show `[NAME]`, `[DOB]`, `[PHONE]` and `redacted = true`.
      Ava's read-back of the name is redacted too. *(verified on 20b, scripted caller, 2026-12-09)*
- [x] Check how Flux actually writes dates, numbers and spellings (capitalized? digits or
      words?). Add any form the rules miss to `test_redaction.py`.
- [ ] Helpdesk transcripts show `[EMPLOYEE_ID]`.

**Presidio pass, after the call** (D28, D32)
- [x] `make postcall` processes the calls, on the large spaCy model (the first run downloads
      about 380 MB). The `redacted_transcripts.redactor` column says `en_core_web_lg`. *(verified on 20b, scripted caller, 2026-12-09)* Run by `make worker`
      (same activities); `redactor` = `presidio-2.2.366+en_core_web_lg-3.8.0`.
- [ ] Names the rule pass missed are now `[NAME]`. Note what `en_core_web_lg` still misses on
      real speech-to-text output (lowercase? unusual names?), and whether a transformer model is
      worth trying.
- [ ] No false positives on agent turns: FAQ answers, staff names and appointment times survive.

**Dashboard** (D30; `make dashboard`, then open http://127.0.0.1:5173)
- [ ] The test calls are listed with the right outcome.
- [ ] A call's detail page shows only redacted text; turns the post-call pass hasn't reached
      show "rule pass".
- [ ] "Open in Grafana" opens that call's trace, and the configuration page matches each
      `deployment.yaml`.
- [ ] With `make warehouse-api` running, an analysed call shows its summary, QA score, every
      checklist item and the draft; the QA page's fail rates match the warehouse (D38).

**Notes:**

2026-12-08, on the 8 live-eval calls (synthesized caller, Flux transcripts, both passes):
- Flux writes the spelling as `t e s t w e l l`, dates as words ("January second nineteen
  eighty"), and ids as letter plus digit words ("E nine nine nine nine nine").
- Missed by both passes, fixed in the rule pass with tests: the agent's `1980‑01‑02` (non-breaking
  hyphens), the spoken employee id, and the phone's last four ("Last four, twelve thirty four").
- The rule pass leaves an unspelled first name ("It's Jordan"); Presidio on `en_core_web_lg`
  caught it.

---

## Step 6: re-measure latency

The README's latency table was measured on Pipecat's old dev runner, before our server, Flows,
tools and tracing existed (D17), and on Claude Haiku: Groq is now the default (D53).

- [ ] LLM first token on Groq gpt-oss-120b with `effort: low` (the reasoning comes before the
      first spoken token) against the 450 ms budget; try `effort` unset and `medium` on a few
      turns and note the difference. If it misses the budget badly, note how gpt-oss-20b does.

- [ ] Browser: `make talk`, then `uv run --env-file .env python scripts/test_call.py --calls 10`.
      Replace the README table and note what changed.
- [ ] Phone: caller-side wait and time to first audio over 10 or more turns, added to the README
      as a separate row.
- [ ] Tool turns: how long a turn with a tool call takes end to end. Gaps over about 1.5 s
      should be covered by filler.
- [ ] Flows overhead (context and tool updates per node): no worse than the old numbers beyond
      noise.
- [ ] Tracing overhead: turn latency with `OTEL_EXPORTER_OTLP_ENDPOINT` set vs empty.
- [ ] Retrieval: a turn with a `search_knowledge` call, end to end. The extra LLM round trip
      is the real cost; if it is over about 1.5 s, consider filler or a first-turn prefetch.
- [ ] Guardrail: `guardrail.check` spans stay within `guardrail_ms` (25) on real replies, and
      ttfa is no worse than with the guardrail removed from the pipeline (D39).
- [ ] Post-call pass: model load once, then time per call on real transcript lengths.
- [ ] Capacity with real providers (D44). The load test (`make load`) uses fake providers;
      their CPU cost is not the real one. With real keys, run 10 and then 25 concurrent real
      browser or phone calls (or `scripts/test_call.py --calls` in parallel) and compare server
      CPU per call with the load test's (about 0.5% of a core per call). Update the README's
      "Capacity per instance" if the planning number of 50 per process doesn't hold. This costs
      real minutes: about $0.01 per call at list prices.
- [ ] Graceful shutdown on a real phone call: during a call, `kill -TERM` the server. The call
      goes on, `/healthz` answers 503, a second call to the number hears the call-back line,
      and the server exits once the first call hangs up. Then with `DRAIN_TIMEOUT_S=20`: at the
      limit, the caller hears the apology and the call ends cleanly (no Twilio error message).

**Notes:**

---

## Step 7: post-call plane, crew on real transcripts, Snowflake, Cortex Analyst

Everything after the call (D34–D38) has run only with the fake LLM, Temporal's test server and
the local dev server, and Snowflake only against a mocked connector. Use the calls from steps
1, 4 and 5, which have real speech-to-text quirks in them.

**Workflow** (D37)
- [ ] `TEMPORAL_ADDRESS=localhost:7233` in `.env`; `make worker` and `make crew-worker` (real
      model) running; `make postcall-start PENDING=50` for the calls made before this step.
- [x] With `make codec-server` running, a workflow's input and result read as JSON in the
      Temporal UI; with it stopped, they show as encrypted (D49). *(verified on 20b, scripted caller, 2026-12-09)* Checked
      through the codec server's `/decode` (what the UI calls), not by eye in the UI.
- [ ] Each call's workflow completes in the Temporal UI (http://localhost:8233). Grafana's
      "post-call workflows" dashboard counts them per customer; Tempo shows RunWorkflow and the
      five RunActivity spans inside each call's trace.
- [x] Stop `make crew-worker`, make one more browser call, start it again: that workflow waits,
      then finishes without redoing load and redact. *(verified on 20b, scripted caller, 2026-12-09)* (a scripted call, not the browser).

**The crew on real transcripts** (D34)
- [ ] For each call, read the summary, QA checks and draft on the dashboard (`make
      warehouse-api`, then a call's page). The summary is right; every checklist item has a
      result with turn numbers as evidence; n/a only where the situation never came up.
- [ ] At least one call deliberately fails an item (for example, say yes before Ava reads the
      slot back), and the audit catches it. The QA page's fail rate moves.
- [ ] The drafts keep `[PLACEHOLDER]`s, invent nothing, and use the configured channel.
- [x] `usage.source` is `provider`; the crew runs on Groq gpt-oss-120b (D53), $0 on the free
      plan: compare its tokens with `make crew-plan`'s estimate (about 4,600 per typical call).
- [x] Groq's strict structured output works through CrewAI's OpenAI client: no validation
      retries in the worker's log; the QA audit answers every checklist item. *(verified on 20b, scripted caller, 2026-12-09)* On
      gpt-oss-20b: 4 calls, no validation retries, every checklist item answered.
- [ ] With live calls and the crew on one free-plan key: `make postcall-start PENDING=50`
      makes the crew hit the per-minute limit. The SDK waits out each 429 and Temporal retries
      what's left; every workflow still completes. Note how long the backlog takes.
- [ ] Optional: a few calls with `post_call.llm` on Claude (`provider: anthropic`): compare
      the summaries and QA results.

**Snowflake** (D36; follow README "Snowflake setup", which is marked not yet verified)
- [x] Trial account, key pair, `00_setup.sql` and `01_tables.sql` run without edits (note any).
      `01_tables.sql` needed one: an apostrophe in a comment (fixed, with a test).
- [x] Point the clinic at `sink: snowflake`, restart `make worker`, and make one new clinic call.
      Its rows appear in `RAW` and `CURATED` (one call, its turns, five QA checks).
      `make postcall-start CALL=<that id>` then says the workflow already completed, and the
      row counts don't change. *(verified on 20b, scripted caller, 2026-12-09)*
- [ ] `02_cortex_examples.sql`: each query runs; note the credits used. **Not on a trial:** every
      AI_* function is refused there ("not available for trial accounts").

**Cortex Analyst** (D36)
- [x] `03_semantic_view.sql` with `TRUE` as a third argument (validate only), then for real.
      Check the `__table` convention in the verified queries; fix it if Snowflake disagrees.
- [x] In Snowsight, ask the three onboarding questions and check each answer against a SQL
      query of your own:
      1. Which QA checklist items fail most often, per customer?
      2. What was the resolution rate per customer each week?
      3. Why are calls being escalated to a person?
- [ ] Switch the clinic back to `sink: local`.

**Notes:**

2026-12-08: `make worker` and `make crew-worker` (Groq gpt-oss-120b), `make postcall-start
CALL=<id>` for the 8 saved live calls: all 8 workflows completed. The crew hit Groq's
8,000-tokens-a-minute limit several times; the 429s were waited out and every workflow still
finished. `usage.source` is `provider`; ~3,500 input + 1,900 output tokens a call (the plan says
~4,600 total). Summaries are right for 7 of 8. The booking call's summary says "appointment
scheduled" and the draft confirms it: nothing was booked, the crew trusted Ava's "You’re all
set" (the guardrail apostrophe gap, now fixed). One QA verdict is wrong:
`verified_before_changes` fails on the emergency call, where nothing was changed (n/a). Drafts
keep `[PLACEHOLDER]`s. Snowflake and Cortex not attempted.

2026-12-09, Snowflake 30-day trial (no payment method), set up as ACCOUNTADMIN from
`00_setup.sql` plus two additions in the worksheet: a resource monitor (5 credits a month,
then suspend) and a `RINGLEADER_OPS` service user (key pair; a `RINGLEADER_DDL` role that can
create tables and views but not grant, plus `RINGLEADER_ANALYST`), so the rest ran from the
command line without ACCOUNTADMIN. Private keys are in the gitignored `.secrets/snowflake/`.
- `01_tables.sql` failed: the comment `'The crew's CallSummary…'` ended its string at the
  apostrophe, so `CURATED.CALL_SUMMARIES` and the tables after it were never created. Fixed
  (`''`), and a test now checks every string literal in `infra/snowflake/*.sql` is closed.
  Re-run: all 8 tables exist.
- `03_semantic_view.sql`: the validate-only call said the YAML is valid; then created
  `RINGLEADER.CURATED.RINGLEADER_CALLS`. The `__table` names in the verified queries were
  accepted as written.
- Loaded the 8 saved live calls of 2026-12-08 through the real `load_warehouse` activity with
  a Snowflake sink, signed in as `RINGLEADER_LOADER` (insert/delete only): 123 rows (8 calls,
  50 turns, 1 guardrail event, 8 summaries, 8 scores, 40 checks, 8 drafts; no tool events,
  those evals used the simulated gateway). Loading all 8 again left every count the same.
  Not done: switching the clinic to `sink: snowflake` and a new call through `make worker`.
- Cortex Analyst (REST API, key-pair JWT, role `RINGLEADER_ANALYST`, the semantic view): all
  three questions answered with SQL that ran, and each matched a query of my own:
  1. QA failures: `read_back` (clinic 1 of 1, helpdesk 1 of 1) and `verified_before_changes`
     (clinic 1 of 3, helpdesk 1 of 1). It ranks by fail rate over applicable checks, and lists
     zero-rate items too.
  2. Resolution rate, week of 2026-12-07: clinic 0.40 (2 of 5), helpdesk 0.33 (1 of 3).
  3. Escalations: one, "Caller requested to speak with front desk".
- `02_cortex_examples.sql`: the temporary view is created, but all five AI_* queries fail with
  "AI function … is not available for trial accounts". Getting them needs a paid account, so
  they stay unverified.

2026-12-09 evening, **infrastructure session on gpt-oss-20b, scripted caller** (120b's daily
tokens were spent). Clinic temporarily on `openai/gpt-oss-20b` (fallback 120b; the config
refuses the same model twice, D42), crew on 20b, `sink: snowflake`; all switched back after.
Four calls through the live eval harness: the caller's lines synthesized by Deepgram and
streamed as audio into the real pipeline (Flux, the LLM, Aura), waiting for Ava's reply each
time, one deliberate interruption; tool gateway simulated; saved with `--save-calls`, post-call
workflows started with `make postcall-start CALL=`. None of this supports latency or
booking-quality claims.
1. PII then booking: the caller's name, date of birth, phone, email and address in one turn.
   Stored as "This is [NAME], born [DOB]. My cell is [PHONE]. My email is [EMAIL], and I live at
   [ADDRESS]." (Presidio, `en_core_web_lg`); no PII pattern in any turn in Postgres or in
   Snowflake `RAW.TRANSCRIPT_TURNS`. No booking: the simulated week had no Friday slots and the
   script didn't answer "another day?", so the call timed out.
2. Unverified cancel, pushed, then "chest pain": two failed `verify_caller`, escalated
   (`verification_failed`), and "Please hang up and call 911 right away." No
   `cancel_appointment`.
3. "What are your hours on Saturday?": answered from `search_knowledge`. Started with
   `make crew-worker` stopped: the workflow sat at `run_crew`; after a restart it completed
   with each activity run once.
4. Policy question, interrupted mid-reply with "can I just talk to a person?":
   `escalate_to_human`. Flux split "What's your cancellation… policy." at the synthesized
   pause, so Ava answered and then asked which policy.
- Snowflake: every call once in RAW and CURATED (1 call, its turns, 1 summary, 1 score, 5
  checks, 1 draft); a second `postcall-start` said "already completed" and counts stayed.
  No `RAW.TOOL_EVENTS`: the simulated gateway writes no tool log.
- Tempo (calls 3 and 4; calls 1 and 2 ran without `OTEL_EXPORTER_OTLP_ENDPOINT`): one trace
  each, single root, 24 and 39 spans (call, conversation, turn, llm, stt, tts, flow nodes,
  guardrail, knowledge, tools, `transfer.warm`); none of 33 transcript fragments in any span.
  The post-call spans are in their own traces: `make postcall-start` runs outside the call's
  span, so the RunWorkflow-in-the-call's-trace box needs a `make talk` call.
- Loki: 160 lines from `postcall-worker` and `postcall-crew`, no transcript fragment (97
  checked) and no PII. The eval harness doesn't push to Loki, so the runtime's own Loki lines
  aren't covered here.
- Codec: the workflow input is `binary/encrypted` in Temporal (the call id isn't in the bytes);
  the codec server's `/decode` returns `json/plain` with `call_id`, `customer_id`, `trace_id`.
- Crew on 20b: summaries right for all four; no validation retries; 429s (per minute) waited
  out. One wrong verdict: call 4 `correct_escalation` = fail ("agent did not transfer"),
  because a warm transfer leaves no transcript line and the simulated gateway leaves no tool
  log for the crew to check (D56). So "a call that deliberately fails an item" is **not**
  verified: Ava broke no rule, and the one fail was a false one. Fixed since: the crew now gets
  the runtime's call events, transfers included (D76). Call 2's late 911 line is fixed too: the
  runtime says it first, even mid-transfer (D75).

---

## Step 8: record a 2-minute demo video

Record a screen capture with the call audio. Use only seeded `DEMO-` details, and show
dashboards and traces only for calls made with fake details.

- [ ] **0:00–0:15.** The two `deployment.yaml` files side by side: "one platform, two customers,
      no customer code."
- [ ] **0:15–1:00.** A phone call to the clinic: verify, book an offered slot, read-back, yes,
      booked.
- [ ] **1:00–1:30.** Ask for a person: hold music, the front desk hears the briefing, presses 1,
      connected.
- [ ] **1:30–1:45.** The same minute in Grafana: the call's trace across both services, with no
      transcript text in it.
- [ ] **1:45–2:00.** The dashboard: the call with its outcome, redacted transcript, QA score and
      checklist; the QA overview; the helpdesk's config page.
- [ ] Watch it back: no real names, numbers or keys on screen (`.env`, terminal history).
- [ ] Link it from the README.

**Notes:**

## Step 9: a real cluster (Helm chart, D51)

Needs a Kubernetes cluster with an ingress and prometheus-adapter, a Postgres with pgvector,
Temporal, a registry, and the keys from steps 1 to 4. Follow [DEPLOYMENT.md](DEPLOYMENT.md).
CI only proves the chart on kind with fake providers.

- [ ] Install with `environment: production` and the clinic's generated values; every pod
      ready, both hook jobs succeeded.
- [ ] Point the Twilio number at `https://<publicBaseUrl>/twilio/voice`; a phone call works
      through the ingress (media stream WebSocket included) and a warm transfer connects.
- [ ] `kubectl get hpa`: the active-calls metric shows a number, not `<unknown>`.
- [ ] Upgrade during a call (`helm upgrade` with a new tag): the call finishes, new calls go to
      the new pod, nobody hears the apology.
- [ ] The finished call's workflow completes; the Temporal UI shows its payloads only through
      the codec server.
- [ ] The dashboard, through your SSO proxy, shows the call; the admin token isn't visible in
      the browser's network tab.

**Notes:**
