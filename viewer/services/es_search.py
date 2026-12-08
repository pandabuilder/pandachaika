"""Faceted Elasticsearch search over the archive and gallery indexes, for the ``/api/v1/?es-search=`` command.

The client never sends Elasticsearch queries: it sends search parameters, and this module builds the query from a
fixed list of fields per index. That is what keeps the search read-only and lets the server decide what each caller
sees:

- Anonymous callers only ever match public documents. The visibility filter is part of the query, so it also limits
  the facet counts and range bounds, not only the hits. Authenticated callers see every indexed document, like on
  ``/es-index/`` and ``/es-gallery-index/``, and can filter on ``public``.
- Only the listed fields can be filtered, sorted, aggregated or returned, and some only to authenticated callers.
- The text search uses ``simple_query_string`` on fixed fields: it can't target other fields and never fails to parse.

Facets are multi-select: values of one facet are OR-ed, different facets are AND-ed, and each facet's counts ignore
its own selection (the selections go in ``post_filter``, and each aggregation applies the other selections), so a
facet keeps listing its other values after one is picked. Tags are AND-ed and part of the main query, so the tag facet
lists the tags that occur together with the selected ones.
"""

import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timezone
from typing import Any

from django.conf import settings
from django.urls import reverse

MAX_QUERY_LENGTH = 500
MAX_TAGS = 100
MAX_FACET_VALUES = 50
DEFAULT_LIMIT = 24
MAX_LIMIT = 100
DEFAULT_TAG_FACET_SIZE = 60
MAX_TAG_FACET_SIZE = 200
MAX_TAG_FILTER_LENGTH = 100
TEXT_FIELDS = ("title^3", "title_jpn^3", "title_suggest", "tags.full^2", "tags.name")


class SearchParamError(ValueError):
    """A search parameter that can't be used. The message is meant for the API caller."""

    def __init__(self, message: str, param: str) -> None:
        super().__init__(message)
        self.param = param


@dataclass(frozen=True)
class Facet:
    """A keyword (or boolean) field the results can be filtered and counted by."""

    name: str
    field: str
    label: str
    size: int = 20
    boolean: bool = False
    auth_only: bool = False


@dataclass(frozen=True)
class RangeFilter:
    """A numeric or date field filtered with ``<name>_from`` / ``<name>_to``, whose bounds are returned."""

    name: str
    field: str
    label: str
    kind: str  # "number", "integer" or "date"
    auth_only: bool = False


@dataclass(frozen=True)
class SortOption:
    name: str
    field: str
    label: str
    auth_only: bool = False


@dataclass(frozen=True)
class SearchIndex:
    kind: str
    index_setting: str
    item_url_name: str
    facets: tuple[Facet, ...]
    ranges: tuple[RangeFilter, ...]
    sorts: tuple[SortOption, ...]
    default_sort: str
    default_sort_authenticated: str
    source_fields: tuple[str, ...]
    auth_source_fields: tuple[str, ...] = field(default=())

    @property
    def index_name(self) -> str:
        return str(getattr(settings, self.index_setting))

    def facets_for(self, authenticated: bool) -> tuple[Facet, ...]:
        return tuple(f for f in self.facets if authenticated or not f.auth_only)

    def ranges_for(self, authenticated: bool) -> tuple[RangeFilter, ...]:
        return tuple(r for r in self.ranges if authenticated or not r.auth_only)

    def sorts_for(self, authenticated: bool) -> tuple[SortOption, ...]:
        return tuple(s for s in self.sorts if authenticated or not s.auth_only)

    def source_for(self, authenticated: bool) -> list[str]:
        return [*self.source_fields, *(self.auth_source_fields if authenticated else ())]


RELEVANCE = SortOption("relevance", "_score", "Best match")
PUBLIC_FACET = Facet("public", "public", "Public", size=2, boolean=True, auth_only=True)

