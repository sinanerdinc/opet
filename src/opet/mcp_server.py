"""MCP server exposing Opet fuel prices as tools. Requires ``pip install opet[mcp]``.

Run with ``opet mcp`` (stdio) or ``opet mcp --transport streamable-http``.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from typing import Any, Literal, TypeVar

import anyio
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations

from opet import __version__
from opet import archive as arc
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

Local archive (optional):
- Historical questions always work: without a local archive they are answered
  live from Opet (slower; long ranges need several requests). The "source"
  field of a result says "archive" or "opet-api".
- If the user asks several historical questions, long ranges, or wants offline
  use, call archive_status. If there is no local archive, offer to download
  one: explain that data goes back to September 2005 and present the options
  from archive_status (from_year, download size, approximate disk size), e.g.
  the full history or only recent years. Call sync_archive only after the user
  has agreed and chosen; it can take a minute.
- If a local archive exists, sync_archive() without from_year refreshes it with
  the latest published data; a from_year earlier than the current one extends
  it further back. Dates before the archive's coverage_start are still answered
  live.
"""

_READ_ONLY = ToolAnnotations(readOnlyHint=True, openWorldHint=True, idempotentHint=True)
_SYNC = ToolAnnotations(
    readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=True
)


def create_server(
    client: AsyncOpetClient | None = None, *, data_url: str = arc.DATA_URL
) -> MCPServer:
    """Build the MCP server. ``client`` is created lazily if not given."""
    server: MCPServer = MCPServer(
        name="opet",
        title="Opet fuel prices",
        instructions=INSTRUCTIONS,
        version=__version__,
        website_url="https://github.com/sinanerdinc/opet",
    )
    # httpx logs every request (including signed download URLs) at INFO.
    logging.getLogger("httpx").setLevel(logging.WARNING)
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

    @server.tool(annotations=_READ_ONLY)
    async def archive_status() -> dict[str, Any]:
        """What the local price archive contains and what can be downloaded.

        ``remote.options`` lists download choices (from_year, download_mb,
        approx_disk_mb) to present to the user before calling sync_archive.
        """
        local = arc.Archive.open_default()
        try:
            manifest = await anyio.to_thread.run_sync(lambda: arc.fetch_manifest(data_url))
            remote: dict[str, Any] | None = arc.describe_remote(manifest)
            remote_error = None
        except Exception as exc:  # the local status is still useful
            remote, remote_error = None, str(exc)
        return {
            "local": local.stats() if local else None,
            "remote": remote,
            "remote_error": remote_error,
        }

    @server.tool(annotations=_SYNC)
    async def sync_archive(from_year: int | None = None) -> dict[str, Any]:
        """Download or refresh the local price archive. Ask the user first.

        ``from_year``: download only that year and later (smaller). Omit it to
        keep the current scope, or to get the full history (since 2005) for a
        new archive. Only changed files are downloaded.
        """
        try:
            result = await anyio.to_thread.run_sync(
                lambda: arc.sync(from_year=from_year, base_url=data_url)
            )
        except Exception as exc:
            raise ToolError(f"Archive download failed: {exc}") from exc
        archive = arc.Archive(arc.default_path())
        get_client().archive = archive  # use it for the following queries
        return {
            "downloaded_files": len(result.downloaded),
            "unchanged_files": result.unchanged,
            "archive": archive.stats(),
        }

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
