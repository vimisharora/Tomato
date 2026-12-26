"""Run the SQL files in migrations/ in order, each one only once.

Usage: python scripts/migrate.py
Vercel also runs this on every build, through scripts/build.py.
"""

from pathlib import Path

import psycopg
from pydantic_settings import BaseSettings, SettingsConfigDict

MIGRATIONS = Path(__file__).resolve().parent.parent / "migrations"
LOCK_ID = 727001  # any fixed number: stops two builds migrating at the same time


class MigrationSettings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore", hide_input_in_errors=True)

    database_url: str


def migrate(database_url: str) -> list[str]:
    """Apply new migrations in one transaction and return their names."""
    applied = []
    with psycopg.connect(database_url, prepare_threshold=None) as conn:
        conn.execute("SELECT pg_advisory_xact_lock(%s)", (LOCK_ID,))
        conn.execute(
            "CREATE TABLE IF NOT EXISTS schema_migrations ("
            "name text PRIMARY KEY, applied_at timestamptz NOT NULL DEFAULT now())"
        )
        done = {row[0] for row in conn.execute("SELECT name FROM schema_migrations")}
        for path in sorted(MIGRATIONS.glob("*.sql")):
            if path.name in done:
                continue
            conn.execute(path.read_text())
            conn.execute("INSERT INTO schema_migrations (name) VALUES (%s)", (path.name,))
            applied.append(path.name)
    return applied


if __name__ == "__main__":
    names = migrate(MigrationSettings().database_url)
    print("Applied: " + ", ".join(names) if names else "Database is already up to date")
