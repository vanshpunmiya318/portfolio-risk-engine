"""Validated internal instrument creation commands and their canonical identity."""

from collections.abc import Mapping
from dataclasses import dataclass, fields
from hashlib import sha256
import json
import re
from typing import Literal

from riskengine.db.lifecycle import _catalog_text


CATALOG_DOMAIN = "riskengine.catalog"
CATALOG_KIND = "instrument_create"
CATALOG_FINGERPRINT_VERSION = 1
MAX_CATALOG_ID = 2**53 - 1
MAX_NAME_LENGTH = 256
MAX_SECTOR_LENGTH = 128
_SYMBOL = re.compile(r"[A-Za-z0-9][A-Za-z0-9.-]{0,31}")


@dataclass(frozen=True, slots=True, kw_only=True)
class InstrumentCreate:
    venue_mic: Literal["XNAS", "XNYS", "ARCX"]
    display_symbol: str
    name: str
    asset_type: Literal["common_stock", "etf"]
    currency: Literal["USD"]
    listing_reference: str
    sector: str | None = None

    def __post_init__(self) -> None:
        if type(self.venue_mic) is not str or self.venue_mic not in ("XNAS", "XNYS", "ARCX"):
            raise ValueError("Unsupported listing venue.")
        if type(self.display_symbol) is not str or not _SYMBOL.fullmatch(self.display_symbol):
            raise ValueError("Invalid display symbol.")
        if type(self.currency) is not str or self.currency != "USD":
            raise ValueError("Unsupported manual instrument currency.")
        if type(self.asset_type) is not str or self.asset_type not in ("common_stock", "etf"):
            raise ValueError("Unsupported manual asset type.")
        if not _catalog_text(self.name, MAX_NAME_LENGTH):
            raise ValueError("Invalid instrument name.")
        if self.sector is not None and not _catalog_text(self.sector, MAX_SECTOR_LENGTH):
            raise ValueError("Invalid instrument sector.")
        if not _catalog_text(self.listing_reference, 2048):
            raise ValueError("Invalid listing reference.")

    @classmethod
    def from_fields(cls, values: Mapping[str, object]) -> "InstrumentCreate":
        if not isinstance(values, Mapping):
            raise ValueError("Expected instrument creation fields.")
        supplied = set(values)
        allowed = {field.name for field in fields(cls)}
        if any(type(key) is not str for key in supplied) or not allowed - {"sector"} <= supplied <= allowed:
            raise ValueError("Unexpected or missing instrument creation fields.")
        return cls(**values)

    @property
    def listing_symbol_key(self) -> str:
        return self.display_symbol.upper()

    def canonical_bytes(self) -> bytes:
        payload = [
            CATALOG_DOMAIN, CATALOG_FINGERPRINT_VERSION, CATALOG_KIND, self.venue_mic,
            self.display_symbol, self.listing_symbol_key, self.name, self.asset_type,
            self.currency, self.sector, self.listing_reference,
        ]
        return json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")

    def fingerprint(self) -> bytes:
        return sha256(self.canonical_bytes()).digest()
