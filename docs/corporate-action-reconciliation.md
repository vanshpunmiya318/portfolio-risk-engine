# D3B4A synthetic evidence reconciliation

D3B4A proposes one complete instrument projection under supplied exposure and
identity requirements. A successful result is `reconciled_unassessed`. Its
scope covers the caller's requirements only. Historical provenance
authentication, affected-ledger discovery, execution-unit verification,
accounting replay, financial assessment, durable decisions, and activation
belong to later checkpoints.

## Offline snapshot authority

`open_reconciliation_snapshot(absolute_managed_root, authorize=True)` grants a
thread-bound scoped loader for a single owned read transaction. The managed
path policy and existing ownership file are required. The grant holds shared
managed ownership and verifies the source file identity, pending state, and
sidecars before and after reconstruction. It owns its SQLite connection and
opens it in read-only mode with `query_only` enabled. It accepts neither a
caller connection nor a caller transaction. The existing V5 validator checks
the main schema, TEMP objects, attached databases, integrity, the V4 accepted
projection, and evidence receipts within the same read transaction. One
full-image validation establishes the grant and its evidence revision. Any
number of scoped reads may reuse that stable image during the grant.

The callable accepts only a typed scope and optional bridges, and returns an
immutable `ReconciliationInput` or a structured blocked result. Context setup
errors use `InputError` with an `invalid_snapshot_context` diagnostic. No SQL
handle escapes the grant. The captured input can be reconciled after the grant
expires. It records the captured revision and write epoch, which a future
consumer would have to compare to current state before relying on it.

## Scope, evidence, and projection

- Scope binds the application instrument ID and explicit security, listing,
  venue, currency, and asset type. It carries the exact published synthetic
  contract tuple, policy version 1, a UTC fixture clock, exposure declarations,
  and separate acquisition dates. The V5 reader reconstructs the accepted
  parent from the instrument's published V4 head, or binds an empty baseline
  to the database and instrument when there is no head. The pure input also
  supports an accepted member with explicit synthetic event identity.
- Each exposure is `(anchor, cutoff]`. Equal endpoints have empty exposure.
  Overlapping and adjacent intervals are unioned using inclusive internal
  endpoints, with all original declarations preserved in the candidate.
  Duplicate declarations are malformed. Acquisition dates require a verified
  historical listing-level mapping even for empty exposure. They do not
  require split coverage on that date or establish execution units.
- Mappings must belong to the explicit historical listing and fit inside its
  version's validity interval. Adjacent periods can jointly qualify when the
  instrument, security, listing characteristics, provider listing and
  contract remain continuous over the connected scope. A mapping version is
  its own event namespace, even across a continuous listing transition.
- Current complete or complete-empty observations require the registered
  closure marker and a retrieval time between the explicit clock and seven
  days before it, inclusive. Final-through truncates qualifying coverage;
  a provisional suffix is reported and blocks a proposal. Only the
  intersection of the declared coverage, final-through, and requested
  exposure supplies positive coverage.
- Assertion relevance starts with event versions whose effective dates fall
  in requested exposure or on an acquisition day. The pure interface also
  seeds the logical keys of accepted synthetic members on those dates.
  A seed selects the logical event key within its mapping, including older
  predecessors, date moves, cancellations and competing versions. Each
  observation reached through these memberships is read in full and
  deduplicated with observations reached by coverage overlap. Other event
  keys in a selected observation do not become applicable solely because
  that observation was retrieved. Acquisition-only keys can produce identity
  or assertion diagnostics without proposing changes to split slots.
- An observation can assert a relevant event even when its declared
  coverage excludes the event date. A current assertion used for lineage
  must satisfy freshness, closure, completeness and flag checks, with
  final-through reaching its head date. This supplies no coverage outside
  the observation's declared window. Unsupported applicable heads and
  unresolved applicable assertions block the proposal. Superseded
  observations retain their immutable facts without supplying positive
  coverage or competing as current assertions. Each complete observation
  must account for active splits in its qualified window. Complete-empty
  coverage cannot cancel an accepted member or suppress an explicit
  cancellation or conflict.
- Explicit event memberships and predecessor versions form head-first chains
  scoped by the historical mapping. Current assertions of the same lineage
  must agree. An unresolved predecessor, competing head, unsupported head,
  or ambiguous accounting split slot blocks materialization. Correction or
  cancellation of a synthetic accepted member requires its exact assertion
  in the predecessor chain, even when the effective date moves. A proposed
  projection can have only one active version per mapping-scoped logical
  event and only one split per accounting date. Cross-date corrections
  require coverage and historical identity at both the old and new slots.
  Retrieval time cannot select a winner.
- Immutable validation covers the entire bounded pure input before
  observation selection or voting. This includes supplied historical
  mappings, all supplied observations and their memberships, and scoped
  synthetic parent events. Listing identity is instrument, listing key and
  version. Mapping identity is provider, instrument and version. Event
  scopes and observations bind the listing, provider listing and contract
  under that mapping identity. Historical mapping records establish the
  listing and provider listing and, for the synthetic provider, the fixture
  contract. Where no historical record is supplied, the supplied claims
  must agree with one another. An unaffected retained event can refer to
  a historical mapping whose record is outside the supplied bundle.
  A scoped retained event also participates in the stable listing-key
  binding to instrument, security and MIC. Event versions are keyed by
  mapping, event key and version, and observations
  by mapping and observation key. An observation binds its exact membership
  set, and an event version binds its predecessor within the same logical
  event. Identical observation rows can repeat and collapse to one. Divergent
  payloads receive an `immutable_fact_conflict` diagnostic even when the
  conflicting observation is out of window or superseded. Validation of a
  fact grants neither coverage nor voting eligibility. The snapshot reader
  still supplies only the facts selected by its existing bounded queries.
