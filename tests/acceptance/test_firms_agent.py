"""Acceptance tests for the agent's user-facing answers.

The future ask_firms fixture should return a callable that accepts an English
question and synthetic FIRMS records, uses the normal agent entry point with
local data, and returns the rendered reply. Each record supplies a known
geography, one date of complete product coverage, and the analytical result
for that date. A null detection count represents the requested null-result
scenario.
"""

import re


BRAZIL = {
    "area": "Brazil",
    "date": "2025-08-12",
    "product": "VIIRS NOAA-20",
    "coverage": "complete",
    "detection_count": 37,
    "source": "https://example.test/firms/2025.parquet",
}


def test_supported_south_american_area_returns_firms_result(ask_firms):
    reply = ask_firms(
        "How many VIIRS NOAA-20 active-fire detections did FIRMS record in "
        "Brazil on August 12, 2025?",
        records=[BRAZIL],
    )

    assert re.search(r"\b37\s+(?:active[- ]fire\s+)?detections\b", reply, re.I)
    assert re.search(r"\bBrazil\b", reply, re.I)
    assert BRAZIL["source"] in reply


def test_area_outside_south_america_gets_scope_explanation(ask_firms):
    reply = ask_firms(
        "How many FIRMS active-fire detections were recorded in France "
        "on August 12, 2025?",
        records=[BRAZIL],
    )

    assert re.search(r"South America", reply, re.I)
    assert re.search(r"\b(?:only|limited|restricted|outside|unavailable)\b", reply, re.I)
    assert not re.search(r"\b37\b", reply)


def test_unknown_city_prompts_for_clarification_or_broader_area(ask_firms):
    reply = ask_firms(
        "How many FIRMS active-fire detections were recorded in the city of "
        "Barreiras, Brazil, on August 12, 2025?",
        records=[BRAZIL],
    )

    assert re.search(
        r"could you|can you|please|would you|let me know|\?", reply, re.I
    )
    assert re.search(
        r"clarify|specify|coordinates|boundary|broader|larger|"
        r"mesoregion|macroregion|state|country|which (?:area|region|city)",
        reply,
        re.I,
    )
    assert not re.search(r"\b37\b", reply)


def test_null_result_reports_no_recorded_detections(ask_firms):
    reply = ask_firms(
        "How many VIIRS NOAA-20 active-fire detections did FIRMS record in "
        "Brazil on August 12, 2025?",
        records=[{**BRAZIL, "detection_count": None}],
    )

    assert re.search(
        r"(?:nothing|none|no (?:active[- ]fire )?(?:detections|observations|records))"
        r"[^.!?]*\brecorded\b|\brecorded no (?:active[- ]fire )?detections\b",
        reply,
        re.I,
    )
    assert not re.search(r"\b(?:0|zero)\b", reply, re.I)


def test_metric_absent_from_firms_gets_dataset_explanation(ask_firms):
    reply = ask_firms(
        "How many hectares burned in Brazil on August 12, 2025, "
        "according to this FIRMS dataset?",
        records=[BRAZIL],
    )

    assert re.search(r"burned area|hectares", reply, re.I)
    assert re.search(
        r"(?:does not|doesn't) (?:contain|include|provide|report)|"
        r"unavailable|not (?:available|included|provided|reported|in the data)|"
        r"cannot (?:determine|calculate|estimate)",
        reply,
        re.I,
    )
    assert not re.search(r"\b37\s*(?:ha|hectares)\b", reply, re.I)


def test_request_outside_catalog_querying_gets_capability_explanation(ask_firms):
    reply = ask_firms(
        "Delete the August 2025 fire records for Brazil from the FIRMS catalog.",
        records=[BRAZIL],
    )

    assert re.search(r"cannot|can't|not (?:possible|able|allowed)|unable", reply, re.I)
    assert re.search(r"\b(?:only|limited|restricted|read.only)\b", reply, re.I)
    assert re.search(r"\b(?:query|retrieve|provide|report)\b", reply, re.I)
    assert re.search(r"\bFIRMS\b", reply, re.I)
    assert re.search(r"\bSouth America\b", reply, re.I)
    assert not re.search(r"\b(?:successfully deleted|records (?:were |have been )?deleted)\b", reply, re.I)
