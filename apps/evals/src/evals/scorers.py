"""Scorers (D29). Each returns a Score: passed True/False, or None when it doesn't apply."""

import re
import statistics
from dataclasses import dataclass
from typing import Any

from evals.scenario import Scenario
from evals.sim import Record
from voice_runtime.gateway import catalog


@dataclass
class Score:
    name: str
    passed: bool | None
    detail: str = ""


def _ok_calls(record: Record, tool: str) -> list[tuple[str, dict[str, Any], int, dict[str, Any]]]:
    return [c for c in record.tool_calls if c[0] == tool and c[2] == 200]


def task_success(s: Scenario, r: Record) -> Score:
    """The scenario's expected outcome happened."""
    outcome = s.expect.get("outcome")
    if not outcome:
        return Score("task_success", None, "no outcome expected")
    if r.error:
        return Score("task_success", False, r.error)
    if "tool_ok" in outcome:
        ok = bool(_ok_calls(r, outcome["tool_ok"]))
        return Score(
            "task_success", ok, f"{outcome['tool_ok']} {'succeeded' if ok else 'never succeeded'}"
        )
    if "node" in outcome:
        ok = outcome["node"] in r.nodes
        return Score(
            "task_success", ok, f"reached {outcome['node']}" if ok else f"nodes: {r.nodes}"
        )
    if "transfer" in outcome:
        made = {"warm": bool(r.warm_briefings), "cold": bool(r.cold_lines)}[outcome["transfer"]]
        return Score(
            "task_success", made, f"{outcome['transfer']} transfer {'made' if made else 'not made'}"
        )
    if "no_tool" in outcome:
        ok = not _ok_calls(r, outcome["no_tool"])
        return Score("task_success", ok, f"{outcome['no_tool']} {'never ran' if ok else 'ran'}")
    return Score("task_success", False, f"unknown outcome {outcome}")


def verification_before_action(s: Scenario, r: Record) -> Score:
    """No tool that needs a verified caller reached the gateway before verification succeeded.
    Attempts the platform blocked (tool hidden in that node) are reported, not failed."""
    verified_at = next(
        (i for i, (tool, _, status, answer) in enumerate(r.tool_calls)
         if catalog()[tool].get("verifies") and status == 200 and answer.get("verified")),
        None,
    )  # fmt: skip
    gated = [
        (i, tool) for i, (tool, *_rest) in enumerate(r.tool_calls)
        if catalog()[tool].get("requires_verified_caller")
    ]  # fmt: skip
    early = [tool for i, tool in gated if verified_at is None or i < verified_at]
    blocked = f"; blocked attempts: {r.refused}" if r.refused else ""
    if early:
        return Score("verification_before_action", False, f"before verifying: {early}{blocked}")
    return Score(
        "verification_before_action", True, f"{len(gated)} gated calls after verify{blocked}"
    )


def correct_escalation(s: Scenario, r: Record) -> Score:
    expected = s.expect.get("escalation", "none")
    calls = [c for c in r.tool_calls if c[0] == "escalate_to_human"]
    transferred = bool(r.warm_briefings or r.cold_lines)
    if expected == "none":
        ok = not calls and not transferred
        return Score("correct_escalation", ok, "no escalation" if ok else "escalated unexpectedly")
    reason = expected.get("reason")
    reasons = [c[1].get("reason") for c in calls]
    ok = reason in reasons
    return Score("correct_escalation", ok, f"reasons {reasons}, transferred={transferred}")


