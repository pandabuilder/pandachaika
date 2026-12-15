"""Service helpers for Static and Dynamic ArchiveGroups, including Smart View integration."""

from __future__ import annotations

import dataclasses
import typing
from collections.abc import Mapping, Sequence
from urllib.parse import urlencode

from django.db import transaction
from django.db.models import Count, F, Prefetch, QuerySet, Window
from django.db.models.functions import RowNumber
from django.http import HttpRequest
from django.urls import reverse

from core.base.utilities import timestamp_or_zero
from viewer.models import Archive, ArchiveGroup, ArchiveGroupEntry, SavedFilterPreset
from viewer.services import archive_selection
from viewer.services.filter_presets import can_use_preset
from viewer.utils.functions import archive_entry_archive_to_json, archive_group_entry_to_json
from viewer.views.head import archive_public_order_fields

if typing.TYPE_CHECKING:
    from django.contrib.auth.models import AnonymousUser, User

DYNAMIC_SNAPSHOT_MAX_ENTRIES = 5000
DYNAMIC_API_ENTRIES_DEFAULT_LIMIT = 200
DYNAMIC_API_ENTRIES_MAX_LIMIT = 500

DETAIL_VIEW_MODES = ("grid", "list", "extended")
DETAIL_PAGE_SIZES = (24, 48, 96)
DEFAULT_DISPLAY_OPTIONS: dict[str, typing.Any] = {
    "view": "grid",
    "per_page": 48,
    "show_thumbnails": True,
}


def clean_display_options(raw: typing.Any) -> dict[str, typing.Any]:
    """Validate and normalize ``ArchiveGroup.display_options``.

    Supported keys:
    - ``view``: ``"grid"``, ``"list"``, or ``"extended"`` (default ``"grid"``)
    - ``per_page``: ``24``, ``48``, or ``96`` (default ``48``)
    - ``show_thumbnails``: ``bool`` (default ``True``)
    """
    if raw is None or raw == "":
        return dict(DEFAULT_DISPLAY_OPTIONS)
    if not isinstance(raw, Mapping):
        raise ValueError("display_options must be a JSON object.")

    cleaned: dict[str, typing.Any] = dict(DEFAULT_DISPLAY_OPTIONS)
    if "view" in raw and raw["view"] not in (None, ""):
        view = str(raw["view"]).strip().lower()
        if view not in DETAIL_VIEW_MODES:
            raise ValueError(f"display_options.view must be one of {', '.join(DETAIL_VIEW_MODES)}, got '{view}'.")
        cleaned["view"] = view

    if "per_page" in raw and raw["per_page"] not in (None, ""):
        try:
            per_page = int(raw["per_page"])
        except (TypeError, ValueError):
            raise ValueError(f"display_options.per_page must be an integer, got '{raw['per_page']}'.")
        if per_page not in DETAIL_PAGE_SIZES:
            raise ValueError(
                f"display_options.per_page must be one of {', '.join(str(x) for x in DETAIL_PAGE_SIZES)}, got '{per_page}'."
            )
        cleaned["per_page"] = per_page

    if "show_thumbnails" in raw and raw["show_thumbnails"] is not None:
        val = raw["show_thumbnails"]
        if isinstance(val, bool):
            cleaned["show_thumbnails"] = val
        elif isinstance(val, (int, float)):
            cleaned["show_thumbnails"] = bool(val)
        elif isinstance(val, str):
            cleaned["show_thumbnails"] = val.strip().lower() not in ("", "0", "false", "off", "no")
        else:
            raise ValueError("display_options.show_thumbnails must be a boolean.")

    return cleaned


def effective_display_options(group: ArchiveGroup) -> dict[str, typing.Any]:
    """Return canonical display options for ``group``, safely falling back to defaults."""
    return {
        "view": group.default_view,
        "per_page": group.default_per_page,
        "show_thumbnails": group.default_show_thumbnails,
    }

# Standard archive filter keys available to users with add/change_archivegroup even without manage_archive.
BASIC_DYNAMIC_ARCHIVE_FILTERS = (
    "title",
    "tags",
    "source_type",
    "reason",
    "category",
    "provider",
    "uploader",
    "match_type",
    "filecount_from",
    "filecount_to",
    "filesize_from",
    "filesize_to",
    "rating_from",
    "rating_to",
    "created_from",
    "created_to",
    "posted_from",
    "posted_to",
    "created_within_days",
    "created_older_than_days",
    "posted_within_days",
    "posted_older_than_days",
    "public",
    "non_public",
    "extracted",
    "hidden",
    "expunged",
    "downloading",
    "archive_group",
)

