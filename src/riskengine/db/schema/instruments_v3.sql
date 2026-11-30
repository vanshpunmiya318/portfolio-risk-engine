CREATE TABLE "instruments" (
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
