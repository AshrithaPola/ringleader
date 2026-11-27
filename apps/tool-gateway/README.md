# tool-gateway (Phase 2)

TypeScript (NestJS 12) service that gives the voice runtime typed, authenticated, audited tools
over Postgres. It also owns the database schema (`migrations/`, D22).

| Tool | Needs a verified caller | Changes bookings |
|---|---|---|
| `verify_caller` (full name + DOB) | | |
| `find_patient_appointments` | yes | |
| `search_open_slots` | | |
| `book_appointment` | yes | yes (idempotency key) |
| `reschedule_appointment` | yes | yes (idempotency key) |
| `cancel_appointment` | yes | yes (idempotency key) |
| `escalate_to_human` | | |
| `verify_employee` (employee ID + last 4 of phone) | | |
| `create_ticket` | yes (employee) | yes (idempotency key) |
| `get_ticket_status` | yes (employee) | |
| `request_password_reset` | yes (employee) | yes (idempotency key) |

A deployment enables a subset (`tools.enabled`).

`POST /tools/{name}` with `Authorization: Bearer $TOOL_GATEWAY_TOKEN`, `X-Call-Id: <call uuid>`
and a JSON body. Bodies and errors are defined once in
[`packages/tool-schema/tools.schema.json`](../../packages/tool-schema/tools.schema.json).
`GET /healthz` needs no token. Design and trade-offs: DECISIONS D23.

```bash
make up            # builds and starts it in Docker on localhost:8100 (applies migrations)
make gateway-test  # unit + integration tests against the local Postgres
make gateway       # or run it on the host instead of Docker
```

Settings: `DATABASE_URL`, and either `DEPLOYMENTS=a.yaml,b.yaml` with one
`TOOL_GATEWAY_TOKEN_<CUSTOMER_ID>` per deployment (the token decides the deployment, D26), or
`DEPLOYMENT` (default `deployments/clinic-demo/deployment.yaml`) with `TOOL_GATEWAY_TOKEN`.
Tokens: 32+ characters, all different. `HOST` (default 127.0.0.1), `PORT`
(default 8100). It refuses to start if one is missing or if the deployment enables a tool it
doesn't have.

Layout: `src/tools/handlers.ts` (scheduling tools and the registry), `src/tools/ticketing.ts`
(ticketing tools), `src/tools/tools.service.ts` (checks,
transaction, idempotency, audit), `src/auth.guard.ts`, `src/hours.ts`, `src/redact.ts`,
`src/generated/` (types from the JSON Schemas; `make codegen`).
