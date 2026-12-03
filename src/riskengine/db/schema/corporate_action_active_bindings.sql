CREATE TABLE corporate_action_active_bindings (
    action_id INTEGER PRIMARY KEY REFERENCES corporate_actions(id) ON DELETE RESTRICT,
    projection_id INTEGER NOT NULL REFERENCES corporate_action_projection_heads(projection_id) ON DELETE RESTRICT,
    ex_date TEXT NOT NULL CHECK (typeof(ex_date) = 'text' AND ex_date GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'),
    action_type TEXT NOT NULL CHECK (typeof(action_type) = 'text' AND action_type = 'SPLIT'),
    CHECK (typeof(projection_id) = 'integer'),
    UNIQUE (projection_id, ex_date, action_type)
);
