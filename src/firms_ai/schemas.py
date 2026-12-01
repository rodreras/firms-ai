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


FIRMS_SATELLITES = tuple(sorted({product.rsplit("_", 1)[0] for product in FIRMS_PRODUCTS}))
FIRMS_MODES = ("SP", "NRT")
_AREA_KINDS = ("admin1", "municipality", "biome", "ecoregion", "maritime", "legal_amazon")


@dataclass(frozen=True)
class OccurrenceSeriesRequest:
    """An inclusive monthly or yearly series over selected FIRMS products."""

    geography: str | tuple[str, ...]
    start: date
    end: date
    grain: Literal["month", "year"]
    satellites: tuple[str, ...]
    modes: tuple[str, ...]
    country: str | None = None
    kind: str | None = None
    subdivision: str | None = None

    @classmethod
    def from_dict(cls, arguments: Mapping[str, object], *, max_days: int) -> OccurrenceSeriesRequest:
        if not isinstance(arguments, Mapping):
            raise ValueError("Occurrence series arguments must be a JSON object.")
        schema = cls.json_schema()
        extra = arguments.keys() - schema["properties"].keys()
        missing = set(schema["required"]) - arguments.keys()
        if extra or missing:
            raise ValueError(f"Unexpected series arguments {sorted(map(repr, extra))}; missing {sorted(missing)}.")
        satellites = _selection(arguments, "satellites", (*FIRMS_SATELLITES, "VIIRS"))
        if "VIIRS" in satellites:
            satellites = tuple(sorted(
                (set(satellites) - {"VIIRS"}) | {name for name in FIRMS_SATELLITES if name.startswith("VIIRS_")}
            ))
        modes = _selection(arguments, "modes", FIRMS_MODES)
        start, end = (_parse_date(arguments[field], field) for field in ("start", "end"))
        validate_daily_scope(start, end, f"{satellites[0]}_{modes[0]}", max_days)
        grain = arguments["grain"]
        if grain not in ("month", "year"):
            raise ValueError(f"grain received {grain!r}, expected 'month' or 'year'.")
        kind = arguments.get("kind")
        if kind is not None and kind not in _AREA_KINDS:
            raise ValueError(f"kind received {kind!r}, expected one of {_AREA_KINDS!r}.")
        geography = arguments["geography"]
        if isinstance(geography, list):
            if not 1 <= len(geography) <= 32:
                raise ValueError(f"received {len(geography)} geographies, expected 1 to 32 subdivisions.")
            if kind not in (None, "admin1") or arguments.get("subdivision") is not None:
                raise ValueError("A geography list must contain Admin-1 subdivisions.")
            geography = tuple(_text(area, "geography list entry") for area in geography)
        else:
            geography = _text(geography, "geography")
        return cls(
            geography, start, end, grain, satellites, modes,
            _optional_text(arguments, "country"), kind, _optional_text(arguments, "subdivision"),
        )

    @property
    def products(self) -> tuple[str, ...]:
        return tuple(sorted(f"{satellite}_{mode}" for satellite in self.satellites for mode in self.modes))

    @staticmethod
    def json_schema() -> dict[str, object]:
        return {
            "type": "object",
            "properties": {
                "geography": {
                    "anyOf": [
                        {"type": "string"},
                        {"type": "array", "items": {"type": "string"}, "minItems": 1, "maxItems": 32},
                    ],
                    "description": "One boundary name or ID, or a list of Admin-1 areas to aggregate together.",
                },
                "country": {"type": "string", "description": "Optional country qualifier for a named area."},
                "kind": {"type": "string", "enum": list(_AREA_KINDS)},
                "subdivision": {"type": "string", "description": "Optional Brazilian state for a municipality."},
                "start": {"type": "string", "format": "date", "description": "First UTC date, inclusive."},
                "end": {"type": "string", "format": "date", "description": "Last UTC date, inclusive."},
                "grain": {"type": "string", "enum": ["month", "year"]},
                "satellites": {
                    "type": "array", "items": {"enum": [*FIRMS_SATELLITES, "VIIRS"]},
                    "minItems": 1, "uniqueItems": True,
                    "description": "Omit for all products. VIIRS selects all three supported VIIRS platforms.",
                },
                "modes": {
                    "type": "array", "items": {"enum": list(FIRMS_MODES)}, "minItems": 1, "uniqueItems": True,
                    "description": "Omit for both standard processing (SP) and near-real-time (NRT).",
                },
            },
            "required": ["geography", "start", "end", "grain"],
            "additionalProperties": False,
        }


def _optional_text(arguments: Mapping[str, object], field: str) -> str | None:
    return _text(arguments[field], field) if field in arguments else None


def _selection(
    arguments: Mapping[str, object], field: str, allowed: tuple[str, ...],
) -> tuple[str, ...]:
    if field not in arguments:
        return allowed
    values = arguments[field]
    if (not isinstance(values, list) or not values or any(value not in allowed for value in values)
            or len(set(values)) != len(values)):
        raise ValueError(f"{field} received {values!r}, expected a non-empty list without duplicates from {allowed!r}.")
    return tuple(values)
