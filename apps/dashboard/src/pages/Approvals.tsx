import { useCallback, useEffect, useState } from "react";
import { api, type Decision, type DeploymentSummary, type PendingWrite } from "../api";

const REFRESH_MS = 2000; // an assisted write has a caller on hold behind it
const OPERATOR_KEY = "ringleader.operatorToken"; // this tab only: gone when it closes

const TOOL_LABEL: Record<string, string> = {
  book_appointment: "Book appointment",
  reschedule_appointment: "Reschedule appointment",
  cancel_appointment: "Cancel appointment",
  create_ticket: "Create ticket",
  request_password_reset: "Password reset",
};

/**
 * Staged rollout (D46): writes waiting for an operator (assisted: approve or reject while the
 * caller holds) and writes handed to a person (shadow: mark done once made by hand).
 * Deciding needs your own operator token (D50), kept for this browser tab only; the gateway
 * records your name with each decision. The tab's title counts callers on hold.
 */
export function Approvals({ deployments }: { deployments: DeploymentSummary[] }) {
  const [all, setAll] = useState(false);
  const [rows, setRows] = useState<PendingWrite[] | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [reasons, setReasons] = useState<Record<string, string>>({});
  const [operator, setOperator] = useState(() => sessionStorage.getItem(OPERATOR_KEY) ?? "");
  const saveOperator = (token: string) => {
    setOperator(token);
    if (token) sessionStorage.setItem(OPERATOR_KEY, token);
    else sessionStorage.removeItem(OPERATOR_KEY);
  };
  const name = (id: string) => deployments.find((d) => d.customer_id === id)?.name ?? id;

  const load = useCallback(async () => {
    try {
      setRows(await api.approvals(all));
      setError(null);
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    }
  }, [all]);

  const holding = rows?.filter((w) => w.status === "pending").length ?? 0;
  useEffect(() => {
    const before = document.title;
    document.title = holding ? `(${holding} holding) ${before.replace(/^\(\d+ holding\) /, "")}` : before;
    return () => {
      document.title = before.replace(/^\(\d+ holding\) /, "");
    };
  }, [holding]);

  useEffect(() => {
    void load();
    const timer = setInterval(() => void load(), REFRESH_MS);
    return () => clearInterval(timer);
  }, [load]);

  const decide = async (id: string, decision: Decision) => {
    try {
      await api.decide(id, decision, operator, decision === "reject" ? reasons[id] : undefined);
      setError(null);
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    }
    await load();
  };

  const staged = deployments.filter((d) => d.rollout?.mode && d.rollout.mode !== "full");
  return (
    <section>
      <h1>Approvals</h1>
      <p>
        {staged.length
          ? staged.map((d) => `${d.name}: ${d.rollout.mode}`).join(" · ")
          : "Every deployment is in full mode: writes happen at once, nothing waits here."}
      </p>
      <p>
        <label>
          Your operator token{" "}
          <input
            type="password"
            aria-label="Operator token"
            autoComplete="off"
            value={operator}
            onChange={(e) => saveOperator(e.target.value.trim())}
          />
        </label>{" "}
        {operator ? "Decisions are recorded under your name." : "Needed to approve, reject or mark done."}
      </p>
      <label>
        <input type="checkbox" checked={all} onChange={(e) => setAll(e.target.checked)} /> Show decided writes too
      </label>
      {error && <p role="alert">Couldn't update approvals: {error}</p>}
      {rows === null && !error && <p>Loading…</p>}
      {rows !== null && rows.length === 0 && <p>Nothing waiting.</p>}
      {rows !== null && rows.length > 0 && (
        <table aria-label="Approval queue">
          <thead>
            <tr>
              <th>Asked</th>
              <th>Customer</th>
              <th>Change</th>
              <th>Details</th>
              <th>Mode</th>
              <th>Status</th>
              <th>Decision</th>
            </tr>
          </thead>
          <tbody>
            {rows.map((w) => (
              <tr key={w.id}>
                <td>
                  <a href={`#/calls/${w.call_id}`}>{new Date(w.created_at).toLocaleTimeString()}</a>
                </td>
                <td>{name(w.customer_id)}</td>
                <td>{TOOL_LABEL[w.tool] ?? w.tool}</td>
                <td>{details(w)}</td>
                <td>{w.mode}</td>
                <td>{statusText(w)}</td>
                <td>
                  {w.status === "pending" && (
                    <>
                      <button disabled={!operator} onClick={() => void decide(w.id, "approve")}>
                        Approve
                      </button>{" "}
                      <input
                        aria-label="Reason"
                        placeholder="reason (optional)"
                        maxLength={300}
                        value={reasons[w.id] ?? ""}
                        onChange={(e) => setReasons({ ...reasons, [w.id]: e.target.value })}
                      />{" "}
                      <button disabled={!operator} onClick={() => void decide(w.id, "reject")}>
                        Reject
                      </button>
                    </>
                  )}
                  {w.status === "routed" && (
                    <button disabled={!operator} onClick={() => void decide(w.id, "done")}>
                      Mark done
                    </button>
                  )}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
    </section>
  );
}

export function details(w: PendingWrite): string {
  const p = w.summary.preview ?? {};
  const parts: string[] = [];
  if (typeof p.starts_at === "string") parts.push(new Date(p.starts_at).toLocaleString());
  if (p.provider_name) parts.push(String(p.provider_name));
  if (p.visit_type) parts.push(String(p.visit_type).replace("_", " "));
  for (const key of ["category", "priority"]) if (p[key]) parts.push(String(p[key]));
  return parts.join(" · ") || "—";
}

function statusText(w: PendingWrite): string {
  if (w.status === "pending") return "caller holding";
  if (w.status === "routed") return "for a person to do";
  const by = w.decided_by ? ` by ${w.decided_by}` : "";
  const outcome = w.status === "approved" && w.outcome && w.outcome !== "ok" ? ` (then ${w.outcome})` : "";
  const reason = w.reason ? `: ${w.reason}` : "";
  return `${w.status}${by}${outcome}${reason}`;
}