ARCHIVE_INDEX = SearchIndex(
    kind="archive",
    index_setting="ES_INDEX_NAME",
    item_url_name="viewer:archive",
    facets=(
        Facet("category", "category", "Category"),
        Facet("source_type", "source_type", "Source"),
        Facet("reason", "reason", "Reason", size=30),
        PUBLIC_FACET,
    ),
    ranges=(
        RangeFilter("size", "size", "File size", "integer"),
        RangeFilter("image_count", "image_count", "Images", "integer"),
        RangeFilter("posted", "original_date", "Posted", "date"),
        RangeFilter("published", "public_date", "Published", "date"),
        RangeFilter("created", "create_date", "Added", "date", auth_only=True),
    ),
    sorts=(
        RELEVANCE,
        SortOption("public_date", "public_date", "Published"),
        SortOption("original_date", "original_date", "Posted"),
        SortOption("create_date", "create_date", "Added", auth_only=True),
        SortOption("size", "size", "File size"),
        SortOption("image_count", "image_count", "Images"),
    ),
    default_sort="public_date",
    default_sort_authenticated="create_date",
    source_fields=(
        "title",
        "title_jpn",
        "thumbnail",
        "tags",
        "size",
        "image_count",
        "category",
        "source_type",
        "reason",
        "original_date",
        "public_date",
    ),
    auth_source_fields=("create_date", "public"),
)

GALLERY_INDEX = SearchIndex(
    kind="gallery",
    index_setting="ES_GALLERY_INDEX_NAME",
    item_url_name="viewer:gallery",
    facets=(
        Facet("category", "category", "Category"),
        Facet("provider", "provider", "Provider"),
        Facet("reason", "reason", "Reason", size=30),
        Facet("uploader", "uploader", "Uploader", size=30),
        Facet("expunged", "expunged", "Expunged", size=2, boolean=True),
        Facet("disowned", "disowned", "Disowned", size=2, boolean=True),
        PUBLIC_FACET,
    ),
    ranges=(
        RangeFilter("size", "size", "File size", "integer"),
        RangeFilter("image_count", "image_count", "Images", "integer"),
        RangeFilter("rating", "rating", "Rating", "number"),
        RangeFilter("posted", "posted_date", "Posted", "date"),
        RangeFilter("created", "create_date", "Added", "date", auth_only=True),
    ),
    sorts=(
        RELEVANCE,
        SortOption("posted_date", "posted_date", "Posted"),
        SortOption("create_date", "create_date", "Added", auth_only=True),
        SortOption("size", "size", "File size"),
        SortOption("image_count", "image_count", "Images"),
        SortOption("rating", "rating", "Rating"),
    ),
    default_sort="posted_date",
    default_sort_authenticated="create_date",
    source_fields=(
        "title",
        "title_jpn",
        "thumbnail",
        "tags",
        "size",
        "image_count",
        "category",
        "provider",
        "reason",
        "uploader",
        "rating",
        "posted_date",
        "source_url",
        "expunged",
        "disowned",
    ),
    auth_source_fields=("create_date", "public"),
)

INDEXES: dict[str, SearchIndex] = {ARCHIVE_INDEX.kind: ARCHIVE_INDEX, GALLERY_INDEX.kind: GALLERY_INDEX}


@dataclass
class SearchRequest:
    index: SearchIndex
    authenticated: bool
    q: str = ""
    tags: list[str] = field(default_factory=list)
    exclude_tags: list[str] = field(default_factory=list)
    # facet name -> (included values, excluded values)
    facets: dict[str, tuple[list[str], list[str]]] = field(default_factory=dict)
    # range name -> (from, to), already validated
    ranges: dict[str, tuple[Any, Any]] = field(default_factory=dict)
    sort: str = ""
    order: str = "desc"
    page: int = 1
    limit: int = DEFAULT_LIMIT
    tag_facet_size: int = DEFAULT_TAG_FACET_SIZE
    tag_filter: str = ""
    include_aggregations: bool = True


def _single(params: Mapping[str, Any], name: str) -> str:
    getter = getattr(params, "get", None)
    value = getter(name, "") if getter else ""
    return str(value or "").strip()


