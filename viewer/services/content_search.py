"""Search the content index (see ``viewer.services.content_index``): page transcripts, page metrics and archive
summary metrics, with results grouped by archive."""

import dataclasses
import html
import json
import math
import re
import time
import typing
from collections.abc import Mapping

from django.utils.safestring import SafeString, mark_safe

from core.base.types import DataDict
from viewer.services.content_index import ContentIndexService

COLOR_TYPES: list[tuple[str, str]] = [
    ("monochrome", "Monochrome"),
    ("grayscale", "Grayscale"),
    ("spot_color", "Spot color"),
    ("full_color", "Full color"),
]
PANEL_LAYOUTS: list[tuple[str, str]] = [
    ("single", "Single"),
    ("yonkoma", "Yonkoma"),
    ("standard", "Standard"),
    ("complex", "Complex"),
]
JLPT_LEVELS: list[tuple[str, str]] = [(str(level), f"N{level}") for level in (5, 4, 3, 2, 1)]


# A word that gives grams to the "transcript.ngram" field (2+ letters or digits in a row).
NGRAM_WORD = re.compile(r"[^\W_]{2}")


@dataclasses.dataclass(frozen=True)
class RangeFilter:
    param: str
    field: str
    label: str
    is_float: bool = False
    step: str = "1"


PAGE_RANGES: list[RangeFilter] = [
    RangeFilter("words", "word_count", "Words"),
    RangeFilter("chars", "char_count", "Characters"),
    RangeFilter("bubbles", "bubble_count", "Bubbles"),
    RangeFilter("panels", "panel_count", "Panels"),
    RangeFilter("dialogue", "dialogue_density", "Dialogue density", True, "0.01"),
    RangeFilter("visual", "visual_density", "Visual density", True, "0.01"),
    RangeFilter("kanji", "kanji_ratio", "Kanji ratio", True, "0.01"),
]
ARCHIVE_RANGES: list[RangeFilter] = [
    RangeFilter("a_pages", "archive.total_pages", "Pages"),
    RangeFilter("a_words", "archive.total_words", "Total words"),
    RangeFilter("a_minutes", "archive.estimated_reading_time_minutes", "Reading time (min)", True, "0.5"),
    RangeFilter("a_color", "archive.color_pages_count", "Color pages"),
    RangeFilter("a_spreads", "archive.spread_pages_count", "Spreads"),
    RangeFilter("a_bubbles", "archive.average_bubbles_per_page", "Bubbles per page", True, "0.5"),
]

SORTS: dict[str, tuple[str, list[DataDict]]] = {
    "relevance": ("Relevance", []),
    "newest": ("Newest archive", [{"archive_id": "desc"}]),
    "oldest": ("Oldest archive", [{"archive_id": "asc"}]),
    "words_desc": ("Most words", [{"archive.total_words": {"order": "desc", "missing": "_last"}}]),
    "words_asc": ("Fewest words", [{"archive.total_words": {"order": "asc", "missing": "_last"}}]),
    "minutes_desc": (
        "Longest read",
        [{"archive.estimated_reading_time_minutes": {"order": "desc", "missing": "_last"}}],
    ),
    "minutes_asc": (
        "Shortest read",
        [{"archive.estimated_reading_time_minutes": {"order": "asc", "missing": "_last"}}],
    ),
    "pages_desc": ("Most pages", [{"archive.total_pages": {"order": "desc", "missing": "_last"}}]),
    "color_desc": ("Most color pages", [{"archive.color_pages_count": {"order": "desc", "missing": "_last"}}]),
}

ARCHIVES_PER_PAGE = {"pages": 20, "archives": 50}
PAGES_PER_GROUP = 8
PAGES_PER_PAGE_IN_ARCHIVE = 48
FACET_FIELDS = ("color_type", "panel_layout", "jlpt_levels", "is_spread", "has_text")

QUOTED_RE = re.compile(r'"([^"]+)"')
SYNTAX_CHARS_RE = re.compile(r'[+|()~*"]')


