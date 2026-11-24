"""Exercise the occurrence query with the local boundary datasets."""

import unittest
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock

import duckdb
from pyproj import CRS
from shapely import from_wkb

from firms_ai.catalog import AnnualItem
from firms_ai.geography import Admin1Boundary
from firms_ai.queries import daily_occurrences, period_occurrences

DATA = Path(__file__).resolve().parents[2] / "data"
ADMIN = DATA / "ne_10m_admin_1_states_provinces_south_america.parquet"
ECOREGIONS = DATA / "Ecoregions2017_south_america.parquet"
DAY = date(2025, 8, 12)
PRODUCT = "VIIRS_NOAA20_SP"


@unittest.skipUnless(ADMIN.is_file() and ECOREGIONS.is_file(), "local boundary files are absent")
class TestBoundaryDataQueries(unittest.TestCase):
    def test_real_admin_and_ecoregion_polygons_select_different_detections(self):
        with TemporaryDirectory() as directory, duckdb.connect(
            config={"autoinstall_known_extensions": False}
        ) as connection:
            try:
                connection.execute("LOAD spatial")
            except duckdb.IOException:
                connection.create_function(
                    "fixture_intersects",
                    lambda a, b: from_wkb(a).intersects(from_wkb(b)),
                    ["BLOB", "BLOB"],
                    "BOOLEAN",
                )
                connection.execute("""
                    CREATE MACRO ST_Intersects(a, b) AS
                        fixture_intersects(ST_AsWKB(a), ST_AsWKB(b))
                """)
            (admin_geometry, admin_crs), = connection.execute("""
                SELECT ST_AsWKB(geometry), ST_CRS(geometry)
                FROM read_parquet(?) WHERE iso_3166_2 = 'BR-AM'
            """, [str(ADMIN)]).fetchall()
            (eco_geometry, eco_crs), = connection.execute("""
                SELECT ST_AsWKB(geometry), ST_CRS(geometry)
                FROM read_parquet(?) WHERE ECO_ID = 476
            """, [str(ECOREGIONS)]).fetchall()

            for definition in (admin_crs, eco_crs):
                self.assertTrue(
                    CRS.from_user_input(definition).equals(CRS.from_epsg(4326), ignore_axis_order=True)
                )
            admin = Admin1Boundary("BR-AM", "Amazonas", "Brazil", from_wkb(admin_geometry), ADMIN, "local")
            # The query consumes polygon and CRS fields. Ecoregion lookup is outside this fixture.
            ecoregion = SimpleNamespace(code="476", geometry=from_wkb(eco_geometry), crs="EPSG:4326")
            for boundary in (admin, ecoregion):
                self.assertTrue(boundary.geometry.is_valid)
                self.assertFalse(boundary.geometry.is_empty)

            points = [
                (admin.geometry.difference(ecoregion.geometry).representative_point(), 4),
                (ecoregion.geometry.difference(admin.geometry).representative_point(), 8),
                (admin.geometry.intersection(ecoregion.geometry).representative_point(), 16),
            ]
            connection.execute("""
                CREATE TABLE detections (
                    acq_date DATE, source VARCHAR, longitude DOUBLE, latitude DOUBLE,
                    frp DOUBLE, geom GEOMETRY
                )
            """)
            connection.executemany(
                "INSERT INTO detections VALUES (?, ?, ?, ?, ?, ST_GeomFromWKB(?))",
                [(DAY, PRODUCT, point.x, point.y, frp, point.wkb) for point, frp in points],
            )
            asset = str(Path(directory) / "occurrences.parquet")
            connection.execute("COPY detections TO ? (FORMAT PARQUET)", [asset])
            catalog = Mock()
            catalog.discover.return_value = (
                AnnualItem(2025, "fixture-item", {"data": asset}, DAY, DAY,
                           (PRODUCT,), {PRODUCT: ((DAY, DAY),)}),
            )

            for boundary, expected_frp in ((admin, 20), (ecoregion, 24)):
                with self.subTest(boundary=boundary.code):
                    (row,) = daily_occurrences(
                        catalog, boundary, DAY, DAY, PRODUCT, connection=connection
                    )
                    self.assertTrue(row.covered)
                    self.assertEqual(row.detection_count, 2)
                    self.assertEqual(row.frp_sum_mw, expected_frp)
                    (monthly,) = period_occurrences(
                        catalog, boundary, DAY, DAY, PRODUCT, grain="month", connection=connection
                    )
                    self.assertEqual(monthly.detection_count, row.detection_count)
                    self.assertFalse(monthly.full_calendar_period)
