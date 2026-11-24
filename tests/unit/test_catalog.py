import unittest
from datetime import date
from urllib.error import URLError
from unittest.mock import patch

from firms_ai.catalog import CATALOG_URL, CatalogError, FirmsCatalog

BASE = "https://storage.googleapis.com/sa-firms/firms/"
COLLECTION = BASE + "occurrences/collection.json"
ITEM = BASE + "occurrences/year=2025/2025.json"
PRODUCT = "VIIRS_NOAA20_NRT"


class TestFirmsCatalog(unittest.TestCase):
    def setUp(self):
        self.calls = []
        self.now = 0
        self.documents = {
            CATALOG_URL: {
                "links": [{"rel": "child", "href": "./occurrences/collection.json"}]
            },
            COLLECTION: {
                "id": "occurrences",
                "links": [
                    {"rel": "item", "href": "./year=2024/2024.json"},
                    {"rel": "item", "href": "./year=2025/2025.json"},
                    {"rel": "pmtiles", "href": "./year=2025/aggregate-l4.pmtiles"},
                ],
            },
            ITEM: {
                "id": "2025",
                "properties": {
                    "firms:requested_start": "2025-01-01",
                    "firms:requested_end": "2025-12-31",
                    "firms:products": [PRODUCT],
                    "firms:coverage": {
                        PRODUCT: [["2025-01-02", "2025-01-04"], ["2025-01-06", "2025-01-06"]]
                    },
                },
                "assets": {
                    "data": {"href": "./occurrences.parquet"},
                    "aggregate-l4": {"href": "./aggregate-l4.parquet"},
                },
            },
        }
        self.catalog = FirmsCatalog(fetch_json=self.fetch, ttl_seconds=10, clock=lambda: self.now)

    def fetch(self, url):
        self.calls.append(url)
        return self.documents[url]

    def discover(self):
        return self.catalog.discover(date(2025, 1, 1), date(2025, 1, 6))

    def test_discovers_only_items_in_selected_years_and_resolves_assets(self):
        (item,) = self.discover()

        self.assertEqual(self.calls, [CATALOG_URL, COLLECTION, ITEM])
        self.assertEqual(item.year, 2025)
        self.assertEqual(item.item_url, ITEM)
        self.assertEqual(item.assets["data"], BASE + "occurrences/year=2025/occurrences.parquet")
        self.assertEqual(
            item.assets["aggregate-l4"], BASE + "occurrences/year=2025/aggregate-l4.parquet"
        )

    def test_preserves_requested_dates_and_completed_product_intervals(self):
        (item,) = self.discover()

        self.assertEqual(item.requested_start, date(2025, 1, 1))
        self.assertEqual(item.requested_end, date(2025, 12, 31))
        self.assertEqual(item.products, (PRODUCT,))
        self.assertEqual(item.coverage[PRODUCT], (
            (date(2025, 1, 2), date(2025, 1, 4)),
            (date(2025, 1, 6), date(2025, 1, 6)),
        ))

    def test_missing_coverage_preserves_item_without_assuming_completed_dates(self):
        del self.documents[ITEM]["properties"]["firms:coverage"]

        (item,) = self.discover()

        self.assertEqual(item.coverage, {})
        self.assertEqual(item.products, (PRODUCT,))

    def test_unpublished_year_returns_no_items(self):
        self.assertEqual(self.catalog.discover(date(1999, 1, 1), date(1999, 12, 31)), ())
        self.assertEqual(self.calls, [CATALOG_URL, COLLECTION])

    def test_inverted_date_range_fails_before_fetching_metadata(self):
        with self.assertRaisesRegex(ValueError, "2025-01-06.*2025-01-01"):
            self.catalog.discover(date(2025, 1, 6), date(2025, 1, 1))
        self.assertEqual(self.calls, [])

    def test_cache_reuses_metadata_until_ttl_expires(self):
        self.discover()
        self.now = 9
        self.discover()
        self.assertEqual(self.calls, [CATALOG_URL, COLLECTION, ITEM])

        self.now = 10
        self.discover()
        self.assertEqual(self.calls, [CATALOG_URL, COLLECTION, ITEM] * 2)

    def test_rejects_item_outside_approved_bucket_before_fetch(self):
        self.documents[COLLECTION]["links"][1]["href"] = "https://example.com/2025.json"

        with self.assertRaisesRegex(CatalogError, "example.com"):
            self.discover()

        self.assertEqual(self.calls, [CATALOG_URL, COLLECTION])

    def test_rejects_asset_outside_approved_prefix(self):
        self.documents[ITEM]["assets"]["data"]["href"] = "/sa-firms/private/occurrences.parquet"

        with self.assertRaisesRegex(CatalogError, "sa-firms/private"):
            self.discover()

    def test_rejects_invalid_coverage_with_item_context(self):
        self.documents[ITEM]["properties"]["firms:coverage"][PRODUCT] = [
            ["2025-01-06", "2025-01-02"]
        ]

        with self.assertRaisesRegex(CatalogError, "2025.json.*firms:coverage"):
            self.discover()

    def test_fetch_failure_reports_url_and_can_be_retried(self):
        with patch.dict(self.documents, clear=True):
            with patch.object(self.catalog, "_fetch_json", side_effect=URLError("offline")):
                with self.assertRaisesRegex(CatalogError, "catalog.json.*offline"):
                    self.discover()

        self.assertEqual(len(self.discover()), 1)
