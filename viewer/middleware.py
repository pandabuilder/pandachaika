import json
import logging
import re
from typing import Any

from asgiref.sync import iscoroutinefunction, markcoroutinefunction
from django.http import HttpRequest, HttpResponse, HttpResponseBase

from core.base.log_context import generate_request_id, log_context

logger = logging.getLogger(__name__)

_SAFE_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,32}$")


def _resolve_request_id(request: HttpRequest) -> str:
    incoming = (request.META.get("HTTP_X_REQUEST_ID") or "").strip()
    if incoming and _SAFE_REQUEST_ID_RE.match(incoming):
        return incoming
    return generate_request_id()


class LogContextMiddleware:
    """Bind ``source='web'`` and a short ``request_id`` onto the active logging context."""

    sync_capable = True
    async_capable = True

    def __init__(self, get_response: Any) -> None:
        self.get_response = get_response
        self._is_async = iscoroutinefunction(get_response)
        if self._is_async:
            markcoroutinefunction(self)

    def __call__(self, request: HttpRequest) -> Any:
        if self._is_async:
            return self.__acall__(request)
        request_id = _resolve_request_id(request)
        setattr(request, "request_id", request_id)
        with log_context(source="web", request_id=request_id):
            response = self.get_response(request)
        if isinstance(response, HttpResponseBase) and "X-Request-ID" not in response:
            response["X-Request-ID"] = request_id
        return response

    async def __acall__(self, request: HttpRequest) -> Any:
        request_id = _resolve_request_id(request)
        setattr(request, "request_id", request_id)
        with log_context(source="web", request_id=request_id):
            response = await self.get_response(request)
        if isinstance(response, HttpResponseBase) and "X-Request-ID" not in response:
            response["X-Request-ID"] = request_id
        return response


class ConfigReloadMiddleware:
    """Keep this web server worker's settings current: reload settings.yaml when it was applied from another process,
    and apply the crawler defaults saved from the UI (each checked at most every few seconds).

    Sync only: the check is a small database query (async requests go through the sync adapter).
    """

    def __init__(self, get_response: Any) -> None:
        self.get_response = get_response

    def __call__(self, request: HttpRequest) -> Any:
        from django.conf import settings

        from viewer.services.config_reload import check_config_reload
        from viewer.services.crawler_defaults import refresh_crawler_defaults

        crawler_settings = settings.CRAWLER_SETTINGS
        try:
            check_config_reload(crawler_settings)
            refresh_crawler_defaults(crawler_settings)
        except Exception:
            logger.exception("Could not check for settings changes")
        return self.get_response(request)


class HeadNoBodyMiddleware:
    """Strip response bodies on HEAD requests per RFC 9110 while preserving Content-Length.

    Prevents WSGI servers such as Gunicorn 27+ from logging repeated RFC 9110 warnings when
    Django views return standard GET responses for HEAD requests.
    """

    sync_capable = True
    async_capable = True

    def __init__(self, get_response: Any) -> None:
        self.get_response = get_response
        self._is_async = iscoroutinefunction(get_response)
        if self._is_async:
            markcoroutinefunction(self)

    @staticmethod
    def _strip_head_body(request: HttpRequest, response: Any) -> Any:
        if request.method == "HEAD":
            if getattr(response, "streaming", False):
                streaming_content = getattr(response, "streaming_content", None)
                close_fn = getattr(streaming_content, "close", None)
                if callable(close_fn):
                    close_fn()
                closers = getattr(response, "_resource_closers", None)
                if isinstance(closers, list):
                    for closer in list(closers):
                        closer()
                    closers.clear()
                response.streaming_content = iter(())
            else:
                content_length = response.get("Content-Length")
                if content_length is None:
                    content_length = str(len(response.content))
                response.content = b""
                response["Content-Length"] = content_length
        return response

    def __call__(self, request: HttpRequest) -> Any:
        if self._is_async:
            return self.__acall__(request)
        return self._strip_head_body(request, self.get_response(request))

    async def __acall__(self, request: HttpRequest) -> Any:
        return self._strip_head_body(request, await self.get_response(request))


class NonHtmlDebugToolbarMiddleware:
    sync_capable = True
    async_capable = True

    def __init__(self, get_response: Any) -> None:
        self.get_response = get_response
        self._is_async = iscoroutinefunction(get_response)
        if self._is_async:
            markcoroutinefunction(self)

    @staticmethod
    def _maybe_wrap_debug(request: HttpRequest, response: Any) -> Any:
        if request.GET.get("debug") and not getattr(response, "streaming", False):
            content_type = response.get("Content-Type", "")
            if "application/json" in content_type:
                content = json.dumps(json.loads(response.content), sort_keys=True, indent=2)
                response = HttpResponse("<html><body><pre>{}</pre></body></html>".format(content))
            elif "application/rss+xml" in content_type:
                response = HttpResponse("<html><body><pre>{}</pre></body></html>".format(response.content))
        return response

    def __call__(self, request: HttpRequest) -> Any:
        if self._is_async:
            return self.__acall__(request)
        return self._maybe_wrap_debug(request, self.get_response(request))

    async def __acall__(self, request: HttpRequest) -> Any:
        return self._maybe_wrap_debug(request, await self.get_response(request))
