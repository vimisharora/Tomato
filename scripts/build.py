"""Vercel runs this on every build: update the database, then the admin account."""

from migrate import MigrationSettings, migrate
from seed_admin import AdminSettings, seed_admin

names = migrate(MigrationSettings().database_url)
print("Migrations applied: " + (", ".join(names) or "none needed"))
print("Admin: " + ("ready" if seed_admin(AdminSettings()) else "skipped, no login configured"))
