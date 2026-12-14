"""Import employees from an eSSL eTimeTrack employee export.

The export only carries a handful of usable fields, so this creates minimal
records: name, department, designation, device code and joining date. Every
other column on the employee is left for someone to fill in later.

Departments and designations are created on demand, matched case- and
spacing-insensitively so "SR. ASSOCIATE" and "Sr. Associate" land on one row.

Existing employees are matched by code and updated in place, so re-running the
same file is safe.

Usage: python -m scripts.import_employees <csv-path> [email-domain]
"""

import csv
import re
import sys
from datetime import date, datetime

from sqlalchemy import select

from app.db import Base, SessionLocal, engine
from app.models import Department, Designation, Employee
import app.models  # noqa: F401

# The export writes these in place of a blank date.
PLACEHOLDER_DATES = {date(1900, 1, 1), date(3000, 1, 1)}

EMPLOYMENT_TYPES = {
    "permanent": "full_time",
    "full time": "full_time",
    "part time": "part_time",
    "contract": "contract",
    "trainee": "intern",
    "intern": "intern",
    "consultant": "consultant",
}

STATUSES = {
    "working": "active",
    "active": "active",
    "probation": "probation",
    "notice": "notice_period",
    "resigned": "resigned",
    "terminated": "terminated",
}

GENDERS = {"male": "male", "female": "female"}


def clean(value: str | None) -> str | None:
    """Trim and collapse inner whitespace; blank becomes None."""
    if value is None:
        return None
    collapsed = re.sub(r"\s+", " ", value).strip()
    return collapsed or None


def parse_date(value: str | None) -> date | None:
    text = clean(value)
    if not text:
        return None
    for fmt in ("%d-%m-%Y", "%d/%m/%Y", "%Y-%m-%d"):
        try:
            parsed = datetime.strptime(text, fmt).date()
        except ValueError:
            continue
        return None if parsed in PLACEHOLDER_DATES else parsed
    return None


def split_name(full: str) -> tuple[str, str | None, str]:
    """Split "ABDUL CADER" into given and family names.

    Single-word names are common in this data, and the employee record demands
    a surname, so those get a dash rather than a guess.
    """
    parts = full.split()
    if len(parts) == 1:
        return parts[0][:80], None, "-"
    first, *middle, last = parts
    joined = " ".join(middle) or None
    return first[:80], (joined[:80] if joined else None), last[:80]


class Lookup:
    """Get-or-create cache for a name-keyed reference table."""

    def __init__(self, db, model):
        self.db = db
        self.model = model
        self.rows = {r.name.casefold(): r for r in db.scalars(select(model))}
        self.created: list[str] = []

    def resolve(self, name: str | None):
        if not name:
            return None
        key = name.casefold()
        row = self.rows.get(key)
        if row is None:
            row = self.model(name=name[:120])
            self.db.add(row)
            self.db.flush()
            self.rows[key] = row
            self.created.append(name)
        return row


def main() -> None:
    if not 2 <= len(sys.argv) <= 3:
        sys.exit("Usage: python -m scripts.import_employees <csv-path> [email-domain]")

    path = sys.argv[1]
    # Not ".local" or ".invalid": both are reserved names that EmailStr rejects,
    # which would make every employee row fail validation on read.
    domain = (sys.argv[2] if len(sys.argv) == 3 else "amaari.spectrasaas.in").lstrip("@")

    Base.metadata.create_all(engine)

    created = updated = skipped = 0

    with open(path, newline="", encoding="utf-8-sig") as handle, SessionLocal() as db:
        departments = Lookup(db, Department)
        designations = Lookup(db, Designation)
        taken_emails = {
            e.lower() for e in db.scalars(select(Employee.work_email)) if e
        }

        for line, row in enumerate(csv.DictReader(handle), start=2):
            code = clean(row.get("EmployeeCode"))
            name = clean(row.get("EmployeeName"))
            if not code or not name:
                print(f"  line {line}: no code or name, skipped")
                skipped += 1
                continue

            code = code.upper()[:20]
            first, middle, last = split_name(name)
            fields = dict(
                first_name=first,
                middle_name=middle,
                last_name=last,
                gender=GENDERS.get((clean(row.get("Gender")) or "").casefold()),
                department_id=getattr(
                    departments.resolve(clean(row.get("Department"))), "id", None
                ),
                designation_id=getattr(
                    designations.resolve(clean(row.get("Designation"))), "id", None
                ),
                employment_type=EMPLOYMENT_TYPES.get(
                    (clean(row.get("EmploymentType")) or "").casefold(), "full_time"
                ),
                work_location=(clean(row.get("Location")) or None),
                status=STATUSES.get(
                    (clean(row.get("Status")) or "").casefold(), "active"
                ),
                device_user_id=clean(row.get("DeviceCode")),
            )

            joined = parse_date(row.get("DOJ"))
            exited = parse_date(row.get("DOR"))
            # DOC is the confirmation date, i.e. the day probation ended.
            confirmed = parse_date(row.get("DOC"))

            employee = db.scalar(
                select(Employee).where(Employee.employee_code == code)
            )
            if employee:
                for key, value in fields.items():
                    setattr(employee, key, value)
                # Only overwrite dates the export actually knows.
                if joined:
                    employee.date_of_joining = joined
                if exited:
                    employee.date_of_exit = exited
                if confirmed:
                    employee.probation_end_date = confirmed
                updated += 1
                continue

            email = f"{code.lower()}@{domain}"
            if email in taken_emails:
                print(f"  line {line}: {email} already in use, skipped")
                skipped += 1
                continue
            taken_emails.add(email)

            db.add(
                Employee(
                    employee_code=code,
                    work_email=email,
                    # The export has no real joining date for most people; a
                    # record cannot exist without one, so today stands in.
                    date_of_joining=joined or date.today(),
                    date_of_exit=exited,
                    probation_end_date=confirmed,
                    **fields,
                )
            )
            created += 1

        db.commit()

        print(f"Created {created}, updated {updated}, skipped {skipped}")
        if departments.created:
            print(f"New departments: {', '.join(sorted(departments.created))}")
        if designations.created:
            print(f"New designations: {', '.join(sorted(designations.created))}")


if __name__ == "__main__":
    main()
