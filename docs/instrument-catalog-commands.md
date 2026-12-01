# Internal V3 instrument creation command

C1 supplies the internal database command. The protected C2 HTTP surface is
documented in the [creation API](instrument-catalog-creation-api.md).
The [Instruments workspace](instrument-workspace.md) uses that HTTP contract.

## Reviewed fields

| Field | Accepted value |
| --- | --- |
| `venue_mic` | Exact `XNAS`, `XNYS` or `ARCX` |
| `display_symbol` | 1–32 ASCII characters, using letters, digits, period and hyphen. The first character must be a letter or digit. |
| `name` | Nonblank Unicode text, 1–256 code points |
| `asset_type` | Exact `common_stock` or `etf` |
| `currency` | Exact `USD` |
| `sector` | Omitted, null, or nonblank Unicode text of 1–128 code points |
| `listing_reference` | Required nonblank Unicode text of 1–2048 code points |

Text uses the V3 validator's Unicode rules. Unicode controls (category `Cc`,
including NUL) and surrogate code points (`Cs`) are rejected. Surrounding
whitespace is preserved in reviewed text and is considered only for the
nonblank check. No Unicode normalization is applied. Display symbol case is
retained and its ASCII uppercase form becomes the listing key. Missing sector
is encoded as JSON null. Unknown keys and other types are rejected. The command
sets manual origin, user-supplied identity and null provider and verification
reference. The listing reference is stored as supplied evidence. Creation does
not fetch it, verify a provider, or add market observations.

## Identity and conflicts

The structured uniqueness constraint is `(venue_mic, listing_symbol_key)`.
A symbol may occur on different approved venues. For a new operation, the same
structured key returns `already_exists_exact` only if display symbol, name,
asset type, currency, sector and listing reference exactly match, and the
instrument is manual and user-supplied with no verification or provider
assignment or mapping. This returns the existing ID without creating a receipt.
Otherwise the command reports `listing_conflict` without changing the records.

An inherited text ticker without a structured listing blocks creation if its
trimmed uppercase form matches the bare symbol. This can conservatively block
an unrelated listing on another venue. Inherited names, providers, prices and
corporate actions do not resolve that ambiguity. The command leaves inherited
rows and relationships intact. Existing structured listings use the structured
key. Non-text inherited tickers do not establish symbol matches.

Under the managed writer reservation and SQLite transaction, the next ID is
one greater than the largest positive stored ID, or 1 if there is none. The
application-safe ceiling is `9007199254740991`. Overflow fails without effects.
The internal ticker starts with `MIC:SYMBOL`. It falls back to
`MIC:SYMBOL:I<ID>` then `MIC:SYMBOL:I<ID>:N1`, `:N2`, and so on until free.
All existing text keys are checked using trimmed uppercase comparison. The
allocated ticker is a stable opaque key. Future HTTP boundaries must convey
exact instrument IDs as decimal strings and keep internal keys out of provider queries.

## Receipt and authorization

Fingerprint version 1 is SHA-256 over the compact, UTF-8 JSON array

```text
["riskengine.catalog",1,"instrument_create",venue_mic,display_symbol,listing_symbol_key,name,asset_type,currency,sector,listing_reference]
```

JSON uses compact separators and emits Unicode as UTF-8. No assigned IDs,
internal ticker, binding, transport context or provider state is included.
Binding independently carries a nonzero 16-byte operation ID, validated logical
database ID and active epoch, and the fixed catalog domain. Catalog and financial
receipt tables can store the same operation ID bytes independently.

The trusted executor requires an eligible managed path, current physical file
identity, exact validated V3 image, and a synchronous authorization callback
that returns true for the current approved context. It checks logical binding
inside the SQLite transaction after acquiring the cooperating writer reservation.
Maintenance markers and unsafe journals prevent access. The transaction
authorizer permits reads and three fixed insert statements on the main database.
It denies arbitrary writes, updates, deletions, schema changes and all other
mutation domains. Creation commits one instrument, its listing and its receipt
together under one effect ID.

Application startup establishes the location ownership file before dispatching
concurrent requests. Two cold internal invocations can race during first-time
ownership-file creation and one can fail before its transaction starts.

The receipt check runs before duplicate, ambiguity and allocation checks.
Matching replay returns the original ID even when the current listing metadata
has changed. A different fingerprint under the same operation ID conflicts.
The internal lookup reads only a receipt for the currently authorized history,
epoch and exact operation ID. An absent result describes that snapshot only,
and an exact existing listing does not prove commitment for a new operation ID.
Use explicit replay or lookup after uncertainty. The existing transaction
executor preserves attempt outcomes separately from receipt evidence.

V3 backup, restore and adoption retain historical receipts and effects. Restore
rotates the active epoch. Adoption also changes logical database identity.
Old bindings remain fenced. An explicit older-image upgrade and restore may
displace catalog data. The V3 safety backup preserves it with its receipts.
This protocol provides transactional atomicity under the existing SQLite and
cooperating-writer model. It makes no claim about physical power-loss recovery.
