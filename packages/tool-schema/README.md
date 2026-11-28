# tool-schema

`tools.schema.json` is the single source of truth for the tool gateway's API: the request and
response body of every `POST /tools/{name}` endpoint, the error body, and (`x-tools`) which tools
exist and which need a verified caller.

| Consumer | How it uses the schema |
|---|---|
| tool-gateway (TS) | Types generated into `apps/tool-gateway/src/generated/tools.ts`; requests validated against the raw schema with Ajv |
| voice-runtime (Python) | Pydantic models generated into `voice_runtime/gateway_models.py`; LLM tool definitions built from the raw schema |
| CI | `make lint` regenerates both and fails if either differs from what's committed |

Custom keywords: `x-tools` (the tool catalog) and `x-phi` (the placeholder the audit log stores
instead of a field's value). In `x-tools`, `backs_claims` lists the commitments ("booked",
"cancelled", ...) a tool's success in the call lets the agent state; the voice runtime's output
guardrail rewrites any such claim with no backing result (D39).

To change a tool: edit the schema, run `make codegen`, update both sides, commit together.
