"""Bounded validation of the registered private V6 fixture wire format."""

from dataclasses import dataclass
from hashlib import sha256
import json
import math
from pathlib import Path
import re
from struct import unpack

from riskengine.db import evidence_reconciliation as historical, lifecycle
from riskengine.db.action_evidence import (
    Action, ActionKind, Completeness, Evidence, IdentityState, Listing, Mapping, Origin,
)
from riskengine.db.evidence_encoding import SYNTHETIC_CONTRACT, stored_component
from riskengine.db.evidence_snapshot import _members
from riskengine.db.evidence_validation import _date, _interval, _observation_facts, _timestamp


CANDIDATE_BYTES = 4_194_304
PAYLOAD_BYTES = 16_777_216
INPUT = "riskengine.v6.fixture-input"
RESULT = "riskengine.v6.fixture-result"
CANDIDATE = "riskengine.reconciliation-candidate"
SEMANTICS = "d3b4a-244e6af6162824d777ca165e61dab0a232aa9937"
ALGORITHM = "storage-fixture-v1"
POLICY = "storage-fixture-policy-v1"
_PUBLISHED_SOURCES = (
    ("evidence_reconciliation.py", "515daa87ce01680f14a52c585b90048587c087cbc2ac6fb7f21902c9b8dcb497"),
    ("action_evidence.py", "16a9211aa6eb2208379b7a4ac7159b284426327ffd10efe50e942027001eae28"),
    ("evidence_encoding.py", "209f8c4e1c30bcfa9d96449c65de2f12138029258118567e3d51f8065c165d3d"),
)


def _register_published():
    # Checkout line endings do not affect the pinned Python source. Missing
    # sources or changed code leave the profile inspectable only.
    try:
        for name, digest in _PUBLISHED_SOURCES:
            source = Path(__file__).with_name(name).read_bytes().replace(b"\r\n", b"\n")
            if sha256(source).hexdigest() != digest:
                return None
    except OSError:
        return None
    return historical.reconcile, historical.canonical_candidate


_PINNED = _register_published()


class AssessmentError(lifecycle.DatabaseLifecycleError):
    def __init__(self, code, reason):
        self.code = code
        self.reason = reason
        super().__init__(f"{code}: {reason}")


def _need(test, reason, code="malformed_payload"):
    if not test:
        raise AssessmentError(code, reason)


class WorkBudget:
    def __init__(self, limits):
        limits = (None, None, None) if limits is None else limits
        _need(type(limits) is tuple and len(limits) == 3 and all(
            n is None or type(n) is int and n >= 0 for n in limits
        ), "verification work budget")
        self.remaining = list(limits)

    def charge(self, index, amount):
        left = self.remaining[index]
        if left is not None:
            _need(amount <= left, ("aggregate visits", "payload bytes", "replay attempts")[index], "resource_limit")
            self.remaining[index] = left - amount


def _wire(value):
    return json.dumps(value, ensure_ascii=True, separators=(",", ":")).encode("ascii")


# A scalar is bounded before decoding it, independently of the whole-tree cap.
_TOKEN = re.compile(rb'-?(?:0|[1-9][0-9]*)|true|false|null|[\[\],]|[ \t\r\n]+')
_INT = re.compile(r"0|-?[1-9][0-9]*", re.ASCII)
_HEX = re.compile(r"[0-9a-f]+", re.ASCII)


def _decode(raw):
    _need(raw.isascii(), "payload ASCII")
    tokens = depth = pos = 0
    while pos < len(raw):
        first = raw[pos]
        if first not in b" ,]\t\n\r":
            tokens += 1
            _need(tokens <= 1_048_576, "JSON tokens", "resource_limit")
        if first == 91:
            depth += 1
            _need(depth <= 24, "JSON depth", "resource_limit")
        elif first == 93:
            depth -= 1
            _need(depth >= 0, "JSON array")
        elif first == 34:
            pos = _check_string(raw, pos)
            continue
        token = _TOKEN.match(raw, pos)
        _need(token is not None, "JSON token")
        if first in b"-0123456789":
            _need(token.end() - pos <= 20, "integer token", "resource_limit")
        pos = token.end()
    _need(depth == 0, "JSON array")
    return json.loads(raw)


_STRING_UNIT = re.compile(rb'[^"\\\x00-\x1f]|\\(?:["\\/bfnrt]|u[0-9a-fA-F]{4})')


