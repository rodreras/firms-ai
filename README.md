# FIRMS Geospatial Structured Data Retrieval 


- Repo structure
```text
firms-ai/
├── AGENTS.md
├── README.md
├── pyproject.toml
├── .env.example
├── Dockerfile
│
├── src/
│   └── firms_ai/
│       ├── catalog.py
│       ├── geography.py
│       ├── queries.py
│       ├── statistics.py
│       ├── schemas.py
│       ├── tools.py
│       ├── config.py
│       │
│       ├── llm/
│       │   ├── client.py
│       │   ├── orchestration.py
│       │   └── system_prompt.md
│       │
│       └── app.py
│
├── data/
│   └── boundaries.parquet
│
├── tests/
│   ├── unit/
│   ├── integration/
│   └── fixtures/
│
└── evals/
    ├── questions.json
    └── evaluate.py
```

## Catalog discovery

Use `FirmsCatalog().discover(start, end)` with inclusive `datetime.date`
bounds to discover the published annual partitions. Each result includes the
STAC Item URL, resolved asset URLs, the requested date range for that Item,
and completed coverage intervals keyed by FIRMS product. Missing coverage
metadata yields an empty mapping. Callers should check coverage for the
requested date and product before interpreting detection counts.

The metadata cache defaults to five minutes per reader. Set `ttl_seconds=0`
to disable reuse.

Run the local catalog unit tests with
`PYTHONPATH=src python3 -m unittest discover -s tests/unit -v`.

## Administrative boundaries

`Admin1Boundaries.from_shapefile(path, source_version=...)` loads a local
Natural Earth 1:10m Admin-1 states and provinces shapefile. Supply a layer
scoped to the South American areas supported by the application, keep its
sidecar files together, and pass the release version used to prepare it.
The loader expects `name`, `admin`, and `iso_3166_2` fields and uses
`adm1_code` when the ISO code is unavailable.

Use `resolve("BR-AM")` or `resolve("Amazonas", country="Brazil")` to get
a validated EPSG:4326 polygon or multipolygon with source provenance.
An unknown identifier raises `LookupError`. An ambiguous match raises
`AmbiguousBoundaryError` with candidate codes and countries. Country and
biome boundaries require separate reference layers.

## Derived statistics

Use `mean_frp_mw(frp_sum_mw=..., frp_count=...)` with the sum in MW and the
count of non-null FRP measurements. Zero measurements yield `None`.

Use `compare_detection_counts(current, baseline)` with `DetectionPeriod`
records covering inclusive UTC dates. Supply counts for the same geography
and product, and set `coverage_complete` using the product's coverage metadata.
Historical periods must precede the current period, be disjoint, and match
its start month and day, end month and day, and duration. Each historical
period contributes equally to the baseline mean. The result includes the
signed difference in detections and a percent change, which is `None` for
a zero baseline. Retain the input windows and query provenance when reporting
the comparison.

## Daily occurrence queries

Call `daily_occurrences(catalog, boundary, start, end, product)` from
`firms_ai.queries` with a resolved Admin-1 boundary, inclusive UTC dates,
and one FIRMS product identifier such as `VIIRS_NOAA20_SP`. The default
date limit is 366 days. It returns one row per date with coverage, active-fire
detection counts, FRP summaries in megawatts, and catalog and asset URLs.
A covered day can have zero detections. An uncovered day has null metrics.
Points on the boundary count as inside.

The default DuckDB connection loads installed Spatial and HTTPFS extensions.
You can supply a configured connection for local fixtures or caller-managed
resource limits.

## Daily occurrence tool contract

`DailyOccurrencesRequest.from_dict(arguments)` validates a subdivision name
or code, optional country, inclusive UTC dates in `YYYY-MM-DD` format,
and one FIRMS product. `DailyOccurrencesRequest.json_schema()` describes
the arguments for tool registration. The geography resolver checks whether
the named subdivision is available.

`DailyOccurrencesResult(request, rows).to_dict()` produces a JSON-ready
payload with the requested scope, units, coverage, warnings, daily metrics,
and per-day source URLs. Its statuses distinguish success, complete coverage
with zero detections, partial coverage, and unavailable coverage.
`ToolErrorResult` provides JSON-ready invalid-request and execution-failure
statuses.

