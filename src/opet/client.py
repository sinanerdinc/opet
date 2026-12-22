"""Clients for the Opet fuel price API.

The request logic is written once as generator "flows" that yield
:class:`_Request` objects and receive decoded JSON back. :class:`OpetClient`
drives them with a synchronous ``httpx.Client`` and :class:`AsyncOpetClient`
with an ``httpx.AsyncClient``, so both clients behave identically.
"""

from __future__ import annotations

import datetime as dt
import time
from collections.abc import Generator, Iterable
from dataclasses import dataclass
from decimal import Decimal
from typing import TYPE_CHECKING, Any, Literal, TypeVar

import httpx

from opet import __version__
from opet.errors import DistrictNotFoundError, UpstreamError
from opet.lookup import (
    filter_products,
    is_district_code,
    product_matches,
    province_code_of_district,
    resolve_district,
    resolve_provinces,
)
from opet.models import (
    District,
    DistrictPrices,
    PriceChange,
    PriceHistory,
    PriceReport,
    PricesOnDate,
    ProductPrice,
    Province,
)

if TYPE_CHECKING:
    from opet.archive import Archive

BASE_URL = "https://api.opet.com.tr/api/fuelprices"
#: Earliest date the Opet archive has data for.
ARCHIVE_START = dt.date(2005, 9, 1)
#: The archive endpoint rejects ranges longer than three years.
_MAX_RANGE = dt.timedelta(days=3 * 365 - 1)
#: Extra days fetched before a live history range so that the first entry in
#: the range is only reported if it really changed (Opet lists every product on
#: every change day; change days are at most a few months apart).
_LOOKBACK = dt.timedelta(days=180)

_TTL_PROVINCES = 24 * 3600.0
_TTL_PRICES = 10 * 60.0
_TTL_ARCHIVE = 3600.0

T = TypeVar("T")


@dataclass(frozen=True)
class _Request:
    path: str
    params: tuple[tuple[str, str], ...] = ()
    ttl: float = 0.0
    #: Return ``None`` instead of raising when the API answers 404.
    allow_not_found: bool = False


Flow = Generator[_Request, Any, T]


# --------------------------------------------------------------------------- parsing


def _amount(value: Any) -> Decimal | None:
    if value is None:
        return None
    amount = Decimal(str(value))
    return amount if amount > 0 else None


def _parse_provinces(data: Any) -> list[Province]:
    return sorted(
        (Province(code=int(item["code"]), name=item["name"]) for item in data),
        key=lambda p: p.code,
    )


def _parse_last_update(data: Any) -> dt.date | None:
    raw = (data or {}).get("lastUpdateDate")
    if not raw:
        return None
    for fmt in ("%d.%m.%Y", "%Y-%m-%d"):
        try:
            return dt.datetime.strptime(raw[:10], fmt).date()
        except ValueError:
            continue
    return None


def _parse_district_prices(data: Any) -> list[DistrictPrices]:
    result = []
    for item in data or []:
        district = District(
            code=str(item["districtCode"]),
            name=item["districtName"],
            province_code=int(item["provinceCode"]),
            province_name=item["provinceName"],
        )
        prices = [
            ProductPrice(
                product_code=p["productCode"],
                product_name=p["productName"],
                short_name=p.get("productShortName"),
                amount=_amount(p.get("amount")),
            )
            for p in item.get("prices", [])
        ]
        result.append(DistrictPrices(district=district, prices=prices))
    return sorted(result, key=lambda d: (d.district.province_code, d.district.name))


def _parse_archive(data: Any) -> list[PriceChange]:
    changes = []
    for day in data or []:
        for p in day.get("prices", []):
            changes.append(
                PriceChange(
                    date=dt.date.fromisoformat((p.get("priceDate") or day["day"])[:10]),
                    product_code=p["productCode"],
                    product_name=p["productName"],
                    short_name=p.get("productShortName"),
                    amount=_amount(p.get("amount")),
                )
            )
    return changes


def _dedupe_sorted(changes: Iterable[PriceChange]) -> list[PriceChange]:
    unique = {(c.date, c.product_code): c for c in changes}
    return [unique[k] for k in sorted(unique)]


def mark_discontinued(
    changes: Iterable[PriceChange], active: dict[str, PriceChange] | None = None
) -> tuple[list[PriceChange], dict[str, PriceChange]]:
    """Add a ``None`` price on the day a product disappears from the listing.

    Every archive day lists all products on sale, and Opet simply stops listing
    a discontinued product. Without an explicit marker an as-of lookup would
    report its last price forever. ``active`` carries the products listed on
    the last day of a previous batch, so batches can be processed in sequence.
    """
    by_day: dict[dt.date, list[PriceChange]] = {}
    for c in changes:
        by_day.setdefault(c.date, []).append(c)
    result: list[PriceChange] = []
    for day in sorted(by_day):
        items = by_day[day]
        present = {c.product_code: c for c in items}
        if active is not None:
            for code in sorted(set(active) - set(present)):
                gone = active[code]
                result.append(gone.model_copy(update={"date": day, "amount": None}))
        result.extend(sorted(items, key=lambda c: c.product_code))
        active = present
    return result, active or {}