FILTER_CHIP_LABELS: dict[str, str] = {
    "title": "Title",
    "tags": "Tags",
    "filename": "Filename",
    "source_type": "Source",
    "reason": "Reason",
    "category": "Category",
    "provider": "Provider",
    "uploader": "Uploader",
    "match_type": "Match type",
    "gallery__status": "Gallery status",
    "filecount_from": "Min pages",
    "filecount_to": "Max pages",
    "filesize_from": "Min size",
    "filesize_to": "Max size",
    "rating_from": "Min rating",
    "rating_to": "Max rating",
    "created_from": "Created from",
    "created_to": "Created to",
    "posted_from": "Posted from",
    "posted_to": "Posted to",
    "created_within_days": "Added within (days)",
    "created_older_than_days": "Added older than (days)",
    "posted_within_days": "Posted within (days)",
    "posted_older_than_days": "Posted older than (days)",
    "archive_group": "In group",
    "storage": "Storage",
    "extra_files": "Extra files",
    "extra_file_name": "Extra file name",
    "extra_file_type": "Extra file type",
    "mark_reason": "Mark reason",
    "mark_comment": "Mark comment",
    "mark_extra": "Mark extra",
    "origin": "Mark origin",
    "priority_from": "Min priority",
    "priority_to": "Max priority",
    "public": "Public only",
    "non_public": "Private only",
    "hidden": "Hidden gallery",
    "expunged": "Expunged gallery",
    "extracted": "Extracted",
    "downloading": "Downloading",
    "diff-filesize": "Different size than gallery",
    "gallery-other-archives": "Gallery has other archives",
    "gallery-has-child": "Newer gallery version",
    "no-custom-tags": "No custom tags",
    "with-custom-tags": "Has custom tags",
    "with-scopeless-tags": "Has scopeless tags",
    "with-context-info": "Has context info",
    "no-context-info": "No context info",
    "gallery-in-queue": "Gallery in submit queue",
    "marked": "Marked",
    "and-mark-conditions": "Match all mark conditions",
    "recycled": "Recycled",
    "file_deleted": "File deleted",
    "sort": "Sort",
    "asc_desc": "Order",
}


@dataclasses.dataclass
class DynamicEntryView:
    """Entry-like wrapper around a dynamically matched Archive for template rendering."""

    archive: Archive
    title: str
    position: int
    id: int | None = None


def allowed_dynamic_filter_keys(user: "User | AnonymousUser | None") -> list[str]:
    """Archive filter keys ``user`` may store on a dynamic ArchiveGroup (never user-relative keys)."""
    if user is None or not getattr(user, "is_authenticated", False):
        return []
    if archive_selection.can_use_archive_picker(user):
        return [k for k in archive_selection.allowed_filter_keys(user) if k not in archive_selection.USER_RELATIVE_FILTERS]
    if user.has_perm("viewer.add_archivegroup") or user.has_perm("viewer.change_archivegroup"):
        return [k for k in BASIC_DYNAMIC_ARCHIVE_FILTERS if k in archive_selection.ALL_FILTERS]
    return []


def clean_dynamic_filter(
    params: Mapping[str, typing.Any],
    user: "User | AnonymousUser | None",
    *,
    public: bool = False,
    exclude_group_pk: int | None = None,
) -> dict[str, str]:
    """Validate and normalize filter params for a dynamic ArchiveGroup.

    Enforces:
    - user's allowed filter keys
    - no user-relative filters (e.g. ``only_favorites``)
    - cycle prevention: ``archive_group`` may only reference ``"none"`` or an existing static group
    - public safety: when ``public=True``, only public-safe filter/sort keys are permitted
    """
    allowed = allowed_dynamic_filter_keys(user)
    cleaned = archive_selection.clean_filter(params, user, allowed_keys=allowed)

    for key in archive_selection.USER_RELATIVE_FILTERS:
        cleaned.pop(key, None)

    # Cycle prevention on archive_group references.
    ref_group = cleaned.get("archive_group")
    if ref_group and ref_group != archive_selection.ARCHIVE_GROUP_NONE:
        ref_pk = int(ref_group)
        if exclude_group_pk is not None and ref_pk == exclude_group_pk:
            raise ValueError("A dynamic archive group cannot reference itself in its filter.")
        target_group = ArchiveGroup.objects.filter(pk=ref_pk).first()
        if target_group is None:
            raise ValueError(f"Referenced archive group #{ref_pk} does not exist.")
        if target_group.is_dynamic:
            raise ValueError(
                f"Dynamic archive group filters cannot reference another dynamic group ('{target_group.title}')."
            )

    if public and not archive_selection.is_filter_public_safe(cleaned):
        unsafe = [
            k
            for k, v in cleaned.items()
            if v not in ("", None)
            and (
                (k == "sort" and v not in archive_public_order_fields)
                or (k not in ("sort", "asc_desc") and k not in archive_selection.PUBLIC_ARCHIVE_FILTERS)
            )
        ]
        raise ValueError(
            "Public dynamic archive groups can only use public-safe filters. "
            f"Disallowed key(s): {', '.join(sorted(unsafe))}."
        )

    return cleaned


