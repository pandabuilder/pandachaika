"""JSON API dispatcher for ``/tools-api/<tool>/`` backed by ``viewer.views.admin_tools``."""

from __future__ import annotations

import json
import logging

from django.conf import settings
from django.http import HttpRequest, HttpResponse

from viewer.views.admin_tools import (
    ADMIN_TOOLS,
    READ_ONLY_API_TOOLS as READ_ONLY_TOOLS,
    SUPERUSER_ONLY_API_TOOLS as SUPERUSER_ONLY_TOOLS,
    render_api_tool_result,
    validate_yaml_settings,
)

MAIN_LOGGER = settings.MAIN_LOGGER
crawler_settings = settings.CRAWLER_SETTINGS
logger = logging.getLogger(__name__)

__all__ = [
    "READ_ONLY_TOOLS",
    "SUPERUSER_ONLY_TOOLS",
    "tools",
    "validate_yaml_settings",
]


def tools(request: HttpRequest, tool: str = "main", tool_arg: str = "") -> HttpResponse:
    """Admin tools JSON API dispatcher."""
    if not request.user.is_staff:
        return HttpResponse(
            json.dumps({"error": "Not allowed"}),
            content_type="application/json; charset=utf-8",
            status=401,
        )
    if tool in SUPERUSER_ONLY_TOOLS and not request.user.is_superuser:
        return HttpResponse(
            json.dumps({"error": "Superuser required"}),
            content_type="application/json; charset=utf-8",
            status=403,
        )
    spec = ADMIN_TOOLS.get(tool)
    if spec is not None and "api" in spec.surfaces:
        if request.method not in spec.methods:
            return HttpResponse(
                json.dumps({"error": "POST required"}),
                content_type="application/json; charset=utf-8",
                status=405,
            )
        return render_api_tool_result(spec.handler(request))

    if tool != "main" and request.method != "POST":
        return HttpResponse(
            json.dumps({"error": "POST required"}),
            content_type="application/json; charset=utf-8",
            status=405,
        )
    return HttpResponse(
        json.dumps({"error": "Missing parameters"}),
        content_type="application/json; charset=utf-8",
    )
