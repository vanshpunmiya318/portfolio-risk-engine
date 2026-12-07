import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from io import BytesIO, TextIOWrapper
from pathlib import Path
import os
import shutil
import sqlite3
import subprocess
import sys
from threading import Barrier
from types import SimpleNamespace

import pytest

from riskengine.api import main
from riskengine.db import lifecycle
from riskengine.db.connection import get_connection
from riskengine.db.schema.loader import create_schema
from test_api_database import get


ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("selection", [[], ["--schema-version", "3"]], ids=["default", "explicit"])
def test_v3_creation_cli(tmp_path, monkeypatch, capsys, selection):
    root = tmp_path / "v3"
    monkeypatch.setattr(sys, "argv", ["lifecycle", "create", *selection, "--data-root", str(root)])
    candidates = iter([bytes(16), b"d" * 16, b"d" * 16, bytes(16), b"e" * 16])
    with monkeypatch.context() as patch:
        patch.setattr(lifecycle, "uuid4", lambda: SimpleNamespace(bytes=next(candidates)))
        assert lifecycle.main() == 0
    assert next(candidates, None) is None
    assert "Set RISKENGINE_DB to this path" in capsys.readouterr().out
    path = root / "portfolio.db"
    assert lifecycle.inspect_database(path) == 3
    with closing(get_connection(path, read_only=True)) as db:
        metadata = lifecycle.read_database_metadata(db)
        assert metadata == lifecycle.DatabaseMetadata(b"d" * 16, b"e" * 16)
        for table in ("portfolios", "transactions", "cash_flows", "instruments", "instrument_listings",
                      "instrument_provider_mappings", "operation_receipts", "instrument_catalog_receipts"):
            assert db.execute(f"SELECT COUNT(*) FROM {table}").fetchone() == (0,)
    another = lifecycle.create_database(tmp_path / "default")
    assert lifecycle.inspect_database(another) == 3
    with closing(get_connection(another, read_only=True)) as db:
        fresh = lifecycle.read_database_metadata(db)
        assert fresh.database_id != metadata.database_id
        assert fresh.active_write_epoch not in (fresh.database_id, metadata.active_write_epoch)
    for unsupported in (1, 6, True, 3.0):
        with pytest.raises(lifecycle.DatabaseLifecycleError, match="version 2 or 3"):
            lifecycle.create_database(tmp_path / "invalid", schema=unsupported)
    assert not (tmp_path / "invalid").exists()
    with pytest.raises(lifecycle.DatabaseLifecycleError, match="already exists"):
        lifecycle.create_database(root, schema=3)


def test_explicit_v2_creation_cli(tmp_path, monkeypatch, capsys):
    root = tmp_path / "v2"
    monkeypatch.setattr(sys, "argv", ["lifecycle", "create", "--schema-version", "2", "--data-root", str(root)])
    assert lifecycle.main() == 0
    assert "schema version 2" in capsys.readouterr().out
    assert lifecycle.inspect_database(root / "portfolio.db") == 2


