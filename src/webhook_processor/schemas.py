"""Stripe-shaped webhook events: a strict subset, parsed from the exact bytes that were signed.

Supported event types: ``payment_intent.succeeded`` and ``charge.refunded``. Fields we do not
use are ignored, so a provider adding a field never breaks the edge; fields we do use are
type-strict (no coercion), because they decide where money goes.

Subset limits, stated so they are not mistaken for full Stripe support:
  * ``customer`` is required (it becomes the ledger account); real events may carry null.
  * ``charge.refunded`` carries ``amount_refunded``, the charge's running refunded total. The
    worker books only the part not yet booked, so partial and out-of-order events add up.
  * Refunds are not linked to the payment they refund.
  * Only USD, EUR, GBP and NGN are accepted. All four have two decimal places, so one minor
    unit is always 1/100 of the major unit and no per-currency exponent table is needed.
"""

from dataclasses import dataclass
from typing import Annotated, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    TypeAdapter,
    ValidationError,
    field_validator,
)

SUPPORTED_CURRENCIES = frozenset({"USD", "EUR", "GBP", "NGN"})

# Cap per event, in minor units. Keeps sums of tens of millions of events far below bigint
# overflow (10**10 * 10**7 = 10**17 < 9.2 * 10**18) and rejects absurd amounts at the edge.
MAX_AMOUNT_MINOR = 10**10

Identifier = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_-]{1,128}$")]
AmountMinor = Annotated[int, Field(gt=0, le=MAX_AMOUNT_MINOR)]


class MalformedEvent(Exception):
    """Body is not a valid event. ``reasons`` hold field paths and error kinds, never values."""

    def __init__(self, reasons: tuple[str, ...]):
        super().__init__("; ".join(reasons))
        self.reasons = reasons


class UnsupportedEventType(Exception):
    """Well-formed envelope of a type we do not handle. The edge acknowledges and ignores it."""

    def __init__(self, event_type: str):
        super().__init__(event_type)
        self.event_type = event_type


@dataclass(frozen=True)
class LedgerEffect:
    """What an event says about one object. ``amount_minor`` is signed: refunds are negative.

    For a payment it is the amount to book. For a refund it is minus the charge's running
    refunded total, and the worker books the difference from what is already recorded.
    """

    event_id: str
    object_id: str
    account_id: str
    amount_minor: int
    currency: str


# Seconds since 1970 up to 9999-12-31T23:59:59Z, the last second a Python datetime holds, so
# any consumer can convert it. A larger value, even in a signed event, is refused as malformed.
MAX_CREATED = 253_402_300_799
UnixTime = Annotated[int, Field(gt=0, le=MAX_CREATED)]


def _normalise_currency(value: object) -> object:
    # Stripe sends lowercase codes; the ledger stores uppercase.
    if isinstance(value, str):
        value = value.upper()
        if value not in SUPPORTED_CURRENCIES:
            raise ValueError("unsupported currency")
    return value


class _Strict(BaseModel):
    model_config = ConfigDict(strict=True, frozen=True, extra="ignore")


class _Currency(_Strict):
    currency: str

    @field_validator("currency", mode="before")
    @classmethod
    def _check_currency(cls, value: object) -> object:
        return _normalise_currency(value)


class PaymentIntentObject(_Currency):
    id: Identifier
    amount: AmountMinor
    customer: Identifier


class ChargeObject(_Currency):
    id: Identifier
    amount_refunded: AmountMinor
    customer: Identifier


class PaymentIntentData(_Strict):
    object: PaymentIntentObject


class ChargeData(_Strict):
    object: ChargeObject


class PaymentIntentSucceeded(_Strict):
    id: Identifier
    type: Literal["payment_intent.succeeded"]
    created: UnixTime
    data: PaymentIntentData

    def ledger_effect(self) -> LedgerEffect:
        obj = self.data.object
        return LedgerEffect(
            event_id=self.id,
            object_id=obj.id,
            account_id=obj.customer,
            amount_minor=obj.amount,
            currency=obj.currency,
        )


class ChargeRefunded(_Strict):
    id: Identifier
    type: Literal["charge.refunded"]
    created: UnixTime
    data: ChargeData

    def ledger_effect(self) -> LedgerEffect:
        obj = self.data.object
        return LedgerEffect(
            event_id=self.id,
            object_id=obj.id,
            account_id=obj.customer,
            amount_minor=-obj.amount_refunded,
            currency=obj.currency,
        )


PaymentEvent = PaymentIntentSucceeded | ChargeRefunded
_ADAPTER: TypeAdapter[PaymentEvent] = TypeAdapter(
    Annotated[PaymentEvent, Field(discriminator="type")]
)

_MAX_REASONS = 5
_MAX_REASON_LEN = 120
_MAX_TYPE_LEN = 64


def parse_event(raw_body: bytes) -> PaymentEvent:
    """Parse the signed bytes into a typed event.

    Call only after the signature has been verified, on the same bytes that were signed.
    Raises UnsupportedEventType for a different event type and MalformedEvent for anything else.
    Neither exception carries payload values, so they are safe to log and to store.
    """
    try:
        return _ADAPTER.validate_json(raw_body, strict=True)
    except ValidationError as exc:
        errors = exc.errors(include_input=False, include_url=False)
        for err in errors:
            if err["type"] == "union_tag_invalid":
                tag = str(err.get("ctx", {}).get("tag", ""))[:_MAX_TYPE_LEN]
                raise UnsupportedEventType(tag) from None
        reasons = tuple(
            f"{'.'.join(str(p) for p in err['loc']) or '<root>'}:{err['type']}"[:_MAX_REASON_LEN]
            for err in errors[:_MAX_REASONS]
        )
        raise MalformedEvent(reasons) from None
