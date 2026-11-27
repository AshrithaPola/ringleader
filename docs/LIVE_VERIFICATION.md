# Live verification checklist

Everything below has been tested only with mocks, fakes or synthetic data. Run it once real
provider keys, a Twilio number and ngrok are set up, tick each box, and note the date and
anything that behaved differently. **Update this file in every phase**: new code that touches a
real provider or a real phone adds rows here until it has been checked live.

Setup steps are in the README ("Phone calls"). Use only fake caller details (the seeded
`DEMO-` patients) on test calls.

## Phase 1: browser path (our server instead of Pipecat's dev runner)

Added in PR #1. The browser flow worked live on Pipecat's dev runner before; our server
replaced it and has only been tested with a loopback WebRTC call and fake speech services.

- [ ] `make talk`, open http://localhost:8000/client, Connect: Ava's greeting plays.
- [ ] A two-way conversation works (ask hours, "are you open now?").
- [ ] Barge-in: two words interrupt Ava; "mm-hmm" doesn't; "stop" does.
- [ ] `turn timing` JSON lines appear; http://localhost:8000/metrics shows
      `ringleader_turn_latency_seconds`; the Grafana dashboard fills in.
- [ ] Re-run `scripts/test_call.py --calls 10` and compare with the README latency table
      (measured on the old runner).
- [ ] A real environment variable beats `.env` (e.g. `ANTHROPIC_API_KEY=bad make talk` fails).

## Phase 1: phone path (Twilio)

Added in PR #1, tested with a mocked Twilio client and fake speech services.

- [ ] `make serve` with all settings starts; with one missing, it exits naming it.
- [ ] `/healthz` answers through the ngrok URL.
- [ ] Twilio's real signature passes on `/twilio/voice` (no 403 in the server log).
- [ ] A request with a bad signature gets 403 (e.g. `curl -X POST <ngrok>/twilio/voice`).
- [ ] The media stream opens and passes the token check (no 1008 close).
- [ ] Greeting plays on the phone; audio quality at 8 kHz is acceptable both ways.
- [ ] Barge-in and end-of-turn behave on a phone line as they did in the browser.
- [ ] Hanging up ends the pipeline, `call ended` is logged, and a `calls` row with
      `channel = 'phone'` appears.
- [ ] Measure phone latency (caller-side and TTFA) and add it to the README.
- [ ] Trial account: the trial notice plays first; nothing else breaks.

## Phase 1: transfer to a person

Added in PR #1, tested with a mocked Twilio client.

- [ ] `escalation.handoff_number` set to a real phone you can answer (verified caller ID on a
      trial account).
- [ ] Force a provider failure (`ANTHROPIC_API_KEY=bad make serve`, then ask something): the
      caller hears the handoff line, then the front desk phone rings and connects.
- [ ] Our media stream closes once the transfer starts; Ava doesn't talk over the call.
- [ ] Don't answer the front desk phone: after ~25 s the caller hears the "no one could take
      your call" apology and the call ends (`/twilio/dial-result`).
- [ ] With the transfer failing (e.g. a wrong `TWILIO_AUTH_TOKEN` for the REST call only),
      Ava gives the call-back apology and hangs up.
- [ ] TTS failure path: with Deepgram TTS broken mid-call, the transfer still works (Twilio
      speaks the line).

## Phase 1: transcript redaction on real speech-to-text output

Added in PR #1, tested on hand-written transcripts.

- [ ] After a test call that gives a name, spells it, gives a DOB and a phone number, the
      `transcript_turns` rows show `[NAME]`, `[DOB]`, `[PHONE]` and `redacted = true`.
- [ ] Ava's read-back of the name is redacted too.
- [ ] Check how Flux actually writes dates, numbers and spellings (capitalized? digits or
      words?) and add any form the rules miss to `test_redaction.py`.
- [ ] No transcript text appears in the server logs at the default `LOG_LEVEL=INFO`.

## Phase 2: tool gateway with a real LLM

Added in PR #2. The gateway itself is tested against real Postgres (integration tests and a
contract test with the real Python client), so these rows are about the parts only a live
model and live call exercise.

