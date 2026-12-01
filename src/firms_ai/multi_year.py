"""Multi-product period analysis and coverage accounting."""

from collections import Counter
from collections.abc import Iterator, Sequence
from dataclasses import asdict, dataclass
from datetime import date, timedelta
from typing import TYPE_CHECKING

from .catalog import AnnualItem, FirmsCatalog
from .queries import (
    DEFAULT_MAX_RANKING_GEOGRAPHIES, PeriodOccurrence, QueryBoundary, _aggregate_product_periods, _period_end, _period_start,
    _validate_boundary,
)
from .schemas import OccurrenceSeriesRequest
from .statistics import annual_detection_trend, summarize_monthly_detections

if TYPE_CHECKING:
    import duckdb
    from .boundary_layers import LayerBoundary


def occurrence_series(
    catalog: FirmsCatalog,
    boundary: QueryBoundary,
    request: OccurrenceSeriesRequest,
    *,
    connection: "duckdb.DuckDBPyConnection | None" = None,
) -> dict[str, object]:
    """Count published occurrence rows separately by product and sum the counts."""
    geometry = _validate_boundary(boundary)
    coverage = _series_coverage(catalog, request)
    counts = _aggregate_product_periods(
        coverage.items, coverage.days, ((boundary.code, geometry),), request.grain, connection,
    )
    rows = []
    stats = []
    product_sets = set()
    for bucket, first, last, covered_days in coverage.buckets(request):
        days = (last - first).days + 1
        products = tuple(covered_days)
        by_product = {
            product: counts.get((bucket, boundary.code, product), 0) if covered_days[product] else None
            for product in products
        }
        known = [count for count in by_product.values() if count is not None]
        complete = bool(products) and all(value == days for value in covered_days.values())
        if known:
            product_sets.add(tuple(product for product, count in by_product.items() if count is not None))
        total = sum(known) if known else None
        rows.append({
            "start": first.isoformat(), "end": last.isoformat(),
            "detection_count": total, "counts_by_product": by_product,
            "covered_days_by_product": covered_days, "coverage_complete": complete,
        })
        stats.append(PeriodOccurrence(
            boundary.code, "selected products", request.grain, first, last, days if complete else 0,
            total, None, None,
        ))

    warnings = [
        "Counts sum published FIRMS rows. SP and NRT rows, or rows from different satellites, "
        "can represent the same fire or observation."
    ]
    if not any(row["detection_count"] is not None for row in rows):
        status = "unavailable"
    elif not all(row["coverage_complete"] for row in rows):
        status = "incomplete_coverage"
        warnings.append("Partial totals use covered days only. Null counts indicate unavailable coverage.")
    elif not any(row["detection_count"] for row in rows):
        status = "empty"
    else:
        status = "success"
    if len(product_sets) > 1:
        warnings.append("Contributing products changed across periods. The all-product totals are descriptive.")

    if request.grain == "month":
        summary = asdict(summarize_monthly_detections(stats))
        for field in ("peak_periods", "excluded_periods"):
            summary[field] = [value.isoformat() for value in summary[field]]
    else:
        summary = asdict(annual_detection_trend(stats))
        if len(product_sets) > 1:
            summary["slope_detections_per_year"] = None

    bounds = geometry.bounds
    outside_footprint = any(
        item.request_bbox
        and any((bounds[0] < item.request_bbox[0], bounds[1] < item.request_bbox[1],
                 bounds[2] > item.request_bbox[2], bounds[3] > item.request_bbox[3]))
        for item in coverage.items.values()
    )
    if outside_footprint:
        warnings.append("Part of this boundary is outside the published FIRMS request bounding box.")
        if status in ("success", "empty"):
            status = "incomplete_coverage"

    return {
        "status": status, "grain": request.grain, "units": "published FIRMS detection records",
        "selected_products": list(request.products), "rows": rows, "summary": summary,
        "sources": coverage.sources(),
        "extends_outside_request_bbox": outside_footprint,
        "warnings": warnings,
    }


