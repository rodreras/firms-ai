# Exploring South American fires with FIRMS

**Status: work in progress.** This command-line prototype answers questions about satellite active-fire detections in South America. Its goal is to let someone ask “Which department in Paraguay had the most detections last month?” without having to find satellite files, choose a boundary or write spatial SQL.

## How a question becomes an answer

1. **Interpret the question.** The Maritaca language model selects a registered Python tool for daily counts, monthly or annual series, or subdivision rankings. The tool validates the dates, geography and satellite filters.
2. **Find the data.** A STAC catalog indexes the annual FIRMS files on Google Cloud Storage and records coverage by product. The application resolves place names against local geographic boundaries. [Public FIRMS catalog](https://storage.googleapis.com/sa-firms/firms/catalog.json)
3. **Calculate and explain.** DuckDB reads the relevant GeoParquet files over HTTP. Its Spatial extension filters detections against the actual polygon. Python and SQL compute the metrics, then the model uses the results, coverage and source references to answer.

## Why this design?

The questions depend on dates, polygon boundaries and exact counts. Vector search can retrieve related text, but those counts require a spatial query. DuckDB can run that query directly on published files, avoiding the import and upkeep of a separate analytical database. A small registry of validated tools keeps the calculations testable without a model and gives the model a bounded set of operations.

## Ask the agent

These excerpts come from two live sessions with Maritaca. The project reads its Maritaca API key from `MARITACA_API` in the environment or in a local `.env` beside `main.py`.

**How many MODIS_NRT active-fire detections were recorded in Pará, Brazil, on November 25, 2026?** Maritaca called `daily_occurrences` and reported **3,784 detections**. The catalog marked the requested day as covered. Specifying MODIS near-real-time makes the product choice explicit. [2026 FIRMS catalog item](https://storage.googleapis.com/sa-firms/firms/occurrences/year=2026/2026.json)

![CLI excerpt showing the Pará question, the daily_occurrences tool call and Maritaca’s answer of 3,784 detections with one covered day](docs/images/chat-para.png)

**Which department in Paraguay recorded the most MODIS_SP detections in February 2024?** Maritaca called `rank_subdivisions` and reported **Presidente Hayes, with 619 detections**. The standard MODIS product covered all 29 days. [2024 FIRMS catalog item](https://storage.googleapis.com/sa-firms/firms/occurrences/year=2024/2024.json)

![CLI excerpt showing the Paraguay question, the rank_subdivisions tool call and Maritaca’s answer naming Presidente Hayes](docs/images/chat-paraguay.png)

## Technical challenges

- **Ambiguous geography.** Amazonas state, the Amazon biome and Brazil's Legal Amazon have different boundaries. The requested geography determines the polygon. A Legal Amazon query requires its own reference layer.
- **Changing satellite coverage.** Combining products can count the same observation more than once. The tools track covered days by product and withhold the annual trend slope when the contributing product set changes. Counts describe satellite detections, which can include repeat observations of a fire.
- **Response time.** A question can involve several model calls, a catalog lookup and a spatial query over remote files. The next step is to time each stage on the same set of questions to identify where users spend the most time waiting.
