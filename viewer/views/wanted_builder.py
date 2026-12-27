"""Views and JSON API endpoints for the interactive Wanted Gallery Builder."""

from __future__ import annotations

import json
from typing import Any

from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.http import HttpRequest, HttpResponse, JsonResponse
from django.shortcuts import render

from viewer.models import ArchiveGroup, BanRule, Category, Provider
from viewer.services.ban_rules import clear_cache as clear_ban_rules_cache
from viewer.services.wanted_builder import (
    DEFAULT_FACET_LIMIT,
    DEFAULT_SAMPLE_LIMIT,
    create_wanted_galleries_from_builder,
    discover_taste_gaps,
    explore_tastes,
    load_facet_page,
    seed_from_object,
    suggest_items,
)
from viewer.utils.actions import event_log
from viewer.utils.requests import double_check_auth


def can_use_wanted_builder(user: Any) -> bool:
    if user is None or not user.is_authenticated:
        return False
    return bool(
        user.is_staff
        or user.has_perm("viewer.add_wantedgallery")
        or user.has_perm("viewer.change_wantedgallery")
        or user.has_perm("viewer.view_wantedgallery")
    )


def can_create_wanted(user: Any) -> bool:
    if user is None or not user.is_authenticated:
        return False
    return bool(user.is_staff or user.has_perm("viewer.add_wantedgallery"))


def can_change_wanted(user: Any) -> bool:
    if user is None or not user.is_authenticated:
        return False
    return bool(user.is_staff or user.has_perm("viewer.change_wantedgallery"))


def can_add_ban_rule(user: Any) -> bool:
    if user is None or not user.is_authenticated:
        return False
    return bool(user.is_superuser or (user.is_staff and user.has_perm("viewer.add_banrule")))


def _read_json_object(request: HttpRequest) -> dict[str, Any]:
    if not request.body:
        return {}
    try:
        payload = json.loads(request.body.decode("utf-8", errors="replace"))
    except ValueError as exc:
        raise ValueError("Invalid JSON body.") from exc
    if not isinstance(payload, dict):
        raise ValueError("Request body must be a JSON object.")
    return payload


@login_required
def wanted_builder_page(request: HttpRequest) -> HttpResponse:
    """Render the interactive Wanted Gallery Builder workbench."""
    if not can_use_wanted_builder(request.user):
        raise PermissionDenied("You do not have permission to use the Wanted Gallery Builder.")

    # Optional deep-link seed (?from_archive=N | ?from_gallery=N | ?from_wanted=N&mode=edit|clone | ?tag=artist:foo)
    initial_seed: dict[str, Any] | None = None
    initial_seed_label = ""
    initial_extra_tags: list[str] = []

    for param, source_type in (
        ("from_archive", "archive"),
        ("from_gallery", "gallery"),
        ("from_wanted", "wanted"),
    ):
        raw_id = request.GET.get(param)
        if raw_id and raw_id.isdigit():
            mode = request.GET.get("mode", "clone")
            res = seed_from_object(source_type, int(raw_id), mode=mode)
            if res.get("valid"):
                initial_seed = res["seed"]
                initial_seed_label = res.get("source_label", "")
                initial_extra_tags = res.get("extra_tags", [])
            break

    if initial_seed is None:
        raw_tags = [t.strip() for t in request.GET.getlist("tag") if t.strip()]
        if raw_tags:
            initial_seed = {"wanted_tags": raw_tags}

    archive_groups = list(
        ArchiveGroup.objects.order_by("position", "title").values("id", "title", "group_type")
    )
    static_archive_groups = [g for g in archive_groups if g["group_type"] == ArchiveGroup.GroupType.STATIC]
    providers = list(Provider.objects.order_by("name").values("slug", "name"))
    categories = list(Category.objects.order_by("name").values_list("name", flat=True))

    bootstrap_data = {
        "es_enabled": bool(getattr(settings, "ES_ENABLED", False)),
        "es_match_enabled": bool(getattr(settings, "ES_MATCH_ENABLED", False)),
        "can_create": can_create_wanted(request.user),
        "can_change": can_change_wanted(request.user),
        "can_add_ban_rule": can_add_ban_rule(request.user),
        "is_staff": bool(request.user.is_staff),
        "providers": providers,
        "categories": categories,
        "archive_groups": archive_groups,
        "static_archive_groups": static_archive_groups,
        "initial_seed": initial_seed,
        "initial_seed_label": initial_seed_label,
        "initial_extra_tags": initial_extra_tags,
    }

    return render(
        request,
        "viewer/wanted_builder.html",
        {
            "bootstrap_data": bootstrap_data,
            "archive_groups": archive_groups,
            "static_archive_groups": static_archive_groups,
            "es_enabled": bootstrap_data["es_enabled"],
            "es_match_enabled": bootstrap_data["es_match_enabled"],
            "can_create": bootstrap_data["can_create"],
            "can_change": bootstrap_data["can_change"],
            "can_add_ban_rule": bootstrap_data["can_add_ban_rule"],
        },
    )