def only_changes(changes: Iterable[PriceChange]) -> list[PriceChange]:
    """Drop entries whose amount equals the previous entry of the same product.

    Opet lists every product on any day on which at least one price changed.
    """
    last: dict[str, Decimal | None] = {}
    result = []
    for c in sorted(changes, key=lambda c: (c.date, c.product_code)):
        if c.product_code in last and last[c.product_code] == c.amount:
            continue
        last[c.product_code] = c.amount
        result.append(c)
    return result


def as_of(changes: Iterable[PriceChange], on: dt.date) -> list[PriceChange]:
    """Latest change per product that took effect on or before ``on``."""
    latest: dict[str, PriceChange] = {}
    for c in sorted(changes, key=lambda c: c.date):
        if c.date <= on:
            latest[c.product_code] = c
    return sorted(latest.values(), key=lambda c: c.product_code)


def _date_chunks(start: dt.date, end: dt.date) -> list[tuple[dt.date, dt.date]]:
    chunks = []
    cursor = start
    while cursor <= end:
        chunk_end = min(end, cursor + _MAX_RANGE)
        chunks.append((cursor, chunk_end))
        cursor = chunk_end + dt.timedelta(days=1)
    return chunks


def _as_date(value: dt.date | str) -> dt.date:
    return value if isinstance(value, dt.date) else dt.date.fromisoformat(value)


# --------------------------------------------------------------------------- flows


class _Flows:
    """Transport-independent request logic shared by both clients."""

    archive: Archive | None

    def _provinces(self) -> Flow[list[Province]]:
        data = yield _Request("/provinces", ttl=_TTL_PROVINCES)
        return _parse_provinces(data)

    def _last_update(self) -> Flow[dt.date | None]:
        data = yield _Request("/lastupdate", ttl=_TTL_PRICES)
        return _parse_last_update(data)

    def _province_prices(self, code: int) -> Flow[list[DistrictPrices]]:
        data = yield _Request(
            "/prices",
            (("ProvinceCode", str(code)), ("IncludeAllProducts", "true")),
            ttl=_TTL_PRICES,
            allow_not_found=True,
        )
        return _parse_district_prices(data)

    def _districts(self, province: str | int) -> Flow[list[District]]:
        provinces = yield from self._provinces()
        districts: list[District] = []
        for p in resolve_provinces(province, provinces):
            rows = yield from self._province_prices(p.code)
            districts.extend(r.district for r in rows)
        return districts

    def _prices(
        self, province: str | int, district: str | None, product: str | None
    ) -> Flow[PriceReport]:
        provinces = yield from self._provinces()
        rows: list[DistrictPrices] = []
        for p in resolve_provinces(province, provinces):
            rows.extend((yield from self._province_prices(p.code)))
        if district:
            wanted = resolve_district(district, (r.district for r in rows))
            rows = [r for r in rows if r.district.code == wanted.code]
        key = filter_products(product)
        if key:
            rows = [
                r.model_copy(
                    update={
                        "prices": [
                            x
                            for x in r.prices
                            if product_matches(key, x.product_code, x.product_name, x.short_name)
                        ]
                    }
                )
                for r in rows
            ]
        last_update = yield from self._last_update()
        return PriceReport(query=str(province), last_update=last_update, districts=rows)

    def _district(self, district: str, province: str | int | None) -> Flow[District]:
        district = district.strip()
        if province is None and not is_district_code(district):
            raise DistrictNotFoundError(
                f"Give a province together with the district name {district!r}, "
                "or use the 6-digit district code."
            )
        if self.archive is not None and is_district_code(district):
            known = self.archive.district(district)
            if known is not None:
                return known
        if province is None:
            rows = yield from self._province_prices(province_code_of_district(district))
            candidates = [r.district for r in rows]
        else:
            candidates = yield from self._districts(province)
        return resolve_district(district, candidates)

    def _upstream_history(
        self, district_code: str, start: dt.date, end: dt.date
    ) -> Flow[list[PriceChange]]:
        raw = yield from self._upstream_raw(district_code, start, end)
        marked, _ = mark_discontinued(raw)
        return marked

    def _upstream_raw(
        self, district_code: str, start: dt.date, end: dt.date
    ) -> Flow[list[PriceChange]]:
        """Archive entries exactly as Opet lists them (every product on every change day)."""
        changes: list[PriceChange] = []
        for chunk_start, chunk_end in _date_chunks(max(start, ARCHIVE_START), end):
            data = yield _Request(
                "/prices/archive",
                (
                    ("DistrictCode", district_code),
                    ("StartDate", chunk_start.isoformat()),
                    ("EndDate", chunk_end.isoformat()),
                    ("IncludeAllProducts", "true"),
                ),
                ttl=_TTL_ARCHIVE,
                allow_not_found=True,
            )
            changes.extend(_parse_archive(data))
        return _dedupe_sorted(changes)

    def _history(
        self,
        district: str,
        start: dt.date | str,
        end: dt.date | str | None,
        province: str | int | None,
        product: str | None,
    ) -> Flow[PriceHistory]:
        start_d = _as_date(start)
        end_d = _as_date(end) if end else dt.date.today()
        if start_d > end_d:
            raise ValueError("start must not be after end")
        d = yield from self._district(district, province)
        if self.archive is not None and self.archive.covers(d.code, start_d, end_d):
            changes, source = self.archive.history(d.code, start_d, end_d), "archive"
        else:
            changes = yield from self._upstream_history(d.code, start_d - _LOOKBACK, end_d)
            source = "opet-api"
        key = filter_products(product)
        changes = only_changes(
            c for c in changes if product_matches(key, c.product_code, c.product_name, c.short_name)
        )
        changes = [c for c in changes if c.date >= start_d]
        return PriceHistory(district=d, start=start_d, end=end_d, source=source, changes=changes)

    def _prices_on(
        self,
        district: str,
        on: dt.date | str,
        province: str | int | None,
        product: str | None,
    ) -> Flow[PricesOnDate]:
        on_d = _as_date(on)
        d = yield from self._district(district, province)
        if self.archive is not None and self.archive.covers(d.code, on_d - _MAX_RANGE, on_d):
            changes, source = self.archive.prices_on(d.code, on_d), "archive"
        else:
            window = yield from self._upstream_history(d.code, on_d - _MAX_RANGE, on_d)
            changes, source = as_of(only_changes(window), on_d), "opet-api"
        key = filter_products(product)
        changes = [
            c
            for c in changes
            # A null amount means "not on sale" (never sold, or discontinued).
            if c.amount is not None
            and product_matches(key, c.product_code, c.product_name, c.short_name)
        ]
        return PricesOnDate(district=d, date=on_d, source=source, prices=changes)


