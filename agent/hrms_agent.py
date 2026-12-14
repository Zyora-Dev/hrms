"""HRMS on-premise attendance agent.

Runs on a PC inside the client's network, beside the eSSL / ZKTeco terminal.

The terminal sits on a LAN with no fixed public address, so the server cannot
dial it. This agent closes that gap from the inside: it asks the server where
the terminal is, reads the punch log off it over TCP 4370, and posts the log
back out over HTTPS. Every connection it makes is outbound, so the site needs
no static IP, no port forward and no inbound firewall rule.

It replaces eSSL's own eTimeTrack Lite, which would otherwise have to run on
that PC and keep the attendance data there.

Usage:
    python hrms_agent.py                 # run forever
    python hrms_agent.py --once          # one cycle, then exit
    python hrms_agent.py --test          # check both ends, change nothing
    python hrms_agent.py --config C:\\hrms-agent\\agent.ini
"""

from __future__ import annotations

import argparse
import configparser
import logging
import logging.handlers
import os
import sys
import time
from datetime import datetime
from pathlib import Path

try:
    import requests
except ImportError:  # pragma: no cover - a plain install problem
    sys.exit("requests is not installed. Run: pip install -r requirements.txt")

try:
    from zk import ZK
except ImportError:  # pragma: no cover
    sys.exit("pyzk is not installed. Run: pip install -r requirements.txt")


log = logging.getLogger("hrms-agent")

# The server caps a batch at 5000. Stay well under it: a smaller post is
# quicker to retry on a thin line, and the server discards repeats anyway, so
# re-sending a chunk after a lost reply costs nothing.
CHUNK = 500

# Used when the server cannot be reached and so has not told us its interval.
FALLBACK_POLL_SECONDS = 300

# A failing cycle should not hammer the server; back off up to this long.
MAX_BACKOFF_SECONDS = 1800


class ServerError(RuntimeError):
    """The HRMS server could not be reached, or refused us."""


class DeviceError(RuntimeError):
    """The terminal could not be reached or refused the conversation."""


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


class Config:
    def __init__(self, path: Path) -> None:
        parser = configparser.ConfigParser()
        if not parser.read(path, encoding="utf-8"):
            raise SystemExit(
                f"No config at {path}. Copy agent.example.ini to agent.ini "
                f"and fill in server_url and agent_key."
            )

        section = parser["hrms"] if parser.has_section("hrms") else parser["DEFAULT"]

        # Environment wins over the file so a service wrapper can supply the
        # key without rewriting a file an operator may also be editing.
        self.server_url = (
            os.getenv("HRMS_SERVER_URL") or section.get("server_url", "")
        ).strip().rstrip("/")
        self.agent_key = (
            os.getenv("HRMS_AGENT_KEY") or section.get("agent_key", "")
        ).strip()
        self.verify_tls = section.getboolean("verify_tls", fallback=True)
        self.http_timeout = section.getint("http_timeout_seconds", fallback=30)

        log_file = (section.get("log_file", "") or "").strip()
        self.log_file = Path(log_file) if log_file else Path("hrms-agent.log")
        if not self.log_file.is_absolute():
            self.log_file = path.parent / self.log_file

        if not self.server_url:
            raise SystemExit("server_url is not set in the config.")
        if not self.agent_key:
            raise SystemExit("agent_key is not set in the config.")


def setup_logging(path: Path, verbose: bool) -> None:
    fmt = logging.Formatter("%(asctime)s  %(levelname)-7s %(message)s")

    console = logging.StreamHandler(sys.stdout)
    console.setFormatter(fmt)
    log.addHandler(console)

    try:
        rotating = logging.handlers.RotatingFileHandler(
            path, maxBytes=2_000_000, backupCount=5, encoding="utf-8"
        )
        rotating.setFormatter(fmt)
        log.addHandler(rotating)
    except OSError as exc:
        print(f"Cannot write {path} ({exc}); logging to the console only.")

    log.setLevel(logging.DEBUG if verbose else logging.INFO)


# ---------------------------------------------------------------------------
# Server
# ---------------------------------------------------------------------------


