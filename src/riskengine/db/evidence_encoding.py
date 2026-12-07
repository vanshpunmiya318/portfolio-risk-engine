"""Version 1 canonical encoding for private synthetic evidence receipts."""

from datetime import date
from decimal import Decimal
from hashlib import sha256
import json
import re

from riskengine.db.action_evidence import Action, ActionKind


FINGERPRINT_VERSION = 1
MAX_REQUEST_BYTES = 256 * 1024
MAX_EVENTS = 128
MAX_LINEAGE = 32
SYNTHETIC_CONTRACT = (
    "synthetic", "d3b3-fixture", "1", "synthetic", "explicit_historical_listing_v1",
    "split_before_trades", "fixture_marker_v1", 604800,
)
CLOSURE_REFERENCE = "fixture-closed-v1"


def decimal_component(token: str) -> tuple[str, int]:
    """Validate original precision before stripping insignificant zeroes."""
    if type(token) is not str or len(token) > 192 or not re.fullmatch(
        r"[0-9]+(?:\.[0-9]+)?(?:[eE][+-]?[0-9]{1,4})?", token, re.ASCII,
    ):
        raise ValueError("invalid_decimal_token")
    value = Decimal(token)
    # The identity split uses the existing D3A component limits without
    # imposing a quotient restriction on a component in isolation.
    Action("component", "1", date.min, ActionKind.SPLIT, value, value)
    _, digits, exponent = value.as_tuple()
    coefficient = "".join(map(str, digits))
    canonical = coefficient.rstrip("0")
    return canonical, exponent + len(coefficient) - len(canonical)


def stored_component(coefficient: str, exponent: int) -> Decimal:
    if (type(coefficient) is not str or not re.fullmatch(r"[1-9][0-9]{0,127}", coefficient, re.ASCII)
            or coefficient.endswith("0") or type(exponent) is not int or not -478 <= exponent <= 478):
        raise ValueError("noncanonical_decimal_component")
    return Decimal((0, tuple(map(int, coefficient)), exponent))


def canonical_request(epoch: bytes, operation_id: bytes, expected_revision: int, *,
                      contract: tuple, listing: tuple, mapping: tuple, observation: tuple,
                      events: tuple[tuple, ...]) -> bytes:
    """Encode validated semantic facts in schema order, excluding surrogate IDs.

    Listing starts with the stable application instrument ID. Mapping omits
    the listing and contract references already supplied by the outer tuple.
    Observation excludes its mapping reference. Each event has the fields
    key, version, date, kind, predecessor version, before pair, after pair.
    """
    if len(events) > MAX_EVENTS:
        raise ValueError("evidence_event_limit")
    ordered = sorted(events, key=lambda e: (e[0], e[1]))
    if len({(e[0], e[1]) for e in ordered}) != len(ordered):
        raise ValueError("duplicate_event_membership")
    encoded_events = [
        (*event[:5], *((pair[0], str(pair[1])) if pair is not None else None for pair in event[5:]))
        for event in ordered
    ]
    value = (
        "riskengine.evidence-intake", FINGERPRINT_VERSION, epoch.hex(), operation_id.hex(),
        str(expected_revision), (*contract[:-1], str(contract[-1])),
        (str(listing[0]), *listing[1:]), mapping, observation, encoded_events,
    )
    data = json.dumps(value, ensure_ascii=True, separators=(",", ":")).encode("utf-8")
    if len(data) > MAX_REQUEST_BYTES:
        raise ValueError("evidence_request_limit")
    return data


def fingerprint(request: bytes) -> bytes:
    return sha256(request).digest()
