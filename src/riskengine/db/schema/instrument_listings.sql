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
