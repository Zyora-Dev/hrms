"""Add the on-premise agent key columns to biometric_device.

Idempotent: checks before it adds, so it is a no-op on a current database.

Usage: python -m scripts.migrate_agent_keys
"""

from sqlalchemy import text

import app.models  # noqa: F401  - registers tables on the metadata
from app.db import Base, engine


def column_exists(conn, table: str, column: str) -> bool:
    found = conn.execute(
        text(
            "SELECT 1 FROM information_schema.columns "
            "WHERE table_name = :table AND column_name = :column"
        ),
        {"table": table, "column": column},
    ).first()
    return found is not None


def main() -> None:
    Base.metadata.create_all(engine)

    with engine.begin() as conn:
        if not column_exists(conn, "biometric_device", "agent_key_hash"):
            conn.execute(
                text(
                    "ALTER TABLE biometric_device "
                    "ADD COLUMN agent_key_hash VARCHAR(255)"
                )
            )
            print("added biometric_device.agent_key_hash")
        else:
            print("biometric_device.agent_key_hash already present")

        if not column_exists(conn, "biometric_device", "agent_last_seen_at"):
            conn.execute(
                text(
                    "ALTER TABLE biometric_device "
                    "ADD COLUMN agent_last_seen_at TIMESTAMPTZ"
                )
            )
            print("added biometric_device.agent_last_seen_at")
        else:
            print("biometric_device.agent_last_seen_at already present")

    print("agent key migration complete")


if __name__ == "__main__":
    main()
