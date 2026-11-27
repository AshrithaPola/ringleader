"""Load synthetic data for every deployment (or the ones named). Idempotent per tenant.

The generator is picked by the deployment's `customer.vertical` (clinic data for healthcare,
employees and tickets for it_helpdesk). This is seed tooling, not runtime code.

The schema belongs to the tool gateway's migrations (apps/tool-gateway/migrations); run
`make migrate` first (`make seed` does).

All people are fictional: phone numbers use the reserved 555-01xx range, emails use
example.com, MRNs are prefixed DEMO-. Data is deterministic for a given run date.

    uv run --env-file .env python scripts/seed/seed.py [deployments/<customer>/deployment.yaml ...]
"""

import os
import random
import sys
from datetime import date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import psycopg

from voice_runtime.config import Deployment, load_deployment

REPO = Path(__file__).resolve().parents[2]
SLOT_MINUTES = 30
DAYS_AHEAD = 14
DAYS_BACK = 30

PROVIDERS = [
    ("Dr. Adaeze Okafor", "Family Medicine", True),
    ("Dr. Erik Lindqvist", "Internal Medicine", True),
    ("Dr. Sofia Ramirez", "Pediatrics", True),
]
FIRST = [
    "Jordan",
    "Priya",
    "Marcus",
    "Elena",
    "Wei",
    "Aisha",
    "Tomas",
    "Grace",
    "Kenji",
    "Fatima",
    "Liam",
    "Noor",
    "Diego",
    "Hannah",
    "Samuel",
    "Mei",
    "Oluwaseun",
    "Clara",
    "Ravi",
    "Isabel",
]
LAST = [
    "Testwell",
    "Sampleton",
    "Demoreaux",
    "Fakhoury",
    "Mockridge",
    "Placeholder",
    "Synthwood",
    "Exampleby",
    "Notreal",
    "Fictiona",
]
REASONS = [
    "Annual physical",
    "Follow-up visit",
    "Flu shot",
    "Medication review",
    "Sick visit",
    "Well-child check",
    "Blood pressure check",
    None,
]


def slot_starts(d: Deployment, today: date, days: range) -> list[tuple[datetime, datetime]]:
    tz = ZoneInfo(d.business_hours.timezone)
    holidays = set(d.business_hours.holidays or [])
    out = []
    for offset in days:
        day = today + timedelta(days=offset)
        if day in holidays:
            continue
        ranges = getattr(d.business_hours.weekly, day.strftime("%a").lower())
        for r in ranges:
            start = datetime.combine(day, time.fromisoformat(r.open), tz)
            close = datetime.combine(day, time.fromisoformat(r.close), tz)
            while start + timedelta(minutes=SLOT_MINUTES) <= close:
                out.append((start, start + timedelta(minutes=SLOT_MINUTES)))
                start += timedelta(minutes=SLOT_MINUTES)
    return out


DEPARTMENTS = ["Operations", "Finance", "Dispatch", "Warehouse", "Sales", "HR"]
TICKET_SUMMARIES = [
    ("vpn", "VPN disconnects every hour"),
    ("email", "Outlook won't open shared mailbox"),
    ("hardware", "Docking station not detecting monitors"),
    ("software", "Need the routing app installed"),
    ("wifi", "Laptop can't join BLF-Corp on floor 3"),
    ("access", "Need access to the dispatch reports folder"),
]


def seed_helpdesk(conn: psycopg.Connection, d: Deployment, today: date) -> dict[str, int]:
    """Fictional employees (555-01xx phones, example.com emails) and some of their tickets."""
    rng = random.Random(7)
    cid = d.customer.id
    for table in ("password_reset_requests", "tickets", "employees"):
        conn.execute(f"delete from {table} where customer_id = %s", (cid,))
    employees = []
    for i in range(30):
        first, last = rng.choice(FIRST), rng.choice(LAST)
        row = conn.execute(
            "insert into employees (customer_id, employee_number, first_name, last_name,"
            " phone_e164, email, department) values (%s, %s, %s, %s, %s, %s, %s) returning id",
            (
                cid,
                f"E{10001 + i}",
                first,
                last,
                f"+1312555{100 + i:04d}",
                f"{first}.{last}.{i}@example.com".lower(),
                rng.choice(DEPARTMENTS),
            ),
        ).fetchone()
        employees.append(row[0])  # type: ignore[index]
    tickets = 0
    for emp in rng.sample(employees, 15):
        category, summary = rng.choice(TICKET_SUMMARIES)
        conn.execute(
            "insert into tickets (customer_id, employee_id, category, priority, status, summary,"
            " created_via, created_at) values (%s, %s, %s, %s, %s, %s, %s, %s)",
            (
                cid,
                emp,
                category,
                rng.choice(["low", "normal", "normal", "high"]),
                rng.choice(["open", "in_progress", "waiting_on_user", "resolved"]),
                summary,
                rng.choice(["portal", "email", "technician"]),
                datetime.combine(today, time(9)) - timedelta(days=rng.randrange(1, 20)),
            ),
        )
        tickets += 1
    return {"employees": len(employees), "tickets": tickets}


