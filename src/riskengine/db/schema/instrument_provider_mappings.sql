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
