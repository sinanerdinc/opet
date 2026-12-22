"""Command-line interface: ``opet <command>``. See ``opet --help``."""

from __future__ import annotations

import datetime as dt
import json
import sys
from collections.abc import Callable, Sequence
from functools import wraps
from pathlib import Path
from typing import Any, TypeVar

import click
from pydantic import BaseModel, TypeAdapter

from opet import __version__
from opet.client import ARCHIVE_START, OpetClient
from opet.errors import OpetError
from opet.models import PriceChange, PriceReport

F = TypeVar("F", bound=Callable[..., Any])


def _dump(value: Any) -> None:
    if isinstance(value, BaseModel):
        data = value.model_dump(mode="json")
    else:
        data = TypeAdapter(type(value)).dump_python(value, mode="json")
    click.echo(json.dumps(data, ensure_ascii=False, indent=2))


def _fmt(amount: Any) -> str:
    return "-" if amount is None else f"{amount:.2f}"


def _table(headers: Sequence[str], rows: Sequence[Sequence[str]]) -> None:
    widths = [max(len(str(x)) for x in col) for col in zip(headers, *rows, strict=True)]
    line = "  ".join(h.ljust(w) for h, w in zip(headers, widths, strict=True))
    click.echo(line)
    click.echo("  ".join("-" * w for w in widths))
    for row in rows:
        click.echo("  ".join(str(c).ljust(w) for c, w in zip(row, widths, strict=True)))


def _print_report(report: PriceReport) -> None:
    products: dict[str, str] = {}
    for d in report.districts:
        for p in d.prices:
            products.setdefault(p.product_code, p.short_name or p.product_name)
    codes = sorted(products)
    rows = []
    for d in report.districts:
        by_code = {p.product_code: p.amount for p in d.prices}
        rows.append(
            [d.district.province_name, d.district.name, *[_fmt(by_code.get(c)) for c in codes]]
        )
    _table(["PROVINCE", "DISTRICT", *[products[c] for c in codes]], rows)
    names = ", ".join(f"{products[c]} = {_product_name(report, c)}" for c in codes)
    click.echo(f"\nLast update: {report.last_update or 'unknown'}.  {names}")


def _product_name(report: PriceReport, code: str) -> str:
    for d in report.districts:
        for p in d.prices:
            if p.product_code == code:
                return p.product_name
    return code


def _print_changes(changes: Sequence[PriceChange]) -> None:
    _table(
        ["DATE", "CODE", "PRODUCT", "PRICE"],
        [[str(c.date), c.product_code, c.product_name, _fmt(c.amount)] for c in changes],
    )


def _handle_errors(fn: F) -> F:
    @wraps(fn)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        try:
            return fn(*args, **kwargs)
        except (OpetError, ValueError) as exc:
            raise click.ClickException(str(exc)) from exc

    return wrapper  # type: ignore[return-value]


json_option = click.option("--json", "as_json", is_flag=True, help="Print JSON instead of a table.")
product_option = click.option(
    "--product", "-p", help="Filter by product code (A100), short name (KURS) or name (motorin)."
)


@click.group(context_settings={"help_option_names": ["-h", "--help"]})
@click.version_option(__version__, prog_name="opet")
def main() -> None:
    """Current and historical Opet fuel prices in Turkey.

    PROVINCE can be a plate code (34 = both Istanbul sides), an Opet code
    (934 = İstanbul Avrupa) or a name (izmir).
    """


@main.command()
@json_option
@_handle_errors
def provinces(as_json: bool) -> None:
    """List provinces."""
    with OpetClient() as client:
        items = client.provinces()
    if as_json:
        _dump(items)
    else:
        _table(["CODE", "PLATE", "NAME"], [[str(p.code), str(p.plate), p.name] for p in items])


@main.command()
@click.argument("province")
@json_option
@_handle_errors
def districts(province: str, as_json: bool) -> None:
    """List districts of PROVINCE."""
    with OpetClient() as client:
        items = client.districts(province)
    if as_json:
        _dump(items)
    else:
        _table(["CODE", "PROVINCE", "DISTRICT"], [[d.code, d.province_name, d.name] for d in items])


@main.command()
@click.argument("province")
@click.option("--district", "-d", help="District name or 6-digit code.")
@product_option
@json_option
@_handle_errors
def prices(province: str, district: str | None, product: str | None, as_json: bool) -> None:
    """Current prices in every district of PROVINCE."""
    with OpetClient() as client:
        report = client.prices(province, district=district, product=product)
    if as_json:
        _dump(report)
    else:
        _print_report(report)


