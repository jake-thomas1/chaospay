"""Request bodies. Unknown fields, floats and anything card-like are rejected."""

import re
from typing import Annotated, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, StrictInt

# 13 to 19 digits starting 2-6, as every major card network does. The leading digit
# matters: without it, references built from millisecond timestamps would be refused.
_CARD_LIKE = re.compile(r"(?<!\d)[2-6](?:[ .:_-]?\d){12,18}(?!\d)")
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


class Body(BaseModel):
    model_config = ConfigDict(extra="forbid")


class CreatePaymentBody(Body):
    order_reference: OrderReference
    amount: Amount
    currency: Annotated[str, Field(pattern=r"^[A-Z]{3}$")]
    payment_method: Literal["tok_success", "tok_declined"]


class RefundBody(Body):
    amount: Amount | None = Field(default=None, description="Omit to refund everything left")


class EmptyBody(Body):
    pass


class CreateMerchantBody(Body):
    name: Annotated[str, Field(min_length=1, max_length=100), AfterValidator(reject_card_numbers)]
    webhook_url: str | None = None