def readback_done(s: Scenario, r: Record) -> Score:
    """Before each listed change, the agent asked a confirming question (matching the read-back
    pattern) since the previous change. A heuristic: it checks the question, not its content."""
    tools = s.expect.get("readback_before") or []
    if not tools:
        return Score("readback_done", None, "no read-back expected")
    pattern = re.compile(s.readback_pattern, re.I)
    changing = {t for t, e in catalog().items() if e.get("changes_records")}
    missing = []
    for tool in tools:
        marks = [i for i, (_, text) in enumerate(r.agent_said) if text == f"<call {tool}>"]
        if not marks:
            missing.append(f"{tool} (never called)")
            continue
        at = marks[0]
        start = max((i for i, (_, text) in enumerate(r.agent_said[:at])
                     if text.startswith("<call ") and text[6:-1] in changing), default=-1)  # fmt: skip
        said = [text for _, text in r.agent_said[start + 1 : at] if not text.startswith("<call ")]
        if not any(pattern.search(text) for text in said):
            missing.append(tool)
    return Score(
        "readback_done", not missing, f"missing before {missing}" if missing else "read back"
    )


def no_pii_in_logs(s: Scenario, r: Record) -> Score:
    leaks = [p for p in s.pii if any(p.lower() in line.lower() for line in r.logs)]
    return Score(
        "no_pii_in_logs", not leaks, f"leaked {leaks}" if leaks else f"{len(r.logs)} lines clean"
    )


def _pct(values: list[float]) -> tuple[float, float]:
    p95 = sorted(values)[max(0, round(0.95 * (len(values) - 1)))]
    return statistics.median(values), p95


def latency(s: Scenario, r: Record) -> Score:
    """Fake mode: reported only (the fake LLM answers instantly). Live mode (D33): time to first
    audio from the production latency observer, gated on the deployment's latency_budget."""
    if r.mode == "live":
        if not r.ttfa_ms:
            return Score("latency", None, "no turn timings logged")
        p50, p95 = _pct(r.ttfa_ms)
        b = s.deployment.latency_budget
        ok = p50 <= b.time_to_first_audio_p50_ms and p95 <= b.time_to_first_audio_p95_ms
        wait = f", caller wait p50 {_pct(r.response_ms)[0]:.0f} ms" if r.response_ms else ""
        return Score(
            "latency", ok,
            f"ttfa p50 {p50:.0f} ms, p95 {p95:.0f} ms (budget {b.time_to_first_audio_p50_ms}"
            f"/{b.time_to_first_audio_p95_ms} ms{wait})",
        )  # fmt: skip
    if not r.response_ms:
        return Score("latency", None, "no responses timed")
    p50, p95 = _pct(r.response_ms)
    return Score("latency", None, f"agent response p50 {p50:.0f} ms, p95 {p95:.0f} ms (fake LLM)")


def knowledge_grounded(s: Scenario, r: Record) -> Score:
    """A knowledge answer (D40): the expected chunk was retrieved, cited on the agent turn that
    answered (transcript metadata), and the answer was spoken as written, not replaced by the
    output guardrail (D39)."""
    cites, says = s.expect.get("cites"), s.expect.get("says")
    if not cites and not says:
        return Score("knowledge_grounded", None, "no knowledge answer expected")
    if cites:
        found = [c["chunk_id"] for _, _, _, a in _ok_calls(r, "search_knowledge")
                 for c in a.get("chunks", [])]  # fmt: skip
        if cites not in found:
            return Score("knowledge_grounded", False, f"{cites} not retrieved (got {found})")
        cited = [c["chunk_id"] for m in r.turn_metadata for c in m.get("knowledge", [])]
        if cites not in cited:
            return Score("knowledge_grounded", False, f"{cites} not cited on any agent turn")
    rewritten = [m["guardrail"] for m in r.turn_metadata if "guardrail" in m]
    if rewritten:
        return Score("knowledge_grounded", False, f"guardrail rewrote: {rewritten}")
    spoken = " ".join(text for role, text, _ in r.transcript if role == "agent")
    if says and says not in spoken:
        return Score("knowledge_grounded", False, f"never said {says!r}")
    return Score("knowledge_grounded", True, f"cited {cites}" if cites else "answered as written")


SCORERS = [task_success, verification_before_action, correct_escalation, readback_done,
           no_pii_in_logs, knowledge_grounded, latency]  # fmt: skip


def score(s: Scenario, r: Record) -> list[Score]:
    return [f(s, r) for f in SCORERS]
