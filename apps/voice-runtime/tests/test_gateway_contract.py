"""The real Python client against the real tool gateway and the seeded database.

Unit tests on each side check each side against the schema; this checks they agree with each
other over HTTP. Needs `make up && make seed` (the gateway runs in docker compose) or, in CI,
a gateway started from the build.
"""

import asyncio
import os
import uuid
from datetime import date, timedelta

import psycopg
import pytest

from voice_runtime.gateway import GatewayClient, GatewaySettings, ToolError

pytestmark = [pytest.mark.db, pytest.mark.gateway]


@pytest.fixture
def settings() -> GatewaySettings:
    try:
        return GatewaySettings.from_env(os.environ)
    except ValueError:
        pytest.fail("TOOL_GATEWAY_URL/TOKEN not set; run via `make test` after `make up`")


def _seeded_patient() -> tuple[str, str]:
    with psycopg.connect(os.environ["DATABASE_URL"]) as conn:
        row = conn.execute(
            "select first_name || ' ' || last_name, date_of_birth::text from patients p"
            " where customer_id = 'clinic-demo' and not exists (select 1 from patients q"
            "  where q.customer_id = p.customer_id and q.last_name = p.last_name"
            "  and q.first_name = p.first_name and q.date_of_birth = p.date_of_birth"
            "  and q.id <> p.id) order by mrn limit 1"
        ).fetchone()
    assert row, "no seeded patients; run make seed"
    return row[0], row[1]


def test_verify_search_book_cancel_round_trip(settings: GatewaySettings) -> None:
    name, dob = _seeded_patient()

    async def go() -> None:
        client = GatewayClient(settings, str(uuid.uuid4()))
        try:
            with pytest.raises(ToolError) as refused:
                await client.call("find_patient_appointments", {})
            assert refused.value.code == "verification_required"

            assert (await client.call("verify_caller", {"full_name": name, "date_of_birth": dob}))[
                "verified"
            ]
            start = (date.today() + timedelta(days=1)).isoformat()
            slots = (await client.call("search_open_slots", {"date_from": start, "limit": 3}))[
                "slots"
            ]
            assert slots, "no open slots in the next week; re-run make seed"
            key = f"contract-{uuid.uuid4()}"
            booking = {"slot_id": slots[0]["slot_id"], "idempotency_key": key}
            booked = await client.call("book_appointment", booking)
            assert await client.call("book_appointment", booking) == booked  # idempotent replay
            appointment_id = booked["appointment"]["appointment_id"]
            mine = await client.call("find_patient_appointments", {})
            assert appointment_id in {a["appointment_id"] for a in mine["appointments"]}
            cancelled = await client.call(
                "cancel_appointment",
                {"appointment_id": appointment_id, "idempotency_key": f"contract-{uuid.uuid4()}"},
            )
            assert cancelled["cancelled_appointment_id"] == appointment_id
        finally:
            await client.aclose()

    asyncio.run(go())


def test_wrong_token_is_refused(settings: GatewaySettings) -> None:
    async def go() -> None:
        bad = GatewaySettings(settings.url, "wrong-" + "x" * 32)
        client = GatewayClient(bad, str(uuid.uuid4()))
        try:
            with pytest.raises(ToolError) as e:
                await client.call("search_open_slots", {"date_from": date.today().isoformat()})
            assert e.value.code == "unauthorized"
        finally:
            await client.aclose()

    asyncio.run(go())
