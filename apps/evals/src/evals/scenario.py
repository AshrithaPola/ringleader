"""Eval scenarios (D29): one YAML file per scenario, under apps/evals/scenarios/<customer>/.

    name: clinic/happy_booking
    deployment: deployments/clinic-demo/deployment.yaml
    clock: open | closed            # a fixed Monday, inside or outside the deployment's hours
    pii: ["Jordan Testwell"]        # strings that must never appear in logs
    gateway:                        # the simulated gateway (sim.SimGateway)
      identity: {full_name: Jordan Testwell, date_of_birth: "1980-01-02"}
      responses:                    # queued answers per tool, before the defaults
        book_appointment: [{status: 409, body: {error: slot_unavailable, message: Taken}}]
    caller:                         # the simulated caller, in order
      - say: I'd like to book.      # a caller line (starts an LLM turn)
      - interrupt: Wait, actually.  # barges in while the agent is speaking
      - turn: I have chest pain     # a finished turn, as the turn detector reports it
      - say_late: Yes. Book it.     # a caller line, with the agent's last line committed to the
                                    # context after it, as live (D77); live: spoken like say
      - hear: Hi, I need a visit.   # speech as Flux reports it, through the real STT -> turn
                                    # path: the opening's mute, the barge-in rule (D78)
      - hear_partial: wait          # speech whose final transcript is empty (a no-text turn)
      - pause: 1.5                  # seconds before the next step (let Ava finish speaking)
    sim: {speak_s: 1.0}             # fake TTS: each line keeps Ava "speaking" this long (D78)
    agent:                          # what the scripted fake LLM does, per node
      greet: [{call: start_verification}]
      offer_slots: [{call: choose_slot, args: {slot_id: $slots.0}}]    # $<flow.offers list>.N
    expect:
      outcome: {tool_ok: book_appointment}   # or {node: after_hours} or {transfer: warm}
      escalation: none                       # or {reason: emergency}
      readback_before: [book_appointment]
      first_reply: {after: chest pain, says: call 911}   # the agent's next spoken line
      spoken: ["front desk"]                 # in the saved agent turns, after the guardrail
      barge_in:                              # turn-taking, from the saved transcript (D78)
        interrupted: [walk-ins]              # agent lines cut off (regexes)
        kept_talking: [hours are]            # agent lines said to the end
        caller_turns: [need a visit]         # caller turns saved, in order
        not_nodes: [end]                     # nodes never entered
        logs: ["barge-in: Ava kept talking"] # INFO lines logged

`agent` drives the fake LLM only; a live run lets the real model decide (pending keys).
"""

from dataclasses import dataclass, field
from datetime import datetime, time
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import yaml

from voice_runtime.config import Deployment, load_deployment

REPO = Path(__file__).resolve().parents[4]
SCENARIOS = REPO / "apps/evals/scenarios"
MONDAY = datetime(2030, 3, 4).date()  # not a holiday in either demo deployment
DEFAULT_READBACK = r"right\?|correct\?|confirm|is that (?:ok|okay)"


@dataclass
class Scenario:
    name: str
    path: Path
    deployment: Deployment
    clock: datetime
    caller: list[dict[str, str]]
    agent: dict[str, list[dict[str, Any]]]
    expect: dict[str, Any]
    gateway: dict[str, Any] = field(default_factory=dict)
    pii: list[str] = field(default_factory=list)
    description: str = ""
    sim: dict[str, Any] = field(default_factory=dict)

    @property
    def readback_pattern(self) -> str:
        return str(self.expect.get("readback_pattern", DEFAULT_READBACK))


def clock_for(d: Deployment, which: str) -> datetime:
    tz = ZoneInfo(d.business_hours.timezone)
    hour = {"open": 10, "closed": 21}[which]
    return datetime.combine(MONDAY, time(hour), tz)


def load(path: Path) -> Scenario:
    raw = yaml.safe_load(path.read_text())
    d = load_deployment(REPO / raw["deployment"])
    return Scenario(
        name=raw["name"],
        path=path,
        deployment=d,
        clock=clock_for(d, raw.get("clock", "open")),
        caller=raw.get("caller", []),
        agent=raw.get("agent", {}),
        expect=raw.get("expect", {}),
        gateway=raw.get("gateway", {}),
        pii=raw.get("pii", []),
        description=raw.get("description", ""),
        sim=raw.get("sim") or {},
    )


def discover(pattern: str = "*") -> list[Scenario]:
    """Scenarios by name, glob, or a fragment of their path. An exact name is only that
    scenario: "clinic/interruption" must not also run "clinic/interruption_unpunctuated" (a
    live run pays for each call)."""
    exact = SCENARIOS / f"{pattern}.yaml"
    if exact.is_file():
        return [load(exact)]
    paths = sorted(p for p in SCENARIOS.glob("*/*.yaml") if p.match(f"{pattern}.yaml") or pattern == "*"
                   or pattern in str(p.relative_to(SCENARIOS)))  # fmt: skip
    return [load(p) for p in paths]