def _multi(params: Mapping[str, Any], name: str) -> list[str]:
    """Values of a repeated parameter (``?category=a&category=b``)."""
    getlist = getattr(params, "getlist", None)
    values = getlist(name) if getlist else ([params[name]] if name in params else [])
    return [str(v).strip() for v in values if str(v).strip()]


def _parse_int(value: str, param: str, minimum: int, maximum: int, default: int) -> int:
    if not value:
        return default
    try:
        number = int(value)
    except ValueError:
        raise SearchParamError(f"{param} must be an integer.", param) from None
    return max(minimum, min(maximum, number))


def _parse_range_value(value: str, range_filter: RangeFilter, param: str) -> Any:
    if not value:
        return None
    if range_filter.kind == "date":
        try:
            if len(value) == 10:
                return date.fromisoformat(value).isoformat()
            return datetime.fromisoformat(value).isoformat()
        except ValueError:
            raise SearchParamError(f"{param} must be a date (YYYY-MM-DD).", param) from None
    try:
        number = float(value)
    except ValueError:
        raise SearchParamError(f"{param} must be a number.", param) from None
    if not math.isfinite(number):
        raise SearchParamError(f"{param} must be a number.", param)
    if range_filter.kind == "integer":
        return int(number)
    return number


def _split_tags(values: Sequence[str]) -> tuple[list[str], list[str]]:
    included: list[str] = []
    excluded: list[str] = []
    for raw in values:
        for tag in raw.split(","):
            tag = tag.strip()
            if not tag or tag == "-":
                continue
            target = excluded if tag.startswith("-") else included
            value = tag[1:] if tag.startswith("-") else tag
            if value not in target:
                target.append(value)
    return included, excluded


def parse_search_request(index: SearchIndex, params: Mapping[str, Any], authenticated: bool) -> SearchRequest:
    """Validate the query string parameters of a search. Raises SearchParamError."""
    request = SearchRequest(index=index, authenticated=authenticated)

    request.q = _single(params, "q")
    if len(request.q) > MAX_QUERY_LENGTH:
        raise SearchParamError(f"q is limited to {MAX_QUERY_LENGTH} characters.", "q")

    request.tags, request.exclude_tags = _split_tags(_multi(params, "tag"))
    if len(request.tags) + len(request.exclude_tags) > MAX_TAGS:
        raise SearchParamError(f"At most {MAX_TAGS} tags per search.", "tag")

    for facet in index.facets_for(authenticated):
        values = _multi(params, facet.name)
        if not values:
            continue
        if len(values) > MAX_FACET_VALUES:
            raise SearchParamError(f"At most {MAX_FACET_VALUES} {facet.name} values per search.", facet.name)
        included = [v for v in values if not v.startswith("-")]
        excluded = [v[1:] for v in values if v.startswith("-") and len(v) > 1]
        if facet.boolean:
            for value in (*included, *excluded):
                if value not in ("true", "false"):
                    raise SearchParamError(f"{facet.name} must be true or false.", facet.name)
        request.facets[facet.name] = (included, excluded)

    for range_filter in index.ranges_for(authenticated):
        start = _parse_range_value(_single(params, f"{range_filter.name}_from"), range_filter, f"{range_filter.name}_from")
        end = _parse_range_value(_single(params, f"{range_filter.name}_to"), range_filter, f"{range_filter.name}_to")
        if start is not None or end is not None:
            request.ranges[range_filter.name] = (start, end)

    sorts = {s.name: s for s in index.sorts_for(authenticated)}
    sort = _single(params, "sort")
    if sort and sort not in sorts:
        raise SearchParamError(f"sort must be one of: {', '.join(sorts)}.", "sort")
    request.sort = sort or (index.default_sort_authenticated if authenticated else index.default_sort)

    order = _single(params, "order") or "desc"
    if order not in ("asc", "desc"):
        raise SearchParamError("order must be asc or desc.", "order")
    request.order = order

    request.page = _parse_int(_single(params, "page"), "page", 1, 1_000_000, 1)
    request.limit = _parse_int(_single(params, "limit"), "limit", 1, MAX_LIMIT, DEFAULT_LIMIT)
    request.tag_facet_size = _parse_int(
        _single(params, "tag_facet_size"), "tag_facet_size", 0, MAX_TAG_FACET_SIZE, DEFAULT_TAG_FACET_SIZE
    )
    request.tag_filter = _single(params, "tag_filter")[:MAX_TAG_FILTER_LENGTH]
    request.include_aggregations = _single(params, "aggs") not in ("0", "false", "no")
    return request


