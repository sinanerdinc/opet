"""Data models shared by the library, CLI, HTTP API and MCP server.

Prices are stored as :class:`~decimal.Decimal` to avoid float rounding and are
serialized as JSON numbers. ``None`` means the product was not sold at that time
(the upstream API reports this as ``0.0``).
"""

from __future__ import annotations

import datetime as dt
from decimal import Decimal
from typing import Annotated

from pydantic import BaseModel, ConfigDict, PlainSerializer, computed_field

Amount = Annotated[
    Decimal,
    PlainSerializer(float, return_type=float, when_used="json"),
]


class _Model(BaseModel):
    model_config = ConfigDict(frozen=True)


class Province(_Model):
    """A province as Opet defines it.

    Opet splits Istanbul into two "provinces": ``34`` (Anatolian side) and
    ``934`` (European side). ``plate`` is the licence plate code (34 for both).
    """

    code: int
    name: str

    @computed_field  # type: ignore[prop-decorator]
    @property
    def plate(self) -> int:
        return self.code - 900 if self.code > 900 else self.code


class District(_Model):
    code: str
    name: str
    province_code: int
    province_name: str


class ProductPrice(_Model):
    product_code: str
    product_name: str
    short_name: str | None = None
    amount: Amount | None


class DistrictPrices(_Model):
    district: District
    prices: list[ProductPrice]


class PriceReport(_Model):
    """Current prices for every matching district."""

    query: str
    last_update: dt.date | None
    districts: list[DistrictPrices]


class PriceChange(_Model):
    """A price that took effect on ``date`` and stayed until the next change."""

    date: dt.date
    product_code: str
    product_name: str
    short_name: str | None = None
    amount: Amount | None


class PriceHistory(_Model):
    district: District
    start: dt.date
    end: dt.date
    source: str
    changes: list[PriceChange]


class PricesOnDate(_Model):
    """Prices in effect on ``date`` for products on sale that day; each entry
    carries the date it took effect."""

    district: District
    date: dt.date
    source: str
    prices: list[PriceChange]
