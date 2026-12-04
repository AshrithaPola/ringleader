"""Start post-call workflows by hand (D37): for calls saved while Temporal was down, or to
re-run one. The voice runtime starts them itself at the end of each call.

    make postcall-start CALL=<call id>    # one call
    make postcall-start PENDING=50        # up to 50 saved calls with no crew result yet

A call whose workflow is already running is joined, not started twice. To re-analyse a call
whose result is stored for the current crew version, delete its call_analyses row first
(the crew is not paid for twice; a CREW_VERSION bump redoes every re-run call, D47).
"""

import argparse
import asyncio
import os
import sys

import psycopg

from postcall_models import CallEnded
from postcall_models.codec import encrypted_data_converter
from voice_runtime.postcall import TemporalCallEvents


def pending(dsn: str, limit: int) -> list[CallEnded]:
    with psycopg.connect(dsn) as conn:
        rows = conn.execute(
            "select c.id::text, c.customer_id, c.trace_id from calls c"
            " where not exists (select 1 from call_analyses a where a.call_id = c.id)"
            "   and exists (select 1 from transcript_turns t where t.call_id = c.id)"
            " order by c.ended_at limit %s",
            (limit,),
        ).fetchall()
    return [CallEnded(call_id=r[0], customer_id=r[1], trace_id=r[2]) for r in rows]


def one(dsn: str, call_id: str) -> list[CallEnded]:
    with psycopg.connect(dsn) as conn:
        row = conn.execute(
            "select id::text, customer_id, trace_id from calls where id = %s", (call_id,)
        ).fetchone()
    if row is None:
        sys.exit(f"postcall-start: no call {call_id}")
    return [CallEnded(call_id=row[0], customer_id=row[1], trace_id=row[2])]


async def start(events: list[CallEnded], address: str, namespace: str) -> None:
    trigger = TemporalCallEvents(address, namespace, data_converter=encrypted_data_converter())
    for ev in events:
        await trigger.call_ended(ev)
    print(f"post-call workflows started or joined: {len(events)}")


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    which = parser.add_mutually_exclusive_group(required=True)
    which.add_argument("--call")
    which.add_argument("--pending", type=int)
    args = parser.parse_args(argv)
    dsn = os.environ.get("DATABASE_URL")
    if not dsn:
        sys.exit("postcall-start: DATABASE_URL is not set")
    events = one(dsn, args.call) if args.call else pending(dsn, args.pending)
    asyncio.run(
        start(
            events,
            os.environ.get("TEMPORAL_ADDRESS") or "localhost:7233",
            os.environ.get("TEMPORAL_NAMESPACE") or "default",
        )
    )


if __name__ == "__main__":
    main()
