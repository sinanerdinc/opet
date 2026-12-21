"""Exceptions raised by the opet package."""

from __future__ import annotations


class OpetError(Exception):
    """Base class for every error raised by this package."""


class NotFoundError(OpetError):
    """The requested province, district or record does not exist."""


class ProvinceNotFoundError(NotFoundError):
    """No province matches the given plate code, Opet code or name."""


class DistrictNotFoundError(NotFoundError):
    """No district matches the given code or name."""


class UpstreamError(OpetError):
    """The Opet API could not be reached or returned an unexpected response."""

    def __init__(self, message: str, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code
