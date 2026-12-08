"""Saved filter presets ("Smart Views"): cleaning, permissions, querying, and serialization."""

from __future__ import annotations

import datetime
import typing
from collections.abc import Mapping
from urllib.parse import urlencode

from django.db.models import Q, QuerySet
from django.http import QueryDict
from django.urls import reverse

from viewer.models import SavedFilterPreset
from viewer.services import archive_selection, gallery_selection
from viewer.views.head.common import gallery_order_fields, wanted_gallery_order_fields

if typing.TYPE_CHECKING:
    from django.contrib.auth.models import AnonymousUser, User

    from viewer.models import Archive

MAX_TEXT_LENGTH = 500
MAX_NAME_LENGTH = 120
MAX_DESCRIPTION_LENGTH = 1000

# Gallery preset filters (superset of manage_galleries and gallery_picker).
GALLERY_TEXT_FILTERS = [
    "title",
    "tags",
    "link",
    "provider",
    "category",
    "uploader",
    "dl_type",
    "reason",
    "comment",
]
GALLERY_NUMBER_FILTERS = [
    "rating_from",
    "rating_to",
    "filecount_from",
    "filecount_to",
    "filesize_from",
    "filesize_to",
]
GALLERY_DATE_FILTERS = ["posted_from", "posted_to", "create_from", "create_to"]
GALLERY_FLAG_FILTERS = [
    "public",
    "non_public",
    "not_public",
    "expunged",
    "disowned",
    "hidden",
    "fjord",
    "not_used",
    "not_used_including_groups",
    "only_used",
    "used",
    "contains",
    "not_contains",
    "contained",
    "contained_container",
    "contained_magazine",
    "not_contained",
    "not_contained_container",
    "not_contained_magazine",
    "empty_comment",
    "missing_thumbnail",
    "tags_or",
    "is-not-in-groups",
    "is-in-single-group",
    "any_status",
    "not_normal",
]
GALLERY_STAFF_FILTERS = {"any_status", "not_normal"}
GALLERY_ALL_FILTERS = GALLERY_TEXT_FILTERS + GALLERY_NUMBER_FILTERS + GALLERY_DATE_FILTERS + GALLERY_FLAG_FILTERS
GALLERY_SORT_FIELDS = set(gallery_order_fields) | {"public_date", "last_modified"}

# Wanted gallery preset filters.
WANTED_TEXT_FILTERS = ["title", "tags", "provider", "book_type", "publisher", "reason", "mention-source"]
WANTED_NUMBER_FILTERS = ["wanted_page_count_lower", "wanted_page_count_upper"]
WANTED_FLAG_FILTERS = [
    "not_used",
    "wanted-should-search",
    "wanted-should-search-not",
    "wanted-found",
    "wanted-not-found",
    "wanted-no-found-galleries",
    "with-possible-matches",
    "restricted-to-links",
]
WANTED_ALL_FILTERS = WANTED_TEXT_FILTERS + WANTED_NUMBER_FILTERS + WANTED_FLAG_FILTERS
WANTED_SORT_FIELDS = set(wanted_gallery_order_fields)

SORT_KEYS = {"sort", "asc_desc", "sort_by"}


def _is_authenticated(user: "User | AnonymousUser | None") -> bool:
    return bool(user is not None and getattr(user, "is_authenticated", False))


def _is_staff(user: "User | AnonymousUser | None") -> bool:
    return bool(_is_authenticated(user) and getattr(user, "is_staff", False))


def can_manage_wanted(user: "User | AnonymousUser | None") -> bool:
    if not _is_authenticated(user):
        return False
    assert user is not None
    return bool(
        getattr(user, "is_staff", False)
        or user.has_perm("viewer.view_wantedgallery")
        or user.has_perm("viewer.change_wantedgallery")
        or user.has_perm("viewer.add_wantedgallery")
    )


def can_create_preset(user: "User | AnonymousUser | None", target: str) -> bool:
    if not _is_authenticated(user):
        return False
    assert user is not None
    if target == SavedFilterPreset.Target.ARCHIVE:
        return archive_selection.can_use_archive_picker(user)
    if target == SavedFilterPreset.Target.GALLERY:
        return gallery_selection.can_use_gallery_picker(user)
    if target == SavedFilterPreset.Target.WANTED:
        return can_manage_wanted(user)
    return False


def can_share_preset(user: "User | AnonymousUser | None", target: str) -> bool:
    if not _is_authenticated(user):
        return False
    assert user is not None
    if getattr(user, "is_staff", False):
        return True
    if target == SavedFilterPreset.Target.ARCHIVE:
        return bool(user.has_perm("viewer.manage_archive"))
    if target == SavedFilterPreset.Target.GALLERY:
        return bool(user.has_perm("viewer.manage_gallery"))
    if target == SavedFilterPreset.Target.WANTED:
        return can_manage_wanted(user)
    return False


