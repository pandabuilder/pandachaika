import json
import logging
from typing import Any
from urllib.parse import urlencode

from django.contrib import messages
from django.contrib.auth.decorators import login_required, permission_required
from django.core.paginator import EmptyPage, InvalidPage, Paginator
from django.db import transaction
from django.db.models import Case, F, Max, Q, Sum, When
from django.http import (
    Http404,
    HttpRequest,
    HttpResponse,
    HttpResponseNotAllowed,
    HttpResponseRedirect,
    JsonResponse,
)
from django.shortcuts import render
from django.urls import reverse

from core.base.utilities import timestamp_or_zero
from viewer.forms import (
    ArchiveGroupCreateOrEditForm,
    ArchiveGroupEntryFormSet,
    ArchiveGroupSearchForm,
    ArchiveSearchForm,
    ArchiveSearchSimpleForm,
    DivErrorList,
)
from viewer.models import Archive, ArchiveGroup, ArchiveGroupEntry, SavedFilterPreset
from viewer.services import archive_selection
from viewer.services.archive_groups import (
    DETAIL_PAGE_SIZES,
    DETAIL_VIEW_MODES,
    DynamicEntryView,
    allowed_dynamic_filter_keys,
    attach_group_previews,
    clean_dynamic_filter,
    convert_dynamic_to_static,
    effective_display_options,
    filter_to_query_string,
    group_filter_chips,
    resolve_group_archives,
    serialize_archive_group,
    validate_dynamic_preset,
)
from viewer.services.archive_reader import mark_readable
from viewer.services.filter_presets import (
    get_usable_preset,
    merge_preset_into_querydict,
    preset_to_json,
    visible_presets,
)
from viewer.utils.actions import event_log
from viewer.utils.general import get_safe_referer
from viewer.utils.requests import double_check_auth
from viewer.views.archive_picker import AUTOCOMPLETE_URL_NAMES
from viewer.views.head import archive_filter_keys, filter_archives_simple
from workers import client

logger = logging.getLogger(__name__)

EXPLORER_PAGE_SIZES = (12, 24, 48)

DYNAMIC_FILTER_FIELD_PREFIX = "df_"


def _parse_page_size(raw: str | None, allowed: tuple[int, ...], default: int) -> int:
    try:
        val = int(raw or default)
    except ValueError:
        return default
    return val if val in allowed else default


def _extract_dynamic_filter_from_post(post: Any) -> dict[str, Any]:
    """Read dynamic filter params from POST data (either ``df_<key>`` fields or ``filter_params_json``)."""
    raw_json = (post.get("filter_params_json") or "").strip()
    if raw_json:
        try:
            parsed = json.loads(raw_json)
            if isinstance(parsed, dict):
                return parsed
        except ValueError:
            pass
    extracted: dict[str, Any] = {}
    prefix_len = len(DYNAMIC_FILTER_FIELD_PREFIX)
    for key, val in post.items():
        if key.startswith(DYNAMIC_FILTER_FIELD_PREFIX):
            filter_key = key[prefix_len:]
            if isinstance(val, str) and val.strip() != "":
                extracted[filter_key] = val.strip()
    return extracted


def _apply_dynamic_fields(
    archive_group: ArchiveGroup,
    post: Any,
    user: Any,
    *,
    exclude_group_pk: int | None = None,
) -> tuple[bool, str]:
    """Populate and validate dynamic fields on ``archive_group`` from POST data. Returns ``(ok, error_message)``."""
    if not archive_group.is_dynamic:
        archive_group.filter_preset = None
        archive_group.filter_params = {}
        return True, ""

    if archive_group.filter_preset_id is not None and archive_group.filter_preset is not None:
        try:
            cleaned = validate_dynamic_preset(
                archive_group.filter_preset,
                user,
                public=archive_group.public,
                exclude_group_pk=exclude_group_pk,
            )
        except (PermissionError, ValueError) as exc:
            return False, str(exc)
        archive_group.filter_params = cleaned
        return True, ""

    raw_filter = _extract_dynamic_filter_from_post(post)
    try:
        cleaned = clean_dynamic_filter(
            raw_filter,
            user,
            public=archive_group.public,
            exclude_group_pk=exclude_group_pk,
        )
    except ValueError as exc:
        return False, str(exc)
    archive_group.filter_params = cleaned
    return True, ""


def _dynamic_builder_context(
    user: Any,
    *,
    exclude_group_pk: int | None = None,
) -> dict[str, Any]:
    presets = visible_presets(user, SavedFilterPreset.Target.ARCHIVE)
    static_groups_qs = ArchiveGroup.objects.filter(group_type=ArchiveGroup.GroupType.STATIC).order_by("position", "title")
    if exclude_group_pk is not None:
        static_groups_qs = static_groups_qs.exclude(pk=exclude_group_pk)
    allowed_keys = allowed_dynamic_filter_keys(user)
    return {
        "archive_presets": presets,
        "archive_presets_json": [preset_to_json(p, user) for p in presets],
        "static_groups": list(static_groups_qs.values("id", "title")),
        "allowed_dynamic_filters": set(allowed_keys),
        "can_use_mark_filters": "marked" in allowed_keys,
        "can_use_recycle_filters": "recycled" in allowed_keys,
        "can_use_storage_filter": "storage" in allowed_keys,
    }


