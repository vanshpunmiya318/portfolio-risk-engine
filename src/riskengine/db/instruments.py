from riskengine.db.legacy_writes import require_legacy_write


CATALOG_FIELDS = """
    i.id, i.ticker, i.name, i.asset_type, i.currency, i.sector, i.primary_source,
    CASE WHEN ? AND i.primary_source = 'test' THEN EXISTS (
        SELECT 1 FROM prices WHERE instrument_id = i.id AND source = 'synthetic_demo'
    ) ELSE 0 END
"""


V3_FIELDS = ", i.catalog_origin, l.display_symbol, l.venue_mic, l.identity_status"
V3_JOIN = "LEFT JOIN instrument_listings AS l ON l.instrument_id = i.id"


def search_catalog(connection, query, first_id, limit, *, demo, v3=False):
    fields, join = (V3_FIELDS, V3_JOIN) if v3 else ("", "")
    listing_match = "OR instr(lower(l.display_symbol), lower(?)) > 0" if v3 else ""
    matches = (query,) * (4 if v3 else 3)
    return connection.execute(f"""
        SELECT {CATALOG_FIELDS}{fields} FROM instruments AS i {join}
        WHERE i.id >= ?
          AND (? = '' OR instr(lower(i.ticker), lower(?)) > 0
                       OR instr(lower(i.name), lower(?)) > 0 {listing_match})
        ORDER BY i.id LIMIT ?
    """, (demo, first_id, *matches, limit)).fetchall()


def get_catalog_record(connection, instrument_id, *, demo, v3=False):
    fields, join = (V3_FIELDS, V3_JOIN) if v3 else ("", "")
    return connection.execute(f"""
        SELECT {CATALOG_FIELDS}{fields} FROM instruments AS i {join} WHERE i.id = ?
    """, (demo, instrument_id)).fetchone()


def normalise_ticker(ticker):
    return ticker.strip().upper()


def add_instrument(
    connection,
    ticker,
    name,
    asset_type,
    currency,
    sector=None,
):
    require_legacy_write(connection)
    cursor = connection.execute(
        """
        INSERT INTO instruments (
            ticker,
            name,
            asset_type,
            currency,
            sector
        )
        VALUES (?, ?, ?, ?, ?)
        """,
        (
            normalise_ticker(ticker),
            name,
            asset_type,
            currency,
            sector,
        ),
    )

    return cursor.lastrowid


def get_instrument_id(connection, ticker):
    result = connection.execute(
        """
        SELECT id
        FROM instruments
        WHERE ticker = ?
        """,
        (normalise_ticker(ticker),),
    ).fetchone()

    if result is None:
        return None

    return result[0]


def get_or_create_instrument(
    connection,
    ticker,
    name,
    asset_type,
    currency,
    sector=None,
):
    instrument_id = get_instrument_id(connection, ticker)

    if instrument_id is not None:
        return instrument_id

    return add_instrument(
        connection,
        ticker,
        name,
        asset_type,
        currency,
        sector,
    )
