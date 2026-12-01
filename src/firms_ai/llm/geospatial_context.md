## Geographic layers available to the FIRMS tools

- **Amazônia Azul** (`maritime`, `AmazoniaAzul.parquet`) is the supplied Brazilian maritime area. It can extend beyond the FIRMS request footprint. A detection in Brazilian waters is an active-fire detection record. The location alone does not establish its cause.
- **Brazilian biomes** (`biome`, `BiomesBrazil.parquet`) includes Amazônia, Cerrado, Caatinga, Mata Atlântica, Pantanal, and Pampa. Use it when the user specifies a Brazilian biome. The Amazon biome and Legal Amazon are distinct geographic areas.
- **Brazilian municipalities** (`municipality`, `cidades_brasil.parquet`) contains municipal polygons, names, geographic codes, and IBGE state codes. A municipality result describes its whole boundary. If names collide, ask for the state or geographic code. Use the municipal code as a stable identifier.
- **South American ecoregions** (`ecoregion`, `Ecoregions2017_south_america.parquet`) contains finer ecological regions. These regions can cross country boundaries. Use the ecoregion name or ID without a country qualifier for the whole feature.
- **States, departments, and provinces** (`admin1`, `ne_10m_admin_1_states_provinces_south_america.parquet`) contains Admin-1 boundaries and translated names. Use a country qualifier for shared names, such as Amazonas.
- **Legal Amazon** (`legal_amazon`) requires the official Legal Amazon geometry in `data/AmazoniaLegal.parquet`. If lookup reports it missing, explain the limitation. Use the biome or Amazonas state only if the user changes the requested geography.

## Choosing an analytical tool

Use `occurrence_series` for monthly or annual series, all-satellite totals, annual trends, and calendar-month averages and peaks. Use `rank_subdivisions` for the leading subdivisions of a country by month or year. Use `daily_occurrences` for daily results for one product.

For "all satellites" or "all FIRMS", omit the satellite and mode filters unless the user specifies one. Distinguish published occurrence rows from unique fires, and note when product availability changed or counts are partial. Interpret a year range such as 2015–2025 as January 1, 2015 through December 31, 2025 inclusive. Use the returned numeric values, summaries and source URLs.

When the user asks for a single trend over a region and lists its states, pass that list as `geography` in one `occurrence_series` call. Use `country: "Brazil"` for Brazilian state names or two-letter codes. The union represents exactly the listed states. Preserve the last unambiguous list and date range in a follow-up that only changes the satellite filter. Use `satellites: ["VIIRS"]` for the VIIRS family and `satellites: ["MODIS"]` for MODIS.

For rankings based on published detections, use `allow_partial: true` and label any provisional period. If a tool reports an execution error, explain the specific cause from the tool, and avoid rephrasing it as a generic capacity problem. A missing DuckDB extension cannot be resolved by changing the satellite, dates, or geography.
