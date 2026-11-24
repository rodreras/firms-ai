import json
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import patch

from shapely.geometry import box

from firms_ai.catalog import CatalogError, FirmsCatalog
from firms_ai.config import FirmsConfig
from firms_ai.geography import Admin1Boundaries, Admin1Boundary
from firms_ai.queries import DailyOccurrence, MissingQueryExtension, QueryError
from firms_ai.tools import FirmsTools


DAY = date(2025, 8, 12)
PRODUCT = "VIIRS_NOAA20_SP"
ARGUMENTS = {"geography": "Amazonas", "country": "Brazil", "start": str(DAY),
             "end": str(DAY), "product": PRODUCT}
BOUNDARY = Admin1Boundary(
    "BR-AM", "Amazonas", "Brazil", box(-70, -5, -60, 0), Path("/private/admin.shp"), "fixture-v1"
)


class TestFirmsTools(unittest.TestCase):
    def setUp(self):
        self.boundaries = Admin1Boundaries((BOUNDARY,))
        self.catalog = FirmsCatalog()
        self.tools = FirmsTools(self.boundaries, config=FirmsConfig(max_days=1), catalog=self.catalog)
        query = patch("firms_ai.tools.daily_occurrences")
        self.query = query.start()
        self.addCleanup(query.stop)

    def test_registers_daily_occurrences_with_the_shared_schema(self):
        (definition,) = self.tools.definitions()
        self.assertEqual(definition["name"], "daily_occurrences")
        self.assertIn("at most 1", definition["description"])
        self.assertEqual(definition["parameters"]["additionalProperties"], False)

    def test_executes_validated_query_and_serializes_resolved_provenance(self):
        self.query.return_value = (
            DailyOccurrence(DAY, PRODUCT, True, 2, 1, 10.0, 10.0, 10.0, "item", "asset"),
        )
        result = self.tools.execute("daily_occurrences", ARGUMENTS)
        json.dumps(result, allow_nan=False)
        self.query.assert_called_once_with(self.catalog, BOUNDARY, DAY, DAY, PRODUCT,
                                           max_days=1, connection=None)
        self.assertEqual(result["status"], "success")
        self.assertEqual(result["rows"][0]["asset_url"], "asset")
        self.assertEqual(result["boundary"], {
            "code": "BR-AM", "name": "Amazonas", "country": "Brazil",
            "source_file": "admin.shp", "source_version": "fixture-v1",
        })

    def test_preserves_unavailable_coverage(self):
        self.query.return_value = (DailyOccurrence(DAY, PRODUCT, False, *([None] * 7)),)
        result = self.tools.execute("daily_occurrences", ARGUMENTS)
        self.assertEqual(result["status"], "unavailable")
        self.assertIsNone(result["rows"][0]["detection_count"])

    def test_rejects_unknown_tools_and_invalid_requests_before_querying(self):
        for name, arguments in (
            ("shell", ARGUMENTS),
            ("daily_occurrences", []),
            ("daily_occurrences", {**ARGUMENTS, "end": "2025-08-13"}),
            ("daily_occurrences", {**ARGUMENTS, "geography": "France"}),
        ):
            with self.subTest(name=name, arguments=arguments):
                self.assertEqual(self.tools.execute(name, arguments)["status"], "invalid_request")
        self.query.assert_not_called()

    def test_ambiguous_geography_returns_candidates(self):
        other = Admin1Boundary("CO-AMA", "Amazonas", "Colombia", BOUNDARY.geometry,
                               BOUNDARY.source_path, BOUNDARY.source_version)
        tools = FirmsTools(Admin1Boundaries((BOUNDARY, other)))
        result = tools.execute("daily_occurrences", {**ARGUMENTS, "country": None})
        self.assertEqual(result["status"], "invalid_request")
        self.assertIn("CO-AMA", result["message"])
        self.query.assert_not_called()

    def test_catalog_query_and_malformed_results_are_execution_failures(self):
        for error in (CatalogError("/private/catalog"), QueryError("/private/query")):
            self.query.side_effect = error
            result = self.tools.execute("daily_occurrences", ARGUMENTS)
            self.assertEqual(result["status"], "execution_failure")
            self.assertNotIn("/private", result["message"])
        self.query.side_effect = None
        self.query.return_value = ()
        self.assertEqual(self.tools.execute("daily_occurrences", ARGUMENTS)["status"], "execution_failure")

    def test_constructs_default_catalog_with_configured_ttl(self):
        with patch("firms_ai.tools.FirmsCatalog") as factory:
            FirmsTools(self.boundaries, config=FirmsConfig(catalog_ttl_seconds=0))
        factory.assert_called_once_with(ttl_seconds=0)

    def test_reports_missing_extension_without_disclosing_native_error_or_paths(self):
        self.query.side_effect = MissingQueryExtension("spatial")
        result = self.tools.execute("daily_occurrences", ARGUMENTS)
        self.assertEqual(result["status"], "execution_failure")
        self.assertEqual(result["error_code"], "duckdb_extension_missing")
        self.assertIn("spatial", result["message"])