@main.command()
@click.argument("province", required=False)
@click.option("--district", "-d", required=True, help="District name or 6-digit code.")
@click.option("--from", "start", type=click.DateTime(["%Y-%m-%d"]), help="Start date.")
@click.option("--to", "end", type=click.DateTime(["%Y-%m-%d"]), help="End date (default: today).")
@click.option("--on", "on", type=click.DateTime(["%Y-%m-%d"]), help="Prices in effect on a date.")
@product_option
@json_option
@_handle_errors
def history(
    province: str | None,
    district: str,
    start: dt.datetime | None,
    end: dt.datetime | None,
    on: dt.datetime | None,
    product: str | None,
    as_json: bool,
) -> None:
    """Historical prices of a district (data since 2005-09).

    \b
    opet history 34 -d KADIKÖY --from 2018-01-01 --to 2018-12-31
    opet history 34 -d KADIKÖY --on 2018-03-15
    opet history -d 034009 --on 2018-03-15 -p benzin
    """
    if on is None and start is None:
        raise click.UsageError("Give either --on DATE or --from DATE [--to DATE].")
    with OpetClient() as client:
        if on is not None:
            snapshot = client.prices_on(district, on.date(), province=province, product=product)
            if as_json:
                return _dump(snapshot)
            d = snapshot.district
            click.echo(
                f"{d.province_name} / {d.name} on {snapshot.date} (source: {snapshot.source})\n"
            )
            return _print_changes(snapshot.prices)
        assert start is not None
        result = client.price_history(
            district, start.date(), end.date() if end else None, province=province, product=product
        )
    if as_json:
        return _dump(result)
    d = result.district
    click.echo(
        f"{d.province_name} / {d.name}, {result.start} .. {result.end} "
        f"(source: {result.source}, {len(result.changes)} changes)\n"
    )
    _print_changes(result.changes)


@main.command()
@click.option("--host", default="127.0.0.1", show_default=True, envvar="OPET_HOST")
@click.option("--port", default=8000, show_default=True, type=int, envvar="OPET_PORT")
def serve(host: str, port: int) -> None:
    """Start the HTTP API (needs `pip install opet[server]`)."""
    try:
        import uvicorn
    except ImportError as exc:
        raise click.ClickException("Install the server extra: pip install 'opet[server]'") from exc
    uvicorn.run("opet.http_api:app", host=host, port=port)


@main.command()
@click.option(
    "--transport",
    type=click.Choice(["stdio", "streamable-http"]),
    default="stdio",
    show_default=True,
)
@click.option("--host", default="127.0.0.1", show_default=True, envvar="OPET_HOST")
@click.option("--port", default=8001, show_default=True, type=int, envvar="OPET_MCP_PORT")
def mcp(transport: str, host: str, port: int) -> None:
    """Start the MCP server (needs `pip install opet[mcp]`)."""
    try:
        from opet.mcp_server import run
    except ImportError as exc:
        raise click.ClickException("Install the MCP extra: pip install 'opet[mcp]'") from exc
    run(transport, host=host, port=port)  # type: ignore[arg-type]


# ----------------------------------------------------------------------- data


@main.group()
def data() -> None:
    """Manage the local historical price archive."""


@data.command("sync")
@click.option(
    "--from-year",
    type=int,
    default=None,
    help="Only download this year and later (see `opet data info`). "
    "Default: keep the current scope; the full history for a new archive.",
)
@click.option("--url", default=None, help="Base URL of the published data files.")
@_handle_errors
def data_sync(from_year: int | None, url: str | None) -> None:
    """Download or update the local archive (only changed files are fetched)."""
    from opet import archive as arc

    result = arc.sync(
        from_year=from_year,
        base_url=url or arc.DATA_URL,
        progress=lambda m: click.echo(m, err=True),
    )
    scope = f"since {result.from_year}" if result.from_year else "full history since 2005"
    click.echo(
        f"Archive up to date ({scope}): {len(result.downloaded)} file(s) downloaded, "
        f"{result.unchanged} unchanged. ({arc.default_path()})"
    )


@data.command("info")
@click.option("--url", default=None, help="Base URL of the published data files.")
@_handle_errors
def data_info(url: str | None) -> None:
    """Show what can be downloaded and how big it is."""
    from opet import archive as arc

    info = arc.describe_remote(arc.fetch_manifest(url or arc.DATA_URL))
    click.echo(
        f"Published archive: {info['years']} (data since {info['first_date']}), "
        f"generated {info['generated_at']}\n"
    )
    _table(
        ["FROM YEAR", "DOWNLOAD", "ON DISK (approx.)", "COMMAND"],
        [
            [
                str(o["from_year"]),
                f"{o['download_mb']} MB",
                f"{o['approx_disk_mb']} MB",
                f"opet data sync --from-year {o['from_year']}",
            ]
            for o in info["options"]
        ],
    )


@data.command("status")
def data_status() -> None:
    """Show what the local archive contains."""
    from opet.archive import Archive, default_path

    archive = Archive.open_default()
    if archive is None:
        click.echo(f"No local archive at {default_path()}. Run `opet data sync`.")
        return
    _dump(archive.stats())


# ---------------------------------------------------------------- producer side


@main.group(hidden=True)
def archive() -> None:
    """Build the archive from the Opet API (maintainers / CI)."""


db_option = click.option(
    "--db",
    type=click.Path(dir_okay=False, path_type=Path),
    required=True,
    help="SQLite file to write.",
)