# --------------------------------------------------------------------------- transport


def _headers() -> dict[str, str]:
    return {
        "User-Agent": f"opet-python/{__version__} (+https://github.com/sinanerdinc/opet)",
        "Accept": "application/json",
        "Accept-Language": "tr-TR",
        "Channel": "Web",
        "Origin": "https://www.opet.com.tr",
    }


class _Cache:
    def __init__(self, enabled: bool) -> None:
        self.enabled = enabled
        self._data: dict[_Request, tuple[float, Any]] = {}

    def get(self, req: _Request) -> tuple[bool, Any]:
        if not self.enabled or req.ttl <= 0:
            return False, None
        hit = self._data.get(req)
        if hit and hit[0] > time.monotonic():
            return True, hit[1]
        return False, None

    def put(self, req: _Request, value: Any) -> None:
        if self.enabled and req.ttl > 0:
            self._data[req] = (time.monotonic() + req.ttl, value)

    def clear(self) -> None:
        self._data.clear()


def _decode(req: _Request, response: httpx.Response) -> Any:
    if response.status_code == 404 and req.allow_not_found:
        return None
    if response.status_code != 200:
        raise UpstreamError(
            f"Opet API returned HTTP {response.status_code} for {req.path}: {response.text[:200]}",
            status_code=response.status_code,
        )
    try:
        return response.json()
    except ValueError as exc:
        raise UpstreamError(f"Opet API returned invalid JSON for {req.path}") from exc


def _resolve_archive(archive: Archive | Literal["auto"] | None) -> Archive | None:
    if archive == "auto":
        from opet.archive import Archive

        return Archive.open_default()
    return archive


