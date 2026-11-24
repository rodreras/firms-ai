## Understanding each dataset in `data/`


## AmazoniaAzul.parquet

- This is the waters Brazil owns. 
- It is refered to Amazonia Azul (Blue Amazon) because it has similar area when comparting to the Brazilian Amazon, and a lot of biodiversity as well.
- Usually we can see some FIRMS detection in Amazonia Azul because of oil and gas exploration.
- Only 1 column with area in sqkm.

## BiomesBrazil.parquet

- This file has the main 6 biomes from Brazil.
- These biomes are the broader biomes: Amazônia, Cerrado, Caatinga, Mata Atlântica, Pantanal and Pampa
- One biome have multiple ecoregions from Ecoregions2017_south_america.parquet, since this last one is more detailed
- When talking about Brazil, many times users will request this file.
- 2 columns with biome name and ID.

## cidades_brasil.parquet

- This file contains all the 5000+ municipalities in Brazil
- Users might request the amount of FIRMS occurrences in their city or the raking of cities with most detections.
- It is possible to aggregate by state or biome, for example.
- Multiple columns with the main ones being NOME, OBJECTID and UF (where it belongs to).

## Ecoregions2017_south_america.parquet

- 122 Ecoregions from all South America
- Breaks down ecological regions to a refined level
- Covers all South America, not only Brazil.
- There might be some changes in the boundaries when compared to BiomesBrazil.parquet, but it is related to the level of detail
- Multiple columns like OGC_FID, OBJECTID, ECO_NAME (name of the ecoregion), BIOME_NUM, REALM, ECO_ID

## ne_10m_admin_1_states_provinces_south_america.parquet

- All provinces and states from South America
- It has the abbreviation names, full name, which country belongs to
- Transation to multiple languages
