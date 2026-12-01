"""Coverage-aware queries over published FIRMS occurrence GeoParquet."""

import json
from calendar import monthrange
from collections import Counter
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Literal, Protocol

import duckdb
from pyproj import CRS
from pyproj.exceptions import CRSError
from shapely.geometry import MultiPolygon, Polygon

from .catalog import AnnualItem, FirmsCatalog
from .schemas import DEFAULT_MAX_DAYS, validate_daily_scope

DEFAULT_MAX_PERIOD_DAYS = 366 * 12
DEFAULT_MAX_RANKING_GEOGRAPHIES = 64
type PeriodGrain = Literal["month", "year"]

_DAILY_SQL = """
    SELECT acq_date, count(*), count(frp), sum(frp), avg(frp), max(frp)
    FROM read_parquet(?, hive_partitioning = false)
    WHERE geom IS NOT NULL
      AND acq_date BETWEEN ? AND ?
      AND acq_date IN (SELECT unnest(?::DATE[]))
      AND source = ?
      AND longitude BETWEEN ? AND ?
      AND latitude BETWEEN ? AND ?
      AND ST_Intersects(ST_GeomFromWKB(ST_AsWKB(geom)), ST_GeomFromWKB(?))
    GROUP BY acq_date
"""

_PERIOD_COUNTS_SQL = """
    WITH regions AS (
        SELECT list(
            struct_pack(
                code := code, west := west, east := east, south := south, north := north,
                geom := ST_GeomFromWKB(wkb)
            ) ORDER BY code
        ) AS polygons
        FROM (
            SELECT unnest(
                ?::STRUCT(code VARCHAR, west DOUBLE, east DOUBLE, south DOUBLE, north DOUBLE, wkb BLOB)[],
                recursive := true
            )
        )
    ), covered AS (
        SELECT unnest(?::STRUCT(day DATE, product VARCHAR)[], recursive := true)
    ), assigned AS (
        SELECT date_trunc(?, acq_date)::DATE AS period_start, source,
               list_first(list_filter(polygons, lambda area:
                   CASE WHEN longitude BETWEEN area.west AND area.east
                          AND latitude BETWEEN area.south AND area.north
                   THEN ST_Intersects(ST_GeomFromWKB(ST_AsWKB(geom)), area.geom)
                   ELSE false END
               )).code AS geography_id
        FROM read_parquet(?, hive_partitioning = false)
        CROSS JOIN regions
        WHERE geom IS NOT NULL
          AND acq_date BETWEEN ? AND ?
          AND source IN (SELECT DISTINCT product FROM covered)
          AND (acq_date, source) IN (SELECT day, product FROM covered)
          AND longitude BETWEEN ? AND ?
          AND latitude BETWEEN ? AND ?
    )
    SELECT period_start, geography_id, source, count(*)
    FROM assigned
    WHERE geography_id IS NOT NULL
    GROUP BY period_start, geography_id, source
"""


class QueryError(RuntimeError):
    """The occurrence asset could not be read or queried."""


class MissingQueryExtension(QueryError):
    """A required DuckDB extension is absent from the running environment."""

    def __init__(self, extension: str) -> None:
        self.extension = extension
        super().__init__(
            f"DuckDB extension {extension} is missing. Install Spatial and HTTPFS in "
            "the DuckDB environment used to run FIRMS, then retry."
        )


class QueryBoundary(Protocol):
    """A resolved polygon in longitude-latitude order with a stable ID."""

    @property
    def code(self) -> str: ...

    @property
    def crs(self) -> str: ...

    @property
    def geometry(self) -> Polygon | MultiPolygon: ...


@dataclass(frozen=True)
class DailyOccurrence:
    """One UTC day and product. Uncovered days have unknown metrics."""

    day: date
    product: str
    covered: bool
    detection_count: int | None
    frp_count: int | None
    frp_sum_mw: float | None
    frp_mean_mw: float | None
    frp_max_mw: float | None
    item_url: str | None
    asset_url: str | None


@dataclass(frozen=True)
class PeriodOccurrence:
    geography_id: str
    product: str
    grain: PeriodGrain
    start: date
    end: date
    covered_days: int
    detection_count: int | None
    item_url: str | None
    asset_url: str | None

    @property
    def requested_days(self) -> int:
        return (self.end - self.start).days + 1

    @property
    def coverage_complete(self) -> bool:
        return self.covered_days == self.requested_days

    @property
    def full_calendar_period(self) -> bool:
        return self.start == _period_start(self.start, self.grain) and self.end == _period_end(
            self.start, self.grain
        )


