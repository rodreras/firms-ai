import json
import unittest
from dataclasses import replace
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

import duckdb
from shapely import from_wkb
from shapely.geometry import box

from firms_ai.boundary_layers import BoundaryLayers
from firms_ai.catalog import AnnualItem
from firms_ai.geography import Admin1Boundaries, Admin1Boundary
from firms_ai.llm.client import ModelTurn, ToolCall
from firms_ai.llm.orchestration import Orchestrator
from firms_ai.tools import FirmsTools
from main import _registered_tools


class TestMultiYearTool(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(TemporaryDirectory()))
        self.connection = duckdb.connect(config={"autoinstall_known_extensions": False})
        self.addCleanup(self.connection.close)
        try:
            self.connection.execute("LOAD spatial")
        except duckdb.IOException:
            self.connection.create_function(
                "fixture_intersects", lambda a, b: from_wkb(a).intersects(from_wkb(b)),
                ["BLOB", "BLOB"], "BOOLEAN",
            )
            self.connection.execute("""
                CREATE MACRO ST_Intersects(a, b) AS fixture_intersects(ST_AsWKB(a), ST_AsWKB(b))
            """)
        products = ("MODIS_SP", "MODIS_NRT", "VIIRS_SNPP_SP")
        items = []
        for year in (2015, 2016):
            asset = self.folder / f"{year}.parquet"
            start, end = date(year, 1, 1), date(year, 12, 31)
            self.connection.execute("""
                COPY (
                    SELECT ?::DATE AS acq_date, source, longitude, 1.0 AS latitude,
                           geom::GEOMETRY AS geom
                    FROM (VALUES ('MODIS_SP', 1.0, 'POINT (1 1)'),
                                 ('MODIS_NRT', 1.0, 'POINT (1 1)'),
                                 ('VIIRS_SNPP_SP', 1.0, 'POINT (1 1)'),
                                 ('MODIS_SP', 9.0, 'POINT (9 1)'),
                                 ('MODIS_NRT', 1.0, NULL)) AS rows(source, longitude, geom)
                ) TO ? (FORMAT PARQUET)
            """, [start, str(asset)])
            covered = {product: ((start, end),) for product in products}
            if year == 2016:
                covered.pop("MODIS_NRT")
            items.append(AnnualItem(year, f"item-{year}", {"data": str(asset)}, start, end, products, covered))
        self.catalog = Mock()
        self.catalog.discover.return_value = tuple(items)
        areas = Admin1Boundaries((
            Admin1Boundary("X", "Fixture", "Brazil", box(0, 0, 2, 2), self.folder / "areas", "fixture"),
        ))
        self.tools = FirmsTools(areas, catalog=self.catalog, connection=self.connection, enable_period_tools=True)
        self.arguments = {
            "geography": "Fixture", "start": "2015-01-01", "end": "2016-12-31", "grain": "year",
        }

    def test_all_products_keep_breakdown_coverage_and_occurrence_row_semantics(self):
        result = self.tools.execute("occurrence_series", self.arguments)
        self.assertEqual(result["status"], "incomplete_coverage")
        self.assertEqual([row["detection_count"] for row in result["rows"]], [3, 2])
        self.assertEqual(result["rows"][0]["counts_by_product"], {
            "MODIS_SP": 1, "MODIS_NRT": 1, "VIIRS_SNPP_SP": 1,
        })
        self.assertIsNone(result["rows"][1]["counts_by_product"]["MODIS_NRT"])
        self.assertEqual(result["rows"][0]["covered_days_by_product"]["MODIS_SP"], 365)
        self.assertEqual([row["year"] for row in result["sources"]], [2015, 2016])

    def test_satellite_and_mode_filters_work_across_years(self):
        result = self.tools.execute("occurrence_series", {
            **self.arguments, "satellites": ["MODIS"], "modes": ["SP"],
        })
        self.assertEqual(result["status"], "success")
        self.assertEqual([row["counts_by_product"] for row in result["rows"]], [{"MODIS_SP": 1}] * 2)

    def test_invalid_selection_fails_before_catalog_discovery(self):
        result = self.tools.execute("occurrence_series", {**self.arguments, "modes": ["MODIS"]})
        self.assertEqual(result["status"], "invalid_request")
        self.catalog.discover.assert_not_called()

    def test_country_ranking_withholds_incomplete_period_and_uses_all_selected_products(self):
        west = Admin1Boundary("A", "West", "Paraguay", box(0, 0, 2, 2), self.folder / "areas", "fixture")
        east = Admin1Boundary("B", "East", "Paraguay", box(8, 0, 10, 2), self.folder / "areas", "fixture")
        boundaries = Mock(spec=BoundaryLayers)
        boundaries.subdivisions.return_value = (west, east)
        tools = FirmsTools(boundaries, catalog=self.catalog, connection=self.connection, enable_period_tools=True)

        result = tools.execute("rank_subdivisions", {**self.arguments, "geography": "Paraguay"})

        boundaries.subdivisions.assert_called_once_with("Paraguay")
        self.assertEqual(result["status"], "incomplete_coverage")
        self.assertEqual(result["rows"][0]["ranking"][0]["detection_count"], 3)
        self.assertEqual(result["rows"][0]["ranking"][0]["geography_id"], "A")
        self.assertEqual(result["rows"][1]["ranking"], [])

        observed = tools.execute("rank_subdivisions", {
            **self.arguments, "geography": "Paraguay", "allow_partial": True,
        })
        second_year = observed["rows"][1]
        self.assertEqual(observed["status"], "incomplete_coverage")
        self.assertFalse(second_year["coverage_complete"])
        self.assertEqual(second_year["ranking"][0]["detection_count"], 2)

    def test_orchestrator_delivers_multi_year_tool_output(self):
        def respond(instructions, history, tools, max_output_tokens, timeout):
            if len(history) == 1:
                self.assertIn("occurrence_series", {tool.name for tool in tools})
                return ModelTurn(calls=(ToolCall("annual", "occurrence_series", json.dumps(self.arguments)),))
            payload = json.loads(history[-1].output)
            self.assertEqual([(row["start"], row["detection_count"]) for row in payload["rows"]], [
                ("2015-01-01", 3), ("2016-01-01", 2),
            ])
            return ModelTurn(text="2015: 3 records. 2016: 2 records with incomplete coverage.")

        client = Mock()
        client.respond.side_effect = respond
        runner = Orchestrator(client, _registered_tools(self.tools), instructions="Use FIRMS tools.")

        answer = runner.run("Show all annual detections from 2015 to 2016 in Fixture.")

        self.assertEqual(answer.tool_calls, 1)
        self.assertIn("incomplete coverage", answer.text)

    def test_area_beyond_request_footprint_warns_even_with_full_temporal_coverage(self):
        self.catalog.discover.return_value = tuple(
            replace(item, request_bbox=(0.0, 0.0, 1.0, 1.0)) for item in self.catalog.discover.return_value
        )
        result = self.tools.execute("occurrence_series", {
            **self.arguments, "satellites": ["MODIS"], "modes": ["SP"],
        })
        self.assertEqual(result["status"], "incomplete_coverage")
        self.assertTrue(result["extends_outside_request_bbox"])

    def test_explicit_states_form_one_union_and_overlaps_count_once(self):
        first = Admin1Boundary("BR-AM", "Amazonas", "Brazil", box(0, 0, 2, 2), self.folder / "areas", "fixture")
        second = Admin1Boundary("BR-PA", "Pará", "Brazil", box(0.5, 0, 10, 2), self.folder / "areas", "fixture")
        boundaries = BoundaryLayers(self.folder)
        tools = FirmsTools(boundaries, catalog=self.catalog, connection=self.connection, enable_period_tools=True)
        resolved = {"BR-AM": first, "BR-PA": second, "Amazonas": first}
        with patch.object(boundaries, "resolve", side_effect=lambda name, **_: resolved[name]):
            result = tools.execute("occurrence_series", {
                **self.arguments, "geography": ["AM", "PA", "Amazonas"], "country": "Brazil",
                "kind": "admin1", "satellites": ["MODIS"], "modes": ["SP"],
            })

        self.assertEqual(result["status"], "success")
        self.assertEqual([row["detection_count"] for row in result["rows"]], [2, 2])
        self.assertEqual(result["boundary"]["member_ids"], ["BR-AM", "BR-PA"])
        self.catalog.discover.assert_called_once()

    def test_viirs_family_does_not_select_modis(self):
        result = self.tools.execute("occurrence_series", {**self.arguments, "satellites": ["VIIRS"]})
        self.assertEqual([row["detection_count"] for row in result["rows"]], [1, 1])
        self.assertEqual(result["rows"][0]["counts_by_product"], {"VIIRS_SNPP_SP": 1})
