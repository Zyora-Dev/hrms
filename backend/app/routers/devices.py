"""Biometric terminals: register them, test them, pull their punches."""

from datetime import datetime, timedelta

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app import audit
from app.db import get_db
from app.models import Admin, BiometricDevice
from app.routers.auth import current_admin
from app.routers.device_agent import issue_key
from app.schemas import (
    AgentKeyOut,
    DeviceCreate,
    DeviceFetchResult,
    DeviceOut,
    DeviceTestResult,
)
from app.services import attendance_service as svc
from app.services import biometric, device_sync

router = APIRouter(prefix="/devices", tags=["devices"])

# How far back a first fetch reaches when the device has never been synced.
FIRST_FETCH_DAYS = 30


def get_device(db: Session, device_id: int) -> BiometricDevice:
    device = db.get(BiometricDevice, device_id)
    if not device:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Device not found")
    return device


@router.get("", response_model=list[DeviceOut])
def list_devices(db: Session = Depends(get_db), _: Admin = Depends(current_admin)):
    return list(db.scalars(select(BiometricDevice).order_by(BiometricDevice.name)))


@router.post("", response_model=DeviceOut, status_code=status.HTTP_201_CREATED)
def create_device(
    payload: DeviceCreate,
    db: Session = Depends(get_db),
    _: Admin = Depends(current_admin),
):
    clash = db.scalar(
        select(BiometricDevice).where(
            func.lower(BiometricDevice.host) == payload.host.lower(),
            BiometricDevice.port == payload.port,
        )
    )
    if clash:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            f"{clash.name} is already registered on {payload.host}:{payload.port}",
        )

    device = BiometricDevice(**payload.model_dump())
    db.add(device)
    db.commit()
    db.refresh(device)
    return device


@router.put("/{device_id}", response_model=DeviceOut)
def update_device(
    device_id: int,
    payload: DeviceCreate,
    db: Session = Depends(get_db),
    _: Admin = Depends(current_admin),
):
    device = get_device(db, device_id)
    for field, value in payload.model_dump().items():
        setattr(device, field, value)
    db.commit()
    db.refresh(device)
    return device


@router.delete("/{device_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_device(
    device_id: int,
    db: Session = Depends(get_db),
    _: Admin = Depends(current_admin),
):
    db.delete(get_device(db, device_id))
    db.commit()


@router.post("/{device_id}/test", response_model=DeviceTestResult)
def test_device(
    device_id: int,
    db: Session = Depends(get_db),
    _: Admin = Depends(current_admin),
):
    """Say hello and report what the terminal says back."""
    device = get_device(db, device_id)

    try:
        info = biometric.test(device)
    except biometric.DeviceError as exc:
        device.last_error = str(exc)[:255]
        db.commit()
        return DeviceTestResult(reachable=False, message=str(exc))

    device.serial_number = info.serial_number
    device.model = info.model
    device.last_error = None
    db.commit()

    drift = None
    if info.device_time:
        # Terminals keep local wall-clock time with no zone, so compare
        # against the organisation's wall clock rather than UTC.
        here = datetime.now(svc.tz()).replace(tzinfo=None)
        drift = int(round((info.device_time - here).total_seconds() / 60))

    return DeviceTestResult(
        reachable=True,
        serial_number=info.serial_number,
        model=info.model,
        firmware=info.firmware,
        platform=info.platform,
        device_time=info.device_time,
        users=info.users,
        records=info.records,
        clock_drift_minutes=drift,
    )


@router.post("/{device_id}/fetch", response_model=DeviceFetchResult)
def fetch_device(
    device_id: int,
    db: Session = Depends(get_db),
    _: Admin = Depends(current_admin),
    full: bool = False,
):
    """Pull the log and file every punch, then rebuild the days they touch.

    Only punches newer than the last one already taken from this device are
    considered, unless `full` is set. Re-running is harmless either way: a
    punch already stored is dropped as a duplicate.
    """
    device = get_device(db, device_id)
    zone = svc.tz()

    since = None
    if not full:
        since = device.last_punch_at or (
            datetime.now(zone) - timedelta(days=FIRST_FETCH_DAYS)
        )
        since = since.astimezone(zone).replace(tzinfo=None)

    try:
        result = biometric.fetch(device, since)
    except biometric.DeviceError as exc:
        device.last_error = str(exc)[:255]
        db.commit()
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, str(exc)) from exc

    return device_sync.record(db, device, result)


@router.post("/{device_id}/agent-key", response_model=AgentKeyOut)
def create_agent_key(
    device_id: int,
    db: Session = Depends(get_db),
    _: Admin = Depends(current_admin),
):
    """Issue a key for this device's on-premise agent.

    Returned once and never again — only the hash is kept. Issuing a second
    key retires the first, which is how one is revoked or rotated.
    """
    device = get_device(db, device_id)
    key, device.agent_key_hash = issue_key(device.id)
    device.agent_last_seen_at = None
    audit.record(
        db,
        action="action",
        entity="biometric_device",
        entity_id=device.id,
        label=device.name,
        summary="Issued on-premise agent key",
        commit=False,
    )
    db.commit()
    return AgentKeyOut(device_id=device.id, agent_key=key)


@router.delete("/{device_id}/agent-key", status_code=status.HTTP_204_NO_CONTENT)
def revoke_agent_key(
    device_id: int,
    db: Session = Depends(get_db),
    _: Admin = Depends(current_admin),
):
    device = get_device(db, device_id)
    device.agent_key_hash = None
    device.agent_last_seen_at = None
    audit.record(
        db,
        action="action",
        entity="biometric_device",
        entity_id=device.id,
        label=device.name,
        summary="Revoked on-premise agent key",
        commit=False,
    )
    db.commit()


@router.post("/fetch-all", response_model=list[DeviceFetchResult])
def fetch_all(
    db: Session = Depends(get_db),
    _: Admin = Depends(current_admin),
):
    """Every active device in turn. One being offline does not stop the rest."""
    out = []
    for device in db.scalars(
        select(BiometricDevice).where(BiometricDevice.is_active.is_(True))
    ):
        try:
            out.append(fetch_device(device.id, db=db, _=_, full=False))
        except HTTPException:
            out.append(DeviceFetchResult())
    return out
