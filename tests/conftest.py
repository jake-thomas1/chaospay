"""Fixtures. Every test runs against a real Postgres (see compose.test.yaml)."""

import asyncio
import os
import secrets
from collections.abc import AsyncIterator, Iterator
from urllib.parse import urlsplit, urlunsplit

import asyncpg
import httpx
import pytest

from chaospay import db
from chaospay.api.app import create_app
from chaospay.config import Settings
from tests.servers import serve

OWNER_URL = os.environ.get(
    "CHAOSPAY_TEST_DATABASE_URL", "postgresql://postgres:postgres@127.0.0.1:55432/postgres"
)
ADMIN_TOKEN = "test-admin-token-0123456789"


def _with(url: str, *, database: str, user: str | None = None, password: str = "") -> str:
    parts = urlsplit(url)
    netloc = parts.netloc if user is None else f"{user}:{password}@{parts.netloc.split('@')[1]}"
    return urlunsplit(parts._replace(netloc=netloc, path=f"/{database}"))


@pytest.fixture(scope="session")
def database() -> Iterator[tuple[str, str]]:
    """A migrated database private to this pytest process: (owner URL, app URL)."""
    name = f"chaospay_test_{secrets.token_hex(6)}"
    owner = _with(OWNER_URL, database=name)
    app = _with(OWNER_URL, database=name, user=name, password=secrets.token_hex(12))

    async def run(sql: list[str]) -> None:
        conn = await asyncpg.connect(OWNER_URL)
        try:
            for statement in sql:
                await conn.execute(statement)
        finally:
            await conn.close()

    asyncio.run(run([f"CREATE DATABASE {name}"]))
    try:
        asyncio.run(db.migrate(owner, app))
        yield owner, app
    finally:
        asyncio.run(run([f"DROP DATABASE {name} WITH (FORCE)", f"DROP ROLE IF EXISTS {name}"]))


@pytest.fixture
def settings(database: tuple[str, str]) -> Settings:
    owner, app = database
    return Settings(
        database_url=app,
        migration_database_url=owner,
        admin_token=ADMIN_TOKEN,
        webhook_allowed_hosts=frozenset({"127.0.0.1"}),
        webhook_backoff_base_s=0.05,
        webhook_backoff_cap_s=0.2,
        # Patient, so that a busy machine does not cause timeouts. Tests that are about
        # timeouts or lost workers set their own, shorter limits.
        webhook_timeout_s=20,
        worker_lease_s=40,
        worker_poll_interval_s=0.02,
    )


@pytest.fixture
async def pool(settings: Settings) -> AsyncIterator[db.Pool]:
    pool = await db.create_pool(settings)
    try:
        yield pool
    finally:
        await pool.close()


@pytest.fixture
async def owner_conn(database: tuple[str, str]) -> AsyncIterator[db.Connection]:
    """A superuser connection, for proving the database itself refuses bad writes."""
    conn = await asyncpg.connect(database[0])
    try:
        yield conn
    finally:
        await conn.close()


@pytest.fixture
def api_url(settings: Settings) -> Iterator[str]:
    with serve(create_app(settings)) as url:
        yield url


@pytest.fixture
async def admin(api_url: str) -> AsyncIterator[httpx.AsyncClient]:
    headers = {"Authorization": f"Bearer {ADMIN_TOKEN}"}
    async with httpx.AsyncClient(base_url=api_url, headers=headers, timeout=30) as client:
        yield client


@pytest.fixture
async def shop(api_url: str, admin: httpx.AsyncClient) -> AsyncIterator[httpx.AsyncClient]:
    """A client signed in as a brand-new merchant."""
    created = (await admin.post("/admin/merchants", json={"name": "shop"})).json()
    headers = {"Authorization": f"Bearer {created['api_key']}"}
    limits = httpx.Limits(max_connections=200)
    async with httpx.AsyncClient(
        base_url=api_url, headers=headers, timeout=30, limits=limits
    ) as client:
        yield client