@pytest.mark.parametrize("version", [0, 1, 2, 3])
def test_explicit_v3_adoption_preserves_history(tmp_path, version, monkeypatch):
    origin = tmp_path / "origin"
    origin.mkdir()
    if version in (0, 1):
        source = origin / "legacy.db"
        create_schema(source)
    else:
        source = lifecycle.create_database(origin, schema=version)
    with closing(get_connection(source)) as db, db:
        if version in (0, 1):
            db.execute(f"PRAGMA user_version={version}")
        db.execute("INSERT INTO portfolios VALUES (11,'Existing EUR','EUR')")
        db.execute("INSERT INTO cash_flows VALUES (21,11,'2026-01-01','DEPOSIT',1.25,'EUR','test')")
        if version == 3:
            db.execute("INSERT INTO instruments VALUES (91,'XNAS:ABC','Name','etf','USD',NULL,NULL,'manual')")
            db.execute("INSERT INTO instrument_listings VALUES (91,'XNAS','ABC','ABC','Supplied','user_supplied',NULL)")
            db.execute("INSERT INTO instrument_catalog_receipts VALUES (?, ?, ?, 1,'instrument_create',91)",
                       (b"c" * 16, b"o" * 16, b"f" * 32))
        if version in (2, 3):
            prior = lifecycle.read_database_metadata(db)
            db.execute("INSERT INTO operation_receipts VALUES (?, ?, ?,1,'cash_deposit',11,21)",
                       (b"h" * 16, b"o" * 16, b"f" * 32))
    original_bytes = source.read_bytes()
    destination = tmp_path / "adopted"
    if version == 3:
        with pytest.raises(lifecycle.DatabaseLifecycleError, match="explicit schema version 3"):
            lifecycle.adopt_database(source, destination)
        assert not destination.exists()
        candidates = iter([prior.database_id, b"n" * 16, bytes(16), b"n" * 16, prior.active_write_epoch,
                           b"h" * 16, b"c" * 16, b"e" * 16])
        monkeypatch.setattr(lifecycle, "uuid4", lambda: SimpleNamespace(bytes=next(candidates)))
    target = lifecycle.adopt_database(source, destination, schema=3)
    assert source.read_bytes() == original_bytes and lifecycle.inspect_database(target) == 3
    with closing(get_connection(source, read_only=True)) as before, closing(get_connection(target, read_only=True)) as after:
        lifecycle._verify_offline_rows(before, after, version, metadata_changed=True)
        metadata = lifecycle.read_database_metadata(after)
        if version in (2, 3):
            assert metadata.database_id != prior.database_id and metadata.active_write_epoch != prior.active_write_epoch
        if version == 3:
            assert metadata == lifecycle.DatabaseMetadata(b"n" * 16, b"e" * 16)
            assert next(candidates, None) is None
        else:
            assert after.execute("SELECT COUNT(*) FROM instrument_listings").fetchone() == (0,)


def test_v3_wal_adoption_copies_latest_committed_rows(tmp_path):
    source = lifecycle.create_database(tmp_path / "wal", schema=3)
    with closing(get_connection(source)) as writer:
        assert writer.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
        writer.execute("PRAGMA wal_autocheckpoint=0")
        with writer:
            writer.execute("INSERT INTO portfolios VALUES (3,'Only in WAL','USD')")
        source_bytes = source.read_bytes()
        wal = source.with_name(source.name + "-wal")
        wal_bytes = wal.read_bytes()
        target = lifecycle.adopt_database(source, tmp_path / "adopted", schema=3)
        assert source.read_bytes() == source_bytes and wal.read_bytes() == wal_bytes
    with closing(get_connection(target, read_only=True)) as db:
        assert db.execute("SELECT name FROM portfolios WHERE id=3").fetchone() == ("Only in WAL",)
        assert db.execute("PRAGMA journal_mode").fetchone() == ("delete",)


@pytest.fixture
def source(tmp_path):
    path = tmp_path / "v1.db"
    create_schema(path)
    return path


def assert_no_artifacts(directory):
    assert not list(directory.glob(".portfolio-setup-*"))


