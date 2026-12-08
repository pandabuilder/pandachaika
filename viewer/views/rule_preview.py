"""Views and JSON API endpoints for dry-run previewing WantedGallery rules and global ban filters."""

from __future__ import annotations

import json
from typing import Any

from django.conf import settings
from django.contrib.admin.views.decorators import staff_member_required
from django.http import HttpRequest, HttpResponse, JsonResponse
from django.shortcuts import render

from viewer.services.rule_preview import (
    DEFAULT_BAN_SAMPLE_LIMIT,
    DEFAULT_WANTED_SAMPLE_LIMIT,
    preview_ban_filters,
    preview_wanted_gallery_rule,
)
from viewer.utils.requests import double_check_auth

_MULTI_VALUE_WANTED_KEYS = frozenset(
    {
        "wanted_tags",
        "unwanted_tags",
        "categories",
        "wanted_providers",
        "unwanted_providers",
    }
)


def _extract_wanted_payload(request: HttpRequest) -> dict[str, Any]:
    content_type = (request.content_type or "").lower()
    is_form = "application/x-www-form-urlencoded" in content_type or "multipart/form-data" in content_type
    if "application/json" in content_type or (not is_form and request.body and not request.POST):
        try:
            payload = json.loads(request.body.decode("utf-8", errors="replace") or "{}")
        except ValueError as exc:
            raise ValueError("Invalid JSON body.") from exc
        if not isinstance(payload, dict):
            raise ValueError("Request body must be a JSON object.")
        return payload

    data: dict[str, Any] = {}
    for key in request.POST.keys():
        if key in _MULTI_VALUE_WANTED_KEYS:
            data[key] = request.POST.getlist(key)
        else:
            data[key] = request.POST.get(key, "")
    return data


def wanted_gallery_preview_api(request: HttpRequest) -> JsonResponse:
    """Dry-run a WantedGallery rule against the existing gallery database without saving."""
    authenticated, user = double_check_auth(request)
    if not authenticated or user is None:
        return JsonResponse({"error": "Authentication required."}, status=403)
    if not (
        user.is_staff
        or user.has_perm("viewer.add_wantedgallery")
        or user.has_perm("viewer.change_wantedgallery")
    ):
        return JsonResponse({"error": "Permission denied."}, status=403)
    if request.method != "POST":
        return JsonResponse({"error": "Method not allowed."}, status=405)

    try:
        payload = _extract_wanted_payload(request)
    except ValueError as exc:
        return JsonResponse({"valid": False, "error": str(exc)}, status=400)

    raw_wg_id = payload.get("wanted_gallery_id")
    wanted_gallery_id: int | None = None
    if raw_wg_id not in (None, ""):
        try:
            wanted_gallery_id = int(raw_wg_id)
        except (TypeError, ValueError):
            return JsonResponse({"valid": False, "error": "Invalid wanted_gallery_id."}, status=400)

    sample_limit = payload.get("sample_limit", DEFAULT_WANTED_SAMPLE_LIMIT)
    result = preview_wanted_gallery_rule(
        payload,
        wanted_gallery_id=wanted_gallery_id,
        sample_limit=sample_limit,
    )
    return JsonResponse(result)


def ban_filters_preview_api(request: HttpRequest) -> JsonResponse:
    """Dry-run global ban filters (from settings YAML or explicit lists) against the gallery DB."""
    authenticated, user = double_check_auth(request)
    if not authenticated or user is None:
        return JsonResponse({"error": "Authentication required."}, status=403)
    if not user.is_staff:
        return JsonResponse({"error": "Permission denied."}, status=403)
    if request.method != "POST":
        return JsonResponse({"error": "Method not allowed."}, status=405)

    try:
        payload = json.loads(request.body.decode("utf-8", errors="replace") or "{}")
    except ValueError:
        return JsonResponse({"valid": False, "error": "Invalid JSON body."}, status=400)
    if not isinstance(payload, dict):
        return JsonResponse({"valid": False, "error": "Request body must be a JSON object."}, status=400)

    compare_with_active = payload.get("compare_with_active", True)
    sample_limit = payload.get("sample_limit", DEFAULT_BAN_SAMPLE_LIMIT)

    if "yaml_data" in payload and payload["yaml_data"] is not None:
        if not isinstance(payload["yaml_data"], str):
            return JsonResponse({"valid": False, "error": "yaml_data must be a string."}, status=400)
        result = preview_ban_filters(
            yaml_data=payload["yaml_data"],
            compare_with_active=bool(compare_with_active),
            sample_limit=sample_limit,
        )
    else:
        result = preview_ban_filters(
            banned_tags=payload.get("banned_tags"),
            banned_uploaders=payload.get("banned_uploaders"),
            banned_search_queries=payload.get("banned_search_queries"),
            ignore_global_filters=bool(payload.get("ignore_global_filters", False)),
            compare_with_active=bool(compare_with_active),
            sample_limit=sample_limit,
        )

    return JsonResponse(result)


@staff_member_required(login_url="viewer:login")
def ban_filters_preview_page(request: HttpRequest) -> HttpResponse:
    """Interactive dry-run tester for global ban filters (banned_tags, banned_uploaders, banned_search_queries)."""
    crawler_settings = settings.CRAWLER_SETTINGS
    banned_tags = list(getattr(crawler_settings, "banned_tags", []) or [])
    banned_uploaders = list(getattr(crawler_settings, "banned_uploaders", []) or [])
    banned_search_queries = list(getattr(crawler_settings, "banned_search_queries", []) or [])
    ignore_global_filters = bool(getattr(crawler_settings, "ignore_global_filters", False))

    context: dict[str, Any] = {
        "banned_tags_text": "\n".join(banned_tags),
        "banned_uploaders_text": "\n".join(banned_uploaders),
        "banned_search_queries_text": "\n".join(banned_search_queries),
        "active_counts": {
            "tags": len(banned_tags),
            "uploaders": len(banned_uploaders),
            "search_queries": len(banned_search_queries),
        },
        "ignore_global_filters": ignore_global_filters,
        "es_enabled": bool(getattr(settings, "ES_ENABLED", False)),
        "es_match_enabled": bool(getattr(settings, "ES_MATCH_ENABLED", False)),
        "can_edit_settings": bool(request.user.is_superuser),
    }
    return render(request, "viewer/ban_filters_preview.html", context)