def seed(conn: psycopg.Connection, d: Deployment, today: date) -> dict[str, int]:
    rng = random.Random(42)
    cid = d.customer.id
    # Children first; providers cascade to slots, patients cascade to appointments.
    conn.execute("delete from appointments where customer_id = %s", (cid,))
    conn.execute("delete from appointment_slots where customer_id = %s", (cid,))
    conn.execute("delete from patients where customer_id = %s", (cid,))
    conn.execute("delete from providers where customer_id = %s", (cid,))

    provider_ids = [
        conn.execute(
            "insert into providers (customer_id, full_name, specialty, accepts_new_patients)"
            " values (%s, %s, %s, %s) returning id",
            (cid, *p),
        ).fetchone()[0]  # type: ignore[index]
        for p in PROVIDERS
    ]

    patient_ids = []
    for i in range(40):
        first, last = rng.choice(FIRST), rng.choice(LAST)
        dob = date(1940, 1, 1) + timedelta(days=rng.randrange(365 * 80))
        row = conn.execute(
            "insert into patients (customer_id, mrn, first_name, last_name, date_of_birth,"
            " phone_e164, email) values (%s, %s, %s, %s, %s, %s, %s) returning id",
            (
                cid,
                f"DEMO-{i + 1:06d}",
                first,
                last,
                dob,
                f"+1202555{100 + i:04d}",
                f"{first}.{last}.{i}@example.com".lower(),
            ),
        ).fetchone()
        patient_ids.append(row[0])  # type: ignore[index]

    counts = {
        "providers": len(provider_ids),
        "patients": len(patient_ids),
        "slots": 0,
        "appointments": 0,
    }
    windows = [(range(-DAYS_BACK, 0), True), (range(1, DAYS_AHEAD + 1), False)]
    for days, past in windows:
        for starts_at, ends_at in slot_starts(d, today, days):
            for pid in provider_ids:
                visit = "telehealth" if rng.random() < 0.2 else "in_person"
                slot_id = conn.execute(
                    "insert into appointment_slots (customer_id, provider_id, starts_at, ends_at,"
                    " visit_type) values (%s, %s, %s, %s, %s) returning id",
                    (cid, pid, starts_at, ends_at, visit),
                ).fetchone()[0]  # type: ignore[index]
                counts["slots"] += 1
                if rng.random() > (0.7 if past else 0.35):
                    continue
                status = (
                    rng.choices(["completed", "cancelled", "no_show"], [85, 10, 5])[0]
                    if past
                    else "booked"
                )
                conn.execute(
                    "insert into appointments (customer_id, patient_id, slot_id, status, reason,"
                    " booked_via, cancelled_at) values (%s, %s, %s, %s, %s, %s, %s)",
                    (
                        cid,
                        rng.choice(patient_ids),
                        slot_id,
                        status,
                        rng.choice(REASONS),
                        rng.choice(["phone_agent", "front_desk", "portal"]),
                        starts_at - timedelta(days=1) if status == "cancelled" else None,
                    ),
                )
                counts["appointments"] += 1
    return counts


SEEDERS = {"healthcare": seed, "it_helpdesk": seed_helpdesk}


def main() -> None:
    paths = [Path(p) for p in sys.argv[1:]] or sorted(REPO.glob("deployments/*/deployment.yaml"))
    with psycopg.connect(os.environ["DATABASE_URL"]) as conn:  # commits on clean exit
        applied = conn.execute("select to_regclass('pgmigrations') is not null").fetchone()
        if not applied or not applied[0]:
            sys.exit("no schema: run `make migrate` first (apps/tool-gateway/migrations)")
        for path in paths:
            d = load_deployment(path)
            seeder = SEEDERS.get(d.customer.vertical)
            if seeder is None:
                print(f"{d.customer.id}: no synthetic data for vertical {d.customer.vertical}")
                continue
            today = datetime.now(ZoneInfo(d.business_hours.timezone)).date()
            counts = seeder(conn, d, today)
            print(f"seeded {d.customer.id}: " + ", ".join(f"{v} {k}" for k, v in counts.items()))


if __name__ == "__main__":
    main()