def _bool_value(value: str) -> bool:
    return value == "true"


def _facet_query(facet: Facet, included: list[str], excluded: list[str]) -> dict[str, Any] | None:
    clauses: dict[str, Any] = {}
    if included:
        values: list[Any] = [_bool_value(v) for v in included] if facet.boolean else included
        clauses["filter"] = [{"terms": {facet.field: values}}]
    if excluded:
        values = [_bool_value(v) for v in excluded] if facet.boolean else excluded
        clauses["must_not"] = [{"terms": {facet.field: values}}]
    return {"bool": clauses} if clauses else None


def _range_query(range_filter: RangeFilter, start: Any, end: Any) -> dict[str, Any]:
    bounds: dict[str, Any] = {}
    if start is not None:
        bounds["gte"] = start
    if end is not None:
        bounds["lte"] = end
    if range_filter.kind == "date":
        # A day given alone covers the whole day.
        if isinstance(end, str) and len(end) == 10:
            bounds["lte"] = f"{end}||/d"
    return {"range": {range_filter.field: bounds}}


def _tag_include_pattern(text: str) -> str:
    """A Lucene regexp matching terms that contain ``text``, case-insensitively for ASCII letters."""
    parts = []
    for char in text.lower():
        if char.isascii() and char.isalpha():
            parts.append(f"[{char}{char.upper()}]")
        elif re.match(r"[\w ]", char):
            parts.append(char)
        else:
            parts.append("\\" + char)
    return ".*" + "".join(parts) + ".*"


def _and(queries: Sequence[dict[str, Any]]) -> dict[str, Any]:
    if not queries:
        return {"match_all": {}}
    if len(queries) == 1:
        return queries[0]
    return {"bool": {"filter": list(queries)}}


def _base_query(request: SearchRequest) -> dict[str, Any]:
    """Text, tags and visibility: what every hit and every aggregation is limited to."""
    must: list[dict[str, Any]] = []
    if request.q:
        must.append(
            {
                "simple_query_string": {
                    "query": request.q,
                    "fields": list(TEXT_FIELDS),
                    "default_operator": "and",
                    "lenient": True,
                }
            }
        )
    filters: list[dict[str, Any]] = []
    if not request.authenticated:
        filters.append({"term": {"public": True}})
    for tag in request.tags:
        filters.append({"term": {"tags.full": tag}})
    must_not = [{"terms": {"tags.full": request.exclude_tags}}] if request.exclude_tags else []

    bool_query: dict[str, Any] = {"must": must or [{"match_all": {}}]}
    if filters:
        bool_query["filter"] = filters
    if must_not:
        bool_query["must_not"] = must_not
    return {"bool": bool_query}


def _selections(request: SearchRequest) -> dict[str, dict[str, Any]]:
    """Selections of facets and ranges, keyed ``facet:<name>`` / ``range:<name>``."""
    index = request.index
    selections: dict[str, dict[str, Any]] = {}
    facets = {f.name: f for f in index.facets_for(request.authenticated)}
    for name, (included, excluded) in request.facets.items():
        facet_query = _facet_query(facets[name], included, excluded)
        if facet_query:
            selections[f"facet:{name}"] = facet_query
    ranges = {r.name: r for r in index.ranges_for(request.authenticated)}
    for name, (start, end) in request.ranges.items():
        selections[f"range:{name}"] = _range_query(ranges[name], start, end)
    return selections


