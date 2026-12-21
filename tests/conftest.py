"""Shared fixtures. Responses in tests/fixtures/ were recorded from the real
Opet API (2026-12-22), so tests exercise the actual response shapes."""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx

from opet.client import BASE_URL, OpetClient

FIXTURES = Path(__file__).parent / "fixtures"


def load(name: str) -> Any:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


class FakeOpet:
    """Routes requests to recorded fixtures and records archive queries."""

    def __init__(self) -> None:
        self.archive_calls: list[dict[str, str]] = []
        self.archive_data = load("archive_034009_2018.json")

    def prices(self, request: httpx.Request) -> httpx.Response:
        code = request.url.params["ProvinceCode"]
        path = FIXTURES / f"prices_{code}.json"
        if not path.exists():
            return httpx.Response(200, json=[])
        return httpx.Response(200, json=load(path.name))

    def archive(self, request: httpx.Request) -> httpx.Response:
        params = dict(request.url.params)
        self.archive_calls.append(params)
        start, end = params["StartDate"], params["EndDate"]
        if params["DistrictCode"] != "034009":
            return httpx.Response(404, json={"errorMessage": "Kayıt bulunamadı."})
        days = [d for d in self.archive_data if start <= d["day"][:10] <= end]
        if not days:
            return httpx.Response(404, json={"errorMessage": "Kayıt bulunamadı."})
        return httpx.Response(200, json=days)


@pytest.fixture
def fake_opet() -> Iterator[FakeOpet]:
    fake = FakeOpet()
    with respx.mock(base_url=BASE_URL, assert_all_called=False) as router:
        router.get("/provinces").respond(200, json=load("provinces.json"))
        router.get("/lastupdate").respond(200, json=load("lastupdate.json"))
        router.get("/prices").mock(side_effect=fake.prices)
        router.get("/prices/archive").mock(side_effect=fake.archive)
        fake.router = router  # type: ignore[attr-defined]
        yield fake


@pytest.fixture
def client(fake_opet: FakeOpet) -> Iterator[OpetClient]:
    with OpetClient(archive=None) as c:
        yield c


@pytest.fixture(autouse=True)
def _isolated_archive(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Never touch the developer's real archive."""
    monkeypatch.setenv("OPET_ARCHIVE_PATH", str(tmp_path / "user-archive.sqlite"))


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"
