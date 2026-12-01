# Local instrument catalog API

The catalog searches the selected Portfolio Risk Engine database. Its results
describe stored records and do not establish trade eligibility or independently
verify a listing. Search is local only. The application exposes catalog reads
and protected manual registration on eligible managed V3 databases. Registration
does not create a holding or provide market data. See the
[creation and reconciliation API](instrument-catalog-creation-api.md) and
[internal command contract](instrument-catalog-commands.md).
The React [Instruments workspace](instrument-workspace.md) uses these routes.

## Requests and responses

| Request | Successful response |
| --- | --- |
| `GET /api/instruments?q=…&limit=…&cursor=…` | `{instruments, next_cursor, context}`. `instruments` is an array. An empty result has `instruments: []` and `next_cursor: null`. |
| `GET /api/instruments/{instrument_id}` | `{instrument, context}`. No query parameters. The ID is canonical positive decimal text through `9223372036854775807`. |

Each record contains `id`, `id_status`, `ticker`, `name`, `asset_type`,
`currency`, `sector`, `primary_source`, `catalog_origin`, `listing_identity`
and `metadata_status`. `sector` may be null. The stored text is returned
verbatim. `id` is a decimal string. Keep it as text in clients, including
values above `Number.MAX_SAFE_INTEGER`. Positive IDs in that range can be
inspected by exact string lookup. A future submission contract must explicitly
support them before allowing such selections. `id_status` is `safe_integer`,
`outside_js_safe_integer`, or `nonpositive`. Nonpositive inherited IDs are
visible in list results and invalid as detail inputs.

Ordinary inherited records use `inherited_unknown` and `unverified` for
catalog origin and listing identity. A record in the selected bundled demo
with `primary_source = test` and a stored `synthetic_demo` observation uses
`bundled_demo` and `simulated`. An imported or copied record with `test`
alone remains unverified. `primary_source` retains its stored value
(`tiingo`, `yahoo_finance`, or `test`) and represents the legacy price-writer
assignment. It establishes neither the catalog record's provenance nor a
verified venue or provider identity. No exchange or provider listing ID is
inferred. `metadata_status` is `as_recorded` or `unusual`. The latter flags
obvious blank/control fields, noncanonical ticker text or a noncanonical
currency code. Neither state certifies identity or trade eligibility.

Validated V3 responses add `display_symbol` and `venue_mic`, both null when
the record has no structured listing. `ticker` remains the stored internal key.
Manual rows use `catalog_origin: "manual"` and their listing identity is
`user_supplied` or `stored_verified`. The latter reports a claim stored in the
database. The application makes no independent verification. A null
`primary_source` is an unassigned provider. The API omits evidence text and
provider mapping identifiers. V0–V2 responses keep their existing fields and
values.

## Search, pagination and context

- `q` is optional, limited to 100 decoded Unicode code points before trimming.
  Outer Unicode whitespace is trimmed after C0 control characters are rejected.
  An omitted or blank query selects the whole catalog. Ticker and name use a
  literal substring match with SQLite's built-in ASCII case folding. V3 also
  searches the stored display symbol. Unicode
  text is accepted as UTF-8, with other characters compared exactly. There is
  no Unicode normalization, accent stripping, or non-ASCII case folding.
  Percent and underscore are literal when correctly URL-encoded. The full
  encoded query string is capped at 2,048 bytes. Duplicate and unknown query
  parameters and malformed UTF-8 are rejected.
- `limit` is canonical positive decimal text, defaults to 25 and is capped at
  100. Results use ascending signed SQLite `instruments.id` as the unique sort
  key. A single lookahead determines whether there is another page. There is
  no total-count query. A search may scan candidates within the ID range.
  Distinct inherited rows remain distinct even when their tickers look alike.
- `cursor` is omitted for the first page. Use the returned token verbatim with
  the same trimmed `q`. Its format is `v1.<context>.<last-id>.<HMAC>`, with a
  canonical signed SQLite decimal ID and two 64-character lowercase hex
  values. It is scoped to this database generation and validated before use.
  The page size may change between requests. Pages are separate read snapshots.
- Responses include a `context` field and `X-RiskEngine-Database-Context`.
  Pass that header for a detail lookup originating from a search result.
  The server rejects stale context, checks file identity during the read, and
  rechecks the response context before sending. After a generation or identity
  change, discard earlier selections and restart at the first page.

| Catalog error | Status and `reason` |
| --- | --- |
| Bad input | `422` with `invalid_query`, `invalid_limit`, `invalid_cursor`, `invalid_context`, or `invalid_instrument_id` |
| Positive ID absent | `404 instrument_not_found` |
| Database context changed | `409 stale_context`, with `X-RiskEngine-Context-Changed: 1` |
| Unavailable data | `503 catalog_unavailable`, `unsupported_database`, `database_busy_or_recovery_required`, or `invalid_catalog_metadata` |

Catalog errors have a `{"reason": "…"}` body. Existing local-session, host
and Origin failures retain the application access policy and response. Catalog
responses use `Cache-Control: no-store`. Malformed or excessive stored text
can make the affected result unavailable. Each returned metadata field is
limited to 4,096 UTF-8 bytes. The server rejects an oversized result instead
of truncating a stored value. Error bodies omit the raw input, stored data,
SQL details and database path.

## Database compatibility

Reads use the selected database, a read-only SQLite connection and the
existing schema validation. Managed V1/V2/V3, supported legacy/read-only,
adopted and bundled demo targets are supported under their current access
policies. WAL-format databases and targets with sidecars are conservatively
unavailable for this surface. This avoids creating WAL/SHM files or performing
recovery on a catalog read. Retry after an active writer finishes or use the
existing offline maintenance workflow for an unresolved database condition.
The endpoint makes no provider calls.

V3 list and detail responses also include `X-RiskEngine-Catalog-Revision`.
Compare it with the first page's revision and restart search if it changes.
Earlier schemas retain their existing response shape and headers. See the
[creation API refresh contract](instrument-catalog-creation-api.md#refresh-and-client-pending-evidence).
