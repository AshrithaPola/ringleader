# Security review

What was checked, what was found and fixed, and the risks accepted, as of 2026-12-04 (Night 2,
item 4). Scans run on every pull request (CI's `security` job) and locally with
`make security`; both fail on any new finding. Decisions behind it are in
[DECISIONS.md](DECISIONS.md) D52.

## What was checked

| Check | Tool | Scope |
|---|---|---|
| Python dependency vulnerabilities | pip-audit 2.10.1 | the locked platform environment (`uv.lock`) and the crew's (`apps/postcall-crew/uv.lock`), runtime dependencies only |
| Node dependency vulnerabilities | `npm audit --omit=dev` | the tool gateway and the dashboard: what ships in the images |
| Secrets in the repository | gitleaks 8.30.1 | every commit in the git history, default rules |
| Static analysis | semgrep 1.188.0 | `p/default`, `p/python`, `p/typescript`, `p/dockerfile` over all code, Dockerfiles and CI workflows |
| Authorization of every endpoint | review, then tests | every HTTP and WebSocket route of every service (table below) |

## Found and fixed

| Finding | Severity | Fix |
|---|---|---|
| `dnspython` 2.9.1, CVE-2026-128089 (a dependency of the Postgres and HTTP stacks) | moderate | upgraded to 2.9.2 |
| `glob` and `minimatch` in the gateway (GHSA-qxr8-q827-836c, GHSA-g3hv-75wg-m249, GHSA-c859-jr93-m5j4), through `node-pg-migrate` | moderate (denial of service in pattern matching; patterns are ours, not input) | `node-pg-migrate` 9.0.0 → 9.0.1, which brings glob 14.0.7 and minimatch 11.0.10 |
| CI actions referenced by mutable tags (`actions/checkout@v7.0.1` and others) | supply chain | every action pinned to a commit SHA, tag in a comment |
| No dependency cooldown: `uv lock` could pick a package published minutes earlier | supply chain | `exclude-newer = "7 days"` in both uv projects |
| `LokiSink` passed `LOKI_URL` to `urllib`, which also opens `file://` and `ftp://` | low (an operator setting, not caller input) | only `http(s)` URLs are accepted; test |
| The load test's caller always used unencrypted WebSockets, even for an `https` server | low (test tool) | `https` becomes `wss` |
| No test kept the endpoint list and its protection in step | process | inventory tests for the runtime and the gateway: a new route fails CI until it is added to the table below |

Item 3 (deployment packaging, D51) also fixed: images whose non-numeric user stopped
Kubernetes from verifying `runAsNonRoot`, and the warehouse API falling back to the public dev
admin token in production.

## Reviewed and not a problem (annotated in place)

- **semgrep, "SQL built with an f-string"** in the warehouse sinks and the seed script: every
  interpolated name comes from a constant (`TABLES`, a fixed list); values are bound
  parameters. Marked `# nosemgrep` with the reason on the line above.
- **semgrep, MD5** in `HashEmbedder`: a hash for bucketing words in a test embedder, not
  security. Now `usedforsecurity=False`.
- **semgrep, "raw HTML"** in the eval simulator: a `<call tool>` transcript marker, not HTML.
- **gitleaks, two "API keys"**: the public dev Temporal key in `.env.example` (refused at
  startup outside `RINGLEADER_ENV=development`, D49) and README's `ANTHROPIC_API_KEY=bad`
  example (now `GROQ_API_KEY=bad`, D53; both kept, as history has the first). Allowlisted by exact value in `.gitleaks.toml`, not by file.

## Endpoints and what protects them

| Service | Route | Protection |
|---|---|---|
| Voice runtime | `POST /twilio/voice`, `/twilio/dial-result`, `/twilio/warm/accept`, `/twilio/warm/status`, `/twilio/warm/conference` | Twilio's request signature (`X-Twilio-Signature`, HMAC with the account's auth token) over `PUBLIC_BASE_URL` + path; 403 otherwise |
| Voice runtime | `WS /twilio/stream` | the start message must carry the account SID and a time-limited HMAC token minted in the signed `/twilio/voice` reply, bound to the call and caller; closed with 1008 otherwise |
| Voice runtime | `GET /healthz`, `/livez`, `/metrics` | none: no secrets or call content (counts and latencies only). The chart's Ingress routes only `/twilio/*` |
| Voice runtime (`--browser`, local only) | `/client`, `POST /start`, `/api/offer`, `/sessions/:id/api/offer` | none, so the server binds 127.0.0.1 in that mode whatever `HOST` says |
| Tool gateway | `POST /tools/:name` | the calling deployment's own bearer token (compared in constant time against every tenant); every query is scoped to that tenant; one tenant's token can't call another's tools (tested) |
| Tool gateway | `GET /admin/*` | `ADMIN_TOKEN` (32+ characters, distinct from every deployment token); off (404) without it; a deployment token gets 401 |
| Tool gateway | `POST /admin/approvals/:id/:decision` | `ADMIN_TOKEN` plus the deciding person's own `X-Operator-Token` (D50) |
| Tool gateway | `GET /healthz`, `/readyz` | none: no data |
| Warehouse API | `GET /warehouse/calls/:id`, `/warehouse/qa` (and an open `/healthz`) | `ADMIN_TOKEN` (constant-time compare); refuses the public dev token outside development |
| Codec server | `POST /decode`, `/encode` (and an open `/healthz`) | `CODEC_SERVER_TOKEN` (required in production; without one it binds 127.0.0.1); CORS limited to `CODEC_CORS_ORIGINS` |
| Dashboard (nginx) | everything | **none of its own**: it adds `ADMIN_TOKEN` server-side, so it must sit behind an SSO proxy (accepted risk 1) |

## Accepted risks

1. **The dashboard has no sign-in** (D30). Anyone who reaches it can read redacted calls and,
   with an operator token, decide staged-rollout writes. DEPLOYMENT.md requires an SSO proxy
   in front of it. Real sign-in is future work.
2. **Operator tokens are shared secrets, not identities** (D50). A token identifies whoever
   holds it, and every operator can decide for every customer the gateway serves.
3. **`/metrics` is unauthenticated** on every service. It holds counts, outcomes and
   latencies by deployment, nothing about callers. Keep it inside the cluster.
4. **The large ML dependencies** (torch, spaCy models, fastembed's model download) are trusted
   as published; their models are pinned by version, not by hash.
5. **Base images are pinned by digest**, so they don't pick up OS security fixes until the
   digest is bumped. Bump them with each release (DEPLOYMENT.md).
6. **Registry rules change.** pip-audit, npm audit and semgrep's rules update daily, so a
   build can go red with no change of ours. That is the intent: fix, upgrade, or record the
   exception here.
7. **Not covered by this review:** penetration testing of a deployed system, Twilio account
   security, the cloud and Kubernetes configuration (network policies, RBAC, secret store),
   and the providers' own handling of audio and text (BAAs, LIVE_VERIFICATION).
