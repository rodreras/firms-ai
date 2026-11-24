import unittest
from dataclasses import replace
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock

import duckdb
from pyproj import CRS
from shapely import from_wkb
from shapely.geometry import Polygon, box

from firms_ai.catalog import AnnualItem
from firms_ai.geography import Admin1Boundary
from firms_ai.queries import QueryError, check_occurrence_asset, daily_occurrences, period_occurrences, rank_geographies

DAY = date(2025, 1, 1)
ZERO_DAY = date(2025, 1, 2)
UNCOVERED_DAY = date(2025, 1, 3)
PRODUCT = "VIIRS_NOAA20_SP"


class TestDailyOccurrences(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(TemporaryDirectory())
        self.asset = str(Path(directory) / "occurrences.parquet")
        self.connection = duckdb.connect(config={"autoinstall_known_extensions": False})
        self.addCleanup(self.connection.close)
        try:
            self.connection.execute("LOAD spatial")
        except duckdb.IOException:
            # Exercise the Parquet read and SQL filters locally when Spatial is absent.
            self.connection.create_function(
                "fixture_intersects",
                lambda a, b: from_wkb(a).intersects(from_wkb(b)),
                ["BLOB", "BLOB"],
                "BOOLEAN",
            )
            self.connection.execute("""
                CREATE MACRO ST_Intersects(a, b) AS
                    fixture_intersects(ST_AsWKB(a), ST_AsWKB(b))
            """)
        self.connection.execute("""
            CREATE TABLE detections (
                acq_date DATE, source VARCHAR, longitude DOUBLE, latitude DOUBLE,
                frp DOUBLE, geom GEOMETRY
            )
        """)
        self.connection.executemany(
            "INSERT INTO detections VALUES (?, ?, ?, ?, ?, CAST(? AS GEOMETRY))",
            [
                (DAY, PRODUCT, 1, 1, 8, "POINT (1 1)"),
                (DAY, PRODUCT, 0, 0, 4, "POINT (0 0)"),
                (DAY, PRODUCT, 2, 1, None, "POINT (2 1)"),
                (DAY, PRODUCT, 3, 3, 16, "POINT (3 3)"),
                (DAY, PRODUCT, 8, 8, 16, "POINT (8 8)"),
                (DAY, PRODUCT, 1, 1, 16, None),
                (DAY, "MODIS_SP", 1, 1, 16, "POINT (1 1)"),
                (UNCOVERED_DAY, PRODUCT, 1, 1, 16, "POINT (1 1)"),
                (date(2024, 12, 31), PRODUCT, 1, 1, 16, "POINT (1 1)"),
            ],
        )
        self.connection.execute("COPY detections TO ? (FORMAT PARQUET)", [self.asset])
        self.boundary = Admin1Boundary(
            "TEST", "Fixture", "Fixture",
            Polygon(
                [(0, 0), (4, 0), (4, 4), (0, 4)],
                holes=[[(2, 2), (3.5, 2), (3.5, 3.5), (2, 3.5)]],
            ),
            Path(directory) / "boundaries.shp",
            "fixture",
        )
        self.catalog = Mock()
        self.catalog.discover.return_value = (
            AnnualItem(
                2025, "fixture-item", {"data": self.asset}, DAY, UNCOVERED_DAY,
                (PRODUCT,), {PRODUCT: ((DAY, ZERO_DAY),)},
            ),
        )

    def query(self, *, start=DAY, end=UNCOVERED_DAY, product=PRODUCT, boundary=None):
        return daily_occurrences(
            self.catalog, boundary or self.boundary, start, end, product,
            connection=self.connection,
        )

    def test_exact_spatial_product_and_temporal_filtering_with_frp(self):
        first, _, _ = self.query()

        self.assertEqual(first.day, DAY)
        self.assertEqual(first.product, PRODUCT)
        self.assertEqual(first.detection_count, 3)
        self.assertEqual(first.frp_count, 2)
        self.assertEqual(first.frp_sum_mw, 12)
        self.assertEqual(first.frp_mean_mw, 6)
        self.assertEqual(first.frp_max_mw, 8)
        self.assertEqual(first.item_url, "fixture-item")
        self.assertEqual(first.asset_url, self.asset)

    def test_covered_zero_is_distinct_from_uncovered_day(self):
        _, zero, uncovered = self.query()

        self.assertTrue(zero.covered)
        self.assertEqual(zero.detection_count, 0)
        self.assertEqual(zero.frp_count, 0)
        self.assertIsNone(zero.frp_mean_mw)
        self.assertFalse(uncovered.covered)
        self.assertIsNone(uncovered.detection_count)
        self.assertIsNone(uncovered.frp_count)
        self.assertEqual(uncovered.item_url, "fixture-item")

    def test_missing_item_returns_uncovered_without_opening_asset(self):
        self.catalog.discover.return_value = ()
        (row,) = self.query(start=DAY, end=DAY)

        self.assertFalse(row.covered)
        self.assertIsNone(row.detection_count)
        self.assertIsNone(row.item_url)

    def test_asset_check_reads_only_geoparquet_metadata(self):
        metadata_only = str(Path(self.asset).with_name("metadata-only.parquet"))
        self.connection.execute("""
            COPY (SELECT 'POINT (1 1)'::GEOMETRY AS geom) TO ? (FORMAT PARQUET)
        """, [metadata_only])
        self.catalog.discover.return_value[0].assets["data"] = metadata_only

        check_occurrence_asset(self.catalog.discover.return_value[0], connection=self.connection)

    def test_uncovered_product_does_not_open_asset(self):
        self.catalog.discover.return_value[0].assets["data"] = "missing.parquet"
        (row,) = self.query(start=DAY, end=DAY, product="MODIS_SP")

        self.assertFalse(row.covered)
        self.assertIsNone(row.detection_count)

    def test_frp_remains_null_when_detections_have_no_frp(self):
        boundary = replace(self.boundary, geometry=box(1.9, 0.9, 2.1, 1.1))
        (row,) = self.query(start=DAY, end=DAY, boundary=boundary)

        self.assertEqual(row.detection_count, 1)
        self.assertEqual(row.frp_count, 0)
        self.assertIsNone(row.frp_sum_mw)
        self.assertIsNone(row.frp_mean_mw)
        self.assertIsNone(row.frp_max_mw)

    def test_rejects_oversized_or_reversed_date_ranges_before_discovery(self):
        with self.assertRaisesRegex(ValueError, "366"):
            self.query(end=date(2026, 1, 2))
        with self.assertRaisesRegex(ValueError, "start"):
            self.query(start=ZERO_DAY, end=DAY)
        self.catalog.discover.assert_not_called()

    def test_rejects_invalid_product_before_discovery(self):
        with self.assertRaisesRegex(ValueError, "FIRMS product"):
            self.query(product="unknown")
        self.catalog.discover.assert_not_called()

    def test_rejects_boundary_with_projected_crs_before_discovery(self):
        with self.assertRaisesRegex(ValueError, "EPSG:3857.*EPSG:4326"):
            self.query(boundary=replace(self.boundary, crs="EPSG:3857"))
        self.catalog.discover.assert_not_called()

    def test_rejects_parquet_with_projected_geometry(self):
        projected = str(Path(self.asset).with_name("projected.parquet"))
        self.connection.execute("""
            COPY (
                SELECT ST_SetCRS('POINT (1 1)'::GEOMETRY, ?) AS geom
            ) TO ? (FORMAT PARQUET)
        """, [CRS.from_epsg(3857).to_json(), projected])
        self.catalog.discover.return_value[0].assets["data"] = projected

        with self.assertRaisesRegex(QueryError, "projected.parquet.*expected WGS 84"):
            self.query()

    def test_rejects_parquet_without_geospatial_metadata(self):
        plain = str(Path(self.asset).with_name("plain.parquet"))
        self.connection.execute("COPY (SELECT 1 AS geom) TO ? (FORMAT PARQUET)", [plain])
        self.catalog.discover.return_value[0].assets["data"] = plain

        with self.assertRaisesRegex(QueryError, "plain.parquet.*GeoParquet"):
            self.query()

    def test_reports_asset_context_on_read_failure(self):
        self.catalog.discover.return_value[0].assets["data"] = "missing.parquet"

        with self.assertRaisesRegex(QueryError, "missing.parquet"):
            self.query()

    def test_monthly_counts_mark_partial_zero_and_unavailable_coverage(self):
        item = self.catalog.discover.return_value[0]
        item.coverage[PRODUCT] = ((DAY, ZERO_DAY), (date(2025, 2, 1), date(2025, 2, 28)))
        january, february, march = period_occurrences(
            self.catalog, self.boundary, DAY, date(2025, 3, 31), PRODUCT,
            grain="month", connection=self.connection,
        )
        self.assertEqual((january.covered_days, january.requested_days, january.detection_count), (2, 31, 3))
        self.assertFalse(january.coverage_complete)
        self.assertTrue(february.coverage_complete)
        self.assertEqual(february.detection_count, 0)
        self.assertIsNone(march.detection_count)
        self.assertEqual(january.item_url, item.item_url)

    def test_yearly_query_crosses_partitions_and_keeps_unpublished_year(self):
        old_asset = str(Path(self.asset).with_name("2024.parquet"))
        self.connection.execute(
            "COPY (SELECT * FROM detections WHERE year(acq_date) = 2024) TO ? (FORMAT PARQUET)",
            [old_asset],
        )
        old_start, old_end = date(2024, 1, 1), date(2024, 12, 31)
        item = self.catalog.discover.return_value[0]
        self.catalog.discover.return_value = (
            AnnualItem(2024, "2024-item", {"data": old_asset}, old_start, old_end,
                       (PRODUCT,), {PRODUCT: ((old_start, old_end),)}),
            item,
        )
        rows = period_occurrences(
            self.catalog, self.boundary, old_start, date(2026, 12, 31), PRODUCT,
            grain="year", connection=self.connection,
        )
        self.assertEqual([row.start.year for row in rows], [2024, 2025, 2026])
        self.assertEqual([row.detection_count for row in rows], [1, 3, None])
        self.assertEqual([row.coverage_complete for row in rows], [True, False, False])
        self.assertEqual(rows[0].covered_days, 366)
        self.assertEqual(rows[0].asset_url, old_asset)

    def test_clipped_month_has_complete_request_coverage_but_is_not_calendar_month(self):
        (row,) = period_occurrences(
            self.catalog, self.boundary, DAY, ZERO_DAY, PRODUCT, grain="month",
            connection=self.connection,
        )
        self.assertTrue(row.coverage_complete)
        self.assertFalse(row.full_calendar_period)

    def test_ranking_counts_shared_boundary_point_once_and_includes_zeros(self):
        areas = (
            replace(self.boundary, code="B", geometry=box(1, 0, 2, 2)),
            replace(self.boundary, code="A", geometry=box(0, 0, 1, 2)),
            replace(self.boundary, code="C", geometry=box(5, 5, 6, 6)),
            replace(self.boundary, code="D", geometry=box(6, 6, 7, 7)),
        )
        result = rank_geographies(
            self.catalog, areas, DAY, ZERO_DAY, PRODUCT, connection=self.connection,
        )
        self.assertEqual(
            [(row.geography_id, row.detection_count, row.rank) for row in result.rows],
            [("A", 2, 1), ("B", 1, 2), ("C", 0, 3), ("D", 0, 3)],
        )
        self.assertEqual((result.covered_days, result.requested_days), (2, 2))
        self.assertEqual(result.sources, (("fixture-item", self.asset),))

    def test_ranking_without_complete_coverage_does_not_read_occurrence_asset(self):
        item = self.catalog.discover.return_value[0]
        item.assets["data"] = "missing.parquet"
        result = rank_geographies(
            self.catalog, (self.boundary,), DAY, UNCOVERED_DAY, PRODUCT,
            connection=self.connection,
        )
        self.assertEqual(result.rows, ())
        self.assertEqual((result.covered_days, result.requested_days), (2, 3))

    def test_extended_query_validates_grain_scope_and_unique_geography_ids(self):
        with self.assertRaisesRegex(ValueError, "grain"):
            period_occurrences(self.catalog, self.boundary, DAY, ZERO_DAY, PRODUCT, grain="day")
        with self.assertRaisesRegex(ValueError, "at most 1"):
            period_occurrences(
                self.catalog, self.boundary, DAY, ZERO_DAY, PRODUCT, grain="year", max_days=1,
            )
        with self.assertRaisesRegex(ValueError, "unique"):
            rank_geographies(self.catalog, (self.boundary, self.boundary), DAY, ZERO_DAY, PRODUCT)
        self.catalog.discover.assert_not_called()
