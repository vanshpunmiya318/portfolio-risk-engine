from pathlib import Path


def _schema_files(*filenames: str) -> tuple[str, ...]:
    schema_dir = Path(__file__).parent
    return tuple((schema_dir / name).read_text(encoding="utf-8") for name in filenames)


def v2_schema_statements() -> tuple[str, ...]:
    """Single-statement additions suitable for an existing SQLite transaction."""
    return _schema_files("database_metadata.sql", "database_metadata_guard.sql", "operation_receipts.sql")


def schema_sql(version: int = 0) -> str:
    if type(version) is not int or version not in (0, 1, 2):
        raise ValueError(f"Unsupported schema version {version}.")
    statements = _schema_files("instruments.sql", "portfolios.sql", "prices.sql")
    if version == 2:
        statements += v2_schema_statements()
    return "\n".join(statements)


def create_schema(db_path: str | Path) -> None:
    from riskengine.db.legacy_writes import legacy_write_connection

    with legacy_write_connection(db_path) as connection:
        connection.executescript("BEGIN;\n" + schema_sql())
