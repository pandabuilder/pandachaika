"""Elasticsearch search commands, used by the Explorer app: ``GET ?es-search=archive|gallery``,
``GET ?es-facets=archive|gallery`` and ``GET ?es-histogram=archive|gallery``.

The query is built server-side from the parameters (see viewer/services/es_search.py): callers can't send their own
Elasticsearch queries, and anonymous callers only match public documents.
"""

import logging
from collections.abc import Callable
from typing import Any

from django.conf import settings
from django.http import HttpRequest, HttpResponse
from django.http.request import QueryDict

from viewer.services.es_search import (
    INDEXES,
    SearchIndex,
    SearchParamError,
    execute_facets,
    execute_histogram,
    execute_search,
    parse_histogram_request,
    parse_search_request,
)
from viewer.views.api.errors import ApiError, json_response

logger = logging.getLogger(__name__)


def _index_and_client(data: QueryDict, key: str) -> tuple[SearchIndex, Any]:
    index = INDEXES.get(data.get(key, "").strip())
    if index is None:
        raise ApiError.bad_request(f"{key} must be one of: {', '.join(INDEXES)}.", code="invalid_parameter")
    es_client = getattr(settings, "ES_CLIENT", None)
    if not getattr(settings, "ES_ENABLED", False) or not es_client:
        raise ApiError(503, "search_unavailable", "Elasticsearch is disabled for this instance.")
    return index, es_client


def _run(data: QueryDict, index: SearchIndex, run: Callable[[], dict[str, Any]]) -> HttpResponse:
    import elasticsearch

    try:
        return json_response(run())
    except SearchParamError as e:
        raise ApiError.bad_request(str(e), code="invalid_parameter") from None
    except elasticsearch.NotFoundError:
        # An instance that only uses galleries (or archives) may never create the other index: that's how it's set
        # up, not a failure, so it's a 404 (logged as a warning) rather than a 5xx (logged as an error and mailed to
        # the admins).
        raise ApiError.not_found(
            f"There is no {index.kind} search index on this instance.", code="index_not_found"
        ) from None
    except elasticsearch.ConnectionTimeout:
        raise ApiError.query_timeout() from None
    except (elasticsearch.ConnectionError, elasticsearch.TransportError):
        logger.warning("es-search: Elasticsearch is unreachable", exc_info=True)
        raise ApiError(503, "search_unavailable", "The search service is unreachable.") from None
    except elasticsearch.BadRequestError:
        logger.warning("es-search: Elasticsearch refused the query for %s", data.urlencode(), exc_info=True)
        raise ApiError.bad_request("The search could not be run with these parameters.") from None
    except elasticsearch.ApiError:
        logger.warning("es-search: Elasticsearch error", exc_info=True)
        raise ApiError(503, "search_unavailable", "The search service failed to answer.") from None


def handle_get_es_search(request: HttpRequest, data: QueryDict, user_is_authenticated: bool) -> HttpResponse:
    index, es_client = _index_and_client(data, "es-search")

    def run() -> dict[str, Any]:
        return execute_search(es_client, parse_search_request(index, data, user_is_authenticated))

    return _run(data, index, run)


def handle_get_es_facets(request: HttpRequest, data: QueryDict, user_is_authenticated: bool) -> HttpResponse:
    index, es_client = _index_and_client(data, "es-facets")

    def run() -> dict[str, Any]:
        return execute_facets(es_client, parse_search_request(index, data, user_is_authenticated))

    return _run(data, index, run)


def handle_get_es_histogram(request: HttpRequest, data: QueryDict, user_is_authenticated: bool) -> HttpResponse:
    index, es_client = _index_and_client(data, "es-histogram")

    def run() -> dict[str, Any]:
        return execute_histogram(es_client, parse_histogram_request(index, data, user_is_authenticated))

    return _run(data, index, run)
