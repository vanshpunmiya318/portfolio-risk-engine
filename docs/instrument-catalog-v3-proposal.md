# Proposed V3 catalog and corporate-action design

This is a design for separate review. Phase 2.8A ships only catalog reads.
V3, listing creation, receipt writes, evidence synchronization and trade entry
are proposed. Provider behavior described as required evidence is unverified.

## Identity and initial scope

Preserve `instruments.id`, all dependent rows, and the globally unique `ticker`
as an internal compatibility key. The new listing has its own display symbol
and structured venue. Provider lookup uses a provider-specific mapping. An
internal key remains stable even if a provider changes its lookup symbol.
Keep all old tickers verbatim. Allocate a new internal key under the writer
reservation, checking the existing namespace. If the display symbol is already
used, a deterministic internal key based on the newly reserved instrument ID
can be allocated after checking for collisions. Never send that internal key
to a provider or interpret it as a venue-qualified symbol.

Initial creation should cover USD common stocks (`common_stock`) and ETFs
(`etf`) with a primary listing at `XNAS` (Nasdaq), `XNYS` (NYSE), or `ARCX`
(NYSE Arca). These are proposed market identifier codes. Confirm the approved
venue and supported listing identifiers against authoritative sources before
launch. Require the user to supply a reference to a listing authority and
confirm the venue, display symbol, name, class and currency. Store that
reference with `user_supplied` status. The application does not fetch it during
creation. An independently verified result requires separate verifier evidence.
Keep existing free-form classifications, currencies and sectors. A cross-venue
display-symbol collision is legal. A second claim on the same normalized
venue/symbol is a controlled conflict unless the record is an exact match.
Symbol reuse over time, renames and security identity history need a separate
policy. Creation will not silently attach an old listing to a new security.

A dedicated listing table lets unknown inherited identity stay absent, and
places verified listing evidence and uniqueness away from the compatibility
key. Putting every field on `instruments` would require nullable compound
fields and would encourage existing consumers to conflate both kinds of ticker.
An instrument-table rebuild is still needed for explicit origin and unassigned
provider policy. This is a proposal for one current listing per instrument.

## Proposed DDL

The following is the entire proposed catalog change. Existing v2 ledger,
price, coverage, financial receipt and metadata DDL stay byte-equivalent in
the V3 schema reference. `instruments.currency` is also the listing currency
when a listing row exists. Phase 2.8C's trusted writer checks the initial USD
and class allowlist. Inherited rows can retain other values.

