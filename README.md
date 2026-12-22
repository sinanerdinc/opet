<p align="center">
  <img src="https://raw.githubusercontent.com/sinanerdinc/opet/main/assets/logo.png" alt="opet logo" width="140">
</p>

<h1 align="center">opet</h1>

<p align="center">
  <a href="https://github.com/sinanerdinc/opet/actions/workflows/ci.yml"><img src="https://github.com/sinanerdinc/opet/actions/workflows/ci.yml/badge.svg" alt="CI"></a>
  <a href="https://github.com/sinanerdinc/opet/actions/workflows/python-publish.yml"><img src="https://github.com/sinanerdinc/opet/actions/workflows/python-publish.yml/badge.svg" alt="Release"></a>
  <a href="https://pypi.org/project/opet/"><img src="https://img.shields.io/pypi/v/opet.svg" alt="PyPI"></a>
  <a href="https://github.com/sinanerdinc/opet/pkgs/container/opet"><img src="https://img.shields.io/badge/ghcr.io-opet-blue?logo=docker" alt="Docker (GHCR)"></a>
</p>

<p align="center">
  Current and historical fuel prices in Turkey from <a href="https://www.opet.com.tr/">Opet</a>, per
  district, as a Python library, a CLI, an HTTP API and an MCP server for AI assistants.
</p>

- Prices for **every district** (prices differ between districts of the same province).
- **History back to September 2005**: every price change, or the prices in effect on any date.
- Optional **local archive** so historical queries work offline and fast.

> Data comes from Opet's public website API, which is undocumented and may change.
> This project is not affiliated with Opet.

## Install

```bash
pip install opet            # library + CLI
pip install "opet[server]"  # + HTTP API
pip install "opet[mcp]"     # + MCP server
pip install "opet[all]"
```

Requires Python 3.10+.

## Quick start

```bash
opet prices 34 -d kadıköy                      # current prices
opet data sync                                 # download the price archive (17 MB, once)
opet history 34 -d kadıköy --on 2018-03-15     # prices on any date since 2005
```

Historical queries also work without `opet data sync`, but every query then goes to Opet's
API (slower, needs internet). Run `opet data sync` again whenever you want the latest data.

## Provinces, Istanbul and districts

A province can be given as a **plate code** (`34`), an **Opet code** (`934`) or a **name**
(`izmir`, `avrupa`). Opet splits Istanbul into two provinces:

| Opet code | Name             |
| --------- | ---------------- |
| 34        | İSTANBUL ANADOLU |
| 934       | İSTANBUL AVRUPA  |

Plate code `34` returns both. A district is given by name (`kadıköy`, `KADIKOY`) together
with its province, or by its 6-digit code (`034009`) alone. Products can be filtered by
code (`A100`), short name (`KURS`) or part of the name (`motorin`).

## CLI

```bash
opet prices 34 -d kadıköy             # current prices in one district
opet prices izmir -p motorin          # one product in every district of İzmir
opet prices 934 --json                # JSON output
opet provinces
opet districts 34

opet history 34 -d kadıköy --on 2018-03-15                 # prices in effect on a date
opet history -d 034009 --from 2018-01-01 --to 2018-12-31    # every change in a range
```

```
$ opet prices 34 -d kadıköy
PROVINCE          DISTRICT  KURS   GY     MT_ULT  Kalori  F. Oil  YKFO
----------------  --------  -----  -----  ------  ------  ------  -----
İSTANBUL ANADOLU  KADIKÖY   74.89  71.17  89.07   58.44   47.20   41.68
```

## Library

```python
from opet import OpetClient

with OpetClient() as client:
    report = client.prices("34", district="kadıköy")
    for d in report.districts:
        for p in d.prices:
            print(d.district.name, p.product_name, p.amount)

    history = client.price_history("KADIKÖY", "2018-01-01", "2018-12-31", province="34")
    on_date = client.prices_on("034009", "2018-03-15", product="benzin")
```

All results are Pydantic models (`model_dump(mode="json")` gives the same JSON as the CLI,
HTTP API and MCP server). Prices are `Decimal`; `None` means the product was not on sale.
`AsyncOpetClient` offers the same methods for asyncio. The constructor does not touch the
network, and responses are cached in memory for a few minutes.

## Historical archive

The archive holds every price change of all ~950 districts since September 2005. It is
rebuilt daily and published as yearly files, so you can download all of it or only recent
years:

```bash
opet data info                    # what can be downloaded and how big it is
opet data sync                    # full history: ~17 MB download, ~190 MB on disk
opet data sync --from-year 2021   # only 2021 onwards: ~7 MB download, ~80 MB on disk
opet data status                  # what you have locally
```

```
$ opet data info
FROM YEAR  DOWNLOAD  ON DISK (approx.)  COMMAND
---------  --------  -----------------  -------------------------------
2005       17.0 MB   187 MB             opet data sync --from-year 2005
2011       13.6 MB   150 MB             opet data sync --from-year 2011
2016       11.0 MB   121 MB             opet data sync --from-year 2016
2021       6.9 MB    76 MB              opet data sync --from-year 2021
2026       1.6 MB    18 MB              opet data sync --from-year 2026
```

