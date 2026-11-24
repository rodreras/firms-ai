"""Resolve administrative boundaries from a local Natural Earth Admin-1 layer."""

from dataclasses import dataclass
from pathlib import Path
from unicodedata import normalize

import geopandas as gpd
from shapely.geometry import MultiPolygon, Polygon

_CRS = "EPSG:4326"


class AmbiguousBoundaryError(LookupError):
    """More than one administrative boundary matched the lookup."""


@dataclass(frozen=True)
class Admin1Boundary:
    code: str
    name: str
    country: str
    geometry: Polygon | MultiPolygon
    source_path: Path
    source_version: str
    crs: str = _CRS


def _text(value: object, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field} received {value!r}, expected a non-empty string")
    return value.strip()


def _key(value: str) -> str:
    return normalize("NFC", value.casefold())


class Admin1Boundaries:
    """Look up subdivisions within a supplied, geographically scoped layer."""

    def __init__(self, boundaries: tuple[Admin1Boundary, ...]) -> None:
        self._boundaries = boundaries

    @classmethod
    def from_shapefile(cls, path: Path, *, source_version: str) -> "Admin1Boundaries":
        """Load a local Admin-1 shapefile and convert its polygons to EPSG:4326."""
        path = Path(path)
        source_version = _text(source_version, "source_version")
        if path.suffix.lower() != ".shp" or not path.is_file():
            raise ValueError(f"Admin-1 source {path} must be an existing local .shp file")

        frame = gpd.read_file(path)
        required = {"iso_3166_2", "name", "admin"}
        missing = required.difference(frame.columns)
        if missing:
            raise ValueError(f"Admin-1 source {path} is missing columns {sorted(missing)}")
        if frame.crs is None:
            raise ValueError(f"Admin-1 source {path} must declare a CRS")
        if frame.empty:
            raise ValueError(f"Admin-1 source {path} must contain at least one boundary")

        boundaries = []
        codes = set()
        for index, row in frame.to_crs(_CRS).iterrows():
            context = f"{path} row {index}"
            code = row["iso_3166_2"]
            if not isinstance(code, str) or code.strip() in {"", "-99"}:
                code = row.get("adm1_code")
            code = _text(code, f"{context} subdivision code")
            if _key(code) in codes:
                raise ValueError(f"{context} has duplicate subdivision code {code!r}")
            name = _text(row["name"], f"{context} name")
            country = _text(row["admin"], f"{context} admin")
            geometry = row.geometry
            if (
                not isinstance(geometry, (Polygon, MultiPolygon))
                or geometry.is_empty
                or not geometry.is_valid
            ):
                raise ValueError(f"{context} ({code}) must contain a valid non-empty Polygon or MultiPolygon")
            west, south, east, north = geometry.bounds
            if not (-180 <= west <= east <= 180 and -90 <= south <= north <= 90):
                raise ValueError(f"{context} ({code}) has bounds outside EPSG:4326: {geometry.bounds!r}")
            boundaries.append(Admin1Boundary(code, name, country, geometry, path, source_version))
            codes.add(_key(code))
        return cls(tuple(boundaries))

    def resolve(self, identifier: str, *, country: str | None = None) -> Admin1Boundary:
        """Match a subdivision code or name, optionally within a named country."""
        key = _key(_text(identifier, "boundary identifier"))
        country_key = _key(_text(country, "country")) if country is not None else None
        matches = [
            boundary for boundary in self._boundaries
            if key in (_key(boundary.code), _key(boundary.name))
            and (country_key is None or country_key == _key(boundary.country))
        ]
        scope = f" in {country!r}" if country is not None else ""
        if not matches:
            raise LookupError(f"No Admin-1 boundary matched {identifier!r}{scope}")
        if len(matches) > 1:
            candidates = ", ".join(sorted(f"{b.code} ({b.country})" for b in matches))
            raise AmbiguousBoundaryError(
                f"Admin-1 boundary {identifier!r}{scope} matched multiple subdivisions: {candidates}"
            )
        return matches[0]
