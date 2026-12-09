import { api, GUARDRAIL_KINDS, type QaCustomer } from "../api";
import { useAsync } from "../useAsync";
import { formatScore } from "./Analysis";

/** Fail rate by checklist item, per customer, from the local warehouse (D38). */
export function Qa() {
  const qa = useAsync(api.qa, "qa");
  if (qa.state === "loading") return <p>Loading…</p>;
  if (qa.state === "error") return <p role="alert">Couldn't reach the warehouse API: {qa.message}. Is `make warehouse-api` running?</p>;
  return (
    <section>
      <h1>QA overview</h1>
      <p>
        Each finished call is audited against its customer's checklist. Fail rate = failed / applicable; n/a (the situation never came up) doesn't count. Worst first.
      </p>
      {qa.data.map((c) => (
        <Customer key={c.customer_id} c={c} />
      ))}
    </section>
  );
}

function Customer({ c }: { c: QaCustomer }) {
  const rows = [...c.checks].sort((a, b) => (b.fail_rate ?? -1) - (a.fail_rate ?? -1));
  return (
    <>
      <h2>
        {c.name} <span className="tag">{c.calls} audited call{c.calls === 1 ? "" : "s"}</span>
      </h2>
      {c.calls > 0 && (
        <p aria-label={`Contradicted calls for ${c.customer_id}`} className={c.contradicted > 0 ? "flag" : undefined}>
          {c.contradicted === 0
            ? "No summary or follow-up claimed a change that no tool made."
            : `${c.contradicted} call${c.contradicted === 1 ? "" : "s"} with a summary or follow-up claiming a change that no tool made.`}
        </p>
      )}
      <GuardrailSummary c={c} />
      {c.calls === 0 ? (
        <p>No audited calls yet.</p>
      ) : (
        <table aria-label={`QA fail rates for ${c.customer_id}`}>
          <thead>
            <tr>
              <th>Check</th>
              <th>Fail rate</th>
              <th>Failed / applicable</th>
              <th>n/a</th>
            </tr>
          </thead>
          <tbody>
            {rows.map((r) => (
              <tr key={r.check_id}>
                <td title={r.check ?? undefined}>{r.check_id}</td>
                <td>
                  <meter min={0} max={1} value={r.fail_rate ?? 0} aria-hidden="true" /> {formatScore(r.fail_rate)}
                </td>
                <td>
                  {r.failed} / {r.applicable}
                </td>
                <td>{r.not_applicable}</td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
    </>
  );
}

/** Output guardrail events by kind for one customer, with the share of calls they hit (D70). */
function GuardrailSummary({ c }: { c: QaCustomer }) {
  const kinds = Object.entries(c.guardrail ?? {}).sort(([a, x], [b, y]) => y.events - x.events || a.localeCompare(b));
  if (c.loaded_calls === 0) return null;
  if (kinds.length === 0) {
    return <p aria-label={`Guardrail events for ${c.customer_id}`}>No guardrail events in {c.loaded_calls} call{c.loaded_calls === 1 ? "" : "s"}.</p>;
  }
  return (
    <table aria-label={`Guardrail events for ${c.customer_id}`}>
      <thead>
        <tr>
          <th>Guardrail</th>
          <th>Events</th>
          <th>Calls</th>
          <th>Share of calls</th>
        </tr>
      </thead>
      <tbody>
        {kinds.map(([kind, g]) => (
          <tr key={kind}>
            <td title={GUARDRAIL_KINDS[kind]}>{kind}</td>
            <td>{g.events}</td>
            <td>
              {g.calls} / {c.loaded_calls}
            </td>
            <td>{formatScore(g.calls / c.loaded_calls)}</td>
          </tr>
        ))}
      </tbody>
    </table>
  );
}