def wanted_builder_explore_api(request: HttpRequest) -> JsonResponse:
    """Live faceted exploration + rule impact + overlap detection."""
    authenticated, user = double_check_auth(request)
    if not authenticated or user is None:
        return JsonResponse({"error": "Authentication required."}, status=403)
    if not can_use_wanted_builder(user):
        return JsonResponse({"error": "Permission denied."}, status=403)
    if request.method != "POST":
        return JsonResponse({"error": "Method not allowed."}, status=405)

    try:
        payload = _read_json_object(request)
    except ValueError as exc:
        return JsonResponse({"valid": False, "error": str(exc)}, status=400)

    sample_limit = payload.get("sample_limit", DEFAULT_SAMPLE_LIMIT)
    facet_limit = payload.get("facet_limit", DEFAULT_FACET_LIMIT)
    result = explore_tastes(
        payload,
        user=user,
        sample_limit=sample_limit,
        facet_limit=facet_limit,
    )
    status = 200 if result.get("valid") else 400
    return JsonResponse(result, status=status)


def wanted_builder_facet_api(request: HttpRequest) -> JsonResponse:
    """Paginate a single Explorer facet ('Get next') without recomputing the whole page."""
    authenticated, user = double_check_auth(request)
    if not authenticated or user is None:
        return JsonResponse({"error": "Authentication required."}, status=403)
    if not can_use_wanted_builder(user):
        return JsonResponse({"error": "Permission denied."}, status=403)
    if request.method != "POST":
        return JsonResponse({"error": "Method not allowed."}, status=405)

    try:
        payload = _read_json_object(request)
    except ValueError as exc:
        return JsonResponse({"valid": False, "error": str(exc)}, status=400)

    result = load_facet_page(payload, user=user)
    status = 200 if result.get("valid") else 400
    return JsonResponse(result, status=status)


def wanted_builder_gaps_api(request: HttpRequest) -> JsonResponse:
    """Discover unwatched favorite artists/groups/parodies and likely avoid candidates."""
    authenticated, user = double_check_auth(request)
    if not authenticated or user is None:
        return JsonResponse({"error": "Authentication required."}, status=403)
    if not can_use_wanted_builder(user):
        return JsonResponse({"error": "Permission denied."}, status=403)
    if request.method != "GET":
        return JsonResponse({"error": "Method not allowed."}, status=405)

    raw_group = request.GET.get("archive_group_id")
    archive_group_id: int | None = None
    if raw_group and raw_group.isdigit():
        archive_group_id = int(raw_group)

    raw_rating = request.GET.get("min_rating")
    min_rating: float | None = None
    if raw_rating:
        try:
            min_rating = float(raw_rating)
        except ValueError:
            return JsonResponse({"error": "Invalid min_rating."}, status=400)

    only_favorites = request.GET.get("only_favorites", "").lower() in ("1", "true", "yes")
    raw_limit = request.GET.get("limit")
    try:
        limit = int(raw_limit) if raw_limit else 18
    except ValueError:
        limit = 18

    try:
        artists_offset = max(0, int(request.GET.get("artists_offset") or 0))
    except ValueError:
        artists_offset = 0
    try:
        groups_offset = max(0, int(request.GET.get("groups_offset") or 0))
    except ValueError:
        groups_offset = 0

    data = discover_taste_gaps(
        user=user,
        archive_group_id=archive_group_id,
        min_rating=min_rating,
        only_favorites=only_favorites,
        limit=limit,
        artists_offset=artists_offset,
        groups_offset=groups_offset,
    )
    return JsonResponse(data)


