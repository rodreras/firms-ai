"""Run FIRMS examples or chat interactively with Maritaca."""

import argparse
import os
import re
import shlex
import sys
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "src"))

import duckdb
from firms_ai.boundary_layers import BoundaryLayers
from firms_ai.catalog import CatalogError, FirmsCatalog
from firms_ai.llm.client import MaritacaClient, ToolSpec
from firms_ai.llm.orchestration import Limits, OrchestrationError, Orchestrator, Tool
from firms_ai.queries import QueryError, check_occurrence_asset
from firms_ai.tools import FirmsTools

EXAMPLES = (
    "How many FIRMS detections happened in Pará, Brazil, in November 25th 2026?",
    "Which department in Paraguay recorded the most MODIS_SP detections in February 2024?"
)
DATA = ROOT / "data"
ADMIN_FILE = DATA / "ne_10m_admin_1_states_provinces_south_america.parquet"
PROMPT_FILE = ROOT / "src" / "firms_ai" / "llm" / "system_prompt.md"


def _install_missing_extensions() -> None:
    with duckdb.connect() as connection:
        missing = connection.execute("""
            SELECT extension_name FROM duckdb_extensions()
            WHERE extension_name IN ('httpfs', 'spatial') AND NOT installed
            ORDER BY extension_name
        """).fetchall()
        for (extension,) in missing:
            connection.install_extension(extension, repository_url="https://extensions.duckdb.org")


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


def _example_boundaries() -> BoundaryLayers:
    return BoundaryLayers(DATA)


def _registered_tools(registry: FirmsTools, *, show_progress: bool = False) -> tuple[Tool, ...]:
    def register(spec: ToolSpec) -> Tool:
        # FirmsTools validates the JSON object using the configured date limit.
        def execute(arguments: dict[str, object], _remaining_seconds: float) -> dict[str, object]:
            if show_progress:
                print(f"Running FIRMS tool: {spec.name}", file=sys.stderr, flush=True)
            return registry.execute(spec.name, arguments)

        return Tool(spec, lambda arguments: arguments, execute)

    return tuple(register(ToolSpec(**definition)) for definition in registry.definitions())


def _chat(runner: Orchestrator) -> int:
    history = ()
    print("FIRMS chat. Type /quit or press Ctrl-D to exit.")
    try:
        while True:
            question = input("You> ").strip()
            if question == "/quit":
                return 0
            if not question:
                continue
            try:
                print("Waiting for Maritaca…", file=sys.stderr, flush=True)
                result = runner.run(question, history=history)
            except OrchestrationError as error:
                print(f"FIRMS could not answer: {error}", file=sys.stderr)
                continue
            history = result.history
            print(f"FIRMS> {result.text}")
    except (EOFError, KeyboardInterrupt):
        print()
        return 0


def _check_data() -> int:
    day = date(2024, 2, 1)
    catalog = FirmsCatalog()
    try:
        print("Checking the public STAC catalog…", flush=True)
        (item,) = catalog.discover(day, day)
        print(f"STAC catalog OK: {item.item_url}", flush=True)
        boundaries = _example_boundaries().subdivisions("Paraguay")
        print(f"Local Paraguay boundaries OK: {len(boundaries)} subdivisions", flush=True)
        print("Opening the public FIRMS GeoParquet footer…", flush=True)
        check_occurrence_asset(item)
        print("DuckDB extensions and public FIRMS GeoParquet metadata OK")
        return 0
    except (CatalogError, QueryError, ValueError, LookupError, OSError, duckdb.Error) as error:
        print(f"FIRMS data check failed: {error}", file=sys.stderr)
        return 1


def main(*, interactive: bool = False, check_data: bool = False) -> int:
    try:
        _install_missing_extensions()
        if check_data:
            return _check_data()
        client = MaritacaClient(_maritaca_key(), os.environ.get("MARITACA_MODEL", "sabia-4"))
        registry = FirmsTools(_example_boundaries(), enable_period_tools=True)
        instructions = PROMPT_FILE.read_text(encoding="utf-8")
        instructions += "\n\n" + PROMPT_FILE.with_name("geospatial_context.md").read_text(encoding="utf-8")
        runner = Orchestrator(
            client, _registered_tools(registry, show_progress=interactive), instructions=instructions,
            limits=Limits(timeout_seconds=180, max_tool_output_chars=110_000),
        )
    except (ValueError, OSError, duckdb.Error) as error:
        print(f"Could not start FIRMS: {error}", file=sys.stderr)
        return 1

    if interactive:
        return _chat(runner)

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
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("-i", "--interactive", action="store_true", help="start a conversation")
    modes.add_argument("--check-data", action="store_true", help="test public FIRMS data access without the model")
    arguments = parser.parse_args()
    raise SystemExit(main(interactive=arguments.interactive, check_data=arguments.check_data))
