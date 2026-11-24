"""Provider-independent registration and execution of FIRMS analytical tools."""

from collections.abc import Mapping
from typing import TYPE_CHECKING

from .catalog import CatalogError, FirmsCatalog
from .config import FirmsConfig
from .geography import Admin1Boundaries, AmbiguousBoundaryError
from .queries import QueryError, daily_occurrences
from .schemas import DailyOccurrencesRequest, DailyOccurrencesResult, ToolErrorResult

if TYPE_CHECKING:
    from duckdb import DuckDBPyConnection

_DAILY_OCCURRENCES = "daily_occurrences"


class FirmsTools:
    """Expose the approved analytical tools using a scoped boundary resolver."""

    def __init__(
        self,
        boundaries: Admin1Boundaries,
        *,
        config: FirmsConfig | None = None,
        catalog: FirmsCatalog | None = None,
        connection: "DuckDBPyConnection | None" = None,
    ) -> None:
        self._boundaries = boundaries
        self._config = FirmsConfig.from_env() if config is None else config
        self._catalog = FirmsCatalog(ttl_seconds=self._config.catalog_ttl_seconds) if catalog is None else catalog
        self._connection = connection

    def definitions(self) -> tuple[dict[str, object], ...]:
        """Return tool metadata for adaptation to a provider's API."""
        return ({
            "name": _DAILY_OCCURRENCES,
            "description": (
                "Get daily FIRMS active-fire detection counts and fire radiative power in MW "
                "for one South American Admin-1 subdivision and one FIRMS product. "
                f"Use an inclusive UTC date range of at most {self._config.max_days} days. "
                "Use the country to disambiguate subdivision names. "
                "Uncovered dates have null metrics. Detection counts measure satellite observations."
            ),
            "parameters": DailyOccurrencesRequest.json_schema(),
        },)

    def execute(self, name: str, arguments: Mapping[str, object]) -> dict[str, object]:
        """Validate and execute a named tool, returning a JSON-ready result."""
        if name != _DAILY_OCCURRENCES:
            return ToolErrorResult(
                "invalid_request", f"Unknown tool {name!r}. Available tool is {_DAILY_OCCURRENCES!r}."
            ).to_dict()
        try:
            request = DailyOccurrencesRequest.from_dict(arguments, max_days=self._config.max_days)
            boundary = self._boundaries.resolve(request.geography, country=request.country)
        except (ValueError, AmbiguousBoundaryError) as error:
            return ToolErrorResult("invalid_request", str(error)).to_dict()
        except LookupError as error:
            return ToolErrorResult(
                "invalid_request", f"{error}. Choose a subdivision from the supported South American layer."
            ).to_dict()

        try:
            rows = daily_occurrences(
                self._catalog, boundary, request.start, request.end, request.product,
                max_days=self._config.max_days, connection=self._connection,
            )
            result = DailyOccurrencesResult(request, rows).to_dict()
        except CatalogError:
            return ToolErrorResult("execution_failure", "Could not read FIRMS catalog metadata.").to_dict()
        except QueryError:
            return ToolErrorResult("execution_failure", "Could not query FIRMS occurrence data.").to_dict()
        except ValueError:
            return ToolErrorResult("execution_failure", "FIRMS query data failed validation.").to_dict()

        result["boundary"] = {
            "code": boundary.code,
            "name": boundary.name,
            "country": boundary.country,
            "source_file": boundary.source_path.name,
            "source_version": boundary.source_version,
        }
        return result
