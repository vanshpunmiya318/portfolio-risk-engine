CREATE TABLE corporate_action_legacy_members (
    projection_id INTEGER NOT NULL REFERENCES corporate_action_projection_versions(projection_id) ON DELETE RESTRICT,
    ex_date TEXT NOT NULL CHECK (typeof(ex_date) = 'text' AND ex_date GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'),
    action_type TEXT NOT NULL CHECK (typeof(action_type) = 'text' AND action_type = 'SPLIT'),
    original_action_id INTEGER NOT NULL UNIQUE CHECK (typeof(original_action_id) = 'integer'),
    ratio_bits BLOB NOT NULL CHECK (typeof(ratio_bits) = 'blob' AND length(ratio_bits) = 8),
    source TEXT NOT NULL CHECK (typeof(source) = 'text'),
    fetched_at TEXT NOT NULL CHECK (typeof(fetched_at) = 'text'),
    CHECK (typeof(projection_id) = 'integer'),
    PRIMARY KEY (projection_id, ex_date, action_type)
);
