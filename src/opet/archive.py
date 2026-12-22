"""Local SQLite archive of historical prices.

Three roles share this module:

* **Producer** (maintainer / GitHub Actions): :func:`backfill` downloads the
  full history from Opet once, :func:`update` adds recent changes daily and
  :func:`export` writes yearly ``prices-YYYY.csv.gz`` files plus a
  ``manifest.json``.
* **Distribution**: the exported files are attached to the ``data-latest``
  GitHub release. Past years never change, so only the current year's file and
  the small ``districts``/``products`` files are re-uploaded each day.
* **Consumer** (package users): :func:`sync` downloads only the files whose hash
  changed into the user data directory. :class:`~opet.client.OpetClient` then
  answers historical queries from this archive and falls back to the Opet API
  for anything the archive does not cover yet.

The data is never shipped inside the Python package itself.
"""

from __future__ import annotations

import contextlib
import csv
import datetime as dt
import gzip
import hashlib
import io
import json
import os
import random
import sqlite3
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
from platformdirs import user_data_path

from opet.client import (
    _MAX_RANGE,
    ARCHIVE_START,
    OpetClient,
    _date_chunks,
    mark_discontinued,
)
from opet.models import District, PriceChange

DATA_URL = "https://github.com/sinanerdinc/opet/releases/download/data-latest"
FORMAT_VERSION = 1

_SCHEMA = """
CREATE TABLE IF NOT EXISTS districts (
    code TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    province_code INTEGER NOT NULL,
    province_name TEXT NOT NULL,
    synced_until TEXT
);
CREATE TABLE IF NOT EXISTS products (
    code TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    short_name TEXT
);
CREATE TABLE IF NOT EXISTS price_changes (
    district_code TEXT NOT NULL,
    product_code TEXT NOT NULL,
    date TEXT NOT NULL,
    amount TEXT,
    PRIMARY KEY (district_code, product_code, date)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""

Progress = Callable[[str], None]


def default_path() -> Path:
    """``$OPET_ARCHIVE_PATH`` or ``<user data dir>/opet/archive.sqlite``."""
    env = os.environ.get("OPET_ARCHIVE_PATH")
    if env:
        return Path(env).expanduser()
    return user_data_path("opet", appauthor=False) / "archive.sqlite"


class Archive:
    """A SQLite price archive. Every call opens its own short-lived connection,
    so one instance can be shared between threads."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as conn:
            conn.executescript(_SCHEMA)

    @classmethod
    def open_default(cls) -> Archive | None:
        """The default archive if it has been created (e.g. by ``opet data sync``)."""
        path = default_path()
        return cls(path) if path.exists() else None

    @contextlib.contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.path)
        conn.row_factory = sqlite3.Row
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    # ------------------------------------------------------------------ queries

    def district(self, code: str) -> District | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM districts WHERE code = ?", (code,)).fetchone()
        return _district(row) if row else None

    def districts(self) -> list[District]:
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM districts ORDER BY province_code, name").fetchall()
        return [_district(r) for r in rows]

    def synced_until(self, code: str) -> dt.date | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT synced_until FROM districts WHERE code = ?", (code,)
            ).fetchone()
        return dt.date.fromisoformat(row[0]) if row and row[0] else None

    def from_year(self) -> int | None:
        """First year downloaded by a partial ``sync``; ``None`` = full history."""
        value = self.get_meta("from_year")
        return int(value) if value else None

    def coverage_start(self) -> dt.date:
        year = self.from_year()
        return dt.date(year, 1, 1) if year else ARCHIVE_START

    def covers(self, code: str, start: dt.date, end: dt.date) -> bool:
        """True if the archive has the complete history of ``code`` from
        ``start`` to ``end``."""
        if self.from_year() and start < self.coverage_start():
            return False
        until = self.synced_until(code)
        return until is not None and until >= end

    def history(self, code: str, start: dt.date, end: dt.date) -> list[PriceChange]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT c.date, c.product_code, c.amount, p.name, p.short_name
                FROM price_changes c LEFT JOIN products p ON p.code = c.product_code
                WHERE c.district_code = ? AND c.date BETWEEN ? AND ?
                ORDER BY c.date, c.product_code
                """,
                (code, start.isoformat(), end.isoformat()),
            ).fetchall()
        return [_change(r) for r in rows]

    def prices_on(self, code: str, on: dt.date) -> list[PriceChange]:
        # SQLite returns the bare columns of the row that holds MAX(date).
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT MAX(c.date) AS date, c.product_code, c.amount, p.name, p.short_name
                FROM price_changes c LEFT JOIN products p ON p.code = c.product_code
                WHERE c.district_code = ? AND c.date <= ?
                GROUP BY c.product_code
                ORDER BY c.product_code
                """,
                (code, on.isoformat()),
            ).fetchall()
        return [_change(r) for r in rows]

    def stats(self) -> dict[str, Any]:
        with self._connect() as conn:
            districts, complete = conn.execute(
                "SELECT COUNT(*), COUNT(synced_until) FROM districts"
            ).fetchone()
            changes, first, last = conn.execute(
                "SELECT COUNT(*), MIN(date), MAX(date) FROM price_changes"
            ).fetchone()
            synced = conn.execute("SELECT MIN(synced_until) FROM districts").fetchone()[0]
        return {
            "path": str(self.path),
            "size_mb": round(self.path.stat().st_size / 1e6, 1),
            "coverage_start": self.coverage_start().isoformat(),
            "districts": districts,
            "districts_with_history": complete,
            "price_changes": changes,
            "first_date": first,
            "last_date": last,
            "synced_until": synced,
        }

    # ------------------------------------------------------------------ writes

    def upsert_districts(self, districts: list[District]) -> None:
        with self._connect() as conn:
            conn.executemany(
                """
                INSERT INTO districts (code, name, province_code, province_name)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(code) DO UPDATE SET
                    name = excluded.name,
                    province_code = excluded.province_code,
                    province_name = excluded.province_name
                """,
                [(d.code, d.name, d.province_code, d.province_name) for d in districts],
            )

    def ingest(
        self, code: str, changes: list[PriceChange], synced_until: dt.date | None = None
    ) -> None:
        """Store changes for one district (idempotent) and optionally advance its sync mark."""
        with self._connect() as conn:
            conn.executemany(
                """
                INSERT INTO products (code, name, short_name) VALUES (?, ?, ?)
                ON CONFLICT(code) DO UPDATE SET
                    name = excluded.name,
                    short_name = COALESCE(excluded.short_name, products.short_name)
                """,
                [(c.product_code, c.product_name, c.short_name) for c in changes],
            )
            conn.executemany(
                "INSERT OR REPLACE INTO price_changes VALUES (?, ?, ?, ?)",
                [
                    (code, c.product_code, c.date.isoformat(), _dec(c.amount))
                    for c in _real_changes(conn, code, changes)
                ],
            )
            if synced_until is not None:
                conn.execute(
                    "UPDATE districts SET synced_until = ? WHERE code = ?",
                    (synced_until.isoformat(), code),
                )

    def get_meta(self, key: str) -> str | None:
        with self._connect() as conn:
            row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return row[0] if row else None

    def set_meta(self, key: str, value: str) -> None:
        with self._connect() as conn:
            conn.execute("INSERT OR REPLACE INTO meta VALUES (?, ?)", (key, value))


