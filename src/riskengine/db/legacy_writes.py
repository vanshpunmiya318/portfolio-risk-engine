"""Writer policy for supported tools outside the protected application executor."""

from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path
import sqlite3

from riskengine.db.connection import get_connection
from riskengine.db.application_writes import require_no_rollback_sidecar
from riskengine.db.lifecycle import DATABASE_NAME, SCHEMA_VERSION
from riskengine.db.maintenance_lock import application_database_ownership


def require_legacy_write(connection: sqlite3.Connection) -> None:
    version = connection.execute("PRAGMA main.user_version").fetchone()[0]
    if version not in (0, SCHEMA_VERSION):
        raise PermissionError("Legacy writers support schema 0 or 1 only. Managed v2 requires an approved writer.")


def check_legacy_target(path: str | Path) -> None:
    path = Path(path).expanduser()
    if path.exists():
        with closing(get_connection(path, read_only=True)) as connection:
            require_legacy_write(connection)


@contextmanager
def legacy_write_connection(path: str | Path) -> Iterator[sqlite3.Connection]:
    target = Path(path).expanduser().resolve()
    with application_database_ownership(target, writer=True):
        check_legacy_target(target)
        if target.name == DATABASE_NAME:
            require_no_rollback_sidecar(target)
        with closing(get_connection(target)) as connection, connection:
            require_legacy_write(connection)
            yield connection
