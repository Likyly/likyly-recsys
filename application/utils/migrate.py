"""Minimal SQL migration runner - no Alembic dependency.

The schema is created by SQLAlchemy's create_all (see db.init_db), which never alters an
existing table. Anything added to an already-deployed table since - columns, indexes,
relaxed constraints, backfills - lives here as numbered .sql files in ./migrations, applied
in filename order and recorded in `schema_migrations`.

Rules for a migration file (this is what keeps deploys safe - the API applies pending
migrations itself at boot, straight against production):
  * idempotent (IF NOT EXISTS / ON CONFLICT DO NOTHING) - also runs as a no-op on a fresh
    database where create_all already produced the final schema
  * additive / non-destructive - never DROP or rewrite existing data
  * one transaction per file (Postgres DDL is transactional): all of it applies, or none

Also runnable by hand: `python migrate.py` (uses DATABASE_URL like the rest of the app).
"""
import logging
import os
from pathlib import Path

from sqlalchemy import text

logger = logging.getLogger(__name__)

MIGRATIONS_DIR = Path(__file__).resolve().parent / "migrations"

# Arbitrary constant: serializes concurrent boots (several workers / a rolling restart)
# so two processes never apply the same migration at once.
_MIGRATION_LOCK_KEY = 7_270_150_001


def pending_migrations(applied: set[str]) -> list[Path]:
    return [f for f in sorted(MIGRATIONS_DIR.glob("*.sql")) if f.stem not in applied]


def run_migrations(engine) -> list[str]:
    """Applies every pending migration; returns the versions applied by this call."""
    newly_applied: list[str] = []
    with engine.begin() as conn:
        conn.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": _MIGRATION_LOCK_KEY})
        conn.execute(text(
            "CREATE TABLE IF NOT EXISTS schema_migrations ("
            "version VARCHAR PRIMARY KEY, applied_at TIMESTAMPTZ NOT NULL DEFAULT now())"
        ))
        applied = {row[0] for row in conn.execute(text("SELECT version FROM schema_migrations"))}
        for migration in pending_migrations(applied):
            # exec_driver_sql: the file is raw SQL (casts like ::text, no bind parameters)
            conn.exec_driver_sql(migration.read_text(encoding="utf-8"))
            conn.execute(text("INSERT INTO schema_migrations (version) VALUES (:v)"), {"v": migration.stem})
            newly_applied.append(migration.stem)
    return newly_applied


# Supabase serves the `public` schema through its Data API, under these two roles: `anon` needs
# nothing but the publishable key, which is in likyly.com's JavaScript.
_DATA_API_ROLES = ("anon", "authenticated")


def lock_public_tables(engine) -> list[str]:
    """Closes our tables to Supabase's Data API; returns the tables whose row level security this
    call turned on. Nothing of ours reads them that way: the API alone does, through DATABASE_URL.

    Row level security with no policy refuses every row to every role but the table's owner -
    hence only the tables owned by the connected role, which keeps reading and writing as before.
    The grants go too: TRUNCATE ignores row level security. Run at every boot and not as a
    numbered migration, so that a table create_all adds later is closed from its first start."""
    with engine.begin() as conn:
        conn.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": _MIGRATION_LOCK_KEY})
        # Rather fail than queue behind a long query with every other query waiting behind us.
        conn.execute(text("SET LOCAL lock_timeout = '10s'"))
        owned = conn.execute(text(
            "SELECT c.relname, quote_ident(c.relname) AS quoted, c.relkind::text AS kind, c.relrowsecurity AS closed "
            "FROM pg_class c JOIN pg_roles r ON r.oid = c.relowner WHERE c.relnamespace = 'public'::regnamespace "
            "AND c.relkind IN ('r', 'p', 'v', 'm', 'S') AND r.rolname = current_user ORDER BY c.relname"
        )).all()
        open_tables = [r for r in owned if r.kind in ("r", "p") and not r.closed]
        for table in open_tables:
            conn.exec_driver_sql(f"ALTER TABLE public.{table.quoted} ENABLE ROW LEVEL SECURITY")
        # These roles only exist on Supabase, not on a plain Postgres (tests, local).
        roles = [row[0] for row in conn.execute(
            text("SELECT rolname FROM pg_roles WHERE rolname = ANY(:roles)"), {"roles": list(_DATA_API_ROLES)}
        )]
        if roles:
            names = ", ".join(roles)
            for r in owned:
                conn.exec_driver_sql(f"REVOKE ALL ON {'SEQUENCE' if r.kind == 'S' else 'TABLE'} public.{r.quoted} FROM {names}")
            for objects in ("TABLES", "SEQUENCES"):
                conn.exec_driver_sql(f"ALTER DEFAULT PRIVILEGES IN SCHEMA public REVOKE ALL ON {objects} FROM {names}")
    locked = [table.relname for table in open_tables]
    if locked:
        logger.warning("Row level security turned on for %d table(s): %s", len(locked), ", ".join(locked))
    return locked


if __name__ == "__main__":
    from db import init_db  # noqa: F401  (init_db itself runs create_all then run_migrations)
    init_db()
    print(f"Database at {os.environ.get('DATABASE_URL', '?').split('@')[-1]} is up to date")