def _enqueue_extract_all(request: HttpRequest, archive_group: ArchiveGroup) -> HttpResponseRedirect:
    archives_qs = resolve_group_archives(archive_group, authenticated=request.user.is_authenticated, user=request.user)
    archive_pks = list(archives_qs.filter(extracted=False).values_list("pk", flat=True))
    already_extracting = client.get_active_archive_tasks_by_pk(archive_pks, "extract_worker")
    archive_pks = [archive_pk for archive_pk in archive_pks if archive_pk not in already_extracting]
    if archive_pks:
        client.enqueue(
            args=archive_pks,
            task_type="extract_worker",
            override_options={"resized": True},
            user=request.user,
            event_action="EXPAND_ARCHIVE",
        )
        messages.success(request, f"Queued extraction (resized) for {len(archive_pks)} archive(s).")
    else:
        messages.info(request, "All archives in this group are already extracted or queued for extraction.")
    return HttpResponseRedirect(get_safe_referer(request, archive_group.get_absolute_url()))


@login_required
def archive_groups_explorer(request: HttpRequest) -> HttpResponse:
    get = request.GET

    title = (get.get("title") or "").strip()
    group_type_filter = (get.get("group_type") or "").strip()
    visibility_filter = (get.get("visibility") or "").strip()
    preset_slug = (get.get("preset") or "").strip()
    sort = (get.get("sort") or "position").strip()
    asc_desc = (get.get("asc_desc") or "asc").strip()
    limit = _parse_page_size(get.get("limit"), EXPLORER_PAGE_SIZES, 24)

    try:
        page = int(get.get("page", "1"))
    except ValueError:
        page = 1

    if "clear" in get:
        form = ArchiveGroupSearchForm()
        title = ""
        group_type_filter = ""
        visibility_filter = ""
        preset_slug = ""
    else:
        form = ArchiveGroupSearchForm(initial={"title": title})

    d: dict[str, Any] = {
        "form": form,
        "title_query": title,
        "group_type_filter": group_type_filter,
        "visibility_filter": visibility_filter,
        "preset_slug_filter": preset_slug,
        "sort": sort,
        "asc_desc": asc_desc,
        "per_page": limit,
        "per_page_options": EXPLORER_PAGE_SIZES,
    }

    open_create_panel = False
    create_dynamic_filter: dict[str, str] = {}

    if request.user.has_perm("viewer.add_archivegroup"):
        if request.method == "POST" and request.POST.get("submit-archive-group"):
            edit_form = ArchiveGroupCreateOrEditForm(request.POST, user=request.user)
            if edit_form.is_valid():
                new_archive_group: ArchiveGroup = edit_form.save(commit=False)
                ok, err = _apply_dynamic_fields(new_archive_group, request.POST, request.user)
                if ok:
                    new_archive_group.save()
                    message = f"New archive group '{new_archive_group.title}' successfully created."
                    messages.success(request, message)
                    logger.info("User %s: %s", request.user.username, message)
                    event_log(request.user, "ADD_ARCHIVE_GROUP", content_object=new_archive_group, result="created")
                    return HttpResponseRedirect(new_archive_group.get_absolute_url())
                else:
                    messages.error(request, err, extra_tags="danger")
                    open_create_panel = True
                    create_dynamic_filter = {
                        str(k): str(v) for k, v in _extract_dynamic_filter_from_post(request.POST).items()
                    }
            else:
                messages.error(request, "The provided data is not valid.", extra_tags="danger")
                open_create_panel = True
                create_dynamic_filter = {
                    str(k): str(v) for k, v in _extract_dynamic_filter_from_post(request.POST).items()
                }
        else:
            next_pos = (ArchiveGroup.objects.aggregate(last=Max("position", default=0))["last"] or 0) + 1
            initial: dict[str, Any] = {"position": next_pos, "group_type": ArchiveGroup.GroupType.STATIC}
            if get.get("create_dynamic") == "1":
                open_create_panel = True
                initial["group_type"] = ArchiveGroup.GroupType.DYNAMIC
                linked_preset = get_usable_preset(get.get("preset"), request.user, SavedFilterPreset.Target.ARCHIVE)
                if linked_preset is not None:
                    initial["filter_preset"] = linked_preset.pk
                    initial["title"] = linked_preset.name
                    initial["details"] = linked_preset.description
                    initial["public"] = linked_preset.is_public
                    create_dynamic_filter = dict(linked_preset.filter_params or {})
            elif get.get("create") == "1":
                open_create_panel = True
            edit_form = ArchiveGroupCreateOrEditForm(initial=initial, user=request.user)

        d.update(
            edit_form=edit_form,
            open_create_panel=open_create_panel,
            current_dynamic_filter=create_dynamic_filter,
            **_dynamic_builder_context(request.user),
        )

    base_qs = ArchiveGroup.objects.select_related("filter_preset")
    if not request.user.is_authenticated:
        base_qs = base_qs.filter(public=True)

    stats = {
        "total": base_qs.count(),
        "static": base_qs.filter(group_type=ArchiveGroup.GroupType.STATIC).count(),
        "dynamic": base_qs.filter(group_type=ArchiveGroup.GroupType.DYNAMIC).count(),
        "public": base_qs.filter(public=True).count(),
    }

    sort_map = {
        "position": "position",
        "title": "title",
        "create_date": "create_date",
        "last_modified": "last_modified",
    }
    order_field = sort_map.get(sort, "position")
    order_expr = F(order_field).desc(nulls_last=True) if asc_desc == "desc" else F(order_field).asc(nulls_last=True)
    results = base_qs.order_by(order_expr, "pk")

    if title:
        q_formatted = "%" + title.replace(" ", "%") + "%"
        results = results.filter(Q(title__ss=q_formatted) | Q(details__icontains=title))
    if group_type_filter in ArchiveGroup.GroupType.values:
        results = results.filter(group_type=group_type_filter)
    if visibility_filter == "public":
        results = results.filter(public=True)
    elif visibility_filter == "private":
        results = results.filter(public=False)
    if preset_slug:
        results = results.filter(filter_preset__slug=preset_slug)

    paginator = Paginator(results, limit)
    try:
        results_page = paginator.page(page)
    except (InvalidPage, EmptyPage):
        results_page = paginator.page(paginator.num_pages)

    page_groups = list(results_page.object_list)
    attach_group_previews(
        page_groups,
        authenticated=request.user.is_authenticated,
        user=request.user,
        preview_limit=6,
    )
    mark_readable(
        [entry.archive for grp in page_groups for entry in getattr(grp, "preview_entries", [])],
        request.user.is_authenticated,
    )
    for grp in page_groups:
        if grp.is_dynamic:
            grp.filter_chips = group_filter_chips(grp.effective_filter_params)  # type: ignore[attr-defined]
            grp.filter_description = archive_selection.describe_filter(grp.effective_filter_params)  # type: ignore[attr-defined]
        else:
            grp.filter_chips = []  # type: ignore[attr-defined]
            grp.filter_description = ""  # type: ignore[attr-defined]

    d.update(results=results_page, stats=stats)

    return render(request, "viewer/archive_groups.html", d)


