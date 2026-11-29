CREATE TABLE operation_receipts (
    write_epoch BLOB NOT NULL CHECK (typeof(write_epoch) = 'blob' AND length(write_epoch) = 16 AND write_epoch != zeroblob(16)),
    operation_id BLOB NOT NULL CHECK (typeof(operation_id) = 'blob' AND length(operation_id) = 16 AND operation_id != zeroblob(16)),
    fingerprint BLOB NOT NULL CHECK (typeof(fingerprint) = 'blob' AND length(fingerprint) = 32),
    fingerprint_version INTEGER NOT NULL CHECK (fingerprint_version = 1),
    operation_kind TEXT NOT NULL CHECK (
        typeof(operation_kind) = 'text'
        AND length(CAST(operation_kind AS BLOB)) = length(operation_kind)
        AND length(operation_kind) BETWEEN 1 AND 64
        AND substr(operation_kind, 1, 1) GLOB '[a-z]'
        AND operation_kind NOT GLOB '*[^a-z0-9_]*'
    ),
    portfolio_id INTEGER NOT NULL CHECK (typeof(portfolio_id) = 'integer' AND portfolio_id > 0),
    effect_id INTEGER NOT NULL CHECK (typeof(effect_id) = 'integer' AND effect_id > 0),
    PRIMARY KEY (write_epoch, operation_id),
    FOREIGN KEY (portfolio_id) REFERENCES portfolios(id) ON DELETE RESTRICT
) WITHOUT ROWID;