def wanted_builder_suggest_api(request: HttpRequest) -> JsonResponse:
    """Categorized autocomplete for tags, uploaders, providers, categories, and seed objects."""
    authenticated, user = double_check_auth(request)
    if not authenticated or user is None:
        return JsonResponse({"error": "Authentication required."}, status=403)
    if not can_use_wanted_builder(user):
        return JsonResponse({"error": "Permission denied."}, status=403)
    if request.method != "GET":
        return JsonResponse({"error": "Method not allowed."}, status=405)

    query = request.GET.get("q", "")
    kind = request.GET.get("kind", "all")
    raw_limit = request.GET.get("limit")
    try:
        limit = int(raw_limit) if raw_limit else 10
    except ValueError:
        limit = 10

    return JsonResponse(suggest_items(query, kind=kind, limit=limit))


def wanted_builder_seed_api(request: HttpRequest) -> JsonResponse:
    """Extract an initial taste seed from an Archive, Gallery, or WantedGallery."""
    authenticated, user = double_check_auth(request)
    if not authenticated or user is None:
        return JsonResponse({"error": "Authentication required."}, status=403)
    if not can_use_wanted_builder(user):
        return JsonResponse({"error": "Permission denied."}, status=403)
    if request.method != "GET":
        return JsonResponse({"error": "Method not allowed."}, status=405)

    source_type = request.GET.get("type", "")
    raw_id = request.GET.get("id", "")
    mode = request.GET.get("mode", "clone")
    if not raw_id.isdigit():
        return JsonResponse({"valid": False, "error": "Invalid object id."}, status=400)

    res = seed_from_object(source_type, int(raw_id), mode=mode)
    return JsonResponse(res, status=200 if res.get("valid") else 404)


def wanted_builder_create_api(request: HttpRequest) -> JsonResponse:
    """Compile and create (or update) WantedGallery record(s) from the builder."""
    authenticated, user = double_check_auth(request)
    if not authenticated or user is None:
        return JsonResponse({"error": "Authentication required."}, status=403)
    if request.method != "POST":
        return JsonResponse({"error": "Method not allowed."}, status=405)

    try:
        payload = _read_json_object(request)
    except ValueError as exc:
        return JsonResponse({"success": False, "error": str(exc)}, status=400)

    mode = str(payload.get("mode") or "create").strip().lower()
    if mode == "update" and not can_change_wanted(user):
        return JsonResponse({"success": False, "error": "Permission denied."}, status=403)
    if mode != "update" and not can_create_wanted(user):
        return JsonResponse({"success": False, "error": "Permission denied."}, status=403)

    result = create_wanted_galleries_from_builder(payload, user=user)
    status = 200 if result.get("success") else 400
    return JsonResponse(result, status=status)


def wanted_builder_ban_uploader_api(request: HttpRequest) -> JsonResponse:
    """Convenience endpoint for staff to add avoided uploader(s) directly to Global Ban Filters."""
    authenticated, user = double_check_auth(request)
    if not authenticated or user is None:
        return JsonResponse({"error": "Authentication required."}, status=403)
    if not can_add_ban_rule(user):
        return JsonResponse({"error": "Permission denied."}, status=403)
    if request.method != "POST":
        return JsonResponse({"error": "Method not allowed."}, status=405)

    try:
        payload = _read_json_object(request)
    except ValueError as exc:
        return JsonResponse({"success": False, "error": str(exc)}, status=400)

    raw_uploaders = payload.get("uploaders")
    if isinstance(raw_uploaders, str):
        uploaders = [raw_uploaders.strip()] if raw_uploaders.strip() else []
    elif isinstance(raw_uploaders, list):
        uploaders = [str(u).strip() for u in raw_uploaders if str(u).strip()]
    else:
        return JsonResponse({"success": False, "error": "uploaders must be a list of strings."}, status=400)

    if not uploaders:
        return JsonResponse({"success": False, "error": "No uploaders provided."}, status=400)

    added: list[str] = []
    already_present: list[str] = []
    for uploader in dict.fromkeys(uploaders):
        _, created = BanRule.objects.get_or_create(
            kind=BanRule.Kind.UPLOADER,
            value=uploader,
            defaults={"user": user, "notes": "Added from Wanted Gallery Builder"},
        )
        if created:
            added.append(uploader)
        else:
            already_present.append(uploader)

    if added:
        clear_ban_rules_cache()
        event_log(
            user,
            "CHANGE_BAN_RULES",
            data=f"+uploader: {', '.join(added)}",
            result=f"{len(added)} added",
        )

    return JsonResponse(
        {
            "success": True,
            "added": added,
            "already_present": already_present,
            "message": (
                f"Added {len(added)} uploader(s) to Global Ban Filters."
                if added
                else "Uploader(s) are already in Global Ban Filters."
            ),
        }
    )
