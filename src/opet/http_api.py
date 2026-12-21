"""HTTP API. Requires ``pip install opet[server]``; run with ``opet serve``.

Endpoints are plain ``def`` functions, so FastAPI runs the blocking client in
its thread pool and the event loop is never blocked. The app does not contact
Opet until the first request.
"""

from __future__ import annotations

import datetime as dt
from functools import lru_cache
from typing import Annotated

from fastapi import Depends, FastAPI, Query, Request
from fastapi.responses import JSONResponse

from opet import __version__
from opet.client import OpetClient
from opet.errors import NotFoundError, UpstreamError
from opet.models import District, PriceHistory, PriceReport, PricesOnDate, Province


@lru_cache(maxsize=1)
def _default_client() -> OpetClient:
    return OpetClient()


def get_client() -> OpetClient:
    """FastAPI dependency; override it in tests with ``app.dependency_overrides``."""
    return _default_client()


Client = Annotated[OpetClient, Depends(get_client)]
DistrictQ = Annotated[
    str, Query(description="6-digit district code, or a district name (with province)")
]
ProductQ = Annotated[
    str | None, Query(description="Product code (A100), short name (KURS) or part of the name")
]


def create_app() -> FastAPI:
    app = FastAPI(
        title="Opet fuel prices",
        description=(
            "Current and historical fuel prices from Opet, per district. "
            "Plate 34 covers both Istanbul sides (Opet codes 34 and 934)."
        ),
        version=__version__,
    )

    @app.exception_handler(NotFoundError)
    def _not_found(_: Request, exc: NotFoundError) -> JSONResponse:
        return JSONResponse(status_code=404, content={"detail": str(exc)})

    @app.exception_handler(UpstreamError)
    def _upstream(_: Request, exc: UpstreamError) -> JSONResponse:
        return JSONResponse(status_code=502, content={"detail": str(exc)})

    @app.exception_handler(ValueError)
    def _invalid(_: Request, exc: ValueError) -> JSONResponse:
        return JSONResponse(status_code=422, content={"detail": str(exc)})

    @app.get("/", include_in_schema=False)
    def root() -> dict[str, str]:
        return {"name": "opet", "version": __version__, "docs": "/docs"}

    @app.get("/health", include_in_schema=False)
    def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/fuel/provinces", response_model=list[Province])
    def provinces(client: Client) -> list[Province]:
        return client.provinces()

    @app.get("/fuel/provinces/{province}/districts", response_model=list[District])
    def districts(province: str, client: Client) -> list[District]:
        return client.districts(province)

    @app.get("/fuel/prices/{province}", response_model=PriceReport)
    def prices(
        province: str,
        client: Client,
        district: str | None = None,
        product: ProductQ = None,
    ) -> PriceReport:
        return client.prices(province, district=district, product=product)

    @app.get("/fuel/history", response_model=PriceHistory)
    def history(
        client: Client,
        district: DistrictQ,
        start: dt.date,
        end: dt.date | None = None,
        province: str | None = None,
        product: ProductQ = None,
    ) -> PriceHistory:
        return client.price_history(district, start, end, province=province, product=product)

    @app.get("/fuel/history/on/{date}", response_model=PricesOnDate)
    def prices_on(
        date: dt.date,
        client: Client,
        district: DistrictQ,
        province: str | None = None,
        product: ProductQ = None,
    ) -> PricesOnDate:
        return client.prices_on(district, date, province=province, product=product)

    @app.get("/fuel/last-update")
    def last_update(client: Client) -> dict[str, dt.date | None]:
        return {"last_update": client.last_update()}

    return app


app = create_app()
