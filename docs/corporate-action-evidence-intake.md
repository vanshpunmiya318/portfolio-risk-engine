# Offline synthetic evidence intake

`riskengine.db.evidence_intake.open_synthetic_intake(root, authorize=True)`
is an internal Python context manager for trusted offline callers. Stop the
application and select a dedicated managed V5 data root outside the repository.
Give explicit authorization for this synthetic operation. The context manager
acquires exclusive maintenance ownership and validates the complete standalone
image in a stable read-only snapshot before granting access.

The grant binds the current physical image, logical database ID, and write
epoch. Use it on the acquiring thread while its context is open. Closing the
context revokes it. Intake and lookup check the current image and context again
in an operation-owned transaction. A pending maintenance marker or unexpected
sidecars prevent use. Cooperating maintenance cannot replace the image during
the grant. Reopening after replacement validates the new image. Restore rotates
the epoch even when restoring an earlier revision; adoption rotates the
identity and epoch. Retain the original operation context when retrying.

This is a cooperating local-process boundary. Explicit authorization and
exclusive ownership grant the capability. Paths, IDs and epochs select and
fence operations. They are not passwords. The grant does not authenticate a
caller cryptographically or protect against arbitrary in-process code or
noncooperating filesystem changes.

## Request and result

Within the context, `grant.submit(request_bytes)` accepts UTF-8 JSON with
exactly these fields. Encode the ordered facts as arrays.

| Field | Format and order |
|---|---|
| `database_id`, `write_epoch`, `operation_id` | Nonzero, lowercase 32-character hex strings. Obtain the first two from `grant.context`. Allocate one operation ID and retain it until the outcome is known. |
| `expected_revision` | Integer, zero through 2⁶³−1. |
| `contract` | `["synthetic","d3b3-fixture","1","synthetic","explicit_historical_listing_v1","split_before_trades","fixture_marker_v1",604800]` |
| `listing` | Instrument ID, security key, listing key, listing version, MIC, currency, asset type, valid from, valid through. |
| `mapping` | Provider key, mapping version, provider listing key, symbol, uppercase symbol key, valid from, valid through, identity state, listing-level flag. |
| `observation` | Observation key, covered from, covered through, retrieved UTC, completeness, origin, final-through date or null, closure reference or null, conflict flag, superseded flag, reconciliation flag. |
| `events` | Array of event versions, possibly empty. Each contains event key, version, effective date, kind, predecessor version or null, before decimal token or null, after decimal token or null. Include every required predecessor in this observation. |

Dates use Gregorian `YYYY-MM-DD`. UTC timestamps use six fractional digits
and a final `Z`. Flags are JSON booleans. The origin is `synthetic` and the
recognized closure reference is `fixture-closed-v1`. Preserve identifier
case. Send split components as decimal strings, including when they are
integral. Equivalent permitted spellings canonicalize identically. Distinct
exact components remain distinct even when they yield the same binary64 ratio.

Intake stores assertions including incomplete coverage, unsupported events,
explicit cancellations, and competing branches in separate observations.
Omission creates no cancellation. The operation does not assess freshness
against a wall clock or infer coverage. Separate synthetic qualification
uses D3A's explicit fixture clock and policy. Internal consistency establishes
neither historical authenticity nor accounting authority. Intake leaves
ordinary catalog, valuation, receipts, and projection rows untouched.

Each request is limited to 256 KiB of raw UTF-8 and 256 KiB after canonical
encoding, three nesting levels, 128 event memberships, 32 versions per
observation lineage, and 512 distinct temporal mapping candidates. The
temporal limit applies across the three indexed domains together. It does
not cap historical records. Decimal tokens are bounded before parsing and
the accepted identifier, component, exponent, and provenance limits apply.

## Replay and recovery

`submit` returns `EvidenceReceipt(observation_id, revision)` after the
transaction commits. There is one durable receipt per new observation, and
receipt revisions are contiguous. Immutable facts may be reused exactly.
Immutable versions and observation keys cannot be overwritten.

The engine rechecks context before looking up a receipt by current epoch
and operation ID. Exact canonical fingerprint v1 replay returns the original
receipt, even after the current revision advances. Different canonical
content under the same key conflicts. The expected revision is tested
only for a new operation. All facts, explicit membership, and the receipt
commit in the same transaction. The SHA-256 encoding contains the current
epoch, operation ID, expected revision, and complete canonical facts.
Physical and logical identity are checked separately.

After a lost acknowledgement, reopen the same managed image and call
`grant.lookup(original_context, original_operation_id_bytes)` or retry the
original serialized request. Lookup reads a stable snapshot, returns the
same receipt if present, and returns `None` if absent in the current
authorized context. Absence establishes only that there is no matching
receipt in that snapshot. Retain the original ID and context for unresolved
outcomes. Unexpected infrastructure failures propagate.

The grant serializes cooperating processes at maintenance ownership. Each
submit uses a bounded SQLite wait and `BEGIN IMMEDIATE`. Admission validates
the whole image once per ownership scope. Subsequent operations use the
validated nonoverlap and receipt invariants with indexed lookups and bounded
local checks. A changed image or lost ownership requires new validation.
UTF-8, UTF-16LE and UTF-16BE retain their database encodings. The inherited
UTF-16 financial receipt limitation remains.

The supported and independently accepted workflow is Windows local-first.
On Windows, when another caller publishes the ownership file first, the
losing caller validates that file and attempts normal bounded acquisition.
It acquires ownership if available within the timeout and receives `busy`
if ownership remains held. Invalid, missing, or replaced ownership files
and unrelated filesystem failures still fail closed.

POSIX first-use publication remains unqualified. Its hard-link path can
temporarily expose two links to the ownership file before the winning
provisioner removes its temporary name. The losing provisioner can then
receive `file_identity` before reaching bounded acquisition. Native POSIX
execution was not independently validated. This race must be corrected
before POSIX qualification.

| Error reason | Meaning |
|---|---|
| `stale_context` | Authority, image, schema, logical identity, or epoch is no longer eligible. |
| `busy` | SQLite or the cooperating ownership lock could not be acquired within its timeout. |
| `resource_limit` | A request, lineage, or candidate bound was exceeded. |
| `malformed_evidence` | Input, registry, lineage, or temporal constraints failed. |
| `operation_conflict` | Current operation key already has different canonical content. |
| `stale_revision` | A new operation's expected revision differs from the current revision. |
| `revision_exhausted` | A new operation would exceed the signed SQLite revision range. |
| `immutable_fact_conflict` | An existing immutable version has different facts. |
| `observation_key_conflict` | The mapping already has this observation key under another operation. |

Managed V5 stays offline. This Python interface is separate from HTTP,
ordinary application admission, provider ingestion, and reconciliation.
