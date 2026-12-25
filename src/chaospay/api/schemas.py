"""Request bodies. Unknown fields, floats and anything card-like are rejected."""

import re
from typing import Annotated, Any, Literal, Self
from uuid import UUID

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, StrictInt, model_validator

from chaospay.chaos import SCENARIOS, Profile

# What a pasted card number looks like: 13 to 19 digits starting 2-6, either unbroken or in
# the groups printed on cards (4-4-4-4 or 4-6-5). It must stand alone. Matching digits inside
# longer words would refuse about one in a thousand order references made from random UUIDs,
# and any leading digit would refuse references made from timestamps.
_CARD_LIKE = re.compile(
    r"(?<![A-Za-z0-9])"
    r"(?:[2-6]\d{12,18}|[2-6]\d{3}([ .:_-])\d{4}\1\d{4}\1\d{4}|3\d{3}([ .:_-])\d{6}\2\d{5})"
    r"(?![A-Za-z0-9])"
)
MAX_AMOUNT = 100_000_000_000


def _passes_luhn(digits: str) -> bool:
    total = 0
    for index, char in enumerate(reversed(digits)):
        value = int(char)
        if index % 2:
            value = value * 2 - 9 if value > 4 else value * 2
        total += value
    return total % 10 == 0


def reject_card_numbers(value: str) -> str:
    """Refuse text containing something that looks like a real card number."""
    for match in _CARD_LIKE.finditer(value):
        digits = re.sub(r"\D", "", match.group())
        if _passes_luhn(digits):
            raise ValueError("looks like a card number; ChaosPay never accepts card data")
    return value


type OrderReference = Annotated[
    str,
    Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,99}$"),
    AfterValidator(reject_card_numbers),
]
type Amount = Annotated[StrictInt, Field(gt=0, le=MAX_AMOUNT, description="Minor units")]

type Currency = Annotated[str, Field(pattern=r"^[A-Z]{3}$")]


class Body(BaseModel):
    model_config = ConfigDict(extra="forbid")


class CreatePaymentBody(Body):
    order_reference: OrderReference
    amount: Amount
    currency: Currency
    payment_method: Literal["tok_success", "tok_declined"]


class RefundBody(Body):
    amount: Amount | None = Field(default=None, description="Omit to refund everything left")


class EmptyBody(Body):
    pass


class CreateMerchantBody(Body):
    name: Annotated[str, Field(min_length=1, max_length=100), AfterValidator(reject_card_numbers)]
    webhook_url: str | None = None
    # A built-in scenario name, or a custom profile, but not both.
    scenario: str | None = None
    chaos: Profile | None = None
    seed: Annotated[StrictInt, Field(ge=0, lt=2**63)] = 0

    @model_validator(mode="after")
    def _one_kind_of_chaos(self) -> Self:
        if self.scenario is not None and self.chaos is not None:
            raise ValueError("give either 'scenario' or 'chaos', not both")
        if self.scenario is not None and self.scenario not in SCENARIOS:
            raise ValueError(f"unknown scenario; choose from {', '.join(SCENARIOS)}")
        return self

    @property
    def profile(self) -> Profile:
        if self.scenario is not None:
            return SCENARIOS[self.scenario]
        return self.chaos or Profile()


class ShopOrderBody(Body):
    order_reference: OrderReference
    amount: Amount
    currency: Currency
    amount_paid: Annotated[StrictInt, Field(ge=0)]
    amount_refunded: Annotated[StrictInt, Field(ge=0)] = 0


class ReconcileBody(Body):
    orders: Annotated[list[ShopOrderBody], Field(max_length=10_000)]

    @model_validator(mode="after")
    def _references_are_unique(self) -> Self:
        if len({order.order_reference for order in self.orders}) != len(self.orders):
            raise ValueError("each order_reference may appear only once")
        return self


class CreateSuiteBody(Body):
    shop_name: Annotated[str, Field(min_length=1, max_length=100)]
    seed: Annotated[StrictInt, Field(ge=0, lt=2**63)]


class SuiteResultBody(Body):
    scenario: Annotated[str, Field(min_length=1, max_length=100)]
    merchant_id: UUID
    verdict: Literal["passed", "failed", "error"]
    report: dict[str, Any]


class FinishSuiteBody(Body):
    status: Literal["passed", "failed", "error"]