def _first(params: Mapping[str, typing.Any], key: str) -> str:
    value = params.get(key, "")
    if isinstance(value, (list, tuple)):
        value = value[0] if value else ""
    return str(value or "").strip()


def _list(params: Mapping[str, typing.Any], key: str) -> list[str]:
    getlist = getattr(params, "getlist", None)
    values = getlist(key) if callable(getlist) else params.get(key, [])
    if isinstance(values, str):
        values = [values]
    return [str(v).strip() for v in values or [] if str(v).strip()]


def _number(value: str, is_float: bool) -> int | float | None:
    if value == "":
        return None
    try:
        number = float(value)
    except ValueError:
        return None
    if not math.isfinite(number):
        return None
    return number if is_float else int(number)


@dataclasses.dataclass
class ContentQuery:
    """Cleaned search parameters."""

    q: str = ""
    match: str = "smart"
    view: str = "pages"
    archive: int | None = None
    colors: list[str] = dataclasses.field(default_factory=list)
    layouts: list[str] = dataclasses.field(default_factory=list)
    jlpt: list[int] = dataclasses.field(default_factory=list)
    spread: str = ""
    text: str = ""
    ranges: dict[str, tuple[int | float | None, int | float | None]] = dataclasses.field(default_factory=dict)
    sort: str = "relevance"
    page: int = 1

    @classmethod
    def from_params(cls, params: Mapping[str, typing.Any]) -> "ContentQuery":
        query = cls()
        query.q = _first(params, "q")[:500]
        query.match = "syntax" if _first(params, "match") == "syntax" else "smart"
        query.view = "archives" if _first(params, "view") == "archives" else "pages"
        archive = _first(params, "archive")
        query.archive = int(archive) if archive.isdigit() else None
        valid_colors = {key for key, _ in COLOR_TYPES}
        query.colors = [c for c in _list(params, "color") if c in valid_colors]
        valid_layouts = {key for key, _ in PANEL_LAYOUTS}
        query.layouts = [c for c in _list(params, "layout") if c in valid_layouts]
        query.jlpt = sorted({int(j) for j in _list(params, "jlpt") if j in {"1", "2", "3", "4", "5"}})
        query.spread = _first(params, "spread") if _first(params, "spread") in ("1", "0") else ""
        query.text = _first(params, "text") if _first(params, "text") in ("1", "0") else ""
        for range_filter in PAGE_RANGES + ARCHIVE_RANGES:
            low = _number(_first(params, f"{range_filter.param}_min"), range_filter.is_float)
            high = _number(_first(params, f"{range_filter.param}_max"), range_filter.is_float)
            if low is not None or high is not None:
                query.ranges[range_filter.param] = (low, high)
        sort = _first(params, "sort")
        query.sort = sort if sort in SORTS else ("relevance" if query.q else "newest")
        if query.sort == "relevance" and not query.q:
            query.sort = "newest"
        page = _first(params, "page")
        query.page = max(1, int(page)) if page.isdigit() else 1
        return query

    @property
    def page_ranges(self) -> dict[str, tuple[int | float | None, int | float | None]]:
        params = {r.param for r in PAGE_RANGES}
        return {k: v for k, v in self.ranges.items() if k in params}

    @property
    def archive_ranges(self) -> dict[str, tuple[int | float | None, int | float | None]]:
        params = {r.param for r in ARCHIVE_RANGES}
        return {k: v for k, v in self.ranges.items() if k in params}

    @property
    def has_page_criteria(self) -> bool:
        """Whether the search looks at pages (text or page filters), not only at archive summaries."""
        return bool(
            self.q or self.colors or self.layouts or self.jlpt or self.spread or self.text or self.page_ranges
        )

    @property
    def is_empty(self) -> bool:
        return not (self.has_page_criteria or self.archive_ranges or self.archive)

    def highlight_terms(self) -> list[str]:
        """Words and phrases of the query to mark in the results (excluded terms left out)."""
        if not self.q:
            return []
        text = self.q
        terms = [phrase.strip() for phrase in QUOTED_RE.findall(text) if phrase.strip()]
        text = QUOTED_RE.sub(" ", text)
        for word in text.split():
            if self.match == "syntax":
                if word.startswith("-"):
                    continue
                word = SYNTAX_CHARS_RE.sub("", word)
            word = word.strip()
            if word:
                terms.append(word)
        if self.match == "smart" and len(terms) > 1:
            terms.insert(0, self.q.replace('"', "").strip())
        return terms


