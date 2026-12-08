# Deploying Ring Leader on Kubernetes

For the platform team that runs Ring Leader for a customer. It covers what you provide, the
Secrets to create, how a customer's `deployment.yaml` becomes Helm values, the install, and
what to watch. The design choices behind it are in [DECISIONS.md](DECISIONS.md) D51.

**Status:** the images and the chart are tested in CI on a kind cluster with fake voice
providers (`make kind-smoke`). Nothing here has run against real Twilio, Deepgram or Groq
traffic yet; [LIVE_VERIFICATION.md](LIVE_VERIFICATION.md) lists those checks.

## What runs

| Component | Image | Replicas | Talks to |
|---|---|---|---|
| Voice runtime, one per customer | `ringleader/voice-runtime` | 2+ (autoscaled on calls) | Twilio, Deepgram, Groq (or the LLM its deployment names), the gateway, Postgres, Temporal |
| Tool gateway | `ringleader/tool-gateway` | 2 | Postgres |
| Post-call worker (+ warehouse API) | `ringleader/postcall-worker`, `ringleader/postcall-api` | 1 | Temporal, Postgres, the warehouse |
| Crew worker | `ringleader/crew-worker` | 1+ | Temporal, Groq (or `post_call.llm`'s provider) |
| Codec server (Temporal UI) | `ringleader/postcall-api` | 1 | operators' browsers |
| Dashboard | `ringleader/dashboard` | 1 | the gateway's admin API, the warehouse API |
| Jobs (hooks) | gateway image (migrate), runtime image (knowledge index) | | Postgres |

Every image is multi-stage, runs as a non-root user (uid 10001; the gateway 1000, the
dashboard 101), pins its base image by digest, and has a `HEALTHCHECK`. The chart adds a
read-only root filesystem, no privilege escalation, all capabilities dropped and the default
seccomp profile.

## What you provide

- **Kubernetes 1.27+** with a metrics pipeline for autoscaling (below).
- **Postgres with the `pgvector` extension** (tested on Postgres 18, pgvector 0.8.4). The
  migrate job creates the schema and the extension, so its user needs to be allowed to create
  extensions (or create `vector` beforehand as a superuser).
- **Temporal** (self-hosted or Temporal Cloud) and a namespace. Every payload is encrypted
  before it leaves our processes (AES-256-GCM, D49), so Temporal never stores call text.
- **An ingress** that reaches each customer's runtime over HTTPS and passes WebSockets (Twilio's
  media streams). Raise its read timeout above your longest call, an hour is a safe start.