```sql
CREATE TABLE instruments (
    id INTEGER PRIMARY KEY,
    ticker TEXT NOT NULL UNIQUE,
    name TEXT NOT NULL,
    asset_type TEXT NOT NULL,
    currency TEXT NOT NULL,
    sector TEXT,
    primary_source TEXT CHECK (primary_source IN ('tiingo', 'yahoo_finance', 'test')),
    catalog_origin TEXT NOT NULL CHECK (catalog_origin IN ('inherited_unknown', 'manual')),
    CHECK (catalog_origin <> 'manual' OR primary_source IS NULL OR primary_source <> 'test')
);

CREATE TABLE instrument_listings (
    instrument_id INTEGER PRIMARY KEY REFERENCES instruments(id) ON DELETE RESTRICT,
    venue_mic TEXT NOT NULL CHECK (venue_mic IN ('XNAS', 'XNYS', 'ARCX')),
    display_symbol TEXT NOT NULL CHECK (
        length(display_symbol) BETWEEN 1 AND 32
        AND substr(display_symbol, 1, 1) GLOB '[A-Za-z0-9]'
        AND display_symbol NOT GLOB '*[^A-Za-z0-9.-]*'
    ),
    listing_symbol_key TEXT NOT NULL CHECK (listing_symbol_key = upper(display_symbol)),
    listing_reference TEXT NOT NULL CHECK (length(listing_reference) BETWEEN 1 AND 2048),
    identity_status TEXT NOT NULL CHECK (identity_status IN ('user_supplied', 'verified')),
    verification_reference TEXT CHECK (length(verification_reference) BETWEEN 1 AND 2048),
    CHECK ((identity_status = 'verified') = (verification_reference IS NOT NULL)),
    UNIQUE (venue_mic, listing_symbol_key)
);

CREATE TABLE instrument_provider_mappings (
    instrument_id INTEGER NOT NULL REFERENCES instrument_listings(instrument_id) ON DELETE RESTRICT,
    provider TEXT NOT NULL CHECK (provider IN ('tiingo', 'yahoo_finance')),
    provider_listing_key TEXT NOT NULL COLLATE BINARY
        CHECK (length(provider_listing_key) BETWEEN 1 AND 128),
    provider_symbol TEXT NOT NULL CHECK (length(provider_symbol) BETWEEN 1 AND 128),
    verification_reference TEXT NOT NULL CHECK (length(verification_reference) BETWEEN 1 AND 2048),
    PRIMARY KEY (instrument_id, provider),
    UNIQUE (provider, provider_listing_key)
) WITHOUT ROWID;

CREATE TABLE instrument_catalog_receipts (
    write_epoch BLOB NOT NULL CHECK (typeof(write_epoch) = 'blob'
        AND length(write_epoch) = 16 AND write_epoch <> zeroblob(16)),
    operation_id BLOB NOT NULL CHECK (typeof(operation_id) = 'blob'
        AND length(operation_id) = 16 AND operation_id <> zeroblob(16)),
    fingerprint BLOB NOT NULL CHECK (typeof(fingerprint) = 'blob' AND length(fingerprint) = 32),
    fingerprint_version INTEGER NOT NULL CHECK (fingerprint_version = 1),
    operation_kind TEXT NOT NULL CHECK (operation_kind = 'instrument_create'),
    instrument_id INTEGER NOT NULL CHECK (typeof(instrument_id) = 'integer' AND instrument_id > 0)
        REFERENCES instruments(id) ON DELETE RESTRICT,
    PRIMARY KEY (write_epoch, operation_id)
) WITHOUT ROWID;
```

The initial trusted create inserts the instrument, listing and receipt together
using fixed columns. It sets origin `manual`, identity `user_supplied` and
`primary_source = NULL`. The eventual provider-assignment grant must verify
listing identity and provider mapping and set the assignment in the same
transaction. The writer and managed V3 validator enforce the cross-table rule
that a newly assigned provider has a matching verified mapping. Inherited
provider assignments survive migration without synthetic mappings. A provider
whose dataset lacks an authoritative distinct listing key must stay unassigned
until a mapping policy is approved. Existing stored Tiingo, Yahoo, `yfinance`
and synthetic observations keep their original source labels. A NULL assignment
admits no price writes. Existing source-conflict checks remain required.

Create fingerprints encode the operation discriminator, canonical venue,
display/key pair, name, class, currency, optional sector and supplied reference
with explicit nulls and stable field order. The logical database is implicit in
the database containing the receipt and is checked with the epoch at lookup and
execution. Matching replay returns the original stable instrument ID without
re-evaluating mutable external evidence. Different input under the same operation
key conflicts. An independent exact-existing request can return the existing ID
without producing a create receipt. A same-key metadata disagreement reports
conflict. An absent receipt describes one snapshot. Keep uncertain evidence and
offer explicit exact replay only against its original database and epoch.

Catalog authorization is database-wide with no portfolio FK or portfolio ticket
dependency. Keep it separate from generic SQL and the existing financial grant.
Revalidate the session, database identity, epoch and scoped permission while
holding the managed writer reservation. Explicitly allow only instrument,
listing and receipt insertion. Provider assignment is a separate later grant.

## Migration, maintenance and consumer audit