# Text matching shared by highlighting and bubble matching: case-insensitive and ignoring whitespace, since OCR
# often drops or adds spaces ("SELFCONTROL", "GOT IT" vs "GOTIT").


def _normalized(text: str) -> tuple[str, list[int]]:
    chars: list[str] = []
    positions: list[int] = []
    for i, ch in enumerate(text):
        if ch.isspace():
            continue
        for lowered in ch.lower():
            chars.append(lowered)
            positions.append(i)
    return "".join(chars), positions


def find_spans(text: str, terms: list[str]) -> list[tuple[int, int]]:
    """Merged (start, end) ranges of ``text`` that match any of ``terms``."""
    if not text or not terms:
        return []
    normalized, positions = _normalized(text)
    spans: list[tuple[int, int]] = []
    for term in terms:
        needle, _ = _normalized(term)
        if not needle:
            continue
        start = 0
        while True:
            found = normalized.find(needle, start)
            if found == -1:
                break
            spans.append((positions[found], positions[found + len(needle) - 1] + 1))
            start = found + len(needle)
    spans.sort()
    merged: list[tuple[int, int]] = []
    for span in spans:
        if merged and span[0] <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], span[1]))
        else:
            merged.append(span)
    return merged


def highlight(text: str, terms: list[str]) -> SafeString:
    """HTML-escaped ``text`` with the matches of ``terms`` wrapped in ``<mark>``."""
    spans = find_spans(text, terms)
    parts: list[str] = []
    last = 0
    for start, end in spans:
        parts.append(html.escape(text[last:start]))
        parts.append(f"<mark>{html.escape(text[start:end])}</mark>")
        last = end
    parts.append(html.escape(text[last:]))
    return mark_safe("".join(parts))


def snippet_lines(transcript: str, terms: list[str], max_lines: int = 3) -> tuple[list[SafeString], bool]:
    """The transcript lines with a match (or the first lines without one), highlighted, and whether lines were
    left out."""
    lines = [line.strip() for line in transcript.splitlines() if line.strip()]
    matching = [line for line in lines if find_spans(line, terms)] if terms else []
    chosen = matching or lines
    return [highlight(line, terms) for line in chosen[:max_lines]], len(lines) > min(len(chosen), max_lines)


@dataclasses.dataclass
class PageHit:
    archive_id: int
    image_id: int | None
    position: int
    score: float | None
    source: DataDict
    snippet: list[SafeString] = dataclasses.field(default_factory=list)
    snippet_truncated: bool = False
    bubbles: list[DataDict] = dataclasses.field(default_factory=list)
    bubbles_json: str = "[]"
    matched_bubbles: int = 0


@dataclasses.dataclass
class ArchiveGroup:
    archive_id: int
    summary: DataDict
    match_count: int | None
    hits: list[PageHit]
    archive: typing.Any = None


@dataclasses.dataclass
class ContentSearchResult:
    query: ContentQuery
    groups: list[ArchiveGroup] = dataclasses.field(default_factory=list)
    page_hits: list[PageHit] = dataclasses.field(default_factory=list)
    total_pages: int | None = None
    total_archives: int = 0
    facets: dict[str, list[tuple[str, int]]] = dataclasses.field(default_factory=dict)
    took_ms: int = 0
    page: int = 1
    num_pages: int = 1
    error: str = ""


