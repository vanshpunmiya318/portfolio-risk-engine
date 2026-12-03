CREATE TABLE corporate_action_projection_heads (
    instrument_id INTEGER PRIMARY KEY,
    projection_id INTEGER NOT NULL UNIQUE CHECK (typeof(projection_id) = 'integer'),
    FOREIGN KEY (instrument_id, projection_id)
        REFERENCES corporate_action_projection_versions(instrument_id, projection_id) ON DELETE RESTRICT
);