@login_required
def archive_group_details(request: HttpRequest, pk: int | None = None, slug: str | None = None) -> HttpResponse:
    """ArchiveGroup detail listing (supports both Static and Dynamic groups)."""
    try:
        qs = ArchiveGroup.objects.select_related("filter_preset")
        if pk is not None:
            archive_group_instance = qs.get(pk=pk)
        elif slug is not None:
            archive_group_instance = qs.get(title_slug=slug)
        else:
            raise Http404("Archive Group does not exist")
    except ArchiveGroup.DoesNotExist:
        raise Http404("Archive Group does not exist")
    if not archive_group_instance.public and not request.user.is_authenticated:
        raise Http404("Archive Group does not exist")

    get = request.GET

    if ("extract_all" in get or "convert_to_static" in get) and request.method != "POST":
        return HttpResponseNotAllowed(["POST"])

    if (
        request.method == "POST"
        and ("extract_all" in request.POST or "extract_all" in get)
        and request.user.has_perm("viewer.expand_archive")
    ):
        return _enqueue_extract_all(request, archive_group_instance)

    if (
        request.method == "POST"
        and ("convert_to_static" in request.POST or "convert_to_static" in get)
        and request.user.has_perm("viewer.change_archivegroup")
    ):
        try:
            count = convert_dynamic_to_static(archive_group_instance, user=request.user)
            message = f"Converted '{archive_group_instance.title}' to a static group with {count} archive(s)."
            messages.success(request, message)
            logger.info("User %s: %s", request.user.username, message)
            event_log(
                request.user,
                "CHANGE_ARCHIVE_GROUP",
                content_object=archive_group_instance,
                result="converted_to_static",
            )
        except ValueError as exc:
            messages.error(request, str(exc), extra_tags="danger")
        return HttpResponseRedirect(archive_group_instance.get_absolute_url())

    try:
        page = int(get.get("page", "1"))
    except ValueError:
        page = 1

    disp_opts = effective_display_options(archive_group_instance)
    raw_view = (get.get("view") or "").strip().lower()
    view_mode = raw_view if raw_view in DETAIL_VIEW_MODES else str(disp_opts["view"])
    limit = _parse_page_size(get.get("limit"), DETAIL_PAGE_SIZES, int(disp_opts["per_page"]))
    if "thumbs" in get:
        show_thumbnails = get.get("thumbs") not in ("0", "false", "off")
    else:
        show_thumbnails = bool(disp_opts["show_thumbnails"])

    page_entries: list[ArchiveGroupEntry | DynamicEntryView]
    results_page: Any
    if archive_group_instance.is_static:
        entries_qs = (
            ArchiveGroupEntry.objects.filter(archive_group=archive_group_instance)
            .select_related("archive", "archive__gallery")
            .order_by(F("position").asc(nulls_last=True), "pk")
        )
        if not request.user.is_authenticated:
            entries_qs = entries_qs.filter(archive__public=True)
        if view_mode == "extended":
            entries_qs = entries_qs.prefetch_related("archive__tags", "archive__archivetag_set__tag")

        summary_agg = entries_qs.aggregate(
            total_pages=Sum("archive__filecount"),
            total_size=Sum("archive__filesize"),
        )
        extracted_count = entries_qs.filter(archive__extracted=True).count()
        static_paginator = Paginator(entries_qs, limit)
        try:
            results_page = static_paginator.page(page)
        except (InvalidPage, EmptyPage):
            results_page = static_paginator.page(static_paginator.num_pages)
        page_entries = list(results_page.object_list)
        first_archive = page_entries[0].archive if page_entries else None
        total_archives_count = static_paginator.count
    else:
        archives_qs = resolve_group_archives(
            archive_group_instance,
            authenticated=request.user.is_authenticated,
            user=request.user,
        ).select_related("gallery")
        if view_mode == "extended":
            archives_qs = archives_qs.prefetch_related("tags", "archivetag_set__tag")
        summary_agg = archives_qs.aggregate(
            total_pages=Sum("filecount"),
            total_size=Sum("filesize"),
        )
        extracted_count = archives_qs.filter(extracted=True).count()
        dynamic_paginator = Paginator(archives_qs, limit)
        try:
            results_page = dynamic_paginator.page(page)
        except (InvalidPage, EmptyPage):
            results_page = dynamic_paginator.page(dynamic_paginator.num_pages)
        offset = results_page.start_index() - 1 if dynamic_paginator.count else 0
        page_entries = [
            DynamicEntryView(archive=arch, title=arch.best_title, position=offset + idx + 1)
            for idx, arch in enumerate(results_page.object_list)
        ]
        first_archive = page_entries[0].archive if page_entries else None
        total_archives_count = dynamic_paginator.count

    mark_readable([entry.archive for entry in page_entries], request.user.is_authenticated)

    effective_params = archive_group_instance.effective_filter_params if archive_group_instance.is_dynamic else {}
    manage_query = (
        filter_to_query_string(effective_params)
        if archive_group_instance.is_dynamic
        else urlencode({"archive_group": str(archive_group_instance.pk)})
    )
    manage_archives_url = reverse("viewer:manage-archives") + (f"?{manage_query}" if manage_query else "")
    archive_search_url = (
        reverse("viewer:archive-search")
        + "?"
        + urlencode({"archive-group": archive_group_instance.title_slug, "group-order": "1"})
    )
    file_check_url = ""
    if archive_group_instance.is_dynamic and request.user.is_staff and archive_group_instance.filter_preset:
        file_check_url = reverse("viewer:archive-file-check") + "?" + urlencode({"preset": archive_group_instance.filter_preset.slug})

    d = {
        "archive_group": archive_group_instance,
        "results": results_page,
        "entries": page_entries,
        "first_archive": first_archive,
        "view_mode": view_mode,
        "show_thumbnails": show_thumbnails,
        "display_options": disp_opts,
        "per_page": limit,
        "per_page_options": DETAIL_PAGE_SIZES,
        "summary": {
            "count": total_archives_count,
            "total_pages": summary_agg.get("total_pages") or 0,
            "total_size": summary_agg.get("total_size") or 0,
            "extracted": extracted_count,
        },
        "filter_chips": group_filter_chips(effective_params) if archive_group_instance.is_dynamic else [],
        "filter_description": (
            archive_selection.describe_filter(effective_params) if archive_group_instance.is_dynamic else ""
        ),
        "manage_archives_url": manage_archives_url,
        "archive_search_url": archive_search_url,
        "file_check_url": file_check_url,
    }

    return render(request, "viewer/archive_group.html", d)