- **Images** pushed to your registry. Build them from the repo root:

  ```sh
  docker build -f apps/voice-runtime/Dockerfile -t $REG/ringleader/voice-runtime:$TAG .
  docker build -f apps/tool-gateway/Dockerfile -t $REG/ringleader/tool-gateway:$TAG .
  docker build -f apps/postcall/Dockerfile --target worker -t $REG/ringleader/postcall-worker:$TAG .
  docker build -f apps/postcall/Dockerfile --target api -t $REG/ringleader/postcall-api:$TAG .
  docker build -f apps/postcall-crew/Dockerfile -t $REG/ringleader/crew-worker:$TAG .
  docker build -f apps/dashboard/Dockerfile -t $REG/ringleader/dashboard:$TAG .
  ```

  The runtime image includes `deployments/` (with each customer's knowledge docs). A new
  customer's directory must be in the repo when you build it; the chart replaces only the
  `deployment.yaml` inside it.

## 1. Generate the customer's values

Each customer's `deployments/<id>/deployment.yaml` is the source of truth. Turn it into Helm
values (and commit the result):

```sh
make helm-values            # writes deploy/helm/values/<id>.yaml for every deployment
make helm-values CHECK=1    # CI: fails if a committed file is out of date
```

The generator validates the file with the runtime's own loader and embeds it unchanged. It
also lists the secret keys that customer's runtime needs, which depend on the file: `GROQ_API_KEY` for
the default Groq LLM and fallback, `ANTHROPIC_API_KEY` or `OPENAI_API_KEY` only for a deployment
that names those providers (D53). Never edit the generated file; edit the
deployment and rerun.

## 2. Create the Secrets

The chart contains no credentials. It reads these Secrets, which you create in the release's
namespace (from your secret store, External Secrets, Sealed Secrets, or by hand):

| Secret | Keys | Used by |
|---|---|---|
| `ringleader-database` | `DATABASE_URL` | gateway, runtimes, post-call worker, jobs |
| `ringleader-temporal-codec` | `TEMPORAL_PAYLOAD_KEY` (`openssl rand -base64 32`), `CODEC_SERVER_TOKEN`, optional `TEMPORAL_PAYLOAD_OLD_KEYS` | runtimes, both workers, codec server |
| `ringleader-gateway` | `ADMIN_TOKEN`, `OPERATOR_TOKENS` (`Name=token,Name=token`) | gateway, dashboard, warehouse API |
| `ringleader-customer-<id>` | the `secretKeys` in that customer's values file: `DEEPGRAM_API_KEY`, `GROQ_API_KEY`, `TWILIO_ACCOUNT_SID`, `TWILIO_AUTH_TOKEN`, `TOOL_GATEWAY_TOKEN`; plus `ANTHROPIC_API_KEY` or `OPENAI_API_KEY` if its deployment names those providers | that customer's runtime; the gateway reads only `TOOL_GATEWAY_TOKEN` |
| `ringleader-crew` | `GROQ_API_KEY` (the `crewSecretKeys` in the values files; `ANTHROPIC_API_KEY` for a Claude crew) | crew worker |
| `ringleader-snowflake` | `SNOWFLAKE_ACCOUNT`, `SNOWFLAKE_USER`, `rsa_key.p8`, optional `SNOWFLAKE_PRIVATE_KEY_PASSPHRASE` | post-call worker, only if a customer's sink is `snowflake` |

Every token is at least 32 characters (`openssl rand -hex 32`), and each customer's
`TOOL_GATEWAY_TOKEN` must differ from every other token. Each component gets only the keys it
uses: a runtime never sees the admin token or another customer's keys. With
`environment: production` (the default), every process refuses to start with the public dev
keys from `.env.example`.

```sh
kubectl create secret generic ringleader-customer-clinic-demo \
  --from-literal=DEEPGRAM_API_KEY=... --from-literal=GROQ_API_KEY=... \
  --from-literal=TWILIO_ACCOUNT_SID=... \
  --from-literal=TWILIO_AUTH_TOKEN=... --from-literal=TOOL_GATEWAY_TOKEN="$(openssl rand -hex 32)"
```

A missing key shows up as `CreateContainerConfigError` on the pod, naming the key.

## 3. Your platform values

Keep what's specific to your cluster in your own file:

```yaml
# platform.yaml
images: { registry: registry.example.com, tag: "2026.12.1" }
temporal: { address: temporal-frontend.temporal:7233, namespace: ringleader }
observability: { otlpEndpoint: http://otel-collector.monitoring:4318 }
customers:
  clinic-demo:
    publicBaseUrl: https://clinic.voice.example.com   # Twilio's webhooks: <this>/twilio/voice
    twilioPhoneNumber: "+12025550100"                 # quoted: the chart refuses a bare number
    ingress: { enabled: true, className: nginx, host: clinic.voice.example.com, tlsSecret: clinic-tls }
postcall:
  codecServer: { corsOrigins: https://temporal.example.com }
```

The chart fails the install, with a message, if a customer has no `publicBaseUrl`, no quoted
`twilioPhoneNumber`, no generated values, or if `temporal.address` is empty.

## 4. Install

```sh
helm upgrade --install ringleader deploy/helm/ringleader -n ringleader \
  -f deploy/helm/values/clinic-demo.yaml -f platform.yaml --wait --timeout 15m
```

Order on every install and upgrade: the **migrate** job (pre-install hook) applies the schema;
the Deployments roll out; the **knowledge-index** job (post-install hook) embeds each
customer's knowledge docs into pgvector (idempotent; unchanged docs are skipped). Then point
the customer's Twilio number's voice webhook at `https://<publicBaseUrl>/twilio/voice`. Only
`/twilio/*` is routed by the chart's Ingress; `/healthz` and `/metrics` stay in the cluster.

Several customers share one release: pass one generated values file per customer. They share
the gateway and the post-call workers, and each gets its own runtime Deployment, Service, HPA
and PodDisruptionBudget.

## Probes, draining and upgrades

A runtime pod holds live phone calls, so the chart never cuts one off:

- **Readiness** is `/healthz`, which turns 503 the moment a drain starts, so no new call is
  routed to that pod.
- **Liveness** is `/livez`, which stays 200 while draining, so Kubernetes never restarts a
  pod that is finishing calls.
- **On SIGTERM** (an upgrade, a scale-down, a node drain) the runtime stops taking calls and
  lets live ones finish for up to `runtime.drainTimeoutSeconds` (default 300), then ends the
  rest with an apology (D44). A call that arrives meanwhile hears "please call back".
- **`terminationGracePeriodSeconds`** is derived: drain + `preStopSleepSeconds` (5) + 30 s, so
  335 s by default. Change the drain, not the grace period.
- **Rollouts** use `maxUnavailable: 0, maxSurge: 1`: a new pod is ready before an old one
  starts draining. A full rollout of N pods can take N × the drain time when calls are long.
- **PodDisruptionBudgets** allow one runtime pod (and one gateway pod) down at a time.

The gateway's readiness is `/readyz` (Postgres answers); its liveness is `/healthz`. Its grace
period (60 s) covers an assisted-mode hold (D46, 45 s by default).

## Autoscaling on active calls

Each runtime has an HPA on **calls in progress per pod**: the `ringleader_active_calls` gauge
on `/metrics`, served to Kubernetes as a pods metric. The default target is 40 per pod (D44
plans on 50 per process until it is measured with real providers). Scale-up is quick (2 pods
a minute); scale-down waits 10 minutes and removes one pod every 5 minutes, because every
removed pod drains first.

The HPA needs the metric in the custom metrics API. With Prometheus scraping the runtime pods
(they carry `prometheus.io/*` annotations), a prometheus-adapter rule:

```yaml
rules:
  custom:
    - seriesQuery: 'ringleader_active_calls{namespace!="",pod!=""}'
      resources: { overrides: { namespace: { resource: namespace }, pod: { resource: pod } } }
      name: { as: ringleader_active_calls }
      metricsQuery: 'sum(<<.Series>>{<<.LabelMatchers>>}) by (<<.GroupBy>>)'
```

Check it with `kubectl get --raw "/apis/custom.metrics.k8s.io/v1beta1/namespaces/ringleader/pods/*/ringleader_active_calls"`
and `kubectl describe hpa`. Without the adapter the HPA reports the metric as unknown and
holds at `minReplicas`. To turn autoscaling off: `runtime.autoscaling.enabled: false` and set
`runtime.replicas`.

## The post-call plane and the warehouse

- The **post-call worker** redacts with Presidio's large spaCy model (baked into the image,
  about 2 GB) and needs about 1.5 GB of memory.