def _check_string(raw, start):
    pos = start + 1
    size = 0
    while pos < len(raw) and raw[pos] != 34:
        if 32 <= raw[pos] < 128 and raw[pos] != 92:
            size += 1
            pos += 1
        else:
            start_escape = pos
            match = _STRING_UNIT.match(raw, pos)
            _need(match is not None, "JSON string")
            pos = match.end()
            if raw[start_escape:start_escape + 2] == b"\\u":
                value = int(raw[pos - 4:pos], 16)
                if 0xD800 <= value <= 0xDBFF:
                    _need(raw[pos:pos + 2] == b"\\u"
                          and re.fullmatch(rb"[0-9a-fA-F]{4}", raw[pos + 2:pos + 6])
                          and 0xDC00 <= int(raw[pos + 2:pos + 6], 16) <= 0xDFFF, "Unicode scalar")
                    pos += 6
                    size += 4
                else:
                    _need(not 0xDC00 <= value <= 0xDFFF, "Unicode scalar")
                    size += len(chr(value).encode("utf-8"))
            else:
                size += 1
        _need(size <= 32768, "decoded string bytes", "resource_limit")
    _need(pos < len(raw), "unterminated string")
    return pos + 1


def _array(value, name, *, size=None, limit=None):
    _need(type(value) is list and (size is None or len(value) == size), name)
    if limit is not None:
        _need(len(value) <= limit, name, "resource_limit")
    return value


def _text(value, reason):
    _need(type(value) is str, reason)
    return value


def _integer(value, reason, *, low=1):
    _need(type(value) is str and bool(_INT.fullmatch(value)), reason)
    _need(len(value) <= 20, reason, "resource_limit")
    number = int(value)
    _need(low <= number < 2**63, reason)
    return number


def _binary(value, size, reason):
    _need(type(value) is str and len(value) == size * 2 and bool(_HEX.fullmatch(value)), reason)
    return bytes.fromhex(value)


def _real(value, reason):
    number, = unpack(">d", _binary(value, 8, reason))
    _need(number > 0 and math.isfinite(number), reason)


def _ordered(items, reason):
    _need(all(left < right for left, right in zip(items, items[1:])), reason)


def _envelope(doc, kind, field):
    _need(type(doc) is list and len(doc) >= 2 and type(doc[0]) is str and type(doc[1]) is int, field)
    _need(doc[:2] == [kind, 1], field, "unsupported_version")


def _version(value, expected, axis):
    _text(value, axis)
    _need(value == expected, axis, "unsupported_version")


def _formats(inp, candidate, result):
    _envelope(inp, INPUT, "input_format")
    _array(inp, "fixture input", size=14)
    _version(inp[2], SEMANTICS, "reconciliation_semantics")
    _version(inp[3], "1", "candidate_format")
    _envelope(candidate, CANDIDATE, "candidate_format")
    _version(inp[4], ALGORITHM, "assessment_algorithm")
    _envelope(result, RESULT, "result_format")
    _array(result, "fixture result", size=10)
    _version(inp[6], "1", "result_format")
    for val, known, axis in zip(result[3:6], (SEMANTICS, "1", ALGORITHM),
                                ("reconciliation_semantics", "candidate_format", "assessment_algorithm")):
        _version(val, known, axis)
    _text(inp[5], "fixture policy")
    _text(result[6], "fixture policy mirror")
    _need(inp[5] == result[6] == POLICY, "version_tuple", "inconsistent_record")


@dataclass(frozen=True)
class Inspection:
    assessment_id: bytes
    blobs: tuple[bytes, bytes, bytes]
    computed_hashes: tuple[bytes, bytes, bytes]
    stored_hash_matches: tuple[bool, bool, bool]
    recognized_headers: tuple[bool, bool, bool]
    assurance: str = "inspection_only"


def _header(db, key):
    _need(type(key) is bytes and len(key) == 32, "assessment identity", "invalid_reference")
    row = db.execute("""
        SELECT instrument_id, parent_projection_id, capture_database_id, capture_write_epoch,
               evidence_revision, candidate_sha256, result_sha256,
               typeof(candidate_bytes), typeof(input_bytes), typeof(result_bytes),
               length(candidate_bytes), length(input_bytes), length(result_bytes)
        FROM main.corporate_action_assessments WHERE assessment_id = ?
    """, (key,)).fetchone()
    _need(row is not None, "assessment absent", "invalid_reference")
    _need(row[7:10] == ("blob",) * 3, "payload storage class")
    for length, cap in zip(row[10:], (CANDIDATE_BYTES, PAYLOAD_BYTES, PAYLOAD_BYTES)):
        _need(0 < length <= cap, "payload length", "resource_limit")
    return row


