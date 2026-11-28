import { api, traceUrl } from "../api";
import { useAsync } from "../useAsync";
import { Analysis } from "./Analysis";
import { formatDuration } from "./Calls";

const REDACTION_NOTE = {
  rules: "rule pass",
  "rules+presidio": "rule pass + Presidio",
  withheld: "not redacted yet: withheld",
} as const;

export function CallDetail({ id }: { id: string }) {
  const call = useAsync(() => api.call(id), id);
  if (call.state === "loading") return <p>Loading…</p>;
  if (call.state === "error") return <p role="alert">Couldn't load this call: {call.message}</p>;
  const c = call.data;
  return (
    <section>
      <p>
        <a href="#/calls">← All calls</a>
      </p>
      <h1>Call {new Date(c.started_at).toLocaleString()}</h1>
      <dl className="facts">
        <dt>Outcome</dt>
        <dd>{c.outcome}</dd>
        <dt>Customer</dt>
        <dd>{c.customer_id}</dd>
        <dt>Channel</dt>
        <dd>{c.channel}</dd>
        <dt>Duration</dt>
        <dd>{formatDuration(c.duration_s)}</dd>
        <dt>Trace</dt>
        <dd>
          {c.trace_id ? (
            <a href={traceUrl(c.trace_id)} target="_blank" rel="noreferrer">
              Open in Grafana
            </a>
          ) : (
            "no trace recorded"
          )}
        </dd>
      </dl>

      <Analysis id={id} />

      <h2>Transcript (redacted)</h2>
      <ol className="transcript">
        {c.transcript.map((t) => (
          <li key={t.seq} className={t.role}>
            <span className="who">{t.role === "agent" ? "Agent" : "Caller"}</span>
            {t.text === null ? <em>{REDACTION_NOTE.withheld}</em> : <span>{t.text}</span>}
            {t.interrupted && <span className="tag">interrupted</span>}
            <span className="tag" title="How this text was redacted">
              {REDACTION_NOTE[t.redaction]}
            </span>
          </li>
        ))}
      </ol>

      <h2>Tool calls</h2>
      {c.tool_calls.length === 0 ? (
        <p>None.</p>
      ) : (
        <table>
          <thead>
            <tr>
              <th>Tool</th>
              <th>Outcome</th>
              <th>Request (redacted)</th>
            </tr>
          </thead>
          <tbody>
            {c.tool_calls.map((t, i) => (
              <tr key={i}>
                <td>{t.tool}</td>
                <td>
                  {t.outcome}
                  {t.replayed && " (replayed)"}
                </td>
                <td>
                  <code>{JSON.stringify(t.request)}</code>
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      )}

      <h2>Transfers</h2>
      {c.transfers.length === 0 ? (
        <p>None.</p>
      ) : (
        <ul>
          {c.transfers.map((t) => (
            <li key={t.room}>
              Warm transfer: {t.accepted ? "staff took the call" : t.caller_gone ? "caller hung up on hold" : t.settled ? "fell back to the front desk line" : "in progress"}
            </li>
          ))}
        </ul>
      )}
    </section>
  );
}