@archive.command("backfill")
@db_option
@click.option("--since", type=click.DateTime(["%Y-%m-%d"]), default=str(ARCHIVE_START))
@click.option(
    "--delay", type=float, default=0.5, show_default=True, help="Seconds between requests."
)
@click.option("--max-minutes", type=float, default=None, help="Stop cleanly after this long.")
@click.option(
    "--province",
    "provinces",
    multiple=True,
    help="Only this province (plate code, Opet code or name); repeatable. For quick tests.",
)
@_handle_errors
def archive_backfill(
    db: Path,
    since: dt.datetime,
    delay: float,
    max_minutes: float | None,
    provinces: tuple[str, ...],
) -> None:
    """Download the full history of every district (resumable)."""
    from opet import archive as arc
    from opet.lookup import resolve_provinces

    with OpetClient(cache=False, archive=None) as client:
        codes = None
        if provinces:
            known = client.provinces()
            codes = {p.code for q in provinces for p in resolve_provinces(q, known)}
        result = arc.backfill(
            client,
            arc.Archive(db),
            since=since.date(),
            delay=delay,
            max_minutes=max_minutes,
            province_codes=codes,
            progress=lambda m: click.echo(m, err=True),
        )
    _report_run(result)


@archive.command("update")
@db_option
@click.option("--days", type=int, default=7, show_default=True)
@click.option("--delay", type=float, default=0.2, show_default=True)
def archive_update(db: Path, days: int, delay: float) -> None:
    """Fetch the last few days for every district."""
    from opet import archive as arc

    with OpetClient(cache=False, archive=None) as client:
        result = arc.update(
            client,
            arc.Archive(db),
            days=days,
            delay=delay,
            progress=lambda m: click.echo(m, err=True),
        )
    _report_run(result)


@archive.command("export")
@db_option
@click.option("--out", type=click.Path(file_okay=False, path_type=Path), required=True)
def archive_export(db: Path, out: Path) -> None:
    """Write yearly CSV files and manifest.json for publishing."""
    from opet import archive as arc

    manifest = arc.export(arc.Archive(db), out)
    click.echo(f"Wrote {len(manifest['files'])} files to {out}")


@archive.command("verify")
@click.option(
    "--db",
    type=click.Path(dir_okay=False, exists=True, path_type=Path),
    default=None,
    help="SQLite file to check (default: the local archive from `opet data sync`).",
)
@click.option("--samples", type=int, default=25, show_default=True)
@click.option("--seed", type=int, default=None, help="Random seed, to repeat a run.")
@click.option(
    "--allow-incomplete",
    is_flag=True,
    help="Only warn about districts whose history is not complete yet.",
)
@_handle_errors
def archive_verify(db: Path | None, samples: int, seed: int | None, allow_incomplete: bool) -> None:
    """Check the archive and compare random samples with the live Opet API.

    Exits with status 1 if a problem is found.
    """
    from opet import archive as arc

    path = db or arc.default_path()
    if not path.exists():
        raise click.ClickException(f"No archive at {path}.")
    with OpetClient(archive=None) as client:
        result = arc.verify(
            client,
            arc.Archive(path),
            samples=samples,
            seed=seed,
            require_complete=not allow_incomplete,
            progress=lambda m: click.echo(m, err=True),
        )
    for line in result.passed:
        click.echo(f"OK    {line}")
    for line in result.warnings:
        click.echo(f"WARN  {line}")
    for line in result.problems:
        click.echo(f"FAIL  {line}")
    if not result.ok:
        sys.exit(1)


@archive.command("import")
@db_option
@click.option("--src", type=click.Path(file_okay=False, exists=True, path_type=Path), required=True)
def archive_import(db: Path, src: Path) -> None:
    """Rebuild a database from previously exported files."""
    from opet import archive as arc

    arc.import_dir(arc.Archive(db), src)
    _dump(arc.Archive(db).stats())


def _report_run(result: Any) -> None:
    click.echo(
        f"requests={result.requests} changes={result.changes} "
        f"districts={result.districts_done} finished={result.finished} errors={len(result.errors)} "
        f"needs_backfill={result.needs_backfill}"
    )
    for err in result.errors[:20]:
        click.echo(f"  {err}", err=True)


# ----------------------------------------------------------------------- legacy


@click.command(context_settings={"help_option_names": ["-h", "--help"]})
@click.option("--il", "province_id", metavar="PLATE_CODE", help="Plate code of the province.")
@click.option("--api", is_flag=True, help="Start the API server.")
def legacy_main(province_id: str | None, api: bool) -> None:
    """Deprecated: use the `opet` command instead (e.g. `opet prices 34 --json`)."""
    click.echo(
        "warning: `opet-cli` is deprecated and will be removed; use `opet prices PROVINCE --json` "
        "or `opet serve`.",
        err=True,
    )
    if api:
        serve.main(["--host", "0.0.0.0"])
        return
    if province_id is None:
        click.echo("use the --help command to see the available options", err=True)
        sys.exit(1)
    try:
        with OpetClient() as client:
            _dump(client.prices(province_id))
    except OpetError as exc:
        click.echo(f"Error: {exc}", err=True)
        sys.exit(1)


if __name__ == "__main__":
    main()
