# Private V5 corporate-action evidence

D3B3A provides a disposable image builder and read-side validator for the
synthetic evidence format. Its entry points are `private_v5_image`,
`private_v5_schema_sql`, and `validate_private_v5_image` in
`riskengine.db.private_v5`. Managed lifecycle uses this foundation for
explicit offline V5 operations. The private constructor writes only to
its owned temporary image. Tests build populated evidence with their own
SQL. Ordinary application admission remains V0–V4. The
[offline synthetic intake](corporate-action-evidence-intake.md) stores
evidence assertions independently of provider access and activation.

## Image construction

An empty image has the exact V4 base schema and the seven strict evidence
tables below, fresh database metadata, and receipt revision zero. Copy an
existing V4 source only from a canonical, single-link standalone rollback
image without sidecars. Open a read-only snapshot, validate V4, and copy that
snapshot to the owned stage. On the stage, apply DDL, set the version, validate
V5, and compare the V4 rows before committing. The caller receives the path
after the staging connection closes. Any failure rolls back before cleanup.
The V4 source remains byte-identical in the absence of other writers. These
are private snapshot guarantees under a stable source path. They do not
claim protection against arbitrary concurrent filesystem replacement.

Validation takes a caller-held snapshot with `main` as the only attached
database. An initialized but empty TEMP schema is allowed. TEMP objects
and other attached databases are rejected before any image checks so
unqualified shared catalog and legacy queries cannot resolve to a
different image. Validation leaves caller-owned objects and attachments
in place.

## Evidence schema and immutable facts

`src/riskengine/db/schema/private_v5_evidence.sql` is the exact schema reference.

| Table | Durable facts |
|---|---|
| `evidence_contract_versions` | Recognized synthetic policy tuple, unique per provider, contract and version |
| `evidence_listing_versions` | Stable instrument, security and listing keys with explicit version, properties and valid dates |
| `evidence_mapping_versions` | One contract and one historical listing version, plus provider key, alias, version, validity and identity status |
| `evidence_event_versions` | Scoped immutable event/version, effective date, split components or unsupported/cancellation kind and optional predecessor |
| `evidence_observations` | Retrieval timestamp, covered interval, completeness, final cutoff, closure and assertion flags |
| `evidence_observation_events` | Explicit membership with both foreign keys tied to the same mapping |
| `evidence_intake_receipts` | Contiguous revision, historical write epoch, operation ID, fingerprint version, fingerprint and observation |

A historical mapping binds one immutable policy: `synthetic/d3b3-fixture/1`,
synthetic origin, `explicit_historical_listing_v1`, `split_before_trades`,
`fixture_marker_v1`, maximum age 604800 seconds. The only recognized non-null
closure reference is `fixture-closed-v1`. The tuple is compared to application
constants. The stored origin or closure does not authorize accounting use,
and validation never changes with the wall clock.

Identifiers are printable ASCII, case-sensitive, and bounded to 128 bytes
without leading or trailing space. Dates use ISO calendar form and retrieval
time is UTC with six fractional digits. The validator checks real calendar
values. SQL checks character counts and explicitly rejects NUL in evidence
text fields. For currency, MIC, dates, timestamps and split coefficients,
ASCII patterns constrain the complete NUL-free value. These checks work
with UTF-8, UTF-16LE and UTF-16BE SQLite images. Semantic validation still
checks the canonical UTF-8 lengths and full field representations.
Character limits in SQL do not measure the UTF-8 size of Unicode text.
For example, the closure reference has a SQL character limit, while the
semantic registry permits only its exact approved ASCII marker.
Coverage fits the historical
mapping, which fits the listing version. A stable listing key keeps the same
instrument, security and MIC.
Separate listing keys do not imply continuity. The catalog supplies the
referenced instrument ID, without establishing retroactive identity.

The temporal validator orders by key and inclusive start and rejects every
overlap, including identical starts and shared boundary days. Listing keys
are instrument and stable listing key. Mapping keys are provider/instrument,
provider/provider-listing and provider/MIC/uppercase-symbol. After an
accepted interval ends before the next begins, no earlier accepted interval
can hide an overlap. A long earlier interval containing a shorter interval
fails at the shorter interval, before any later interval is visited. This is
an indexed sweep of the full history. An immediate-predecessor query for a
new intake is valid only after establishing this invariant under exclusive
ownership.

Each observation must include the full explicit lineage of its attached
versions, including predecessors previously seen elsewhere. D3A detects
cycles and competing versions within the observation. Separate observations
can retain competing assertions. Partial, provisional, unsupported and
empty observations can be represented. Omission creates no tombstone.
Observed completeness and conflict flags remain assertions. D3A assessment
still determines whether an event set can support a decision.

## Canonical encoding version 1

Split components preserve independent positive Decimal values. Bound the
original decimal token to 192 characters and apply D3A's original precision,
exponent and representability restrictions. Remove insignificant trailing
coefficient zeros by increasing the exponent, with no Decimal context
operation. Stored tuples contain a canonical digit string and signed integer
exponent. Exact components stay separate even when quotients or binary64
multipliers match. V4 legacy binary64 bytes are carried unchanged.

Compact ASCII-escaped UTF-8 JSON contains the following fixed order:

```text
[domain, fingerprint_version, epoch_hex, operation_hex, expected_revision,
 contract, listing, mapping, observation, events]
```

The domain is `riskengine.evidence-intake` and the fingerprint version is the
JSON number 1. Integer values that encode identities, revisions, exponents
and the maximum age use decimal strings. Flags are JSON booleans and absent
fields are JSON null. Tuple order is as follows:

- Contract: provider, contract key, version, origin, identity rule,
  execution convention, closure rule, maximum age.
- Listing: instrument ID, security key, listing key, listing version, MIC,
  currency, asset type, valid from, valid through.
- Mapping: provider, mapping version, provider listing key, symbol, symbol
  key, valid from, valid through, identity state, listing-level flag.
- Observation: key, covered from, covered through, retrieved time,
  completeness, origin, final through, closure reference, conflict,
  superseded, reconciliation.
- Event: key, version, effective date, kind, predecessor version, before
  component pair, after component pair. Sort by binary key and version.

SHA-256 covers the canonical bytes. Expected revision is stored revision
minus one. The revision sequence starts at one and the empty state has zero.
There is one receipt per observation. No generated row ID, current logical
database ID, or physical-file identity enters the request hash. Reusing an
already stored immutable fact makes no difference to the canonical command.
A historical epoch can occupy one contiguous segment of receipts. If the
current active epoch appears, its segment is last. This reconstructs the
observable append-only order. It cannot reconstruct past authorization,
operator intent, or what another process knew at the time. A consistent
rewrite of facts and receipt hashes cannot be detected by these hashes alone.

## Validation cost and limits

V5 uses its own exact reference schema and the existing SQLite integrity,
foreign-key, V3 catalog and legacy projection invariants. Identity validation
sweeps constant-many key-ordered streams using the declared temporal indexes.
Anti-orphan queries compare sets with `EXCEPT`, so each participating source
is read once per relationship with a temporary set. Observation reconstruction
uses a primary-key lookup and an indexed membership range scan capped at 129
rows to detect overflow. Valid inputs have at most 128 events and 32 versions
per observation lineage, and canonical bytes cannot exceed 256 KiB.
Verification hashes each receipt once. Total work grows with the stored facts
and links, plus index lookups, set construction and SQLite integrity checks.
The intake's temporal collision lookups cap the distinct candidate set at
512, with a sentinel for overflow. Historical evidence can grow beyond
that per-request bound.

The evidence format does not grant provider rights, prove historical
authenticity, or authorize reconciliation, writes, or activation.

## Managed offline lifecycle

Run from the repository root in Windows CMD. Use dedicated data roots
outside the repository and stop the application before replacing an image.

```cmd
.venv\Scripts\python.exe -m riskengine.db.lifecycle create --schema-version 5 --data-root "D:\Sandbox\NewV5"
.venv\Scripts\python.exe -m riskengine.db.maintenance migrate --to-version 5 --confirm --data-root "D:\Sandbox\ExistingV4"
.venv\Scripts\python.exe -m riskengine.db.lifecycle inspect "D:\Sandbox\ExistingV4\portfolio.db"
.venv\Scripts\python.exe -m riskengine.db.maintenance backup --data-root "D:\Sandbox\ExistingV4"
.venv\Scripts\python.exe -m riskengine.db.maintenance verify "D:\Sandbox\ExistingV4\backups\BACKUP-NAME.riskbackup"
.venv\Scripts\python.exe -m riskengine.db.maintenance restore "D:\Sandbox\ExistingV4\backups\BACKUP-NAME.riskbackup" --confirm --data-root "D:\Sandbox\ExistingV4"
.venv\Scripts\python.exe -m riskengine.db.lifecycle adopt "D:\Sandbox\ExistingV4\portfolio.db" --schema-version 5 --data-root "D:\Sandbox\AdoptedV5"
```

| Operation | V5 compatibility |
|---|---|
| Create | Explicit schema 5, with empty evidence revision zero. Default is still V3. |
| Migrate | Explicit managed V4 to V5 only. Preserves logical ID, epoch, encoding, and all existing rows. |
| Backup and verify | Standalone managed V5, including populated evidence. Semantic checks run in addition to archive digest and SQLite checks. |
| Restore | A V5 archive requires a V5 target. The archive's logical identity, encoding, evidence revision and history are preserved, and the active epoch rotates. Older archives cannot restore directly into V5. |
| Adopt | A V5 source requires an explicit V5 destination. The new image keeps the source encoding, evidence revision and historical rows, with a new logical ID and epoch. Older sources cannot adopt directly into V5. Default adoption is still V2. |
| Application | V5 is offline only. Existing V4 read-only behavior is unchanged. |

Inspections and adoption read a stable source snapshot. Backup and archive
verification validate an owned standalone snapshot or extracted image.
Migration copies the verified safety image through the private V5
transformer. Restore rotates metadata in a transaction on its owned stage.
The new epoch excludes current and historical epochs in the archived and
displaced images, including all three receipt domains. Neither operation
rewrites historical receipts.

Replacement holds exclusive maintenance ownership and retains a verified
safety archive. After the last safety and source checks, the pending marker
records both accepted states. The shared replacement helper rechecks the
stage identity, sidecars and validated digest before renaming it. The
installed image is validated before clearing the marker. If interrupted,
retain the marker, backups and staging workspace, then run
`maintenance check-active --confirm --data-root "<managed root>"`.
Acknowledgement validates the appropriate image, verifies the retained
evidence, and refuses unknown or invalid states. V5 has no application
writer or supported hot-journal workflow. Preserve unexpected SQLite
sidecars for offline investigation.

UTF-8, UTF-16LE and UTF-16BE sources retain their encodings. The published
financial-receipt DDL prevents those receipts from being populated in an
otherwise valid UTF-16 source. UTF-16 can contain catalog and evidence
receipts, and UTF-8 can contain all three. Validation and replacement
apply to stable, cooperating-process snapshots and owned stages. They
provide no guarantee against arbitrary external mutation or power loss.
