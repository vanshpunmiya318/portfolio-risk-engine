CREATE TABLE evidence_contract_versions (
    contract_id INTEGER PRIMARY KEY CHECK (contract_id > 0),
    provider_key TEXT NOT NULL CHECK (instr(provider_key, char(0)) = 0 AND length(provider_key) BETWEEN 1 AND 128),
    contract_key TEXT NOT NULL CHECK (instr(contract_key, char(0)) = 0 AND length(contract_key) BETWEEN 1 AND 128),
    contract_version TEXT NOT NULL CHECK (instr(contract_version, char(0)) = 0 AND length(contract_version) BETWEEN 1 AND 128),
    origin TEXT NOT NULL CHECK (origin = 'synthetic') CHECK (instr(origin, char(0)) = 0 AND length(origin) BETWEEN 1 AND 128),
    identity_rule TEXT NOT NULL CHECK (instr(identity_rule, char(0)) = 0 AND length(identity_rule) BETWEEN 1 AND 128),
    execution_convention TEXT NOT NULL CHECK (instr(execution_convention, char(0)) = 0 AND length(execution_convention) BETWEEN 1 AND 128),
    closure_rule TEXT NOT NULL CHECK (instr(closure_rule, char(0)) = 0 AND length(closure_rule) BETWEEN 1 AND 128),
    maximum_age_seconds INTEGER NOT NULL CHECK (maximum_age_seconds > 0),
    UNIQUE (provider_key, contract_key, contract_version)
) STRICT;