def _payloads(db, key):
    return db.execute(
        "SELECT candidate_bytes,input_bytes,result_bytes FROM main.corporate_action_assessments WHERE assessment_id=?",
        (key,),
    ).fetchone()


def inspect_record(db, key):
    row = _header(db, key)
    blobs = _payloads(db, key)
    computed = tuple(sha256(blob).digest() for blob in blobs)
    recognized = tuple(blob.startswith(_wire([domain, 1])[:-1] + b",")
                       for blob, domain in zip(blobs, (CANDIDATE, INPUT, RESULT)))
    return Inspection(key, blobs, computed, tuple(a == b for a, b in zip(computed, (row[5], key, row[6]))),
                      recognized)


def _mapping_key(row):
    provider, instrument, version = _array(row, "mapping key", size=3)
    return _text(provider, "provider"), _integer(instrument, "instrument"), _text(version, "mapping version")


def _mapping_wire_key(row):
    _array(row, "historical mapping", size=10)
    instrument = _array(row[1], "listing", size=6)[0]
    return _mapping_key([row[4], instrument, row[0]])


def _refs(db, key):
    links = db.execute("""
        SELECT mapping_id,reconciliation_role,assessment_role
        FROM main.corporate_action_assessment_mappings WHERE assessment_id=? ORDER BY mapping_id LIMIT 257
    """, (key,)).fetchall()
    observations = db.execute("""
        SELECT observation_id,mapping_id FROM main.corporate_action_assessment_observations
        WHERE assessment_id=? ORDER BY observation_id LIMIT 1025
    """, (key,)).fetchall()
    _need(len(links) <= 256 and len(observations) <= 1024
          and sum(row[1] for row in links) <= 128 and sum(row[2] for row in links) <= 128,
          "dependency links", "resource_limit")
    return links, observations


def _historical_mapping(db, key, revision):
    row = db.execute("""
        SELECT m.instrument_id,l.security_key,l.listing_key,l.mic,l.currency,l.asset_type,
               m.provider_key,m.provider_listing_key,m.symbol,m.mapping_version,m.valid_from,m.valid_through,
               m.identity_state,m.listing_level,l.listing_version,l.valid_from,l.valid_through
        FROM main.evidence_mapping_versions m JOIN main.evidence_listing_versions l USING(listing_id)
        WHERE m.mapping_id=?
          AND EXISTS (
              SELECT 1 FROM main.evidence_observations o JOIN main.evidence_intake_receipts r USING(observation_id)
              WHERE o.mapping_id=m.mapping_id AND r.revision<=?
          )
    """, (key, revision)).fetchone()
    _need(row is not None, "mapping not visible at capture", "invalid_reference")
    listing = Listing(*row[:6])
    mapping = Mapping(listing, *row[6:10], _interval(*row[10:12]), IdentityState(row[12]), bool(row[13]))
    return historical.HistoricalMapping(mapping, row[14], _interval(*row[15:17]))


def _bound_observation(db, key, mapping, revision):
    receipt = db.execute("SELECT revision FROM main.evidence_intake_receipts WHERE observation_id=?", (key,)).fetchone()
    _need(receipt is not None and receipt[0] <= revision, "observation after capture", "invalid_reference")
    facts = _observation_facts(db, key)
    name, begin, end, observed, completeness, origin, final, closure, conflict, superseded, unresolved = facts["observation"]
    events = tuple(Action(event, version, _date(day), ActionKind(kind),
                          stored_component(*before) if before else None,
                          stored_component(*after) if after else None,
                          (event, predecessor) if predecessor else None)
                   for event, version, day, kind, predecessor, before, after in facts["events"])
    return Evidence(name, mapping, SYNTHETIC_CONTRACT[1], _interval(begin, end), _timestamp(observed),
                    _date(final) if final else None, Completeness(completeness), Origin(origin),
                    closure, events, conflict, superseded, unresolved)


def _clock(value):
    _need(type(value) is str, "UTC clock")
    result = _timestamp(value)
    _need(historical._clock(result) == value, "UTC clock")
    return result


def _parent(value):
    database, instrument, projection = _array(value, "parent", size=3)
    return historical.ParentIdentity(_binary(database, 16, "database"), _integer(instrument, "instrument"),
                                     _integer(projection, "projection", low=-(2**63))
                                     if projection is not None else None)