def rank_subdivisions(
    catalog: FirmsCatalog,
    boundaries: Sequence["LayerBoundary"],
    request: OccurrenceSeriesRequest,
    *,
    connection: "duckdb.DuckDBPyConnection | None" = None,
    allow_partial: bool = False,
) -> dict[str, object]:
    """Return leading subdivisions using the same coverage window for all areas."""
    if not 1 <= len(boundaries) <= DEFAULT_MAX_RANKING_GEOGRAPHIES:
        raise ValueError(
            f"Received {len(boundaries)} subdivisions, expected 1 to {DEFAULT_MAX_RANKING_GEOGRAPHIES}."
        )
    regions = tuple((boundary.code, _validate_boundary(boundary)) for boundary in boundaries)
    codes = tuple(sorted(code for code, _ in regions))
    if len(set(codes)) != len(codes):
        raise ValueError("Subdivision rankings require unique geographic IDs.")
    coverage = _series_coverage(catalog, request)
    buckets = list(coverage.buckets(request))
    complete = {
        bucket for bucket, first, last, by_product in buckets
        if by_product and all(n == (last - first).days + 1 for n in by_product.values())
    }
    ranked_buckets = complete
    if allow_partial:
        ranked_buckets = {bucket for bucket, _, _, by_product in buckets if any(by_product.values())}
    eligible = {}
    for year, products in coverage.days.items():
        for product, dates in products.items():
            days = [day for day in dates if _period_start(day, request.grain) in ranked_buckets]
            if days:
                eligible.setdefault(year, {})[product] = days
    counts = _aggregate_product_periods(coverage.items, eligible, regions, request.grain, connection)
    by_bucket: dict[date, Counter[str]] = {}
    for (bucket, code, _), count in counts.items():
        by_bucket.setdefault(bucket, Counter())[code] += count

    rows = []
    for bucket, first, last, by_product in buckets:
        ranking = []
        if bucket in ranked_buckets:
            totals = by_bucket.get(bucket, Counter())
            highest = max(totals[code] for code in codes)
            ranking = [
                {"geography_id": code, "detection_count": highest, "rank": 1}
                for code in codes if totals[code] == highest
            ]
        rows.append({
            "start": first.isoformat(), "end": last.isoformat(), "covered_days_by_product": by_product,
            "coverage_complete": bucket in complete, "ranking": ranking,
        })
    return {
        "status": "unavailable" if not ranked_buckets else "success" if len(complete) == len(rows) else "incomplete_coverage",
        "grain": request.grain, "country": request.geography,
        "units": "published FIRMS detection records", "selected_products": list(request.products),
        "subdivisions": {boundary.code: boundary.name for boundary in boundaries},
        "rows": rows, "sources": coverage.sources(),
        "warnings": [
            "Partial rankings use only covered dates for each product. They may differ from full-period rankings."
            if allow_partial else "Rankings require complete coverage for the selected published products in each period.",
            "Counts can include overlapping SP and NRT records. A detection matching several subdivisions "
            "is assigned to the lowest matching boundary ID.",
        ],
    }


@dataclass
class _Coverage:
    items: dict[int, AnnualItem]
    expected: dict[int, tuple[str, ...]]
    days: dict[int, dict[str, list[date]]]
    counts: Counter[tuple[date, str]]

    def buckets(
        self, request: OccurrenceSeriesRequest,
    ) -> Iterator[tuple[date, date, date, dict[str, int]]]:
        first = request.start
        while first <= request.end:
            bucket = _period_start(first, request.grain)
            last = min(request.end, _period_end(bucket, request.grain))
            yield bucket, first, last, {
                product: self.counts[bucket, product] for product in self.expected.get(bucket.year, ())
            }
            if last == request.end:
                break
            first = last + timedelta(days=1)

    def sources(self) -> list[dict[str, int | str]]:
        return [
            {"year": year, "item_url": item.item_url, "asset_url": item.assets["data"]}
            for year, item in sorted(self.items.items())
        ]


def _series_coverage(catalog: FirmsCatalog, request: OccurrenceSeriesRequest) -> _Coverage:
    items = {item.year: item for item in catalog.discover(request.start, request.end)}
    selected = set(request.products)
    expected = {
        year: tuple(sorted(selected.intersection(set(item.products) | set(item.coverage))))
        for year, item in items.items()
    }
    days = {}
    counts: Counter[tuple[date, str]] = Counter()
    for year, item in items.items():
        first = max(request.start, date(year, 1, 1))
        last = min(request.end, date(year, 12, 31))
        all_dates = [first + timedelta(days=offset) for offset in range((last - first).days + 1)]
        for product in expected[year]:
            intervals = item.coverage.get(product, ())
            covered = [day for day in all_dates if any(lo <= day <= hi for lo, hi in intervals)]
            if covered:
                days.setdefault(year, {})[product] = covered
                counts.update((_period_start(day, request.grain), product) for day in covered)
    return _Coverage(items, expected, days, counts)
