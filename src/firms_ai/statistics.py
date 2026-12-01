"""Deterministic statistics derived from FIRMS query aggregates."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from math import isfinite
from statistics import fmean, linear_regression
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .queries import PeriodGrain, PeriodOccurrence


@dataclass(frozen=True)
class DetectionPeriod:
    """One inclusive UTC date range for a single geography and FIRMS product."""

    geography_id: str
    product: str
    start: date
    end: date
    detection_count: int | None
    coverage_complete: bool


@dataclass(frozen=True)
class DetectionComparison:
    baseline_period_count: int
    baseline_mean_detections: float
    difference_detections: float
    percent_change: float | None


@dataclass(frozen=True)
class CalendarMonthAverage:
    month: int
    sample_count: int
    mean_detections: float


@dataclass(frozen=True)
class MonthlyDetectionSummary:
    complete_months: int
    mean_detections_per_month: float | None
    calendar_months: tuple[CalendarMonthAverage, ...]
    highest_average_months: tuple[int, ...]
    lowest_average_months: tuple[int, ...]
    peak_periods: tuple[date, ...]
    peak_detection_count: int | None
    excluded_periods: tuple[date, ...]


@dataclass(frozen=True)
class AnnualDetectionTrend:
    included_years: tuple[int, ...]
    excluded_years: tuple[int, ...]
    slope_detections_per_year: float | None


def summarize_monthly_detections(periods: Sequence[PeriodOccurrence]) -> MonthlyDetectionSummary:
    """Summarize complete UTC months, preserving ties and covered zeros."""
    complete, excluded = _complete_periods(periods, "month")
    by_month: dict[int, list[int]] = defaultdict(list)
    for start, count in complete:
        by_month[start.month].append(count)
    averages = tuple(
        CalendarMonthAverage(month, len(counts), fmean(counts))
        for month, counts in sorted(by_month.items())
    )
    values = [row.mean_detections for row in averages]
    highest, lowest = max(values, default=None), min(values, default=None)
    peak = max((count for _, count in complete), default=None)
    return MonthlyDetectionSummary(
        complete_months=len(complete),
        mean_detections_per_month=fmean(count for _, count in complete) if complete else None,
        calendar_months=averages,
        highest_average_months=tuple(row.month for row in averages if row.mean_detections == highest),
        lowest_average_months=tuple(row.month for row in averages if row.mean_detections == lowest),
        peak_periods=tuple(start for start, count in complete if count == peak),
        peak_detection_count=peak,
        excluded_periods=excluded,
    )


def annual_detection_trend(periods: Sequence[PeriodOccurrence]) -> AnnualDetectionTrend:
    """Fit a descriptive linear slope to two or more complete calendar years."""
    complete, excluded = _complete_periods(periods, "year")
    years = tuple(start.year for start, _ in complete)
    slope = None
    if len(years) >= 2:
        slope = linear_regression(years, [count for _, count in complete]).slope
    return AnnualDetectionTrend(years, tuple(start.year for start in excluded), slope)


def _complete_periods(
    periods: Sequence[PeriodOccurrence], grain: PeriodGrain
) -> tuple[list[tuple[date, int]], tuple[date, ...]]:
    complete, excluded = [], []
    if not periods:
        return complete, ()

    scope = periods[0].geography_id, periods[0].product
    seen = set()
    for period in sorted(periods, key=lambda row: row.start):
        if period.grain != grain or (period.geography_id, period.product) != scope:
            raise ValueError(f"expected {grain} periods for the same geography and product {scope!r}, received {period!r}")
        bucket = date(period.start.year, period.start.month if grain == "month" else 1, 1)
        if bucket in seen:
            raise ValueError(f"duplicate {grain} period for {bucket}")
        seen.add(bucket)
        if not period.full_calendar_period or not period.coverage_complete:
            excluded.append(bucket)
            continue
        count = period.detection_count
        if type(count) is not int or count < 0:
            raise ValueError(f"complete {grain} starting {bucket} has count {count!r}, expected a nonnegative integer")
        complete.append((bucket, count))
    return complete, tuple(excluded)


def mean_frp_mw(*, frp_sum_mw: float | None, frp_count: int) -> float | None:
    """Calculate mean FRP in MW using the count of non-null FRP measurements."""
    if type(frp_count) is not int or frp_count < 0:
        raise ValueError(f"FRP count received {frp_count!r}, expected a non-negative integer")
    if frp_count == 0:
        if frp_sum_mw not in (None, 0):
            raise ValueError(f"FRP sum received {frp_sum_mw!r}, expected null or zero with no measurements")
        return None
    if frp_sum_mw is None or not isfinite(frp_sum_mw):
        raise ValueError(f"FRP sum received {frp_sum_mw!r}, expected a finite sum for {frp_count} measurements")
    return frp_sum_mw / frp_count


def _comparable_count(period: DetectionPeriod) -> int:
    context = f"{period.geography_id!r}, {period.product!r}, {period.start} through {period.end}"
    if period.start > period.end:
        raise ValueError(f"Invalid date range for {context}. Expected start on or before end")
    if period.coverage_complete is not True:
        raise ValueError(f"Comparison requires complete coverage for {context}")
    count = period.detection_count
    if type(count) is not int or count < 0:
        raise ValueError(f"Invalid detection count {count!r} for {context}. Expected a non-negative integer")
    return count


def _calendar_window(period: DetectionPeriod) -> tuple[int, int, int, int]:
    return period.start.month, period.start.day, period.end.month, period.end.day


def compare_detection_counts(
    current: DetectionPeriod, baseline: Sequence[DetectionPeriod]
) -> DetectionComparison:
    """Compare a count to the mean of comparable historical period counts."""
    if not baseline:
        raise ValueError("Received an empty baseline. Expected at least one historical period")
    current_count = _comparable_count(current)
    counts = []
    next_start = current.start
    for period in sorted(baseline, key=lambda period: period.start, reverse=True):
        counts.append(_comparable_count(period))
        if period.geography_id != current.geography_id or period.product != current.product:
            raise ValueError(
                f"Baseline geography and product {(period.geography_id, period.product)!r} "
                f"must match {(current.geography_id, current.product)!r}"
            )
        if period.end >= current.start:
            raise ValueError(f"Baseline end {period.end} must be before current start {current.start}")
        if period.end >= next_start:
            raise ValueError(f"Baseline periods overlap at {next_start}. Earlier period ends {period.end}")
        if _calendar_window(period) != _calendar_window(current):
            raise ValueError(
                f"Baseline calendar window {period.start} through {period.end} must match "
                f"the start and end month and day of {current.start} through {current.end}"
            )
        if period.end - period.start != current.end - current.start:
            raise ValueError(
                f"Baseline duration from {period.start} through {period.end} must match "
                f"the duration from {current.start} through {current.end}"
            )
        next_start = period.start

    baseline_mean = fmean(counts)
    difference = current_count - baseline_mean
    return DetectionComparison(
        baseline_period_count=len(counts),
        baseline_mean_detections=baseline_mean,
        difference_detections=difference,
        percent_change=100 * difference / baseline_mean if baseline_mean else None,
    )