- Observation shape and membership defects use fixed diagnostic labels.
  The validator collects these labels across rows, including rows with
  identical observation keys, and checks usable facts even when another
  field is malformed. Accepted-member defects and bridge shape or
  duplicate-binding defects also use fixed labels. Refusals deduplicate
  and sort diagnostics by reason, references and interval, without sorting
  malformed payloads. Collection limits are checked before validation.
- A legacy bridge is an explicit proposed replacement or cancellation. It
  binds the exact database-scoped parent and original member ID, effective
  date, split kind, raw binary64 bits, historical listing and mapping,
  synthetic chain head and ordered predecessor references, and bridge policy
  version. The member and evidence must match each field. An unused,
  ambiguous, conflicting, or missing required bridge blocks the proposal.
  The bridge is included in candidate identity.
- A reconciled candidate lists every proposed split slot in ascending
  effective-date order, retains unaffected accepted members, and records
  explicit additions, replacements, and cancellations with predecessor
  provenance. An explicit removal of the last member yields an empty member
  tuple with a cancellation and `unchanged == False`. An unchanged proposal
  may itself have an empty baseline. A blocked result has no candidate or
  semantic fingerprint. Its ordered diagnostic list records why, with
  mapping, observation, event, or interval references as available.

## Canonical identity

The candidate version 1 format is compact ASCII JSON, with positions fixed as
below, no whitespace or newline, and standard JSON escapes as emitted by
`ensure_ascii=True`. Date strings use YYYY-MM-DD and clocks are UTC with six
fractional digits and Z. Integers inside facts are decimal strings. Bytes are
lowercase hexadecimal. Null is used for absent values. Enum values use their
published strings. Identifiers preserve case.

The top-level array contains the domain string
`riskengine.reconciliation-candidate`, the JSON integer `1`, parent, listing,
contract, reconciliation policy, fixture clock, sorted anchor/cutoff pairs,
sorted acquisition dates, mappings, observations, qualified intervals,
proposed members, and changes in that order. The contract is the published
eight-field registry tuple with maximum age expressed as a decimal string.
The following arrays specify the nested positions.

| Fact | Array positions |
| --- | --- |
| Parent | Database ID, instrument ID, accepted head ID or null |
| Listing | Instrument ID, security key, listing key, venue, currency, asset type |
| Mapping | Mapping version, listing, listing version, listing validity pair, provider, provider listing key, symbol, mapping validity pair, identity state, listing-level flag |
| Observation | Mapping version, observation key, covered pair, retrieval clock, final-through, completeness, origin, closure, conflict, superseded, reconciliation flag, event memberships |
| Action | Scope array of listing, provider, provider listing, contract key and mapping version, followed by event key, version, date, kind, predecessor key/version pair, before and after components |
| Qualified interval | Mapping version, observation key, inclusive qualified interval pairs |
| Legacy member | `legacy`, original action ID, date, original eight ratio bytes, source, original retrieval text |
| Synthetic member | `synthetic`, scoped action |
| Change | Intent, prior member or null, head-first action chain, bridge or null |
| Bridge | Parent, original action ID, date, split kind, original ratio bytes, mapping, event reference, predecessor references, intent, bridge policy |
| Event reference | Mapping version, event key, version |

Mappings sort by version, observations by mapping version and observation key,
and memberships by scoped event reference. Changes sort by head date then
event reference. A component is a positive coefficient without leading or
trailing zeroes paired with its base-10 exponent. Equivalent decimal
spellings therefore encode identically. The original legacy ratio bytes keep
their own tag and are never converted into exact synthetic components.

The SHA-256 of these bytes is the exact proposal identity. Database identity
is logical, and head and original action IDs are scoped to that identity.
Physical path, inode, SQLite encoding, evidence surrogate IDs, write epoch,
and global evidence revision are absent from the bytes. Epoch and revision
travel separately as snapshot context. Materialized slots are a separate
ordered view of dates and binary64 ratios. Equal slot bits can mask different
exact split components or a different proposal intent. Financial assessment
identity is a later concern. The two literal vectors in the focused tests
bind the empty unchanged proposal and a retained legacy member including
non-ASCII provenance and an embedded NUL.

## Limits and work

Each reconstruction supports up to 128 supplied exposure declarations and
128 acquisition dates, 128 mapping segments, 1,024 applicable observations,
8,192 event memberships, 2,048 accepted or proposed members, and 2,048 bridge
assertions. The V5 per-observation and per-lineage maxima remain 128 and 32.
The reader uses indexed mapping seeks and indexed observation range
retrieval. For assertions, SQLite seeks the applicable mapping in an
event index and scans its versions against bounded date ranges because
the published schema has no effective-date index. The measured plan
uses the predecessor index for the mapping seek. The reverse membership index
then expands only the selected mapping and event keys to observation IDs.
The coverage and assertion scans share one deduplicated observation budget,
with overflow sentinels and the existing scoped SQLite budget of
approximately four million instructions. Long same-mapping histories can
consume more scoped work even when their unrelated assertions are excluded
from the candidate. The full
image validation at grant opening still scales with database history and
has no lifetime observation cap. The pure computation never expands intervals
into dates, bounds event and member work, and uses date indexes for overlap
consistency. Legacy provenance has a 32 KiB UTF-8 limit per field. Canonical
output is bounded to 4 MiB. Exhaustion returns a resource diagnostic without
a partially qualified proposal.

D3B4A performs no data writes against the accepted database. Ordinary V5
application admission remains refused. Existing limitations include the
POSIX first-use ownership hard-link race and unqualified native POSIX
execution, unsupported V5 hot-journal recovery, the UTF-16 financial receipt
restriction, cooperating-process ownership, no general hostile-process or
power-loss guarantee, and unresolved production provider rights and
qualification.
