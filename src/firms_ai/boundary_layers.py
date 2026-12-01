"""Resolve named geographies against the project's local GeoParquet layers."""

from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from unicodedata import combining, normalize

import duckdb
from pyproj import CRS
from shapely import from_wkb, union_all
from shapely.geometry import MultiPolygon, Polygon

from .geography import AmbiguousBoundaryError

KINDS = ("admin1", "municipality", "biome", "ecoregion", "maritime", "legal_amazon")
_ADMIN_CODE = "coalesce(nullif(nullif(trim(iso_3166_2), '-99'), ''), adm1_code)"
_ADMIN_ALIASES = f"{_ADMIN_CODE}, name, adm1_code, name_pt, name_es, name_en, abbrev"
_BRAZIL_UF_CODES = {
    "RO": "11", "AC": "12", "AM": "13", "RR": "14", "PA": "15", "AP": "16", "TO": "17",
    "MA": "21", "PI": "22", "CE": "23", "RN": "24", "PB": "25", "PE": "26", "AL": "27",
    "SE": "28", "BA": "29", "MG": "31", "ES": "32", "RJ": "33", "SP": "35", "PR": "41",
    "SC": "42", "RS": "43", "MS": "50", "MT": "51", "GO": "52", "DF": "53",
}
_ALIASES = {
    "amazon biome": "amazonia",
    "brazilian amazon biome": "amazonia",
    "bioma amazonia": "amazonia",
    "atlantic forest": "mata atlantica",
    "blue amazon": "amazonia azul",
    "brazilian waters": "amazonia azul",
    "aguas brasileiras": "amazonia azul",
    "legal amazon": "amazonia legal",
    "brazilian legal amazon": "amazonia legal",
    "brasil": "brazil",
    "paraguai": "paraguay",
}
# Only these fixed filenames and column expressions can reach the local reader.
_LAYERS = {
    "admin1": ("ne_10m_admin_1_states_provinces_south_america.parquet",
               _ADMIN_CODE, "name", "admin", _ADMIN_ALIASES),
    "municipality": ("cidades_brasil.parquet", "'BR-MUN-' || CD_GEOCODI",
                     "NOME", "'Brazil'", "NOME, CD_GEOCODI, 'BR-MUN-' || CD_GEOCODI"),
    "biome": ("BiomesBrazil.parquet", "'BR-BIOME-' || CD_Bioma",
              "Bioma", "'Brazil'", "Bioma, 'BR-BIOME-' || CD_Bioma"),
    "ecoregion": ("Ecoregions2017_south_america.parquet", "'ECO-' || ECO_ID",
                  "ECO_NAME", "NULL::VARCHAR", "ECO_NAME, 'ECO-' || ECO_ID"),
    "maritime": ("AmazoniaAzul.parquet", "'BR-AZUL'",
                 "'Amazônia Azul'", "'Brazil'", "'Amazônia Azul', 'BR-AZUL'"),
}


def _key(text: str) -> str:
    value = "".join(
        char for char in normalize("NFD", text.strip().casefold()) if not combining(char)
    )
    return _ALIASES.get(value, value)


@dataclass(frozen=True)
class LayerBoundary:
    code: str
    name: str
    country: str | None
    geometry: Polygon | MultiPolygon
    source_path: Path
    kind: str
    source_version: str = "local export; original release not recorded"
    crs: str = "EPSG:4326"
    member_ids: tuple[str, ...] = ()