def build_search_body(request: SearchRequest) -> dict[str, Any]:
    """The search request body (``query``, ``post_filter``, ``aggs``, ``sort``, ``from``, ``size``, ``_source``)."""
    index = request.index
    query = _base_query(request)
    # Applied to the hits and to every aggregation but their own.
    selections = _selections(request)
    facets = {f.name: f for f in index.facets_for(request.authenticated)}
    ranges = {r.name: r for r in index.ranges_for(request.authenticated)}

    sorts = {s.name: s for s in index.sorts_for(request.authenticated)}
    sort_field = sorts[request.sort].field
    sort: list[Any] = [{sort_field: {"order": request.order}}]
    if sort_field != "_score":
        sort[0][sort_field]["missing"] = "_last"
    elif request.q == "":
        # Every document scores the same without a text query: fall back to the default order.
        default_field = sorts[index.default_sort_authenticated if request.authenticated else index.default_sort].field
        sort.append({default_field: {"order": "desc", "missing": "_last"}})

    window = int(getattr(settings, "MAX_RESULT_WINDOW", 10000))
    start = (request.page - 1) * request.limit
    if start + request.limit > window:
        start = max(0, window - request.limit)

    body: dict[str, Any] = {
        "query": query,
        "sort": sort,
        "from": start,
        "size": request.limit,
        "_source": index.source_for(request.authenticated),
        "track_total_hits": True,
    }
    if selections:
        body["post_filter"] = _and(list(selections.values()))

    if request.include_aggregations:
        aggs: dict[str, Any] = {}

        def others(key: str | None) -> dict[str, Any]:
            return _and([q for k, q in selections.items() if k != key])

        for facet in facets.values():
            terms: dict[str, Any] = {"field": facet.field, "size": facet.size}
            if not facet.boolean:
                terms["shard_size"] = max(facet.size * 3, 50)
                # Rows without a value index an empty string, which can't be picked as a filter.
                terms["exclude"] = [""]
            aggs[f"facet_{facet.name}"] = {"filter": others(f"facet:{facet.name}"), "aggs": {"values": {"terms": terms}}}
        if request.tag_facet_size:
            tag_terms: dict[str, Any] = {"field": "tags.full", "size": request.tag_facet_size}
            if request.tag_filter:
                tag_terms["include"] = _tag_include_pattern(request.tag_filter)
            aggs["facet_tags"] = {"filter": others(None), "aggs": {"values": {"terms": tag_terms}}}
        for range_filter in ranges.values():
            aggs[f"range_{range_filter.name}"] = {
                "filter": others(f"range:{range_filter.name}"),
                "aggs": {"bounds": {"stats": {"field": range_filter.field}}},
            }
        aggs["totals"] = {
            "filter": others(None),
            "aggs": {"size": {"sum": {"field": "size"}}, "image_count": {"sum": {"field": "image_count"}}},
        }
        body["aggs"] = aggs
    return body


def _bucket_value(facet: Facet, bucket: Mapping[str, Any]) -> str:
    if facet.boolean:
        return str(bucket.get("key_as_string") or ("true" if bucket.get("key") else "false"))
    return str(bucket["key"])


def _item_url(index: SearchIndex, pk: str) -> str:
    try:
        return reverse(index.item_url_name, args=[int(pk)])
    except Exception:
        return f"/{index.kind}/{pk}/"


def _range_bound(range_filter: RangeFilter, stats: Mapping[str, Any], key: str) -> Any:
    if stats.get(key) is None:
        return None
    if range_filter.kind == "date":
        return stats.get(f"{key}_as_string") or stats.get(key)
    if range_filter.kind == "integer":
        return int(stats[key])
    return stats[key]


