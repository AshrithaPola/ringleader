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


# -- the second customer, through the same gateway (D26) ---------------------------------------

HELPDESK_LOCAL_DEFAULT = "local-dev-only-helpdesk-token-0123456789abcdef"  # docker-compose.yml


@pytest.fixture
def helpdesk(settings: GatewaySettings) -> GatewaySettings:
    token = os.environ.get("TOOL_GATEWAY_TOKEN_IT_HELPDESK_DEMO", HELPDESK_LOCAL_DEFAULT)
    return GatewaySettings(settings.url, token)


def _seeded_employee() -> tuple[str, str]:
    with psycopg.connect(os.environ["DATABASE_URL"]) as conn:
        row = conn.execute(
            "select employee_number, right(phone_e164, 4) from employees e"
            " where customer_id = 'it-helpdesk-demo' and not exists (select 1 from employees o"
            "  where o.customer_id = e.customer_id and o.employee_number = e.employee_number"
            "  and o.id <> e.id) order by employee_number limit 1"
        ).fetchone()
    assert row, "no seeded employees; run make seed"
    return row[0], row[1]


def test_helpdesk_round_trip(helpdesk: GatewaySettings) -> None:
    number, last4 = _seeded_employee()

    async def go() -> None:
        client = GatewayClient(helpdesk, str(uuid.uuid4()))
        try:
            verified = await client.call(
                "verify_employee", {"employee_id": number, "phone_last4": last4}
            )
            assert verified["verified"]
            created = await client.call(
                "create_ticket",
                {"category": "vpn", "summary": "Contract test: VPN drops hourly",
                 "idempotency_key": f"contract-{uuid.uuid4()}"},
            )  # fmt: skip
            number_ = created["ticket"]["ticket_number"]
            found = await client.call("get_ticket_status", {"ticket_number": number_})
            assert [t["ticket_number"] for t in found["tickets"]] == [number_]
            reset = await client.call(
                "request_password_reset",
                {"system": "sso", "idempotency_key": f"contract-{uuid.uuid4()}"},
            )
            assert reset["status"] == "pending"
        finally:
            await client.aclose()
            with psycopg.connect(os.environ["DATABASE_URL"]) as conn:
                conn.execute(
                    "delete from tickets where summary = 'Contract test: VPN drops hourly'"
                )

    asyncio.run(go())


def test_customers_cannot_cross(settings: GatewaySettings, helpdesk: GatewaySettings) -> None:
    number, last4 = _seeded_employee()

    async def go() -> None:
        call_id = str(uuid.uuid4())
        as_helpdesk = GatewayClient(helpdesk, call_id)
        as_clinic = GatewayClient(settings, call_id)  # the clinic's token, same call id
        try:
            with pytest.raises(ToolError) as not_enabled:
                await as_clinic.call(
                    "verify_employee", {"employee_id": number, "phone_last4": last4}
                )
            assert not_enabled.value.code == "tool_not_enabled"
            await as_helpdesk.call("verify_employee", {"employee_id": number, "phone_last4": last4})
            with pytest.raises(ToolError) as crossed:
                await as_clinic.call("find_patient_appointments", {})
            assert crossed.value.code == "wrong_deployment"
        finally:
            await as_helpdesk.aclose()
            await as_clinic.aclose()

    asyncio.run(go())
