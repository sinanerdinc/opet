import datetime as dt
import json
from decimal import Decimal
from pathlib import Path

import httpx
import respx

from opet import OpetClient
from opet import archive as arc
from opet.models import District, PriceChange

KADIKOY = District(
    code="034009", name="KADIKÖY", province_code=34, province_name="İSTANBUL ANADOLU"
)


def _filled_archive(tmp_path: Path, client: OpetClient) -> arc.Archive:
    archive = arc.Archive(tmp_path / "producer.sqlite")
    archive.upsert_districts([KADIKOY])
    changes = client._run(
        client._upstream_history("034009", dt.date(2018, 1, 1), dt.date(2018, 12, 31))
    )
    archive.ingest("034009", changes, synced_until=dt.date(2018, 12, 31))
    return archive


def test_archive_answers_like_upstream(tmp_path, client):
    archive = _filled_archive(tmp_path, client)
    upstream = client.price_history("034009", "2018-01-01", "2018-12-31")
    with OpetClient(archive=archive) as local:
        stored = local.price_history("034009", "2018-01-01", "2018-12-31")
        on = local.prices_on("034009", "2018-01-05")
    assert stored.source == "archive"
    assert [c.model_dump() for c in stored.changes] == [c.model_dump() for c in upstream.changes]
    by_code = {p.product_code: p.amount for p in on.prices}
    assert by_code["A100"] == Decimal("5.59")
    assert "A128" not in by_code  # listed as 0.0 by Opet = not on sale


def test_queries_beyond_coverage_fall_back_to_upstream(tmp_path, client, fake_opet):
    archive = _filled_archive(tmp_path, client)
    fake_opet.archive_calls.clear()
    with OpetClient(archive=archive) as local:
        result = local.price_history("034009", "2018-06-01", "2019-01-10")
    assert result.source == "opet-api"
    assert fake_opet.archive_calls


def test_update_does_not_claim_coverage_over_a_gap(tmp_path, client):
    archive = arc.Archive(tmp_path / "a.sqlite")
    archive.upsert_districts([KADIKOY])
    arc.update(client, archive, days=7, delay=0)
    # Never backfilled: the mark must not move, otherwise old queries would
    # wrongly be answered from an incomplete archive.
    assert archive.synced_until("034009") is None


def test_export_and_sync_roundtrip(tmp_path, client):
    producer = _filled_archive(tmp_path, client)
    out = tmp_path / "out"
    manifest = arc.export(producer, out)
    assert set(manifest["files"]) == {"districts.csv.gz", "products.csv.gz", "prices-2018.csv.gz"}

    # Export is deterministic: unchanged data -> identical hashes.
    again = arc.export(producer, tmp_path / "out2")
    assert {k: v["sha256"] for k, v in again["files"].items()} == {
        k: v["sha256"] for k, v in manifest["files"].items()
    }

    def serve(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=(out / request.url.path.rsplit("/", 1)[1]).read_bytes())

    consumer = arc.Archive(tmp_path / "consumer.sqlite")
    with respx.mock(base_url="https://data.example") as router:
        route = router.get(path__regex=r"/.*").mock(side_effect=serve)
        first = arc.sync(consumer, base_url="https://data.example")
        calls_after_first = route.call_count
        second = arc.sync(consumer, base_url="https://data.example")

    assert len(first.downloaded) == 3
    assert second.downloaded == []
    assert route.call_count == calls_after_first + 1  # only manifest.json
    assert consumer.covers("034009", dt.date(2018, 1, 1), dt.date(2018, 12, 31))
    assert consumer.history("034009", dt.date(2018, 1, 1), dt.date(2018, 12, 31)) == (
        producer.history("034009", dt.date(2018, 1, 1), dt.date(2018, 12, 31))
    )


def test_import_dir_restores_database(tmp_path, client):
    producer = _filled_archive(tmp_path, client)
    arc.export(producer, tmp_path / "out")
    restored = arc.Archive(tmp_path / "restored.sqlite")
    arc.import_dir(restored, tmp_path / "out")
    assert restored.stats()["price_changes"] == producer.stats()["price_changes"]
    assert json.loads(restored.get_meta("manifest") or "{}")["format"] == arc.FORMAT_VERSION


def test_open_default_only_when_present(tmp_path, monkeypatch):
    monkeypatch.setenv("OPET_ARCHIVE_PATH", str(tmp_path / "x.sqlite"))
    assert arc.Archive.open_default() is None
    arc.Archive(tmp_path / "x.sqlite")
    assert arc.Archive.open_default() is not None


