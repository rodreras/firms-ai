"""Coverage-aware queries over published FIRMS occurrence GeoParquet."""

import json
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, timedelta

import duckdb
from pyproj import CRS
from pyproj.exceptions import CRSError
from shapely.geometry import MultiPolygon, Polygon

from .catalog import AnnualItem, FirmsCatalog
from .geography import Admin1Boundary
from .schemas import DEFAULT_MAX_DAYS, validate_daily_scope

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


class QueryError(RuntimeError):
    """The occurrence asset could not be read or queried."""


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


def daily_occurrences(
    catalog: FirmsCatalog,
    boundary: Admin1Boundary,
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

    items = {item.year: item for item in catalog.discover(start, end)}
    dates = [start + timedelta(days=offset) for offset in range(days)]
    covered_dates: dict[int, list[date]] = {}
    for day in dates:
        item = items.get(day.year)
        if item and any(first <= day <= last for first, last in item.coverage.get(product, ())):
            covered_dates.setdefault(day.year, []).append(day)

    counts = {}
    if covered_dates:
        try:
            with _query_connection(connection) as query_connection:
                for year, covered in covered_dates.items():
                    counts.update(_query_item(query_connection, items[year], covered, product, geometry))
        except duckdb.Error as error:
            raise QueryError(f"Could not prepare DuckDB for FIRMS occurrence queries: {error}") from error

    rows = []
    for day in dates:
        item = items.get(day.year)
        covered = day in covered_dates.get(day.year, ())
        default = (0, 0, None, None, None) if covered else (None, None, None, None, None)
        rows.append(DailyOccurrence(
            day, product, covered, *counts.get(day, default),
            item_url=item.item_url if item else None,
            asset_url=item.assets.get("data") if item else None,
        ))
    return tuple(rows)


@contextmanager
def _query_connection(
    existing: duckdb.DuckDBPyConnection | None,
) -> Iterator[duckdb.DuckDBPyConnection]:
    if existing is not None:
        yield existing
    else:
        with duckdb.connect(config={"autoinstall_known_extensions": False}) as connection:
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