@permission_required("viewer.change_archivegroup")
def archive_group_edit(request: HttpRequest, pk: int | None = None, slug: str | None = None) -> HttpResponse:
    """ArchiveGroup classic editor (supports Static entries + bulk add, and Dynamic filter/Smart View config)."""
    try:
        qs = ArchiveGroup.objects.select_related("filter_preset")
        if pk is not None:
            archive_group_instance = qs.get(pk=pk)
        elif slug is not None:
            archive_group_instance = qs.get(title_slug=slug)
        else:
            raise Http404("Archive Group does not exist")
    except ArchiveGroup.DoesNotExist:
        raise Http404("Archive Group does not exist")
    if not archive_group_instance.public and not request.user.is_authenticated:
        raise Http404("Archive Group does not exist")

    get = request.GET
    p = request.POST
    user_reason = p.get("reason", "")

    d: dict[str, Any] = {
        "archive_group": archive_group_instance,
        **_dynamic_builder_context(request.user, exclude_group_pk=archive_group_instance.pk),
    }

    static_entries_qs = (
        ArchiveGroupEntry.objects.filter(archive_group=archive_group_instance)
        .select_related("archive", "archive__gallery")
        .order_by(F("position").asc(nulls_last=True), "pk")
    )

    if ("extract_all" in get or "convert_to_static" in get) and request.method != "POST":
        return HttpResponseNotAllowed(["POST"])

    if (
        request.method == "POST"
        and ("extract_all" in p or "extract_all" in get)
        and request.user.has_perm("viewer.expand_archive")
    ):
        return _enqueue_extract_all(request, archive_group_instance)

    if request.method == "POST" and ("convert_to_static" in p or "convert_to_static" in get):
        try:
            count = convert_dynamic_to_static(archive_group_instance, user=request.user)
            message = f"Converted '{archive_group_instance.title}' to a static group with {count} archive(s)."
            messages.success(request, message)
            logger.info("User %s: %s", request.user.username, message)
            event_log(
                request.user,
                "CHANGE_ARCHIVE_GROUP",
                content_object=archive_group_instance,
                result="converted_to_static",
            )
        except ValueError as exc:
            messages.error(request, str(exc), extra_tags="danger")
        return HttpResponseRedirect(reverse("viewer:archive-group-edit", args=[archive_group_instance.title_slug]))

    current_dynamic_filter = dict(archive_group_instance.filter_params or {})

    if request.method == "POST" and p.get("submit-archive-group"):
        edit_form = ArchiveGroupCreateOrEditForm(p, instance=archive_group_instance, user=request.user)
        # Only bind entry formset when the submitted group type is static and management fields are present.
        submitted_group_type = p.get("group_type") or ArchiveGroup.GroupType.STATIC
        has_formset_data = "archivegroupentry_set-TOTAL_FORMS" in p
        if submitted_group_type == ArchiveGroup.GroupType.STATIC and has_formset_data:
            archive_group_entry_formset = ArchiveGroupEntryFormSet(p, instance=archive_group_instance)
            formset_valid = archive_group_entry_formset.is_valid()
        else:
            archive_group_entry_formset = ArchiveGroupEntryFormSet(
                instance=archive_group_instance, queryset=static_entries_qs
            )
            formset_valid = True

        if edit_form.is_valid() and formset_valid:
            new_archive_group: ArchiveGroup = edit_form.save(commit=False)
            ok, err = _apply_dynamic_fields(
                new_archive_group, p, request.user, exclude_group_pk=archive_group_instance.pk
            )
            if ok:
                new_archive_group.save()
                if new_archive_group.is_static and has_formset_data:
                    archive_group_entry_formset.save(commit=False)
                    for form_entry in archive_group_entry_formset.ordered_forms:
                        form_entry.instance.position = form_entry.cleaned_data["ORDER"]
                        form_entry.instance.save()
                    for archive_group_entry in archive_group_entry_formset.deleted_objects:
                        archive_group_entry.delete()

                message = "Archive group successfully modified."
                messages.success(request, message)
                logger.info("User %s: %s", request.user.username, message)
                event_log(request.user, "CHANGE_ARCHIVE_GROUP", content_object=new_archive_group, result="changed")
                return HttpResponseRedirect(reverse("viewer:archive-group-edit", args=[new_archive_group.title_slug]))
            else:
                messages.error(request, err, extra_tags="danger")
                current_dynamic_filter = {str(k): str(v) for k, v in _extract_dynamic_filter_from_post(p).items()}
        else:
            messages.error(request, "The provided data is not valid.", extra_tags="danger")
            if submitted_group_type == ArchiveGroup.GroupType.DYNAMIC:
                current_dynamic_filter = {str(k): str(v) for k, v in _extract_dynamic_filter_from_post(p).items()}
    else:
        edit_form = ArchiveGroupCreateOrEditForm(instance=archive_group_instance, user=request.user)
        archive_group_entry_formset = ArchiveGroupEntryFormSet(
            instance=archive_group_instance, queryset=static_entries_qs
        )

    if request.method == "POST" and "add_to_group" in p:
        if archive_group_instance.is_dynamic:
            messages.error(
                request,
                "Cannot manually add archives to a dynamic archive group. Convert it to static first.",
                extra_tags="danger",
            )
            return HttpResponseRedirect(reverse("viewer:archive-group-edit", args=[archive_group_instance.title_slug]))

        pks = []
        for k, v in p.items():
            if k.startswith("sel-") and isinstance(v, str) and v.isdigit():
                pks.append(v)

        if pks:
            preserved = Case(*[When(pk=pk_val, then=pos) for pos, pk_val in enumerate(pks)])
            archives = Archive.objects.filter(id__in=pks).order_by(preserved)
            added_count = 0
            for archive in archives:
                if not ArchiveGroupEntry.objects.filter(archive=archive, archive_group=archive_group_instance).exists():
                    archive_group_entry = ArchiveGroupEntry(archive=archive, archive_group=archive_group_instance)
                    archive_group_entry.save()
                    added_count += 1
                    logger.info(
                        "User %s: Added archive %s to group %s%s",
                        request.user.username,
                        archive.get_absolute_url(),
                        archive_group_instance.get_absolute_url(),
                        f", reason: {user_reason}" if user_reason else "",
                    )
                    event_log(
                        request.user, "ADD_ARCHIVE_TO_GROUP", content_object=archive, reason=user_reason, result="added"
                    )
            if added_count:
                messages.success(
                    request, f"Added {added_count} archive(s) to '{archive_group_instance.title}'."
                )
            else:
                messages.info(request, "Selected archive(s) are already in this group.")

        qs_str = request.META.get("QUERY_STRING", "")
        redirect_url = reverse("viewer:archive-group-edit", args=[archive_group_instance.title_slug])
        if qs_str:
            redirect_url += "?" + qs_str
        return HttpResponseRedirect(redirect_url)

    d.update(
        edit_form=edit_form,
        current_dynamic_filter=current_dynamic_filter,
        effective_dynamic_filter=archive_group_instance.effective_filter_params,
    )

    try:
        page = int(get.get("page", "1"))
    except ValueError:
        page = 1

    preview_entries: list[ArchiveGroupEntry | DynamicEntryView]
    results_page: Any
    if archive_group_instance.is_static:
        edit_static_paginator = Paginator(static_entries_qs, 48)
        try:
            results_page = edit_static_paginator.page(page)
        except (InvalidPage, EmptyPage):
            results_page = edit_static_paginator.page(edit_static_paginator.num_pages)
        preview_entries = list(results_page.object_list)
    else:
        dynamic_qs = resolve_group_archives(
            archive_group_instance, authenticated=True, user=request.user
        ).select_related("gallery")
        edit_dynamic_paginator = Paginator(dynamic_qs, 48)
        try:
            results_page = edit_dynamic_paginator.page(page)
        except (InvalidPage, EmptyPage):
            results_page = edit_dynamic_paginator.page(edit_dynamic_paginator.num_pages)
        offset = results_page.start_index() - 1 if edit_dynamic_paginator.count else 0
        preview_entries = [
            DynamicEntryView(archive=arch, title=arch.best_title, position=offset + idx + 1)
            for idx, arch in enumerate(results_page.object_list)
        ]
    mark_readable([entry.archive for entry in preview_entries], request.user.is_authenticated)

    # Multi-add search panel (static groups only)
    if archive_group_instance.is_static and "add_multiple" in get:
        active_search_preset = get_usable_preset(get.get("preset"), request.user, SavedFilterPreset.Target.ARCHIVE)
        effective_get = merge_preset_into_querydict(get, active_search_preset)
        title = effective_get.get("title", "")
        tags = effective_get.get("tags", "")

        if "clear" in get:
            search_form = ArchiveSearchForm()
            form_simple = ArchiveSearchSimpleForm(initial={"source_type": ""})
        else:
            search_form = ArchiveSearchForm(initial={"title": title, "tags": tags})
            form_simple = ArchiveSearchSimpleForm(effective_get, error_class=DivErrorList)

        params: dict[str, str] = {
            "sort": effective_get.get("sort", "create_date"),
            "asc_desc": effective_get.get("asc_desc", "desc"),
        }
        for k, v in effective_get.items():
            if isinstance(v, str):
                params[k] = v
        for k in archive_filter_keys:
            if k not in params:
                params[k] = ""

        search_results: Any = filter_archives_simple(params, True)
        search_results = archive_selection.apply_relative_date_filters(search_results, params)
        search_results = search_results.exclude(archive_groups=archive_group_instance)

        if "groupless" in get and get["groupless"]:
            search_results = search_results.filter(archive_groups__isnull=True)

        search_results = search_results.select_related("gallery")

        try:
            search_page = int(get.get("search_page", get.get("page", "1")))
        except ValueError:
            search_page = 1

        archive_paginator = Paginator(search_results, 50)
        try:
            search_results_page = archive_paginator.page(search_page)
        except (InvalidPage, EmptyPage):
            search_results_page = archive_paginator.page(archive_paginator.num_pages)

        d.update(
            search_form=search_form,
            form_simple=form_simple,
            search_results=search_results_page,
            active_search_preset=active_search_preset,
        )

    d.update(
        archive_group_entry_formset=archive_group_entry_formset,
        results=results_page,
        preview_entries=preview_entries,
        filter_chips=(
            group_filter_chips(archive_group_instance.effective_filter_params)
            if archive_group_instance.is_dynamic
            else []
        ),
    )

    return render(request, "viewer/archive_group_edit.html", d)