@dataclass(frozen=True)
class RankedGeography:
    geography_id: str
    detection_count: int
    rank: int


@dataclass(frozen=True)
class GeographicRanking:
    product: str
    start: date
    end: date
    requested_geographies: tuple[str, ...]
    covered_days: int
    rows: tuple[RankedGeography, ...]
    sources: tuple[tuple[str, str], ...]

    @property
    def requested_days(self) -> int:
        return (self.end - self.start).days + 1

    @property
    def coverage_complete(self) -> bool:
        return self.covered_days == self.requested_days


def check_occurrence_asset(
    item: AnnualItem, *, connection: duckdb.DuckDBPyConnection | None = None
) -> None:
    """Verify access to the occurrence GeoParquet footer without scanning detections."""
    asset = item.assets["data"]
    try:
        with _query_connection(connection) as query_connection:
            if connection is None:
                query_connection.execute("SET http_timeout = 8")
                query_connection.execute("SET http_retries = 1")
            _validate_geoparquet(query_connection, asset)
    except duckdb.Error as error:
        raise QueryError(f"Could not read FIRMS occurrence metadata from {asset!r}: {error}") from error


def daily_occurrences(
    catalog: FirmsCatalog,
    boundary: QueryBoundary,
    start: date,
    end: date,
    product: str,
    *,
    max_days: int = DEFAULT_MAX_DAYS,
    connection: duckdb.DuckDBPyConnection | None = None,
) -> tuple[DailyOccurrence, ...]:
    """Return one row per inclusive UTC date, for one FIRMS product.

    Boundary points count as inside. The default DuckDB connection requires
    installed Spatial and HTTPFS extensions. A supplied connection must have
    the functions and file access it needs and remains owned by the caller.
    """
    days = validate_daily_scope(start, end, product, max_days)
    geometry = _validate_boundary(boundary)
    items, dates, covered_dates = _query_coverage(catalog, start, end, product, days)

    counts = {}
    if covered_dates:
        try:
            with _query_connection(connection) as query_connection:
                for year, covered in covered_dates.items():
                    counts.update(_query_item(query_connection, items[year], covered, product, geometry))
        except duckdb.Error as error:
            raise QueryError(f"Could not prepare DuckDB for FIRMS occurrence queries: {error}") from error

    rows = []
    covered_set = {day for year_dates in covered_dates.values() for day in year_dates}
    for day in dates:
        item = items.get(day.year)
        covered = day in covered_set
        default = (0, 0, None, None, None) if covered else (None, None, None, None, None)
        rows.append(DailyOccurrence(
            day, product, covered, *counts.get(day, default),
            item_url=item.item_url if item else None,
            asset_url=item.assets.get("data") if item else None,
        ))
    return tuple(rows)


def period_occurrences(
    catalog: FirmsCatalog,
    boundary: QueryBoundary,
    start: date,
    end: date,
    product: str,
    *,
    grain: PeriodGrain,
    max_days: int = DEFAULT_MAX_PERIOD_DAYS,
    connection: duckdb.DuckDBPyConnection | None = None,
) -> tuple[PeriodOccurrence, ...]:
    """Group detections by UTC month or year, using covered days only."""
    if grain not in ("month", "year"):
        raise ValueError(f"grain received {grain!r}, expected 'month' or 'year'")
    days = validate_daily_scope(start, end, product, max_days)
    geometry = _validate_boundary(boundary)
    items, _, covered = _query_coverage(catalog, start, end, product, days)
    counts = _aggregate_periods(
        items, covered, ((boundary.code, geometry),), product, grain, connection,
    )
    coverage = Counter(_period_start(day, grain) for year_days in covered.values() for day in year_days)
    rows = []
    first = start
    while first <= end:
        bucket = _period_start(first, grain)
        last = min(end, _period_end(bucket, grain))
        item = items.get(bucket.year)
        rows.append(PeriodOccurrence(
            boundary.code, product, grain, first, last, coverage[bucket],
            counts.get((bucket, boundary.code), 0) if coverage[bucket] else None,
            item.item_url if item else None, item.assets.get("data") if item else None,
        ))
        if last == end:
            break
        first = last + timedelta(days=1)
    return tuple(rows)


