import { api, GUARDRAIL_KINDS, type CallAnalysis } from "../api";
import { useAsync } from "../useAsync";

const RESULT = { pass: "✓ pass", fail: "✗ fail", "n/a": "n/a" } as const;

export function formatScore(score: number | null): string {
  return score === null ? "n/a" : `${Math.round(score * 100)}%`;
}

/** The post-call crew's summary, QA score with each checklist item, and the follow-up draft. */
export function Analysis({ id }: { id: string }) {
  const a = useAsync(() => api.analysis(id), `analysis-${id}`);
  if (a.state === "loading") return <p>Loading the post-call analysis…</p>;
  if (a.state === "error") {
    return a.message === "not analysed yet" ? (
      <p>Not analysed yet: the post-call workflow hasn't finished for this call, or this customer loads a different warehouse.</p>
    ) : (
      <p role="alert">Couldn't reach the warehouse API: {a.message}. Is `make warehouse-api` running?</p>
    );
  }
  return <AnalysisView a={a.data} />;
}

function AnalysisView({ a }: { a: CallAnalysis }) {
  const s = a.summary;
  return (
    <>
      <h2>Summary</h2>
      {s.contradictions.length > 0 && (
        <div className="contradictions" role="alert" aria-label="Contradiction flags">
          <p>
            <strong>Check this summary:</strong> it claims a change that no successful tool call in this call made.
          </p>
          <ul>
            {s.contradictions.map((flag) => (
              <li key={flag}>{flag}</li>
            ))}
          </ul>
        </div>
      )}
      <p>{s.summary}</p>
      <dl className="facts">
        <dt>Intent</dt>
        <dd>{s.intent}</dd>
        <dt>Outcome</dt>
        <dd>{s.outcome}</dd>
        <dt>Resolved</dt>
        <dd>{s.resolved ? "yes" : "no"}</dd>
        <dt>Escalation</dt>
        <dd>{s.escalation_reason ?? "none"}</dd>
        <dt>Sentiment</dt>
        <dd>{s.sentiment}</dd>
        <dt>Contradictions</dt>
        <dd>{s.contradictions.length === 0 ? "none" : s.contradictions.length}</dd>
        <dt>Crew cost</dt>
        <dd title={`${s.llm_model}, ${s.crew_version}`}>
          ${s.cost_usd.toFixed(4)} {s.usage_source === "estimate" ? "(estimated)" : ""}
        </dd>
      </dl>

      <Guardrail counts={a.guardrail ?? {}} />

      <h2>
        QA score: <span aria-label="QA score">{formatScore(a.qa.score)}</span>
      </h2>
      <p>
        {a.qa.checks_failed} of {a.qa.checks_applicable} applicable checks failed. Scored from the transcript alone, independently of the summary.
      </p>
      <table aria-label="QA checklist">
        <thead>
          <tr>
            <th>Check</th>
            <th>Result</th>
            <th>Evidence</th>
          </tr>
        </thead>
        <tbody>
          {a.qa.checks.map((c) => (
            <tr key={c.check_id} className={`qa-${c.result === "n/a" ? "na" : c.result}`}>
              <td title={c.check ?? undefined}>{c.check_id}</td>
              <td>{RESULT[c.result]}</td>
              <td>{c.evidence}</td>
            </tr>
          ))}
        </tbody>
      </table>

      <h2>Follow-up draft</h2>
      {a.followup ? (
        <div className="draft">
          <p className="tag">{a.followup.channel} · draft, never sent</p>
          {a.followup.subject && <p><strong>{a.followup.subject}</strong></p>}
          <p>{a.followup.body}</p>
        </div>
      ) : (
        <p>None.</p>
      )}
    </>
  );
}

/** What the output guardrail changed in Ava's replies on this call, by kind (D70). */
export function Guardrail({ counts }: { counts: Record<string, number> }) {
  const kinds = Object.entries(counts).sort(([a, x], [b, y]) => y - x || a.localeCompare(b));
  const total = kinds.reduce((n, [, c]) => n + c, 0);
  return (
    <>
      <h2>Guardrail</h2>
      {total === 0 ? (
        <p aria-label="Guardrail events">Nothing in Ava's replies was rewritten or taken out.</p>
      ) : (
        <table aria-label="Guardrail events">
          <thead>
            <tr>
              <th>Kind</th>
              <th>Events</th>
              <th>What it means</th>
            </tr>
          </thead>
          <tbody>
            {kinds.map(([kind, n]) => (
              <tr key={kind}>
                <td>{kind}</td>
                <td>{n}</td>
                <td>{GUARDRAIL_KINDS[kind] ?? ""}</td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
    </>
  );
}
