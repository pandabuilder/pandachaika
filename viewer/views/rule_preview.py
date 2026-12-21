"""Views and JSON API endpoints for dry-run previewing WantedGallery rules, and for the global ban filters."""

from __future__ import annotations

import json
from typing import Any

from django.conf import settings
from django.contrib.admin.views.decorators import staff_member_required
from django.http import HttpRequest, HttpResponse, JsonResponse
from django.shortcuts import render

from viewer.services.ban_rules import BanRules, load_ban_rules, replace_ban_rules
from viewer.services.rule_preview import (
    DEFAULT_BAN_SAMPLE_LIMIT,
    DEFAULT_WANTED_SAMPLE_LIMIT,
    preview_ban_filters,
    preview_wanted_gallery_rule,
)
from viewer.utils.actions import event_log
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


def can_edit_ban_rules(user: Any) -> bool:
    return bool(user.is_superuser or (user.has_perm("viewer.add_banrule") and user.has_perm("viewer.delete_banrule")))


def _read_json_object(request: HttpRequest) -> dict[str, Any]:
    try:
        payload = json.loads(request.body.decode("utf-8", errors="replace") or "{}")
    except ValueError as exc:
        raise ValueError("Invalid JSON body.") from exc
    if not isinstance(payload, dict):
        raise ValueError("Request body must be a JSON object.")
    return payload


def ban_filters_preview_api(request: HttpRequest) -> JsonResponse:
    """Dry-run candidate global ban filters against the gallery DB, compared with the saved ones."""
    authenticated, user = double_check_auth(request)
    if not authenticated or user is None:
        return JsonResponse({"error": "Authentication required."}, status=403)
    if not user.is_staff:
        return JsonResponse({"error": "Permission denied."}, status=403)
    if request.method != "POST":
        return JsonResponse({"error": "Method not allowed."}, status=405)

    try:
        payload = _read_json_object(request)
    except ValueError as exc:
        return JsonResponse({"valid": False, "error": str(exc)}, status=400)

    result = preview_ban_filters(
        banned_tags=payload.get("banned_tags"),
        banned_uploaders=payload.get("banned_uploaders"),
        banned_search_queries=payload.get("banned_search_queries"),
        ignore_global_filters=bool(getattr(settings.CRAWLER_SETTINGS, "ignore_global_filters", False)),
        compare_with_active=bool(payload.get("compare_with_active", True)),
        sample_limit=payload.get("sample_limit", DEFAULT_BAN_SAMPLE_LIMIT),
    )
    return JsonResponse(result)


def ban_filters_save_api(request: HttpRequest) -> JsonResponse:
    """Save the global ban filters: the lists sent become the rules (every process uses them within seconds)."""
    authenticated, user = double_check_auth(request)
    if not authenticated or user is None:
        return JsonResponse({"error": "Authentication required."}, status=403)
    if not (user.is_staff and can_edit_ban_rules(user)):
        return JsonResponse({"error": "You need permission to add and delete ban rules."}, status=403)
    if request.method != "POST":
        return JsonResponse({"error": "Method not allowed."}, status=405)

    try:
        payload = _read_json_object(request)
    except ValueError as exc:
        return JsonResponse({"success": False, "error": str(exc)}, status=400)
    lists: dict[str, list[str]] = {}
    for key in ("banned_tags", "banned_uploaders", "banned_search_queries"):
        value = payload.get(key)
        if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
            return JsonResponse({"success": False, "error": f"{key} must be a list of strings."}, status=400)
        lists[key] = value

    change = replace_ban_rules(
        tags=lists["banned_tags"],
        uploaders=lists["banned_uploaders"],
        search_queries=lists["banned_search_queries"],
        user=user,
    )
    if change.added_count or change.removed_count:
        summary = "; ".join(
            [f"+{kind}: {', '.join(values)}" for kind, values in change.added.items()]
            + [f"-{kind}: {', '.join(values)}" for kind, values in change.removed.items()]
        )
        event_log(user, "CHANGE_BAN_RULES", data=summary, result=f"{change.added_count} added, {change.removed_count} removed")
    rules = load_ban_rules()
    return JsonResponse(
        {
            "success": True,
            "added": change.added,
            "removed": change.removed,
            "message": f"Saved the ban filters: {change.added_count} added, {change.removed_count} removed.",
            "active": _rules_payload(rules),
        }
    )


def _rules_payload(rules: BanRules) -> dict[str, list[str]]:
    return {
        "banned_tags": sorted(rules.tags),
        "banned_uploaders": sorted(rules.uploaders),
        "banned_search_queries": list(rules.search_queries),
    }


@staff_member_required(login_url="viewer:login")
def ban_filters_page(request: HttpRequest) -> HttpResponse:
    """The global ban filters: edit them, dry-run the changes against the gallery DB, and save them."""
    active = _rules_payload(load_ban_rules())
    context: dict[str, Any] = {
        "banned_tags_text": "\n".join(active["banned_tags"]),
        "banned_uploaders_text": "\n".join(active["banned_uploaders"]),
        "banned_search_queries_text": "\n".join(active["banned_search_queries"]),
        "active_counts": {
            "tags": len(active["banned_tags"]),
            "uploaders": len(active["banned_uploaders"]),
            "search_queries": len(active["banned_search_queries"]),
        },
        "ignore_global_filters": bool(getattr(settings.CRAWLER_SETTINGS, "ignore_global_filters", False)),
        "es_enabled": bool(getattr(settings, "ES_ENABLED", False)),
        "es_match_enabled": bool(getattr(settings, "ES_MATCH_ENABLED", False)),
        "can_edit": can_edit_ban_rules(request.user),
    }
    return render(request, "viewer/ban_filters_preview.html", context)
