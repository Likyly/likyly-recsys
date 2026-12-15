"""Supabase serves the `public` schema to anyone holding the publishable key: every table must be
closed to it (row level security, no grant), while the API's own connection keeps working."""
import os
from urllib.parse import urlparse, urlunparse

import psycopg2
import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import ProgrammingError

import db
import migrate

DATABASE = "likyly_lock_test"


def _url(database: str) -> str:
    return urlunparse(urlparse(os.environ["DATABASE_URL"])._replace(path=f"/{database}"))


def _rows(engine, sql: str) -> list[tuple]:
    with engine.connect() as conn:
        return [tuple(r) for r in conn.execute(text(sql))]


@pytest.fixture
def supabase_like():
    """A database as Supabase hands it over: anon and authenticated get everything in `public`."""
    admin = psycopg2.connect(_url("postgres"))
    admin.autocommit = True
    created = []
    with admin.cursor() as cursor:
        cursor.execute(f"DROP DATABASE IF EXISTS {DATABASE}")
        cursor.execute(f"CREATE DATABASE {DATABASE}")
        for role in ("anon", "authenticated"):
            cursor.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (role,))
            if cursor.fetchone() is None:
                cursor.execute(f"CREATE ROLE {role} NOLOGIN")
                created.append(role)
    engine = create_engine(_url(DATABASE))
    with engine.begin() as conn:
        conn.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))
        conn.execute(text("GRANT USAGE ON SCHEMA public TO anon, authenticated"))
        for kind in ("TABLES", "SEQUENCES"):
            conn.execute(text(f"ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT ALL ON {kind} TO anon, authenticated"))
    db.Base.metadata.create_all(engine)
    migrate.run_migrations(engine)
    yield engine
    engine.dispose()
    with admin.cursor() as cursor:
        cursor.execute(f"DROP DATABASE IF EXISTS {DATABASE}")
        for role in created:
            cursor.execute(f"DROP ROLE {role}")
    admin.close()


def _as_anon(engine, sql: str):
    with engine.begin() as conn:
        conn.execute(text("SET LOCAL ROLE anon"))
        return conn.execute(text(sql))


def test_tables_are_closed_to_the_data_api_and_open_to_the_api(supabase_like):
    engine = supabase_like
    insert = "INSERT INTO clients (name, plan, is_active, created_at) VALUES ('{}', 'free', true, now())"
    _as_anon(engine, insert.format("intruder"))  # the hole: anyone could write

    locked = migrate.lock_public_tables(engine)

    assert set(db.Base.metadata.tables) | {"schema_migrations"} <= set(locked)
    for sql in ("SELECT * FROM clients", insert.format("again"), "UPDATE clients SET plan = 'pro'",
                "DELETE FROM clients", "TRUNCATE clients CASCADE"):
        with pytest.raises(ProgrammingError, match="permission denied"):
            _as_anon(engine, sql)
    # The owner - the API's connection - is not subject to it.
    with engine.begin() as conn:
        conn.execute(text(insert.format("customer")))
    assert _rows(engine, "SELECT name FROM clients ORDER BY id") == [("intruder",), ("customer",)]


def test_row_level_security_alone_hides_the_rows(supabase_like):
    """Should a grant ever come back (Supabase's table editor gives them), the rows stay hidden."""
    engine = supabase_like
    migrate.lock_public_tables(engine)
    with engine.begin() as conn:
        conn.execute(text("INSERT INTO clients (name, plan, is_active, created_at) VALUES ('customer', 'free', true, now())"))
        conn.execute(text("GRANT SELECT ON clients TO anon"))
    with engine.begin() as conn:
        conn.execute(text("SET LOCAL ROLE anon"))
        assert conn.execute(text("SELECT count(*) FROM clients")).scalar() == 0


def test_a_later_table_is_closed_too_and_a_second_boot_changes_nothing(supabase_like):
    engine = supabase_like
    migrate.lock_public_tables(engine)
    assert migrate.lock_public_tables(engine) == []
    with engine.begin() as conn:
        conn.execute(text('CREATE TABLE "Added later" (id serial PRIMARY KEY)'))
    with pytest.raises(ProgrammingError, match="permission denied"):  # no default grant any more
        _as_anon(engine, 'SELECT * FROM "Added later"')
    assert migrate.lock_public_tables(engine) == ["Added later"]


def test_the_boot_locks_the_tables(api):
    """init_db ran when the app was imported - on a plain Postgres, without Supabase's roles."""
    assert _rows(db.engine, "SELECT relname FROM pg_class WHERE relnamespace = 'public'::regnamespace "
                            "AND relkind IN ('r', 'p') AND NOT relrowsecurity") == []
