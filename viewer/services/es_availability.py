"""Telling Elasticsearch being down apart from its other errors, so the search pages and endpoints answer with a
"search unavailable" error instead of a server error. They don't fall back to the database: these searches exist to
keep that load off it."""

import elasticsearch

SEARCH_UNAVAILABLE_MESSAGE = "Search is unavailable right now: Elasticsearch can't be reached. Try again later."


def es_unavailable_errors() -> tuple[type[Exception], ...]:
    """What the Elasticsearch client raises when it's down, unreachable or failing. Catch ``NotFoundError`` (a
    missing index) and ``BadRequestError`` (a query it refused) before these: they're subclasses of ``ApiError``."""
    return elasticsearch.ApiError, elasticsearch.TransportError


def is_es_unavailable(error: Exception) -> bool:
    """Whether ``error`` means Elasticsearch is down or failing (not a missing index or a refused query)."""
    return isinstance(error, es_unavailable_errors()) and not isinstance(
        error, (elasticsearch.NotFoundError, elasticsearch.BadRequestError)
    )