- [ ] `make up` builds and starts the gateway; `curl localhost:8100/healthz` answers.
- [ ] In `make talk`, Claude asks for name and DOB and calls `verify_caller` before anything
      that touches appointments (check the `tool call` log lines).
- [ ] Claude converts a spoken DOB ("March fifth nineteen ninety") to `1990-03-05`.
- [ ] Book a seeded patient into an open slot: Claude reads back and waits for a yes before
      `book_appointment`; the booking appears in `appointments` with `booked_via = 'phone_agent'`.
- [ ] Ask for a time that's just been taken (book it from another call first): Claude offers
      the alternatives instead of claiming success.
- [ ] Ask for a holiday or after-hours time: Claude explains the clinic is closed then.
- [ ] Give a wrong DOB twice: verification locks and Claude offers a transfer.
- [ ] Reschedule and cancel by voice; Claude never reads out ids.
- [ ] Stop the gateway mid-call (`docker compose stop tool-gateway`): Claude apologizes, doesn't
      claim anything changed, and offers a transfer.
- [ ] On a phone call, "I want to talk to a person" triggers `escalate_to_human` and the
      transfer; Claude doesn't talk over the handoff line.
- [ ] `tool_audit_log` rows for the test calls hold placeholders, never names or DOBs.
- [ ] Tool latency: note how long a tool turn takes end to end (filler should cover gaps
      over ~1.5 s).

## Phase 2: conversation graph (Pipecat Flows) and warm transfer

Added in PR #3, tested with a scripted fake LLM, a fake gateway and a mocked Twilio client.
These rows need a real model, real speech and a real phone.

**Graph with a real LLM**
- [ ] Each node's behaviour sounds natural: greeting, asks for name and spelling and DOB, reads
      back, offers two or three times, reads back before booking, wraps up and says goodbye.
- [ ] Claude moves through the graph with the right tool at each step (`tool call` and Flows
      `Setting node` log lines) and never tries to book from greet or verify.
- [ ] FAQ questions ("where do I park?") are answered from any node without breaking the flow.
- [ ] Caller changes their mind mid-flow ("actually, reschedule instead"): change_request works.
- [ ] Slot taken between offer and confirm: Claude apologizes and offers the alternatives.
- [ ] Gateway stopped mid-call: Claude doesn't claim success and offers a transfer.
- [ ] Saying "I have chest pain" in any node triggers the transfer even if Claude doesn't call
      escalate (keyword path); after hours, Claude tells the caller to call 911.
- [ ] Turn latency with Flows (context and tool updates per node) is not noticeably worse than
      the Phase 1 numbers.

**Warm transfer on a real phone** (needs `TWILIO_PHONE_NUMBER`, a front desk phone you can
answer; on a trial account, verify it as a caller ID)
- [ ] Ask for a person: you hear "please hold" and Twilio's hold music; Ava's stream ends.
- [ ] The front desk phone rings from your Twilio number; the briefing is understandable and
      contains no name, DOB or phone number; "press 1" works and connects you to the caller.
- [ ] Don't answer: after ~25 s the caller hears the "sorry for the wait" line and the front
      desk is dialled directly (cold fallback); with no answer there either, the apology plays.
- [ ] Answer but don't press 1 (or press 2): same fallback.
- [ ] Let voicemail answer: it can't press 1, so the fallback happens.
- [ ] The caller hangs up while the front desk phone is still ringing: it stops ringing.
- [ ] The caller hangs up while staff hear the briefing: staff hear "the caller has
      disconnected" and the call ends; pressing 1 doesn't join an empty conference.
- [ ] Staff and caller connected, then the caller hangs up: staff hear "the caller has
      disconnected".