class BoundaryLayers:
    def __init__(self, directory: Path) -> None:
        self._directory = directory

    def union_subdivisions(self, identifiers: Sequence[str], *, country: str | None) -> LayerBoundary:
        members = {}
        for identifier in identifiers:
            name = identifier
            if country and _key(country) == "brazil" and identifier.upper() in _BRAZIL_UF_CODES:
                name = f"BR-{identifier.upper()}"
            boundary = self.resolve(name, country=country, kind="admin1")
            members.setdefault(boundary.code, boundary)
        if not members:
            raise ValueError("An Admin-1 union requires at least one resolved boundary.")
        boundaries = tuple(members.values())
        codes = tuple(sorted(members))
        countries = {boundary.country for boundary in boundaries}
        return LayerBoundary(
            "+".join(codes), ", ".join(boundary.name for boundary in boundaries),
            next(iter(countries)) if len(countries) == 1 else None,
            union_all([boundary.geometry for boundary in boundaries]),
            boundaries[0].source_path, "admin1_union", boundaries[0].source_version, member_ids=codes,
        )

    def resolve(
        self, identifier: str, *, country: str | None = None, kind: str | None = None,
        subdivision: str | None = None,
    ) -> LayerBoundary:
        name = _key(identifier)
        if kind is not None and kind not in KINDS:
            raise ValueError(f"received geography kind {kind!r}, expected one of {KINDS!r}")
        if name in {"amazon", "brazilian amazon", "amazon region"}:
            raise AmbiguousBoundaryError("Specify the Amazon biome, Legal Amazon, or Amazonas state.")
        if name in {"amazonia legal", "br-legal-amazon"} or kind == "legal_amazon":
            if name not in {"amazonia legal", "br-legal-amazon"} or (country and _key(country) != "brazil"):
                raise LookupError(f"No Legal Amazon boundary matched {identifier!r} and country {country!r}.")
            return self._legal_amazon()
        if subdivision is not None and kind not in (None, "municipality"):
            raise ValueError("The subdivision qualifier applies to Brazilian municipalities.")

        if subdivision:
            state = subdivision.strip()
            if len(state) == 2 and state.isascii() and state.isalpha():
                state = f"BR-{state.upper()}"
            uf = self.resolve(state, country="Brazil", kind="admin1").code.removeprefix("BR-")
            uf_code = _BRAZIL_UF_CODES.get(uf)
        else:
            uf = None
        candidates = (kind,) if kind else (("municipality",) if uf else tuple(_LAYERS))
        matches = []
        with duckdb.connect(config={"autoinstall_known_extensions": False}) as connection:
            for candidate in candidates:
                filename, code, label, owner, aliases = _LAYERS[candidate]
                path = self._directory / filename
                if not path.is_file():
                    continue
                condition = f"list_contains(list_transform([{aliases}], lambda alias: strip_accents(lower(trim(alias)))), ?)"
                parameters = [str(path), name]
                if country:
                    condition += f" AND strip_accents(lower(trim({owner}))) = ?"
                    parameters.append(_key(country))
                if uf:
                    condition += " AND (upper(UF) = ? OR UF = ?)"
                    parameters.extend((uf, uf_code))
                matches.extend(
                    (candidate, path, row) for row in connection.execute(f"""
                        SELECT {code}, {label}, {owner}, ST_AsWKB(geometry), ST_CRS(geometry)
                        FROM read_parquet(?) WHERE {condition}
                    """, parameters).fetchall()
                )
        exact_matches = [
            entry for entry in matches if isinstance(entry[2][0], str) and _key(entry[2][0]) == name
        ]
        matches = exact_matches or matches
        if not matches:
            raise LookupError(f"No local boundary matched {identifier!r}. Specify its region type, country, or subdivision.")
        if len(matches) > 1:
            options = ", ".join(f"{row[1]} ({kind}, {row[0]})" for kind, _, row in matches[:8])
            raise AmbiguousBoundaryError(f"Multiple boundaries matched {identifier!r}: {options}. Specify the area ID.")
        selected, path, row = matches[0]
        return _boundary(selected, path, row)

    def subdivisions(self, country: str) -> tuple[LayerBoundary, ...]:
        path = self._directory / _LAYERS["admin1"][0]
        if not path.is_file():
            raise LookupError(f"Subdivision rankings require the local {path.name} layer.")
        with duckdb.connect(config={"autoinstall_known_extensions": False}) as connection:
            rows = connection.execute(f"""
                SELECT {_ADMIN_CODE}, name, admin, ST_AsWKB(geometry), ST_CRS(geometry)
                FROM read_parquet(?)
                WHERE strip_accents(lower(trim(admin))) = ?
                ORDER BY 1
            """, [str(path), _key(country)]).fetchall()
        if not rows:
            raise LookupError(f"No supported subdivisions found for country {country!r}.")
        return tuple(_boundary("admin1", path, row) for row in rows)

    def _legal_amazon(self) -> LayerBoundary:
        path = self._directory / "AmazoniaLegal.parquet"
        if not path.is_file():
            raise LookupError(
                "The Legal Amazon boundary is unavailable. Add the official layer as data/AmazoniaLegal.parquet "
                "with a geometry column. The Amazon biome is a separate supported geography."
            )
        with duckdb.connect(config={"autoinstall_known_extensions": False}) as connection:
            rows = connection.execute("""
                SELECT ST_AsWKB(geometry), ST_CRS(geometry) FROM read_parquet(?)
            """, [str(path)]).fetchall()
        if not rows:
            raise ValueError(f"{path.name} must contain at least one Legal Amazon polygon")
        polygons = [
            _boundary("legal_amazon", path, ("BR-LEGAL-AMAZON", "Amazônia Legal", "Brazil", wkb, crs))
            for wkb, crs in rows
        ]
        geometry = union_all([boundary.geometry for boundary in polygons])
        return LayerBoundary("BR-LEGAL-AMAZON", "Amazônia Legal", "Brazil", geometry, path, "legal_amazon")


def _boundary(
    kind: str, path: Path, row: tuple[str, str, str | None, bytes, str],
) -> LayerBoundary:
    code, name, country, wkb, definition = row
    if not isinstance(code, str) or not code.strip():
        raise ValueError(f"Boundary {name!r} in {path.name} must have a stable identifier.")
    if not definition or not CRS.from_user_input(definition).equals(CRS.from_epsg(4326), ignore_axis_order=True):
        raise ValueError(f"Boundary {code!r} in {path.name} must declare a WGS 84 CRS.")
    geometry = from_wkb(wkb)
    if (not isinstance(geometry, (Polygon, MultiPolygon)) or geometry.is_empty or not geometry.is_valid):
        raise ValueError(f"Boundary {code!r} in {path.name} must be a valid non-empty polygon.")
    return LayerBoundary(code, name, country, geometry, path, kind)
