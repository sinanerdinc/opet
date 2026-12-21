"""Deprecated 0.1.x interface, kept for one release. Use :class:`opet.OpetClient`."""

from __future__ import annotations

import json
import warnings
from typing import Any

from opet.client import OpetClient


class OpetApiClient:
    """Deprecated wrapper around :class:`opet.OpetClient`.

    Unlike 0.1.x, :meth:`price` returns the prices of *all* districts of the
    province (0.1.x silently returned only the first district).
    """

    def __init__(self) -> None:
        warnings.warn(
            "opet.api.OpetApiClient is deprecated; use opet.OpetClient instead.",
            DeprecationWarning,
            stacklevel=2,
        )
        self._client = OpetClient()

    def get_last_update(self) -> dict[str, Any]:
        last = self._client.last_update()
        return {"lastUpdateDate": last.isoformat() if last else None}

    def get_provinces(self) -> list[dict[str, Any]]:
        return [{"code": str(p.code), "name": p.name} for p in self._client.provinces()]

    def price(self, province_id: str) -> str:
        report = self._client.prices(province_id)
        return json.dumps(report.model_dump(mode="json"), ensure_ascii=False, indent=2)
