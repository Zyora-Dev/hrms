"""Ingest for the on-premise agent.

A terminal on a site with no fixed address cannot be dialled from here, so a
small agent on that LAN reads it and posts the log in over outbound HTTPS.
It signs in with a per-device key rather than an admin session: it has no
operator, it should be revocable on its own, and losing one key should not
cost anything but that device.

The key is `hrmsagt_<device id>_<secret>`. Carrying the id means we can find
the one row to check the secret against instead of trying every device.
"""

import secrets
from datetime import datetime, timedelta

from fastapi import APIRouter, Depends, HTTPException, Security, status
from fastapi.security import APIKeyHeader
from sqlalchemy.orm import Session

from app.db import get_db
from app.models import BiometricDevice
from app.schemas import AgentConfigOut, AgentPunchBatch, DeviceFetchResult
from app.security import hash_password, verify_password
from app.services import attendance_service as svc
from app.services import biometric, device_sync

router = APIRouter(prefix="/device-agent", tags=["device-agent"])

KEY_PREFIX = "hrmsagt"
HEADER = APIKeyHeader(name="X-Agent-Key", auto_error=False)

# How far back an agent reaches the first time, before any punch is on file.
FIRST_FETCH_DAYS = 30
POLL_SECONDS = 300


def issue_key(device_id: int) -> tuple[str, str]:
    """A fresh key for this device: the clear text, and what we store."""
    secret = secrets.token_urlsafe(32)
    return f"{KEY_PREFIX}_{device_id}_{secret}", hash_password(secret)


def current_device(
    key: str | None = Security(HEADER),
    db: Session = Depends(get_db),
) -> BiometricDevice:
    """The device this key belongs to, or 401.

    Every failure answers the same way. A caller guessing ids should not be
    able to tell a wrong secret from a device that does not exist.
    """
    denied = HTTPException(
        status.HTTP_401_UNAUTHORIZED,
        "Invalid agent key",
        headers={"WWW-Authenticate": "X-Agent-Key"},
    )
    if not key:
        raise denied

    prefix, _, rest = key.partition("_")
    raw_id, _, secret = rest.partition("_")
    if prefix != KEY_PREFIX or not raw_id.isdigit() or not secret:
        raise denied

    device = db.get(BiometricDevice, int(raw_id))
    if not device or not device.agent_key_hash:
        raise denied
    try:
        if not verify_password(secret, device.agent_key_hash):
            raise denied
    except ValueError as exc:  # stored hash is not bcrypt
        raise denied from exc

    device.agent_last_seen_at = datetime.now(svc.tz())
    db.commit()
    return device


@router.get("/config", response_model=AgentConfigOut)
def agent_config(device: BiometricDevice = Depends(current_device)):
    """Where the terminal is on the LAN, and where to resume from."""
    zone = svc.tz()
    since = device.last_punch_at or (
        datetime.now(zone) - timedelta(days=FIRST_FETCH_DAYS)
    )

    return AgentConfigOut(
        device_id=device.id,
        name=device.name,
        host=device.host,
        port=device.port,
        password=device.password,
        timeout_seconds=device.timeout_seconds,
        force_udp=device.force_udp,
        omit_ping=device.omit_ping,
        clear_after_fetch=device.clear_after_fetch,
        is_active=device.is_active,
        # The terminal keeps local wall-clock time, so hand back a cutoff in
        # the same terms rather than something the agent has to convert.
        since=since.astimezone(zone).replace(tzinfo=None),
        poll_seconds=POLL_SECONDS,
    )


@router.post("/punches", response_model=DeviceFetchResult)
def agent_punches(
    payload: AgentPunchBatch,
    device: BiometricDevice = Depends(current_device),
    db: Session = Depends(get_db),
):
    """File what the agent read off the terminal.

    Safe to repeat: a punch already stored is counted as a duplicate and
    dropped, so an agent that loses its reply can simply send again.
    """
    if payload.error and not payload.logs:
        device.last_error = payload.error[:255]
        db.commit()
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, payload.error)

    result = biometric.FetchResult(
        logs=[
            biometric.DeviceLog(
                user_id=log.user_id,
                punched_at=log.punched_at.replace(tzinfo=None),
                status=log.status,
                punch_type=log.punch_type,
            )
            for log in payload.logs
        ],
        info=(
            biometric.DeviceInfo(**payload.info.model_dump())
            if payload.info
            else biometric.DeviceInfo()
        ),
    )
    return device_sync.record(db, device, result)
