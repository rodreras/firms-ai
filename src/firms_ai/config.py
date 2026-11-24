"""Runtime settings for FIRMS analytical tools."""

from collections.abc import Mapping
from dataclasses import dataclass
from math import isfinite
from os import environ

from .schemas import DEFAULT_MAX_DAYS


@dataclass(frozen=True)
class FirmsConfig:
    max_days: int = DEFAULT_MAX_DAYS
    catalog_ttl_seconds: float = 300.0

    def __post_init__(self) -> None:
        if type(self.max_days) is not int or self.max_days < 1:
            raise ValueError(f"FIRMS_MAX_DAYS received {self.max_days!r}, expected a positive integer")
        ttl = self.catalog_ttl_seconds
        if type(ttl) not in (int, float) or not isfinite(ttl) or ttl < 0:
            raise ValueError(f"FIRMS_CATALOG_TTL_SECONDS received {ttl!r}, expected a finite nonnegative number")

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "FirmsConfig":
        """Read settings from the process environment or an explicit mapping."""
        values = environ if env is None else env
        defaults = cls()
        max_days = values.get("FIRMS_MAX_DAYS", str(defaults.max_days))
        ttl = values.get("FIRMS_CATALOG_TTL_SECONDS", str(defaults.catalog_ttl_seconds))
        try:
            days_value = int(max_days)
        except ValueError as error:
            raise ValueError(f"FIRMS_MAX_DAYS received {max_days!r}, expected a positive integer") from error
        try:
            ttl_value = float(ttl)
        except ValueError as error:
            raise ValueError(f"FIRMS_CATALOG_TTL_SECONDS received {ttl!r}, expected a finite nonnegative number") from error
        return cls(max_days=days_value, catalog_ttl_seconds=ttl_value)