def test_ingest_is_idempotent_and_stores_only_real_changes(tmp_path, client):
    archive = _filled_archive(tmp_path, client)
    stored = archive.stats()["price_changes"]
    raw = client._run(
        client._upstream_history("034009", dt.date(2018, 1, 1), dt.date(2018, 12, 31))
    )
    assert stored < len(raw) / 2  # repeats of unchanged prices are not stored
    # Re-ingesting an overlapping window (as the daily update does) changes nothing.
    archive.ingest("034009", [c for c in raw if c.date >= dt.date(2018, 12, 1)])
    assert archive.stats()["price_changes"] == stored


def _verify_setup(tmp_path, client, monkeypatch):
    # Sample only early January 2018, where the fixture has data.
    monkeypatch.setattr(arc, "ARCHIVE_START", dt.date(2018, 1, 1))
    archive = arc.Archive(tmp_path / "v.sqlite")
    archive.upsert_districts(client.districts("34"))  # 41 districts, only Kadıköy filled
    changes = client._run(
        client._upstream_history("034009", dt.date(2018, 1, 1), dt.date(2018, 1, 10))
    )
    archive.ingest("034009", changes, synced_until=dt.date(2018, 1, 10))
    return archive


def test_verify_passes_and_reports_incomplete_districts(tmp_path, client, monkeypatch):
    archive = _verify_setup(tmp_path, client, monkeypatch)
    strict = arc.verify(client, archive, samples=5, seed=1, delay=0)
    assert not strict.ok
    assert any("incomplete" in p for p in strict.problems)

    lenient = arc.verify(client, archive, samples=5, seed=1, delay=0, require_complete=False)
    assert lenient.ok, lenient.problems
    assert any("samples match" in p for p in lenient.passed)
    assert any("incomplete" in w for w in lenient.warnings)


def test_verify_detects_a_wrong_price(tmp_path, client, monkeypatch):
    archive = _verify_setup(tmp_path, client, monkeypatch)
    with archive._connect() as conn:
        conn.execute(
            "UPDATE price_changes SET amount = '9.99' "
            "WHERE district_code = '034009' AND product_code = 'A100' AND date = '2018-01-01'"
        )
    result = arc.verify(client, archive, samples=3, seed=1, delay=0, require_complete=False)
    assert not result.ok
    assert any("A100" in p and "9.99" in p for p in result.problems)


def _serve_dir(out: Path):
    def serve(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=(out / request.url.path.rsplit("/", 1)[1]).read_bytes())

    return serve


def test_partial_sync_from_year_and_extend(tmp_path, client):
    producer = _filled_archive(tmp_path, client)
    old = PriceChange(
        date=dt.date(2016, 5, 1),
        product_code="A100",
        product_name="Kurşunsuz Benzin 95",
        amount=Decimal("4.50"),
    )
    producer.ingest("034009", [old])
    out = tmp_path / "out"
    arc.export(producer, out)

    consumer = arc.Archive(tmp_path / "consumer.sqlite")
    with respx.mock(base_url="https://data.example") as router:
        router.get(path__regex=r"/.*").mock(side_effect=_serve_dir(out))
        info = arc.describe_remote(arc.fetch_manifest("https://data.example"))
        partial = arc.sync(consumer, from_year=2018, base_url="https://data.example")
        assert "prices-2016.csv.gz" not in partial.downloaded
        assert consumer.from_year() == 2018
        assert consumer.covers("034009", dt.date(2018, 1, 1), dt.date(2018, 6, 1))
        assert not consumer.covers("034009", dt.date(2016, 1, 1), dt.date(2018, 6, 1))

        # A plain sync keeps the chosen scope ...
        assert arc.sync(consumer, base_url="https://data.example").downloaded == []
        assert consumer.from_year() == 2018
        # ... and an earlier year extends it.
        extended = arc.sync(consumer, from_year=2016, base_url="https://data.example")
        assert extended.downloaded == ["prices-2016.csv.gz"]
        assert consumer.from_year() == 2016

    assert info["years"] == "2016-2018"
    assert info["options"][0]["from_year"] == 2016


def test_client_falls_back_before_partial_coverage(tmp_path, client, fake_opet):
    archive = _filled_archive(tmp_path, client)
    archive.set_meta("from_year", "2018")
    with OpetClient(archive=archive) as local:
        assert local.price_history("034009", "2018-02-01", "2018-03-01").source == "archive"
        assert local.price_history("034009", "2017-12-01", "2018-03-01").source == "opet-api"
        # As-of lookups need the three years before the date.
        assert local.prices_on("034009", "2018-06-01").source == "opet-api"
