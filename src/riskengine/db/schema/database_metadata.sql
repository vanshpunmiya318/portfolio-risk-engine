CREATE TABLE database_metadata (
    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
    database_id BLOB NOT NULL CHECK (typeof(database_id) = 'blob' AND length(database_id) = 16 AND database_id != zeroblob(16)),
    active_write_epoch BLOB NOT NULL CHECK (
        typeof(active_write_epoch) = 'blob' AND length(active_write_epoch) = 16
        AND active_write_epoch != zeroblob(16) AND active_write_epoch != database_id
    )
);
