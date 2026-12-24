"""Stored results of the command-line runner."""

from typing import Any
from uuid import UUID, uuid4

import asyncpg

from chaospay.db import Connection
from chaospay.errors import DomainError, NotFoundError


class SuiteClosedError(DomainError):
    status_code = 409
    code = "suite_closed"


async def create(conn: Connection, *, shop_name: str, seed: int) -> UUID:
    suite_id = uuid4()
    await conn.execute(
        "INSERT INTO test_suites (id, shop_name, seed) VALUES ($1, $2, $3)",
        suite_id,
        shop_name,
        seed,
    )
    return suite_id


async def add_result(
    conn: Connection,
    suite_id: UUID,
    *,
    scenario: str,
    merchant_id: UUID,
    verdict: str,
    report: dict[str, Any],
) -> None:
    status = await conn.fetchval(
        "SELECT status FROM test_suites WHERE id = $1 FOR UPDATE", suite_id
    )
    if status is None:
        raise NotFoundError("no such suite", suite_id=str(suite_id))
    if status != "running":
        raise SuiteClosedError("this suite has already finished")
    try:
        await conn.execute(
            """INSERT INTO test_results
                   (suite_id, scenario, position, merchant_id, verdict, report)
               SELECT $1, $2, count(*), $3, $4, $5 FROM test_results WHERE suite_id = $1""",
            suite_id,
            scenario,
            merchant_id,
            verdict,
            report,
        )
    except asyncpg.ForeignKeyViolationError as error:
        raise NotFoundError("no such merchant", merchant_id=str(merchant_id)) from error
    except asyncpg.UniqueViolationError as error:
        raise SuiteClosedError("this scenario already has a result", scenario=scenario) from error


async def finish(conn: Connection, suite_id: UUID, status: str) -> None:
    updated = await conn.fetchval(
        """UPDATE test_suites SET status = $2, finished_at = clock_timestamp()
            WHERE id = $1 AND status = 'running' RETURNING true""",
        suite_id,
        status,
    )
    if not updated:
        raise SuiteClosedError("no running suite with this id", suite_id=str(suite_id))


async def list_recent(conn: Connection, limit: int = 50) -> list[dict[str, Any]]:
    rows = await conn.fetch(
        """SELECT s.*,
                  count(r.*) FILTER (WHERE r.verdict = 'passed') AS passed,
                  count(r.*) FILTER (WHERE r.verdict = 'failed') AS failed,
                  count(r.*) FILTER (WHERE r.verdict = 'error') AS errors
             FROM test_suites s LEFT JOIN test_results r ON r.suite_id = s.id
            GROUP BY s.id ORDER BY s.started_at DESC LIMIT $1""",
        limit,
    )
    return [dict(row) for row in rows]


async def get(conn: Connection, suite_id: UUID) -> dict[str, Any]:
    suite = await conn.fetchrow("SELECT * FROM test_suites WHERE id = $1", suite_id)
    if suite is None:
        raise NotFoundError("no such suite", suite_id=str(suite_id))
    results = await conn.fetch(
        "SELECT * FROM test_results WHERE suite_id = $1 ORDER BY position", suite_id
    )
    return {**dict(suite), "results": [dict(row) for row in results]}