def _real_changes(
    conn: sqlite3.Connection, code: str, changes: list[PriceChange]
) -> list[PriceChange]:
    """Keep only entries whose amount differs from the product's previous price.

    Opet lists every product on any day a single price changed; storing those
    repeats would multiply the archive size without adding information (an
    as-of lookup returns the same result).
    """
    previous: dict[str, str | None] = {}
    kept = []
    for c in sorted(changes, key=lambda c: (c.date, c.product_code)):
        if c.product_code not in previous:
            row = conn.execute(
                "SELECT amount FROM price_changes WHERE district_code = ? AND product_code = ? "
                "AND date < ? ORDER BY date DESC LIMIT 1",
                (code, c.product_code, c.date.isoformat()),
            ).fetchone()
            previous[c.product_code] = row[0] if row else "<none>"
        amount = _dec(c.amount)
        if previous[c.product_code] == amount:
            continue
        previous[c.product_code] = amount
        kept.append(c)
    return kept


def _dec(amount: Decimal | None) -> str | None:
    return None if amount is None else str(amount)


def _district(row: sqlite3.Row) -> District:
    return District(
        code=row["code"],
        name=row["name"],
        province_code=row["province_code"],
        province_name=row["province_name"],
    )


def _change(row: sqlite3.Row) -> PriceChange:
    return PriceChange(
        date=dt.date.fromisoformat(row["date"]),
        product_code=row["product_code"],
        product_name=row["name"] or row["product_code"],
        short_name=row["short_name"],
        amount=Decimal(row["amount"]) if row["amount"] is not None else None,
    )


