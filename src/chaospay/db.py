"""Postgres connection pool and the SQL migration runner."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from importlib import resources
from typing import Any
from urllib.parse import unquote, urlsplit

import asyncpg
from asyncpg.pool import PoolConnectionProxy

from chaospay.config import Settings
from chaospay.logs import get_logger

type Connection = asyncpg.Connection[Any] | PoolConnectionProxy[Any]
type Pool = asyncpg.Pool[Any]

log = get_logger("db")

# Serialises concurrent `chaospay migrate` runs. The value is arbitrary but fixed.
_MIGRATION_LOCK = 7_203_114_001
_MIGRATION_NAME = re.compile(r"^(\d{4})_[a-z0-9_]+\.sql$")

# The application role may add to these tables but never rewrite them.
APPEND_ONLY_TABLES = ("ledger_transactions", "ledger_entries")


class MigrationError(RuntimeError):
    """A migration is missing, renamed, or was edited after being applied."""


@dataclass(frozen=True)
class Migration:
    version: int
    name: str
    sql: str

    @property
    def checksum(self) -> str:
        return hashlib.sha256(self.sql.encode()).hexdigest()


async def _init_connection(conn: asyncpg.Connection[Any]) -> None:
    await conn.set_type_codec(
        "jsonb", encoder=json.dumps, decoder=json.loads, schema="pg_catalog", format="text"
    )


async def create_pool(settings: Settings) -> Pool:
    return await asyncpg.create_pool(
        settings.database_url.get_secret_value(),
        min_size=min(settings.db_pool_min, settings.db_pool_max),
        max_size=settings.db_pool_max,
        init=_init_connection,
        server_settings={
            "application_name": "chaospay",
            "statement_timeout": str(settings.db_statement_timeout_ms),
            "idle_in_transaction_session_timeout": "30000",
        },
    )


def load_migrations() -> list[Migration]:
    found: list[Migration] = []
    for entry in resources.files("chaospay.migrations").iterdir():
        if match := _MIGRATION_NAME.match(entry.name):
            # Normalise line endings so checksums agree between Windows and Linux.
            sql = entry.read_text(encoding="utf-8").replace("\r\n", "\n")
            found.append(Migration(int(match.group(1)), entry.name, sql))
    found.sort(key=lambda m: m.version)
    if [m.version for m in found] != list(range(1, len(found) + 1)):
        raise MigrationError("migration versions must be 1..n with no gaps or repeats")
    return found


async def migrate(owner_url: str, app_url: str | None = None) -> list[str]:
    """Apply pending migrations, then grant the application role its privileges.

    Returns the names of the migrations applied by this call.
    """
    migrations = load_migrations()
    applied_now: list[str] = []
    conn = await asyncpg.connect(owner_url)
    try:
        await conn.execute("SELECT pg_advisory_lock($1)", _MIGRATION_LOCK)
        await conn.execute(
            """CREATE TABLE IF NOT EXISTS schema_migrations (
                   version integer PRIMARY KEY,
                   name text NOT NULL,
                   checksum text NOT NULL,
                   applied_at timestamptz NOT NULL DEFAULT now())"""
        )
        applied = {
            row["version"]: row
            for row in await conn.fetch("SELECT version, name, checksum FROM schema_migrations")
        }
        if unknown := set(applied) - {m.version for m in migrations}:
            raise MigrationError(f"database has migrations this build does not know: {unknown}")
        for migration in migrations:
            if row := applied.get(migration.version):
                if row["checksum"] != migration.checksum:
                    raise MigrationError(f"{migration.name} was edited after it was applied")
                continue
            async with conn.transaction():
                await conn.execute(migration.sql)
                await conn.execute(
                    "INSERT INTO schema_migrations (version, name, checksum) VALUES ($1, $2, $3)",
                    migration.version,
                    migration.name,
                    migration.checksum,
                )
            applied_now.append(migration.name)
            log.info("migration_applied", name=migration.name)
        if app_url is not None:
            await _grant_app_role(conn, app_url)
    finally:
        await conn.close()  # also releases the advisory lock
    return applied_now


async def _grant_app_role(conn: asyncpg.Connection[Any], app_url: str) -> None:
    parts = urlsplit(app_url)
    if not parts.username or not parts.password:
        raise MigrationError("CHAOSPAY_DATABASE_URL must contain a user name and password")
    role, password = unquote(parts.username), unquote(parts.password)
    if role == await conn.fetchval("SELECT current_user"):
        log.warning("app_role_is_owner", hint="use a separate role so ledger grants apply")
        return

    exists = await conn.fetchval("SELECT 1 FROM pg_roles WHERE rolname = $1", role)
    verb = "ALTER" if exists else "CREATE"
    # Role DDL cannot take bind parameters, so Postgres does the quoting for us.
    ddl = await conn.fetchval(
        f"SELECT format('{verb} ROLE %I LOGIN NOSUPERUSER PASSWORD %L', $1::text, $2::text)",
        role,
        password,
    )
    quoted = await conn.fetchval("SELECT quote_ident($1)", role)
    async with conn.transaction():
        await conn.execute(ddl)
        await conn.execute(f"GRANT USAGE ON SCHEMA public TO {quoted}")
        await conn.execute(
            f"GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO {quoted}"
        )
        await conn.execute(f"GRANT USAGE ON ALL SEQUENCES IN SCHEMA public TO {quoted}")
        for table in APPEND_ONLY_TABLES:
            await conn.execute(f"REVOKE UPDATE, DELETE, TRUNCATE ON {table} FROM {quoted}")
        await conn.execute(
            f"REVOKE INSERT, UPDATE, DELETE, TRUNCATE ON schema_migrations FROM {quoted}"
        )