@login_required
def archive_group_enter_reason(
    request: HttpRequest, pk: int | None = None, slug: str | None = None, tool: str | None = None
) -> HttpResponse:
    try:
        if pk is not None:
            archive_group_instance = ArchiveGroup.objects.get(pk=pk)
        elif slug is not None:
            archive_group_instance = ArchiveGroup.objects.get(title_slug=slug)
        else:
            raise Http404("Archive Group does not exist")
    except ArchiveGroup.DoesNotExist:
        raise Http404("Archive Group does not exist")
    if not archive_group_instance.public and not request.user.is_authenticated:
        raise Http404("Archive Group does not exist")

    if request.method == "POST":
        p = request.POST
        user_reason = p.get("reason", "")
        if "confirm_tool" in p:
            if request.user.has_perm("viewer.delete_archivegroup") and tool == "delete":
                delete_report = archive_group_instance.delete_text_report()
                message = "Deleting Archive Group: {}".format(archive_group_instance.title)
                logger.info("User %s: %s", request.user.username, message)
                messages.success(request, message)

                archive_group_instance.delete()
                event_log(
                    request.user, "DELETE_ARCHIVE_GROUP", reason=user_reason, result="deleted", data=delete_report
                )
                return HttpResponseRedirect(reverse("viewer:archive-groups"))

    d = {"archive_group": archive_group_instance, "tool": tool}

    inlined = request.GET.get("inline", None)
    if inlined:
        return render(request, "viewer/include/modals/archive_group_tool_reason.html", d)
    else:
        return render(request, "viewer/archive_group_display_tool.html", d)


