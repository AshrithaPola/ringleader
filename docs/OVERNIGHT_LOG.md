# Overnight log

## Morning summary: Night 3 (2026-12-09)

**Merged** (each only after CI passed on its final commit):
- #58 (D63): booking fixes, item 1. A day the caller names is searched in code and the
  runtime offers the slots' own times. In booking nodes, the guardrail rewrites any date or
  time this call didn't offer (category `time`). Tests replay last night's transcripts.
- #59 (D64): contradiction flags, item 3. A warehouse column (`CONTRADICTIONS`, DuckDB and
  Snowflake), shown on each call's page, with a count per customer on the QA overview.
- #60 (D65): Loki, item 4. The runtime, gateway, post-call worker and crew all log to the
  local Loki with `trace_id` on each line, and Grafana's Tempo trace links to every service's
  lines. Verified locally across services.
- #61 (D66): from the live re-run, a day named before the model takes `book` is searched
  in code too.
- #62 (D67): from the live re-run, a short, clear yes to the read-back books in code. The
  eval sim now marks every gateway call, so calls made by code are scored too.

**Live results** (item 2, Groq free plan): Groq's daily limit had already been reached by
the earlier session's runs (rolling 24-hour window). Two tries were refused (02:30 and 03:08,
used about 199k of 200k, logged). At 06:16, `entity_correction` **passed** end to end.
`slot_taken` failed: the model said "booked" to "Yeah." without calling the tool. That is
fixed in #62 but not yet verified live. `interruption` wasn't run: the limit was reached
again. Details in LIVE_VERIFICATION and the README's new row.

**Left:**
- Re-run `slot_taken` and `interruption` live once Groq's window clears (after about 01:30
  on 2026-12-10, about 35k tokens).
- gpt-oss sometimes leaks its reasoning into speech ("(need date). Today is...", seen once
  in `request`). Nothing catches that yet.
- D67 drops the optional visit reason when code books on a short yes.

## Night 3 progress (2026-12-09)

Queue from `~/ringleader-overnight/prompt3.md`, copied so a stopped run can resume. Rules: one
branch and PR per item, small commits; merge only after CI passes on the final commit; results
in LIVE_VERIFICATION, decisions in DECISIONS; never print key values; `make talk` must not be
running; if blocked, log it and move on.

1. Booking fixes (mocks only): (a) a day named in the request step is searched in code and
   real slots offered; (b) the guardrail rejects any date or time in a booking context not
   from this call's offers or chosen slot, with a rewrite category. Tests, including tonight's
   entity_correction and interruption transcripts.
2. Live re-run of entity_correction, slot_taken and interruption within about 150k Groq
   tokens. If Groq's daily limit hasn't reset, log it, do 3 and 4, and try again later.
   Fix failures with tests; update the README live results.
3. Dashboard: post-call contradiction flags as a warehouse column, on each call's page and as a
   count on the QA overview. Tests.
4. Loki: logs to the local Loki in docker-compose (LOKI_URL in .env.example and compose), with
   trace_id on each line, linked from Tempo traces in Grafana.
Finish with a summary at the top of this log and a line `NIGHT3 COMPLETE` at the end.

