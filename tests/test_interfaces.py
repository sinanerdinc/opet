"""CLI, HTTP API and MCP server all serialize the same models."""

import json

import pytest
import respx
from click.testing import CliRunner
from fastapi.testclient import TestClient

from opet import AsyncOpetClient, OpetClient
from opet.cli import legacy_main, main
from opet.client import BASE_URL
from opet.http_api import create_app, get_client
from opet.mcp_server import create_server

# ----------------------------------------------------------------------- CLI


def test_cli_prices_table(fake_opet):
    result = CliRunner().invoke(main, ["prices", "34", "-d", "kadıköy"])
    assert result.exit_code == 0, result.output
    assert "KADIKÖY" in result.output
    assert "74.89" in result.output


def test_cli_prices_json(fake_opet):
    result = CliRunner().invoke(main, ["prices", "934", "--json"])
    data = json.loads(result.output)
    assert len(data["districts"]) == 26


def test_cli_history_on_date(fake_opet):
    result = CliRunner().invoke(main, ["history", "34", "-d", "KADIKÖY", "--on", "2018-01-05"])
    assert result.exit_code == 0, result.output
    assert "5.59" in result.output


def test_cli_history_requires_dates(fake_opet):
    result = CliRunner().invoke(main, ["history", "-d", "034009"])
    assert result.exit_code == 2


def test_cli_errors_are_friendly(fake_opet):
    result = CliRunner().invoke(main, ["prices", "99"])
    assert result.exit_code == 1
    assert "No province matches" in result.output


def test_legacy_cli_still_works(fake_opet):
    result = CliRunner().invoke(legacy_main, ["--il", "34"])
    assert result.exit_code == 0
    assert "deprecated" in result.stderr
    assert len(json.loads(result.stdout)["districts"]) == 41


# ------------------------------------------------------------------ HTTP API


@pytest.fixture
def http(fake_opet):
    app = create_app()
    client = OpetClient(archive=None)
    app.dependency_overrides[get_client] = lambda: client
    with TestClient(app) as tc:
        yield tc
    client.close()


def test_app_import_does_not_touch_network():
    with respx.mock(assert_all_mocked=True) as router:
        create_app()
        assert router.calls.call_count == 0


def test_http_prices(http):
    response = http.get("/fuel/prices/34", params={"district": "KADIKÖY", "product": "A100"})
    assert response.status_code == 200
    body = response.json()
    assert body["districts"][0]["prices"][0]["amount"] == 74.89


def test_http_history_on_date(http):
    response = http.get("/fuel/history/on/2018-01-05", params={"district": "034009"})
    assert response.status_code == 200
    prices = {p["product_code"]: p["amount"] for p in response.json()["prices"]}
    assert prices["A100"] == 5.59


def test_http_not_found(http):
    assert http.get("/fuel/prices/99").status_code == 404


def test_http_upstream_failure_is_502():
    app = create_app()
    with respx.mock(base_url=BASE_URL) as router:
        router.get("/provinces").respond(503)
        client = OpetClient(archive=None, retries=0)
        app.dependency_overrides[get_client] = lambda: client
        response = TestClient(app).get("/fuel/provinces")
    assert response.status_code == 502


# ----------------------------------------------------------------------- MCP


@pytest.mark.anyio
async def test_mcp_tools(fake_opet):
    server = create_server(AsyncOpetClient(archive=None))
    names = {t.name for t in await server.list_tools()}
    assert names == {
        "list_provinces",
        "list_districts",
        "get_fuel_prices",
        "get_price_history",
        "get_prices_on_date",
        "archive_status",
        "sync_archive",
    }
    result = await server.call_tool(
        "get_prices_on_date", {"district": "KADIKÖY", "province": "34", "date": "2018-01-05"}
    )
    assert not result.is_error
    prices = {p["product_code"]: p["amount"] for p in result.structured_content["prices"]}
    assert prices["A100"] == 5.59


@pytest.mark.anyio
async def test_mcp_errors_are_tool_errors(fake_opet):
    from mcp.server.mcpserver.exceptions import ToolError

    server = create_server(AsyncOpetClient(archive=None))
    with pytest.raises(ToolError, match="No province"):
        await server.call_tool("get_fuel_prices", {"province": "99"})


@pytest.mark.anyio
async def test_mcp_archive_status_and_sync(fake_opet, tmp_path):
    import datetime as dt

    import httpx

    from opet import archive as arc
    from opet.models import District

    producer = arc.Archive(tmp_path / "producer.sqlite")
    producer.upsert_districts(
        [District(code="034009", name="KADIKÖY", province_code=34, province_name="X")]
    )
    with OpetClient(archive=None) as sync_client:
        changes = sync_client._run(
            sync_client._upstream_history("034009", dt.date(2018, 1, 1), dt.date(2018, 12, 31))
        )
    producer.ingest("034009", changes, synced_until=dt.date(2018, 12, 31))
    out = tmp_path / "out"
    arc.export(producer, out)

    def serve(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=(out / request.url.path.rsplit("/", 1)[1]).read_bytes())

    client = AsyncOpetClient(archive=None)
    server = create_server(client, data_url="https://data.example")
    with respx.mock(base_url="https://data.example", assert_all_called=False) as router:
        router.get(path__regex=r"/.*").mock(side_effect=serve)
        status = (await server.call_tool("archive_status", {})).structured_content
        assert status["local"] is None
        assert status["remote"]["options"][0]["from_year"] == 2018

        synced = (await server.call_tool("sync_archive", {})).structured_content
    assert synced["archive"]["districts_with_history"] == 1
    assert client.archive is not None  # later queries use the new archive

    result = await server.call_tool(
        "get_prices_on_date", {"district": "034009", "date": "2018-12-30"}
    )
    assert result.structured_content["source"] == "archive"
