import unittest
from dataclasses import replace
from datetime import date

from firms_ai.statistics import DetectionPeriod, compare_detection_counts, mean_frp_mw


class TestMeanFrp(unittest.TestCase):
    def test_uses_number_of_frp_measurements_and_preserves_zero(self):
        self.assertEqual(mean_frp_mw(frp_sum_mw=45.0, frp_count=3), 15.0)
        self.assertEqual(mean_frp_mw(frp_sum_mw=0.0, frp_count=3), 0.0)

    def test_no_measurements_have_no_mean(self):
        self.assertIsNone(mean_frp_mw(frp_sum_mw=None, frp_count=0))
        self.assertIsNone(mean_frp_mw(frp_sum_mw=0.0, frp_count=0))

    def test_rejects_inconsistent_aggregates(self):
        for total, count in [(None, 1), (1.0, 0), (1.0, -1), (float("inf"), 1)]:
            with self.subTest(total=total, count=count):
                with self.assertRaisesRegex(ValueError, "FRP"):
                    mean_frp_mw(frp_sum_mw=total, frp_count=count)


def period(year, count):
    return DetectionPeriod(
        geography_id="BR-AM",
        product="VIIRS_NOAA20_NRT",
        start=date(year, 8, 1),
        end=date(year, 8, 31),
        detection_count=count,
        coverage_complete=True,
    )


class TestCompareDetectionCounts(unittest.TestCase):
    def test_compares_against_equally_weighted_periods(self):
        result = compare_detection_counts(period(2025, 45), [period(2023, 20), period(2024, 40)])
        self.assertEqual(result.baseline_period_count, 2)
        self.assertEqual(result.baseline_mean_detections, 30)
        self.assertEqual(result.difference_detections, 15)
        self.assertEqual(result.percent_change, 50)

    def test_zero_baseline_has_undefined_percentage(self):
        result = compare_detection_counts(period(2025, 12), [period(2024, 0)])
        self.assertEqual(result.baseline_mean_detections, 0)
        self.assertEqual(result.difference_detections, 12)
        self.assertIsNone(result.percent_change)

    def test_zero_current_count_is_comparable(self):
        result = compare_detection_counts(period(2025, 0), [period(2024, 10)])
        self.assertEqual(result.difference_detections, -10)
        self.assertEqual(result.percent_change, -100)

    def test_rejects_incomplete_coverage_and_unavailable_counts_on_both_sides(self):
        current, baseline = period(2025, 4), period(2024, 2)
        for index in range(2):
            for updates, reason in [
                ({"coverage_complete": False}, "complete coverage"),
                ({"detection_count": None}, "detection count"),
            ]:
                with self.subTest(index=index, updates=updates):
                    periods = [current, baseline]
                    periods[index] = replace(periods[index], **updates)
                    with self.assertRaisesRegex(ValueError, reason):
                        compare_detection_counts(periods[0], periods[1:])

    def test_rejects_incompatible_baseline_period(self):
        current, baseline = period(2025, 4), period(2024, 2)
        for updates, reason in [
            ({"product": "MODIS_NRT"}, "product"),
            ({"geography_id": "CO-AMA"}, "geography"),
            ({"end": date(2024, 8, 30)}, "calendar"),
            ({"start": date(2024, 9, 1)}, "date range"),
            ({"detection_count": -1}, "detection count"),
        ]:
            with self.subTest(updates=updates):
                with self.assertRaisesRegex(ValueError, reason):
                    compare_detection_counts(current, [replace(baseline, **updates)])

    def test_rejects_baseline_windows_with_an_extra_leap_day(self):
        current = replace(period(2025, 4), start=date(2025, 2, 1), end=date(2025, 3, 1))
        baseline = replace(period(2024, 2), start=date(2024, 2, 1), end=date(2024, 3, 1))
        with self.assertRaisesRegex(ValueError, "duration"):
            compare_detection_counts(current, [baseline])

    def test_requires_distinct_historical_baseline_periods(self):
        current, baseline = period(2025, 4), period(2024, 2)
        for baselines, reason in [
            ([], "at least one"),
            ([baseline, baseline], "overlap"),
            ([current], "before"),
            ([period(2026, 2)], "before"),
        ]:
            with self.subTest(baselines=baselines):
                with self.assertRaisesRegex(ValueError, reason):
                    compare_detection_counts(current, baselines)
