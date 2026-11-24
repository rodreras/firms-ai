import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

import geopandas as gpd
from shapely.geometry import Point, box

from firms_ai.geography import Admin1Boundaries, AmbiguousBoundaryError


class TestAdmin1Boundaries(unittest.TestCase):
    def setUp(self):
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / "ne_10m_admin_1_states_provinces.shp"
        self.frame = gpd.GeoDataFrame(
            {
                "iso_3166_2": ["BR-AM", "CO-AMA", "AR-N"],
                "name": ["Amazonas", "Amazonas", "Misiones"],
                "admin": ["Brazil", "Colombia", "Argentina"],
            },
            geometry=[box(-70, -5, -60, 0), box(-74, -4, -69, -1), box(-56, -28, -53, -25)],
            crs="EPSG:4326",
        )

    def load(self, frame):
        frame.to_file(self.path, encoding="UTF-8")
        return Admin1Boundaries.from_shapefile(self.path, source_version="fixture-v1")

    def test_resolves_code_with_geometry_and_provenance(self):
        boundary = self.load(self.frame.to_crs(3857)).resolve(" br-am ")
        self.assertEqual(boundary.code, "BR-AM")
        self.assertEqual(boundary.name, "Amazonas")
        self.assertEqual(boundary.country, "Brazil")
        self.assertEqual(boundary.crs, "EPSG:4326")
        self.assertTrue(boundary.geometry.covers(Point(-65, -2)))
        self.assertEqual(boundary.source_path, self.path)
        self.assertEqual(boundary.source_version, "fixture-v1")

    def test_resolves_name_with_country_qualifier(self):
        boundaries = self.load(self.frame)
        self.assertEqual(boundaries.resolve(" AMAZONAS ", country="colombia").code, "CO-AMA")
        self.assertEqual(boundaries.resolve("misiones").code, "AR-N")
        with self.assertRaisesRegex(LookupError, "BR-AM.*Colombia"):
            boundaries.resolve("BR-AM", country="Colombia")

    def test_reports_ambiguous_names_with_candidates(self):
        with self.assertRaisesRegex(AmbiguousBoundaryError, "BR-AM.*CO-AMA"):
            self.load(self.frame).resolve("Amazonas")

    def test_unknown_and_blank_names(self):
        boundaries = self.load(self.frame)
        with self.assertRaisesRegex(LookupError, "Barreiras"):
            boundaries.resolve("Barreiras")
        with self.assertRaisesRegex(ValueError, "non-empty"):
            boundaries.resolve(" ")

    def test_rejects_missing_crs_and_columns(self):
        with self.assertRaisesRegex(ValueError, "CRS"):
            self.load(self.frame.set_crs(None, allow_override=True))
        with self.assertRaisesRegex(ValueError, "iso_3166_2"):
            self.load(self.frame.drop(columns="iso_3166_2"))

    def test_rejects_non_polygonal_geometry(self):
        self.frame.geometry = [Point(-65, -2)] * 3
        with self.assertRaisesRegex(ValueError, "BR-AM.*Polygon"):
            self.load(self.frame)

    def test_uses_natural_earth_code_when_iso_code_is_missing(self):
        self.frame["adm1_code"] = ["BRA-1", "COL-2", "ARG-3"]
        self.frame.loc[0, "iso_3166_2"] = "-99"
        self.assertEqual(self.load(self.frame).resolve("BRA-1").name, "Amazonas")

    def test_rejects_duplicate_codes(self):
        self.frame.loc[1, "iso_3166_2"] = "br-am"
        with self.assertRaisesRegex(ValueError, "duplicate subdivision code"):
            self.load(self.frame)