class Server:
    def __init__(self, cfg: Config) -> None:
        self.base = f"{cfg.server_url}/device-agent"
        self.verify = cfg.verify_tls
        self.timeout = cfg.http_timeout
        self.session = requests.Session()
        self.session.headers.update(
            {"X-Agent-Key": cfg.agent_key, "User-Agent": "hrms-agent/1.0"}
        )

    def config(self) -> dict:
        try:
            response = self.session.get(
                f"{self.base}/config", timeout=self.timeout, verify=self.verify
            )
        except requests.RequestException as exc:
            raise ServerError(f"Could not reach the server — {exc}") from exc

        if response.status_code == 401:
            raise ServerError(
                "The server rejected the agent key. Re-issue it from the "
                "device in HRMS and paste the new one into the config."
            )
        if response.status_code >= 400:
            raise ServerError(
                f"Server returned {response.status_code}: {response.text[:200]}"
            )
        return response.json()

    def post(self, payload: dict) -> dict:
        try:
            response = self.session.post(
                f"{self.base}/punches",
                json=payload,
                timeout=self.timeout,
                verify=self.verify,
            )
        except requests.RequestException as exc:
            raise ServerError(f"Could not post to the server — {exc}") from exc

        # A reported terminal fault comes back as 502 by design; the server has
        # already filed it against the device, so that is a delivered message,
        # not a failure of ours.
        if response.status_code == 502 and payload.get("error"):
            return {}
        if response.status_code == 401:
            raise ServerError("The server rejected the agent key while posting punches.")
        if response.status_code >= 400:
            raise ServerError(
                f"Server returned {response.status_code}: {response.text[:200]}"
            )
        return response.json()


# ---------------------------------------------------------------------------
# Terminal
# ---------------------------------------------------------------------------


def _clip(value, limit: int = 64) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text[:limit] or None


def _connect(cfg: dict):
    client = ZK(
        cfg["host"],
        port=int(cfg["port"]),
        timeout=int(cfg["timeout_seconds"]),
        password=int(cfg["password"]),
        force_udp=bool(cfg["force_udp"]),
        ommit_ping=bool(cfg["omit_ping"]),
    )
    try:
        return client.connect()
    except Exception as exc:  # pyzk raises bare exceptions for everything
        raise DeviceError(f"Could not reach {cfg['host']}:{cfg['port']} — {exc}") from exc


def _disconnect(conn) -> None:
    try:
        conn.enable_device()
    except Exception:
        pass
    try:
        conn.disconnect()
    except Exception:
        pass


def read_info(conn) -> dict:
    """The terminal's nameplate.

    Each read is guarded on its own: firmware varies wildly between eSSL
    models and one unsupported command should not cost us the rest.
    """

    def safe(call, default=None):
        try:
            return call()
        except Exception:
            return default

    device_time = safe(conn.get_time)
    return {
        "serial_number": _clip(safe(conn.get_serialnumber)),
        "model": _clip(safe(conn.get_device_name)),
        "firmware": _clip(safe(conn.get_firmware_version)),
        "platform": _clip(safe(conn.get_platform)),
        "device_time": device_time.isoformat() if isinstance(device_time, datetime) else None,
        "users": len(safe(conn.get_users, []) or []),
        "records": int(safe(lambda: conn.records, 0) or 0),
    }


def read_logs(conn, since: datetime | None) -> list[dict]:
    """Everything on the terminal newer than `since`.

    The device is held disabled for the read, which is what the vendor's own
    software does: it stops a punch landing mid-transfer and being missed.
    """
    try:
        conn.disable_device()
    except Exception:
        # Some firmware refuses; reading still works, just less safely.
        log.debug("The terminal would not go into its disabled state.")

    try:
        raw = conn.get_attendance() or []
    except Exception as exc:
        raise DeviceError(f"Could not read the log — {exc}") from exc

    logs = []
    for entry in raw:
        punched_at = getattr(entry, "timestamp", None)
        if not isinstance(punched_at, datetime):
            continue
        punched_at = punched_at.replace(tzinfo=None)
        if since is not None and punched_at <= since:
            continue

        user_id = str(entry.user_id).strip()[:32]
        if not user_id:
            continue

        logs.append(
            {
                "user_id": user_id,
                "punched_at": punched_at.isoformat(),
                "status": int(getattr(entry, "status", 0) or 0),
                "punch_type": int(getattr(entry, "punch", 0) or 0),
            }
        )

    logs.sort(key=lambda item: item["punched_at"])
    return logs


# ---------------------------------------------------------------------------
# One cycle
# ---------------------------------------------------------------------------


def parse_since(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value).replace(tzinfo=None)
    except ValueError:
        log.warning("The server sent a cutoff I cannot read (%s); taking the lot.", value)
        return None