def can_edit_preset(preset: SavedFilterPreset, user: "User | AnonymousUser | None") -> bool:
    if not _is_authenticated(user):
        return False
    assert user is not None
    if getattr(user, "is_staff", False):
        return True
    return preset.owner_id is not None and preset.owner_id == user.pk


def _clean_gallery_filter(params: Mapping[str, typing.Any], user: "User | AnonymousUser | None") -> dict[str, str]:
    if not gallery_selection.can_use_gallery_picker(user):
        return {}
    assert user is not None
    can_staff_or_manage = bool(getattr(user, "is_staff", False) or user.has_perm("viewer.manage_gallery"))
    cleaned: dict[str, str] = {}
    for key in GALLERY_ALL_FILTERS:
        if key not in params:
            continue
        if key in GALLERY_STAFF_FILTERS and not can_staff_or_manage:
            continue
        value = params[key]
        if isinstance(value, bool):
            value = "1" if value else ""
        if not isinstance(value, (str, int, float)):
            continue
        value = str(value).strip()[:MAX_TEXT_LENGTH]
        if not value or (key in GALLERY_FLAG_FILTERS and value.lower() in ("0", "false", "off")):
            continue
        if key in GALLERY_FLAG_FILTERS:
            value = "1"
        elif key in GALLERY_NUMBER_FILTERS:
            try:
                float(value)
            except ValueError:
                raise ValueError(f"Filter '{key}' must be a number, got '{value}'.")
        elif key in GALLERY_DATE_FILTERS:
            try:
                datetime.date.fromisoformat(value)
            except ValueError:
                raise ValueError(f"Filter '{key}' must be a date (YYYY-MM-DD), got '{value}'.")
        cleaned[key] = value
    sort = str(params.get("sort", "") or "")
    if sort in GALLERY_SORT_FIELDS:
        cleaned["sort"] = sort
    asc_desc = str(params.get("asc_desc", "") or "")
    if asc_desc in ("asc", "desc"):
        cleaned["asc_desc"] = asc_desc
    return cleaned


def _clean_wanted_filter(params: Mapping[str, typing.Any], user: "User | AnonymousUser | None") -> dict[str, str]:
    if not can_manage_wanted(user):
        return {}
    cleaned: dict[str, str] = {}
    for key in WANTED_ALL_FILTERS:
        if key not in params:
            continue
        value = params[key]
        if isinstance(value, bool):
            value = "1" if value else ""
        if not isinstance(value, (str, int, float)):
            continue
        value = str(value).strip()[:MAX_TEXT_LENGTH]
        if not value or (key in WANTED_FLAG_FILTERS and value.lower() in ("0", "false", "off")):
            continue
        if key in WANTED_FLAG_FILTERS:
            value = "1"
        elif key in WANTED_NUMBER_FILTERS:
            try:
                int(value)
            except ValueError:
                raise ValueError(f"Filter '{key}' must be an integer, got '{value}'.")
        cleaned[key] = value
    sort = str(params.get("sort", "") or "")
    if sort in WANTED_SORT_FIELDS:
        cleaned["sort"] = sort
    asc_desc = str(params.get("asc_desc", "") or "")
    if asc_desc in ("asc", "desc"):
        cleaned["asc_desc"] = asc_desc
    return cleaned


def clean_preset_filter(
    target: str, params: Mapping[str, typing.Any], user: "User | AnonymousUser | None"
) -> dict[str, str]:
    """Validate and clean ``params`` for ``target`` according to ``user``'s permissions."""
    if target == SavedFilterPreset.Target.ARCHIVE:
        return archive_selection.clean_filter(params, user)
    if target == SavedFilterPreset.Target.GALLERY:
        return _clean_gallery_filter(params, user)
    if target == SavedFilterPreset.Target.WANTED:
        return _clean_wanted_filter(params, user)
    raise ValueError(f"Unknown preset target '{target}'.")


def describe_preset_filter(target: str, params: Mapping[str, str]) -> str:
    if target == SavedFilterPreset.Target.ARCHIVE:
        return archive_selection.describe_filter(params)
    flag_set = GALLERY_FLAG_FILTERS if target == SavedFilterPreset.Target.GALLERY else WANTED_FLAG_FILTERS
    parts = []
    for key, value in params.items():
        if key in SORT_KEYS:
            continue
        parts.append(key if key in flag_set else f"{key}={value}")
    return ", ".join(parts) or "no filters"


