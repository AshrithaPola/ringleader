# dashboard (Phase 5)

Operator dashboard (React 19 + TypeScript, Vite 8): calls, redacted transcripts, outcomes,
transfers, trace links, and each customer's configuration. Read-only. DECISIONS D30.

```bash
make up && make seed     # the gateway (with ADMIN_TOKEN) and demo calls for both customers
make dashboard           # http://127.0.0.1:5173
make dashboard-test      # typecheck + component tests
```

Pages: **Calls** (all customers or one), **Call detail** (redacted transcript with how each turn
was redacted, tool calls with their redacted requests, transfers, a link to the call's trace in
Grafana), **Configuration** (persona, tools, verification, hours, escalation, the conversation
graph).

Data comes from the gateway's read-only admin API (`/admin/...`, its own `ADMIN_TOKEN`). The dev
server proxies `/api` to it and adds the token on the server side, so the token is never in the
browser. Transcripts come back redacted only: after both passes where the post-call pass has
run, else after the rule pass; an unredacted turn is withheld, never shown.

Local tool for now: `npm run build` produces static files, but serving them needs something
that adds the token the way the dev proxy does (and real operator sign-in) first.
