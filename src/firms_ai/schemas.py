"""Provider-independent contracts for FIRMS analytical tools."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import InitVar, asdict, dataclass
from datetime import date, timedelta
from math import isfinite
from typing import TYPE_CHECKING, Literal

if TYPE_CHECKING:
    from .queries import DailyOccurrence

DEFAULT_MAX_DAYS = 366
FIRMS_PRODUCTS = frozenset(
    f"{sensor}_{version}"
    for sensor in ("MODIS", "VIIRS_SNPP", "VIIRS_NOAA20", "VIIRS_NOAA21")
    for version in ("NRT", "SP")
)
_REQUIRED_FIELDS = ("geography", "start", "end", "product")
_DAILY_FIELDS = frozenset((*_REQUIRED_FIELDS, "country"))

DailyStatus = Literal["success", "empty", "incomplete_coverage", "unavailable"]
ErrorStatus = Literal["invalid_request", "execution_failure"]


def validate_daily_scope(start: date, end: date, product: str, max_days: int) -> int:
    """Validate shared query limits and return the inclusive day count."""
    if type(start) is not date or type(end) is not date or start > end:
        raise ValueError(f"expected date bounds with start <= end, received {start!r} to {end!r}")
    days = (end - start).days + 1
    if type(max_days) is not int or max_days < 1:
        raise ValueError(f"expected max_days to be a positive integer, received {max_days!r}")
    if days > max_days:
        raise ValueError(f"received a {days}-day range, expected at most {max_days} inclusive days")
    if not isinstance(product, str) or product not in FIRMS_PRODUCTS:
        raise ValueError(f"unknown FIRMS product {product!r}, expected one of {sorted(FIRMS_PRODUCTS)}")
    return days


def _text(value: object, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field} received {value!r}, expected a non-empty string")
    return value.strip()


def _parse_date(value: object, field: str) -> date:
    if isinstance(value, str) and re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
        try:
            return date.fromisoformat(value)
        except ValueError:
            pass
    raise ValueError(f"{field} received {value!r}, expected a valid YYYY-MM-DD date")


@dataclass(frozen=True)
class DailyOccurrencesRequest:
    """One resolved-by-name-or-code geography and one FIRMS product over UTC dates."""

    geography: str
    start: date
    end: date
    product: str
    country: str | None = None
    max_days: InitVar[int] = DEFAULT_MAX_DAYS

    def __post_init__(self, max_days: int) -> None:
        object.__setattr__(self, "geography", _text(self.geography, "geography"))
        if self.country is not None:
            object.__setattr__(self, "country", _text(self.country, "country"))
        validate_daily_scope(self.start, self.end, self.product, max_days)

    @classmethod
    def from_dict(
        cls, arguments: Mapping[str, object], *, max_days: int = DEFAULT_MAX_DAYS
    ) -> DailyOccurrencesRequest:
        if not isinstance(arguments, Mapping):
            raise ValueError(f"received arguments of type {type(arguments).__name__}, expected a JSON object")
        unknown = arguments.keys() - _DAILY_FIELDS
        if unknown:
            raise ValueError(f"unknown daily occurrence arguments: {sorted(map(repr, unknown))}")
        missing = set(_REQUIRED_FIELDS) - arguments.keys()
        if missing:
            raise ValueError(f"missing required daily occurrence arguments: {sorted(missing)}")

        country = arguments.get("country")
        return cls(
            geography=_text(arguments["geography"], "geography"),
            start=_parse_date(arguments["start"], "start"),
            end=_parse_date(arguments["end"], "end"),
            product=_text(arguments["product"], "FIRMS product"),
            country=_text(country, "country") if country is not None else None,
            max_days=max_days,
        )

    @staticmethod
    def json_schema() -> dict[str, object]:
        return {
            "type": "object",
            "properties": {
                "geography": {"type": "string", "minLength": 1, "description": "Subdivision name or code."},
                "country": {"type": ["string", "null"], "minLength": 1, "description": "Country to disambiguate a name."},
                "start": {"type": "string", "format": "date", "description": "First UTC date, inclusive."},
                "end": {"type": "string", "format": "date", "description": "Last UTC date, inclusive."},
                "product": {"type": "string", "enum": sorted(FIRMS_PRODUCTS)},
            },
            "required": list(_REQUIRED_FIELDS),
            "additionalProperties": False,
        }

    def to_dict(self) -> dict[str, object]:
        return {**asdict(self), "start": self.start.isoformat(), "end": self.end.isoformat()}


@dataclass(frozen=True)
class DailyOccurrencesResult:
    """A complete daily series, including dates with unavailable coverage."""

    request: DailyOccurrencesRequest
    rows: tuple[DailyOccurrence, ...]

    def __post_init__(self) -> None:
        expected_days = (self.request.end - self.request.start).days + 1
        if len(self.rows) != expected_days:
            raise ValueError(f"received {len(self.rows)} daily rows, expected {expected_days}")
        for offset, row in enumerate(self.rows):
            expected = self.request.start + timedelta(days=offset)
            if row.day != expected:
                raise ValueError(f"received daily row date {row.day!r}, expected {expected}")
            if row.product != self.request.product:
                raise ValueError(f"received row product {row.product!r}, expected {self.request.product!r}")
            _validate_metrics(row)

    def to_dict(self) -> dict[str, object]:
        covered_days = sum(row.covered for row in self.rows)
        status: DailyStatus
        if covered_days == 0:
            status = "unavailable"
            warnings = ["No requested dates have published coverage for this product."]
        elif covered_days < len(self.rows):
            status = "incomplete_coverage"
            warnings = ["Some dates lack published coverage. Metrics for those dates are unknown."]
        else:
            status = "success" if any(row.detection_count for row in self.rows) else "empty"
            warnings = []
        return {
            "status": status,
            "scope": self.request.to_dict(),
            "coverage": {"covered_days": covered_days, "requested_days": len(self.rows)},
            "units": {"detection_count": "active-fire detections", "frp_count": "measurements", "frp": "MW"},
            "rows": [{**asdict(row), "day": row.day.isoformat()} for row in self.rows],
            "warnings": warnings,
        }


def _validate_metrics(row: DailyOccurrence) -> None:
    count, frp_count = row.detection_count, row.frp_count
    frp_values = (row.frp_sum_mw, row.frp_mean_mw, row.frp_max_mw)
    if type(row.covered) is not bool:
        raise ValueError(f"received coverage {row.covered!r} on {row.day}, expected a boolean")
    if not row.covered:
        if any(value is not None for value in (count, frp_count, *frp_values)):
            raise ValueError(f"received metrics for uncovered date {row.day}, expected nulls")
        return
    if type(count) is not int or count < 0:
        raise ValueError(f"received detection count {count!r} on {row.day}, expected a nonnegative integer")
    if type(frp_count) is not int or not 0 <= frp_count <= count:
        raise ValueError(f"received FRP count {frp_count!r} on {row.day}, expected an integer from 0 to {count}")
    if frp_count == 0 and any(value is not None for value in frp_values):
        raise ValueError(f"received FRP metrics {frp_values!r} on {row.day}, expected nulls without measurements")
    if frp_count > 0 and any(type(value) not in (int, float) or not isfinite(value) for value in frp_values):
        raise ValueError(f"received FRP metrics {frp_values!r} on {row.day}, expected finite measurements")


@dataclass(frozen=True)
class ToolErrorResult:
    status: ErrorStatus
    message: str

    def __post_init__(self) -> None:
        if self.status not in ("invalid_request", "execution_failure"):
            raise ValueError(f"received error status {self.status!r}, expected invalid_request or execution_failure")
        object.__setattr__(self, "message", _text(self.message, "message"))

    def to_dict(self) -> dict[str, str]:
        return {"status": self.status, "message": self.message}
