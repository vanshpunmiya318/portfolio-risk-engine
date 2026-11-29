"""Disposable v1 fixtures for testing compatibility after the v2 rollout."""

from contextlib import closing
from pathlib import Path

from riskengine.db import lifecycle
from riskengine.db.connection import get_connection
from riskengine.db.schema.loader import create_schema


def create_v1(data_root=None):
    destination = lifecycle.managed_database_path(data_root)
    with lifecycle._provisioning_file(destination) as staged:
        create_schema(staged)
        with closing(get_connection(staged)) as db:
            db.execute("PRAGMA user_version = 1")
    return destination


def adopt_v1(source, data_root):
    destination = lifecycle.managed_database_path(data_root)
    with lifecycle._read_snapshot(Path(source)) as original, lifecycle._provisioning_file(destination) as staged:
        with closing(get_connection(staged)) as copy:
            original.backup(copy)
            copy.execute("PRAGMA journal_mode = DELETE")
            copy.execute("PRAGMA user_version = 1")
    return destination
