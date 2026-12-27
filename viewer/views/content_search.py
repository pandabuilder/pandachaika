import logging
import math
import typing

from django.contrib.auth.decorators import login_required
from django.http import HttpRequest, HttpResponse
from django.shortcuts import render
from django.urls import reverse

from viewer.models import Archive, Image
from viewer.services.content_index import ContentIndexService
from viewer.services.content_search import (
    ARCHIVE_RANGES,
    COLOR_TYPES,
    JLPT_LEVELS,
    PAGE_RANGES,
    PANEL_LAYOUTS,
    SORTS,
    ContentQuery,
    ContentSearchResult,
    ContentSearchService,
    PageHit,
)
from viewer.services.es_availability import is_es_unavailable

logger = logging.getLogger(__name__)

# The image data list shows this many images per page by default: used to link to the page holding an image.
IMAGE_DATA_LIST_PAGE_SIZE = 400

LABELS = {
    "color_type": dict(COLOR_TYPES),
    "panel_layout": dict(PANEL_LAYOUTS),
    "jlpt_levels": {key: label for key, label in JLPT_LEVELS},
    "is_spread": {"true": "Spread", "false": "Single page"},
    "has_text": {"true": "With text", "false": "No text"},
}
FACET_PARAMS = {
    "color_type": "color",
    "panel_layout": "layout",
    "jlpt_levels": "jlpt",
    "is_spread": "spread",
    "has_text": "text",
}
FACET_TITLES = {
    "color_type": "Color",
    "panel_layout": "Layout",
    "jlpt_levels": "JLPT",
    "is_spread": "Spread",
    "has_text": "Text",
}


def _page_links(hit: PageHit) -> None:
    data_page = math.ceil(max(hit.position, 1) / IMAGE_DATA_LIST_PAGE_SIZE)
    setattr(hit, "view_url", reverse("viewer:archive-img-view", args=[hit.archive_id, hit.position]))
    setattr(
        hit,
        "data_url",
        "{}?page={}#img-{}".format(reverse("viewer:image-data-list", args=[hit.archive_id]), data_page, hit.position),
    )


def _attach_models(result: ContentSearchResult) -> None:
    """
    Archives and page thumbnails for the results.

    Pages without a stored thumbnail (not extracted, or whose image no longer exists) use the live one. It's read from
    the archive file on each request, so the template only requests it when the user asks for it (``thumb_live``).
    """
    archive_ids = {group.archive_id for group in result.groups}
    hits = result.page_hits or [hit for group in result.groups for hit in group.hits]
    archive_ids.update(hit.archive_id for hit in hits)
    archives = Archive.objects.select_related("gallery").in_bulk(archive_ids)
    for group in result.groups:
        group.archive = archives.get(group.archive_id)
    images = Image.objects.in_bulk([hit.image_id for hit in hits if hit.image_id])
    for hit in hits:
        image = images.get(hit.image_id) if hit.image_id else None
        if image and image.archive_id == hit.archive_id and image.extracted and image.thumbnail:
            thumb_url = image.thumbnail.url
            thumb_live = False
        else:
            thumb_url = reverse("viewer:archive-live-image", args=[hit.archive_id, hit.position])
            thumb_live = True
        setattr(hit, "thumb_url", thumb_url)
        setattr(hit, "thumb_live", thumb_live)
        setattr(hit, "archive", archives.get(hit.archive_id))
        _page_links(hit)


def _facets_for_display(request: HttpRequest, result: ContentSearchResult) -> list[dict[str, typing.Any]]:
    facets = []
    for field, buckets in result.facets.items():
        if not buckets:
            continue
        param = FACET_PARAMS[field]
        entries = []
        for key, count in buckets:
            value = {"true": "1", "false": "0"}.get(key, key)
            params = request.GET.copy()
            params.setlist(param, [value])
            params.pop("page", None)
            entries.append(
                {
                    "label": LABELS[field].get(key, key),
                    "count": count,
                    "url": "?" + params.urlencode(),
                    "active": value in request.GET.getlist(param),
                }
            )
        facets.append({"title": FACET_TITLES[field], "entries": entries})
    return facets


@login_required
def content_search(request: HttpRequest) -> HttpResponse:
    """Search the text and the contextual metrics extracted from archive pages (authenticated users only)."""
    query = ContentQuery.from_params(request.GET)
    context: dict[str, typing.Any] = {
        "query": query,
        "enabled": ContentIndexService.is_enabled(),
        "searched": bool(request.GET),
        "color_types": COLOR_TYPES,
        "panel_layouts": PANEL_LAYOUTS,
        "jlpt_levels": JLPT_LEVELS,
        "page_ranges": [(r, query.ranges.get(r.param, (None, None))) for r in PAGE_RANGES],
        "archive_ranges": [(r, query.ranges.get(r.param, (None, None))) for r in ARCHIVE_RANGES],
        "sorts": [(key, label) for key, (label, _) in SORTS.items()],
        "page_filters_active": bool(
            query.colors or query.layouts or query.jlpt or query.spread or query.text or query.page_ranges
        ),
        "archive_filters_active": bool(query.archive_ranges),
    }

    if query.archive:
        context["archive_scope"] = Archive.objects.filter(pk=query.archive).first()
        params = request.GET.copy()
        params.pop("archive", None)
        params.pop("page", None)
        context["clear_archive_url"] = "?" + params.urlencode()

    if not context["enabled"]:
        return render(request, "viewer/content_search.html", context)

    try:
        if context["searched"]:
            result = ContentSearchService.search(query)
            _attach_models(result)
            context["result"] = result
            context["facets"] = _facets_for_display(request, result)
            base = request.GET.copy()
            base.pop("page", None)
            base.pop("archive", None)
            base["view"] = "pages"
            for group in result.groups:
                scoped = base.copy()
                scoped["archive"] = str(group.archive_id)
                setattr(group, "search_url", "?" + scoped.urlencode())
                setattr(group, "data_url", reverse("viewer:image-data-list", args=[group.archive_id]))
        else:
            context["index_stats"] = ContentSearchService.index_stats()
    except Exception as e:
        if is_es_unavailable(e):
            # The page text and metrics are only in the content index: there's nothing to fall back to.
            logger.warning("Content search: Elasticsearch is unavailable: %s", e)
            context["unavailable"] = "Content search is unavailable right now: Elasticsearch can't be reached."
        else:
            logger.error("Content search failed: %s", e)
            context["error"] = "The search failed: {}".format(e)

    return render(request, "viewer/content_search.html", context)