Use an explicit offline v2-to-v3 operation, under exclusive managed ownership.
Verify and retain a backup before activation. Work on the existing staged
replacement mechanism, never on the live image. On the private stage, with
foreign-key enforcement disabled before beginning the rebuild transaction,
create a replacement `instruments` table, copy every ID and original field
with origin `inherited_unknown`, drop the old table, then rename the replacement
to `instruments`. Keep child DDL pointing at `instruments`. Do not rename the
old parent first because SQLite can then rewrite child references. Add the three
tables, update `user_version` at the end of the stage transaction, re-enable
foreign keys, and verify schema, integrity, FK references, all copied values,
ledger data and both metadata tokens before activation. Exercise rollback and
interruption around each stage, plus preservation of price and coverage rows.
Generate the V3 reference schema with the same final parent-table definition
as the staged rebuild. SQLite can quote a renamed table in `sqlite_schema`.
The current exact schema comparison must recognize the approved resulting DDL
without relaxing validation of other objects. Update version dispatch in the
schema loader, lifecycle, maintenance and managed write validators explicitly.

Preserve database ID and active epoch during a verified schema-only upgrade
of the same history, including all financial receipts and pending cash replay.
Use the existing transport generation change during restart. A supported restore
or history replacement rotates the active epoch and preserves historical receipt
rows in the restored image. Adoption into a new database issues a new logical
identity and epoch, retaining copied receipts as historic evidence. Continue
explicit adoption and reads for supported prior versions. Keep v3 backup verify
and restore schema-aware. Reject replacement of a v3 database with an older
schema unless a separately approved explicit upgrade-and-restore procedure
validates the staged image first. Preserve the existing maintenance marker,
verified backup and controlled recovery guarantees. No silent startup migration,
downgrade, legacy writer access to V3, or bundled-database rewrite.

Current consumers to cover in the compatibility review:

| Role | Consumers and required behavior |
| --- | --- |
| Ledger FK and identity | `db/instruments.py`, `db/transactions.py`, `risk/transaction_history.py`. Preserve IDs and the ticker key. Project display metadata separately. |
| Analytics and report keys | `db/prices.py`, `db/portfolios.py`, `db/cash_commands.py`, `risk/holdings.py`, `risk/holdings_service.py`, `risk/valuation_context.py`, `risk/analysis_service.py`, `risk/allocation_service.py`, `risk/attribution.py`, report and React consumers. Continue unique internal joins. A project-wide switch to numeric aggregation keys is optional later if existing parity is preserved. Never group two listings by display symbol alone. Benchmark selection must resolve one internal key. |
| Provider query | `ingestion/market_data.py`, `ingestion/tiingo_data.py`, `scripts/update_market_prices.py`, historical/demo builders. Keep legacy behavior on legacy targets. Managed synchronization requires a verified mapping and passes the provider's own lookup symbol rather than the internal key. |
| `primary_source` | `db/prices.py` single/batch update checks, `api/main.py` readiness projection and the demo builder. Preserve inherited labels and nullable-read compatibility. Analytics uses price-row source. Guard NULL and mismatched providers explicitly. |

See [schema validation and metadata](../src/riskengine/db/lifecycle.py),
[staged maintenance](../src/riskengine/db/maintenance.py),
[existing financial receipts](../src/riskengine/db/schema/operation_receipts.sql),
[price writers](../src/riskengine/db/prices.py),
[valuation context](../src/riskengine/risk/valuation_context.py).

## Action coverage and final-day policy

Use a verified venue and listing mapping. Interpret execution and ex-dates as
exchange-local calendar dates. Retain server UTC today as an outer anti-future
bound and also reject dates beyond the listing's local day. The initial US
scope uses `America/New_York`. Current schema stores date-only splits, which
apply before any trade on the ex-date. An announcement on an earlier date
does not alter current positions. A future announced split is not evidence
that coverage through that future session is final.

Let A be the earliest affected acquisition and H be the latest day whose
position the command relies on or must revalidate. H is at least the execution
day and extends through any later affected trade or split being revalidated.
Require proven action continuity on inclusive local dates `[A+1, H]`. Use the
same availability scope for displayed positions where their cutoff extends H.
A position opening and being disposed of on the same day can omit the prior
interval only when there is no older affected exposure and all account rules
pass in row-ID order. A current first buy in an empty history also has an empty
interval. For previously closed cycles, keep the earliest affected acquisition
until closure is independently reproducible from the trusted history. A trusted
flat boundary can restart the interval only after it has been proved and the
proposal does not affect an event at or before that boundary.