def validate_dynamic_preset(
    preset: SavedFilterPreset,
    user: "User | AnonymousUser | None",
    *,
    public: bool = False,
    exclude_group_pk: int | None = None,
) -> dict[str, str]:
    """Ensure ``preset`` is a usable archive Smart View and clean its filter params for a dynamic ArchiveGroup."""
    if preset.target != SavedFilterPreset.Target.ARCHIVE:
        raise ValueError("Only Archive Smart Views can be linked to a dynamic archive group.")
    if not can_use_preset(preset, user, allow_public_for_anonymous=False):
        raise PermissionError("You do not have permission to use this Smart View.")
    return clean_dynamic_filter(
        preset.filter_params or {},
        user,
        public=public,
        exclude_group_pk=exclude_group_pk,
    )


def _safe_dynamic_params_for_viewer(
    raw_params: Mapping[str, str],
    *,
    authenticated: bool,
    user: "User | AnonymousUser | None" = None,
    can_view_recycled_override: bool | None = None,
    exclude_group_pk: int | None = None,
) -> tuple[dict[str, str], bool]:
    """Return ``(params, can_view_recycled)`` stripped of any disallowed or recursive keys for the viewer."""
    params = {str(k): str(v) for k, v in raw_params.items() if v not in ("", None)}

    for key in archive_selection.USER_RELATIVE_FILTERS:
        params.pop(key, None)

    # Guard against recursive dynamic archive_group references even if manually edited in DB.
    ref_group = params.get("archive_group")
    if ref_group and ref_group != archive_selection.ARCHIVE_GROUP_NONE:
        if not ref_group.isdigit():
            params.pop("archive_group", None)
        else:
            ref_pk = int(ref_group)
            if exclude_group_pk is not None and ref_pk == exclude_group_pk:
                params.pop("archive_group", None)
            elif ArchiveGroup.objects.filter(pk=ref_pk, group_type=ArchiveGroup.GroupType.DYNAMIC).exists():
                params.pop("archive_group", None)

    if not authenticated:
        safe: dict[str, str] = {}
        for key, value in params.items():
            if key in archive_selection.PUBLIC_ARCHIVE_FILTERS:
                safe[key] = value
            elif key == "sort" and value in archive_public_order_fields:
                safe[key] = value
            elif key == "asc_desc" and value in ("asc", "desc"):
                safe[key] = value
        if "sort" not in safe:
            safe["sort"] = "public_date"
        return safe, False

    is_staff = bool(user is not None and getattr(user, "is_authenticated", False) and getattr(user, "is_staff", False))
    if can_view_recycled_override is not None:
        can_view_recycled = can_view_recycled_override
    else:
        can_view_recycled = bool(
            is_staff
            or (
                user is not None
                and getattr(user, "is_authenticated", False)
                and user.has_perm("viewer.recycle_archive")
            )
        )

    can_view_marks = bool(
        is_staff
        or (user is not None and getattr(user, "is_authenticated", False) and user.has_perm("viewer.view_marks"))
    )
    if not can_view_marks:
        for key in archive_selection.MARK_FILTERS:
            params.pop(key, None)
    if not is_staff:
        params.pop("storage", None)
    if not can_view_recycled:
        for key in archive_selection.RECYCLE_FILTERS:
            params.pop(key, None)

    return params, can_view_recycled


def resolve_group_archives(
    group: ArchiveGroup,
    *,
    authenticated: bool,
    user: "User | AnonymousUser | None" = None,
    can_view_recycled_override: bool | None = None,
) -> QuerySet[Archive]:
    """Return the ordered Archive queryset belonging to ``group`` (static or dynamic)."""
    if group.is_static:
        static_qs: QuerySet[Archive] = Archive.objects.filter(archivegroupentry__archive_group=group).order_by(
            F("archivegroupentry__position").asc(nulls_last=True), "archivegroupentry__pk"
        )
        if not authenticated:
            static_qs = static_qs.filter(public=True)
        return static_qs

    safe_params, can_view_recycled = _safe_dynamic_params_for_viewer(
        group.effective_filter_params,
        authenticated=authenticated,
        user=user,
        can_view_recycled_override=can_view_recycled_override,
        exclude_group_pk=group.pk,
    )
    qs: QuerySet[Archive] = archive_selection.filter_archives(safe_params, can_view_recycled=can_view_recycled)
    if not authenticated:
        qs = qs.filter(public=True, binned=False, file_deleted=False)
    return qs


