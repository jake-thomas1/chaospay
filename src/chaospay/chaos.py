"""Deciding which faults to inject. Pure functions, except for the two at the end.

Each decision hashes the seed together with stable names: the order reference, the
operation and the attempt number. Nothing depends on timing, random UUIDs or the
order in which concurrent requests arrive, so the same seed and the same shop
behaviour always produce the same faults.
"""

import hashlib
import json
from enum import StrEnum
from typing import Annotated, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

from chaospay.db import Connection


class Fault(StrEnum):
    TIMEOUT_AFTER_SUCCESS = "timeout_after_success"
    ERROR_BEFORE = "server_error_before"
    ERROR_AFTER = "server_error_after"
    DUPLICATE = "duplicate_webhook"
    LATE = "late_webhook"
    OUT_OF_ORDER = "out_of_order_webhook"
    LOST = "lost_webhook"


API_FAULTS = (Fault.TIMEOUT_AFTER_SUCCESS, Fault.ERROR_BEFORE, Fault.ERROR_AFTER)
WEBHOOK_FAULTS = (Fault.DUPLICATE, Fault.LATE, Fault.OUT_OF_ORDER, Fault.LOST)

type Rate = Annotated[float, Field(ge=0, le=1)]


class Profile(BaseModel):
    """How often each fault happens (0 to 1) and how long the slow ones take."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    timeout_after_success: Rate = 0.0
    server_error_before: Rate = 0.0
    server_error_after: Rate = 0.0
    duplicate_webhook: Rate = 0.0
    late_webhook: Rate = 0.0
    out_of_order_webhook: Rate = 0.0
    lost_webhook: Rate = 0.0

    # Longer than the client's own timeout, so the client gives up first.
    hang_ms: Annotated[int, Field(ge=0, le=60_000)] = 2_000
    late_ms: Annotated[int, Field(ge=0, le=600_000)] = 3_000
    hold_ms: Annotated[int, Field(ge=0, le=600_000)] = 3_000
    # After this many tries of one operation it works, so a correct client can finish.
    max_faulty_attempts: Annotated[int, Field(ge=1, le=100)] = 2

    @model_validator(mode="after")
    def _rates_fit(self) -> Self:
        for group in (API_FAULTS, WEBHOOK_FAULTS):
            if sum(self.rate(fault) for fault in group) > 1 + 1e-9:
                raise ValueError(f"the rates of {', '.join(group)} add up to more than 1")
        return self

    def rate(self, fault: Fault) -> float:
        value: float = getattr(self, fault.value)
        return value

    @property
    def affects_api(self) -> bool:
        return any(self.rate(fault) for fault in API_FAULTS)


SCENARIOS: dict[str, Profile] = {
    "happy_path": Profile(),
    "timeout_after_success": Profile(timeout_after_success=0.4),
    "server_errors": Profile(server_error_before=0.2, server_error_after=0.3),
    "duplicate_webhooks": Profile(duplicate_webhook=0.6),
    "late_webhooks": Profile(late_webhook=0.5),
    "out_of_order_webhooks": Profile(out_of_order_webhook=0.5),
    "lost_webhooks": Profile(lost_webhook=0.4),
    "mayhem": Profile(
        timeout_after_success=0.15,
        server_error_before=0.1,
        server_error_after=0.1,
        duplicate_webhook=0.2,
        late_webhook=0.1,
        out_of_order_webhook=0.2,
        lost_webhook=0.15,
    ),
}


def roll(seed: int, *parts: str | int) -> float:
    """A uniform number in [0, 1) fixed by its arguments."""
    # JSON keeps ("a", "bc") and ("ab", "c") distinct.
    digest = hashlib.sha256(json.dumps([seed, *parts]).encode()).digest()
    # 53 bits is what a float holds exactly, so the result can never round up to 1.0.
    return (int.from_bytes(digest[:8]) >> 11) / 2**53


def _pick(profile: Profile, faults: tuple[Fault, ...], value: float) -> Fault | None:
    threshold = 0.0
    for fault in faults:
        threshold += profile.rate(fault)
        if value < threshold:
            return fault
    return None


def api_fault(
    profile: Profile, seed: int, *, operation: str, order_reference: str, attempt: int
) -> Fault | None:
    if attempt > profile.max_faulty_attempts:
        return None
    return _pick(profile, API_FAULTS, roll(seed, "api", operation, order_reference, attempt))


def webhook_fault(
    profile: Profile, seed: int, *, order_reference: str, order_attempt: int, version: int
) -> Fault | None:
    return _pick(
        profile, WEBHOOK_FAULTS, roll(seed, "webhook", order_reference, order_attempt, version)
    )


async def count_attempt(conn: Connection, merchant_id: UUID, scope: str) -> int:
    count: int = await conn.fetchval(
        """INSERT INTO chaos_counters AS c (merchant_id, scope, count) VALUES ($1, $2, 1)
           ON CONFLICT (merchant_id, scope) DO UPDATE SET count = c.count + 1
           RETURNING count""",
        merchant_id,
        scope,
    )
    return count


async def record(
    conn: Connection, *, merchant_id: UUID, order_reference: str, fault: Fault, target: str
) -> None:
    await conn.execute(
        """INSERT INTO chaos_log (merchant_id, order_reference, fault, target)
           VALUES ($1, $2, $3, $4)""",
        merchant_id,
        order_reference,
        fault.value,
        target,
    )