class ContentSearchService:
    @classmethod
    def text_query(cls, query: ContentQuery) -> DataDict:
        if query.match == "syntax":
            return {
                "simple_query_string": {
                    "query": query.q,
                    "fields": ["transcript"],
                    "default_operator": "and",
                    "flags": "AND|OR|NOT|PHRASE|PREFIX|PRECEDENCE|WHITESPACE|ESCAPE",
                }
            }
        should: list[DataDict] = [
            {"match_phrase": {"transcript": {"query": query.q, "slop": 1, "boost": 4}}},
            {"match": {"transcript": {"query": query.q, "operator": "and", "boost": 2}}},
        ]
        # Partial words: each word must be on the page as one piece, so its 2-3 character grams are matched as a
        # phrase (in order, next to each other). Matching them as a bag of grams found pages that only had them
        # spread over other words ("sister" from "MASTER", "IS", "LISTEN"...). Words without two letters or digits
        # in a row have no grams and are left to the other clauses.
        words = [word for word in query.q.split() if NGRAM_WORD.search(word)]
        if words:
            should.append(
                {
                    "bool": {
                        "must": [
                            {"match_phrase": {"transcript.ngram": {"query": word, "zero_terms_query": "all"}}}
                            for word in words
                        ]
                    }
                }
            )
        return {"bool": {"should": should, "minimum_should_match": 1}}

    @staticmethod
    def _range_clauses(
        ranges: dict[str, tuple[int | float | None, int | float | None]], definitions: list[RangeFilter]
    ) -> list[DataDict]:
        by_param = {r.param: r for r in definitions}
        clauses: list[DataDict] = []
        for param, (low, high) in ranges.items():
            bounds: DataDict = {}
            if low is not None:
                bounds["gte"] = low
            if high is not None:
                bounds["lte"] = high
            if bounds:
                clauses.append({"range": {by_param[param].field: bounds}})
        return clauses

    @classmethod
    def page_filters(cls, query: ContentQuery) -> list[DataDict]:
        filters: list[DataDict] = [{"term": {"kind": "page"}}]
        if query.archive:
            filters.append({"term": {"archive_id": query.archive}})
        if query.colors:
            filters.append({"terms": {"color_type": query.colors}})
        if query.layouts:
            filters.append({"terms": {"panel_layout": query.layouts}})
        if query.jlpt:
            filters.append({"terms": {"jlpt_levels": query.jlpt}})
        if query.spread:
            filters.append({"term": {"is_spread": query.spread == "1"}})
        if query.text:
            filters.append({"term": {"has_text": query.text == "1"}})
        filters.extend(cls._range_clauses(query.page_ranges, PAGE_RANGES))
        filters.extend(cls._range_clauses(query.archive_ranges, ARCHIVE_RANGES))
        return filters

    @classmethod
    def archive_filters(cls, query: ContentQuery) -> list[DataDict]:
        filters: list[DataDict] = [{"term": {"kind": "archive"}}]
        if query.archive:
            filters.append({"term": {"archive_id": query.archive}})
        filters.extend(cls._range_clauses(query.archive_ranges, ARCHIVE_RANGES))
        return filters

    @classmethod
    def build_query(cls, query: ContentQuery, filters: list[DataDict]) -> DataDict:
        bool_query: DataDict = {"filter": filters}
        if query.q:
            bool_query["must"] = [cls.text_query(query)]
        return {"bool": bool_query}

    @staticmethod
    def sort_clause(query: ContentQuery, *, in_archive: bool = False) -> list[typing.Any]:
        if in_archive:
            return ["_score", {"position": "asc"}] if query.sort == "relevance" else [{"position": "asc"}]
        clause: list[typing.Any] = ["_score"] if query.sort == "relevance" else list(SORTS[query.sort][1])
        return clause + [{"archive_id": "desc"}]

    @classmethod
    def facet_aggs(cls) -> DataDict:
        return {field: {"terms": {"field": field, "size": 10}} for field in FACET_FIELDS}

    @classmethod
    def search(cls, query: ContentQuery, *, client: typing.Any = None) -> ContentSearchResult:
        es_client = client or ContentIndexService.get_client()
        result = ContentSearchResult(query=query, page=query.page)
        started = time.monotonic()
        index = ContentIndexService.index_name()
        if not es_client.indices.exists(index=index):
            result.error = "The content index doesn't exist yet: run manage.py push-to-index -rc -pc to build it."
            return result

        if query.archive and query.view == "pages":
            cls._search_in_archive(es_client, index, query, result)
        elif query.has_page_criteria or query.view == "pages":
            cls._search_pages_grouped(es_client, index, query, result)
        else:
            cls._search_archives(es_client, index, query, result)

        terms = query.highlight_terms()
        hits = result.page_hits or [hit for group in result.groups for hit in group.hits]
        for hit in hits:
            cls._decorate_hit(hit, terms)
        result.took_ms = int((time.monotonic() - started) * 1000)
        return result

    @classmethod
    def _pagination(cls, query: ContentQuery, per_page: int) -> tuple[int, int]:
        from django.conf import settings

        max_window = int(getattr(settings, "MAX_RESULT_WINDOW", 10000))
        max_page = max(1, max_window // per_page)
        page = min(query.page, max_page)
        return page, (page - 1) * per_page

    @classmethod
    def _search_pages_grouped(
        cls, es_client: typing.Any, index: str, query: ContentQuery, result: ContentSearchResult
    ) -> None:
        per_page = ARCHIVES_PER_PAGE[query.view]
        page, offset = cls._pagination(query, per_page)
        inner_sort: list[typing.Any] = ["_score", {"position": "asc"}] if query.q else [{"position": "asc"}]
        response = es_client.search(
            index=index,
            query=cls.build_query(query, cls.page_filters(query)),
            collapse={
                "field": "archive_id",
                "inner_hits": {
                    "name": "pages",
                    "size": PAGES_PER_GROUP if query.view == "pages" else 0,
                    "sort": inner_sort,
                },
            },
            aggs={
                "archives": {"cardinality": {"field": "archive_id", "precision_threshold": 40000}},
                **cls.facet_aggs(),
            },
            sort=cls.sort_clause(query),
            from_=offset,
            size=per_page,
            track_total_hits=True,
        )
        result.total_pages = cls._total(response["hits"]["total"])
        result.total_archives = int(response["aggregations"]["archives"]["value"])
        result.facets = cls._facets(response["aggregations"])
        result.page = page
        result.num_pages = max(1, math.ceil(result.total_archives / per_page))
        for hit in response["hits"]["hits"]:
            source = hit["_source"]
            inner = hit.get("inner_hits", {}).get("pages", {}).get("hits", {})
            result.groups.append(
                ArchiveGroup(
                    archive_id=int(source["archive_id"]),
                    summary=source.get("archive") or {},
                    match_count=cls._total(inner.get("total", 0)),
                    hits=[cls._page_hit(inner_hit) for inner_hit in inner.get("hits", [])],
                )
            )

    @classmethod
    def _search_in_archive(
        cls, es_client: typing.Any, index: str, query: ContentQuery, result: ContentSearchResult
    ) -> None:
        page, offset = cls._pagination(query, PAGES_PER_PAGE_IN_ARCHIVE)
        response = es_client.search(
            index=index,
            query=cls.build_query(query, cls.page_filters(query)),
            aggs=cls.facet_aggs(),
            sort=cls.sort_clause(query, in_archive=True),
            from_=offset,
            size=PAGES_PER_PAGE_IN_ARCHIVE,
            track_total_hits=True,
        )
        result.total_pages = cls._total(response["hits"]["total"])
        result.facets = cls._facets(response["aggregations"])
        result.page = page
        result.num_pages = max(1, math.ceil((result.total_pages or 0) / PAGES_PER_PAGE_IN_ARCHIVE))
        result.page_hits = [cls._page_hit(hit) for hit in response["hits"]["hits"]]
        summary: DataDict = {}
        if result.page_hits:
            summary = result.page_hits[0].source.get("archive") or {}
        result.total_archives = 1 if result.page_hits else 0
        result.groups = [
            ArchiveGroup(archive_id=query.archive or 0, summary=summary, match_count=result.total_pages, hits=[])
        ]

    @classmethod
    def _search_archives(
        cls, es_client: typing.Any, index: str, query: ContentQuery, result: ContentSearchResult
    ) -> None:
        per_page = ARCHIVES_PER_PAGE["archives"]
        page, offset = cls._pagination(query, per_page)
        response = es_client.search(
            index=index,
            query=cls.build_query(query, cls.archive_filters(query)),
            sort=cls.sort_clause(query),
            from_=offset,
            size=per_page,
            track_total_hits=True,
        )
        result.total_archives = cls._total(response["hits"]["total"])
        result.page = page
        result.num_pages = max(1, math.ceil(result.total_archives / per_page))
        for hit in response["hits"]["hits"]:
            source = hit["_source"]
            result.groups.append(
                ArchiveGroup(
                    archive_id=int(source["archive_id"]),
                    summary=source.get("archive") or {},
                    match_count=None,
                    hits=[],
                )
            )

    @staticmethod
    def _total(total: typing.Any) -> int:
        if isinstance(total, dict):
            return int(total.get("value", 0))
        return int(total or 0)

    @staticmethod
    def _facets(aggregations: DataDict) -> dict[str, list[tuple[str, int]]]:
        facets: dict[str, list[tuple[str, int]]] = {}
        for field in FACET_FIELDS:
            buckets = aggregations.get(field, {}).get("buckets", [])
            facets[field] = [
                (str(bucket.get("key_as_string", bucket["key"])), int(bucket["doc_count"])) for bucket in buckets
            ]
        return facets

    @staticmethod
    def _page_hit(hit: DataDict) -> PageHit:
        source = hit["_source"]
        return PageHit(
            archive_id=int(source["archive_id"]),
            image_id=source.get("image_id"),
            position=int(source.get("position") or 0),
            score=hit.get("_score"),
            source=source,
        )

    @classmethod
    def _decorate_hit(cls, hit: PageHit, terms: list[str]) -> None:
        transcript = hit.source.get("transcript") or ""
        hit.snippet, hit.snippet_truncated = snippet_lines(transcript, terms)
        width = hit.source.get("width")
        height = hit.source.get("height")
        bubbles: list[DataDict] = []
        for index, bubble in enumerate(hit.source.get("bubbles") or []):
            box = bubble.get("box") or []
            text = bubble.get("text") or ""
            matched = bool(terms) and bool(find_spans(text, terms))
            entry: DataDict = {
                "index": index + 1,
                "text": text,
                "html": str(highlight(text, terms)),
                "matched": matched,
            }
            if width and height and len(box) == 4:
                x1, y1, x2, y2 = box
                entry.update(
                    {
                        "left": round(100 * max(0, x1) / width, 3),
                        "top": round(100 * max(0, y1) / height, 3),
                        "width": round(100 * max(0, x2 - x1) / width, 3),
                        "height": round(100 * max(0, y2 - y1) / height, 3),
                    }
                )
            bubbles.append(entry)
        hit.bubbles = bubbles
        hit.bubbles_json = json.dumps(bubbles, ensure_ascii=False)
        hit.matched_bubbles = sum(1 for bubble in bubbles if bubble["matched"])

    @classmethod
    def index_stats(cls, *, client: typing.Any = None) -> dict[str, int] | None:
        """How many archives and pages are in the index (None when it doesn't exist)."""
        es_client = client or ContentIndexService.get_client()
        index = ContentIndexService.index_name()
        if not es_client.indices.exists(index=index):
            return None
        response = es_client.search(
            index=index,
            size=0,
            aggs={
                "kinds": {"terms": {"field": "kind", "size": 5}},
                "with_text": {
                    "filter": {"bool": {"filter": [{"term": {"kind": "page"}}, {"term": {"has_text": True}}]}}
                },
            },
        )
        counts = {bucket["key"]: int(bucket["doc_count"]) for bucket in response["aggregations"]["kinds"]["buckets"]}
        return {
            "archives": counts.get("archive", 0),
            "pages": counts.get("page", 0),
            "pages_with_text": int(response["aggregations"]["with_text"]["doc_count"]),
        }
