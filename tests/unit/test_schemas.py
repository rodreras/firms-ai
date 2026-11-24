import json
import unittest
from dataclasses import replace
from datetime import date

from firms_ai.queries import DailyOccurrence
from firms_ai.schemas import DailyOccurrencesRequest, DailyOccurrencesResult, ToolErrorResult

ARGS = {
    "geography": " Amazonas ",
    "country": "Brazil",
    "start": "2025-08-12",
    "end": "2025-08-13",
    "product": "VIIRS_NOAA20_SP",
}
FIRST = date(2025, 8, 12)
SECOND = date(2025, 8, 13)
ITEM = "https://example.test/item.json"
ASSET = "https://example.test/occurrences.parquet"
ZERO = DailyOccurrence(FIRST, ARGS["product"], True, 0, 0, None, None, None, ITEM, ASSET)
MISSING = replace(ZERO, day=SECOND, covered=False, detection_count=None, frp_count=None)


class TestDailyOccurrencesRequest(unittest.TestCase):
    def test_parses_and_normalizes_json_arguments(self):
        request = DailyOccurrencesRequest.from_dict(ARGS)
        self.assertEqual((request.geography, request.country), ("Amazonas", "Brazil"))
        self.assertEqual((request.start, request.end), (FIRST, SECOND))
        self.assertIsNone(DailyOccurrencesRequest.from_dict({
            key: value for key, value in ARGS.items() if key != "country"
        }).country)

    def test_rejects_malformed_arguments(self):
        for changes, message in (
            ({"geography": " "}, "geography"),
            ({"country": 4}, "country"),
            ({"start": "20250812"}, "start"),
            ({"start": "2025-02-30"}, "start"),
            ({"end": "2025-08-11"}, "start"),
            ({"end": "2026-08-13"}, "366"),
            ({"product": "MODIS"}, "FIRMS product"),
            ({"sql": "SELECT 1"}, "sql"),
        ):
            with self.subTest(changes=changes), self.assertRaisesRegex(ValueError, message):
                DailyOccurrencesRequest.from_dict({**ARGS, **changes})

        with self.assertRaisesRegex(ValueError, "product"):
            DailyOccurrencesRequest.from_dict({k: v for k, v in ARGS.items() if k != "product"})
        with self.assertRaisesRegex(ValueError, "object"):
            DailyOccurrencesRequest.from_dict([])

    def test_honors_configured_range_limit(self):
        with self.assertRaisesRegex(ValueError, "at most 1"):
            DailyOccurrencesRequest.from_dict(ARGS, max_days=1)

    def test_json_schema_describes_the_request_fields(self):
        schema = DailyOccurrencesRequest.json_schema()
        self.assertEqual(set(schema["required"]), {"geography", "start", "end", "product"})
        self.assertFalse(schema["additionalProperties"])
        self.assertEqual(schema["properties"]["start"]["format"], "date")
        for product in schema["properties"]["product"]["enum"]:
            self.assertEqual(DailyOccurrencesRequest.from_dict({**ARGS, "product": product}).product, product)


class TestDailyOccurrencesResult(unittest.TestCase):
    def setUp(self):
        self.request = DailyOccurrencesRequest.from_dict(ARGS)

    def test_serializes_partial_coverage_and_keeps_zero_distinct_from_unknown(self):
        result = DailyOccurrencesResult(self.request, (ZERO, MISSING))
        payload = json.loads(json.dumps(result.to_dict(), allow_nan=False))

        self.assertEqual(payload["status"], "incomplete_coverage")
        self.assertEqual(payload["scope"]["geography"], "Amazonas")
        self.assertEqual(payload["scope"]["start"], "2025-08-12")
        self.assertEqual(payload["scope"]["product"], ARGS["product"])
        self.assertEqual(payload["coverage"], {"covered_days": 1, "requested_days": 2})
        self.assertEqual(payload["units"]["frp"], "MW")
        self.assertEqual(payload["rows"][0]["detection_count"], 0)
        self.assertIsNone(payload["rows"][1]["detection_count"])
        self.assertEqual(payload["rows"][0]["item_url"], ITEM)
        self.assertEqual(payload["rows"][0]["asset_url"], ASSET)
        self.assertTrue(payload["warnings"])

    def test_distinguishes_complete_empty_success_and_unavailable(self):
        second_zero = replace(ZERO, day=SECOND)
        second_positive = replace(second_zero, detection_count=1)
        for rows, expected in (
            ((ZERO, second_zero), "empty"),
            ((ZERO, second_positive), "success"),
            ((replace(MISSING, day=FIRST), MISSING), "unavailable"),
        ):
            with self.subTest(expected=expected):
                self.assertEqual(DailyOccurrencesResult(self.request, rows).to_dict()["status"], expected)

    def test_rejects_inconsistent_or_non_json_safe_rows(self):
        for rows, message in (
            ((ZERO,), "rows"),
            ((ZERO, ZERO), "date"),
            ((ZERO, replace(MISSING, product="MODIS_SP")), "product"),
            ((ZERO, replace(MISSING, detection_count=0)), "uncovered"),
            ((replace(ZERO, detection_count=1, frp_count=2), MISSING), "FRP count"),
            ((replace(ZERO, frp_sum_mw=float("nan")), MISSING), "FRP"),
        ):
            with self.subTest(message=message), self.assertRaisesRegex(ValueError, message):
                DailyOccurrencesResult(self.request, rows)


class TestToolErrorResult(unittest.TestCase):
    def test_serializes_validation_and_execution_errors(self):
        for status in ("invalid_request", "execution_failure"):
            payload = ToolErrorResult(status, "Example failure").to_dict()
            self.assertEqual(json.loads(json.dumps(payload)), {
                "status": status, "message": "Example failure",
            })
        with self.assertRaisesRegex(ValueError, "status"):
            ToolErrorResult("success", "Example failure")