def test_default_path_is_lazy(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    path = lifecycle.managed_database_path()
    assert path == tmp_path / "Portfolio Risk Engine" / "portfolio.db"
    assert not path.parent.exists()
    monkeypatch.delenv("LOCALAPPDATA")
    with pytest.raises(lifecycle.DatabaseLifecycleError, match="LOCALAPPDATA"):
        lifecycle.managed_database_path()


def test_create_empty_and_refuse_overwrite(tmp_path):
    root = tmp_path / "Portfolio café 資料"
    path = lifecycle.create_database(root)
    assert lifecycle.inspect_database(path) == 3
    with closing(get_connection(path)) as connection:
        for table in ("portfolios", "instruments", "transactions", "cash_flows", "prices",
                      "corporate_actions", "corporate_action_coverage"):
            assert connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone() == (0,)
        with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
            connection.execute("INSERT INTO cash_flows VALUES (1, 1, '2024-01-02', 'DEPOSIT', 1, 'USD', 'test')")
    before = path.read_bytes()
    with pytest.raises(lifecycle.DatabaseLifecycleError, match="already exists"):
        lifecycle.create_database(root)
    assert path.read_bytes() == before
    assert_no_artifacts(root)


def test_concurrent_publish_never_clobbers(tmp_path, monkeypatch):
    original = lifecycle._publish
    barrier = Barrier(2, timeout=10)

    def publish(temporary, destination):
        barrier.wait()
        original(temporary, destination)

    monkeypatch.setattr(lifecycle, "_publish", publish)
    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [executor.submit(lifecycle.create_database, tmp_path) for _ in range(2)]
        outcomes = []
        for future in futures:
            try:
                outcomes.append(future.result(timeout=15))
            except lifecycle.DatabaseLifecycleError as error:
                assert "Another operation" in str(error)
    assert outcomes == [tmp_path / "portfolio.db"]
    assert lifecycle.inspect_database(outcomes[0]) == 3
    assert_no_artifacts(tmp_path)


@pytest.mark.parametrize(("schema", "step"), [(2, "create_schema"), (2, "_finalize_database"), (3, "_publish")])
def test_create_failure_cleanup_and_retry(tmp_path, monkeypatch, schema, step):
    def fail(path, *args):
        assert path.is_file()
        raise PermissionError("injected failure")

    with monkeypatch.context() as patch:
        patch.setattr(lifecycle, step, fail)
        with pytest.raises(PermissionError, match="injected failure"):
            lifecycle.create_database(tmp_path, schema=schema)
    assert list(tmp_path.iterdir()) == []
    assert lifecycle.inspect_database(lifecycle.create_database(tmp_path, schema=schema)) == schema


def test_schema_loader_rolls_back_incomplete_ddl(tmp_path, monkeypatch):
    from riskengine.db.schema import loader

    path = tmp_path / "partial.db"
    monkeypatch.setattr(loader, "schema_sql", lambda: "CREATE TABLE test(id); invalid SQL;")
    with pytest.raises(sqlite3.OperationalError):
        loader.create_schema(path)
    with closing(get_connection(path, read_only=True)) as connection:
        assert connection.execute("SELECT name FROM sqlite_schema").fetchall() == []


def test_adopt_includes_committed_wal_and_excludes_uncommitted_rows(source, tmp_path):
    with closing(get_connection(source)) as writer:
        assert writer.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute("INSERT INTO portfolios VALUES (77, 'User account', 'EUR')")
        writer.execute("INSERT INTO cash_flows VALUES (31, 77, '2024-01-02', 'DEPOSIT', 4321.25, 'EUR', 'manual')")
        writer.commit()
        writer.execute("INSERT INTO portfolios VALUES (99, 'Uncommitted', 'EUR')")
        wal = source.with_name(source.name + "-wal")
        assert wal.stat().st_size > 0
        source_before = source.read_bytes(), wal.read_bytes()
        destination = lifecycle.adopt_database(source, tmp_path / "managed")
        assert (source.read_bytes(), wal.read_bytes()) == source_before
        assert lifecycle.inspect_database(source) == 0
        assert lifecycle.inspect_database(destination) == 2
        with closing(get_connection(destination, read_only=True)) as copy:
            assert copy.execute("PRAGMA journal_mode").fetchone() == ("delete",)
            assert copy.execute("SELECT * FROM portfolios").fetchall() == [(77, "User account", "EUR")]
            assert copy.execute("SELECT * FROM cash_flows").fetchall() == [
                (31, 77, "2024-01-02", "DEPOSIT", 4321.25, "EUR", "manual"),
            ]
        assert list(destination.parent.iterdir()) == [destination]


def test_reject_both_names_of_hard_linked_active_wal_source(source, tmp_path):
    alias = tmp_path / "alias.db"
    os.link(source, alias)
    assert source.samefile(alias) and source.stat().st_nlink == 2
    with closing(get_connection(source)) as writer:
        assert writer.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute("INSERT INTO portfolios VALUES (77, 'Committed in WAL', 'USD')")
        writer.commit()
        wal = source.with_name(source.name + "-wal")
        assert wal.stat().st_size > 0
        source_before = source.read_bytes(), wal.read_bytes()
        for name in (source, alias):
            root = tmp_path / (name.stem + "-managed")
            with pytest.raises(lifecycle.DatabaseLifecycleError, match="multiple hard links.*SQLite backup"):
                lifecycle.adopt_database(name, root)
            with pytest.raises(lifecycle.DatabaseLifecycleError, match="multiple hard links"):
                lifecycle.inspect_database(name)
            assert not root.exists()
        assert not list(tmp_path.glob("alias.db-*"))
        assert (source.read_bytes(), wal.read_bytes()) == source_before
        assert writer.execute("SELECT id FROM portfolios").fetchall() == [(77,)]
        assert writer.execute("PRAGMA user_version").fetchone() == (0,)


@pytest.mark.parametrize("failure", ["permission", "unknown_count", "unknown_identity", "changed_identity"])
def test_source_identity_fails_closed(source, tmp_path, monkeypatch, failure):
    original_stat = Path.stat
    initial = source.stat()
    canonical = source.resolve()
    opened = False

    def read_stat(path, *args, **kwargs):
        if path != canonical or (failure == "changed_identity" and not opened):
            return original_stat(path, *args, **kwargs)
        if failure == "permission":
            raise PermissionError("metadata access denied")
        return SimpleNamespace(
            st_mode=initial.st_mode,
            st_dev=initial.st_dev,
            st_ino={"unknown_identity": 0, "changed_identity": initial.st_ino + 1}.get(failure, initial.st_ino),
            st_nlink=0 if failure == "unknown_count" else initial.st_nlink,
        )

    def open_connection(path, *, read_only):
        nonlocal opened
        assert failure == "changed_identity" and read_only
        connection = get_connection(path, read_only=read_only)
        opened = True
        return connection

    # Match only the explicit identity probes. Path.resolve may also inspect
    # the file on some platforms.
    def source_identity(path):
        with monkeypatch.context() as inner:
            inner.setattr(Path, "stat", read_stat)
            return verify_identity(path)

    verify_identity = lifecycle._source_identity
    monkeypatch.setattr(lifecycle, "_source_identity", source_identity)
    monkeypatch.setattr(lifecycle, "get_connection", open_connection)
    root = tmp_path / "managed"
    with pytest.raises(lifecycle.DatabaseLifecycleError, match="verify source|changed while opening"):
        lifecycle.adopt_database(source, root)
    assert not root.exists()


@pytest.mark.parametrize("encoding", ["cp1252", "utf-8"])
def test_unicode_cli_with_redirected_output(source, tmp_path, encoding):
    source = source.rename(tmp_path / "Source \u8cc7.db")
    env = {**os.environ, "PYTHONUTF8": "0", "PYTHONIOENCODING": encoding}

    def cli(*args, expected=0):
        result = subprocess.run([sys.executable, "-B", "-X", "utf8=0", "-m",
                                 "riskengine.db.lifecycle", *map(str, args)],
                                capture_output=True, env=env, timeout=20)
        output = result.stdout.decode(encoding), result.stderr.decode(encoding)
        assert result.returncode == expected, output
        return output

    display = "\\u8cc7" if encoding == "cp1252" else "\u8cc7"
    for command, inputs, version in (("create", (), 3), ("adopt", (source,), 2)):
        root = tmp_path / f"{command} \u8cc7"
        stdout, stderr = cli(command, *inputs, "--data-root", root)
        assert display in stdout and not stderr
        published = root / "portfolio.db"
        assert lifecycle.inspect_database(published) == version
        assert f"schema version {version}" in cli("inspect", published)[0]
        _, stderr = cli(command, *inputs, "--data-root", root, expected=1)
        assert display in stderr and "already exists" in stderr
    _, stderr = cli("inspect", tmp_path / "Missing \u8cc7.db", expected=1)
    assert display in stderr and "not found" in stderr


def test_publication_and_cleanup_failures_preserve_both_causes(tmp_path, monkeypatch):
    root = tmp_path / "Managed \u8cc7"
    publish_failure = PermissionError("publication denied")
    cleanup_failure = PermissionError("unlink denied")
    unlink = Path.unlink

    def deny_publish(temporary, destination):
        raise publish_failure

    def deny_cleanup(path, *args, **kwargs):
        if path.suffix == ".db" and path.name.startswith(".portfolio-setup-"):
            raise cleanup_failure
        return unlink(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(lifecycle, "_publish", deny_publish)
        patch.setattr(Path, "unlink", deny_cleanup)
        with pytest.raises(PermissionError) as failure:
            lifecycle.create_database(root)
        assert failure.value is publish_failure
        retained, = root.iterdir()
        assert any(str(retained) in note and "unlink denied" in note for note in failure.value.__notes__)
        patch.setattr(sys, "argv", ["lifecycle", "create", "--data-root", str(root)])
        with TextIOWrapper(BytesIO(), encoding="cp1252", write_through=True) as errors:
            patch.setattr(sys, "stderr", errors)
            assert lifecycle.main() == 1
            stderr = errors.buffer.getvalue().decode("cp1252")
        assert "publication denied" in stderr and "unlink denied" in stderr and "\\u8cc7" in stderr
    assert not (root / "portfolio.db").exists()
    assert lifecycle.inspect_database(lifecycle.create_database(root)) == 3
    assert retained.is_file()


def test_persistent_backup_contention_does_not_publish(source, tmp_path, monkeypatch):
    create_connection = lifecycle.get_connection
    blocker = None

    def connect(path, *, read_only=False):
        nonlocal blocker
        if read_only or not path.name.startswith(".portfolio-setup-"):
            return create_connection(path, read_only=read_only)
        blocker = sqlite3.connect(path)
        blocker.execute("BEGIN EXCLUSIVE")
        return sqlite3.connect(path, timeout=0)

    monkeypatch.setattr(lifecycle, "get_connection", connect)
    monkeypatch.setattr(lifecycle, "BACKUP_CONTENTION_SECONDS", 0.2)
    copy = lifecycle._copy_snapshot

    def release_test_lock(original, destination):
        try:
            copy(original, destination)
        finally:
            blocker.close()

    monkeypatch.setattr(lifecycle, "_copy_snapshot", release_test_lock)
    root = tmp_path / "managed"
    with pytest.raises(lifecycle.DatabaseLifecycleError, match="repeatedly locked"):
        lifecycle.adopt_database(source, root)
    assert list(root.iterdir()) == []


@pytest.mark.parametrize("sql, match", [
    ("DROP TABLE instruments", "Incompatible database schema"),
    ("ALTER TABLE instruments DROP COLUMN sector", "Incompatible database schema"),
    ("CREATE INDEX extra ON portfolios(currency)", "Incompatible database schema"),
    ("PRAGMA user_version=1; CREATE TRIGGER extra AFTER INSERT ON portfolios BEGIN SELECT 1; END", "Incompatible"),
    ("PRAGMA user_version=3", "Incompatible database schema"),
    ("PRAGMA user_version=4", "Incompatible private V4 schema"),
    ("PRAGMA user_version=5", "Incompatible private V5 schema"),
    ("PRAGMA user_version=6", "Unsupported schema version"),
    ("INSERT INTO cash_flows VALUES (1, 999, '2024-01-02', 'DEPOSIT', 1, 'USD', 'test')", "foreign-key"),
])
def test_reject_bad_schema_or_integrity(source, tmp_path, sql, match):
    with closing(sqlite3.connect(source)) as connection:
        connection.executescript(sql)
    with pytest.raises(lifecycle.DatabaseLifecycleError, match=match):
        lifecycle.adopt_database(source, tmp_path / "managed")
    assert not (tmp_path / "managed").exists()


@pytest.mark.parametrize("original, replacement", [
    ("quantity > 0", "quantity >= 0"),
    ("REFERENCES portfolios(id)", "REFERENCES portfolios(name)"),
    ("name TEXT NOT NULL UNIQUE", "name TEXT NOT NULL"),
])
def test_structural_validation_checks_rules_with_same_columns(tmp_path, original, replacement):
    from riskengine.db.schema.loader import schema_sql

    source = tmp_path / "modified.db"
    with closing(sqlite3.connect(source)) as connection:
        connection.executescript(schema_sql().replace(original, replacement))
    with pytest.raises(lifecycle.DatabaseLifecycleError, match="Incompatible"):
        lifecycle.inspect_database(source)


@pytest.mark.parametrize("content, exception, match", [
    (None, lifecycle.DatabaseLifecycleError, "not found"),
    (b"", lifecycle.DatabaseLifecycleError, "Incompatible"),
    (b"not SQLite", sqlite3.DatabaseError, "not a database"),
])
def test_missing_empty_file_and_malformed_sources(tmp_path, content, exception, match):
    path = tmp_path / "source.db"
    if content is not None:
        path.write_bytes(content)
    with pytest.raises(exception, match=match):
        lifecycle.adopt_database(path, tmp_path / "managed")
    assert path.exists() == (content is not None)
    assert not (tmp_path / "managed").exists()


@pytest.mark.parametrize("step", ["copy", "validation"])
def test_adoption_failure_keeps_source_and_removes_temporary(source, tmp_path, monkeypatch, step):
    before = source.read_bytes()

    class FailingBackup(sqlite3.Connection):
        def backup(self, target, **kwargs):
            raise sqlite3.OperationalError("injected copy failure")

    def connection(path, *, read_only=False):
        if read_only:
            return sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, factory=FailingBackup)
        return get_connection(path)

    def fail_validation(path, target_version):
        raise sqlite3.OperationalError("injected validation failure")

    if step == "copy":
        monkeypatch.setattr(lifecycle, "get_connection", connection)
    else:
        monkeypatch.setattr(lifecycle, "_finalize_database", fail_validation)
    root = tmp_path / "managed"
    with pytest.raises(sqlite3.OperationalError, match=f"injected {step} failure"):
        lifecycle.adopt_database(source, root)
    assert source.read_bytes() == before
    assert list(root.iterdir()) == []


def test_reject_repository_paths_and_unsafe_roots(tmp_path, monkeypatch):
    protected = tmp_path / "repo"
    monkeypatch.setattr(lifecycle, "REPOSITORY_ROOT", protected)
    for path in (protected, protected / "data", tmp_path):
        with pytest.raises(lifecycle.DatabaseLifecycleError, match="outside"):
            lifecycle.create_database(path)
    with pytest.raises(lifecycle.DatabaseLifecycleError, match="absolute"):
        lifecycle.create_database(Path("relative"))
    assert not protected.exists()


def test_reject_all_bundled_destination_hard_links(tmp_path):
    for source in sorted((ROOT / "data").glob("*.db")):
        # Work on isolated copies. Link identity has the same semantics without
        # changing link counts on any bundled database.
        original = tmp_path / source.name
        shutil.copyfile(source, original)
        directory = tmp_path / source.stem
        directory.mkdir()
        destination = directory / "portfolio.db"
        os.link(original, destination)
        with pytest.raises(lifecycle.DatabaseLifecycleError, match="already exists"):
            lifecycle.adopt_database(original, directory)
        assert destination.samefile(original)
        assert destination.read_bytes() == source.read_bytes()


def test_existing_destination_identity_and_sidecar(source, tmp_path):
    destination = tmp_path / "portfolio.db"
    source.rename(destination)
    before = destination.read_bytes()
    with pytest.raises(lifecycle.DatabaseLifecycleError, match="already exists"):
        lifecycle.adopt_database(destination, tmp_path)
    assert destination.read_bytes() == before
    destination.unlink()
    sidecar = tmp_path / "portfolio.db-wal"
    sidecar.write_bytes(b"unrelated")
    with pytest.raises(lifecycle.DatabaseLifecycleError, match="sidecar already exists"):
        lifecycle.create_database(tmp_path)
    assert sidecar.read_bytes() == b"unrelated"
    assert not destination.exists()


@pytest.mark.skipif(os.name != "nt", reason="Windows junction and case alias")
def test_resolved_windows_root_rejects_repository_alias(tmp_path, monkeypatch):
    protected = tmp_path / "Protected"
    protected.mkdir()
    alias = tmp_path / "alias"
    subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", str(alias), str(protected)],
                   check=True, capture_output=True)
    monkeypatch.setattr(lifecycle, "REPOSITORY_ROOT", protected)
    for directory in (alias, protected.with_name("PROTECTED")):
        with pytest.raises(lifecycle.DatabaseLifecycleError, match="outside"):
            lifecycle.create_database(directory)
    assert list(protected.iterdir()) == []