def _listing(value):
    instrument, *text = _array(value, "listing", size=6)
    return Listing(_integer(instrument, "instrument"), *(_text(v, "listing field") for v in text))


def _event_ref(value):
    return historical.EventReference(*(_text(v, "event reference")
                                       for v in _array(value, "event reference", size=3)))


def _bridge(value, mappings):
    parent, member, day, kind, ratio, mapping, event, predecessors, intent, policy = _array(
        value, "bridge", size=10
    )
    key = _mapping_wire_key(mapping)
    resolved = mappings.get(key)
    _need(resolved is not None and _wire(historical._mapping(resolved)) == _wire(mapping),
          "bridge mapping", "invalid_reference")
    return historical.LegacyBridge(
        _parent(parent), _integer(member, "legacy member", low=-(2**63)), _date(day), ActionKind(kind),
        _binary(ratio, 8, "legacy ratio"), resolved, _event_ref(event),
        tuple(_event_ref(p) for p in _array(predecessors, "bridge predecessors", limit=31)),
        historical.Intent(intent), _integer(policy, "bridge policy"),
    )


def _currency(value):
    _need(type(value) is str and bool(re.fullmatch("[A-Z]{3}", value)), "currency")


@dataclass
class _LedgerCounts:
    entries: int = 0
    assertions: int = 0


def _portfolio(value, ledger_end, instrument, mappings, trade_ids, cash_ids, counts):
    portfolio, currency, trades, movements, assertions = _array(value, "portfolio", size=5)
    _currency(currency)
    _array(trades, "transactions")
    _array(movements, "cash flows")
    _array(assertions, "unit assertions")
    counts.entries += len(trades) + len(movements)
    counts.assertions += len(assertions)
    _need(counts.entries <= 32768 and counts.assertions <= 32768, "ledger entries", "resource_limit")
    owned = {}
    trade_order = []
    cash_order = []
    for trade in trades:
        trade_id, trade_instrument, day, side, quantity, price, code, source = _array(trade, "transaction", size=8)
        trade_id = _integer(trade_id, "transaction")
        trade_instrument = _integer(trade_instrument, "transaction instrument")
        day = _date(day)
        _need(trade_id not in trade_ids and day <= ledger_end and side in ("BUY", "SELL"), "transaction binding")
        trade_ids.add(trade_id)
        owned[trade_id] = day, trade_instrument
        trade_order.append((day, trade_id))
        _real(quantity, "quantity")
        _real(price, "trade price")
        _currency(code)
        _text(source, "transaction source")
    for movement in movements:
        cash_id, day, kind, amount, code, source = _array(movement, "cash flow", size=6)
        cash_id = _integer(cash_id, "cash flow")
        day = _date(day)
        _need(cash_id not in cash_ids and day <= ledger_end and kind in ("DEPOSIT", "WITHDRAWAL"), "cash flow binding")
        cash_ids.add(cash_id)
        cash_order.append((day, cash_id))
        _real(amount, "cash amount")
        _currency(code)
        _text(source, "cash source")
    _ordered(trade_order, "transaction ordering")
    _ordered(cash_order, "cash ordering")
    used = set()
    assertion_order = []
    for assertion in assertions:
        trade_id, mapping, listing_version, convention = _array(assertion, "unit assertion", size=4)
        trade_id = _integer(trade_id, "asserted transaction")
        key = _mapping_key(mapping)
        value = mappings.get(key)
        trade = owned.get(trade_id)
        _need(value is not None and trade is not None and trade[1] == instrument
              and value.listing_version == listing_version and convention == SYNTHETIC_CONTRACT[5]
              and value.mapping.valid.start <= trade[0] <= value.mapping.valid.end,
              "unit assertion binding", "invalid_reference")
        used.add(key)
        assertion_order.append(trade_id)
    _ordered(assertion_order, "unit assertion ordering")
    return _integer(portfolio, "portfolio"), used


