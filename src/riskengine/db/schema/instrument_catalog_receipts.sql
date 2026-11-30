CREATE TABLE instrument_catalog_receipts (
    write_epoch BLOB NOT NULL CHECK (typeof(write_epoch) = 'blob'
        AND length(write_epoch) = 16 AND write_epoch <> zeroblob(16)),
    operation_id BLOB NOT NULL CHECK (typeof(operation_id) = 'blob'
        AND length(operation_id) = 16 AND operation_id <> zeroblob(16)),
    fingerprint BLOB NOT NULL CHECK (typeof(fingerprint) = 'blob' AND length(fingerprint) = 32),
    fingerprint_version INTEGER NOT NULL CHECK (fingerprint_version = 1),
    operation_kind TEXT NOT NULL CHECK (operation_kind = 'instrument_create'),
    instrument_id INTEGER NOT NULL CHECK (typeof(instrument_id) = 'integer' AND instrument_id > 0)
        REFERENCES instruments(id) ON DELETE RESTRICT,
    PRIMARY KEY (write_epoch, operation_id)
) WITHOUT ROWID;