def api_snapshot(monkeypatch, path, routes):
    monkeypatch.setenv("RISKENGINE_DB", str(path))
    monkeypatch.delenv("RISKENGINE_DEMO", raising=False)

    async def exercise():
        async with main.app.router.lifespan_context(main.app):
            return {route: await get(route) for route in routes}

    return asyncio.run(exercise())


def test_empty_database_readiness_and_missing_database(tmp_path, monkeypatch):
    empty = lifecycle.create_database(tmp_path / "empty")
    assert api_snapshot(monkeypatch, empty, ["/ready"]) == {"/ready": (200, {"status": "ready"})}
    missing = tmp_path / "missing.db"
    assert api_snapshot(monkeypatch, missing, ["/ready"])["/ready"][0] == 503
    assert not missing.exists()


def test_adopted_historical_records_and_financial_api_parity(tmp_path, monkeypatch):
    historical = ROOT / "data" / "historical_portfolio.db"
    if not historical.is_file():
        pytest.skip("Local historical database is required for release parity")
    source = tmp_path / "historical.db"
    shutil.copyfile(historical, source)
    before = source.read_bytes()
    destination = lifecycle.adopt_database(source, tmp_path / "managed")
    assert source.read_bytes() == before
    assert lifecycle.inspect_database(source) == 0
    assert lifecycle.inspect_database(destination) == 2
    with closing(get_connection(source, read_only=True)) as original, closing(
        get_connection(destination, read_only=True)
    ) as adopted:
        assert tuple(original.iterdump()) == tuple(
            statement for statement in adopted.iterdump()
            if all(name not in statement for name in ("database_metadata", "operation_receipts"))
        )
        portfolio_id = original.execute("SELECT MIN(id) FROM portfolios").fetchone()[0]

    prefix = f"/api/portfolios/{portfolio_id}"
    routes = ["/health", "/ready", "/api/portfolio/summary"] + [
        f"{prefix}/{endpoint}"
        for endpoint in ("summary", "holdings", "transactions", "performance", "risk", "allocation", "report")
    ]
    original = api_snapshot(monkeypatch, source, routes)
    assert all(status == 200 for status, _ in original.values()), {
        route: status for route, (status, _) in original.items()
    }
    assert api_snapshot(monkeypatch, destination, routes) == original