class OpetClient(_Flows):
    """Synchronous client.

    The constructor does not touch the network. Responses are cached in memory
    (provinces for a day, prices for ten minutes); pass ``cache=False`` to
    disable. When a local archive exists (see ``opet data sync``) historical
    queries are answered from it; pass ``archive=None`` to always ask Opet.
    """

    def __init__(
        self,
        *,
        base_url: str = BASE_URL,
        timeout: float = 15.0,
        retries: int = 2,
        cache: bool = True,
        archive: Archive | Literal["auto"] | None = "auto",
        http_client: httpx.Client | None = None,
    ) -> None:
        self._http = http_client or httpx.Client(
            base_url=base_url,
            timeout=timeout,
            headers=_headers(),
            transport=httpx.HTTPTransport(retries=retries),
        )
        self._cache = _Cache(cache)
        self.archive = _resolve_archive(archive)

    def _fetch(self, req: _Request) -> Any:
        hit, value = self._cache.get(req)
        if hit:
            return value
        try:
            response = self._http.get(req.path, params=list(req.params))
        except httpx.HTTPError as exc:
            raise UpstreamError(f"Could not reach the Opet API: {exc}") from exc
        value = _decode(req, response)
        self._cache.put(req, value)
        return value

    def _run(self, flow: Flow[T]) -> T:
        try:
            req = next(flow)
            while True:
                req = flow.send(self._fetch(req))
        except StopIteration as stop:
            return stop.value  # type: ignore[no-any-return]

    def provinces(self) -> list[Province]:
        return self._run(self._provinces())

    def last_update(self) -> dt.date | None:
        return self._run(self._last_update())

    def districts(self, province: str | int) -> list[District]:
        return self._run(self._districts(province))

    def district(self, district: str, province: str | int | None = None) -> District:
        return self._run(self._district(district, province))

    def prices(
        self, province: str | int, district: str | None = None, product: str | None = None
    ) -> PriceReport:
        """Current prices for every district of ``province`` (plate code, Opet code or name)."""
        return self._run(self._prices(province, district, product))

    def price_history(
        self,
        district: str,
        start: dt.date | str,
        end: dt.date | str | None = None,
        *,
        province: str | int | None = None,
        product: str | None = None,
    ) -> PriceHistory:
        """Every price change in ``district`` between ``start`` and ``end`` (inclusive)."""
        return self._run(self._history(district, start, end, province, product))

    def prices_on(
        self,
        district: str,
        on: dt.date | str,
        *,
        province: str | int | None = None,
        product: str | None = None,
    ) -> PricesOnDate:
        """Prices in effect in ``district`` on the given date."""
        return self._run(self._prices_on(district, on, province, product))

    def clear_cache(self) -> None:
        self._cache.clear()

    def close(self) -> None:
        self._http.close()

    def __enter__(self) -> OpetClient:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


class AsyncOpetClient(_Flows):
    """Asynchronous counterpart of :class:`OpetClient` with the same methods."""

    def __init__(
        self,
        *,
        base_url: str = BASE_URL,
        timeout: float = 15.0,
        retries: int = 2,
        cache: bool = True,
        archive: Archive | Literal["auto"] | None = "auto",
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self._http = http_client or httpx.AsyncClient(
            base_url=base_url,
            timeout=timeout,
            headers=_headers(),
            transport=httpx.AsyncHTTPTransport(retries=retries),
        )
        self._cache = _Cache(cache)
        self.archive = _resolve_archive(archive)

    async def _fetch(self, req: _Request) -> Any:
        hit, value = self._cache.get(req)
        if hit:
            return value
        try:
            response = await self._http.get(req.path, params=list(req.params))
        except httpx.HTTPError as exc:
            raise UpstreamError(f"Could not reach the Opet API: {exc}") from exc
        value = _decode(req, response)
        self._cache.put(req, value)
        return value

    async def _run(self, flow: Flow[T]) -> T:
        try:
            req = next(flow)
            while True:
                req = flow.send(await self._fetch(req))
        except StopIteration as stop:
            return stop.value  # type: ignore[no-any-return]

    async def provinces(self) -> list[Province]:
        return await self._run(self._provinces())

    async def last_update(self) -> dt.date | None:
        return await self._run(self._last_update())

    async def districts(self, province: str | int) -> list[District]:
        return await self._run(self._districts(province))

    async def district(self, district: str, province: str | int | None = None) -> District:
        return await self._run(self._district(district, province))

    async def prices(
        self, province: str | int, district: str | None = None, product: str | None = None
    ) -> PriceReport:
        return await self._run(self._prices(province, district, product))

    async def price_history(
        self,
        district: str,
        start: dt.date | str,
        end: dt.date | str | None = None,
        *,
        province: str | int | None = None,
        product: str | None = None,
    ) -> PriceHistory:
        return await self._run(self._history(district, start, end, province, product))

    async def prices_on(
        self,
        district: str,
        on: dt.date | str,
        *,
        province: str | int | None = None,
        product: str | None = None,
    ) -> PricesOnDate:
        return await self._run(self._prices_on(district, on, province, product))

    def clear_cache(self) -> None:
        self._cache.clear()

    async def aclose(self) -> None:
        await self._http.aclose()

    async def __aenter__(self) -> AsyncOpetClient:
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.aclose()