def has_disallowed_filters(preset: SavedFilterPreset, user: "User | AnonymousUser | None") -> bool:
    """Whether ``preset`` contains filter keys ``user`` is not permitted to use."""
    params = preset.filter_params or {}
    if preset.target == SavedFilterPreset.Target.ARCHIVE:
        if not _is_authenticated(user):
            return not archive_selection.is_filter_public_safe(params)
        if archive_selection.can_use_archive_picker(user):
            return bool(archive_selection.disallowed_filter_keys(params, user))
        # Regular authenticated users (on main search/RSS) may only use public-safe filters or only_favorites.
        filtered = {k: v for k, v in params.items() if k not in ("only_favorites", "non_public", "extracted")}
        return not archive_selection.is_filter_public_safe(filtered)
    if preset.target == SavedFilterPreset.Target.GALLERY:
        if not _is_authenticated(user):
            return True
        assert user is not None
        if getattr(user, "is_staff", False) or user.has_perm("viewer.manage_gallery"):
            return False
        return any(k in GALLERY_STAFF_FILTERS and params.get(k) for k in params)
    if preset.target == SavedFilterPreset.Target.WANTED:
        return not can_manage_wanted(user)
    return True


def can_use_preset(
    preset: SavedFilterPreset,
    user: "User | AnonymousUser | None",
    *,
    allow_public_for_anonymous: bool = False,
) -> bool:
    """Whether ``user`` is allowed to see and apply ``preset``."""
    if not _is_authenticated(user):
        return bool(
            allow_public_for_anonymous
            and preset.target == SavedFilterPreset.Target.ARCHIVE
            and preset.is_public
            and archive_selection.is_filter_public_safe(preset.filter_params or {})
        )
    assert user is not None
    is_owner = preset.owner_id is not None and preset.owner_id == user.pk
    if not (is_owner or preset.is_shared or preset.is_public or getattr(user, "is_staff", False)):
        return False
    return not has_disallowed_filters(preset, user)


def visible_presets(
    user: "User | AnonymousUser | None",
    target: str = SavedFilterPreset.Target.ARCHIVE,
    *,
    allow_public_for_anonymous: bool = False,
) -> list[SavedFilterPreset]:
    """Presets for ``target`` that ``user`` may see and use."""
    qs = SavedFilterPreset.objects.filter(target=target).select_related("owner")
    if not _is_authenticated(user):
        if not (allow_public_for_anonymous and target == SavedFilterPreset.Target.ARCHIVE):
            return []
        candidates = list(qs.filter(is_public=True))
    elif _is_staff(user):
        candidates = list(qs)
    else:
        assert user is not None
        candidates = list(qs.filter(Q(owner=user) | Q(is_shared=True) | Q(is_public=True)))
    return [
        preset
        for preset in candidates
        if can_use_preset(preset, user, allow_public_for_anonymous=allow_public_for_anonymous)
    ]


def get_usable_preset(
    identifier: str | int | None,
    user: "User | AnonymousUser | None",
    target: str = SavedFilterPreset.Target.ARCHIVE,
    *,
    allow_public_for_anonymous: bool = False,
) -> SavedFilterPreset | None:
    """Look up a preset by slug or numeric pk and return it only if ``user`` may use it."""
    if identifier is None:
        return None
    raw = str(identifier).strip()
    if not raw:
        return None
    qs = SavedFilterPreset.objects.filter(target=target).select_related("owner")
    preset = qs.filter(slug=raw).first()
    if preset is None and raw.isdigit():
        preset = qs.filter(pk=int(raw)).first()
    if preset is None:
        return None
    if not can_use_preset(preset, user, allow_public_for_anonymous=allow_public_for_anonymous):
        return None
    return preset


def filter_params_for_background_job(preset: SavedFilterPreset) -> dict[str, str]:
    """Preset filter params stripped of user-relative filters (e.g. ``only_favorites``) for worker/CLI jobs."""
    params = dict(preset.filter_params or {})
    for key in archive_selection.USER_RELATIVE_FILTERS:
        params.pop(key, None)
    return params


def archives_for_preset(preset: SavedFilterPreset) -> QuerySet[Archive]:
    """Unordered, unannotated Archive queryset matching an archive preset (for workers, CLI, report counts)."""
    if preset.target != SavedFilterPreset.Target.ARCHIVE:
        raise ValueError("Preset target must be 'archive'.")
    return archive_selection.archives_matching(filter_params_for_background_job(preset))


def merge_preset_into_querydict(request_get: QueryDict, preset: SavedFilterPreset | None) -> QueryDict:
    """Build an effective QueryDict where ``preset.filter_params`` act as defaults and explicit GET params override."""
    if preset is None:
        return request_get
    merged = QueryDict("", mutable=True)
    for key, value in (preset.filter_params or {}).items():
        if value not in ("", None):
            merged[key] = str(value)
    for key in request_get:
        if key == "preset":
            merged[key] = str(request_get.get(key, ""))
            continue
        values = request_get.getlist(key)
        if values:
            merged.setlist(key, values)
    return merged


