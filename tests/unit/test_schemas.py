import copy
import json

import pytest

from webhook_processor.schemas import (
    MAX_AMOUNT_MINOR,
    MAX_CREATED,
    ChargeRefunded,
    MalformedEvent,
    PaymentIntentSucceeded,
    UnsupportedEventType,
    parse_event,
)

SUCCEEDED = {
    "id": "evt_1",
    "type": "payment_intent.succeeded",
    "created": 1_700_000_000,
    "data": {"object": {"id": "pi_1", "amount": 1250, "currency": "usd", "customer": "cus_1"}},
}
REFUNDED = {
    "id": "evt_2",
    "type": "charge.refunded",
    "created": 1_700_000_100,
    "data": {
        "object": {"id": "ch_1", "amount_refunded": 500, "currency": "ngn", "customer": "cus_1"}
    },
}


def raw(payload: dict) -> bytes:
    return json.dumps(payload).encode()


def mutated(base: dict, path: str, value) -> dict:
    """Copy of ``base`` with the dotted ``path`` set to ``value`` (``<delete>`` removes it)."""
    out = copy.deepcopy(base)
    *parents, leaf = path.split(".")
    node = out
    for key in parents:
        node = node[key]
    if value == "<delete>":
        del node[leaf]
    else:
        node[leaf] = value
    return out


def test_succeeded_parses_and_credits_the_customer():
    event = parse_event(raw(SUCCEEDED))
    effect = event.ledger_effect()
    assert isinstance(event, PaymentIntentSucceeded)
    assert (effect.event_id, effect.account_id) == ("evt_1", "cus_1")
    assert (effect.amount_minor, effect.currency) == (1250, "USD")


def test_refund_parses_and_debits_with_negative_amount():
    event = parse_event(raw(REFUNDED))
    effect = event.ledger_effect()
    assert isinstance(event, ChargeRefunded)
    assert (effect.object_id, effect.amount_minor, effect.currency) == ("ch_1", -500, "NGN")


@pytest.mark.parametrize("currency", ["usd", "USD", "eur", "gbp", "ngn"])
def test_supported_currencies_are_accepted_in_any_case(currency):
    event = parse_event(raw(mutated(SUCCEEDED, "data.object.currency", currency)))
    assert event.ledger_effect().currency == currency.upper()


@pytest.mark.parametrize("currency", ["jpy", "XYZ", "us", "usdd", ""])
def test_unsupported_currency_is_malformed(currency):
    with pytest.raises(MalformedEvent):
        parse_event(raw(mutated(SUCCEEDED, "data.object.currency", currency)))


@pytest.mark.parametrize("amount", [12.5, 1250.0, "1250", True, None])
def test_non_integer_amount_is_not_coerced(amount):
    with pytest.raises(MalformedEvent):
        parse_event(raw(mutated(SUCCEEDED, "data.object.amount", amount)))


@pytest.mark.parametrize("amount", [0, -1, MAX_AMOUNT_MINOR + 1])
def test_amount_outside_bounds_is_malformed(amount):
    with pytest.raises(MalformedEvent):
        parse_event(raw(mutated(SUCCEEDED, "data.object.amount", amount)))


def test_amount_at_upper_bound_is_accepted():
    event = parse_event(raw(mutated(SUCCEEDED, "data.object.amount", MAX_AMOUNT_MINOR)))
    assert event.ledger_effect().amount_minor == MAX_AMOUNT_MINOR


def test_unknown_fields_are_ignored_not_rejected():
    payload = mutated(SUCCEEDED, "livemode", False)
    payload["data"]["object"]["metadata"] = {"anything": "goes"}
    assert parse_event(raw(payload)).id == "evt_1"


@pytest.mark.parametrize("event_id", ["", "a b", "evt/1", "evt;drop", "é", "x" * 129, "evt\n1"])
def test_unsafe_or_oversized_event_id_is_malformed(event_id):
    with pytest.raises(MalformedEvent):
        parse_event(raw(mutated(SUCCEEDED, "id", event_id)))


@pytest.mark.parametrize(
    "path", ["id", "created", "data", "data.object.customer", "data.object.amount"]
)
def test_missing_required_field_is_malformed(path):
    with pytest.raises(MalformedEvent):
        parse_event(raw(mutated(SUCCEEDED, path, "<delete>")))


@pytest.mark.parametrize("created", [0, -5, "1700000000", 1.5e9, MAX_CREATED + 1, 10**18, 10**30])
def test_bad_created_timestamp_is_malformed(created):
    with pytest.raises(MalformedEvent):
        parse_event(raw(mutated(SUCCEEDED, "created", created)))


def test_latest_representable_created_is_accepted():
    event = parse_event(raw(mutated(SUCCEEDED, "created", MAX_CREATED)))
    assert event.created == MAX_CREATED


def test_unsupported_event_type_is_distinct_from_malformed():
    with pytest.raises(UnsupportedEventType) as info:
        parse_event(raw(mutated(SUCCEEDED, "type", "customer.created")))
    assert info.value.event_type == "customer.created"


def test_unsupported_type_name_is_truncated():
    with pytest.raises(UnsupportedEventType) as info:
        parse_event(raw(mutated(SUCCEEDED, "type", "x" * 500)))
    assert len(info.value.event_type) <= 64


@pytest.mark.parametrize("body", [b"", b"not json", b"[]", b"null", b'"str"', b"{}", b"\xff\xfe"])
def test_garbage_bodies_are_malformed(body):
    with pytest.raises(MalformedEvent):
        parse_event(body)


def test_error_never_contains_payload_values():
    secret_marker = "SENTINEL-4242"
    payload = mutated(SUCCEEDED, "data.object.customer", secret_marker + " bad id")
    with pytest.raises(MalformedEvent) as info:
        parse_event(raw(payload))
    assert secret_marker not in str(info.value)
    assert all(secret_marker not in reason for reason in info.value.reasons)


def test_parsed_events_are_immutable():
    event = parse_event(raw(SUCCEEDED))
    with pytest.raises(Exception):  # noqa: B017  (pydantic frozen-instance error)
        event.id = "evt_other"
