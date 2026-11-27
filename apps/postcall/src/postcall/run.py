"""Post-call batch job: run the Presidio pass over finished calls (D28).

    make postcall          # = uv run --package postcall --extra large-model --env-file .env python -m postcall.run
    [--limit N] [--customer ID]

Picks calls with turns that have been through the rule pass (`redacted = true`) but are not in
`redacted_transcripts` yet, redacts each turn, and writes the whole call in one transaction.
A call the pass fails on is logged and left for the next run; nothing half-written. Not
wired to Snowflake yet: that export will read only `redacted_transcripts`.
"""

import argparse
import json
import os
import sys
from functools import cache
from pathlib import Path

import psycopg
from loguru import logger

from postcall.presidio_pass import PresidioPass
from voice_runtime.config import Deployment, load_deployment

REPO = Path(__file__).resolve().parents[4]


@cache
def deployments() -> dict[str, Deployment]:
    found = {}
    for path in sorted(REPO.glob("deployments/*/deployment.yaml")):
        d = load_deployment(path)
        found[d.customer.id] = d
    return found


def pending_calls(
    conn: psycopg.Connection, limit: int, customer: str | None
) -> list[tuple[str, str]]:
    rows = conn.execute(
        """
        select c.id::text, c.customer_id from calls c
         where (%(customer)s::text is null or c.customer_id = %(customer)s)
           and exists (select 1 from transcript_turns t where t.call_id = c.id and t.redacted)
           and not exists (select 1 from redacted_transcripts r where r.call_id = c.id)
         order by c.ended_at
         limit %(limit)s
        """,
        {"customer": customer, "limit": limit},
    ).fetchall()
    return [(r[0], r[1]) for r in rows]


def process_call(
    conn: psycopg.Connection, call_id: str, customer_id: str, passes: dict[str, PresidioPass]
) -> int:
    d = deployments().get(customer_id)
    if d is None:
        raise LookupError(f"no deployment for customer {customer_id!r}")
    p = passes.setdefault(customer_id, PresidioPass(d))
    turns = conn.execute(
        "select seq, role, text, spoken_at from transcript_turns"
        " where call_id = %s and redacted order by seq",
        (call_id,),
    ).fetchall()
    with conn.transaction():
        for seq, role, text, spoken_at in turns:
            result = p.redact(text)
            conn.execute(
                "insert into redacted_transcripts"
                " (call_id, seq, customer_id, role, text, found, redactor, spoken_at)"
                " values (%s, %s, %s, %s, %s, %s, %s, %s)",
                (call_id, seq, customer_id, role, result.text, json.dumps(result.found),
                 p.version, spoken_at),
            )  # fmt: skip
    return len(turns)


def run(dsn: str, limit: int = 100, customer: str | None = None) -> dict[str, int]:
    done = failed = turns = 0
    passes: dict[str, PresidioPass] = {}
    with psycopg.connect(dsn, autocommit=True) as conn:
        for call_id, customer_id in pending_calls(conn, limit, customer):
            try:
                turns += process_call(conn, call_id, customer_id, passes)
                done += 1
            except Exception as e:  # leave it for the next run; never log transcript text
                failed += 1
                logger.error("post-call redaction failed", call_id=call_id, error=type(e).__name__)
    return {"calls": done, "turns": turns, "failed": failed}


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--limit", type=int, default=100)
    parser.add_argument("--customer")
    args = parser.parse_args(argv)
    dsn = os.environ.get("DATABASE_URL")
    if not dsn:
        sys.exit("postcall: DATABASE_URL is not set")
    print(json.dumps(run(dsn, args.limit, args.customer)))


if __name__ == "__main__":
    main()
