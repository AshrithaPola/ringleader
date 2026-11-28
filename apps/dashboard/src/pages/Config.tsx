import type { DeploymentSummary } from "../api";

const DAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"];

export function Config({ deployments, selected }: { deployments: DeploymentSummary[]; selected?: string }) {
  const d = deployments.find((x) => x.customer_id === selected) ?? deployments[0];
  if (!d) return <p>No deployments.</p>;
  return (
    <section>
      <h1>Configuration</h1>
      <nav className="filters" aria-label="Customer">
        {deployments.map((x) => (
          <a key={x.customer_id} href={`#/config/${x.customer_id}`} aria-current={x.customer_id === d.customer_id ? "page" : undefined}>
            {x.name}
          </a>
        ))}
      </nav>
      <h2>{d.name}</h2>
      <dl className="facts">
        <dt>Customer id</dt>
        <dd>{d.customer_id}</dd>
        <dt>Agent</dt>
        <dd>
          {d.persona} ({d.language}, voice {d.voice})
        </dd>
        <dt>Conversation graph</dt>
        <dd>{`from deployment.yaml: ${d.flow.nodes.join(" → ")}`}</dd>
        <dt>Tools</dt>
        <dd>{d.tools.join(", ")}</dd>
        <dt>Caller verifies with</dt>
        <dd>
          {d.verification.required_fields.join(" + ")} (max {d.verification.max_attempts} attempts)
        </dd>
        <dt>Needs verification</dt>
        <dd>{d.verification.required_for_tools.join(", ")}</dd>
        <dt>Front desk</dt>
        <dd>{d.escalation.handoff_number}</dd>
        <dt>Escalation keywords</dt>
        <dd>{d.escalation.keywords.join(", ") || "none"}</dd>
        <dt>Rollout</dt>
        <dd>
          {d.rollout
            ? d.rollout.mode === "assisted"
              ? `assisted: writes wait up to ${d.rollout.approval_timeout_s}s for approval`
              : d.rollout.mode === "shadow"
                ? "shadow: writes go to a person"
                : "full: writes happen at once"
            : "full"}
        </dd>
        <dt>Redacted entities</dt>
        <dd>{d.pii_entities.join(", ")}</dd>
      </dl>
      <h3>Hours ({d.business_hours.timezone})</h3>
      <table>
        <tbody>
          {DAYS.map((day) => (
            <tr key={day}>
              <th scope="row">{day}</th>
              <td>{(d.business_hours.weekly[day] ?? []).map((r) => `${r.open}–${r.close}`).join(", ") || "closed"}</td>
            </tr>
          ))}
        </tbody>
      </table>
      {d.business_hours.holidays?.length ? <p>Holidays: {d.business_hours.holidays.join(", ")}</p> : null}
    </section>
  );
}
