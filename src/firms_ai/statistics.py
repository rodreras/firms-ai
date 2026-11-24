"""Deterministic statistics derived from FIRMS query aggregates."""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from math import isfinite
from statistics import fmean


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