- **Finalized past days.** Certify an interval only if the verified listing's
  action feed explicitly supports complete interval results, with expected
  coverage boundaries and no unprocessed continuation or partial response.
  Admit a weekend or holiday only if the authoritative evidence covers it, or
  the validated venue calendar and feed contract jointly establish no effective
  action that day. The last observed price is independent of this boundary.
- **Unfinished current day.** Do not advance the finalized watermark on a
  nonempty response. Permit recording against a separate authoritative effective-
  day snapshot only if the feed explicitly certifies the complete effective
  action set for that listing and date at the decision time and has an approved
  correction/revocation policy. Expire or invalidate that evidence if superseded.
  Otherwise block split-dependent current-day entry and permit recording the
  actual historical execution date once that date has trustworthy finalized
  evidence. Never change the proposed execution date automatically.
- **Gaps and corrections.** Reject wrong listing, wrong provider assignment,
  unresolved partial responses, skipped pagination and stale/conflicting action
  evidence. Preserve existing inherited Tiingo coverage records, but treat them
  as legacy valuation inputs until audited for write eligibility. Corrections
  must invalidate dependent portfolio and report revisions and go through
  approved recovery and ledger revalidation before enabling further writes.

Today Tiingo ingestion checks a nonempty dataset and that observations fall
inside the requested dates, then records and merges requested intervals.
The existing coverage validator accepts inclusive, contiguous Tiingo intervals.
That code alone supplies no provider guarantee about complete interval results,
final days, reporting delays, corrections, partial history or listing identity.
The integration is a candidate adapter only after verifying those guarantees.
If they are unavailable, use a separate authoritative corporate-action evidence
path. No execution quote becomes a market observation or split evidence.

Questions for a later, approved review of official provider documentation:

1. Which stable listing identifiers and venue/currency metadata are authoritative,
   and how are symbol reuse, delisting, renames and multiple listings represented?
2. What calendar and time zone define request bounds and ex-dates? Are endpoints
   inclusive? Can an action take effect on a non-session date?
3. How does the feed certify complete results, including a complete empty set,
   paging, truncated history and data interruptions?
4. What are the reporting lag, finalized watermark and correction guarantees?
   Is a complete effective-day snapshot available before or during the session?
5. How are future announcements, cancelled events, reverse splits and corrected
   factors distinguished? Can the client detect revisions and invalidate evidence?
6. Which dates and listings are supported, and do access, usage or retention
   constraints permit storing and relying on the evidence?

See [Tiingo ingestion](../src/riskengine/ingestion/tiingo_data.py),
[coverage validation](../src/riskengine/db/corporate_actions.py),
[split and trade ordering](../src/riskengine/db/transactions.py).

## Delivery gates

Deliver 2.8A catalog reads now. Separate approval is needed for 2.8B V3 and its
offline migration, 2.8C protected manual onboarding and catalog receipts, and
2.8D managed action evidence. Develop 2.8E financial core against a frozen
eligibility contract and disposable fixtures, followed by 2.8F production
commands, 2.8G unified revisions and React entry, and 2.8H integrated validation
and publication. Prove an ordinary later sale from a freshly onboarded position
before publication. Full managed valuation-price synchronization and a separate
permanent launcher reliability checkpoint precede broker imports.

Retain typed quantity/price/product and precision guards. For sell-all, freeze
the exact server-derived quantity at review, bind it to the instrument, date and
position context, and revalidate inside the reserved write. A committed replay
returns its original receipt. Any approved quantity-floor or input-precision
exception remains subject to finite values, real cash/share/basis changes, the
trade-value and price guards, no substantive oversell and no disposal of
meaningful dust. Preserve one unresolved financial command per tab, including
existing cash evidence, and the snapshot-safe report protocol. Unused catalog
creation updates the catalog revision. Shared data changes need a separate
generation or dependency-aware invalidation for holdings and benchmarks.