# ====================================================================== producer


def _yesterday() -> dt.date:
    return dt.date.today() - dt.timedelta(days=1)


def refresh_districts(client: OpetClient, archive: Archive) -> list[District]:
    """Fetch the current list of districts of every province from Opet."""
    districts: dict[str, District] = {}
    for province in client.provinces():
        for d in client.districts(province.code):
            districts.setdefault(d.code, d)  # a few districts are listed twice
    archive.upsert_districts(list(districts.values()))
    return list(districts.values())


@dataclass
class RunResult:
    requests: int = 0
    changes: int = 0
    districts_done: int = 0
    finished: bool = True
    #: Districts whose history has a gap (never backfilled or missed runs).
    needs_backfill: int = 0
    errors: list[str] = field(default_factory=list)


def backfill(
    client: OpetClient,
    archive: Archive,
    *,
    since: dt.date = ARCHIVE_START,
    until: dt.date | None = None,
    delay: float = 0.5,
    max_minutes: float | None = None,
    province_codes: set[int] | None = None,
    progress: Progress | None = None,
) -> RunResult:
    """Download the full history of every district (or only those of
    ``province_codes``). Resumable: each district continues from its
    ``synced_until`` mark, and ``max_minutes`` stops the run cleanly so it can
    be continued later."""
    until = until or _yesterday()
    deadline = time.monotonic() + max_minutes * 60 if max_minutes else None
    result = RunResult()
    districts = refresh_districts(client, archive)
    if province_codes:
        districts = [d for d in districts if d.province_code in province_codes]
    for index, d in enumerate(districts, 1):
        synced = archive.synced_until(d.code)
        start = synced + dt.timedelta(days=1) if synced else since
        active: dict[str, PriceChange] | None = None  # products listed on the last day seen
        for chunk_start, chunk_end in _date_chunks(start, until):
            if deadline and time.monotonic() > deadline:
                result.finished = False
                return result
            try:
                raw = client._run(client._upstream_raw(d.code, chunk_start, chunk_end))
                changes, active = mark_discontinued(raw, active)
            except Exception as exc:  # keep going; the district resumes next run
                result.errors.append(f"{d.code} {chunk_start}..{chunk_end}: {exc}")
                result.finished = False
                break
            archive.ingest(d.code, changes, synced_until=chunk_end)
            result.requests += 1
            result.changes += len(changes)
            if delay:
                time.sleep(delay)
        result.districts_done += 1
        if progress:
            progress(f"[{index}/{len(districts)}] {d.code} {d.name}: synced")
    return result


def update(
    client: OpetClient,
    archive: Archive,
    *,
    days: int = 7,
    delay: float = 0.2,
    progress: Progress | None = None,
) -> RunResult:
    """Fetch the last ``days`` days for every district. The overlapping window
    makes missed runs and late corrections harmless."""
    end = _yesterday()
    start = end - dt.timedelta(days=days - 1)
    result = RunResult()
    for index, d in enumerate(refresh_districts(client, archive), 1):
        try:
            changes = client._run(client._upstream_history(d.code, start, dt.date.today()))
        except Exception as exc:
            result.errors.append(f"{d.code}: {exc}")
            result.finished = False
            continue
        synced = archive.synced_until(d.code)
        # Only advance the mark if there is no gap; otherwise backfill must run first.
        contiguous = synced is not None and synced >= start - dt.timedelta(days=1)
        archive.ingest(d.code, changes, synced_until=end if contiguous else None)
        if not contiguous:
            result.needs_backfill += 1
        result.requests += 1
        result.changes += len(changes)
        result.districts_done += 1
        if progress and index % 50 == 0:
            progress(f"[{index}] updated")
        if delay:
            time.sleep(delay)
    return result


@dataclass
class VerifyResult:
    passed: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.problems