def resolve_dynamic_entries(
    group: ArchiveGroup,
    *,
    authenticated: bool,
    user: "User | AnonymousUser | None" = None,
    offset: int = 0,
    limit: int | None = None,
) -> tuple[list[DynamicEntryView], int]:
    """Return ``(entries, total_count)`` for a dynamic group."""
    qs = resolve_group_archives(group, authenticated=authenticated, user=user).select_related("gallery")
    total_count = qs.count()
    sliced = qs[offset : offset + limit] if limit is not None else qs[offset:]
    entries = [
        DynamicEntryView(archive=archive, title=archive.best_title, position=offset + idx + 1)
        for idx, archive in enumerate(sliced)
    ]
    return entries, total_count


def attach_group_previews(
    groups: Sequence[ArchiveGroup],
    *,
    authenticated: bool,
    user: "User | AnonymousUser | None" = None,
    preview_limit: int = 6,
) -> None:
    """Populate ``preview_entries`` and ``archive_count`` on each group in ``groups``."""
    static_groups = [g for g in groups if g.is_static]
    dynamic_groups = [g for g in groups if g.is_dynamic]

    if static_groups:
        static_ids = [g.pk for g in static_groups]
        entry_qs = ArchiveGroupEntry.objects.filter(archive_group_id__in=static_ids).select_related(
            "archive", "archive__gallery", "archive_group"
        )
        if not authenticated:
            entry_qs = entry_qs.filter(archive__public=True)
        counts = dict(
            entry_qs.values("archive_group_id").annotate(c=Count("id")).values_list("archive_group_id", "c")
        )
        entries_by_group: dict[int, list[ArchiveGroupEntry]] = {pk: [] for pk in static_ids}
        # Only the first ``preview_limit`` entries of each group come from the database, not every entry of every
        # group on the page.
        preview_qs = (
            entry_qs.annotate(
                preview_rank=Window(
                    RowNumber(),
                    partition_by=[F("archive_group_id")],
                    order_by=[F("position").asc(nulls_last=True), F("pk").asc()],
                )
            )
            .filter(preview_rank__lte=preview_limit)
            .order_by("archive_group_id", F("position").asc(nulls_last=True), "pk")
        )
        for entry in preview_qs:
            entries_by_group[entry.archive_group_id].append(entry)
        for group in static_groups:
            group.preview_entries = entries_by_group.get(group.pk, [])  # type: ignore[attr-defined]
            group.archive_count = counts.get(group.pk, 0)  # type: ignore[attr-defined]

    for group in dynamic_groups:
        entries, total = resolve_dynamic_entries(
            group,
            authenticated=authenticated,
            user=user,
            offset=0,
            limit=preview_limit,
        )
        group.preview_entries = entries  # type: ignore[attr-defined]
        group.archive_count = total  # type: ignore[attr-defined]


def filter_to_query_string(params: Mapping[str, str]) -> str:
    """Encode non-empty filter params as a URL query string."""
    clean = {k: v for k, v in params.items() if v not in ("", None)}
    return urlencode(clean)


def group_filter_chips(params: Mapping[str, str]) -> list[tuple[str, str]]:
    """Human-readable ``(label, display_value)`` pairs for filter chips in templates."""
    chips: list[tuple[str, str]] = []
    for key, value in params.items():
        if value in ("", None):
            continue
        label = FILTER_CHIP_LABELS.get(key, key.replace("_", " ").replace("-", " ").title())
        if key in archive_selection.FLAG_FILTERS and value == "1":
            chips.append((label, ""))
        elif key == "archive_group":
            if value == archive_selection.ARCHIVE_GROUP_NONE:
                chips.append((label, "No static group"))
            elif value.isdigit():
                grp = ArchiveGroup.objects.filter(pk=int(value)).values_list("title", flat=True).first()
                chips.append((label, grp or f"#{value}"))
            else:
                chips.append((label, value))
        else:
            chips.append((label, value))
    return chips


