import { api, type CallSummary, type DeploymentSummary } from "../api";
import { useAsync } from "../useAsync";

export function Calls({ customer, deployments }: { customer?: string; deployments: DeploymentSummary[] }) {
  const calls = useAsync(() => api.calls(customer), customer ?? "all");
  const name = (id: string) => deployments.find((d) => d.customer_id === id)?.name ?? id;
  return (
    <section>
      <h1>Calls</h1>
      <nav className="filters" aria-label="Customer">
        <a href="#/calls" aria-current={!customer ? "page" : undefined}>All customers</a>
        {deployments.map((d) => (
          <a key={d.customer_id} href={`#/calls?customer=${d.customer_id}`} aria-current={customer === d.customer_id ? "page" : undefined}>
            {d.name}
          </a>
        ))}
      </nav>
      {calls.state === "loading" && <p>Loading…</p>}
      {calls.state === "error" && <p role="alert">Couldn't load calls: {calls.message}</p>}
      {calls.state === "ok" && calls.data.length === 0 && <p>No calls yet.</p>}
      {calls.state === "ok" && calls.data.length > 0 && (
        <table>
          <thead>
            <tr>
              <th>Started</th>
              <th>Customer</th>
              <th>Channel</th>
              <th>Duration</th>
              <th>Turns</th>
              <th>Outcome</th>
            </tr>
          </thead>
          <tbody>
            {calls.data.map((c: CallSummary) => (
              <tr key={c.call_id}>
                <td>
                  <a href={`#/calls/${c.call_id}`}>{new Date(c.started_at).toLocaleString()}</a>
                </td>
                <td>{name(c.customer_id)}</td>
                <td>{c.channel}</td>
                <td>{formatDuration(c.duration_s)}</td>
                <td>{c.turns}</td>
                <td>{c.outcome}</td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
    </section>
  );
}

export function formatDuration(seconds: number): string {
  const m = Math.floor(seconds / 60);
  const s = seconds % 60;
  return m ? `${m}m ${s.toString().padStart(2, "0")}s` : `${s}s`;
}
