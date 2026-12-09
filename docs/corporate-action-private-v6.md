# Private V6 schema foundation

Private V6 adds exactly the STRICT assessment, mapping link, and observation
link tables in the reference DDL. The assessment key is SHA-256 of canonical
input bytes. The common header binds the historical parent, instrument,
database identity, epoch, evidence revision, and exact input, candidate and
result BLOBs. One mapping row can serve reconciliation and assessment roles.
An observation requires both the reconciliation role and the V5
observation/mapping pair. Reference IDs are local joins. The payload names
stable semantic mapping and observation keys. Both representations must
agree.

## Entry points and isolation

The context manager private_v6_image creates a disposable empty image or
validates a standalone V5 source in a read snapshot and copies it to owned
temporary storage. Installing V6 DDL and verifying the target occur in a
transaction. The existing row comparison checks inherited metadata,
accounting, accepted projection state, evidence and receipts before commit.
The builder closes handles before yielding and cleans up on failure or
exit. It never alters the source. The image has empty assessment tables.

The default validate_private_v6_image uses a caller-owned transaction and
requires all assessment tables empty. The offline fixture adapter is
defined in tests and supplies a context bound to its dedicated connection,
transaction and lexical authorization scope. The adapter installs a SQLite
authorizer on that connection at creation and disables statement caching so
transaction starts are observed even when SQL text repeats. It does not
install or replace handlers on caller-supplied connections. Committing,
rolling back, closing the connection or leaving the scope revokes the
context. A later transaction on the same connection requires fresh
authorization. Callers retain control of transaction boundaries on the
adapter connection, including after refusal or exceptions. This mechanism
assumes the cooperating test adapter retains control of its authorizer.
No persisted flag or algorithm can select fixture admission. Whole-image fixture
validation has its own assurance result. Scoped fixture verification
checks one digest and certifies no sibling. Both run inherited structure,
integrity, FK and V5 checks on the same snapshot without taking transaction
ownership. Fixture verification grants no activation authority. Future
managed admission must reject fixture records.

The private byte inspector does an exact structural guard and returns the
three bounded BLOBs, computed hashes, hash comparisons and recognized header
markers. Its result is inspection_only. It does not call the evaluator or
verify lineage, references or semantics. Ordinary V6 application access,
managed lifecycle and writer admission remain outside this foundation.

## Registered tuple and exact verification

The fixture input is riskengine.v6.fixture-input v1. It declares the
d3b4a-244e6af6162824d777ca165e61dab0a232aa9937 reconciliation semantics,
published candidate format 1, storage-fixture-v1 algorithm,
storage-fixture-policy-v1 policy and result format 1. The result domain is
riskengine.v6.fixture-result v1. Its algorithm field mirrors the input
inside the result BLOB. Both final arrays are empty. All axes, including
declared result format, participate in input identity. The candidate uses
its original published bytes and digest. A version change requires an
explicit registration. If the pinned evaluator is missing, verification
refuses instead of calling a different current evaluator. No operational
input or result domain is registered.

The input stores capture identity and UTC clock, typed parent and
reconciliation requirements, frozen historical mappings and observations,
bridges, separate assessment mapping dependencies, fixture impact dates,
ledger rows, unit assertions and price inputs. The verifier compares
immutable V5 facts and receipt cutoffs, matches the V4 legacy parent and
bits, reconstructs the exact supplied typed reconciliation input and
checks replay against the entire persisted candidate BLOB. Digests do not
replace these checks. A sibling corruption test for scoped assurance keeps
global structure and foreign keys valid and changes only sibling semantics.

The fixed-position fixture envelopes and nested input arrays are:

