"""MCP server exposing Opet fuel prices as tools. Requires ``pip install opet[mcp]``.

Run with ``opet mcp`` (stdio) or ``opet mcp --transport streamable-http``.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Literal, TypeVar

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations

from opet import __version__
from opet.client import AsyncOpetClient
from opet.errors import OpetError
from opet.models import District, PriceHistory, PriceReport, PricesOnDate, Province

T = TypeVar("T")

INSTRUCTIONS = """\
Fuel prices (TL per litre, kalorifer yakıtı/fuel oil per kg) from Opet stations in Turkey.

- Prices differ per district. A province can be given as a licence plate code
  (34), an Opet code or a name. Opet splits Istanbul into two provinces:
  34 = İSTANBUL ANADOLU (Asian side) and 934 = İSTANBUL AVRUPA (European side);
  plate 34 returns both.
- Historical data goes back to September 2005. History only lists the days on
  which a price changed; use get_prices_on_date for "what was the price on X".
- An amount of null means the product was not sold then.
- Products can be filtered by code (A100), short name (KURS) or part of the
  name ("motorin", "benzin").
"""

_READ_ONLY = ToolAnnotations(readOnlyHint=True, openWorldHint=True, idempotentHint=True)


def create_server(client: AsyncOpetClient | None = None) -> MCPServer:
    """Build the MCP server. ``client`` is created lazily if not given."""
    server: MCPServer = MCPServer(
        name="opet",
        title="Opet fuel prices",
        instructions=INSTRUCTIONS,
        version=__version__,
        website_url="https://github.com/sinanerdinc/opet",
    )
    holder: dict[str, AsyncOpetClient] = {}

    def get_client() -> AsyncOpetClient:
        if "client" not in holder:
            holder["client"] = client or AsyncOpetClient()
        return holder["client"]

    async def call(fn: Callable[[AsyncOpetClient], Awaitable[T]]) -> T:
        try:
            return await fn(get_client())
        except (OpetError, ValueError) as exc:
            raise ToolError(str(exc)) from exc

    @server.tool(annotations=_READ_ONLY)
    async def list_provinces() -> list[Province]:
        """List all provinces with their Opet code and licence plate code."""
        return await call(lambda c: c.provinces())

    @server.tool(annotations=_READ_ONLY)
    async def list_districts(province: str) -> list[District]:
        """List the districts of a province (plate code, Opet code or name)."""
        return await call(lambda c: c.districts(province))

    @server.tool(annotations=_READ_ONLY)
    async def get_fuel_prices(
        province: str, district: str | None = None, product: str | None = None
    ) -> PriceReport:
        """Current fuel prices for every district of a province, optionally
        narrowed to one district and/or product."""
        return await call(lambda c: c.prices(province, district=district, product=product))

    @server.tool(annotations=_READ_ONLY)
    async def get_price_history(
        district: str,
        start_date: str,
        end_date: str | None = None,
        province: str | None = None,
        product: str | None = None,
    ) -> PriceHistory:
        """Price changes in a district between two ISO dates (YYYY-MM-DD).

        ``district`` is a 6-digit district code, or a district name together
        with ``province``. ``end_date`` defaults to today.
        """
        return await call(
            lambda c: c.price_history(
                district, start_date, end_date, province=province, product=product
            )
        )

    @server.tool(annotations=_READ_ONLY)
    async def get_prices_on_date(
        district: str,
        date: str,
        province: str | None = None,
        product: str | None = None,
    ) -> PricesOnDate:
        """Prices in effect in a district on a given ISO date (YYYY-MM-DD).

        ``district`` is a 6-digit district code, or a district name together
        with ``province``.
        """
        return await call(lambda c: c.prices_on(district, date, province=province, product=product))

    return server


def run(
    transport: Literal["stdio", "streamable-http"] = "stdio",
    host: str = "127.0.0.1",
    port: int = 8001,
) -> None:
    server = create_server()
    if transport == "stdio":
        server.run("stdio")
    else:
        server.run("streamable-http", host=host, port=port)
