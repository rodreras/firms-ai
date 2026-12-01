"""Provider-independent registration and execution of FIRMS analytical tools."""

from collections.abc import Mapping
from typing import TYPE_CHECKING

from .boundary_layers import BoundaryLayers
from .catalog import CatalogError, FirmsCatalog
from .config import FirmsConfig
from .geography import Admin1Boundaries, AmbiguousBoundaryError
from .multi_year import occurrence_series, rank_subdivisions
from .queries import DEFAULT_MAX_PERIOD_DAYS, MissingQueryExtension, QueryError, daily_occurrences
from .schemas import DailyOccurrencesRequest, DailyOccurrencesResult, OccurrenceSeriesRequest, ToolErrorResult

if TYPE_CHECKING:
    from duckdb import DuckDBPyConnection

_DAILY_OCCURRENCES = "daily_occurrences"
_OCCURRENCE_SERIES = "occurrence_series"
_RANK_SUBDIVISIONS = "rank_subdivisions"


class FirmsTools:
    """Expose the approved analytical tools using a scoped boundary resolver."""

    def __init__(
        self,
        boundaries: Admin1Boundaries | BoundaryLayers,
        *,
        config: FirmsConfig | None = None,
        catalog: FirmsCatalog | None = None,
        connection: "DuckDBPyConnection | None" = None,
        enable_period_tools: bool = False,
    ) -> None:
        self._boundaries = boundaries
        self._config = FirmsConfig.from_env() if config is None else config
        self._catalog = FirmsCatalog(ttl_seconds=self._config.catalog_ttl_seconds) if catalog is None else catalog
        self._connection = connection
        self._enable_period_tools = enable_period_tools

    def definitions(self) -> tuple[dict[str, object], ...]:
        """Return tool metadata for adaptation to a provider's API."""
        daily = {
            "name": _DAILY_OCCURRENCES,
            "description": (
                "Get daily FIRMS active-fire detection counts and fire radiative power in MW "
                "for one supported South American boundary and one FIRMS product. "
                f"Use an inclusive UTC date range of at most {self._config.max_days} days. "
                "Use the country or stable geography ID to disambiguate a name. "
                "Uncovered dates have null metrics. Detection counts measure satellite observations."
            ),
            "parameters": DailyOccurrencesRequest.json_schema(),
        }
        if not self._enable_period_tools:
            return (daily,)
        definitions = (daily, {
            "name": _OCCURRENCE_SERIES,
            "description": (
                "Query monthly or annual FIRMS detection-record totals and coverage by product. "
                f"Supports multi-year ranges up to {DEFAULT_MAX_PERIOD_DAYS} inclusive UTC days. "
                "Omit satellites and modes for all published products. Use grain year for annual "
                "trends and month for seasonality and peak month-years. Pass a geography list to "
                "aggregate multiple states in a single query. Use the exact geography kind "
                "and optional country or subdivision qualifier. Null means unavailable coverage."
            ),
            "parameters": OccurrenceSeriesRequest.json_schema(),
        })
        if not isinstance(self._boundaries, BoundaryLayers):
            return definitions
        rank_schema = OccurrenceSeriesRequest.json_schema()
        rank_schema["properties"]["geography"] = {"type": "string", "description": "Country name."}
        for field in ("country", "kind", "subdivision"):
            del rank_schema["properties"][field]
        rank_schema["properties"]["allow_partial"] = {
            "type": "boolean", "description": "Report observed leaders with explicit incomplete-coverage flags."
        }
        return (*definitions, {
            "name": _RANK_SUBDIVISIONS,
            "description": (
                "Return the leading Admin-1 subdivisions of one country for each month or year. "
                "Use the country name as geography. Omit satellites and modes for all published "
                "products. Set allow_partial to report observed leaders for partially covered periods."
            ),
            "parameters": rank_schema,
        })

    def execute(self, name: str, arguments: Mapping[str, object]) -> dict[str, object]:
        """Validate and execute a named tool, returning a JSON-ready result."""
        rank = name == _RANK_SUBDIVISIONS and isinstance(self._boundaries, BoundaryLayers)
        series = self._enable_period_tools and (name == _OCCURRENCE_SERIES or rank)
        if name != _DAILY_OCCURRENCES and not series:
            return ToolErrorResult(
                "invalid_request", f"Unknown tool {name!r}. Available tool is {_DAILY_OCCURRENCES!r}."
            ).to_dict()
        try:
            allow_partial = False
            if rank and isinstance(arguments, Mapping):
                arguments = dict(arguments)
                allow_partial = arguments.pop("allow_partial", False)
                if type(allow_partial) is not bool:
                    raise ValueError("allow_partial must be a boolean.")
            request = (
                OccurrenceSeriesRequest.from_dict(arguments, max_days=DEFAULT_MAX_PERIOD_DAYS)
                if series else DailyOccurrencesRequest.from_dict(arguments, max_days=self._config.max_days)
            )
            if rank:
                if not isinstance(request.geography, str) or any((request.country, request.kind, request.subdivision)):
                    raise ValueError("For subdivision rankings, supply only the country as geography.")
                subdivisions = self._boundaries.subdivisions(request.geography)
            elif isinstance(request.geography, tuple):
                if not isinstance(self._boundaries, BoundaryLayers):
                    raise ValueError("Admin-1 unions require the GeoParquet boundary resolver.")
                boundary = self._boundaries.union_subdivisions(request.geography, country=request.country)
            elif isinstance(request, OccurrenceSeriesRequest) and isinstance(self._boundaries, BoundaryLayers):
                boundary = self._boundaries.resolve(
                    request.geography, country=request.country, kind=request.kind, subdivision=request.subdivision,
                )
            else:
                boundary = self._boundaries.resolve(request.geography, country=request.country)
        except (ValueError, AmbiguousBoundaryError) as error:
            return ToolErrorResult("invalid_request", str(error)).to_dict()
        except LookupError as error:
            return ToolErrorResult(
                "invalid_request", str(error)
            ).to_dict()

        try:
            if rank:
                return rank_subdivisions(
                    self._catalog, subdivisions, request,
                    connection=self._connection, allow_partial=allow_partial,
                )
            if isinstance(request, OccurrenceSeriesRequest):
                result = occurrence_series(self._catalog, boundary, request, connection=self._connection)
            else:
                rows = daily_occurrences(
                    self._catalog, boundary, request.start, request.end, request.product,
                    max_days=self._config.max_days, connection=self._connection,
                )
                result = DailyOccurrencesResult(request, rows).to_dict()
        except CatalogError:
            return {**ToolErrorResult("execution_failure", "Could not read FIRMS catalog metadata.").to_dict(),
                    "error_code": "catalog_read_failed"}
        except MissingQueryExtension as error:
            return {**ToolErrorResult("execution_failure", str(error)).to_dict(),
                    "error_code": "duckdb_extension_missing"}
        except QueryError:
            return {**ToolErrorResult(
                "execution_failure", "DuckDB could not read or query the FIRMS occurrences. "
                "Run `uv run main.py --check-data` for details.",
            ).to_dict(), "error_code": "occurrence_query_failed"}
        except ValueError:
            return ToolErrorResult("execution_failure", "FIRMS query data failed validation.").to_dict()

        result["boundary"] = {
            "code": boundary.code,
            "name": boundary.name,
            "country": boundary.country,
            "source_file": boundary.source_path.name,
            "source_version": boundary.source_version,
        }
        if isinstance(self._boundaries, BoundaryLayers):
            result["boundary"]["kind"] = boundary.kind
            if boundary.member_ids:
                result["boundary"]["member_ids"] = list(boundary.member_ids)
        return result