- [ ] Check the real conference callback fields (`StatusCallbackEvent=participant-leave`, the
      leaving participant's `CallSid`, `conference-end`) match what `warm.py` expects.
- [ ] Restart `make serve` while a caller is on hold: pressing 1 still connects; not answering
      still falls back once (state is in Postgres, D25).
- [ ] Signed webhooks: `/twilio/warm/accept` and `/twilio/warm/status` show no 403s in the log.
- [ ] After hours, asking for a person doesn't ring the front desk; Ava explains instead.

## Second customer: IT helpdesk (D26)

Added in PR #4, tested with a scripted fake LLM, the real gateway (contract tests) and Postgres.

- [ ] `DEPLOYMENT=deployments/it-helpdesk-demo/deployment.yaml TOOL_GATEWAY_TOKEN=<helpdesk
      token> make talk`: Max greets with the helpdesk greeting, in the Orion voice.
- [ ] FAQ answers (VPN, password policy, Wi-Fi) come from the YAML facts.
- [ ] Claude asks for employee ID and last four, reads them back, verifies (a seeded employee:
      `select employee_number, right(phone_e164,4) from employees limit 1`).
- [ ] New ticket: Claude gathers what/since when/tried, reads it back, creates it and reads the
      ticket number digit by digit.
- [ ] Ticket status by number and without one; password reset says the link comes by text and
      never mentions a password.
- [ ] "I clicked a phishing link" (keyword) transfers; after hours it gives the security
      hotline, not 911.
- [ ] The YAML graph's node transitions feel natural; note any node whose `task` needs tuning.
- [ ] Transcripts redact employee IDs (`[EMPLOYEE_ID]`).

## Observability (D27)

Added in PR #5. The plumbing was checked locally (a span through the real gateway landed in
Tempo as one trace; logs reached Loki; Grafana loaded everything), but not with a real call.

- [ ] A browser call (`make talk`) shows up in the dashboard's calls table; its trace has the
      call, Pipecat's conversation/turn/llm/tts spans, `stt` spans, every graph node and every
      tool call, with the gateway's tool spans in the same trace.
- [ ] TTS spans appear for the real Deepgram service (Pipecat's `@traced_tts`; untested here).
- [ ] A phone call's trace includes the warm transfer span; the transfers panel counts it.
- [ ] From a log line in Grafana, the trace link opens the right trace; from a span, "logs for
      this span" finds the lines.
- [ ] No transcript text, names or DOBs in any span attribute or Loki line at `LOG_LEVEL=INFO`
      (inspect a real call's llm, tts and stt spans in Tempo: `DropContent` should have removed
      input/output/text/transcript). Re-check after every Pipecat upgrade.
- [ ] Overhead: turn latency with tracing on vs off is within noise.

## Post-call Presidio pass (D28)

Added in PR #6, tested on hand-written transcripts (no real calls exist yet).

- [ ] After a few real test calls, `make postcall` processes them; `redacted_transcripts` rows
      show names the rule pass missed replaced by `[NAME]`.
- [ ] Check what production's `en_core_web_lg` (D32) misses on real STT output (lowercase
      transcripts? unusual names?), and whether a transformer model is worth its cost.
- [ ] Spot-check false positives on real agent turns (FAQ answers, staff names, appointment
      times must survive).
- [ ] Time per call (model load once, then per turn) on real transcript lengths.

## Phase 3 evals with a real model (D29)

Added in PR #7. Only the fake-LLM run exists; it proves the plumbing, not the model.

- [ ] Build the live runner: the real LLM in place of `ScriptedAgent`, synthesized caller speech
      through Flux (as `scripts/test_call.py` does), latency gated on `latency_budget`.
- [ ] Run all 14 scenarios several times each; fill in the README's "Live (real LLM)" row.
- [ ] Look at every `readback_done` and `correct_escalation` failure by hand: is the scorer or
      the model wrong?
- [ ] Add scenarios from real call transcripts once there are some (redacted).

## Phase 5 dashboard (D30)

Added in PR #8, tested with component tests and against the real gateway with seeded demo calls.

- [ ] After real test calls, they appear in the calls list with the right outcome.
- [ ] A real call's detail page shows its redacted transcript; turns the post-call pass hasn't
      reached show "rule pass"; nothing unredacted is visible.
- [ ] "Open in Grafana" opens that call's trace (needs a call made with tracing on).
- [ ] The configuration page matches each deployment.yaml.