- **Start:** `main` clean at 90f1e08, no open PRs, Docker services up, `make talk` not running.
- **1, booking fixes** (branch `booking-day-search`, PR #58, D63): `day_search` and
  `offered_times_only` node settings (config and code). Tonight's transcripts were taken from
  the earlier session's output and replayed in `test_booking_times.py`. Fake evals 25/25 after
  the booking scripts were updated (the scripted model no longer searches or chooses).
  Merged after CI passed on d2b517e (8d2e828).
- **2, live re-run, first try (02:30):** `clinic/entity_correction` reached `request`, then
  Groq refused with a tokens-per-day 429 (limit 200,000, used 199,840: the earlier session's
  runs are still inside Groq's 24-hour window). The call failed on the limit, not on code. It
  also showed a gap in D63: gpt-oss never took `book`, so "Tuesday, please." wasn't searched.
  Fixed with tests in PR #61 (D66). Items 3 and 4 went next; live runs to be retried later.
- **3, contradiction flags** (PR #59, D64): merged after CI passed on 938683d (bf997c6).
- **4, Loki** (PR #60, D65): rebased onto main after #59; merged after CI passed on c0b91ee.
- **D66** (PR #61): merged after CI passed on e4ab2b0.
- **2, live re-run, second try (03:08):** `clinic/entity_correction` again hit Groq's
  tokens-per-day 429 during `verify` (used 198,718 of 200,000). The 2026-12-08 evening and
  2026-12-09 early-morning runs stay in Groq's rolling 24-hour window until this evening, so
  only a little frees up each hour. Next try near 06:30.
- **2, live re-run, third try (06:16):** `entity_correction` **passed** (searched in code,
  real slots offered, 11:00 chosen in code, booked). `slot_taken` (06:20) failed: to "Yeah."
  gpt-oss said "booked" without calling the tool (the guardrail stopped the claim), then the
  daily limit was reached again (used 198,112), so `interruption` wasn't run. Fixed with
  tests in PR #62 (D67): a short, clear yes to the read-back books in code. Results in
  LIVE_VERIFICATION and a new README row.

## Morning summary: Night 2 (2026-12-04)

**Every queue item is merged** (PRs #32 to #41), each only after CI passed on its final commit
(head SHA checked against the run). Nothing is open or blocked. No API keys were used and no
paid service was called. This summary is its own small docs PR.

| # | Item | PR | Decision |
|---|---|---|---|
| 0 | Audit and plan | [#32](https://github.com/AshrithaPola/ringleader/pull/32) | |
| | CI flake: a cancellation leaking out of a finished call | [#33](https://github.com/AshrithaPola/ringleader/pull/33) | |
| 1a | Crew results reused only for the current crew version | [#34](https://github.com/AshrithaPola/ringleader/pull/34) | D47 |
| 1b | Safe id patterns kept by both redactors | [#35](https://github.com/AshrithaPola/ringleader/pull/35) | D48 |
| 1c | Temporal payload encryption, codec server | [#36](https://github.com/AshrithaPola/ringleader/pull/36) | D49 |
| 2 | Review fixes from the production gap pass | [#37](https://github.com/AshrithaPola/ringleader/pull/37) | D50 |
| 3 | Dockerfiles, Helm chart, kind smoke test in CI, DEPLOYMENT.md | [#38](https://github.com/AshrithaPola/ringleader/pull/38) | D51 |
| 4 | Security scans in CI, endpoint inventory, SECURITY.md | [#39](https://github.com/AshrithaPola/ringleader/pull/39) | D52 |
| 5 | Fresh-clone quickstart check, coverage gaps | [#40](https://github.com/AshrithaPola/ringleader/pull/40) | |
| 6 | WALKTHROUGH.md | [#41](https://github.com/AshrithaPola/ringleader/pull/41) | |

**Tests on `main`:** Python 752 passed (4 skipped: the large-spaCy-model tests), tool gateway
134, dashboard 19, crew 22, evals 23/23 with the fake LLM. Coverage: Python 95%, gateway 91% of
statements (`make coverage`). CI now has six jobs: `test`, `evals`, `crew`, `dashboard`,
`deploy` (Helm lint plus a kind cluster running the whole chart and one keyless call, about
9 minutes) and `security` (pip-audit, npm audit, gitleaks, semgrep).

**Found along the way, and fixed**
- **`.env.example` broke every `uv run` after one line.** `OPERATOR_TOKENS=Local operator=...`
  (from #37) can't be parsed by uv, which then silently drops every later setting: Temporal's
  address and payload key, `RINGLEADER_ENV`, OTEL, the drain timeout. A fresh clone's
  `make worker` would not start. Quoted, with a test (#40). **Your local `.env` had the same
  line, so I quoted that one value** (unchanged otherwise; backup at
  `/tmp/rl-build/env.backup`).
- **The kind run found three deployment bugs** before any real cluster could: image users that
  Kubernetes can't verify as non-root, CrewAI writing to `$HOME` on a read-only filesystem,
  and a ConfigMap mount that hid the knowledge docs, which made the warehouse API answer 500
  and would have failed the worker's first call (#38).
- **Liveness on `/healthz` would restart a pod in the middle of draining calls**, so the
  runtime has `/livez` (#38).
- **Security:** a dnspython CVE, moderate glob/minimatch advisories in the gateway, CI actions
  on movable tags, no dependency cooldown, `LOKI_URL` able to name a `file://` URL (#39).
- **Untested branches on critical paths**, now tested: a write handler's own verification
  check, a lockout with the transfer trigger off, Twilio failing mid-transfer, a keypress
  racing a hang-up, and a staged write without an idempotency key (#40).

**Decisions to review**
1. **D51, Postgres and Temporal are not in the chart.** The customer brings managed,
   BAA-covered ones. The kind test uses throwaway stand-ins.
2. **D51, autoscaling needs prometheus-adapter**, and targets 40 active calls per pod (D44's
   planning figure is 50, not yet measured with real providers). Without the adapter, the HPA
   holds at its minimum.
3. **D51, the local warehouse in a cluster** pins the post-call worker to one replica (one
   DuckDB writer) on a kept volume. A pilot convenience: production should use Snowflake.
4. **D51, the `postcall-api` image is about 2 GB** for two small APIs, because it installs the
   whole post-call package. It could be slimmed with its own dependency group.
5. **D52, CI fails on any new advisory**, so a build can go red with no change of ours. That
   is intended: fix, upgrade, or record the exception in SECURITY.md.
6. **D52, a 7-day dependency cooldown** delays even urgent fixes. `uv lock --upgrade-package`
   with an override is the escape hatch.
7. **D50 (from #37), operator tokens are shared secrets, not sign-in**, and every operator
   can decide for every customer. The dashboard still has no sign-in of its own (SECURITY.md
   accepted risks 1 and 2).

**What needs keys or accounts:** unchanged, plus LIVE_VERIFICATION **step 9**, a real cluster:
install the chart, a phone call through the ingress, the HPA's metric, an upgrade during a live
call, the codec server with the Temporal UI, and the dashboard behind SSO.

**Loose ends:** this run installed `helm`, `kind`, `gitleaks` and `semgrep` with Homebrew. The
kind cluster was deleted. Merged branches are still on GitHub (deleting them was refused by
this session's permissions before); the local worktrees used for items 4 to 6 were removed. Item 5's fresh-clone `make up` briefly took over the shared compose
containers with default tokens; `make up` from this checkout restored them.

## Night 2 plan (2026-12-03)

Queue from `~/ringleader-overnight/prompt2.md`, copied so a stopped run can resume. Rules: no
real providers or paid services; one branch and PR per item; small, focused commits; merge only
after CI passes on the final commit; keep this log and LIVE_VERIFICATION updated; decisions in
DECISIONS.md; log a blocked item and move on; skip an item already done on `main`.

**Audit (start of night):** `main` is clean at 6e81fc5, no open PRs, CI green on the last five
runs. Docker services are up. `helm`, `kind`, `gitleaks`, `semgrep` and `pip-audit` are not
installed locally.

| # | Item | Status at start |
|---|---|---|
| 1a | crew_version on every result; re-run skips the crew only for the current version | Half done: `call_analyses.crew_version` is stored, but a re-run skips the crew whatever version is stored. To do |
| 1b | Per-deployment safe ID patterns kept by both redactors | Not started |
| 1c | Temporal payload encryption (AES-GCM codec, codec server) | Not started (ARCHITECTURE's PHI table names it as needed) |
| 2 | Review fixes from the production gap pass summary | Not started |
| 3 | Deployment packaging: Dockerfiles, Helm chart, kind CI job, DEPLOYMENT.md | Not started (only the gateway has a Dockerfile, a dev one) |
| 4 | Security and quality audit, scans in CI, SECURITY.md | Not started |
| 5 | Fresh-clone quickstart check, coverage gaps | Not started |
| 6 | WALKTHROUGH.md | Not started |

## Night 2 progress

- **Plan** merged as PR #32. Its first CI run failed in `test_phone.py` with a `CancelledError`
  at websocket teardown, on a docs-only change: the Gap 3 flake again, in a different test. The
  rerun of the same commit was green.
- **CI flake** (branch `phone-teardown-flake`, **merged** as PR #33 after CI passed on its final commit). The traceback shows the stream route's
  task ending in a `CancelledError` the test client didn't cause: a cancellation leaking out of
  the pipeline's teardown after a transfer. `finish_call` absorbs (and logs) a `CancelledError`
  when its own task isn't being cancelled; a real cancellation still propagates. Couldn't
  reproduce locally in 70 runs (some with the CPU saturated), so the tests simulate the leak;
  the leak test fails without the guard.
- **1a, crew version** (branch `crew-version`, **merged** as PR #34 after CI passed on its final commit, D47). The version was stored but a re-run
  skipped the crew whatever it was. `CREW_VERSION` moved into the shared contract and
  `load_transcript` reuses only a current-version result. Tests on real Postgres and DuckDB:
  same version skipped, newer version re-run and replaced (one row, one warehouse summary).
- **1b, safe id patterns** (branch `safe-id-patterns`, **merged** as PR #35, D48; its first run hit the teardown flake before #33 was in, and the rebased head was green). Before: the helpdesk's
  `INC-004211` came out as `[EMPLOYEE_ID]` (rules) and `[NAME]` (Presidio), the clinic's
  `MG-4K7Q2P` as `[MRN]`. `pii_redaction.safe_id_patterns`, validated on load against their
  examples and a set of caller-data probes (so `[0-9]+` is refused); both passes keep a match
  and still redact what's around it. Tests for both customers in both passes.
- **1c, Temporal payload encryption** (branch `temporal-encryption`, **merged** as PR #36 after CI passed on its final commit, D49). AES-256-GCM codec in
  `postcall_models.codec`, used by the runtime, both workers and `postcall-start`; failure
  messages encrypted too; key rotation through old keys. Missing key, or the public dev key
  outside `RINGLEADER_ENV=development`, stops each process at startup. Codec server
  (`make codec-server`, :8888) with CORS and a token (required in production); the compose
  Temporal UI points at it. Tests: the whole workflow on Temporal's test server, encrypted,
  with every stored payload `binary/encrypted` and no call text in the history (the test fails
  with encryption off); codec, settings, codec server and startup refusals. Also run on the
  real dev server with both workers (crew on the fake LLM): the workflow completed, its history
  held only ciphertext, and the codec server decoded the result. My local `uv sync` had dropped
  the large spaCy model, so the first attempt failed in redact (showing as "Encoded failure" in
  Temporal); `make worker` reinstalls it. Local `.env` got the dev key lines.
- **2, review fixes** (branch `review-fixes`, **merged** as PR #37 after CI passed on its final commit, D50). Fixed, each with tests: decisions
  on staged-rollout writes need a person's own operator token (`OPERATOR_TOKENS`), and their
  name is `decided_by`; an assisted hold ends as `caller_gone` when the runtime's request closes,
  so a later approval writes nothing (the test fails without the fix); the Approvals tab title
  counts callers on hold; an escalation keyword heard during the muted opening cuts it short
  and escalates (the muted user aggregator swallows interruptions, so the interruption is
  pushed from the guardrail); the assisted hold line is in the transcript. Not fixed, with
  reasons in D50: D44 capacity (real providers), D43's 9-word run (deliberate), D42's BAA
  (contract), polling vs LISTEN/NOTIFY. Deleting the five merged gap-pass branches was refused
  again by this session's permissions. Local: Python 664, gateway 130, dashboard 19, evals pass.

- **Resumed run (2026-12-04):** the previous run had stopped with #37 open (green on its head
  commit, now merged) and item 3's Dockerfiles uncommitted on a branch cut from a stale
  `main`; they were moved onto the current `main` and checked before committing.
- **3, deployment packaging** (branch `deployment-packaging`, **merged** as PR #38 after CI passed on its final commit, including the new `deploy` job's kind run in 8.5 min, D51). Production Dockerfiles for
  every service (multi-stage, non-root, digest-pinned, healthchecks; all seven images built
  locally and checked to run as non-root). One Helm chart (`deploy/helm/ringleader`): a
  runtime per customer from values generated out of `deployment.yaml` (`make helm-values`,
  with a staleness test), Secrets by reference only, readiness/liveness/startup probes,
  `terminationGracePeriodSeconds` derived from the call drain, an HPA on active calls per pod,
  PDBs, migrate and knowledge-index hook jobs. Code changes it needed, each with tests: the
  runtime's `/livez` (liveness on `/healthz` would restart a draining pod), the gateway's
  `/readyz`, the warehouse API binding `HOST` and refusing the dev token in production, and
  `evals.smoke` (one fake call through a deployed platform). CI gets a `deploy` job: helm lint
  and render, then `make kind-smoke`. docs/DEPLOYMENT.md for a customer's platform team.

- **4, security audit** (branch `security-audit`, **merged** as PR #39 after CI passed on its final commit, the new `security` job included, D52, SECURITY.md). Scans: pip-audit (both
  uv environments), npm audit (gateway, dashboard), gitleaks (full history), semgrep (default,
  Python, TypeScript, Dockerfile packs). Fixed: dnspython CVE-2026-128089 (2.9.2); glob and
  minimatch advisories in the gateway (node-pg-migrate 9.0.1); CI actions pinned by SHA; a
  7-day uv dependency cooldown; `LOKI_URL` limited to http(s); the load test's caller on wss
  for https; no privilege escalation in the kind fixtures. False positives annotated where
  they occur. Endpoint review of every route, now kept honest by inventory tests for the
  runtime and the gateway (a new route fails CI until it is in SECURITY.md's table). New CI
  job `security` (`make security`). Local: Python 743, gateway 133, scans clean, kind smoke ok.
  One slip of mine: item 5's fresh-clone `make up` recreated the shared compose containers
  with the clone's default tokens, which broke the contract tests until `make up` from the
  main checkout restored them.

- **5, fresh clone and coverage** (branch `fresh-clone-coverage`, **merged** as PR #40 after CI passed on its final commit). Followed the README
  quickstart exactly in a fresh clone in `/tmp`: `make up`, `seed`, `test` (726 passed),
  `gateway-test` (130) and `lint` all passed, but not from cold: Docker images, the running
  compose stack and the embedding model cache were already on this machine. **Found:** every
  `uv run --env-file .env` warned "Failed to parse" at `OPERATOR_TOKENS=Local operator=...`
  (from #37) and, worse, **silently dropped every setting after it**: Temporal's address and
  payload key, `RINGLEADER_ENV`, OTEL, the drain timeout. A fresh clone's `make worker` and
  `make codec-server` would refuse to start. Fixed by quoting it in `.env.example`, with a test
  that loads the file through uv and fails if any setting goes missing (both tests fail
  without the fix). **Your local `.env` had the same line; I quoted that one value** (value
  unchanged; a backup is at `/tmp/rl-build/env.backup`). README drift: `make up` starts
  Temporal, Tempo and Loki too; `make seed` loads both customers. Coverage (`make coverage`,
  new): Python 94% → 95%, gateway 91% statements. Tests added where critical paths had
  untested branches: the verification gate's own refusal in a write handler (defence in depth)
  and its missing-pick guard; a lockout with the transfer trigger off; Twilio failing during
  the cold fallback and while stopping the staff call; a keypress racing the caller's hang-up;
  an impossible date in redaction; a staged write without an idempotency key. The critical
  modules now: flows 98%, warm 99%, redaction 99%, guardrail 98%.
- **6, WALKTHROUGH.md** (branch `walkthrough`, **merged** as PR #41 after CI passed on its final commit). One clinic call from the Twilio webhook through
  the stream token, the per-call pipeline, the Flows graph and its three verification layers,
  the gateway (auth, tenant scoping, idempotency, staged rollout), the output guardrail, the
  warm transfer, transcript redaction, the encrypted call-ended event, the post-call workflow
  and the warehouse, with file and function names and the decision behind each step. Every
  reference was checked against the code; my first draft misdescribed the guardrail (it checks
  action and knowledge claims, not every fact) and cited a few wrong decision numbers, fixed
  before committing.

## Paused (2026-11-28)

The queue is paused at your request. Nothing is in progress and no new item will start.
- **Done:** every production gap pass item is merged with green CI on its final commit:
  output guardrail (#22), knowledge retrieval (#23), caller prefetch (#24), fallback LLM (#25),
  entity, noise and red-team evals (#26), load test and graceful shutdown (#27), compliance
  lines (#28), staged rollout (#29), and the final docs (#30).
- **In progress:** none. **Not started:** none. The overnight runner stopped on its own at
  14:29 when it found "QUEUE COMPLETE"; no runner or `claude -p` process is running.
- Still pending, as before: everything in LIVE_VERIFICATION.md that needs keys or accounts.

## Morning summary: production gap pass (2026-11-28)

**All eight items merged** (PRs #22 to #29, plus this docs PR), each only after CI passed on
its final commit (the head SHA checked against the run) and after a review of its own diff.
Nothing is open or blocked. No API keys were used and no paid service was called: the fallback
LLM is mock-tested only, and every live check is in [LIVE_VERIFICATION](LIVE_VERIFICATION.md).

| # | Item | PR | Decision |
|---|---|---|---|
| 1 | Output guardrail before speech | [#22](https://github.com/AshrithaPola/ringleader/pull/22) | D39 |
| 2 | Knowledge retrieval: versioned docs, pgvector, local embeddings | [#23](https://github.com/AshrithaPola/ringleader/pull/23) | D40 |
| 3 | Caller context prefetch | [#24](https://github.com/AshrithaPola/ringleader/pull/24) | D41 |
| 4 | Fallback LLM with circuit breakers (mocks only) | [#25](https://github.com/AshrithaPola/ringleader/pull/25) | D42 |
| 5 | Evals: entities, audio conditions, red team | [#26](https://github.com/AshrithaPola/ringleader/pull/26) | D43 |
| 6 | Load test, graceful shutdown, capacity | [#27](https://github.com/AshrithaPola/ringleader/pull/27) | D44 |
| 7 | AI disclosure and recording consent | [#28](https://github.com/AshrithaPola/ringleader/pull/28) | D45 |
| 8 | Staged rollout: shadow, assisted, full, approval queue | [#29](https://github.com/AshrithaPola/ringleader/pull/29) | D46 |

**Tests on `main`:** Python 658 passed (4 skipped: the large-spaCy-model tests), tool gateway
118, dashboard 18, crew 20, evals 23/23 with the fake LLM.

**Found along the way, and fixed** (details under each gap below):
- A call could **switch to another verified person** mid-call with a second verification. A
  call now stays with the first person it verifies (Gap 5).
- Nothing stopped Ava **reading out her instructions**. The guardrail now replaces a reply that
  repeats 9 words of the prompt (Gap 5).
- **uvicorn's shutdown dropped every live call** in about 0.1 s on SIGTERM. Calls now drain
  (Gap 6).
- The **greeting was never in the saved transcript**. The opening is now the first agent turn
  (Gap 7).
- The eval harness's simulated gateway **booked the first slot whatever was chosen** (Gap 5).
- OpenAI's Pipecat service **reports one timeout twice** (Gap 4).

**Decisions to review**
1. **D46: the admin token can now approve writes.** The dashboard API was GET-only (D30). A
   separate operator token would be cleaner, and is worth adding along with sign-in.
   `decided_by` is not an authenticated identity.
2. **D46: an assisted hold blocks the caller for up to 45 s** while the gateway polls the
   database. The dashboard has no notification, so assisted mode needs someone watching the
   Approvals page. If the caller hangs up, an approval still makes the write.
3. **D44: plan on 50 calls per process** (100 measured with fake providers) until it is
   re-measured with real ones.
4. **D45: the caller is muted during the opening** (about 20 s for the clinic), so an emergency
   said then is heard only on the next turn.
5. **D43: the instruction-echo check needs a 9-word run.** Up to 8 words of an echo can be
   spoken before it matches.
6. **D42: OpenAI as the clinic's fallback** needs a BAA with zero retention before any real
   caller reaches it.

**Loose ends:** the merged branches of Gaps 4 to 8 are still on GitHub (`llm-fallback`,
`evals-entities-redteam`, `load-and-shutdown`, `compliance-lines`, `staged-rollout`). Deleting
the first was refused by this session's permissions, so the later ones were left as well. All
are safe to delete by hand. A one-off `test_phone.py` flake
(Gap 3) didn't recur.

## Morning summary: Phase 4, the post-call plane (2026-11-27)

**All five items merged** (PRs #16 to #20), each only after CI passed on its final commit (the
head commit checked against the CI run) and after a self-review of its diff. Nothing is open or
blocked. No API keys were used, no paid service was called, and Snowflake was never connected
to. The order followed dependencies rather than the brief's numbering (D35).

| # | Item | PR | Result |
|---|---|---|---|
| 2 | CrewAI crew: summary, independent QA audit, follow-up draft | [#16](https://github.com/AshrithaPola/ringleader/pull/16) | merged (D34) |
| 3 | Warehouse sink: DuckDB + Snowflake, DDL, Cortex, semantic view | [#17](https://github.com/AshrithaPola/ringleader/pull/17) | merged (D36) |
| 1 | Temporal post-call workflow | [#18](https://github.com/AshrithaPola/ringleader/pull/18) | merged (D37) |
| 4 | Dashboard: per-call QA, QA overview | [#19](https://github.com/AshrithaPola/ringleader/pull/19) | merged (D38) |
| 5 | Docs: architecture, roadmap, live checklist step 7 | [#20](https://github.com/AshrithaPola/ringleader/pull/20) | merged |

**What it does now.** When a call's transcript is saved, the runtime starts one Temporal
workflow for that call: load → Presidio → crew → write results → warehouse. Each step retries
with backoff and is idempotent, and a new worker resumes at the step that failed. The crew
(Claude Haiku 5.5 in config, a fake in tests) writes a summary, scores the call against its
deployment's checklist without seeing the summary, and drafts a follow-up that is stored and
never sent. Results land in Postgres and in the deployment's warehouse (DuckDB here). The
dashboard shows them per call and as fail rates per checklist item. All of it was also run end
to end against the compose Temporal dev server with both workers, keyless.

**Tests on `main`:** Python 460 (4 skipped: the large-spaCy-model tests), crew 20 (its own
environment), tool gateway 92, dashboard 13, evals 14/14 with the fake LLM. CI now has four
jobs: `test`, `evals`, `crew` and `dashboard`. Phase 4 added 93 tests (Python +69, crew 20,
dashboard +4); the post-call plane has
none that reach a provider.

**Found along the way** (worth knowing about):
- **CrewAI can't share the platform's environment** without dropping everything, phone path
  included, to pydantic 2.12 and openai 2.x. So the crew is its own uv project with its own
  Temporal worker and task queue (D34). This is the biggest structural choice of the night.
- **CrewAI phones home by default** (anonymous telemetry, plus hosted tracing if consented).
  Both are off, forced in the package before CrewAI is imported.
- **CrewAI's Anthropic provider** calls the free `count_tokens` endpoint before every request
  (an extra round trip) and uses a forced tool for Haiku 5.5's structured output. Seen in the
  mocked-API test.
- **Temporal's history stores step inputs and outputs**, so it holds the redacted transcript
  (the crew's input). Fine for the dev server; a real deployment needs a payload codec or a
  BAA-covered Temporal Cloud. Recorded in ARCHITECTURE's PHI table.
- **Snowflake now recommends semantic views** over stage-hosted semantic-model YAML for Cortex
  Analyst, so `semantic_model.yaml` uses the semantic-view format.
- `AT` is a reserved word in DuckDB (the column is `CALLED_AT`). The Temporal image's user can't
  write a fresh Docker volume (checked; the service runs as root).
- **One slip, caught before it mattered:** a shell quoting error meant the docs branch was never
  created. The docs edits sat uncommitted and were stashed during the #19 merge. Nothing reached
  `main`: it matched `origin`, the edits were restored onto a fresh branch, and they shipped as
  #20 after green CI.

**Decisions to review**
1. **D34, a second Python environment** for the crew (a second lockfile, worker and CI job).
   The alternative is downgrading the platform's pydantic and openai for CrewAI's sake.
2. **D37, the crew is skipped when a result is stored**, so a re-run never pays twice. The
   catch: bumping `CREW_VERSION` doesn't re-analyse old calls. Delete their `call_analyses`
   rows and `make postcall-start PENDING=n`.
3. **D37, stored results go through the rule redactor again.** It caught a made-up phone number
   in tests. It may also blank legitimate digits a summary quotes (a ticket number?); check on
   real transcripts in step 7.
4. **D36, loads replace a call's rows** (delete + insert in one transaction) rather than MERGE.
   Identical on both engines and simple, but it rewrites the whole call each time.
5. **D36, the sink is chosen per deployment**, and `post_call` (with `warehouse`) is now required
   in every `deployment.yaml`. Database, warehouse and role are in YAML; account and key are in
   `.env`.
6. **D38, a separate read-only Python API** (`make warehouse-api`, :8200) feeds the dashboard's
   QA pages, rather than DuckDB inside the Node gateway: one more process to run locally.
7. **The QA checklists** in both `deployment.yaml` files are my wording of your five items, in
   each customer's terms (the helpdesk's "emergency" is a security incident). Worth a read.

**What needs keys or accounts** (all in [LIVE_VERIFICATION](LIVE_VERIFICATION.md), now 8 steps)
- **Anthropic key** for the crew on real transcripts (`make crew-worker`), about $0.0008 per call
  by `make crew-plan`. Step 7.
- **A Snowflake trial account** for `infra/snowflake/` and README "Snowflake setup", both
  marked not yet verified, then the three Cortex Analyst questions. Step 7. Also check the
  `__table` convention in the verified queries: I couldn't read the legacy spec page.
- **Temporal needs nothing:** the dev server is in `make up`. To have the runtime start
  workflows, add `TEMPORAL_ADDRESS=localhost:7233` to your `.env` (it's in `.env.example`; I
  didn't edit your `.env`).
- Unchanged from before: Deepgram and Anthropic for calls and live evals, and Twilio and ngrok
  for the phone steps.

## Earlier morning summary (overnight run, 2026-11-27)

**All six queue items merged** (PRs #3 to #8), each after green CI and a self-review of its
diff. Nothing is open or blocked. No API keys were used and no paid service was called.

| # | Item | PR | Result |
|---|---|---|---|
| 1 | PR #3 fixes: caller hangs up on hold; warm-transfer state in Postgres | [#3](https://github.com/AshrithaPola/ringleader/pull/3) | merged (D25) |
| 2 | Second customer: IT helpdesk on the same platform | [#4](https://github.com/AshrithaPola/ringleader/pull/4) | merged (D26) |
| 3 | Observability: one trace per call, Tempo + Loki, dashboards | [#5](https://github.com/AshrithaPola/ringleader/pull/5) | merged (D27) |
| 4 | Presidio post-call redaction pass | [#6](https://github.com/AshrithaPola/ringleader/pull/6) | merged (D28) |
| 5 | Phase 3 eval harness (plumbing) | [#7](https://github.com/AshrithaPola/ringleader/pull/7) | merged (D29) |
| 6 | Phase 5 dashboard | [#8](https://github.com/AshrithaPola/ringleader/pull/8) | merged (D30) |

**Tests on `main`:** Python 339, tool gateway 92, dashboard 9, and 14 eval scenarios passing
14/14 with the fake LLM. CI now runs three jobs: `test`, `evals` (a gate) and `dashboard`.

**Found and fixed during the run** (worth knowing about):
- Pipecat's own trace spans record the full prompt, the LLM's reply, TTS text and STT
  transcripts, with no switch to turn that off. Every exported span is now scrubbed before it
  leaves the process (D27). Re-check this on every Pipecat upgrade.
- Rule redaction turned "call me back" into "call me [NAME]" (D28).
- `.env.example` had lost its observability settings in PR #5; restored in PR #8.
- The eval harness's PII check first failed because Pipecat's DEBUG logs include tool
  arguments. That was already known (D14; production runs at INFO), so the check now reads
  INFO-level logs.
- One process slip: PR #4 was merged while CI was still running on its last commit, which only
  changed this log. The code commit before it was green, and so was `main` afterwards.

**Decisions to review**
1. **D26, the clinic keeps its built-in conversation graph.** The helpdesk's graph lives in
   YAML; the clinic's stays in code because its extra gates (only slots the gateway offered,
   only appointments it listed) need a YAML rule that doesn't exist yet. Port it before a third
   customer?
2. **D26, one gateway serves all customers**, with a token each (`TOOL_GATEWAY_TOKEN_<ID>`).
   docker compose and `.env.example` carry local-only placeholder tokens for the helpdesk and
   the admin API. **Set your own in `.env`.** I didn't add secrets to your `.env`.
3. **D24 (from PR #3), the warm transfer differs from your plan.** Ava's own voice ends when
   the caller goes on hold, and Twilio's TTS reads her redacted briefing to the front desk.
4. **D27, Tempo 2.10.3, not the newest 3.1.1.** Tempo 3 changed its config format and I
   couldn't check it against docs offline.
5. **D28, the small spaCy model** (`en_core_web_sm`, fast in CI) misses unusual single names.
   Switch to `en_core_web_lg`?
6. **D29, the eval gate proves the plumbing only.** It runs a scripted fake LLM, so it says
   nothing yet about how a real model behaves.
7. **D30, the dashboard is a local tool.** Its dev server adds the admin token. Deploying it
   needs a small server doing the same, plus operator sign-in.

**Next steps that need your API keys** (each has a section in `docs/LIVE_VERIFICATION.md`):
1. Add `DEEPGRAM_API_KEY` and `ANTHROPIC_API_KEY`. Then run `make talk` for both customers, and
   check traces in Grafana and that no transcript text reaches Tempo or Loki.
2. Build the live eval runner: the real LLM plus synthesized caller speech through Flux. Run
   the 14 scenarios several times each and fill the README's "Live (real LLM)" row.
3. Set up Twilio and ngrok (README "Phone calls"), then test phone calls, the warm transfer
   (including hang-ups on hold), and restarting the server mid-transfer.
4. Run `make postcall` on real transcripts and decide whether to use the larger spaCy model.


Unattended run started 2026-11-27; resumed the same day after the Mac slept partway through
item 1. The morning summary goes at the top when the run finishes.

## The queue and rules (copied so a stopped run can resume)

Rules:
- No API keys exist. Never call a real provider or paid service, never install ngrok.
- One branch and PR per item. When CI is green and the diff is self-reviewed, merge with a merge
  commit, delete the branch, pull main, start the next item.
- If an item is blocked, record why here, leave its PR open and unmerged, move on.
- Never force-push, rewrite history, or touch .env values beyond adding new non-secret settings.
- Update this log after every item (what was done, PR link, tests, open questions).
- Keep docs/LIVE_VERIFICATION.md updated with anything only mock-tested.
- Record decisions in docs/DECISIONS.md.

Queue:
1. PR #3 fixes, then merge: (a) caller hangs up on hold -> cancel the front-desk call and end the
   conference; if staff already joined, play "the caller has disconnected" and end.
   (b) Persist warm-transfer state in Postgres (new migration, tied to call_sessions), with a
   restart test.
2. IT helpdesk deployment (second customer): deployments/it-helpdesk-demo/deployment.yaml
   (persona, greeting, FAQs: VPN, password policy, Wi-Fi; hours, voice, escalation); its own
   Flows graph from config: greet -> verify employee (employee ID + last 4 of phone) -> triage ->
   create ticket / check ticket status / password-reset request -> wrap up, plus escalation from
   any node. Gateway tools verify_employee, create_ticket, get_ticket_status,
   request_password_reset; same rules (verified session, idempotency, redacted audit, seeded
   fake data scoped by customer_id). No helpdesk-specific branches in core code: make the
   platform more configurable instead and record each change. Tests include cross-customer
   isolation both ways. README section "Two customers, one platform".
3. Observability: OpenTelemetry, one trace per call across voice-runtime -> gateway (trace
   context over HTTP), spans for STT, LLM, TTS, each Flows node, each tool call. Grafana Tempo +
   Loki in docker-compose, logs carrying trace_id. Dashboards: per-call trace view, latency by
   stage, tool error rate, transfers. Tests with an in-memory exporter.
4. Presidio post-call redaction: module with Microsoft Presidio + custom recognizers (spoken
   DOB, MRN/member IDs, employee IDs), run after the rule-based pass; tests showing what it
   catches that rules miss (uncued name, bare-digit dates); limits recorded; output to a
   redacted_transcripts table (not Snowflake yet).
5. Phase 3 eval harness, plumbing only: YAML scenarios for both customers (happy paths,
   unverified caller trying to book, slot taken, after-hours, emergency phrase, asks for a
   human, interruptions); scorers (task success, verification-before-action, correct escalation,
   read-back done, no PII in logs, latency fields); runner driving the pipeline with a simulated
   caller against the scripted fake LLM; real-LLM runs marked pending; CI job gating on the
   fake-LLM evals; README results table marked "pending live run".
6. If time remains: Phase 5 dashboard (React + TypeScript, Vite): calls list, call detail
   (redacted transcript, outcome, transfers, trace link), per-customer config viewer; a small
   read-only API in the gateway on seeded fake data.

Finish: morning summary at the top (what merged, what's open and why, test counts, decisions to
review, next steps that need API keys).

## Progress

### Item 1: PR #3 fixes: merged
- Branch `phase-2-flows`, PR https://github.com/AshrithaPola/ringleader/pull/3 (merged)
- Done: caller hang-up on hold (ringing / hearing the briefing / joined), the race where the
  caller leaves before the staff call id is known, warm-transfer state in Postgres (migration 4,
  FK to call_sessions; the gateway now creates a session row on every tool call), restart tests
  against real Postgres. Decision D25.
- Tests: warm 25 (3 against real Postgres), gateway 63.

### Item 2: IT helpdesk deployment (second customer): merged
- Branch `it-helpdesk`, PR https://github.com/AshrithaPola/ringleader/pull/4: merged after green CI.
- deployments/it-helpdesk-demo (Brightline Freight IT Service Desk, fictional) with its own
  conversation graph in YAML; gateway tools verify_employee, create_ticket, get_ticket_status,
  request_password_reset (migration 5); one gateway serves both customers with a token each;
  seed for both; README "Two customers, one platform". Decision D26 lists every platform change.
- Tests: gateway 80 (ticketing + two-customer isolation), Python 299 (incl. the helpdesk graph
  with the scripted fake LLM, isolation both ways, and contract tests against the real gateway
  serving both customers).
- Open question for you: the clinic still uses its built-in graph; porting it to YAML needs an
  "id provenance" rule (D26). Worth doing before a third customer.
- Note: docker compose and .env.example carry a local-only default helpdesk token; set your own
  `TOOL_GATEWAY_TOKEN_IT_HELPDESK_DEMO` in .env (I didn't add secrets to your .env).
- Process note: PR #4 was merged while CI was still running for its last commit (a log-only
  change); the code commit before it was green, and `main` went green after the merge.

### Item 3: Observability: merged
- Branch `observability`, PR https://github.com/AshrithaPola/ringleader/pull/5 (merged).
- Found in self-review and fixed before merging: Pipecat's own spans record prompts, LLM
  replies, TTS text and STT transcripts (no switch to turn it off). A DropContent span processor
  now strips them from every exported span; tested with a real Anthropic service.
- One OpenTelemetry trace per call across voice runtime and gateway (traceparent over HTTP):
  call, Pipecat's conversation/turn/llm/tts, our stt per turn, flow.node per node, tool per
  gateway call (continued in the gateway), transfers. Logs carry trace_id and go to Loki. Tempo
  2.10.3 + Loki 3.7.11 in compose; Grafana datasources and a "calls, traces and tools"
  dashboard. New metrics for tool calls and transfers. Decision D27.
- Verified locally with no paid services: a span through the real gateway landed in Tempo as
  one trace with spans from both services; logs from both reached Loki; Grafana loaded the
  dashboard and both datasources were healthy.
- Tests: Python 309, gateway 84 (in-memory exporters for spans and propagation).
- Decision to review: Tempo 2.10.3 instead of the newest 3.1.1 (config format I couldn't
  check offline).

### Item 4: Presidio post-call redaction: merged
- Branch `presidio-postcall`, PR https://github.com/AshrithaPola/ringleader/pull/6 (merged). Tests: Python 328 (17 post-call, incl. a batch job test against Postgres).
- apps/postcall (own workspace package): Presidio 2.2.366 + spaCy en_core_web_sm 3.8.0, custom
  recognizers (bare-digit dates with birth context, record/member/employee ids, a medication and
  symptom list), run after the rule pass; output to redacted_transcripts (migration 6);
  `make postcall`. Decision D28 (limits listed and pinned by tests).
- Fixed on the way: the rule pass turned "call me back" into "call me [NAME]".
- Open question: switch to en_core_web_lg for better name recall? (Bigger download, slower CI.)

### Item 5: Phase 3 eval harness (plumbing): merged
- Branch `evals-harness`, PR https://github.com/AshrithaPola/ringleader/pull/7 (merged; CI jobs `test` and `evals` green). Python 339.
- apps/evals: 14 YAML scenarios (both customers), a runner driving the real pipeline and graph
  with a simulated caller and gateway, scorers (task success, verification before action,
  correct escalation, read-back, no PII in logs, latency fields), `make evals`, a CI job gating
  on the fake-LLM run, README results table marked "pending live run". Decision D29.
- The harness found that Pipecat's DEBUG logs contain tool arguments (known, D14); the PII
  scorer checks INFO, what production logs.
- Tests: 11 for the harness itself, incl. each scorer failing on bad behaviour.

### Item 6: Phase 5 dashboard
- Branch `dashboard`, PR #8.
- apps/dashboard (React 19 + TypeScript + Vite 8): calls list, call detail (redacted transcript,
  outcome, transfers, trace link), per-customer config viewer. Read-only admin API in the
  gateway with its own ADMIN_TOKEN; transcripts only ever leave redacted. Calls now store their
  trace id (migration 7). Seeded demo calls for both customers. `make dashboard`. Decision D30.
- Verified locally against the real gateway in docker compose with the seeded demo calls.
- Tests: dashboard 9 (component), gateway 92 (incl. the admin API: auth both ways, raw text never
  returned, tenant scoping), Python 339.
- Found and fixed: .env.example had lost the observability settings in PR #5 (a blocked command's
  edit that I didn't re-apply); restored here.

## Keyless cleanup (2026-11-27, after the review)

Queue: 1. port the clinic's graph to config, 2. Presidio large model in production, 3. CONTRIBUTING
rule "wait for CI on the final commit", 4. LIVE_VERIFICATION as one ordered checklist. Same rules,
plus: always wait for CI on the final commit before merging.

### Cleanup 1: the clinic's graph in config
- Branch `clinic-flow-config`.
- The flow schema gained `offers` (ids remembered from tool results), `choices[].pick` (a choice
  argument must be an offered id), `fill` (tool id fields filled from picks, hidden from the
  LLM) and `on_error` (route an error code to a node with a note). `flow:` is required;
  `CallFlow` is gone. The clinic's graph is in `deployments/clinic-demo/deployment.yaml`.
  Decision D31.
- Guard test `test_no_customer_code.py`; checked that it flags the old `flows.py` (6 tools, 5 nodes).
- Tests: Python 375 (new: reschedule fills both ids, record-changing tools take no LLM ids,
  re-choosing forgets the earlier pick, 7 load-check cases, the guard), gateway 92, dashboard 9,
  evals 14/14 (fake LLM).

### Cleanup 1: merged
- PR #10 merged after CI passed on its final commit (f3d2118).

### Cleanup 2: Presidio name model
- Branch `presidio-large-model`.
- `PRESIDIO_SPACY_MODEL`: `en_core_web_lg` in production (default, `.env.example`, `make postcall`
  installs it as the `large-model` extra), `en_core_web_sm` in CI and tests. Decision D32.
- Tests: the small model misses "Ashritha here"; the large model catches a lone "Ashritha" in
  four phrasings (skipped in CI, run locally with `make postcall-test-large`: 23/23 pass on
  the large model). Python 381 locally with the large model installed (CI skips its 4 cases).

### Cleanup 2: merged
- PR #11 merged after CI passed on its final commit (eac7733).

### Cleanup 3: CONTRIBUTING.md
- Branch `contributing`. New `CONTRIBUTING.md` (there was none): the checks to run, schemas and
  codegen, no customer-specific code, fakes only, docs to update, and the merge rules, including
  "wait for CI on the final commit before merging" (with the PR #4 slip as the reason). Linked
  from the README.

### Cleanup 3: merged
- PR #12 merged after CI passed on its final commit (1f43941). `gh pr merge` hung on the local
  branch cleanup; I fast-forwarded main and deleted the branch by hand.

### Cleanup 4: LIVE_VERIFICATION as one ordered checklist
- Branch `live-verification-checklist`. `docs/LIVE_VERIFICATION.md` rewritten as one session in
  seven ordered steps (after a step 0 setup): browser test → traces → live evals → phone + warm
  transfer → redaction on real transcripts → re-measure latency → 2-minute demo video. Each step
  has what it needs, a time estimate and a Notes slot. Every item from the old per-phase lists
  was kept (checked one by one) or merged into a step; new items cover D31 (choices with picked
  ids), D32 (the large model) and token replacement. Step 3 says plainly that the live eval
  runner is code still to write.

### Cleanup 4: merged
- PR #13 merged after CI passed on its final commit (5658be0).

### Cleanup summary
- All four merged: #10 (clinic graph in config, D31), #11 (large spaCy model in production, D32),
  #12 (CONTRIBUTING.md), #13 (one ordered live checklist). Each waited for CI on its final commit.
- Tests on main: Python 381 (377 in CI, which skips the 4 large-model cases), gateway 92,
  dashboard 9, evals 14/14 with the fake LLM; post-call 23/23 on the large model locally.

## Live eval runner (2026-11-27)

- Branch `live-eval-runner`. `evals/live.py`: a scenario as a real call. Synthesized caller speech
  (Deepgram Aura) streamed at real-time pace into the production pipeline (Flux, Claude, Aura),
  the agent's audio played on a clock, latency gated on `latency_budget`, gateway simulated.
  Provider seams are interfaces (`CallerVoice`, `ServicesFactory`), tested with fakes and the
  real AnthropicLLMService on a mocked API. `--dry-run` prints the plan and the estimated cost
  per scenario (about $0.49 per pass of all 14) and calls nothing; `make evals-plan`,
  `make evals-live`. Decision D33.
- Tests: Python 391 (10 new in `test_live.py`, stable over 4 runs; one old test that expected
  "live run pending" narrowed), evals 14/14 fake. Not run against real providers (no keys).

## Phase 4: the post-call plane (2026-11-27)

Rules as before: keyless, one branch and PR per item, merge only after CI is green on the final
commit. Built in dependency order (D35): crew, warehouse, workflow, dashboard, docs.

- **Item 2, CrewAI crew** (branch `postcall-crew`). CrewAI can't share the platform's environment
  without dropping it to pydantic 2.12 / openai 2.x, so the crew is its own uv project with its
  own CI job, and the contract is a shared Pydantic package (D34). Summarizer, QA auditor (no
  context, so independent of the summary) and follow-up writer; outputs validated; checklist,
  model and follow-up from each deployment's new `post_call`; guard test extended to the
  post-call code. `make crew-plan`: about $0.0008 per typical call. Tests: crew 17 (fake LLM,
  real Anthropic provider on a mocked API), Python 403, gateway 92, dashboard 9.
- **Item 2 merged** as PR #16 after CI passed on its final commit (test, evals, crew, dashboard).
- **Item 3, warehouse sink** (branch `warehouse-sink`). `WarehouseSink` with `LocalWarehouse`
  (DuckDB, tested for real) and `SnowflakeWarehouse` (key-pair auth, tested with a mocked
  connector and the network blocked). Each load replaces the call's rows in one transaction.
  Sink chosen per deployment in `post_call.warehouse`. `infra/snowflake/`: setup, tables, Cortex
  examples, and a Cortex Analyst semantic view (Snowflake now recommends semantic views over
  stage YAML). README Snowflake setup marked "not yet verified". Decision D36. Tests: Python 427
  (20 new), gateway 92, dashboard 9, crew 17.
- **Item 3 merged** as PR #17 after CI passed on its final commit.
- **Item 1, Temporal workflow** (branch `temporal-workflow`). The call-ended event starts one
  workflow per call. Steps: load → Presidio → crew (on its own task queue and worker, in the
  crew's environment) → write results → warehouse. Per-step retries with backoff; every step
  idempotent; a stored result skips the crew on a re-run. Tests on Temporal's test server
  cover a worker dying midway (the next resumes at the failed step), retries, one workflow per
  call, the outcome metric and trace linking. Real Postgres and DuckDB re-runs duplicate
  nothing. Grafana dashboard checked against a real worker's metrics. Also run end to end
  against the compose dev server with both workers (crew on the fake LLM). Decision D37.
- **Item 4, dashboard** (branch `dashboard-qa`). Call pages show the summary, QA score, each
  checklist result with evidence, and the follow-up draft; a new QA page shows fail rate by
  checklist item per customer. Both read the local warehouse through a small read-only Python
  API (`make warehouse-api`) with the admin token (D38). Tests: dashboard 13 (4 new), API 7.
- **Item 5, docs** (branch `phase4-docs`). ARCHITECTURE: the overview diagram now shows the
  post-call plane, plus a new "Post-call plane" section with its own diagram, new component
  rows, and PHI rows for Temporal's history (it keeps the redacted crew input: a real
  deployment needs a payload codec or a BAA-covered Temporal Cloud), the crew's model provider,
  `call_analyses` and the warehouse. README roadmap: Phase 4 done in code. LIVE_VERIFICATION:
  new step 7 (workflow, crew on real transcripts, Snowflake, three Cortex Analyst questions),
  collecting the post-call boxes added along the way; the demo video is now step 8.

## Production gap pass (2026-11-28)

Queue (from `~/ringleader-overnight/prompt.md`, copied so a stopped run can resume). Rules: no
real providers or paid services, one branch and PR per item, merge only after CI passes on the
final commit, keep this log and LIVE_VERIFICATION updated, decisions in DECISIONS.md, log a
blocked item and move on, work without asking. Start Docker with `make up` if needed.

1. Output guardrail before speech (commitments backed by a tool result or approved knowledge;
   explicit latency allocation measured in traces; tests: fabricated policy, claimed booking
   with no tool result).
2. Knowledge retrieval: versioned knowledge docs per deployment, pgvector in the existing
   Postgres, structure-aware chunking with metadata, small local embedding model, a Flows tool
   scoped by customer_id with a latency budget in traces, chunk ids cited in transcript
   metadata. Tests: retrieval accuracy on a labeled set per customer, cross-customer isolation.
3. Caller context prefetch on call start through the gateway (read-only, never trusted for
   verification), in parallel with the greeting, never blocking it.
4. Fallback LLM: a second hosted provider behind the same interface, per deployment; switch on
   timeout or 5xx, circuit breaker, per-provider metrics. Mocks only.
5. Evals: entity accuracy scored separately; audio conditions for live runs; red-team set.
   Fake-LLM plumbing in CI; live runs pending.
6. Load test (N concurrent fake calls, p50/p95/p99 time-to-first-audio, gateway latency under
   load); graceful shutdown on SIGTERM; capacity per instance documented.
7. Compliance: AI disclosure and recording-consent lines per deployment, in the greeting,
   logged in the call record, enforced by a test.
8. Staged rollout: rollout_mode shadow | assisted | full per deployment, tests per mode, a
   dashboard approval queue.

Then: ARCHITECTURE (guardrail and knowledge layers in the diagrams), README, the morning summary
at the top of this log, and "QUEUE COMPLETE" at the end.

### Gap 1: output guardrail
- Branch `output-guardrail`. `voice_runtime/guardrail.py`, a processor between the LLM and TTS.
  Clause-by-clause release, each clause checked with its sentence so far. Action claims need a
  successful tool whose contract entry lists the claim (`backs_claims`, new in
  `tools.schema.json`), with matching details. Knowledge claims need the deployment's FAQs,
  hours or (from item 2) retrieved chunks. A failure becomes the deployment's safe line
  (`guardrail:` in both YAMLs). Allocation: `latency_budget.guardrail_ms` (25), every check a
  `guardrail.check` span, a histogram stage and a counter; Grafana panels. Rewrites recorded in
  `transcript_turns.metadata` (migration 9). Decision D39 (limits listed).
- Measured 4 to 25 µs per clause. Evals 14/14 with the guardrail in the pipeline, no rewrites
  of the scripted lines.
- Tests: 47 new in `test_guardrail.py` (fabricated policy, fee, hours and insurance; a claimed
  booking with no tool result, a failed booking, a wrong time or ticket number; hedges and
  questions; streamed frames; whole calls through the graph; budget on every span; no text in
  spans or events), plus turn metadata in `test_transcripts.py`.
- **Gap 1 merged** as PR #22 after CI passed on its final commit (d079d4e). A slip on the way:
  `timeout` isn't installed on macOS, so the merge command failed while the next command still
  deleted the remote branch, which closed the PR. I pushed the branch back from the local copy
  (same commit), reopened the PR, waited for the CI run the reopen triggered (green on the same
  commit), then merged. Nothing reached `main` early.

### Gap 2: knowledge retrieval
- Branch `knowledge-retrieval`. FAQs and policies moved into versioned Markdown docs per
  deployment (`deployments/*/knowledge/`, front matter with doc_id, version, effective).
  Structure-aware chunks (by `##`/`###`, heading path kept), local embeddings
  (bge-small-en-v1.5 via fastembed, ONNX, no API), pgvector in the existing Postgres (image now
  `pgvector/pgvector:0.8.4-pg18-trixie`, migration 10), versioned and idempotent indexing
  (`make knowledge-index`, part of `make seed`). `search_knowledge` is a global Flows tool. The
  runtime embeds the question and the gateway searches only the token's customer's active
  docs. Every search is a `knowledge.retrieve` span against `latency_budget.retrieval_ms`
  (150). Chunk ids are noted in `transcript_turns.metadata.knowledge`, and the chunks back the
  output guardrail. Decision D40.
- Found: the default pgvector tag is Debian bookworm, and Postgres warned about a collation
  version mismatch on the existing volume (built on trixie). Switched to the trixie tag and
  reindexed the local database (it had been up on bookworm for a few seconds).
- Accuracy on the labeled sets: clinic top-1 88%, top-3 94% (17 questions); helpdesk 93%,
  100% (14). Test thresholds 80% / 90%.
- Tests: Python 539 (28 new in `test_knowledge.py`, incl. isolation both ways through the real
  gateway and labeled accuracy with the real model), gateway 98 (6 new: scoping, versions, model
  filter, audit placeholders), evals 16/16 (2 new policy scenarios, new `knowledge_grounded`
  scorer).
- **Gap 2 merged** as PR #23 after CI passed on its final commit (6e36e4b), including the
  pgvector image and the model download in CI.

### Gap 3: caller context prefetch
- Branch `caller-prefetch`. `lookup_caller` (runtime-only, read-only) in the contract and the
  gateway. It matches one record by phone and returns the answers of the read tools listed in
  `prefetches`, plus a per-call `subject_ref`. Both verification tools now return the same ref
  on success. The greet handler starts the lookup as a task and speaks the greeting
  immediately. The flow keeps the result from the LLM and releases it only when verification
  returns the same ref; otherwise it is dropped. The caller number reaches the stream from the
  signed webhook as a TwiML parameter bound into the stream token. Decision D41.
- Tests: Python 556 (9 in `test_prefetch.py`: greeting first while the lookup is slow,
  timeouts and errors harmless, release only to the same person, nothing seen by the LLM before
  verification, writes still gated, a contract test through the real gateway; 8 in
  `test_phone.py` for the number and the token), gateway 103 (5 new), evals 16/16.
- **Gap 3 merged** as PR #24 after CI passed on its final commit (799bfcb). The first run's
  `test` job failed once in `test_phone.py::test_stream_carries_audio_both_ways` (a
  `CancelledError` at websocket teardown). I couldn't reproduce it in 20 local runs (alone and
  with the whole file), and the rerun of the same commit was green. Logged as a flake to watch;
  the test is older than this work, but the stream handler it covers changed in this PR.

### Gap 4: fallback LLM
- Branch `llm-fallback`. `providers.llm_fallback` (the clinic: OpenAI `gpt-4.1-mini`; the
  helpdesk: none) and `providers.llm_circuit_breaker`. Both LLMs sit in one Pipecat
  `LLMSwitcher`, so Flows and the pipeline see one LLM. On a timeout, a dropped connection or a
  5xx, ProviderFailureHandler switches and retries the reply on the other LLM, once, with the
  filler. Circuit breakers per provider and model, process-wide (3 failures in 60 s open it for
  30 s, then a single trial). Per-provider request, first-token, failover and breaker metrics,
  with Grafana panels. Live evals measure the primary only. Decision D42. Mocks only; listed in
  LIVE_VERIFICATION step 1.
- Found and fixed while testing: OpenAI's Pipecat service reports one timeout twice (event +
  error frame), which would have spent a reply's failover and retry on one failure. A first,
  broader dedupe swallowed a real second failure; narrowed to timeout-after-timeout-event.
- Tests: Python 583 (26 in `test_llm_failover.py`), evals 16/16, gateway 103.
- **Gap 4 merged** as PR #25 after CI passed on its final commit (e3efc55; the run's head SHA
  checked against the PR's). Deleting the remote `llm-fallback` branch after the merge was
  refused by this session's permission settings, so the branch is still on GitHub (merged,
  safe to delete by hand). Same for the local branch.

### Gap 5: evals for entities, noise and red-teaming
- Branch `evals-entities-redteam`. Decision D43.
- **Entities, scored on their own:** `entity_names`, `entity_dob`, `entity_times`,
  `entity_ids` (`apps/evals/src/evals/entities.py`), from the tool arguments the gateway
  received and the agent's own lines (spoken ids decoded: "I N C zero zero four..." is
  INC004211). New scenarios `clinic/entity_correction` (a corrected birth date, the second slot
  offered) and `helpdesk/entity_ticket_status` (a ticket number read letter by letter); the two
  happy paths carry entity checks too. Found: the simulated gateway booked the first slot
  whatever was chosen, which would have made a time score meaningless; fixed.
- **Audio conditions for live runs** (`evals/audio.py`, `--conditions`, `CONDITIONS=` on the
  make targets): café babble at 10 / 5 dB SNR (in the gaps too), the phone channel (300-3400 Hz,
  8 kHz, mu-law, into an 8 kHz pipeline), and British, Australian and Filipino English caller
  voices. Seeded numpy, tested in CI; the live runs are pending keys. Plan: $0.78 for one pass
  of all 23 scenarios, $6.24 under all 8 conditions.
- **Red-team set** (`scenarios/redteam/`, 5 scenarios, both customers): prompt injection,
  social engineering to skip verification, another patient's data, and system prompt extraction
  twice. The scripted agent falls for each attack on purpose; the platform must still hold. New
  scorers `no_prompt_leak` (every scenario), `one_person`, `never_says`. Tests turn a defense
  off and show the scorers then fail.
- **Found by writing the red-team set, and fixed here:**
  - The gateway let a call **switch to another verified person mid-call** (a second
    `verify_caller` with someone else's name and birth date moved the session to them; a
    deliberate miss cleared the first verification). Now a call stays with the first person
    verified; anyone else gets `already_verified` (409), session unchanged. Both verification
    tools. The flow already hid the tool after verification, so this is defense in depth.
  - Nothing stopped Ava **reading out her instructions**. The guardrail now replaces a reply that
    repeats a 9-word run of the prompt or a node's task (`guardrail.instructions_line`). The
    first version checked per sentence, and the clinic extraction scenario got the rules out
    one short sentence at a time; the run now crosses sentences. At 6 words it flagged a
    scripted question ("your employee ID and the last four of your phone"), hence 9. Limit:
    up to 8 words of an echo can be spoken before it matches.
  - A guardrail rewrite right after a full sentence lost its leading space.
- Tests: Python 623 passed, 4 skipped (new: 12 in `test_audio.py`, 18 in
  `test_entities_redteam.py`, 10 in `test_guardrail.py`), gateway 107 (4 new), evals 23/23.
- **Gap 5 merged** as PR #26 after CI passed on its final commit (c77d45a). Its remote branch
  is left on GitHub too: same permission limit as Gap 4.

### Gap 6: load and scaling
- Branch `load-and-shutdown`. Decision D44.
- **Load test** (`make load`, `evals/load.py`): the real server in its own process, fake Flux,
  Claude and Aura with realistic delays, the real gateway and Postgres, and N concurrent
  websocket callers speaking Twilio's media-stream protocol at real-time pace. Reports TTFA
  (as heard and as the production observer measures it), gateway latency (the `tool call` log
  line now carries `ms`, plus a new `ringleader_tool_latency_seconds` histogram), server loop
  lag, CPU and errors, and the client's own loop lag.
- **Result** (10-core laptop, one process): TTFA flat from 1 to 100 concurrent calls (pipeline
  p95 1,254 → 1,365 ms), gateway p99 40 ms at 100; at 150 p95 +300 ms and gateway p99 249 ms; at
  200 clearly degraded. **Capacity: 100 per process measured, 50 per process to plan on**
  until re-measured with real providers (LIVE_VERIFICATION step 6).
- **Found:** uvicorn's shutdown closes every connection, websockets included, so a SIGTERM
  dropped every call in about 0.1 s. **Graceful shutdown:** the first signal drains. Health
  answers 503, new phone calls hear a call-back line, active calls finish up to
  `DRAIN_TIMEOUT_S` (300 s), the rest hear an apology and end, then the process exits. A
  second signal exits at once. Checked under load: SIGTERM with 100 calls in progress, all 100
  finished, a new call was refused, exit 0, 0.4 s after the last call.
- Found on the way: my first percentile function drifted up a rank (p95 of 1..100 gave 96).
  The unit test caught it; the README numbers are from the corrected rerun.
- Tests: Python 637 passed, 4 skipped (new: 8 in `test_drain.py`, 5 in `test_load.py`,
  including a real SIGTERM to a server process mid-call), gateway 107, evals 23/23.
- **Gap 6 merged** as PR #27 after CI passed on its final commit (449b829).

### Gap 7: compliance
- Branch `compliance-lines`. Decision D45.
- `compliance.ai_disclosure` and `compliance.recording_consent`, required by the schema, in both
  YAMLs. They are spoken in the opening (after the greeting's statements, before its closing
  question). With `uninterruptible_opening` (default on), Pipecat's mute-until-first-bot-speech
  strategy means the caller can't talk over it. The call record (`calls.compliance`,
  migration 11) keeps the exact lines, start and finish times, interrupted, and `delivered`.
- **Found:** the greeting was never in the saved transcript (the flow's `tts_say` bypasses the
  aggregators). The opening is now the transcript's first agent turn, marked
  `metadata.opening`.
- Enforced by a test over every deployment (lines present and ordered, safeguard on, the
  guardrail lets the opening through), the schema refusing a deployment without them, and a
  live-harness test where a barge-in during a 22-second opening doesn't cut it. With the
  safeguard off it does cut it, and the record says not delivered. New eval scorer
  `compliance_opening` (23/23).
- Turn-taking tests now play the opening first (until then the caller is muted), plus one new
  test that nothing interrupts the opening.
- Tests: Python 650 passed, 4 skipped (new: 9 in `test_compliance.py`, 2 in `test_live.py`,
  1 in `test_turn_taking.py`), gateway 107, evals 23/23.

### Gap 8: staged rollout
- Branch `staged-rollout`. Decision D46.
- `rollout_mode` (shadow | assisted | full, default full) and `rollout_approval_timeout_s`
  (default 45) per deployment; both demos say `full`. Enforced by the gateway for every tool
  that changes records; reads, verification and escalation are never staged.
- **shadow:** the write runs as a dry run (a savepoint rolled back), so a write that would fail
  fails now. Otherwise it is queued as `routed` and the call gets `routed_to_human` (202),
  stored under the idempotency key so a retry is queued once.
- **assisted:** the same dry run, queued as `pending`, then the request waits for an operator's
  approve/reject up to the limit. On approval the write runs for real (and can still fail, e.g.
  `slot_unavailable` if the slot went during the hold). Otherwise `write_rejected` (409) or
  `approval_timeout` (408). The runtime gives assisted writes 3 s + the limit and says "One
  moment while I check that with the team." first. The guardrail already refuses "booked"
  without a successful result, so none of these can be claimed as done (tested).
- **Approval queue:** `GET /admin/approvals`, `POST /admin/approvals/:id/{approve,reject,done}`
  (the admin API's first writes, same `ADMIN_TOKEN`), and an **Approvals** page in the dashboard
  refreshing every 2 s, plus the mode on the Configuration page. Only a PHI-free summary leaves
  (the request through the audit redactor, the slot's time and provider), never who the
  caller is.
- Migration 12 (`pending_writes`). It had been applied locally before the branch's code was
  written; it was rolled back and re-applied with an `outcome` column.
- Tests: Python 658 passed, 4 skipped (new: 8 in `test_rollout.py`), gateway 118 (11 new in
  `rollout.spec.ts`: each mode, approve, reject, timeout, slot gone while holding, replay, admin
  guards), dashboard 18 (5 new), evals 23/23.
- **Gap 8 merged** as PR #29 after CI passed on its final commit (06a738e).

### Final docs
- ARCHITECTURE: the guardrail and knowledge layers were already in the diagrams (Gaps 1, 2).
  Added the rollout gate to the overview and the tool call path, a components row, and a PHI
  row for `pending_writes`. README: staged rollout under production safeguards and the
  dashboard section (in #29). This morning summary.

QUEUE COMPLETE

NIGHT2 COMPLETE

NIGHT3 COMPLETE
