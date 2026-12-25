"""Only fixed loopback PostgreSQL targets are allowed."""

import os
from functools import lru_cache
from pathlib import Path

from alembic.config import Config
from alembic.script import ScriptDirectory
from dotenv import dotenv_values
from sqlalchemy import URL, create_engine, event, text

PRIVATE = Path.home() / ".config/industrial-agent-engine/.env"
MAIN = "industrial_agent"
TEST = "industrial_agent_test"
MIGRATIONS = Path(__file__).resolve().parents[1] / "migrations"


def migration_heads(script_location=MIGRATIONS):
    """Return the supported Alembic heads from the checked-in migration graph."""
    config = Config()
    config.set_main_option("script_location", str(script_location))
    heads = frozenset(ScriptDirectory.from_config(config).get_heads())
    if not heads:
        raise RuntimeError("No supported database migration head is configured")
    return heads


def validate_migration_heads(actual, expected):
    """Reject both stale and unknown schema revisions, including branch drift."""
    if not expected or frozenset(actual) != frozenset(expected):
        raise RuntimeError("Check database migrations and ledger grants")


def verify_migration_revision(connection, expected_heads=None):
    actual = frozenset(
        connection.scalars(text("SELECT version_num FROM alembic_version")).all()
    )
    supported = migration_heads() if expected_heads is None else expected_heads
    validate_migration_heads(actual, supported)


def secret(name):
    return os.getenv(name) or dotenv_values(PRIVATE, interpolate=False).get(name)


@lru_cache
def engine(database=MAIN, *, migrate=False):
    if database not in (MAIN, TEST):
        raise ValueError("Unexpected database")
    role = "industrial_migrator" if migrate else "agent_user"
    password = secret("MIGRATOR_PASSWORD" if migrate else "PGPASSWORD")
    if not password:
        raise RuntimeError("Configure the private WSL database credentials")
    pool = create_engine(
        URL.create(
            "postgresql+psycopg",
            username=role,
            password=password,
            host="127.0.0.1",
            port=5432,
            database=database,
        ),
        connect_args={
            "hostaddr": "127.0.0.1",
            "connect_timeout": 4,
            "options": "-c search_path=industrial -c statement_timeout=30000 -c lock_timeout=3000",
        },
        hide_parameters=True,
        pool_pre_ping=True,
        pool_timeout=5,
        pool_size=5,
        max_overflow=5,
    )

    @event.listens_for(pool, "connect")
    def check_identity(raw, _):
        # Check the server identity before any application or migration statement.
        with raw.cursor() as cursor:
            cursor.execute("""
                SELECT current_database(),current_user,rolsuper OR rolcreatedb OR rolcreaterole
                    OR rolreplication OR rolbypassrls, current_schema()
                FROM pg_roles WHERE rolname=current_user
            """)
            identity = cursor.fetchone()
        raw.rollback()
        if identity != (database, role, False, "industrial"):
            raise RuntimeError("Unsafe PostgreSQL target or role")

    return pool


def verify(connection, database, *, migrate=False):
    role = "industrial_migrator" if migrate else "agent_user"
    row = connection.execute(
        text("""
        SELECT current_database(),current_user,current_schema(),inet_server_port(),
               host(inet_server_addr()),rolsuper,rolcreatedb,rolcreaterole,rolreplication,rolbypassrls,
               current_setting('listen_addresses'),has_schema_privilege('industrial','CREATE')
        FROM pg_roles WHERE rolname=current_user
    """)
    ).one()
    if (
        tuple(row[:5]) != (database, role, "industrial", 5432, "127.0.0.1")
        or any(row[5:10])
        or not {v.strip() for v in row[10].split(",")}
        <= {"localhost", "127.0.0.1", "::1"}
        or row[11] != migrate
    ):
        raise RuntimeError("Unexpected PostgreSQL target, privileges or listener")
    if not migrate:
        verify_migration_revision(connection)
        if connection.scalar(
            text("""
            SELECT has_table_privilege('inventory_movements','UPDATE, DELETE, TRUNCATE')
               OR has_table_privilege('order_events','UPDATE, DELETE, TRUNCATE')
        """)
        ):
            raise RuntimeError("Check database migrations and ledger grants")


def ready():
    with engine().connect() as conn:
        verify(conn, MAIN)