def cycle(server: Server) -> int:
    """Fetch, upload, and return how long to wait before the next one."""
    cfg = server.config()
    poll = int(cfg.get("poll_seconds") or FALLBACK_POLL_SECONDS)

    if not cfg.get("is_active"):
        log.info("Device %s is switched off in HRMS; nothing to do.", cfg.get("name"))
        return poll

    since = parse_since(cfg.get("since"))
    log.info(
        "Reading %s at %s:%s%s",
        cfg.get("name"),
        cfg.get("host"),
        cfg.get("port"),
        f" since {since}" if since else " (everything on it)",
    )

    try:
        conn = _connect(cfg)
    except DeviceError as exc:
        log.error("%s", exc)
        server.post({"logs": [], "error": str(exc)[:255]})
        return poll

    info: dict | None = None
    try:
        info = read_info(conn)
        logs = read_logs(conn, since)
    except DeviceError as exc:
        log.error("%s", exc)
        server.post({"logs": [], "info": info, "error": str(exc)[:255]})
        return poll
    finally:
        _disconnect(conn)

    if not logs:
        # Still report in, so HRMS can see the agent is alive.
        log.info("No new punches.")
        server.post({"logs": [], "info": info})
        return poll

    stored = duplicates = 0
    unmatched: set[str] = set()
    for start in range(0, len(logs), CHUNK):
        chunk = logs[start : start + CHUNK]
        # The nameplate rides with the first chunk only; it is identical on
        # every one and the server simply overwrites it.
        result = server.post({"logs": chunk, "info": info if start == 0 else None})
        stored += int(result.get("stored") or 0)
        duplicates += int(result.get("duplicates") or 0)
        unmatched.update(result.get("unmatched") or [])
        log.info(
            "Sent punches %d-%d of %d.", start + 1, start + len(chunk), len(logs)
        )

    log.info("Done: %d stored, %d already held.", stored, duplicates)
    if unmatched:
        log.warning(
            "No employee carries device id %s — set it on their record.",
            ", ".join(sorted(unmatched)),
        )

    if cfg.get("clear_after_fetch"):
        clear(cfg, len(logs))

    return poll


def clear(cfg: dict, count: int) -> None:
    """Wipe the terminal's log, but only once the server has the punches.

    The server-side fetch clears as soon as it has read. Out here the upload
    can fail on a dropped line, so clearing waits until it has not — a punch
    lost to a wiped terminal is unrecoverable.

    Punches made in the seconds between the read and this wipe are lost. That
    is the same window eTimeTrack Lite leaves, and the alternative (never
    clearing) fills the terminal's memory.
    """
    try:
        conn = _connect(cfg)
    except DeviceError as exc:
        log.warning("Uploaded, but could not reconnect to clear the terminal — %s", exc)
        return
    try:
        conn.clear_attendance()
        log.info("Cleared %d punches off the terminal.", count)
    except Exception as exc:
        log.warning("Uploaded, but could not clear the terminal — %s", exc)
    finally:
        _disconnect(conn)


def test(server: Server) -> int:
    """Prove both ends answer. Reads no punches, sends nothing, clears nothing."""
    cfg = server.config()
    log.info(
        "Server OK. Device %s (id %s) at %s:%s, active=%s, resuming from %s.",
        cfg.get("name"),
        cfg.get("device_id"),
        cfg.get("host"),
        cfg.get("port"),
        cfg.get("is_active"),
        cfg.get("since"),
    )

    conn = _connect(cfg)
    try:
        info = read_info(conn)
    finally:
        _disconnect(conn)

    log.info(
        "Terminal OK. model=%s serial=%s firmware=%s users=%s records=%s",
        info["model"],
        info["serial_number"],
        info["firmware"],
        info["users"],
        info["records"],
    )
    return 0


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def main() -> int:
    here = Path(__file__).resolve().parent
    parser = argparse.ArgumentParser(description="HRMS on-premise attendance agent")
    parser.add_argument("--config", default=str(here / "agent.ini"), help="path to agent.ini")
    parser.add_argument("--once", action="store_true", help="run a single cycle and exit")
    parser.add_argument("--test", action="store_true", help="check both ends and exit")
    parser.add_argument("-v", "--verbose", action="store_true")
    opts = parser.parse_args()

    cfg = Config(Path(opts.config))
    setup_logging(cfg.log_file, opts.verbose)
    server = Server(cfg)

    if opts.test:
        try:
            return test(server)
        except (ServerError, DeviceError) as exc:
            log.error("%s", exc)
            return 1

    log.info("Agent started against %s", cfg.server_url)
    failures = 0

    while True:
        try:
            wait = cycle(server)
            failures = 0
        except ServerError as exc:
            failures += 1
            # Back off on a server that is down or a key that is wrong, so a
            # restarting service does not turn into a flood.
            wait = min(FALLBACK_POLL_SECONDS * 2 ** (failures - 1), MAX_BACKOFF_SECONDS)
            log.error("%s Retrying in %ds.", exc, wait)
        except Exception:
            failures += 1
            wait = min(FALLBACK_POLL_SECONDS * 2 ** (failures - 1), MAX_BACKOFF_SECONDS)
            log.exception("Unexpected failure. Retrying in %ds.", wait)

        if opts.once:
            return 0
        time.sleep(wait)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(0)