# ---------------------------------------------------------------------------
# JSON API endpoints for the Archive Group Editor SPA & Django live preview
# ---------------------------------------------------------------------------


def archive_groups_api_list(request: HttpRequest) -> JsonResponse:
    """List archive groups with metadata, Smart Views, and permissions for the editor SPA."""
    authenticated, user = double_check_auth(request)
    if not authenticated or user is None:
        return JsonResponse({"error": "Authentication required."}, status=403)
    if request.method != "GET":
        return JsonResponse({"error": "Method not allowed."}, status=405)

    q = (request.GET.get("q") or "").strip()
    group_type = (request.GET.get("group_type") or "").strip()
    visibility = (request.GET.get("visibility") or "").strip()

    qs = ArchiveGroup.objects.select_related("filter_preset").order_by(F("position").asc(nulls_last=True), "pk")
    if q:
        q_formatted = "%" + q.replace(" ", "%") + "%"
        qs = qs.filter(Q(title__ss=q_formatted) | Q(details__icontains=q))
    if group_type in ArchiveGroup.GroupType.values:
        qs = qs.filter(group_type=group_type)
    if visibility == "public":
        qs = qs.filter(public=True)
    elif visibility == "private":
        qs = qs.filter(public=False)

    groups = list(qs[:500])
    attach_group_previews(groups, authenticated=True, user=user, preview_limit=1)

    items = []
    for grp in groups:
        eff_params = grp.effective_filter_params if grp.is_dynamic else {}
        items.append(
            {
                "id": grp.pk,
                "title": grp.title,
                "title_slug": grp.title_slug,
                "details": grp.details or "",
                "position": grp.position,
                "public": grp.public,
                "group_type": grp.group_type,
                "display_options": effective_display_options(grp),
                "archive_count": getattr(grp, "archive_count", 0),
                "filter_description": archive_selection.describe_filter(eff_params) if grp.is_dynamic else "",
                "filter_preset": (
                    {
                        "id": grp.filter_preset.pk,
                        "name": grp.filter_preset.name,
                        "slug": grp.filter_preset.slug,
                    }
                    if grp.filter_preset_id and grp.filter_preset
                    else None
                ),
                "create_date": int(timestamp_or_zero(grp.create_date)),
                "last_modified": int(timestamp_or_zero(grp.last_modified)),
                "urls": {
                    "view": reverse("viewer:archive-group", args=[grp.title_slug]),
                    "edit": reverse("viewer:archive-group-edit", args=[grp.title_slug]),
                    "editor": reverse("viewer:archive-group-editor") + f"?archive-group={grp.pk}",
                },
            }
        )

    allowed_filters = allowed_dynamic_filter_keys(user)
    presets = [preset_to_json(p, user) for p in visible_presets(user, SavedFilterPreset.Target.ARCHIVE)]
    static_groups = list(
        ArchiveGroup.objects.filter(group_type=ArchiveGroup.GroupType.STATIC)
        .order_by("position", "title")
        .values("id", "title")
    )

    return JsonResponse(
        {
            "groups": items,
            "static_groups": static_groups,
            "presets": presets,
            "allowed_filters": allowed_filters,
            "autocomplete": {
                key: reverse(url_name) for key, url_name in AUTOCOMPLETE_URL_NAMES.items() if key in allowed_filters
            },
            "permissions": {
                "add_archivegroup": user.has_perm("viewer.add_archivegroup"),
                "change_archivegroup": user.has_perm("viewer.change_archivegroup"),
                "delete_archivegroup": user.has_perm("viewer.delete_archivegroup"),
                "change_archivegroupentry": user.has_perm("viewer.change_archivegroupentry"),
                "delete_archivegroupentry": user.has_perm("viewer.delete_archivegroupentry"),
                "expand_archive": user.has_perm("viewer.expand_archive"),
                "can_use_archive_picker": archive_selection.can_use_archive_picker(user),
                "is_staff": bool(user.is_staff),
            },
            "urls": {
                "explorer": reverse("viewer:archive-groups"),
                "archive_picker": reverse("viewer:api-archive-picker"),
                "filter_presets": reverse("viewer:api-filter-presets"),
                "preview_filter": reverse("viewer:api-archive-groups-preview-filter"),
            },
        }
    )