def convert_dynamic_to_static(
    group: ArchiveGroup,
    *,
    user: "User | AnonymousUser | None" = None,
    max_entries: int = DYNAMIC_SNAPSHOT_MAX_ENTRIES,
) -> int:
    """Freeze a dynamic ArchiveGroup's current matching archives into static ``ArchiveGroupEntry`` rows."""
    if not group.is_dynamic:
        raise ValueError("Archive group is already static.")

    qs = resolve_group_archives(group, authenticated=True, user=user)
    total = qs.count()
    if total > max_entries:
        raise ValueError(
            f"Dynamic group matches {total} archives, which exceeds the snapshot limit of {max_entries}. "
            "Narrow the filter before converting to static."
        )

    archives = list(qs.only("id", "title", "title_jpn"))
    with transaction.atomic():
        ArchiveGroupEntry.objects.filter(archive_group=group).delete()
        entries = [
            ArchiveGroupEntry(
                archive_group=group,
                archive=archive,
                title=archive.title or archive.best_title or "",
                position=idx,
            )
            for idx, archive in enumerate(archives, start=1)
        ]
        if entries:
            ArchiveGroupEntry.objects.bulk_create(entries)
        group.group_type = ArchiveGroup.GroupType.STATIC
        group.filter_preset = None
        group.filter_params = {}
        group.save(update_fields=["group_type", "filter_preset", "filter_params", "last_modified"])
    return len(entries)


def serialize_archive_group(
    group: ArchiveGroup,
    request: HttpRequest,
    *,
    user_is_authenticated: bool,
    user: "User | AnonymousUser | None" = None,
    include_entries: bool = True,
    dynamic_entries_limit: int = DYNAMIC_API_ENTRIES_DEFAULT_LIMIT,
) -> dict[str, typing.Any]:
    """Canonical JSON serialization for an ArchiveGroup (static or dynamic)."""
    effective_params = group.effective_filter_params if group.is_dynamic else {}
    entries_payload: list[dict[str, typing.Any]] = []
    entries_truncated = False
    total_count = 0

    if group.is_static:
        entries_qs = (
            ArchiveGroupEntry.objects.filter_by_authenticated_status(
                authenticated=user_is_authenticated, archive_group=group
            )
            .select_related("archive", "archive__gallery")
            .prefetch_related(Prefetch("archive__tags"))
            .order_by(F("position").asc(nulls_last=True), "pk")
        )
        total_count = entries_qs.count()
        if include_entries:
            entries_payload = [
                archive_group_entry_to_json(entry, user_is_authenticated, request) for entry in entries_qs
            ]
    else:
        qs = (
            resolve_group_archives(group, authenticated=user_is_authenticated, user=user)
            .select_related("gallery")
            .prefetch_related("tags")
        )
        total_count = qs.count()
        if include_entries:
            limit = max(1, min(dynamic_entries_limit, DYNAMIC_API_ENTRIES_MAX_LIMIT))
            matched = list(qs[:limit])
            entries_truncated = total_count > len(matched)
            entries_payload = [
                {
                    "id": None,
                    "title": archive.best_title,
                    "position": idx,
                    "archive": archive_entry_archive_to_json(archive, user_is_authenticated, request),
                }
                for idx, archive in enumerate(matched, start=1)
            ]

    preset_info = None
    if group.filter_preset_id is not None and group.filter_preset is not None:
        preset_info = {
            "id": group.filter_preset.pk,
            "name": group.filter_preset.name,
            "slug": group.filter_preset.slug,
            "description": group.filter_preset.description,
        }

    manage_query = (
        filter_to_query_string(effective_params) if group.is_dynamic else urlencode({"archive_group": str(group.pk)})
    )
    manage_url = reverse("viewer:manage-archives") + (f"?{manage_query}" if manage_query else "")
    search_url = reverse("viewer:archive-search") + "?" + urlencode({"archive-group": group.title_slug, "group-order": "1"})

    return {
        "id": group.id,
        "title": group.title,
        "title_slug": group.title_slug,
        "details": group.details or "",
        "position": group.position,
        "public": group.public,
        "group_type": group.group_type,
        "filter_params": dict(group.filter_params or {}) if group.is_dynamic else {},
        "effective_filter_params": effective_params,
        "filter_description": archive_selection.describe_filter(effective_params) if group.is_dynamic else "",
        "filter_preset": preset_info,
        "display_options": effective_display_options(group),
        "total_count": total_count,
        "entries_truncated": entries_truncated,
        "create_date": int(timestamp_or_zero(group.create_date)),
        "last_modified": int(timestamp_or_zero(group.last_modified)),
        "archive_group_entries": entries_payload,
        "urls": {
            "view": reverse("viewer:archive-group", args=[group.title_slug]),
            "edit": reverse("viewer:archive-group-edit", args=[group.title_slug]),
            "editor": reverse("viewer:archive-group-editor") + f"?archive-group={group.pk}",
            "search": search_url,
            "manage_archives": manage_url,
        },
    }