def verify(
    client: OpetClient,
    archive: Archive,
    *,
    samples: int = 25,
    seed: int | None = None,
    require_complete: bool = True,
    delay: float = 0.2,
    progress: Progress | None = None,
) -> VerifyResult:
    """Check the archive's structure and compare random samples with the live
    Opet API. ``client`` must not use an archive itself (``archive=None``)."""
    if client.archive is not None:
        raise ValueError("verify needs a client without an archive (archive=None)")
    result = VerifyResult()
    rng = random.Random(seed)
    say = progress or (lambda _: None)

    # 1. Every district Opet lists today exists in the archive.
    say("comparing the district list with Opet")
    current = {}
    for province in client.provinces():
        for d in client.districts(province.code):
            current[d.code] = d
    stored = {d.code: d for d in archive.districts()}
    missing = sorted(set(current) - set(stored))
    if missing:
        result.problems.append(f"{len(missing)} current districts missing: {missing[:10]}")
    else:
        result.passed.append(f"all {len(current)} current districts are in the archive")

    # 2. Completeness: every district has history up to (nearly) the same date.
    marks = {code: archive.synced_until(code) for code in stored}
    complete = {c: m for c, m in marks.items() if m is not None}
    latest = max(complete.values()) if complete else None
    lagging = sorted(c for c, m in marks.items() if m is None or (latest and (latest - m).days > 3))
    if latest is None:
        result.problems.append("no district has any history yet (run backfill)")
        return result
    message = f"{len(lagging)} of {len(marks)} districts have incomplete history: {lagging[:10]}"
    if lagging:
        (result.problems if require_complete else result.warnings).append(message)
    else:
        result.passed.append(f"all {len(marks)} districts synced until {latest}")
    if (dt.date.today() - latest).days > 3:
        result.warnings.append(f"archive ends {latest}, more than 3 days ago")

    # 3. Every year since the archive starts has data.
    with archive._connect() as conn:
        years = {
            int(r[0]): r[1]
            for r in conn.execute(
                "SELECT substr(date, 1, 4), COUNT(*) FROM price_changes GROUP BY 1"
            )
        }
    empty = [y for y in range(ARCHIVE_START.year, latest.year + 1) if not years.get(y)]
    if empty:
        result.problems.append(f"years without any data: {empty}")
    else:
        result.passed.append(
            f"every year {ARCHIVE_START.year}-{latest.year} has data "
            f"({sum(years.values())} price changes)"
        )

    # 4. Random samples: the archive-backed client answers exactly like the live API.
    candidates = sorted(c for c in complete if c not in lagging)
    mismatches = 0
    local_client = OpetClient(archive=archive, cache=False)
    try:
        for i in range(samples if candidates else 0):
            code = rng.choice(candidates)
            mark = complete[code]
            on = ARCHIVE_START + dt.timedelta(days=rng.randint(0, (mark - ARCHIVE_START).days))
            start = max(ARCHIVE_START, on - dt.timedelta(days=rng.randint(30, 365)))
            say(f"[{i + 1}/{samples}] {code}: prices on {on}, history {start}..{on}")

            live_on = _key(client.prices_on(code, on).prices)
            local_on = _key(local_client.prices_on(code, on).prices)
            # The live lookup only sees three years back: a price unchanged for
            # longer is missing there or dated at the window start. Skip those.
            window_start = on - _MAX_RANGE
            old = {code for d, code, _ in local_on if d < window_start}
            live_on = [x for x in live_on if x[1] not in old]
            local_on = [x for x in local_on if x[1] not in old]
            if live_on != local_on:
                mismatches += 1
                result.problems.append(
                    f"{code} on {on}: live {_diff(live_on, local_on)} "
                    f"archive {_diff(local_on, live_on)}"
                )
            live_hist = _key(client.price_history(code, start, on).changes)
            local_hist = _key(local_client.price_history(code, start, on).changes)
            if live_hist != local_hist:
                mismatches += 1
                result.problems.append(
                    f"{code} history {start}..{on}: live {_diff(live_hist, local_hist)} "
                    f"archive {_diff(local_hist, live_hist)}"
                )
            if delay:
                time.sleep(delay)
    finally:
        local_client.close()
    if samples and candidates and not mismatches:
        result.passed.append(f"{samples} random samples match the live Opet API")
    return result


def _key(changes: list[PriceChange]) -> list[tuple[dt.date, str, Decimal | None]]:
    # Product names are not compared: the archive keeps the latest name per code.
    return sorted((c.date, c.product_code, c.amount) for c in changes)


def _diff(a: list[Any], b: list[Any]) -> list[Any]:
    return [x for x in a if x not in b][:5]


def _gzip_csv(header: list[str], rows: list[tuple[Any, ...]]) -> bytes:
    text = io.StringIO()
    writer = csv.writer(text, lineterminator="\n")
    writer.writerow(header)
    writer.writerows(rows)
    # mtime=0 keeps the output byte-identical for identical data, so unchanged
    # years keep the same hash and are not downloaded again.
    return gzip.compress(text.getvalue().encode("utf-8"), mtime=0)


