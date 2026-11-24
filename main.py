"""Run three independent FIRMS examples with Maritaca."""

import os
import re
import shlex
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "src"))

import duckdb
from pyproj import CRS
from shapely import from_wkb

from firms_ai.geography import Admin1Boundaries, Admin1Boundary
from firms_ai.llm.client import MaritacaClient, ToolSpec
from firms_ai.llm.orchestration import OrchestrationError, Orchestrator, Tool
from firms_ai.tools import FirmsTools

EXAMPLES = (
    "What is the trend of detections by FIRMS from 2015 to 2025 in the Brazilian Amazon region?",
    "What's the paraguayan region with most FIRMS detection since 2020?",
    "What is the average of detections by FIRM in Mato Grosso do Sul since 2020? "
    "What is the month that we have more detection and least detection on average? "
    "What was the highest month-year?",
)
ADMIN_FILE = ROOT / "data" / "ne_10m_admin_1_states_provinces_south_america.parquet"
PROMPT_FILE = ROOT / "src" / "firms_ai" / "llm" / "system_prompt.md"


def _maritaca_key() -> str:
    value = os.environ.get("MARITACA_API", "").strip()
    if value:
        return value

    try:
        with (ROOT / ".env").open(encoding="utf-8") as dotenv:
            for line in dotenv:
                match = re.fullmatch(r"\s*(?:export\s+)?MARITACA_API\s*=\s*(.*)", line.rstrip("\r\n"))
                if match is None:
                    continue
                try:
                    parts = shlex.split(match[1], comments=True)
                except ValueError:
                    break
                if len(parts) == 1 and parts[0].strip():
                    return parts[0]
                break
    except FileNotFoundError:
        pass
    raise ValueError("Set MARITACA_API in the process environment or the project .env file.")


def _example_boundaries() -> Admin1Boundaries:
    with duckdb.connect(config={"autoinstall_known_extensions": False}) as connection:
        rows = connection.execute("""
            SELECT coalesce(nullif(nullif(trim(iso_3166_2), '-99'), ''), adm1_code),
                   name, admin, ST_AsWKB(geometry), ST_CRS(geometry)
            FROM read_parquet(?)
            WHERE admin IN ('Brazil', 'Paraguay')
        """, [str(ADMIN_FILE)]).fetchall()
    boundaries = []
    for code, name, country, wkb, crs in rows:
        geometry = from_wkb(wkb)
        if not crs or not CRS.from_user_input(crs).equals(CRS.from_epsg(4326), ignore_axis_order=True):
            raise ValueError(f"Boundary {code!r} in {ADMIN_FILE.name} must use WGS 84.")
        if (geometry is None or geometry.geom_type not in {"Polygon", "MultiPolygon"}
                or geometry.is_empty or not geometry.is_valid):
            print(f"Skipping boundary {code!r} in {ADMIN_FILE.name}: invalid polygon.", file=sys.stderr)
            continue
        boundaries.append(Admin1Boundary(code, name, country, geometry, ADMIN_FILE, "local export"))
    if not boundaries:
        raise ValueError(f"No example boundaries found in {ADMIN_FILE.name}.")
    return Admin1Boundaries(tuple(boundaries))


def _registered_tools(registry: FirmsTools) -> tuple[Tool, ...]:
    def register(spec: ToolSpec) -> Tool:
        # FirmsTools validates the JSON object using the configured date limit.
        def execute(arguments: dict[str, object], _remaining_seconds: float) -> dict[str, object]:
            return registry.execute(spec.name, arguments)

        return Tool(spec, lambda arguments: arguments, execute)

    return tuple(register(ToolSpec(**definition)) for definition in registry.definitions())


def main() -> int:
    try:
        client = MaritacaClient(_maritaca_key(), os.environ.get("MARITACA_MODEL", "sabia-4"))
        registry = FirmsTools(_example_boundaries())
        instructions = PROMPT_FILE.read_text(encoding="utf-8") + (
            "\nThe tools in this demo return daily results for one subdivision and one product "
            "over a bounded date range. The boundary layer in this demo covers Brazil and Paraguay. "
            "If a request requires a multi-year trend, ranking across subdivisions, or monthly "
            "summary beyond the available tools, explain the limitation and ask for a narrower scope. "
            "Do not combine or rank daily rows yourself, or substitute a subdivision for the "
            "Brazilian Amazon. Ask whether the user means the Brazilian portion of the Amazon biome "
            "or the Legal Amazon if the geographic scope is unclear."
        )
        runner = Orchestrator(client, _registered_tools(registry), instructions=instructions)
    except (ValueError, OSError, duckdb.Error) as error:
        print(f"Could not start FIRMS examples: {error}", file=sys.stderr)
        return 1

    failed = False
    for number, question in enumerate(EXAMPLES, start=1):
        print(f"\n{number}. {question}", flush=True)
        try:
            print(runner.run(question).text)
        except OrchestrationError as error:
            print(f"Example {number} failed: {error}", file=sys.stderr)
            failed = True
    return int(failed)


if __name__ == "__main__":
    raise SystemExit(main())
