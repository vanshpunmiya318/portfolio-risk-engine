CREATE TRIGGER preserve_database_metadata
BEFORE DELETE ON database_metadata
BEGIN
    SELECT RAISE(ABORT, 'Database metadata cannot be deleted');
END;