def archive_groups_preview_filter_api(request: HttpRequest) -> JsonResponse:
    """Validate and preview matching archives for a dynamic ArchiveGroup filter or linked Smart View."""
    authenticated, user = double_check_auth(request)
    if not authenticated or user is None:
        return JsonResponse({"error": "Authentication required."}, status=403)
    if not (user.has_perm("viewer.add_archivegroup") or user.has_perm("viewer.change_archivegroup")):
        return JsonResponse({"error": "Permission denied."}, status=403)
    if request.method != "POST":
        return JsonResponse({"error": "Method not allowed."}, status=405)

    try:
        payload = json.loads(request.body.decode("utf-8", errors="replace") or "{}")
    except ValueError:
        return JsonResponse({"valid": False, "error": "Invalid JSON body."}, status=400)
    if not isinstance(payload, dict):
        return JsonResponse({"valid": False, "error": "Request body must be a JSON object."}, status=400)

    public = bool(payload.get("public", False))
    exclude_group_id = payload.get("exclude_group_id")
    exclude_pk: int | None = None
    if exclude_group_id not in (None, ""):
        try:
            exclude_pk = int(exclude_group_id)
        except (TypeError, ValueError):
            exclude_pk = None

    preset_id = payload.get("filter_preset_id")
    preset_info = None
    if preset_id not in (None, ""):
        try:
            preset_pk = int(preset_id)
        except (TypeError, ValueError):
            return JsonResponse({"valid": False, "error": "Invalid filter_preset_id."}, status=400)
        preset = SavedFilterPreset.objects.filter(pk=preset_pk).first()
        if preset is None:
            return JsonResponse({"valid": False, "error": "Selected Smart View does not exist."}, status=404)
        try:
            cleaned = validate_dynamic_preset(preset, user, public=public, exclude_group_pk=exclude_pk)
        except PermissionError as exc:
            return JsonResponse({"valid": False, "error": str(exc)}, status=403)
        except ValueError as exc:
            return JsonResponse({"valid": False, "error": str(exc), "public_safe": False}, status=200)
        preset_info = {"id": preset.pk, "name": preset.name, "slug": preset.slug}
    else:
        raw_params = payload.get("filter_params") or {}
        if not isinstance(raw_params, dict):
            return JsonResponse({"valid": False, "error": "filter_params must be an object."}, status=400)
        try:
            cleaned = clean_dynamic_filter(raw_params, user, public=public, exclude_group_pk=exclude_pk)
        except ValueError as exc:
            return JsonResponse({"valid": False, "error": str(exc), "public_safe": False}, status=200)

    can_view_recycled = bool(user.is_staff or user.has_perm("viewer.recycle_archive"))
    qs = archive_selection.filter_archives(cleaned, can_view_recycled=can_view_recycled).select_related("gallery")
    if public:
        qs = qs.filter(public=True)
    total_count = qs.count()
    sample = [
        {
            "id": arch.pk,
            "title": arch.best_title,
            "filecount": arch.filecount or 0,
            "filesize": arch.filesize or 0,
            "public": arch.public,
            "extracted": arch.extracted,
            "url": reverse("viewer:archive", args=[arch.pk]),
            "thumbnail": arch.thumbnail.url if arch.thumbnail else None,
        }
        for arch in qs[:6]
    ]
    return JsonResponse(
        {
            "valid": True,
            "error": "",
            "filter_params": cleaned,
            "filter_description": archive_selection.describe_filter(cleaned),
            "filter_preset": preset_info,
            "public_safe": archive_selection.is_filter_public_safe(cleaned),
            "count": total_count,
            "sample": sample,
        }
    )