def rank_geographies(
    catalog: FirmsCatalog,
    boundaries: Sequence[QueryBoundary],
    start: date,
    end: date,
    product: str,
    *,
    max_days: int = DEFAULT_MAX_PERIOD_DAYS,
    max_geographies: int = DEFAULT_MAX_RANKING_GEOGRAPHIES,
    connection: duckdb.DuckDBPyConnection | None = None,
) -> GeographicRanking:
    """Rank comparable areas only with complete coverage for the requested product.

    Supply one geographic level, such as countries or subdivisions of a
    country. The lowest matching ID gets any point in multiple polygons.
    Counts tied across areas share a rank, with the following rank skipped.
    """
    days = validate_daily_scope(start, end, product, max_days)
    if type(max_geographies) is not int or max_geographies < 1:
        raise ValueError(f"max_geographies received {max_geographies!r}, expected a positive integer")
    if not 1 <= len(boundaries) <= max_geographies:
        raise ValueError(f"received {len(boundaries)} boundaries, expected 1 to {max_geographies}")
    regions = tuple((boundary.code, _validate_boundary(boundary)) for boundary in boundaries)
    codes = tuple(sorted(code for code, _ in regions))
    if len(set(codes)) != len(codes):
        raise ValueError(f"received geography IDs {codes!r}, expected unique IDs")

    items, _, covered = _query_coverage(catalog, start, end, product, days)
    covered_days = sum(map(len, covered.values()))
    sources = tuple((item.item_url, item.assets["data"]) for item in items.values())
    rows = []
    if covered_days == days:
        counts = Counter(dict.fromkeys(codes, 0))
        results = _aggregate_periods(items, covered, regions, product, "year", connection)
        for (_, code), count in results.items():
            counts[code] += count
        last_count = None
        for position, (code, count) in enumerate(sorted(counts.items(), key=lambda pair: (-pair[1], pair[0])), 1):
            if count != last_count:
                rank = position
                last_count = count
            rows.append(RankedGeography(code, count, rank))
    return GeographicRanking(product, start, end, codes, covered_days, tuple(rows), sources)


def _validate_boundary(boundary: QueryBoundary) -> Polygon | MultiPolygon:
    geometry = boundary.geometry
    if (
        boundary.crs != "EPSG:4326"
        or not isinstance(geometry, (Polygon, MultiPolygon))
        or geometry.is_empty
        or not geometry.is_valid
    ):
        raise ValueError(
            f"boundary {boundary.code!r} has CRS {boundary.crs!r} and geometry "
            f"type {type(geometry).__name__}, expected a valid non-empty EPSG:4326 polygon"
        )
    if not isinstance(boundary.code, str) or not boundary.code.strip():
        raise ValueError(f"boundary ID received {boundary.code!r}, expected a non-empty string")
    west, south, east, north = geometry.bounds
    if not (-180 <= west <= east <= 180 and -90 <= south <= north <= 90):
        raise ValueError(f"boundary {boundary.code!r} has bounds outside EPSG:4326: {geometry.bounds!r}")
    return geometry


def _query_coverage(
    catalog: FirmsCatalog, start: date, end: date, product: str, days: int
) -> tuple[dict[int, AnnualItem], list[date], dict[int, list[date]]]:
    items = {item.year: item for item in catalog.discover(start, end)}
    dates = [start + timedelta(days=offset) for offset in range(days)]
    covered: dict[int, list[date]] = {}
    for day in dates:
        item = items.get(day.year)
        if item and any(first <= day <= last for first, last in item.coverage.get(product, ())):
            covered.setdefault(day.year, []).append(day)
    return items, dates, covered


def _period_start(day: date, grain: PeriodGrain) -> date:
    return date(day.year, day.month if grain == "month" else 1, 1)


def _period_end(day: date, grain: PeriodGrain) -> date:
    return date(day.year, day.month, monthrange(day.year, day.month)[1]) if grain == "month" else date(day.year, 12, 31)


def _aggregate_periods(
    items: dict[int, AnnualItem],
    covered: dict[int, list[date]],
    regions: tuple[tuple[str, Polygon | MultiPolygon], ...],
    product: str,
    grain: PeriodGrain,
    connection: duckdb.DuckDBPyConnection | None,
) -> dict[tuple[date, str], int]:
    results = _aggregate_product_periods(
        items, {year: {product: dates} for year, dates in covered.items()}, regions, grain, connection,
    )
    return {(period, code): count for (period, code, _), count in results.items()}