def _impact(request, portfolios, prices, instrument, mappings, clock):
    cutoff, through, report, fractional = _array(request, "impact request", size=4)
    cutoff, through = _date(cutoff), _date(through)
    _need(cutoff <= clock.date() and through >= cutoff and type(fractional) is bool, "impact dates or units")
    reports = [_date(day) for day in _array(report, "report cutoffs", limit=1024)]
    _ordered(reports, "report cutoff ordering")
    _need(not reports or reports[-1] <= cutoff, "report cutoff")
    trade_ids, cash_ids, used = set(), set(), set()
    order = []
    counts = _LedgerCounts()
    for row in _array(portfolios, "portfolios", limit=128):
        portfolio, refs = _portfolio(row, through, instrument, mappings, trade_ids, cash_ids, counts)
        order.append(portfolio)
        used.update(refs)
    _ordered(order, "portfolio ordering")
    _need(used == mappings.keys(), "assessment mappings differ from assertions", "invalid_reference")
    order = []
    for row in _array(prices, "prices", limit=8192):
        purpose, target, base, quote, day, kind, rate, source, retrieved = _array(row, "price", size=9)
        _currency(base)
        _currency(quote)
        _need((purpose == "market" and target is not None and base == quote and kind in ("close", "adjusted_close"))
              or (purpose == "fx" and target is None and base != quote and kind == "spot"), "price scope")
        target = _integer(target, "price instrument") if target is not None else 0
        _real(rate, "price rate")
        _need(bool(_text(source, "price source")) and _clock(retrieved) <= clock, "price retrieval")
        order.append((purpose, target, base, quote, _date(day), kind))
    _ordered(order, "price ordering")
    return cutoff


def _mapping_sets(db, link_rows, reconciliation, assessment, instrument, revision):
    groups = ({}, {})
    by_id = {}
    for mapping_id, r_role, a_role in link_rows:
        item = _historical_mapping(db, mapping_id, revision)
        mapping = item.mapping
        _need(mapping.listing.instrument == instrument, "mapping instrument", "invalid_reference")
        key = mapping.provider, instrument, mapping.version
        if r_role:
            groups[0][key] = item
            by_id[mapping_id] = key
        if a_role:
            groups[1][key] = item
    for payload, resolved in zip((reconciliation, assessment), groups):
        keys = [_mapping_wire_key(row) for row in _array(payload, "mapping role", limit=128)]
        _ordered(keys, "mapping ordering")
        _need(set(keys) == resolved.keys(), "mapping link set", "invalid_reference")
        for key, row in zip(keys, payload):
            _need(_wire(historical._mapping(resolved[key])) == _wire(row),
                  "mapping does not match V5", "invalid_reference")
    return groups[0], groups[1], by_id


_MEMBERSHIP_COUNT = """
    SELECT count(*) FROM (
        SELECT 1 FROM main.evidence_observation_events
        WHERE observation_id = ? LIMIT ?
    )
"""
_MEMBERSHIP_LIMIT = 8192
_OBSERVATION_MEMBERSHIP_LIMIT = 128


def _observations(db, supplied, links, resolved, by_id, revision):
    _array(supplied, "observations", limit=1024)
    total = sum(len(_array(_array(row, "observation", size=12)[11], "memberships",
                           limit=_OBSERVATION_MEMBERSHIP_LIMIT))
                for row in supplied)
    _need(total <= _MEMBERSHIP_LIMIT, "memberships", "resource_limit")
    _need(len(supplied) == len(links), "observation link set", "invalid_reference")
    remaining = _MEMBERSHIP_LIMIT
    for observation_id, _ in links:
        allowance = min(remaining, _OBSERVATION_MEMBERSHIP_LIMIT)
        count, = db.execute(_MEMBERSHIP_COUNT, (observation_id, allowance + 1)).fetchone()
        _need(count <= allowance, "durable observation memberships", "resource_limit")
        remaining -= count

    expected = {}
    for observation_id, mapping_id in links:
        key = by_id[mapping_id]
        item = _bound_observation(db, observation_id, resolved[key].mapping, revision)
        expected[(*key, item.observation)] = item
    order = []
    values = []
    for row in supplied:
        key = _mapping_key(row[0])
        observation_key = (*key, _text(row[1], "observation key"))
        order.append(observation_key)
        item = expected.get(observation_key)
        _need(item is not None and _wire((row[0], *historical._observation(item)[1:])) == _wire(row),
              "observation facts or membership", "invalid_reference")
        values.append(item)
    _ordered(order, "observation ordering")
    return tuple(values)