def archive_group_convert_to_static_api(request: HttpRequest, pk: int) -> JsonResponse:
    """Freeze a dynamic ArchiveGroup into static ArchiveGroupEntry rows."""
    authenticated, user = double_check_auth(request)
    if not authenticated or user is None:
        return JsonResponse({"error": "Authentication required."}, status=403)
    if not user.has_perm("viewer.change_archivegroup"):
        return JsonResponse({"error": "Permission denied."}, status=403)
    if request.method != "POST":
        return JsonResponse({"error": "Method not allowed."}, status=405)

    group = ArchiveGroup.objects.select_related("filter_preset").filter(pk=pk).first()
    if group is None:
        return JsonResponse({"error": "ArchiveGroup not found."}, status=404)

    try:
        entries_created = convert_dynamic_to_static(group, user=user)
    except ValueError as exc:
        return JsonResponse({"error": str(exc)}, status=400)

    event_log(user, "CHANGE_ARCHIVE_GROUP", content_object=group, result="converted_to_static")
    logger.info("User %s converted dynamic ArchiveGroup #%d to static (%d entries)", user.username, group.pk, entries_created)
    return JsonResponse(
        {
            "result": "success",
            "entries_created": entries_created,
            "group": serialize_archive_group(group, request, user_is_authenticated=True, user=user, include_entries=True),
        }
    )


def archive_group_batch_add_api(request: HttpRequest, pk: int) -> JsonResponse:
    """Batch-append archive IDs to a static ArchiveGroup (skipping duplicates)."""
    authenticated, user = double_check_auth(request)
    if not authenticated or user is None:
        return JsonResponse({"error": "Authentication required."}, status=403)
    if not (user.has_perm("viewer.change_archivegroup") and user.has_perm("viewer.change_archivegroupentry")):
        return JsonResponse({"error": "Permission denied."}, status=403)
    if request.method != "POST":
        return JsonResponse({"error": "Method not allowed."}, status=405)

    group = ArchiveGroup.objects.select_related("filter_preset").filter(pk=pk).first()
    if group is None:
        return JsonResponse({"error": "ArchiveGroup not found."}, status=404)
    if group.is_dynamic:
        return JsonResponse({"error": "Cannot manually add archives to a dynamic archive group."}, status=400)

    try:
        payload = json.loads(request.body.decode("utf-8", errors="replace") or "{}")
    except ValueError:
        return JsonResponse({"error": "Invalid JSON body."}, status=400)

    raw_ids = payload.get("archive_ids")
    if not isinstance(raw_ids, list):
        return JsonResponse({"error": "archive_ids must be a list of archive IDs."}, status=400)

    archive_ids: list[int] = []
    seen: set[int] = set()
    for item in raw_ids:
        try:
            aid = int(item)
        except (TypeError, ValueError):
            continue
        if aid not in seen:
            seen.add(aid)
            archive_ids.append(aid)

    added = 0
    skipped = 0
    if archive_ids:
        with transaction.atomic():
            ArchiveGroup.objects.select_for_update().filter(pk=group.pk).first()
            existing_ids = set(
                ArchiveGroupEntry.objects.filter(archive_group=group, archive_id__in=archive_ids).values_list(
                    "archive_id", flat=True
                )
            )
            last_pos = (
                ArchiveGroupEntry.objects.filter(archive_group=group).aggregate(m=Max("position", default=0))["m"] or 0
            )
            archives_by_id = Archive.objects.in_bulk(archive_ids)
            to_create: list[ArchiveGroupEntry] = []
            for aid in archive_ids:
                archive = archives_by_id.get(aid)
                if archive is None or aid in existing_ids:
                    skipped += 1
                    continue
                last_pos += 1
                to_create.append(
                    ArchiveGroupEntry(
                        archive_group=group,
                        archive=archive,
                        title=archive.title or archive.best_title or "",
                        position=last_pos,
                    )
                )
                added += 1
            if to_create:
                ArchiveGroupEntry.objects.bulk_create(to_create)
                group.save(update_fields=["last_modified"])
                for entry in to_create:
                    event_log(user, "ADD_ARCHIVE_TO_GROUP", content_object=entry.archive, result="added")

    return JsonResponse(
        {
            "result": "success",
            "added": added,
            "skipped": skipped,
            "group": serialize_archive_group(group, request, user_is_authenticated=True, user=user, include_entries=True),
        }
    )
