"""Read-only discovery of the published FIRMS occurrences STAC assets."""

import json
import math
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date
from time import monotonic
from urllib.parse import urljoin, urlsplit
from urllib.request import HTTPRedirectHandler, build_opener

CATALOG_URL = "https://storage.googleapis.com/sa-firms/firms/catalog.json"
_BUCKET_PREFIX = "/sa-firms/firms/"
_ITEM_FILENAME = re.compile(r"(\d{4})\.json")


class CatalogError(RuntimeError):
    """Catalog metadata could not be fetched or interpreted."""


@dataclass(frozen=True)
class AnnualItem:
    """Published assets and inclusive coverage intervals for one annual partition."""

    year: int
    item_url: str
    assets: dict[str, str]
    requested_start: date
    requested_end: date
    products: tuple[str, ...]
    coverage: dict[str, tuple[tuple[date, date], ...]]
    request_bbox: tuple[float, float, float, float] | None = None


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _fetch_public_json(url: str) -> dict:
    with build_opener(_NoRedirect()).open(url, timeout=10) as response:
        return json.load(response)


def _resolve_url(base: str, href: str) -> str:
    url = urljoin(base, href)
    parts = urlsplit(url)
    if (
        parts.scheme != "https"
        or parts.netloc != "storage.googleapis.com"
        or not parts.path.startswith(_BUCKET_PREFIX)
        or not re.fullmatch(r"[A-Za-z0-9_./=-]+", parts.path)
        or any(segment in {".", ".."} for segment in parts.path.split("/"))
        or parts.query
        or parts.fragment
    ):
        raise CatalogError(f"Unsupported FIRMS URL {url!r} referenced by {base}")
    return url


def _links(document: dict, relation: str, url: str) -> list[str]:
    try:
        return [
            link["href"] for link in document["links"]
            if link["rel"] == relation and isinstance(link["href"], str)
        ]
    except (KeyError, TypeError) as error:
        raise CatalogError(f"Invalid STAC links at {url}: {error}") from error


def _date_range(start: str, end: str) -> tuple[date, date]:
    first, last = date.fromisoformat(start), date.fromisoformat(end)
    if first > last:
        raise ValueError(f"expected start on or before end, received {start} through {end}")
    return first, last


def _read_item(document: dict, year: int, url: str) -> AnnualItem:
    try:
        if document["id"] != str(year):
            raise ValueError(f"expected Item id {str(year)!r}, received {document['id']!r}")
        properties = document["properties"]
        requested_start, requested_end = _date_range(
            properties["firms:requested_start"], properties["firms:requested_end"]
        )
        products = properties["firms:products"]
        if not isinstance(products, list) or not all(isinstance(product, str) for product in products):
            raise ValueError(f"expected firms:products to be a list of strings, received {products!r}")
        raw_coverage = properties.get("firms:coverage", {})
        coverage = {
            product: tuple(_date_range(*interval) for interval in intervals)
            for product, intervals in raw_coverage.items()
        }
        bbox = properties.get("firms:request_bbox")
        if bbox is not None and (
            not isinstance(bbox, list) or len(bbox) != 4
            or any(type(value) not in (int, float) for value in bbox)
            or not (-180 <= bbox[0] <= bbox[2] <= 180 and -90 <= bbox[1] <= bbox[3] <= 90)
        ):
            raise ValueError(f"expected firms:request_bbox as [west, south, east, north], received {bbox!r}")
        raw_assets = document["assets"]
        if "data" not in raw_assets:
            raise ValueError("expected a data asset for the occurrences GeoParquet")
        assets = {
            key: _resolve_url(url, asset["href"])
            for key, asset in raw_assets.items()
        }
    except (AttributeError, KeyError, TypeError, ValueError) as error:
        raise CatalogError(f"Invalid annual Item at {url} (including firms:coverage): {error}") from error
    return AnnualItem(
        year=year,
        item_url=url,
        assets=assets,
        requested_start=requested_start,
        requested_end=requested_end,
        products=tuple(products),
        coverage=coverage,
        request_bbox=tuple(bbox) if bbox is not None else None,
    )


class FirmsCatalog:
    """Discover annual Items through the public catalog with a per-reader TTL."""

    def __init__(
        self,
        *,
        ttl_seconds: float = 300,
        fetch_json: Callable[[str], dict] = _fetch_public_json,
        clock: Callable[[], float] = monotonic,
    ) -> None:
        if not math.isfinite(ttl_seconds) or ttl_seconds < 0:
            raise ValueError(f"expected a finite nonnegative cache TTL, received {ttl_seconds!r}")
        self._ttl = ttl_seconds
        self._fetch_json = fetch_json
        self._clock = clock
        self._cache: dict[str, tuple[float, dict]] = {}

    def discover(self, start: date, end: date) -> tuple[AnnualItem, ...]:
        """Return published partitions intersecting the inclusive range, in year order."""
        if start > end:
            raise ValueError(f"expected start on or before end, received {start} through {end}")

        root = self._document(CATALOG_URL)
        for href in _links(root, "child", CATALOG_URL):
            collection_url = _resolve_url(CATALOG_URL, href)
            collection = self._document(collection_url)
            if collection.get("id") == "occurrences":
                break
        else:
            raise CatalogError(f"No occurrences collection found in {CATALOG_URL}")

        annual_links = {}
        for href in _links(collection, "item", collection_url):
            match = _ITEM_FILENAME.fullmatch(urlsplit(href).path.rsplit("/", 1)[-1])
            if match is None:
                raise CatalogError(f"Expected an annual Item link in {collection_url}, received {href!r}")
            year = int(match[1])
            if start.year <= year <= end.year:
                annual_links[year] = _resolve_url(collection_url, href)
        return tuple(
            _read_item(self._document(url), year, url)
            for year, url in sorted(annual_links.items())
        )

    def _document(self, url: str) -> dict:
        cached = self._cache.get(url)
        if cached is not None and self._clock() < cached[0]:
            return cached[1]
        try:
            document = self._fetch_json(url)
        except (OSError, ValueError) as error:
            raise CatalogError(f"Could not read FIRMS metadata from {url}: {error}") from error
        if not isinstance(document, dict):
            raise CatalogError(f"Expected a JSON object from {url}, received {type(document).__name__}")
        self._cache[url] = (self._clock() + self._ttl, document)
        return document
