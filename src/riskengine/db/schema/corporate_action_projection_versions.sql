CREATE TABLE corporate_action_projection_versions (
    projection_id INTEGER PRIMARY KEY,
    instrument_id INTEGER NOT NULL REFERENCES instruments(id) ON DELETE RESTRICT,
    origin TEXT NOT NULL CHECK (typeof(origin) = 'text' AND origin = 'legacy_baseline'),
    CHECK (typeof(instrument_id) = 'integer'),
    UNIQUE (instrument_id, projection_id)
);