def preset_target_url(preset: SavedFilterPreset) -> str:
    """Primary management/browse URL for applying this preset."""
    if preset.target == SavedFilterPreset.Target.ARCHIVE:
        base = reverse("viewer:manage-archives")
    elif preset.target == SavedFilterPreset.Target.GALLERY:
        base = reverse("viewer:manage-galleries")
    else:
        base = reverse("viewer:wanted-galleries")
    return f"{base}?{urlencode({'preset': preset.slug})}"


def preset_to_json(preset: SavedFilterPreset, user: "User | AnonymousUser | None" = None) -> dict[str, typing.Any]:
    data: dict[str, typing.Any] = {
        "id": preset.pk,
        "name": preset.name,
        "slug": preset.slug,
        "description": preset.description,
        "target": preset.target,
        "filter_params": dict(preset.filter_params or {}),
        "filter_description": describe_preset_filter(preset.target, preset.filter_params or {}),
        "owner": preset.owner.username if preset.owner else None,
        "is_owner": bool(user is not None and preset.owner_id is not None and preset.owner_id == getattr(user, "pk", None)),
        "is_shared": preset.is_shared,
        "is_public": preset.is_public,
        "pin_to_report": preset.pin_to_report,
        "position": preset.position,
        "can_edit": can_edit_preset(preset, user),
        "url": preset_target_url(preset),
        "created_at": preset.created_at.isoformat() if preset.created_at else None,
        "updated_at": preset.updated_at.isoformat() if preset.updated_at else None,
    }
    if preset.target == SavedFilterPreset.Target.ARCHIVE:
        data["search_url"] = f"{reverse('viewer:archive-search')}?{urlencode({'preset': preset.slug})}"
        data["rss_url"] = f"{reverse('viewer:archive-rss')}?{urlencode({'preset': preset.slug})}"
    return data


def validate_and_save_preset(
    *,
    user: "User",
    target: str,
    name: str,
    filter_params: Mapping[str, typing.Any],
    description: str = "",
    is_shared: bool = False,
    is_public: bool = False,
    pin_to_report: bool = False,
    position: int = 0,
    preset: SavedFilterPreset | None = None,
) -> SavedFilterPreset:
    """Validate permissions, clean filter_params, and create or update a ``SavedFilterPreset``."""
    if target not in SavedFilterPreset.Target.values:
        raise ValueError(f"Unknown preset target '{target}'.")
    if preset is None:
        if not can_create_preset(user, target):
            raise PermissionError("You don't have permission to create presets for this target.")
    else:
        if not can_edit_preset(preset, user):
            raise PermissionError("You don't have permission to edit this preset.")
        target = preset.target

    clean_name = name.strip()[:MAX_NAME_LENGTH]
    if not clean_name:
        raise ValueError("Preset name is required.")

    cleaned_filter = clean_preset_filter(target, filter_params, user)
    if not cleaned_filter:
        raise ValueError("Preset must include at least one valid filter or sort option.")

    clean_description = description.strip()[:MAX_DESCRIPTION_LENGTH]
    staff = _is_staff(user)
    final_shared = bool(is_shared) and can_share_preset(user, target)
    final_public = bool(is_public) and staff and target == SavedFilterPreset.Target.ARCHIVE
    if final_public and not archive_selection.is_filter_public_safe(cleaned_filter):
        raise ValueError(
            "Public presets can only use public-safe filters (no private, mark, recycled, storage, or favorite filters)."
        )
    final_pin = bool(pin_to_report) and staff and target == SavedFilterPreset.Target.ARCHIVE
    if final_pin and any(k in cleaned_filter for k in archive_selection.USER_RELATIVE_FILTERS):
        raise ValueError("Presets pinned to the Admin Report cannot use user-specific filters like 'only_favorites'.")

    try:
        clean_position = max(0, int(position))
    except (TypeError, ValueError):
        clean_position = 0

    if preset is None:
        return SavedFilterPreset.objects.create(
            name=clean_name,
            description=clean_description,
            target=target,
            filter_params=cleaned_filter,
            owner=user,
            is_shared=final_shared,
            is_public=final_public,
            pin_to_report=final_pin,
            position=clean_position,
        )

    preset.name = clean_name
    preset.description = clean_description
    preset.filter_params = cleaned_filter
    preset.is_shared = final_shared
    preset.is_public = final_public
    preset.pin_to_report = final_pin
    preset.position = clean_position
    preset.save()
    return preset
