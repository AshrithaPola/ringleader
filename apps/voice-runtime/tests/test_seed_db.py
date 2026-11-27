"""Checks the seeded database. Needs `make up && make seed`."""

import os
from collections.abc import Iterator
from datetime import timedelta

import psycopg
import pytest

pytestmark = pytest.mark.db


@pytest.fixture
def conn() -> Iterator[psycopg.Connection]:
    url = os.environ.get("DATABASE_URL")
    if not url:
        pytest.fail("DATABASE_URL not set; run via `make test` after `make up && make seed`")
    with psycopg.connect(url) as c:
        yield c
        c.rollback()  # constraint tests never leave writes behind


def scalar(conn: psycopg.Connection, sql: str) -> object:
    row = conn.execute(sql).fetchone()
    assert row is not None
    return row[0]


def test_seed_loaded(conn: psycopg.Connection) -> None:
    assert scalar(conn, "select count(*) from providers where customer_id = 'clinic-demo'") == 3
    assert scalar(conn, "select count(*) from patients") == 40
    assert scalar(conn, "select count(*) from appointment_slots where starts_at > now()") > 0
    assert scalar(conn, "select count(*) from appointments where status = 'booked'") > 0


def test_seed_is_obviously_synthetic(conn: psycopg.Connection) -> None:
    assert scalar(conn, "select count(*) from patients where mrn not like 'DEMO-%'") == 0
    assert scalar(conn, "select count(*) from patients where phone_e164 !~ '^\\+120255501'") == 0
    assert scalar(conn, "select count(*) from patients where email not like '%@example.com'") == 0


def test_helpdesk_seed_is_loaded_and_obviously_synthetic(conn: psycopg.Connection) -> None:
    where = "where customer_id = 'it-helpdesk-demo'"
    assert scalar(conn, f"select count(*) from employees {where}") == 30
    assert scalar(conn, f"select count(*) from tickets {where}") > 0
    assert (
        scalar(conn, f"select count(*) from employees {where} and phone_e164 !~ '^\\+1312555'") == 0
    )
    assert (
        scalar(conn, f"select count(*) from employees {where} and email not like '%@example.com'")
        == 0
    )
    # Tenants don't mix: no clinic rows point at helpdesk rows or the other way round.
    assert scalar(conn, "select count(*) from tickets t join employees e on e.id = t.employee_id"
                        " where t.customer_id <> e.customer_id") == 0  # fmt: skip


def test_cannot_double_book_a_slot(conn: psycopg.Connection) -> None:
    row = conn.execute(
        "select slot_id, patient_id from appointments where status = 'booked' limit 1"
    ).fetchone()
    assert row is not None
    with pytest.raises(psycopg.errors.UniqueViolation):
        conn.execute(
            "insert into appointments (customer_id, patient_id, slot_id) values ('clinic-demo', %s, %s)",
            (row[1], row[0]),
        )


def test_provider_slots_cannot_overlap(conn: psycopg.Connection) -> None:
    row = conn.execute("select provider_id, starts_at from appointment_slots limit 1").fetchone()
    assert row is not None
    provider_id, starts_at = row
    with pytest.raises(psycopg.errors.ExclusionViolation):
        conn.execute(
            "insert into appointment_slots (customer_id, provider_id, starts_at, ends_at, visit_type)"
            " values ('clinic-demo', %s, %s, %s, 'in_person')",
            (provider_id, starts_at + timedelta(minutes=10), starts_at + timedelta(minutes=40)),
        )