def export(archive: Archive, out_dir: str | Path) -> dict[str, Any]:
    """Write the distributable files and ``manifest.json`` into ``out_dir``."""
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    files: dict[str, bytes] = {}
    rows_count: dict[str, int] = {}
    with archive._connect() as conn:
        districts = conn.execute(
            "SELECT code, name, province_code, province_name, synced_until "
            "FROM districts ORDER BY code"
        ).fetchall()
        products = conn.execute(
            "SELECT code, name, short_name FROM products ORDER BY code"
        ).fetchall()
        years = [
            r[0]
            for r in conn.execute(
                "SELECT DISTINCT substr(date, 1, 4) FROM price_changes ORDER BY 1"
            )
        ]
        files["districts.csv.gz"] = _gzip_csv(
            ["code", "name", "province_code", "province_name", "synced_until"],
            [tuple(r) for r in districts],
        )
        rows_count["districts.csv.gz"] = len(districts)
        files["products.csv.gz"] = _gzip_csv(
            ["code", "name", "short_name"], [tuple(r) for r in products]
        )
        rows_count["products.csv.gz"] = len(products)
        for year in years:
            rows = conn.execute(
                "SELECT district_code, product_code, date, amount FROM price_changes "
                "WHERE date LIKE ? ORDER BY district_code, product_code, date",
                (f"{year}-%",),
            ).fetchall()
            name = f"prices-{year}.csv.gz"
            files[name] = _gzip_csv(
                ["district_code", "product_code", "date", "amount"], [tuple(r) for r in rows]
            )
            rows_count[name] = len(rows)
    manifest: dict[str, Any] = {
        "format": FORMAT_VERSION,
        "generated_at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
        "files": {},
    }
    for name, data in files.items():
        (out / name).write_bytes(data)
        manifest["files"][name] = {
            "sha256": hashlib.sha256(data).hexdigest(),
            "size": len(data),
            "rows": rows_count[name],
        }
    (out / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    return manifest


def import_dir(archive: Archive, source: str | Path) -> dict[str, Any]:
    """Load an exported directory into ``archive`` (used to restore the producer DB)."""
    src = Path(source)
    manifest: dict[str, Any] = json.loads((src / "manifest.json").read_text(encoding="utf-8"))
    for name in _ordered(manifest["files"]):
        _import_file(archive, name, (src / name).read_bytes())
    archive.set_meta("manifest", json.dumps(manifest))
    return manifest


# ====================================================================== consumer


def _ordered(names: Any) -> list[str]:
    # districts.csv carries each district's ``synced_until`` mark, i.e. it
    # "commits" the coverage. Import it last so an interrupted sync never claims
    # coverage for prices that were not imported.
    rank = {"products.csv.gz": 1, "districts.csv.gz": 2}
    return sorted(names, key=lambda n: (rank.get(n, 0), n))


def _read_csv(data: bytes) -> list[dict[str, str]]:
    return list(csv.DictReader(io.StringIO(gzip.decompress(data).decode("utf-8"))))


def _import_file(archive: Archive, name: str, data: bytes) -> None:
    rows = _read_csv(data)
    with archive._connect() as conn:
        conn.execute("PRAGMA synchronous = OFF")  # bulk import; checksummed source
        if name == "districts.csv.gz":
            conn.execute("DELETE FROM districts")
            conn.executemany(
                "INSERT INTO districts VALUES (?, ?, ?, ?, ?)",
                [
                    (
                        r["code"],
                        r["name"],
                        int(r["province_code"]),
                        r["province_name"],
                        r["synced_until"] or None,
                    )
                    for r in rows
                ],
            )
        elif name == "products.csv.gz":
            conn.execute("DELETE FROM products")
            conn.executemany(
                "INSERT INTO products VALUES (?, ?, ?)",
                [(r["code"], r["name"], r["short_name"] or None) for r in rows],
            )
        elif name.startswith("prices-"):
            year = name.removeprefix("prices-").removesuffix(".csv.gz")
            conn.execute("DELETE FROM price_changes WHERE date LIKE ?", (f"{year}-%",))
            conn.executemany(
                "INSERT OR REPLACE INTO price_changes VALUES (?, ?, ?, ?)",
                [
                    (r["district_code"], r["product_code"], r["date"], r["amount"] or None)
                    for r in rows
                ],
            )


@dataclass
class SyncResult:
    downloaded: list[str]
    unchanged: int
    from_year: int | None
    manifest: dict[str, Any]


def _year_of(name: str) -> int | None:
    if name.startswith("prices-"):
        return int(name.removeprefix("prices-").removesuffix(".csv.gz"))
    return None


def fetch_manifest(base_url: str = DATA_URL, http: httpx.Client | None = None) -> dict[str, Any]:
    """The published manifest: which files exist, their size and row count."""
    own = http is None
    http = http or httpx.Client(timeout=60.0, follow_redirects=True)
    try:
        response = http.get(f"{base_url}/manifest.json")
        response.raise_for_status()
        manifest: dict[str, Any] = response.json()
    finally:
        if own:
            http.close()
    if manifest.get("format") != FORMAT_VERSION:
        raise RuntimeError(
            f"Unsupported archive format {manifest.get('format')}; upgrade the opet package."
        )
    return manifest


#: Measured: the SQLite archive is ~11x the size of the compressed download.
DISK_FACTOR = 11


def describe_remote(manifest: dict[str, Any]) -> dict[str, Any]:
    """Summary used to let users choose how much history to download."""
    years = {
        y: info for name, info in manifest["files"].items() if (y := _year_of(name)) is not None
    }
    base = sum(i["size"] for n, i in manifest["files"].items() if _year_of(n) is None)
    first, last = min(years), max(years)

    def option(from_year: int) -> dict[str, Any]:
        size = base + sum(i["size"] for y, i in years.items() if y >= from_year)
        return {
            "from_year": from_year,
            "download_mb": round(size / 1e6, 1),
            "approx_disk_mb": round(size * DISK_FACTOR / 1e6),
        }

    return {
        "first_date": ARCHIVE_START.isoformat(),
        "years": f"{first}-{last}",
        "generated_at": manifest.get("generated_at"),
        "options": [
            option(y) for y in sorted({first, *range(last - 15, last + 1, 5)}) if y >= first
        ],
    }


def sync(
    archive: Archive | None = None,
    *,
    from_year: int | None = None,
    base_url: str = DATA_URL,
    http: httpx.Client | None = None,
    progress: Progress | None = None,
) -> SyncResult:
    """Bring the local archive up to date with the published data files.

    ``from_year`` limits the download to that year and later. Without it the
    current scope is kept (the full history for a new archive); a smaller
    ``from_year`` than before extends the archive further back. Only files
    whose SHA-256 differs from the last sync are downloaded.
    """
    archive = archive or Archive(default_path())
    own_client = http is None
    http = http or httpx.Client(timeout=120.0, follow_redirects=True)
    try:
        remote = fetch_manifest(base_url, http)
        local_raw = archive.get_meta("manifest")
        local_files: dict[str, Any] = json.loads(local_raw)["files"] if local_raw else {}

        current = archive.from_year()
        if local_raw is None:  # new archive
            target = from_year
        elif from_year is None:  # keep the current scope
            target = current
        else:
            target = None if current is None else min(current, from_year)
        if target is not None and target <= ARCHIVE_START.year:
            target = None

        wanted = [
            name
            for name in _ordered(remote["files"])
            if target is None or (_year_of(name) or target) >= target
        ]
        downloaded: list[str] = []
        for name in wanted:
            info = remote["files"][name]
            if local_files.get(name, {}).get("sha256") == info["sha256"]:
                continue
            if progress:
                progress(f"downloading {name} ({info['size'] / 1024:.0f} KiB)")
            file_response = http.get(f"{base_url}/{name}")
            file_response.raise_for_status()
            data = file_response.content
            if hashlib.sha256(data).hexdigest() != info["sha256"]:
                raise RuntimeError(f"Checksum mismatch for {name}")
            if name == "districts.csv.gz":
                # Commit the new scope together with the coverage marks.
                archive.set_meta("from_year", str(target) if target else "")
            _import_file(archive, name, data)
            downloaded.append(name)
            # Record progress per file so an interrupted sync resumes.
            local_files[name] = info
            archive.set_meta("manifest", json.dumps({**remote, "files": local_files}))
        archive.set_meta("from_year", str(target) if target else "")
        return SyncResult(
            downloaded=downloaded,
            unchanged=len(wanted) - len(downloaded),
            from_year=target,
            manifest=remote,
        )
    finally:
        if own_client:
            http.close()
