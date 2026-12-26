"""Create the admin account, or update its password, from ADMIN_EMAIL and ADMIN_PASSWORD.

Usage: python scripts/seed_admin.py
Vercel also runs this on every build, through scripts/build.py.
"""

import sys
from pathlib import Path
from uuid import uuid4

import psycopg
from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.passwords import hash_password  # noqa: E402


class AdminSettings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore", hide_input_in_errors=True)

    database_url: str
    admin_email: str | None = None
    admin_password: str | None = Field(None, min_length=12)


def seed_admin(settings: AdminSettings) -> bool:
    """Return False when no admin login is configured."""
    if not settings.admin_email or not settings.admin_password:
        return False
    with psycopg.connect(settings.database_url, prepare_threshold=None) as conn:
        conn.execute(
            "INSERT INTO users (id, role, name, email, password_hash)"
            " VALUES (%s, 'admin', 'Admin', %s, %s)"
            " ON CONFLICT (lower(email)) DO UPDATE"
            " SET role = 'admin', password_hash = excluded.password_hash",
            (uuid4(), settings.admin_email.strip().lower(), hash_password(settings.admin_password)),
        )
    return True


if __name__ == "__main__":
    created = seed_admin(AdminSettings())
    print("Admin is ready" if created else "Skipped: set ADMIN_EMAIL and ADMIN_PASSWORD first")
