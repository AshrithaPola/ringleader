"""Entity accuracy (D43): did the agent capture and say the caller's details exactly right?

Scored separately from task success, one scorer per kind, because a call can "succeed" with
the wrong birthday or the wrong time. A scenario lists the true values under `expect.entities`:

    entities:
      name: Jordan Testwell          # every verification attempt's full_name, last one exact
      dob: "1980-01-02"              # the same for date_of_birth
      time: "2030-03-05 11:00"       # the booked or moved slot (local), and the read-back said it
      ids: {ticket_number: INC-004211, employee_id: E10234}   # tool arguments carrying these
      say_ids: [INC-004211]          # ids the agent must read out correctly

What the agent captured is read from the tool arguments the gateway received; what it said is
read from its own lines (fake: the script; live: the text sent to TTS). Spoken ids are compared
after undoing how they are read aloud ("I N C zero zero four two one one" is INC004211).
"""

import re
from datetime import datetime
from typing import Any

from evals.sim import Record
from voice_runtime.gateway import catalog
from voice_runtime.guardrail import atoms

DIGITS = {"zero": "0", "oh": "0", "o": "0", "one": "1", "two": "2", "three": "3", "four": "4",
          "five": "5", "six": "6", "seven": "7", "eight": "8", "nine": "9"}  # fmt: skip
FILLER = {"dash", "hyphen", "number", "-"}


def norm_name(value: str) -> str:
    return " ".join(re.sub(r"[^a-z\s]", "", value.lower()).split())


def norm_id(value: str) -> str:
    return re.sub(r"[^A-Z0-9]", "", value.upper())


def spoken_ids(text: str) -> list[str]:
    """Ids as they would be written, from how they are said: runs of single letters, digit words
    and alphanumeric tokens joined up ("ticket I N C dash zero zero 4211" -> INC004211)."""
    runs, current = [], ""
    for token in re.findall(r"[A-Za-z]+|\d+|-", text):
        low = token.lower()
        if low in DIGITS and (current or low not in {"o", "oh"}):
            current += DIGITS[low]
        elif len(token) == 1 and token.isalpha() and token.isupper():
            current += token
        elif token.isdigit() or (re.fullmatch(r"[A-Z]{2,5}", token) and not current):
            current += token.upper()
        elif low in FILLER and current:
            continue
        else:
            if current:
                runs.append(current)
            current = ""
    if current:
        runs.append(current)
    return runs


def _args(record: Record, key: str) -> list[str]:
    return [str(args[key]) for _, args, _, _ in record.tool_calls if key in args]


def _agent_lines(record: Record) -> list[str]:
    return [text for _, text in record.agent_said if not text.startswith("<call ")]


def captured(record: Record, key: str, want: str, norm: Any) -> tuple[bool | None, str]:
    """Every attempt carrying `key`: the last must be exact (a correction may come first)."""
    seen = _args(record, key)
    if not seen:
        return False, f"{key} never captured"
    right = [norm(v) == norm(want) for v in seen]
    detail = f"{sum(right)} of {len(seen)} attempts exact"
    return right[-1], detail + ("" if right[-1] else "; the last one was wrong")


def changed_slot(record: Record) -> tuple[int, datetime] | None:
    """The last successful booking or move, as (index in agent_said, local start time)."""
    changing = {t for t, e in catalog().items() if e.get("changes_records")}
    calls = [c for c in record.tool_calls if c[0] in changing and c[2] == 200]
    for tool, _, _, answer in reversed(calls):
        starts = (answer.get("appointment") or {}).get("starts_at")
        if starts:
            marks = [i for i, (_, t) in enumerate(record.agent_said) if t == f"<call {tool}>"]
            return (marks[-1] if marks else len(record.agent_said)), datetime.fromisoformat(starts)
    return None


def said_time(lines: list[str], when: datetime) -> bool:
    h12 = when.hour % 12 or 12
    want = {f"t:{when.hour:02d}:{when.minute:02d}", f"c:{h12}:{when.minute:02d}"}
    return any(want & atoms(line) for line in lines)
