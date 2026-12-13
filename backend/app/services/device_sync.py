"""Filing a terminal's log, whoever did the reading.

The server dials devices it can reach. Devices behind a private line it
cannot, so an agent on that LAN reads them and posts the log in. Both paths
land here, so a punch is matched, stamped and deduplicated the same way
regardless of which side of the wire it was read from.
"""

from datetime import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import BiometricDevice, Employee
from app.schemas import DeviceFetchResult, PunchIn
from app.services import attendance_service as svc
from app.services import biometric


def employee_lookup(db: Session) -> dict[str, Employee]:
    """Device user id → employee, falling back to the employee code.

    Terminals store a number per person. Sites usually enrol people under
    their employee code, so both are accepted and the explicit mapping wins.
    """
    table: dict[str, Employee] = {}
    for employee in db.scalars(select(Employee)):
        if employee.employee_code:
            table.setdefault(employee.employee_code.strip().lower(), employee)
            # "EMP-0007" enrolled as "7" on the keypad.
            digits = employee.employee_code.strip().lstrip("0")
            trailing = "".join(ch for ch in employee.employee_code if ch.isdigit())
            for key in (digits, trailing, trailing.lstrip("0")):
                if key:
                    table.setdefault(key.lower(), employee)
    # Explicit mapping overwrites anything guessed above.
    for employee in db.scalars(
        select(Employee).where(Employee.device_user_id.is_not(None))
    ):
        key = (employee.device_user_id or "").strip().lower()
        if key:
            table[key] = employee
    return table


def record(
    db: Session,
    device: BiometricDevice,
    result: biometric.FetchResult,
) -> DeviceFetchResult:
    """Store a device's log and rebuild the attendance days it touches."""
    # Imported here: the punch pipeline lives in the router, and a service
    # that reached for one at import time would close the loop.
    from app.routers.attendance_router import store_punches

    zone = svc.tz()
    people = employee_lookup(db)
    items: list[PunchIn] = []
    unknown: list[str] = []

    for log in sorted(result.logs, key=lambda entry: entry.punched_at):
        employee = people.get(log.user_id.strip().lower())
        if employee is None:
            if log.user_id not in unknown:
                unknown.append(log.user_id)
            continue

        stamp = log.punched_at.replace(tzinfo=zone)
        items.append(
            PunchIn(
                employee_id=employee.id,
                punch_at=stamp,
                direction=biometric.direction_of(log),
                source="biometric",
                device_id=device.serial_number or device.name,
                # Same person, same second, same terminal is the same punch.
                external_id=f"{device.id}:{log.user_id}:{stamp:%Y%m%d%H%M%S}",
            )
        )

    stored = store_punches(db, items) if items else None

    device.last_sync_at = datetime.now(zone)
    if items:
        device.last_punch_at = max(item.punch_at for item in items)
    if result.info.serial_number:
        device.serial_number = result.info.serial_number
    if result.info.model:
        device.model = result.info.model
    device.last_error = (
        f"{len(unknown)} unknown device user(s): {', '.join(unknown[:5])}"
        if unknown
        else None
    )
    db.commit()

    return DeviceFetchResult(
        received=len(result.logs),
        stored=stored.stored if stored else 0,
        duplicates=stored.duplicates if stored else 0,
        unmatched=unknown,
        recomputed_days=stored.recomputed_days if stored else 0,
        first_punch_at=min((i.punch_at for i in items), default=None),
        last_punch_at=max((i.punch_at for i in items), default=None),
    )