```text
[inputDomain,1,replaySemantics,candidateFormat,algorithm,policy,resultFormat,candidateDigest,context,reconciliation,assessmentMappings,impactRequest,portfolios,prices]
context = [databaseId,writeEpoch,evidenceRevision,captureClock]
reconciliation = [parent,listing,contract,reconciliationPolicy,fixtureClock,requirements,acquisitionDays,parentMembers,mappings,observations,bridges]
observation = [mappingKey,observationKey,covered,observed,finalThrough,completeness,origin,closure,conflict,superseded,reconciliationFlag,events]
mappingKey = [provider,instrumentId,mappingVersion]
impactRequest = [cutoff,ledgerThrough,reportCutoffs,fractionalDeliverable]
portfolio = [portfolioId,currency,transactions,cashFlows,unitAssertions]
transaction = [transactionId,instrumentId,day,side,quantityBits,priceBits,currency,source]
cashFlow = [cashFlowId,day,kind,amountBits,currency,source]
unitAssertion = [transactionId,mappingKey,listingVersion,executionConvention]
price = [purpose,instrumentIdOrNull,baseCurrency,quoteCurrency,day,priceKind,rateBits,source,retrieved]
result = [resultDomain,1,inputDigest,replaySemantics,candidateFormat,algorithm,policy,"fixture_unassessed",[],[]]
```

The parent, listing, mapping, action, legacy member and bridge arrays use
published candidate-v1 positions. All payloads use compact ASCII JSON
with the published escaping convention. Version tokens at the start of an
envelope are JSON integers. Other integers are canonical decimal strings.
Context, digests and binary64 fields are lowercase hex strings. The
declared candidate and result format strings are both `"1"`.

## Bounds and guarantees

Raw candidate, input and result caps are 4, 16 and 16 MiB. Preflight checks
types, byte lengths and link counts before fetching the payload. The lexer
checks 24 array levels, 1,048,576 tokens and 32,768 decoded UTF-8 bytes per
string. Ordered arrays have independent shape, cardinality and duplicate
checks. The existing D3B4A bounds include 1,024 observations and 8,192
memberships. Each mapping role permits 128 dependencies and the physical
union permits 256. Shared links count in both role limits. Whole-image
verification traverses digests one aggregate at a time. Its optional
host budget counts visited aggregates, physical bytes and replay attempts.
Any exhausted component prevents complete success. The inherited V5 scan
is separate work. The design imposes no lifetime history cap.
The declared membership arrays and the durable memberships are bounded
independently. Before reconstructing any observation body, V6 counts
membership rows by linked observation ID in the same snapshot. Each indexed
count stops at the smaller of the remaining aggregate allowance and the
per-observation allowance, plus one overflow row. Repeated immutable event
facts count once per observation membership. A durable overflow returns
resource_limit before loading event bodies or replaying that aggregate.
In-budget disagreements still refuse during exact reference comparison.
Neither refusal yields partial semantic success.

The fixture limits also include 128 portfolios, 32,768 combined ledger
entries, 32,768 unit assertions, 8,192 price inputs and 1,024 report cutoffs.
Per-observation memberships are capped at 128. Requirements and
acquisition days are capped independently at 128 each. Accepted members
and bridges are capped independently at 2,048 each.

The omitted-observation fixture demonstrates the assurance boundary.
A complete supplied bundle that includes an out-of-window membership-only
unsupported action refuses. A subset that omits the same row from both
payload and links can replay. B1 verifies included historical facts and
replay. Trusted B2 capture must establish discovery completeness and
provenance. Current applicability, financial eligibility and activation
authority are separate later steps. Tests preserve accepted XLE accounting
at 5 pre-split shares, 10 post-split shares, basis 500 and average cost 50
while a proposed 3-for-1 candidate remains inert.

Windows local-first remains the supported scope. Native POSIX execution is
unqualified, including the inherited first-use ownership hard-link race.
V5 hot-journal recovery remains unsupported. The UTF-16 financial receipt
restriction, cooperating-process ownership assumptions and lack of general
hostile-process, tamper or power-loss guarantees still apply. Historical
authenticity and real provider qualification and rights remain unresolved.
Only the recognized synthetic evidence contract is used. Operational
assessment, activation, materialization, holds, managed V6 migration and
recovery remain deferred.
