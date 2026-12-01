# Provider-independent corporate-action checks

`riskengine.db.action_evidence` and `riskengine.db.action_impact` are isolated domain
components. The application, HTTP API, database writers, and valuation paths
have no integration with them.

- An evidence object is a structurally valid candidate. Listing identity,
  completeness, finality, freshness, conflicts, reconciliation, and
  supersession are separate checks. The fixture contract supplies a clock,
  maximum age, execution convention, and synthetic closure assertion.
  `admit_fixture` accepts synthetic inputs only. The production entry point
  always refuses admission. Legacy rows never grant coverage. These are
  application boundaries. Python objects are not a security boundary against
  arbitrary in-process code.
- Observations retain interval, mapping version, retrieval time, and final
  cutoff. A union is computed at evaluation time without refreshing any
  contributor's dates or age. Adjacent dates count only under a compatible
  verified listing, stable provider listing key, and fixture contract.
  Reused symbols across disjoint dates can be represented. A changed provider
  listing key or MIC still requires continuity evidence outside this phase.
  Validate each episode's acquisition mapping and known boundary blockers,
  including unsupported actions and reconciliation. The ordinary split range
  still starts the day after acquisition. A continuously held position needs
  the same verified listing key across that boundary and later contributors.
  Separate episodes may use different keys when an admissible history proves
  a flat interval between them.
- Split evidence retains Decimal components and uses a rational quotient
  before conversion to the engine's float multiplier. The fixture domain
  rejects subnormal and overflowed results, and ratios other than exactly one
  that round to one. Component coefficients are limited to 128 digits,
  adjusted exponents to ±350, and stored exponents to ±478. Same-day
  multiplicity remains ambiguous. An event namespace includes the instrument,
  security and listing, provider and contract, provider listing key, and
  mapping version. An observation binds its bare events to the observation
  namespace. A conflicting explicit namespace or a lineage link without its
  predecessor in the batch is invalid. Cross-namespace revisions need a
  future approved identity rule. Closure and active accounting events are
  distinct from the assertion set. Applicable incomplete or provisional
  observations can block dependent decisions with an explicit conflicting
  cancellation or revision. Omission asserts nothing. Trade eligibility
  matches the scoped event versions, exact ratio components and lineage in
  admitted evidence. Matching date and binary64 multiplier is financial
  equivalence for impact comparison.
- Trade assessment accepts a complete synthetic ledger from origin, with
  explicit execution units and an asserted accepted projection. It sweeps
  split, trade, and cutoff boundaries in date and ID order. The union of
  original and proposed exposure protects backdated changes. Completed prior
  episodes still require coverage to prove the flat anchor. A flat gap adds
  no split requirement. Proof accumulates exact rationals from the stored
  binary64 interpretations of execution quantities and exact split ratio
  components. It stops with `share_proof_indeterminate` if the reduced
  numerator or denominator exceeds 4,096 bits. Financial accounting keeps
  the existing float fold. An anchor requires both exact zero and zero in
  the reported quantity and basis. Early convergence after the requested
  cutoff requires both branches to be proven flat. The full portfolio cash
  ledger is checked separately using the existing date-netted cash fold.
  No price is required for this share and cash assessment.
- Impact assessment is per instrument over supplied portfolios and cutoffs.
  It exposes quantity and basis timelines, released basis, realized gains,
  and candidate history failures. Market prices and market valuations remain
  the caller's separate inputs. Financial equivalence compares normalized
  dates and binary64 multipliers. Impact also records which supplied
  portfolios have changes to exact flatness or exposure requirements.
  Either kind of change requires review, including historical exposure
  changes with identical terminal shares and basis.
  Reads continue to refer to last-accepted accounting with
  a warning while a dependent decision is blocked. Only supplied histories
  are assessed, and completeness is always unknown. Valid supplied histories
  and an empty inventory grant no activation authority.
- Scope comparison fences database, epoch, physical target, mapping,
  evidence, projection, ledger, and candidate versions. Revision candidates
  use canonical JSON and SHA-256. Observation and ledger tokens must come
  from the caller's deterministic snapshots. Evidence-only changes are
  observable separately from changes to the normalized accounting projection.
  The provisional impact fingerprint binds the exact candidate, accepted
  input, history inventory, cutoffs, and fixture options. The scope check
  also compares captured context tokens for database replacement, restore,
  adoption and other context changes. Neither check attests to the source
  of the caller-supplied tokens or discovers affected portfolios.

Boundary sorting takes O(n log n) for n supplied events, trades, and cutoffs.
Replay uses linear working space and performs bounded rational arithmetic
per split or execution. Rational operations have their own integer arithmetic
cost, capped by the proof limit and the existing ratio and binary64 operand
bounds. Convergence adds at most one replay per branch. Admission repeats
for distinct episodes. In each call, mapping conflict and evidence overlap
checks can be quadratic in the number of applicable records, with extra work
for comparing event sets. Revision calculation sorts supplied inventories
and event fingerprints and serializes the input for hashing, using space
proportional to that data. There is no calendar-day expansion. Bound
portfolio histories, observation and mapping batches, lineage lengths, and
identifier sizes before accepting provider-controlled inputs.

Durability will need effective-dated identity, observations with closure and
freshness, event versions, an accepted projection, and decisions bound to a
specific impact snapshot. Observations can own their closure records and
reconciliation cases can own their impacts. Intake and activation require
distinct atomic transitions. Cross-row temporal coverage, supersession
lineage, and exact impact revalidation need checks beyond ordinary SQL
uniqueness. Provider contracts and licensing still govern what can be
retained, including hashes and backups.
