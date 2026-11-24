import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

import duckdb

from firms_ai.boundary_layers import BoundaryLayers

DATA = Path(__file__).resolve().parents[2] / "data"


@unittest.skipUnless((DATA / "AmazoniaAzul.parquet").exists(), "local boundary files are absent")
class TestBoundaryLayers(unittest.TestCase):
    def test_resolves_all_five_supplied_layers(self):
        catalog = BoundaryLayers(DATA)
        for name, kind in (
            ("Mato Grosso do Sul", "admin1"), ("Manaus", "municipality"),
            ("Amazon biome", "biome"), ("Madeira-Tapajós moist forests", "ecoregion"),
            ("Blue Amazon", "maritime"),
        ):
            with self.subTest(name=name):
                result = catalog.resolve(name, kind=kind)
                self.assertTrue(result.geometry.is_valid)
                self.assertEqual(result.kind, kind)

    def test_legal_amazon_cannot_resolve_to_amazon_biome(self):
        catalog = BoundaryLayers(DATA)
        if not (DATA / "AmazoniaLegal.parquet").exists():
            with self.assertRaisesRegex(LookupError, "AmazoniaLegal.parquet"):
                catalog.resolve("Legal Amazon", country="Brazil")

    def test_paraguay_subdivisions_are_available_for_ranking(self):
        boundaries = BoundaryLayers(DATA).subdivisions("Paraguay")
        self.assertIn("PY-ASU", {boundary.code for boundary in boundaries})
        self.assertTrue(all(boundary.country == "Paraguay" for boundary in boundaries))

    def test_municipality_resolves_with_state_abbreviation(self):
        result = BoundaryLayers(DATA).resolve("Manaus", kind="municipality", subdivision="AM")
        self.assertTrue(result.code.startswith("BR-MUN-"))

    def test_eight_requested_brazilian_states_resolve_as_one_geometry(self):
        result = BoundaryLayers(DATA).union_subdivisions(
            ("AM", "PA", "MA", "RR", "RO", "AP", "MT", "AC", "AM"), country="Brazil",
        )
        self.assertEqual(len(result.member_ids), 8)
        self.assertIn("BR-AP", result.member_ids)
        self.assertTrue(result.geometry.is_valid)


class TestLegalAmazonLayer(unittest.TestCase):
    def test_explicit_local_layer_resolves_and_unions_features(self):
        with TemporaryDirectory() as directory, duckdb.connect() as connection:
            folder = Path(directory)
            asset = folder / "AmazoniaLegal.parquet"
            connection.execute("""
                COPY (
                    SELECT shape::GEOMETRY AS geometry
                    FROM (VALUES ('POLYGON ((0 0,1 0,1 1,0 1,0 0))'),
                                 ('POLYGON ((1 0,2 0,2 1,1 1,1 0))')) AS shapes(shape)
                ) TO ? (FORMAT PARQUET)
            """, [str(asset)])
            result = BoundaryLayers(folder).resolve("Amazônia Legal")

        self.assertEqual(result.code, "BR-LEGAL-AMAZON")
        self.assertEqual(result.source_path, asset)
        self.assertEqual(result.geometry.area, 2)