def format_search_response(request: SearchRequest, body: Mapping[str, Any], raw: Mapping[str, Any]) -> dict[str, Any]:
    index = request.index
    hits_section = raw.get("hits", {})
    total = hits_section.get("total", 0)
    total_count = int(total["value"] if isinstance(total, Mapping) else total)
    window = int(getattr(settings, "MAX_RESULT_WINDOW", 10000))
    reachable = min(total_count, window)
    num_pages = math.ceil(reachable / request.limit) if reachable else 0
    page = (body["from"] // request.limit) + 1 if num_pages else 1

    hits = []
    for hit in hits_section.get("hits", []):
        source = dict(hit.get("_source") or {})
        hit_id = str(hit["_id"])
        item: dict[str, Any] = {"id": int(hit_id) if hit_id.isdigit() else hit_id, "url": _item_url(index, hit_id)}
        for key in index.source_for(request.authenticated):
            item[key] = source.get(key)
        hits.append(item)

    response: dict[str, Any] = {
        "index": index.kind,
        "authenticated": request.authenticated,
        "total": total_count,
        "page": page,
        "limit": request.limit,
        "num_pages": num_pages,
        "max_result_window": window,
        "truncated": total_count > window,
        "took": raw.get("took"),
        "sort": request.sort,
        "order": request.order,
        "hits": hits,
    }

    aggs = raw.get("aggregations") or {}
    if aggs:
        facets: dict[str, list[dict[str, Any]]] = {}
        for facet in index.facets_for(request.authenticated):
            included, excluded = request.facets.get(facet.name, ([], []))
            buckets = aggs.get(f"facet_{facet.name}", {}).get("values", {}).get("buckets", [])
            values = []
            seen = set()
            for bucket in buckets:
                value = _bucket_value(facet, bucket)
                seen.add(value)
                values.append(
                    {
                        "value": value,
                        "count": bucket["doc_count"],
                        "selected": value in included,
                        "excluded": value in excluded,
                    }
                )
            # Selected values stay listed even when nothing matches them anymore, so they can be removed.
            for value in (*included, *excluded):
                if value not in seen:
                    values.append({"value": value, "count": 0, "selected": value in included, "excluded": value in excluded})
            facets[facet.name] = values
        if "facet_tags" in aggs:
            tag_buckets = aggs["facet_tags"].get("values", {}).get("buckets", [])
            facets["tags"] = [
                {
                    "value": str(b["key"]),
                    "count": b["doc_count"],
                    "selected": str(b["key"]) in request.tags,
                    "excluded": str(b["key"]) in request.exclude_tags,
                }
                for b in tag_buckets
            ]
        response["facets"] = facets

        ranges: dict[str, dict[str, Any]] = {}
        for range_filter in index.ranges_for(request.authenticated):
            stats = aggs.get(f"range_{range_filter.name}", {}).get("bounds", {})
            start, end = request.ranges.get(range_filter.name, (None, None))
            ranges[range_filter.name] = {
                "min": _range_bound(range_filter, stats, "min"),
                "max": _range_bound(range_filter, stats, "max"),
                "from": start,
                "to": end,
            }
        response["ranges"] = ranges

        totals = aggs.get("totals", {})
        response["totals"] = {
            "size": int(totals.get("size", {}).get("value") or 0),
            "image_count": int(totals.get("image_count", {}).get("value") or 0),
        }
    return response


def describe_index(index: SearchIndex, authenticated: bool) -> dict[str, Any]:
    """What a caller can filter and sort by on this index, for building the search form."""
    return {
        "index": index.kind,
        "facets": [{"name": f.name, "label": f.label, "boolean": f.boolean} for f in index.facets_for(authenticated)],
        "ranges": [{"name": r.name, "label": r.label, "kind": r.kind} for r in index.ranges_for(authenticated)],
        "sorts": [{"name": s.name, "label": s.label} for s in index.sorts_for(authenticated)],
        "default_sort": index.default_sort_authenticated if authenticated else index.default_sort,
    }


def _run(client: Any, request: SearchRequest, body: Mapping[str, Any]) -> Mapping[str, Any]:
    kwargs = {k: v for k, v in body.items() if k not in ("from", "_source")}
    raw = client.search(index=request.index.index_name, from_=body["from"], source=body["_source"], **kwargs)
    return raw.body if hasattr(raw, "body") else raw


def execute_search(client: Any, request: SearchRequest) -> dict[str, Any]:
    body = build_search_body(request)
    raw = _run(client, request, body)
    total = raw.get("hits", {}).get("total", 0)
    total_count = int(total["value"] if isinstance(total, Mapping) else total)
    reachable = min(total_count, int(getattr(settings, "MAX_RESULT_WINDOW", 10000)))
    if reachable and body["from"] >= reachable:
        # Past the last page (the results changed, or a hand-written page number): answer with the last page.
        request.page = math.ceil(reachable / request.limit)
        last_page_body = build_search_body(replace(request, include_aggregations=False))
        hits = _run(client, request, last_page_body).get("hits", {})
        raw = {**raw, "hits": hits}
        body = last_page_body
    response = format_search_response(request, body, raw)
    response["schema"] = describe_index(request.index, request.authenticated)
    return response


# Histogram: how many of the matching items fall in each year, month... of a date field, optionally split by the
# values of a facet or by tag.

HISTOGRAM_INTERVALS = ("year", "quarter", "month", "week", "day")
DEFAULT_HISTOGRAM_INTERVAL = "year"
MAX_HISTOGRAM_BUCKETS = 3000
DEFAULT_STACK_SIZE = 8
MAX_STACK_SIZE = 8
TAGS_STACK = "tags"


@dataclass
class HistogramRequest:
    search: SearchRequest
    field: RangeFilter
    interval: str
    stack_name: str = ""
    stack_field: str = ""
    stack_boolean: bool = False
    # Items can have several values (tags): the stacks then count values, not items, and there's no "other".
    stack_multi_valued: bool = False
    stack_filter: str = ""
    stack_size: int = DEFAULT_STACK_SIZE


def histogram_stacks(index: SearchIndex, authenticated: bool) -> list[dict[str, str]]:
    return [{"name": TAGS_STACK, "label": "Tags"}] + [
        {"name": f.name, "label": f.label} for f in index.facets_for(authenticated)
    ]


def parse_histogram_request(index: SearchIndex, params: Mapping[str, Any], authenticated: bool) -> HistogramRequest:
    search = parse_search_request(index, params, authenticated)
    search.include_aggregations = False
    dates = {r.name: r for r in index.ranges_for(authenticated) if r.kind == "date"}
    field_name = _single(params, "field") or next(iter(dates))
    if field_name not in dates:
        raise SearchParamError(f"field must be one of: {', '.join(dates)}.", "field")
    interval = _single(params, "interval") or DEFAULT_HISTOGRAM_INTERVAL
    if interval not in HISTOGRAM_INTERVALS:
        raise SearchParamError(f"interval must be one of: {', '.join(HISTOGRAM_INTERVALS)}.", "interval")
    request = HistogramRequest(search=search, field=dates[field_name], interval=interval)

    stack = _single(params, "stack")
    if stack == TAGS_STACK:
        request.stack_name, request.stack_field, request.stack_multi_valued = TAGS_STACK, "tags.full", True
    elif stack:
        facets = {f.name: f for f in index.facets_for(authenticated)}
        if stack not in facets:
            names = [s["name"] for s in histogram_stacks(index, authenticated)]
            raise SearchParamError(f"stack must be one of: {', '.join(names)}.", "stack")
        request.stack_name, request.stack_field = stack, facets[stack].field
        request.stack_boolean = facets[stack].boolean
    request.stack_filter = _single(params, "stack_filter")[:MAX_TAG_FILTER_LENGTH]
    request.stack_size = _parse_int(_single(params, "stack_size"), "stack_size", 1, MAX_STACK_SIZE, DEFAULT_STACK_SIZE)
    return request


def _histogram_query(request: HistogramRequest) -> dict[str, Any]:
    # No post_filter here: every selection limits the counted items.
    return _and([_base_query(request.search), *_selections(request.search).values()])


def _stack_terms(request: HistogramRequest) -> dict[str, Any]:
    terms: dict[str, Any] = {"field": request.stack_field, "size": request.stack_size}
    if not request.stack_boolean:
        terms["exclude"] = [""]
    if request.stack_filter:
        terms["include"] = _tag_include_pattern(request.stack_filter)
    return terms


def build_histogram_overview_body(request: HistogramRequest) -> dict[str, Any]:
    """First request: the total, the date bounds (to size the histogram) and the values to stack by."""
    aggs: dict[str, Any] = {"bounds": {"stats": {"field": request.field.field}}}
    if request.stack_field:
        aggs["stacks"] = {"terms": _stack_terms(request)}
    return {"query": _histogram_query(request), "size": 0, "track_total_hits": True, "aggs": aggs}


def build_histogram_body(request: HistogramRequest, stack_values: Sequence[Any]) -> dict[str, Any]:
    histogram: dict[str, Any] = {
        "date_histogram": {
            "field": request.field.field,
            "calendar_interval": request.interval,
            "format": "yyyy-MM-dd",
            "min_doc_count": 0,
        }
    }
    if request.stack_field and stack_values:
        # The same values in every bar, so a value keeps its color (a boolean only has the two).
        terms: dict[str, Any] = {"field": request.stack_field, "size": len(stack_values)}
        if not request.stack_boolean:
            terms["include"] = list(stack_values)
        histogram["aggs"] = {"stacks": {"terms": terms}}
    return {"query": _histogram_query(request), "size": 0, "aggs": {"histogram": histogram}}


def estimate_buckets(interval: str, start: datetime, end: datetime) -> int:
    if interval == "year":
        return end.year - start.year + 1
    months = (end.year - start.year) * 12 + end.month - start.month + 1
    if interval == "quarter":
        return math.ceil(months / 3) + 1
    if interval == "month":
        return months
    days = (end - start).days + 1
    return days // 7 + 2 if interval == "week" else days


def _stats_datetime(stats: Mapping[str, Any], key: str) -> datetime | None:
    value = stats.get(key)
    if value is None:
        return None
    return datetime.fromtimestamp(value / 1000, tz=timezone.utc)


def execute_histogram(client: Any, request: HistogramRequest) -> dict[str, Any]:
    index_name = request.search.index.index_name
    overview = _raw(client.search(index=index_name, **build_histogram_overview_body(request)))
    total = overview.get("hits", {}).get("total", 0)
    total_count = int(total["value"] if isinstance(total, Mapping) else total)
    aggs = overview.get("aggregations", {})
    stats = aggs.get("bounds", {})
    stack_buckets = aggs.get("stacks", {}).get("buckets", [])
    stack_keys = [b["key"] for b in stack_buckets]
    stacks = [
        {"value": str(b.get("key_as_string", b["key"])), "count": b["doc_count"]}
        for b in stack_buckets
    ]

    response: dict[str, Any] = {
        "index": request.search.index.kind,
        "field": request.field.name,
        "interval": request.interval,
        "total": total_count,
        "dated": int(stats.get("count") or 0),
        "stack": request.stack_name,
        "stack_multi_valued": request.stack_multi_valued,
        "stacks": stacks,
        "buckets": [],
    }
    start, end = _stats_datetime(stats, "min"), _stats_datetime(stats, "max")
    if start is None or end is None:
        return response
    estimate = estimate_buckets(request.interval, start, end)
    if estimate > MAX_HISTOGRAM_BUCKETS:
        raise SearchParamError(
            f"That would be about {estimate} bars ({start.date()} to {end.date()}), more than "
            f"{MAX_HISTOGRAM_BUCKETS}: choose a longer interval or narrow the date range.",
            "interval",
        )

    raw = _raw(client.search(index=index_name, **build_histogram_body(request, stack_keys)))
    buckets = raw.get("aggregations", {}).get("histogram", {}).get("buckets", [])
    for bucket in buckets:
        counts = {
            str(b.get("key_as_string", b["key"])): b["doc_count"]
            for b in bucket.get("stacks", {}).get("buckets", [])
        }
        values = [counts.get(s["value"], 0) for s in stacks]
        item: dict[str, Any] = {"key": bucket["key_as_string"], "count": bucket["doc_count"]}
        if stacks:
            item["stacks"] = values
            if not request.stack_multi_valued:
                item["other"] = max(0, bucket["doc_count"] - sum(values))
        response["buckets"].append(item)
    return response


def _raw(result: Any) -> Mapping[str, Any]:
    return result.body if hasattr(result, "body") else result