## Tool execution and settings

Construct `FirmsTools(boundaries)` with a loaded, South America-scoped
`Admin1Boundaries` resolver. Use `definitions()` to obtain the tool name,
description, and argument schema, and call
`execute("daily_occurrences", arguments)` to receive a JSON-ready result.
Successful query responses include the resolved subdivision and boundary
source alongside the daily coverage and FIRMS asset provenance.

`FirmsConfig.from_env()` reads the runtime limits. `FIRMS_MAX_DAYS` defaults
to 366 inclusive days and must be a positive integer.
`FIRMS_CATALOG_TTL_SECONDS` defaults to 300 seconds and accepts zero to
disable metadata caching. Pass a `FirmsConfig` explicitly to override the
environment. For local testing, the tool runner also accepts an injected
catalog and a caller-managed DuckDB connection.

## Model client and orchestration

Create `OpenAIClient(api_key, model)` with caller-managed configuration and
pass it to `Orchestrator(client, tools)`. Each registered `Tool` supplies
its description and argument schema, a parser, and an executor that
receives validated arguments and the remaining timeout in seconds.
Executors are responsible for enforcing that deadline during blocking work.

`Orchestrator.run(question)` returns the answer, usage, and application-owned
conversation history. Pass that history to the next `run` for follow-up
questions. `Limits` controls model rounds, tool calls, cumulative output
tokens, context size, tool output size, and elapsed time. The cumulative
input-token threshold uses the provider's reported usage after each call.

## Monthly, annual, and geographic queries

`period_occurrences(catalog, boundary, start, end, product, grain=...)`
groups detections into UTC months or years. Each row records its inclusive
dates, count, covered-day count, and annual STAC and Parquet provenance.
A partial bucket counts covered days only. A bucket with no covered days
has a null count. The date limit defaults to 4,392 days and can be lowered
with `max_days`.

Pass monthly rows to `summarize_monthly_detections` for the overall mean,
calendar-month averages with sample counts, and peak month-years. Pass
annual rows to `annual_detection_trend` for a descriptive slope in
detections per year. Both use only fully covered calendar periods,
including those with zero detections, and identify omitted periods.

`rank_geographies(catalog, boundaries, start, end, product)` ranks up to
64 supplied areas by detections over the same fully covered window.
Supply comparable boundaries at one geographic level. Matches in
multiple polygons go to the lowest matching boundary ID. Equal counts
share a rank and leave a gap. Incomplete coverage returns coverage
metadata without a ranking.

These interfaces accept resolved EPSG:4326 polygon boundaries.

## Interactive multi-year analysis

Run `uv run main.py --interactive` to query local GeoParquet boundaries.
The agent uses the five supplied geographic layers described in
`src/firms_ai/llm/geospatial_context.md`. The Legal Amazon is a separate
geography. To enable it, supply an official WGS 84 polygon layer as
`data/AmazoniaLegal.parquet` with a primary `geometry` column.

The `occurrence_series` tool supports monthly and annual series for one
resolved geography over up to 4,392 inclusive UTC days. Omit the satellite
and mode filters to sum all supported published products, or supply
`satellites` and `modes` to select specific products. Totals count published
records. SP and NRT can contribute separate records for the same observation.
Each bucket reports its product counts and covered days. Monthly summaries
use complete calendar months, and the annual trend slope is withheld when
the contributing product set changes.

The `rank_subdivisions` tool returns leading Admin-1 subdivisions of a
country for each fully covered requested month or year. The daily tool
retains its separate date limit.

To aggregate named states in one scan per annual asset, supply their names
or IDs as a `geography` list, with `country` when available. Each detection
is counted once per product across the union. Use `VIIRS` to select all
supported VIIRS platforms. For rankings, `allow_partial: true` returns
observed leaders for incomplete periods with explicit coverage flags.

Run `uv run main.py --check-data` to check public FIRMS GeoParquet metadata
without scanning detections or loading the model or its API key. If DuckDB reports missing extensions,
install them with the same project interpreter and run the check again.

```sh
uv run python - <<'PYTHON'
import duckdb

with duckdb.connect() as connection:
    for extension in ("spatial", "httpfs"):
        connection.install_extension(extension, repository_url="https://extensions.duckdb.org")
PYTHON
```
