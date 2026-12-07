from pathlib import Path


CATALOG_SCHEMA_VERSION = 3
PRIVATE_PROJECTION_SCHEMA_VERSION = 4
PRIVATE_EVIDENCE_SCHEMA_VERSION = 5


def _schema_files(*filenames: str) -> tuple[str, ...]:
    schema_dir = Path(__file__).parent
    return tuple((schema_dir / name).read_text(encoding="utf-8") for name in filenames)


def v2_schema_statements() -> tuple[str, ...]:
    """Single-statement additions suitable for an existing SQLite transaction."""
    return _schema_files("database_metadata.sql", "database_metadata_guard.sql", "operation_receipts.sql")


def v3_catalog_statements() -> tuple[str, ...]:
    """Reference catalog DDL, with the rebuilt parent first."""
    return _schema_files("instruments_v3.sql", "instrument_listings.sql",
                         "instrument_provider_mappings.sql", "instrument_catalog_receipts.sql")


def private_v4_projection_statements() -> tuple[str, ...]:
    """Single statements for the private image transaction."""
    return _schema_files(
        "corporate_action_projection_versions.sql",
        "corporate_action_legacy_projection_index.sql",
        "corporate_action_legacy_members.sql",
        "corporate_action_projection_heads.sql",
        "corporate_action_active_bindings.sql",
    )


def private_v4_schema_sql() -> str:
    """Reference DDL only. Public schema loading still excludes V4."""
    return "\n".join((schema_sql(CATALOG_SCHEMA_VERSION), *private_v4_projection_statements(),
                      f"PRAGMA user_version = {PRIVATE_PROJECTION_SCHEMA_VERSION};"))


def schema_sql(version: int = 0) -> str:
    if type(version) is not int or version not in (0, 1, 2, CATALOG_SCHEMA_VERSION):
        raise ValueError(f"Unsupported schema version {version}.")
    if version == CATALOG_SCHEMA_VERSION:
        parent, *catalog = v3_catalog_statements()
        return "\n".join((parent, *_schema_files("portfolios.sql", "prices.sql"),
                          *v2_schema_statements(), *catalog, f"PRAGMA user_version = {CATALOG_SCHEMA_VERSION};"))
    statements = _schema_files("instruments.sql", "portfolios.sql", "prices.sql")
    if version == 2:
        statements += v2_schema_statements()
    return "\n".join(statements)


def create_schema(db_path: str | Path) -> None:
    from riskengine.db.legacy_writes import legacy_write_connection

    with legacy_write_connection(db_path) as connection:
        connection.executescript("BEGIN;\n" + schema_sql())
