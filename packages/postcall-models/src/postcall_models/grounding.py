"""What a call actually changed, from its tool log, and a check that the crew's text agrees.

The tool log (tool_audit_log, D34) is the truth about a call: a booking happened only if the
tool that books returned ok. The crew is told that in its prompts, and this module checks its
output afterwards: a summary or follow-up that says something was booked, moved, cancelled,
opened or sent with no successful tool behind it is flagged (`contradictions`).

The claim names are the tool contract's `backs_claims` vocabulary (packages/tool-schema), the
same the live guardrail uses (D39); which tool backs which claim comes with each ToolEvent, so
nothing here names a customer or a tool.
"""

import re
from collections.abc import Iterable, Mapping, Sequence
from typing import Protocol

# Written about the call, in the third person or passive: "Appointment booked for Tuesday",
# "the caller was rescheduled", "a ticket was opened". Matched per clause.
CLAIMS: dict[str, re.Pattern[str]] = {
    name: re.compile(pattern, re.I)
    for name, pattern in {
        "booked": r"\b(?:booked|scheduled|reserved)\b|\bbooking (?:was |is |has been )?"
        r"(?:made|confirmed|completed)\b",
        "rescheduled": r"\brescheduled\b|\bmoved (?:the |their |his |her |your )?appointment\b"
        r"|\bappointment (?:was |is |has been )?moved\b",
        "cancelled": r"\bcancell?ed\b|\bcancellation (?:was |is |has been )?"
        r"(?:made|confirmed|completed|done)\b",
        "ticket_created": r"\bticket\b[^.;]*\b(?:created|opened|logged|raised|submitted|filed)\b"
        r"|\b(?:created|opened|logged|raised|submitted|filed)\b[^.;]*\bticket\b",
        "reset_requested": r"\breset\b[^.;]*\b(?:was |is |has been )(?:requested|submitted|sent"
        r"|initiated)\b|\b(?:submitted|sent|initiated|triggered)\b[^.;]*\breset\b",
    }.items()
}  # fmt: skip
# Before the claim in the same clause, these make it a wish, an attempt or a negation.
NOT_DONE = re.compile(
    r"\b(?:not|no|never|nothing|unable|without|failed|fails|wanted|wants|want|wanting|asked"
    r"|asking|asks|tried|trying|tries|attempted|attempting|requested|requesting|hoping|hoped"
    r"|would|to be|declined|refused|before|if|once|until|already|could|can|will|should|needs?"
    r"|offered|offer|instead of|rather than)\b|n't\b",
    re.I,
)
CLAUSE = re.compile(r"[.;:!?\n]|,\s*(?:but|however|although|though)\b|\bbut\b", re.I)


class Event(Protocol):
    @property
    def tool(self) -> str: ...
    @property
    def outcome(self) -> str: ...
    @property
    def changes_records(self) -> bool: ...
    @property
    def backs_claims(self) -> list[str]: ...


class Happened(Protocol):
    """A runtime call event (CallEvent, D76)."""

    @property
    def kind(self) -> str: ...
    @property
    def name(self) -> str: ...
    @property
    def outcome(self) -> str: ...
    @property
    def reason(self) -> str | None: ...


def done(events: Iterable[Event]) -> list[str]:
    """Claims a successful tool in this call backs, in the order they first happened."""
    out: list[str] = []
    for e in events:
        if e.outcome == "ok":
            out += [c for c in e.backs_claims if c not in out]
    return out


def changed_records(events: Iterable[Event]) -> bool:
    """Did any tool that changes a record succeed in this call?"""
    return any(e.changes_records and e.outcome == "ok" for e in events)


def facts(events: Sequence[Event], call_events: Sequence[Happened] = ()) -> str:
    """The call's outcome as the tool log has it, and any transfer to a person the runtime
    recorded (D76), for the crew's prompts."""
    ok = [e.tool for e in events if e.changes_records and e.outcome == "ok"]
    failed = [f"{e.tool} ({e.outcome})" for e in events if e.changes_records and e.outcome != "ok"]
    lines = []
    if ok:
        claims = ", ".join(done(events)) or "a change"
        lines.append(f"Record changes that succeeded: {', '.join(ok)} (so: {claims}).")
    else:
        lines.append(
            "No record was changed in this call: nothing was booked, rescheduled, cancelled, "
            "created or sent, whatever was said."
        )
    if failed:
        lines.append(f"Tried but did not succeed: {', '.join(failed)}.")
    lines += [transfer_fact(e) for e in call_events if e.kind == "transfer"]
    return "\n".join(lines)


TRANSFER_OUTCOMES = {
    "started": "was started: the call went to a person (a warm transfer leaves no line in the "
    "transcript)",
    "failed": "failed: the call stayed with the assistant",
    "not_started": "was not started (closed, or no transfer available)",
}


def transfer_fact(e: Happened) -> str:
    why = f" (reason: {e.reason})" if e.reason else ""
    how = TRANSFER_OUTCOMES.get(e.outcome, e.outcome)
    return f"A {e.name.replace('_', ' ')} transfer to a person{why} {how}."


def claims_in(text: str) -> list[str]:
    """Actions the text states as done (not wished, offered, tried or negated)."""
    found: list[str] = []
    for clause in CLAUSE.split(text):
        for name, pattern in CLAIMS.items():
            m = pattern.search(clause)
            if m and not NOT_DONE.search(clause[: m.start()]) and name not in found:
                found.append(name)
    return found


def contradictions(texts: Mapping[str, str | None], events: Sequence[Event]) -> list[str]:
    """Each text field that states an action no successful tool in this call backs."""
    backed = set(done(events))
    out = []
    for field, text in texts.items():
        for claim in claims_in(text or ""):
            if claim not in backed:
                out.append(f"{field} says {claim}, but no tool that backs it succeeded")
    return out