CREATE TABLE evidence_listing_versions (
    listing_id INTEGER PRIMARY KEY CHECK (listing_id > 0),
    instrument_id INTEGER NOT NULL REFERENCES instruments(id) ON UPDATE RESTRICT ON DELETE RESTRICT CHECK (instrument_id > 0),
    security_key TEXT NOT NULL CHECK (instr(security_key, char(0)) = 0 AND length(security_key) BETWEEN 1 AND 128),
    listing_key TEXT NOT NULL CHECK (instr(listing_key, char(0)) = 0 AND length(listing_key) BETWEEN 1 AND 128),
    listing_version TEXT NOT NULL CHECK (instr(listing_version, char(0)) = 0 AND length(listing_version) BETWEEN 1 AND 128),
    mic TEXT NOT NULL CHECK (instr(mic, char(0)) = 0 AND length(mic) = 4 AND mic GLOB '[A-Z][A-Z][A-Z][A-Z]'),
    currency TEXT NOT NULL CHECK (instr(currency, char(0)) = 0 AND length(currency) = 3
        AND currency GLOB '[A-Z][A-Z][A-Z]'),
    asset_type TEXT NOT NULL CHECK (instr(asset_type, char(0)) = 0 AND length(asset_type) BETWEEN 1 AND 128),
    valid_from TEXT NOT NULL CHECK (instr(valid_from, char(0)) = 0 AND length(valid_from) = 10
        AND valid_from GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'),
    valid_through TEXT NOT NULL CHECK (valid_from <= valid_through) CHECK (instr(valid_through, char(0)) = 0 AND length(valid_through) = 10
        AND valid_through GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'),
    UNIQUE (instrument_id, listing_key, listing_version),
    UNIQUE (listing_id, instrument_id, mic)
) STRICT;
CREATE INDEX evidence_listing_instrument_start_idx ON evidence_listing_versions (instrument_id, valid_from);
CREATE INDEX evidence_listing_key_start_idx ON evidence_listing_versions (listing_key, valid_from);

CREATE TABLE evidence_mapping_versions (
    mapping_id INTEGER PRIMARY KEY CHECK (mapping_id > 0),
    listing_id INTEGER NOT NULL,
    instrument_id INTEGER NOT NULL,
    mic TEXT NOT NULL,
    contract_id INTEGER NOT NULL REFERENCES evidence_contract_versions(contract_id) ON UPDATE RESTRICT ON DELETE RESTRICT,
    provider_key TEXT NOT NULL CHECK (instr(provider_key, char(0)) = 0 AND length(provider_key) BETWEEN 1 AND 128),
    mapping_version TEXT NOT NULL CHECK (instr(mapping_version, char(0)) = 0 AND length(mapping_version) BETWEEN 1 AND 128),
    provider_listing_key TEXT NOT NULL CHECK (instr(provider_listing_key, char(0)) = 0 AND length(provider_listing_key) BETWEEN 1 AND 128),
    symbol TEXT NOT NULL CHECK (instr(symbol, char(0)) = 0 AND length(symbol) BETWEEN 1 AND 128),
    symbol_key TEXT NOT NULL CHECK (symbol_key = upper(symbol)) CHECK (instr(symbol_key, char(0)) = 0 AND length(symbol_key) BETWEEN 1 AND 128),
    valid_from TEXT NOT NULL CHECK (instr(valid_from, char(0)) = 0 AND length(valid_from) = 10
        AND valid_from GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'),
    valid_through TEXT NOT NULL CHECK (valid_from <= valid_through) CHECK (instr(valid_through, char(0)) = 0 AND length(valid_through) = 10
        AND valid_through GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'),
    identity_state TEXT NOT NULL CHECK (identity_state IN ('unverified', 'verified', 'disputed')) CHECK (instr(identity_state, char(0)) = 0 AND length(identity_state) BETWEEN 1 AND 128),
    listing_level INTEGER NOT NULL CHECK (listing_level IN (0, 1)),
    FOREIGN KEY (listing_id, instrument_id, mic) REFERENCES evidence_listing_versions(listing_id, instrument_id, mic)
        ON UPDATE RESTRICT ON DELETE RESTRICT,
    UNIQUE (provider_key, instrument_id, mapping_version)
) STRICT;
CREATE INDEX evidence_mapping_instrument_start_idx ON evidence_mapping_versions (provider_key, instrument_id, valid_from);
CREATE INDEX evidence_mapping_listing_start_idx ON evidence_mapping_versions (provider_key, provider_listing_key, valid_from);
CREATE INDEX evidence_mapping_alias_start_idx ON evidence_mapping_versions (provider_key, mic, symbol_key, valid_from);

CREATE TABLE evidence_event_versions (
    mapping_id INTEGER NOT NULL REFERENCES evidence_mapping_versions(mapping_id) ON UPDATE RESTRICT ON DELETE RESTRICT,
    event_key TEXT NOT NULL CHECK (instr(event_key, char(0)) = 0 AND length(event_key) BETWEEN 1 AND 128),
    event_version TEXT NOT NULL CHECK (instr(event_version, char(0)) = 0 AND length(event_version) BETWEEN 1 AND 128),
    effective_date TEXT NOT NULL CHECK (instr(effective_date, char(0)) = 0 AND length(effective_date) = 10
        AND effective_date GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'),
    kind TEXT NOT NULL CHECK (kind IN ('split', 'unsupported', 'cancellation')) CHECK (instr(kind, char(0)) = 0 AND length(kind) BETWEEN 1 AND 128),
    replaces_version TEXT CHECK (replaces_version <> event_version) CHECK (instr(replaces_version, char(0)) = 0 AND length(replaces_version) BETWEEN 1 AND 128),
    before_coefficient TEXT,
    before_exponent INTEGER,
    after_coefficient TEXT,
    after_exponent INTEGER,
    PRIMARY KEY (mapping_id, event_key, event_version),
    FOREIGN KEY (mapping_id, event_key, replaces_version) REFERENCES evidence_event_versions(mapping_id, event_key, event_version)
        ON UPDATE RESTRICT ON DELETE RESTRICT,
    CHECK (kind <> 'cancellation' OR replaces_version IS NOT NULL),
    CHECK (
        (kind = 'split' AND before_coefficient IS NOT NULL AND before_exponent IS NOT NULL
            AND after_coefficient IS NOT NULL AND after_exponent IS NOT NULL)
        OR (kind <> 'split' AND before_coefficient IS NULL AND before_exponent IS NULL
            AND after_coefficient IS NULL AND after_exponent IS NULL)
    ),
    CHECK (length(before_coefficient) BETWEEN 1 AND 128 AND instr(before_coefficient, char(0)) = 0 AND before_coefficient NOT GLOB '*[^0-9]*'
           AND substr(before_coefficient, 1, 1) <> '0' AND substr(before_coefficient, -1) <> '0'),
    CHECK (length(after_coefficient) BETWEEN 1 AND 128 AND instr(after_coefficient, char(0)) = 0 AND after_coefficient NOT GLOB '*[^0-9]*'
           AND substr(after_coefficient, 1, 1) <> '0' AND substr(after_coefficient, -1) <> '0'),
    CHECK (before_exponent BETWEEN -478 AND 478 AND after_exponent BETWEEN -478 AND 478)
) STRICT;
CREATE INDEX evidence_event_predecessor_idx ON evidence_event_versions (mapping_id, event_key, replaces_version);

CREATE TABLE evidence_observations (
    observation_id INTEGER PRIMARY KEY CHECK (observation_id > 0),
    mapping_id INTEGER NOT NULL REFERENCES evidence_mapping_versions(mapping_id) ON UPDATE RESTRICT ON DELETE RESTRICT,
    observation_key TEXT NOT NULL CHECK (instr(observation_key, char(0)) = 0 AND length(observation_key) BETWEEN 1 AND 128),
    covered_from TEXT NOT NULL CHECK (instr(covered_from, char(0)) = 0 AND length(covered_from) = 10
        AND covered_from GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'),
    covered_through TEXT NOT NULL CHECK (covered_from <= covered_through) CHECK (instr(covered_through, char(0)) = 0 AND length(covered_through) = 10
        AND covered_through GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'),
    retrieved_at_utc TEXT NOT NULL CHECK (instr(retrieved_at_utc, char(0)) = 0 AND length(retrieved_at_utc) = 27
        AND retrieved_at_utc GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]T[0-9][0-9]:[0-9][0-9]:[0-9][0-9].[0-9][0-9][0-9][0-9][0-9][0-9]Z'),
    completeness TEXT NOT NULL CHECK (completeness IN ('unknown', 'events_only', 'partial', 'complete_event_free', 'complete_with_events')) CHECK (instr(completeness, char(0)) = 0 AND length(completeness) BETWEEN 1 AND 128),
    origin TEXT NOT NULL CHECK (origin = 'synthetic') CHECK (instr(origin, char(0)) = 0 AND length(origin) BETWEEN 1 AND 128),
    final_through TEXT CHECK (instr(final_through, char(0)) = 0 AND length(final_through) = 10
        AND final_through GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'),
    closure_reference TEXT CHECK (length(closure_reference) BETWEEN 1 AND 1024 AND instr(closure_reference, char(0)) = 0),
    conflict INTEGER NOT NULL CHECK (conflict IN (0, 1)),
    superseded INTEGER NOT NULL CHECK (superseded IN (0, 1)),
    reconciliation INTEGER NOT NULL CHECK (reconciliation IN (0, 1)),
    UNIQUE (mapping_id, observation_key),
    UNIQUE (observation_id, mapping_id)
) STRICT;
CREATE INDEX evidence_observation_coverage_idx ON evidence_observations (mapping_id, covered_from, covered_through);

CREATE TABLE evidence_observation_events (
    observation_id INTEGER NOT NULL,
    mapping_id INTEGER NOT NULL,
    event_key TEXT NOT NULL CHECK (instr(event_key, char(0)) = 0 AND length(event_key) BETWEEN 1 AND 128),
    event_version TEXT NOT NULL CHECK (instr(event_version, char(0)) = 0 AND length(event_version) BETWEEN 1 AND 128),
    PRIMARY KEY (observation_id, event_key, event_version),
    FOREIGN KEY (observation_id, mapping_id) REFERENCES evidence_observations(observation_id, mapping_id)
        ON UPDATE RESTRICT ON DELETE RESTRICT,
    FOREIGN KEY (mapping_id, event_key, event_version) REFERENCES evidence_event_versions(mapping_id, event_key, event_version)
        ON UPDATE RESTRICT ON DELETE RESTRICT
) STRICT;
CREATE INDEX evidence_observation_event_reverse_idx ON evidence_observation_events (mapping_id, event_key, event_version, observation_id);

CREATE TABLE evidence_intake_receipts (
    revision INTEGER PRIMARY KEY CHECK (revision > 0),
    write_epoch BLOB NOT NULL CHECK (length(write_epoch) = 16 AND write_epoch <> zeroblob(16)),
    operation_id BLOB NOT NULL CHECK (length(operation_id) = 16 AND operation_id <> zeroblob(16)),
    fingerprint_version INTEGER NOT NULL CHECK (fingerprint_version > 0),
    fingerprint BLOB NOT NULL CHECK (length(fingerprint) = 32),
    observation_id INTEGER NOT NULL UNIQUE REFERENCES evidence_observations(observation_id) ON UPDATE RESTRICT ON DELETE RESTRICT,
    UNIQUE (write_epoch, operation_id)
) STRICT;