- With a customer on the **local warehouse** (`post_call.warehouse.sink: local`), the chart
  makes a PersistentVolumeClaim (kept on uninstall) shared by the worker and the dashboard's
  warehouse API in one pod, and keeps the worker at one replica (one DuckDB writer). This is
  for pilots; use **Snowflake** in production (README "Snowflake setup", not yet verified).
- The **crew worker** calls Groq for each finished call: $0 on the free plan, which allows
  about 43 typical calls a day (shared with live calls on the same key and model; `make
  crew-plan`). Production volume needs Groq's Developer plan (`GROQ_PLAN=developer` prices it)
  or `post_call.llm` on Claude (about $0.0008 per call).
- The **codec server** lets the Temporal UI show decrypted payloads. It needs
  `CODEC_SERVER_TOKEN` and answers CORS only for `postcall.codecServer.corsOrigins`. Point the
  UI's codec endpoint at it, reachable only from your operators' network.

## The dashboard

nginx serves the built dashboard and proxies `/api/` to the gateway's admin API and
`/api/warehouse/` to the warehouse API, adding `ADMIN_TOKEN` itself, so the token never
reaches a browser. **It has no sign-in**: expose it only through your SSO proxy. Staged-rollout
decisions also need the person's own operator token (D50), pasted into the Approvals page.

## Rotating secrets

- **Temporal payload key:** add the old key to `TEMPORAL_PAYLOAD_OLD_KEYS` as `id:key`, put
  the new key in `TEMPORAL_PAYLOAD_KEY`, bump `temporal.payloadKeyId`, then `helm upgrade`.
  Old workflow histories stay readable.
- **Tokens and provider keys:** update the Secret, then `kubectl rollout restart` the
  Deployments that read it (Secrets in environment variables are read at start).

## Smoke test on kind

`make kind-smoke` (needs Docker, kind, kubectl and Helm) builds every image, starts a kind
cluster with a throwaway Postgres and Temporal dev server (`deploy/kind/fixtures.yaml`),
creates the Secrets with fresh random values, installs the chart with
`deploy/kind/smoke-values.yaml` in production mode, and runs `helm test`: one fake phone call
through the clinic's runtime (the real server on the load test's fake providers), the gateway
and Postgres, which must verify the caller and list their appointments; then the dashboard's
proxies. CI runs it on every pull request (the `deploy` job). `KEEP=1` leaves the cluster up.

What it doesn't cover: real providers, Twilio's webhooks through an ingress, autoscaling
(kind has no metrics adapter), and a post-call workflow (the smoke runtime saves no
transcript). Those are in LIVE_VERIFICATION.

## Troubleshooting

| Symptom | Likely cause |
|---|---|
| `CreateContainerConfigError` | a Secret or key from step 2 is missing; `kubectl describe pod` names it |
| A runtime exits with `missing settings: ...` | the customer's Secret lacks a key the deployment needs; regenerate values after editing the deployment |
| A worker exits with `TEMPORAL_PAYLOAD_KEY ...` | the key is missing, or is the public dev key in production |
| The migrate job fails on `create extension vector` | the database user can't create extensions: create `vector` as a superuser once |
| HPA shows `<unknown>/40` | the prometheus-adapter rule above isn't installed, or Prometheus doesn't scrape the pods |
| Calls drop during an upgrade | something shortened `terminationGracePeriodSeconds`, or your ingress closes WebSockets on reload |
