import datetime as dt
import itertools
from decimal import Decimal

import httpx
import pytest
import respx

from opet import AsyncOpetClient, OpetClient
from opet.client import BASE_URL, _date_chunks
from opet.errors import DistrictNotFoundError, ProvinceNotFoundError, UpstreamError


def test_constructor_does_not_touch_network():
    with respx.mock(assert_all_mocked=True) as router:
        OpetClient(archive=None).close()
        assert router.calls.call_count == 0


def test_plate_34_returns_every_district_of_both_sides(client):
    report = client.prices("34")
    provinces = {d.district.province_code for d in report.districts}
    assert provinces == {34, 934}
    assert len(report.districts) == 15 + 26
    names = {d.district.name for d in report.districts}
    # 0.1.x only returned the first district (ADALAR).
    assert {"ADALAR", "KADIKÖY", "BAKIRKÖY"} <= names
    assert report.last_update == dt.date(2026, 12, 22)


def test_prices_for_one_district_and_product(client):
    report = client.prices("34", district="kadıköy", product="benzin")
    assert len(report.districts) == 1
    prices = report.districts[0].prices
    assert [p.product_code for p in prices] == ["A100"]
    assert isinstance(prices[0].amount, Decimal)


def test_european_side_by_opet_code(client):
    report = client.prices("934")
    assert len(report.districts) == 26


def test_unknown_province(client):
    with pytest.raises(ProvinceNotFoundError):
        client.prices("99")


def test_unknown_district(client):
    with pytest.raises(DistrictNotFoundError):
        client.prices("34", district="ankara")


def test_upstream_error_is_reported():
    with respx.mock(base_url=BASE_URL) as router:
        router.get("/provinces").respond(500, text="boom")
        with OpetClient(archive=None) as c, pytest.raises(UpstreamError) as exc:
            c.provinces()
    assert exc.value.status_code == 500


def test_network_error_is_reported():
    with respx.mock(base_url=BASE_URL) as router:
        router.get("/provinces").mock(side_effect=httpx.ConnectError("down"))
        with OpetClient(archive=None, retries=0) as c, pytest.raises(UpstreamError):
            c.provinces()


def test_responses_are_cached(client, fake_opet):
    client.provinces()
    client.provinces()
    assert (
        sum(1 for call in fake_opet.router.calls if call.request.url.path.endswith("/provinces"))
        == 1
    )


def test_date_chunks_respect_three_year_limit():
    chunks = _date_chunks(dt.date(2005, 9, 1), dt.date(2026, 12, 22))
    assert chunks[0][0] == dt.date(2005, 9, 1)
    assert chunks[-1][1] == dt.date(2026, 12, 22)
    for (s, e), (next_s, _) in itertools.pairwise(chunks):
        assert (e - s).days < 3 * 365
        assert next_s == e + dt.timedelta(days=1)


def test_history_kadikoy_2018(client, fake_opet):
    history = client.price_history("KADIKÖY", "2018-01-01", "2018-12-31", province="34")
    assert history.district.code == "034009"
    assert history.source == "opet-api"
    benzin = [c for c in history.changes if c.product_code == "A100"]
    assert benzin[0].date == dt.date(2018, 1, 1)
    assert benzin[0].amount == Decimal("5.59")
    # Only real changes: consecutive entries always differ.
    assert all(a.amount != b.amount for a, b in itertools.pairwise(benzin))


def test_history_with_district_code_only(client):
    history = client.price_history("034009", "2018-01-01", "2018-01-31", product="A100")
    assert history.district.name == "KADIKÖY"
    assert {c.product_code for c in history.changes} == {"A100"}


def test_district_name_without_province_is_rejected(client):
    with pytest.raises(DistrictNotFoundError, match="province"):
        client.price_history("KADIKÖY", "2018-01-01")


def test_long_history_is_split_into_requests(client, fake_opet):
    client.price_history("034009", "2010-01-01", "2018-12-31")
    ranges = [(c["StartDate"], c["EndDate"]) for c in fake_opet.archive_calls]
    assert len(ranges) == 4
    # Starts 180 days early so the first entry of the range is a real change.
    assert ranges[0][0] == "2009-07-05" and ranges[-1][1] == "2018-12-31"


def test_prices_on_date(client):
    snapshot = client.prices_on("034009", "2018-01-05")
    by_code = {p.product_code: p for p in snapshot.prices}
    assert by_code["A100"].amount == Decimal("5.59")
    assert by_code["A100"].date == dt.date(2018, 1, 1)
    # 0.0 upstream means "not sold": such products are not listed.
    assert "A128" not in by_code


def test_prices_on_date_json_amount_is_number(client):
    snapshot = client.prices_on("034009", "2018-01-05", product="A100")
    assert snapshot.model_dump(mode="json")["prices"][0]["amount"] == 5.59


@pytest.mark.anyio
async def test_async_client_matches_sync(fake_opet):
    async with AsyncOpetClient(archive=None) as c:
        report = await c.prices("34", district="KADIKÖY")
        snapshot = await c.prices_on("034009", dt.date(2018, 1, 5), product="A100")
    assert report.districts[0].district.code == "034009"
    assert snapshot.prices[0].amount == Decimal("5.59")


def test_discontinued_products_get_a_null_price():
    from opet.client import mark_discontinued
    from opet.models import PriceChange

    def pc(day, code, amount):
        return PriceChange(
            date=dt.date(2005, 12, day), product_code=code, product_name=code, amount=amount
        )

    raw = [pc(1, "A100", Decimal(2)), pc(1, "A101", Decimal(3)), pc(31, "A100", Decimal(2))]
    marked, active = mark_discontinued(raw)
    assert [(c.date.day, c.product_code, c.amount) for c in marked] == [
        (1, "A100", Decimal(2)),
        (1, "A101", Decimal(3)),
        (31, "A101", None),
        (31, "A100", Decimal(2)),
    ]
    assert set(active) == {"A100"}
    # The carried-over set detects a disappearance at a batch boundary.
    later, _ = mark_discontinued([pc(20, "A105", Decimal(4))], active)
    assert [(c.product_code, c.amount) for c in later] == [("A100", None), ("A105", Decimal(4))]