def _reconstruct(db, inp, row, database, revision, link_rows, observation_links):
    capture_database, epoch, cutoff, clock_text = _array(inp[8], "capture context", size=4)
    context = historical.SnapshotContext(_integer(cutoff, "evidence revision", low=0),
                                         _binary(epoch, 16, "write epoch"))
    clock = _clock(clock_text)
    parent, listing, contract, policy, fixture_clock, required, acquisitions, members, mappings, observations, bridges = (
        _array(inp[9], "reconciliation", size=11)
    )
    parent = _parent(parent)
    listing = _listing(listing)
    capture_database = _binary(capture_database, 16, "capture database")
    _need((parent.instrument, parent.projection_id, capture_database, context.write_epoch, context.revision) == row[:5]
          and parent.database_id == capture_database == database and any(context.write_epoch)
          and context.revision <= revision and parent.instrument == listing.instrument and clock_text == fixture_clock,
          "historical context mirror", "inconsistent_record")
    _need(_wire(contract) == _wire((*SYNTHETIC_CONTRACT[:-1], str(SYNTHETIC_CONTRACT[-1]))) and policy == "1",
          "reconciliation contract", "inconsistent_record")
    _array(members, "legacy members", limit=2048)
    accepted = _members(db, parent.projection_id)
    _need(_wire(tuple(map(historical._member, accepted))) == _wire(members),
          "historical legacy members", "invalid_reference")
    r_set, a_set, by_id = _mapping_sets(db, link_rows, mappings, inp[10], parent.instrument, context.revision)
    observed = _observations(db, observations, observation_links, r_set, by_id, context.revision)
    exposure = tuple(historical.CoverageRequirement(*map(_date, _array(item, "requirement", size=2)))
                     for item in _array(required, "requirements", limit=128))
    days = tuple(map(_date, _array(acquisitions, "acquisition days", limit=128)))
    _ordered(exposure, "requirement ordering")
    _ordered(days, "acquisition ordering")
    bridge_values = tuple(_bridge(item, r_set) for item in _array(bridges, "bridges", limit=2048))
    _ordered([(item.event, item.member_id) for item in bridge_values], "bridge ordering")
    cutoff = _impact(inp[11], inp[12], inp[13], parent.instrument, a_set, clock)
    _need(all(item.cutoff <= cutoff for item in exposure) and all(day <= cutoff for day in days),
          "reconciliation requirement after cutoff", "inconsistent_record")
    return historical.ReconciliationInput(
        historical.Scope(listing, exposure, days, clock), parent, accepted,
        tuple(r_set[key] for key in sorted(r_set)), observed, context, bridge_values,
    )


def verify_record(db, key, metadata, revision, budget):
    budget.charge(0, 1)
    row = _header(db, key)
    links, observations = _refs(db, key)
    budget.charge(1, sum(row[10:]))
    candidate_bytes, input_bytes, result_bytes = _payloads(db, key)
    try:
        inp = _decode(input_bytes)
        candidate = _decode(candidate_bytes)
        result = _decode(result_bytes)
        _formats(inp, candidate, result)
        _need(all(_wire(decoded) == raw for decoded, raw in (
            (inp, input_bytes), (candidate, candidate_bytes), (result, result_bytes),
        )), "canonical bytes", "noncanonical_payload")
        _need(sha256(input_bytes).digest() == key and sha256(candidate_bytes).digest() == row[5]
              and sha256(result_bytes).digest() == row[6], "stored digest", "fingerprint_mismatch")
        _need(_binary(inp[7], 32, "candidate digest") == row[5]
              and _binary(result[2], 32, "result input digest") == key,
              "payload digest mirror", "inconsistent_record")
        _need(_PINNED is not None, "historical_evaluator_unavailable", "unsupported_version")
        typed = _reconstruct(db, inp, row, metadata.database_id, revision, links, observations)
        budget.charge(2, 1)
        evaluator, encoder = _PINNED
        replay = evaluator(typed)
        _need(not any(item.reason is historical.Reason.LIMIT for item in replay.diagnostics),
              "pinned replay resource limit", "resource_limit")
        _need(replay.outcome is historical.Outcome.RECONCILED_UNASSESSED and not replay.diagnostics
              and replay.candidate is not None and encoder(replay.candidate) == candidate_bytes,
              "pinned candidate replay", "inconsistent_record")
        expected = [RESULT, 1, key.hex(), SEMANTICS, "1", ALGORITHM, POLICY, "fixture_unassessed", [], []]
        _need(_wire(expected) == result_bytes, "fixed fixture result", "inconsistent_record")
    except AssessmentError:
        raise
    except historical.InputError as error:
        code = "resource_limit" if error.diagnostic.reason is historical.Reason.LIMIT else "inconsistent_record"
        raise AssessmentError(code, str(error)) from None
    except (TypeError, ValueError, UnicodeError, KeyError, OverflowError) as error:
        raise AssessmentError("malformed_payload", str(error)) from None