**Keeping it up to date:** run `opet data sync` again. Only changed files are downloaded,
usually just the current year (around 1-2 MB), and your chosen `--from-year` is kept. Pass
an earlier `--from-year` to extend the archive further back.

**How queries use it:** when the archive exists, `OpetClient` (and so the CLI, HTTP API and
MCP server) answers historical queries from it. Anything it does not cover falls back to the
live Opet API automatically, for example dates newer than the last sync or older than your
`--from-year`. A "prices on date X" lookup needs the three years before X, so with
`--from-year 2021` it is answered locally from 2024 onwards. Every result has a `source`
field (`archive` or `opet-api`).

The archive is stored in your user data directory (on macOS
`~/Library/Application Support/opet/archive.sqlite`); set `OPET_ARCHIVE_PATH` to use another
file.

**How it is built:** a [scheduled workflow](.github/workflows/data.yml) collects the history
of every district daily and publishes yearly `prices-YYYY.csv.gz` files plus a
`manifest.json` on the
[`data-latest` release](https://github.com/sinanerdinc/opet/releases/tag/data-latest). Before
each upload it runs `opet archive verify`, which compares random samples with the live Opet
API and refuses to publish on any mismatch. The CSV files can also be used directly with
pandas, DuckDB or a spreadsheet.

## HTTP API

```bash
opet serve --port 8000     # needs opet[server]; docs at http://localhost:8000/docs
```

| Endpoint                                                     | Description                      |
| ------------------------------------------------------------ | -------------------------------- |
| `GET /fuel/provinces`                                        | Provinces                        |
| `GET /fuel/provinces/{province}/districts`                   | Districts of a province          |
| `GET /fuel/prices/{province}?district=&product=`             | Current prices                   |
| `GET /fuel/history?district=&start=&end=&province=&product=` | Price changes in a range         |
| `GET /fuel/history/on/{date}?district=&province=&product=`   | Prices in effect on a date       |
| `GET /fuel/last-update`                                      | Date of Opet's last price update |

Errors: `404` unknown province/district, `422` invalid input, `502` Opet unreachable.

## MCP server

Lets AI assistants (Claude, Cursor, …) answer questions such as _"What did diesel cost in
Kadıköy in March 2018?"_.

| Tool                                      | Description                                                   |
| ----------------------------------------- | ------------------------------------------------------------- |
| `list_provinces`, `list_districts`        | Provinces and districts                                       |
| `get_fuel_prices`                         | Current prices                                                |
| `get_price_history`, `get_prices_on_date` | History since 2005                                            |
| `archive_status`                          | Local archive contents and download options (years, sizes)    |
| `sync_archive`                            | Download or refresh the local archive, optionally `from_year` |

Historical questions work without a local archive. When you ask several of them, the
assistant can offer to download the archive: it shows that data goes back to 2005 and lets
you choose the full history or only recent years. It only downloads after you agree.
Asking it to "update the fuel price archive" runs `sync_archive` to fetch the latest data.

Claude Code:

```bash
claude mcp add opet -- uvx --from "opet[mcp]" opet mcp
```

Claude Desktop (`claude_desktop_config.json`) and other clients:

```json
{
  "mcpServers": {
    "opet": { "command": "uvx", "args": ["--from", "opet[mcp]", "opet", "mcp"] }
  }
}
```

For remote use run `opet mcp --transport streamable-http --port 8001`.

## Docker

```bash
docker run --rm ghcr.io/sinanerdinc/opet prices 34 -d kadıköy
docker run --rm -p 8000:8000 ghcr.io/sinanerdinc/opet serve
docker run --rm -i ghcr.io/sinanerdinc/opet mcp
docker run --rm -v opet-data:/data ghcr.io/sinanerdinc/opet data sync   # archive in a volume
docker run --rm -v opet-data:/data ghcr.io/sinanerdinc/opet history 34 -d kadıköy --on 2018-03-15
```

## Upgrading from 0.1

- The new `opet` command replaces `opet-cli`. `opet-cli --il 34` still works for now but
  prints a deprecation warning, and its JSON now contains all districts.
- `opet.api.OpetApiClient` is deprecated in favour of `opet.OpetClient`.
- 0.1.x returned only the **first district** of a province (for `34` that was Adalar) and
  could not reach the European side of Istanbul. Both are fixed.
- HTTP API responses now use the shared models (see `/docs`).

## Development

```bash
uv sync                 # creates .venv with all extras and dev tools
uv run pytest
uv run ruff check src tests && uv run ruff format src tests
uv run mypy
```

Tests run against API responses recorded in `tests/fixtures/`, so they need no network.

Releasing: bump `__version__` in `src/opet/__init__.py`, then publish a GitHub release tagged
`vX.Y.Z`. The release workflow publishes to PyPI (trusted publishing) and pushes the Docker
image to GHCR.

## License

MIT
