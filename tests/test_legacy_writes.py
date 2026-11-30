from contextlib import closing
from datetime import datetime, timezone
import hashlib
import subprocess
import sys
from types import SimpleNamespace

import pandas as pd
import pytest

from managed_fixtures import create_v1
from riskengine.db.connection import get_connection
from riskengine.db.instruments import add_instrument
from riskengine.db.lifecycle import create_database
from riskengine.db.portfolios import add_portfolio
from riskengine.db.prices import add_price
from riskengine.db.schema.loader import create_schema
from riskengine.db.streamlit_transactions import record_streamlit_transaction, transaction_writes_allowed
from riskengine.db.transactions import add_cash_flow, add_transaction
from riskengine.ingestion import market_data, tiingo_data
from scripts import build_historical_portfolio, update_market_prices


def test_supported_legacy_writers_refuse_v2_before_mutation(tmp_path, monkeypatch):
    path = create_database(tmp_path / "managed", schema=2)
    monkeypatch.setenv("RISKENGINE_DB", str(path))
    monkeypatch.setenv("RISKENGINE_ALLOW_TRANSACTION_WRITES", "1")
    before = hashlib.sha256(path.read_bytes()).digest()
    with closing(get_connection(path)) as db:
        for helper, args in [
            (add_portfolio, ("Test", "USD")),
            (add_instrument, ("TEST", "Test", "ETF", "USD")),
            (add_cash_flow, (1, "2026-01-01", "DEPOSIT", 5, "USD", "test")),
            (add_transaction, (1, 1, "2026-01-01", "BUY", 1, 5, "USD", "test")),
            (add_price, (1, "2026-01-01", 5, 5, 5, 5, 5, 0, "test", "2026-01-01")),
        ]:
            with pytest.raises(PermissionError, match="Managed v2"):
                helper(db, *args)
    with pytest.raises(PermissionError, match="Managed v2"):
        create_schema(path)
    with pytest.raises(PermissionError, match="Managed v2"):
        build_historical_portfolio.initialize_database(path)
    assert not transaction_writes_allowed(path, False)
    with pytest.raises(PermissionError, match="disabled"):
        record_streamlit_transaction(path, False, 1, 1, "TEST", "2026-01-01", "BUY", 1, 5)

    def unexpected_fetch(*args, **kwargs):
        pytest.fail("Ingestion must reject v2 before fetching")

    monkeypatch.setattr(market_data, "fetch_prices", unexpected_fetch)
    monkeypatch.setattr(tiingo_data, "fetch_tiingo_prices", unexpected_fetch)
    args = (path, "TEST", "2026-01-01", "2026-01-02", "Test", "ETF", "USD")
    with pytest.raises(PermissionError, match="Managed v2"):
        market_data.ingest_prices(*args)
    with pytest.raises(PermissionError, match="Managed v2"):
        tiingo_data.ingest_tiingo_prices(*args, "fixture-token")
    updater = subprocess.run(
        [sys.executable, "-B", "scripts/update_market_prices.py", "--db", str(path)],
        capture_output=True, text=True, timeout=10,
    )
    assert updater.returncode == 1
    assert "Managed v2 requires an approved writer" in updater.stderr
    assert "Traceback" not in updater.stderr
    assert hashlib.sha256(path.read_bytes()).digest() == before


@pytest.mark.parametrize("version", [0, 1])
def test_supported_legacy_writer_still_operates_on_older_targets(tmp_path, version):
    path = create_v1(tmp_path / "managed") if version == 1 else tmp_path / "fixture.db"
    create_schema(path)
    with closing(get_connection(path)) as db, db:
        add_portfolio(db, "Fixture", "USD")
        portfolio_id, = db.execute("SELECT id FROM portfolios").fetchone()
        add_cash_flow(db, portfolio_id, "2026-01-01", "DEPOSIT", 5, "USD", "test")
    with closing(get_connection(path, read_only=True)) as db:
        assert db.execute("SELECT amount FROM cash_flows").fetchone()[0] == 5


@pytest.mark.parametrize("version", [0, 1])
@pytest.mark.parametrize("case", ["collision", "success", "publication_error"])
def test_price_backup_publication(tmp_path, monkeypatch, version, case):
    path = create_v1(tmp_path / "managed") if version == 1 else tmp_path / "fixture.db"
    create_schema(path)
    with closing(get_connection(path)) as db, db:
        for ticker in update_market_prices.TICKERS:
            instrument_id = add_instrument(db, ticker, ticker, "ETF", "USD")
            add_price(db, instrument_id, "2026-11-26", 1, 1, 1, 1, 1, 0, "tiingo", "fixture")

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 11, 28, 1, 2, 3, tzinfo=timezone.utc)

    monkeypatch.setattr(update_market_prices, "datetime", Clock)
    frame = pd.DataFrame(
        {column: [1] for column in ("Open", "High", "Low", "Close", "Adj Close", "Volume")},
        index=[pd.Timestamp("2026-11-27")],
    )
    monkeypatch.setitem(sys.modules, "yfinance", SimpleNamespace(download=lambda *args, **kwargs: frame))
    before = hashlib.sha256(path.read_bytes()).digest()
    backup = path.with_name(f"{path.stem}_backup_20261128_010203.db")
    if case == "collision":
        # Insert the competing destination at actual publication time.
        sentinel = create_database(tmp_path / "original-backup", schema=2).read_bytes()
        publication = update_market_prices._publish

        def collide(image, destination):
            destination.write_bytes(sentinel)
            publication(image, destination)

        monkeypatch.setattr(update_market_prices, "_publish", collide)
        with pytest.raises(FileExistsError):
            update_market_prices.update(path)
        assert hashlib.sha256(backup.read_bytes()).digest() == hashlib.sha256(sentinel).digest()
    elif case == "publication_error":
        def fail(image, destination):
            assert image.is_file()
            raise OSError("injected publication failure")

        monkeypatch.setattr(update_market_prices, "_publish", fail)
        with pytest.raises(OSError, match="injected publication failure"):
            update_market_prices.update(path)
        assert not backup.exists()
    else:
        update_market_prices.update(path)
        with closing(get_connection(backup, read_only=True)) as db:
            assert db.execute("PRAGMA user_version").fetchone() == (version,)
            assert db.execute("SELECT DISTINCT date FROM prices").fetchall() == [("2026-11-26",)]
        with closing(get_connection(path, read_only=True)) as db:
            assert db.execute("SELECT DISTINCT date FROM prices ORDER BY date").fetchall() == [
                ("2026-11-26",), ("2026-11-27",),
            ]
    if case != "success":
        assert hashlib.sha256(path.read_bytes()).digest() == before
    assert not list(path.parent.glob(".price-backup-*"))