def _aggregate_product_periods(
    items: dict[int, AnnualItem],
    covered: dict[int, dict[str, list[date]]],
    regions: tuple[tuple[str, Polygon | MultiPolygon], ...],
    grain: PeriodGrain,
    connection: duckdb.DuckDBPyConnection | None,
) -> dict[tuple[date, str, str], int]:
    if not covered:
        return {}
    polygons = []
    for code, geometry in regions:
        west, south, east, north = geometry.bounds
        polygons.append(dict(code=code, west=west, east=east, south=south, north=north, wkb=geometry.wkb))
    bounds = (
        min(area["west"] for area in polygons), max(area["east"] for area in polygons),
        min(area["south"] for area in polygons), max(area["north"] for area in polygons),
    )
    counts = {}
    try:
        with _query_connection(connection) as query_connection:
            for year, by_product in covered.items():
                asset = items[year].assets["data"]
                covered_days = [
                    {"day": day, "product": product}
                    for product, days in by_product.items() for day in days
                ]
                first = min(days[0] for days in by_product.values())
                last = max(days[-1] for days in by_product.values())
                try:
                    _validate_geoparquet(query_connection, asset)
                    rows = query_connection.execute(
                        _PERIOD_COUNTS_SQL,
                        [polygons, covered_days, grain, asset, first, last, *bounds],
                    ).fetchall()
                except duckdb.Error as error:
                    raise QueryError(f"Could not query FIRMS occurrence asset {asset!r}: {error}") from error
                counts.update({(period, code, product): count for period, code, product, count in rows})
    except duckdb.Error as error:
        raise QueryError(f"Could not prepare DuckDB for FIRMS occurrence queries: {error}") from error
    return counts


@contextmanager
def _query_connection(
    existing: duckdb.DuckDBPyConnection | None,
) -> Iterator[duckdb.DuckDBPyConnection]:
    if existing is not None:
        yield existing
    else:
        with duckdb.connect(config={"autoinstall_known_extensions": False}) as connection:
            installed = dict(connection.execute("""
                SELECT extension_name, installed FROM duckdb_extensions()
                WHERE extension_name IN ('spatial', 'httpfs')
            """).fetchall())
            for extension in ("spatial", "httpfs"):
                if not installed.get(extension):
                    raise MissingQueryExtension(extension)
            connection.execute("LOAD spatial")
            connection.execute("LOAD httpfs")
            yield connection


def _query_item(
    connection: duckdb.DuckDBPyConnection,
    item: AnnualItem,
    dates: list[date],
    product: str,
    geometry: Polygon | MultiPolygon,
) -> dict:
    asset = item.assets["data"]
    west, south, east, north = geometry.bounds
    try:
        _validate_geoparquet(connection, asset)
        result = connection.execute(
            _DAILY_SQL,
            [asset, dates[0], dates[-1], dates, product, west, east, south, north, geometry.wkb],
        ).fetchall()
    except duckdb.Error as error:
        raise QueryError(f"Could not query FIRMS occurrence asset {asset!r}: {error}") from error
    return {day: tuple(metrics) for day, *metrics in result}


def _validate_geoparquet(connection: duckdb.DuckDBPyConnection, asset: str) -> None:
    metadata = connection.execute(
        "SELECT value FROM parquet_kv_metadata(?) WHERE key = 'geo'::BLOB", [asset]
    ).fetchone()
    if metadata is None:
        raise QueryError(f"FIRMS occurrence asset {asset!r} has no GeoParquet metadata")
    try:
        geo = json.loads(metadata[0])
        if geo["primary_column"] != "geom":
            raise ValueError(f"expected 'geom' as primary geometry, received {geo['primary_column']!r}")
        definition = geo["columns"]["geom"].get("crs", "OGC:CRS84")
        if definition is None or not CRS.from_user_input(definition).equals(
            CRS.from_epsg(4326), ignore_axis_order=True
        ):
            raise ValueError(f"expected WGS 84 geometry, received CRS {definition!r}")
    except (AttributeError, KeyError, TypeError, ValueError, CRSError) as error:
        raise QueryError(f"Invalid GeoParquet metadata for {asset!r}: {error}") from error
