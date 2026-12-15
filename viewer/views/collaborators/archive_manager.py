import json
import logging
import re
from collections import defaultdict
from itertools import groupby
from typing import Any

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import permission_required
from django.core.paginator import Paginator, InvalidPage, EmptyPage
from django.db.models import Prefetch, Count, Case, When, QuerySet, Q
from django.http import HttpRequest, HttpResponse, HttpResponseRedirect
from django.shortcuts import render
from django.urls import reverse

from viewer.utils.functions import (
    archive_manage_json_prefetches,
    archive_manage_results_to_json,
)
from viewer.utils.general import safe_redirect_back
from workers import client
from viewer.forms import (
    ArchiveSearchForm,
    ArchiveGroupSelectForm,
    ArchiveManageEntrySimpleForm,
    ArchiveManageSearchSimpleForm,
    ArchiveExtraFileSimpleForm,
)
from viewer.models import (
    Archive,
    Gallery,
    ArchiveGroup,
    ArchiveTag,
    ArchiveManageEntry,
    SavedFilterPreset,
)
from viewer.utils.requests import double_check_auth
from viewer.services import cold_storage
from viewer.services.auto_updater import GALLERY_LINK_DEFER
from viewer.services.archive_selection import filter_archives, gallery_has_newer_version
from viewer.services.elasticsearch_index import ElasticsearchIndexService
from viewer.services.filter_presets import (
    can_create_preset,
    can_edit_preset,
    can_share_preset,
    get_usable_preset,
    merge_preset_into_querydict,
    preset_to_json,
    visible_presets,
)
from viewer.views.api.handlers.tasks import tasks_reference
from viewer.views.archive_picker import AUTOCOMPLETE_URL_NAMES
from viewer.views.head import (
    archive_filter_keys,
    filter_archives_simple,
)

crawler_settings = settings.CRAWLER_SETTINGS
logger = logging.getLogger(__name__)

MANAGE_ARCHIVES_PAGE_SIZES = (10, 20, 50, 100)


def drop_staff_only_filters(params: dict[str, str], user: Any) -> None:
    """The cold storage ("storage" filter, offload/restore actions) is for staff only."""
    if not user.is_staff:
        params.pop("storage", None)


def queue_cold_storage_transfers(
    archives: QuerySet[Archive], restore: bool, user: Any, reason: str
) -> tuple[list[int], int]:
    """Queue one offload (or restore) task per archive that needs it. Returns (task ids, skipped)."""
    if restore:
        eligible = archives.filter(cold_storage.cold_name_q())
    else:
        eligible = cold_storage.offloadable(archives)
    eligible_ids = list(eligible.values_list("pk", flat=True))
    total = archives.count()
    # One task per archive. An already pending task for the archive is returned as is, and is tracked too.
    tasks = client.enqueue_each(
        [[archive_id] for archive_id in eligible_ids],
        task_type=cold_storage.RESTORE_TASK if restore else cold_storage.OFFLOAD_TASK,
        user=user,
        reason=reason,
        event_action=cold_storage.RESTORE_EVENT if restore else cold_storage.OFFLOAD_EVENT,
    )
    return list(dict.fromkeys(task.pk for task in tasks)), total - len(eligible_ids)


@ElasticsearchIndexService.batch_indexing()
def manage_archives(request: HttpRequest) -> HttpResponse:
    authenticated, actual_user = double_check_auth(request)

    if not actual_user or not actual_user.has_perm("viewer.manage_archive"):
        return HttpResponse(status=403)

    p = request.POST
    active_preset = get_usable_preset(request.GET.get("preset"), actual_user, SavedFilterPreset.Target.ARCHIVE)
    get = merge_preset_into_querydict(request.GET, active_preset)

    title = get.get("title", "")
    tags = get.get("tags", "")

    user_reason = p.get("reason", "")
    json_request = get.get("json", "")

    try:
        page = int(get.get("page", "1"))
    except ValueError:
        page = 1

    try:
        size = int(get.get("size", "100"))
        if size not in MANAGE_ARCHIVES_PAGE_SIZES:
            size = 100
    except ValueError:
        size = 100

    if p:
        queued_task_ids: list[int] = []
        pks = []
        for k, v in p.items():
            if k.startswith("sel-") and isinstance(v, str):
                # k, pk = k.split('-')
                # results[pk][k] = v
                pks.append(v)

        if "run_for_all" in p and request.user.is_staff:
            params = {
                "sort": "create_date",
                "asc_desc": "desc",
            }

            for k, v in get.items():
                if isinstance(v, str):
                    params[k] = v

            for k in archive_filter_keys:
                if k not in params:
                    params[k] = ""

            if "sort_by" in get:
                params["sort_by"] = get.get("sort_by", "")
            drop_staff_only_filters(params, actual_user)

            # Same filters as the listing, so "Run for all" acts on exactly the archives shown.
            archives: QuerySet[Archive] = filter_archives(
                params,
                can_view_recycled=actual_user.has_perm("viewer.recycle_archive"),
                favorites_user_id=actual_user.pk,
            )
        else:
            preserved = Case(*[When(pk=pk, then=pos) for pos, pk in enumerate(pks)])
            archives = Archive.objects.filter(id__in=pks).order_by(preserved)
        if "publish_archives" in p and actual_user.has_perm("viewer.publish_archive"):
            eligible_pks = list(archives.filter(binned=False).values_list("pk", flat=True))
            if eligible_pks:
                task = client.enqueue(
                    args=eligible_pks,
                    task_type="publish_worker",
                    user=actual_user,
                    reason=user_reason,
                    event_action="PUBLISH_ARCHIVE",
                )
                queued_task_ids.append(task.pk)
                message = "Queued publishing for {} archive(s)".format(len(eligible_pks))
                if user_reason:
                    message += ", reason: {}".format(user_reason)
                logger.info("User {}: {}".format(actual_user.username, message))
                if not json_request:
                    messages.success(request, message)
        elif "unpublish_archives" in p and actual_user.has_perm("viewer.publish_archive"):
            archive_pks = list(archives.values_list("pk", flat=True))
            if archive_pks:
                task = client.enqueue(
                    args=archive_pks,
                    task_type="archive_batch_worker",
                    override_options={"operation": "unpublish"},
                    user=actual_user,
                    reason=user_reason,
                    event_action="UNPUBLISH_ARCHIVE",
                )
                queued_task_ids.append(task.pk)
                message = "Queued unpublishing for {} archive(s)".format(len(archive_pks))
                if user_reason:
                    message += ", reason: {}".format(user_reason)
                logger.info("User {}: {}".format(actual_user.username, message))
                if not json_request:
                    messages.success(request, message)
        elif "change_archive_reason" in p and actual_user.has_perm("viewer.change_archive"):
            archive_reason = p.get("archive_reason", "")
            archive_pks = list(archives.values_list("pk", flat=True))
            if archive_pks:
                task = client.enqueue(
                    args=archive_pks,
                    task_type="archive_batch_worker",
                    override_options={"operation": "change_reason", "archive_reason": archive_reason},
                    user=actual_user,
                    reason=user_reason,
                    event_action="CHANGE_ARCHIVE_REASON",
                )
                queued_task_ids.append(task.pk)
                message = "Queued reason change to '{}' for {} archive(s)".format(archive_reason, len(archive_pks))
                if user_reason:
                    message += ", reason: {}".format(user_reason)
                logger.info("User {}: {}".format(actual_user.username, message))
                if not json_request:
                    messages.success(request, message)
        elif "release_gallery" in p:
            eligible_pks = list(archives.filter(gallery__isnull=False).values_list("pk", flat=True))
            if eligible_pks:
                task = client.enqueue(
                    args=eligible_pks,
                    task_type="archive_batch_worker",
                    override_options={"operation": "release_gallery"},
                    user=actual_user,
                    reason=user_reason,
                    event_action="RELEASE_GALLERY_FROM_ARCHIVE",
                )
                queued_task_ids.append(task.pk)
                message = "Queued releasing associated gallery for {} archive(s)".format(len(eligible_pks))
                if user_reason:
                    message += ", reason: {}".format(user_reason)
                logger.info("User {}: {}".format(actual_user.username, message))
                if not json_request:
                    messages.success(request, message)
        elif "gallery_to_alternative" in p:
            eligible_pks = list(archives.filter(gallery__isnull=False).values_list("pk", flat=True))
            if eligible_pks:
                task = client.enqueue(
                    args=eligible_pks,
                    task_type="archive_batch_worker",
                    override_options={"operation": "gallery_to_alternative"},
                    user=actual_user,
                    reason=user_reason,
                    event_action="GALLERY_TO_ALTERNATIVE",
                )
                queued_task_ids.append(task.pk)
                message = "Queued moving associated gallery to alternative source for {} archive(s)".format(
                    len(eligible_pks)
                )
                if user_reason:
                    message += ", reason: {}".format(user_reason)
                logger.info("User {}: {}".format(actual_user.username, message))
                if not json_request:
                    messages.success(request, message)
        elif "delete_archives" in p and actual_user.has_perm("viewer.delete_archive"):
            archive_pks = list(archives.values_list("pk", flat=True))
            if archive_pks:
                delete_options = {
                    "delete_zipped": False,
                    "delete_archive": True,
                    "delete_file": True,
                    "delete_gallery": bool(p.get("delete_galleries")) and actual_user.has_perm("viewer.delete_gallery"),
                    "mark_gallery_deleted": bool(p.get("mark_delete_galleries"))
                    and actual_user.has_perm("viewer.mark_delete_gallery"),
                    "mark_gallery_denied": bool(p.get("deny_galleries"))
                    and actual_user.has_perm("viewer.approve_gallery"),
                    "user_reason": user_reason,
                }
                task = client.enqueue(
                    args=archive_pks,
                    task_type="delete_archive_worker",
                    override_options=delete_options,
                    user=actual_user,
                    reason=user_reason,
                    event_action="DELETE_ARCHIVE",
                )
                queued_task_ids.append(task.pk)
                message = "Queued deletion for {} archive(s) and their files".format(len(archive_pks))
                if user_reason:
                    message += ", reason: {}".format(user_reason)
                logger.info("User {}: {}".format(actual_user.username, message))
                if not json_request:
                    messages.success(request, message)
        elif "delete_files_archives" in p and actual_user.has_perm("viewer.delete_archive"):
            # Same as "Delete associated file (preserves metadata...)" on the single archive delete page:
            # deletes the file, keeps the archive entry and image data, and moves the archive to the recycle bin.
            delete_options = {
                "delete_zipped": True,
                "delete_archive": False,
                "delete_file": False,
                "delete_gallery": bool(p.get("delete_galleries")) and actual_user.has_perm("viewer.delete_gallery"),
                "mark_gallery_deleted": bool(p.get("mark_delete_galleries"))
                and actual_user.has_perm("viewer.mark_delete_gallery"),
                "mark_gallery_denied": bool(p.get("deny_galleries")) and actual_user.has_perm("viewer.approve_gallery"),
                "user_reason": user_reason,
            }
            # One task for all archives, like "delete_archives", instead of a task and a message per archive.
            file_archive_pks = list(archives.values_list("pk", flat=True))
            if file_archive_pks:
                task = client.enqueue(
                    args=file_archive_pks,
                    task_type="delete_archive_worker",
                    override_options=delete_options,
                    user=actual_user,
                    reason=user_reason,
                    event_action="DELETE_ARCHIVE",
                )
                queued_task_ids.append(task.pk)
                message = "Queued deleting the files of {} archive(s) (keeps metadata, moves to Recycle Bin)".format(
                    len(file_archive_pks)
                )
                if user_reason:
                    message += ", reason: {}".format(user_reason)
                logger.info("User {}: {}".format(actual_user.username, message))
                if not json_request:
                    messages.success(request, message)
        elif "update_metadata" in p and actual_user.has_perm("viewer.update_metadata"):

            galleries_from_archives = Gallery.objects.filter(archive__in=archives).distinct()

            gallery_providers = list(galleries_from_archives.values_list("provider", flat=True).distinct())

            providers_filtered = [x for x in gallery_providers if x is not None]

            message = "Updating gallery API data for {} galleries and related archives".format(
                galleries_from_archives.count()
            )
            if "reason" in p and p["reason"] != "":
                message += ", reason: {}".format(p["reason"])
            logger.info("User {}: {}".format(actual_user.username, message))
            if not json_request:
                messages.success(request, message)

            gallery_links = [x.get_link() for x in galleries_from_archives.defer(*GALLERY_LINK_DEFER)]

            if gallery_links:
                task = client.enqueue_gallery_update(
                    gallery_links,
                    user=actual_user,
                    reason=user_reason,
                )
                queued_task_ids.append(task.pk)

        elif "recalc_fileinfo" in p and actual_user.has_perm("viewer.recalc_fileinfo"):
            archive_pks = list(archives.values_list("pk", flat=True))
            if archive_pks:
                task = client.enqueue(
                    args=archive_pks,
                    task_type="fileinfo_worker",
                    user=actual_user,
                    reason=user_reason,
                    event_action="RECALC_ARCHIVE",
                )
                queued_task_ids.append(task.pk)
                message = "Queued file info recalculation for {} archive(s)".format(len(archive_pks))
                if user_reason:
                    message += ", reason: {}".format(user_reason)
                logger.info("User {}: {}".format(actual_user.username, message))
                if not json_request:
                    messages.success(request, message)
        elif "add_to_group" in p and actual_user.has_perm("viewer.change_archivegroup"):
            if "archive_group" in p:
                raw_group_ids = [int(gid) for gid in p.getlist("archive_group") if str(gid).isdigit()]
                archive_group_ids = list(
                    ArchiveGroup.objects.filter(
                        pk__in=raw_group_ids, group_type=ArchiveGroup.GroupType.STATIC
                    ).values_list("pk", flat=True)
                )
                archive_pks = list(archives.values_list("pk", flat=True))
                if archive_pks and archive_group_ids:
                    task = client.enqueue(
                        args=archive_pks,
                        task_type="archive_batch_worker",
                        override_options={"operation": "add_to_group", "archive_group_ids": archive_group_ids},
                        user=actual_user,
                        reason=user_reason,
                        event_action="ADD_ARCHIVE_TO_GROUP",
                    )
                    queued_task_ids.append(task.pk)
                    message = "Queued adding {} archive(s) to {} group(s)".format(
                        len(archive_pks), len(archive_group_ids)
                    )
                    if user_reason:
                        message += ", reason: {}".format(user_reason)
                    logger.info("User {}: {}".format(actual_user.username, message))
                    if not json_request:
                        messages.success(request, message)
        elif (
            "recycle_archives" in p
            and actual_user.is_authenticated
            and actual_user.has_perm("viewer.recycle_archive")
        ):
            eligible_pks = list(archives.filter(binned=False).values_list("pk", flat=True))
            if eligible_pks:
                task = client.enqueue(
                    args=eligible_pks,
                    task_type="archive_batch_worker",
                    override_options={"operation": "recycle"},
                    user=actual_user,
                    reason=user_reason,
                    event_action="MOVE_TO_RECYCLE_BIN",
                )
                queued_task_ids.append(task.pk)
                message = "Queued moving {} archive(s) to Recycle Bin".format(len(eligible_pks))
                if user_reason:
                    message += ", reason: {}".format(user_reason)
                logger.info("User {}: {}".format(actual_user.username, message))
                if not json_request:
                    messages.success(request, message)
        elif (
            "reduce_archives" in p and actual_user.is_authenticated and actual_user.has_perm("viewer.expand_archive")
        ):
            eligible_pks = list(archives.filter(extracted=True).values_list("pk", flat=True))
            if eligible_pks:
                task = client.enqueue(
                    args=eligible_pks,
                    task_type="reduce_worker",
                    user=actual_user,
                    reason=user_reason,
                    event_action="REDUCE_ARCHIVE",
                )
                queued_task_ids.append(task.pk)
                message = "Queued reduction for {} archive(s)".format(len(eligible_pks))
                if user_reason:
                    message += ", reason: {}".format(user_reason)
                logger.info("User {}: {}".format(actual_user.username, message))
                if not json_request:
                    messages.success(request, message)
        elif (
            "mark_similar" in p
            and actual_user.is_authenticated
            and actual_user.has_perm("viewer.mark_similar_archive")
        ):
            archive_pks = list(archives.values_list("pk", flat=True))
            if archive_pks:
                task = client.enqueue(
                    args=archive_pks,
                    task_type="mark_similar_worker",
                    override_options={"use_recycled": False},
                    user=actual_user,
                    reason=user_reason,
                    event_action="MARK_SIMILAR",
                )
                queued_task_ids.append(task.pk)
                message = "Queued marking similar archives for {} archive(s)".format(len(archive_pks))
                if user_reason:
                    message += ", reason: {}".format(user_reason)
                logger.info("User {}: {}".format(actual_user.username, message))
                if not json_request:
                    messages.success(request, message)
        elif (
            "fill_image_data" in p
            and actual_user.is_authenticated
            and actual_user.has_perm("viewer.publish_archive")
        ):
            eligible_pks = list(archives.exclude(zipped="").values_list("pk", flat=True))
            if eligible_pks:
                task = client.enqueue(
                    args=eligible_pks,
                    task_type="fill_image_data_worker",
                    user=actual_user,
                    reason=user_reason,
                    event_action="FILL_IMAGE_DATA",
                )
                queued_task_ids.append(task.pk)
                message = "Queued filling the missing image data for {} archive(s)".format(len(eligible_pks))
                if user_reason:
                    message += ", reason: {}".format(user_reason)
                logger.info("User {}: {}".format(actual_user.username, message))
                if not json_request:
                    messages.success(request, message)
        elif (
            ("flatten_nested" in p or "fix_page_order" in p)
            and actual_user.is_authenticated
            and actual_user.has_perm("viewer.modify_archive_tools")
        ):
            # Archives without nested zips, or whose pages are in order, are skipped by the worker.
            if "flatten_nested" in p:
                task_type, event_action, verb = "flatten_nested_worker", "FLATTEN_ARCHIVE", "flattening nested zips"
            else:
                task_type, event_action, verb = "fix_page_order_worker", "FIX_PAGE_ORDER", "fixing the page order"
            eligible_pks = list(archives.exclude(zipped="").values_list("pk", flat=True))
            if eligible_pks:
                task = client.enqueue(
                    args=eligible_pks,
                    task_type=task_type,
                    user=actual_user,
                    reason=user_reason,
                    event_action=event_action,
                )
                queued_task_ids.append(task.pk)
                message = "Queued {} for {} archive(s)".format(verb, len(eligible_pks))
                if user_reason:
                    message += ", reason: {}".format(user_reason)
                logger.info("User {}: {}".format(actual_user.username, message))
                if not json_request:
                    messages.success(request, message)
        elif (
            "recreate_archives" in p
            and actual_user.is_authenticated
            and actual_user.has_perm("viewer.modify_archive_tools")
        ):
            # Each archive uses its latest archive analysis result, or is analyzed when it has none.
            from viewer.services.archive_recreation import MANUAL_MODES, enqueue_recreation

            eligible_pks = list(archives.exclude(zipped="").filter(binned=False).values_list("pk", flat=True))
            recreate_mode = p.get("recreate_mode", "")
            recreate_task = None
            try:
                if eligible_pks:
                    recreate_task = enqueue_recreation(
                        eligible_pks,
                        mode=recreate_mode if recreate_mode in MANUAL_MODES else None,
                        action=(p.get("recreate_action", "") or "").strip()[:60],
                        user=actual_user,
                        reason=user_reason,
                    )
            except ValueError as e:
                if json_request:
                    return HttpResponse(str(e), status=400)
                messages.error(request, str(e), extra_tags="danger")
            if recreate_task is not None:
                queued_task_ids.append(recreate_task.pk)
                message = "Queued recreating {} archive(s)".format(len(eligible_pks))
                if user_reason:
                    message += ", reason: {}".format(user_reason)
                logger.info("User {}: {}".format(actual_user.username, message))
                if not json_request:
                    messages.success(request, message)
        elif (
            "extract_contextual_info" in p
            and actual_user.is_authenticated
            and (actual_user.is_staff or actual_user.has_perm("viewer.extract_contextual_info"))
        ):
            if not getattr(crawler_settings, "manga_extractor", None) or not crawler_settings.manga_extractor.enable:
                if json_request:
                    return HttpResponse("Manga extractor is not enabled in settings.", status=400)
                messages.error(request, "Manga extractor is not enabled in settings.", extra_tags="danger")
            else:
                profile_name = p.get("profile") or getattr(
                    crawler_settings.manga_extractor, "background_profile", "default"
                )
                archive_pks = list(archives.values_list("pk", flat=True))
                tasks = client.enqueue_contextual_extraction(
                    archive_pks,
                    user=actual_user,
                    reason=user_reason,
                    event_action="EXTRACT_CONTEXTUAL_INFO",
                    profile=profile_name,
                )
                queued_task_ids.extend(t.pk for t in tasks)
                if len(tasks) < len(archive_pks):
                    # Include any already-active extraction tasks for the selected archives so the client tracks them too.
                    new_pks = {t.args[0] for t in tasks if isinstance(t.args, list) and t.args}
                    existing_by_pk = client.get_active_archive_tasks_by_pk(
                        [apk for apk in archive_pks if apk not in new_pks], "contextual_extractor_worker"
                    )
                    queued_task_ids.extend(dict.fromkeys(t.pk for t in existing_by_pk.values()))
                message = "Queued contextual extraction for {} archive(s) ({} task(s) created)".format(
                    len(archive_pks), len(tasks)
                )
                if "reason" in p and p["reason"] != "":
                    message += ", reason: {}".format(p["reason"])
                logger.info("User {}: {}".format(actual_user.username, message))
                if not json_request:
                    messages.success(request, message)
        elif ("cold_storage_offload" in p or "cold_storage_restore" in p) and actual_user.is_staff:
            restore = "cold_storage_restore" in p
            if not cold_storage.is_available():
                if json_request:
                    return HttpResponse("Cold storage is not enabled or configured.", status=400)
                messages.error(request, "Cold storage is not enabled or configured.", extra_tags="danger")
            else:
                task_ids, skipped = queue_cold_storage_transfers(archives, restore, actual_user, user_reason)
                queued_task_ids.extend(task_ids)
                message = "Queued {} archive(s) to {} the cold storage{}".format(
                    len(task_ids),
                    "restore from" if restore else "offload to",
                    " ({} skipped: {})".format(
                        skipped, "not offloaded" if restore else "already offloaded, no file or not processed yet"
                    )
                    if skipped
                    else "",
                )
                if "reason" in p and p["reason"] != "":
                    message += ", reason: {}".format(p["reason"])
                logger.info("User {}: {}".format(actual_user.username, message))
                if not json_request:
                    messages.success(request, message)

        if json_request:
            payload: dict[str, Any] = {}
            if queued_task_ids:
                # status_url is complete (/api/v1/?tasks=1,2); batch_status_url needs ?ids= appended.
                payload.update(tasks_reference(request, list(dict.fromkeys(queued_task_ids))))
                payload["batch_status_url"] = reverse("viewer:task-batch-status")
            return HttpResponse(json.dumps(payload), content_type="application/json; charset=utf-8")

        # Post/redirect/get: reloading the page must not repeat the action.
        return HttpResponseRedirect(request.get_full_path())

    params = {
        "sort": "create_date",
        "asc_desc": "desc",
    }

    for k, v in get.items():
        if isinstance(v, str):
            params[k] = v

    for k in archive_filter_keys:
        if k not in params:
            params[k] = ""

    if "sort_by" in get:
        params["sort_by"] = get.get("sort_by", "")
    drop_staff_only_filters(params, actual_user)

    can_view_recycled = actual_user is not None and actual_user.has_perm("viewer.recycle_archive")
    filter_flags: dict[str, bool] = {}
    results: QuerySet[Archive] = filter_archives(
        params,
        can_view_recycled=can_view_recycled,
        flags=filter_flags,
        favorites_user_id=actual_user.pk,
    )
    mark_filters = filter_flags["mark_filters"]
    extra_file_filters = filter_flags["extra_file_filters"]

    results = results.select_related("gallery", "user")

    if json_request:
        results = results.prefetch_related("tags", *archive_manage_json_prefetches())
        if can_view_recycled:
            results = results.select_related("recycle_entry", "recycle_entry__user")
    else:
        results = results.defer("gallery__comment", "gallery__provider_metadata")

    if actual_user.has_perm("viewer.view_marks"):
        results = results.prefetch_related(
            Prefetch(
                "manage_entries",
                queryset=ArchiveManageEntry.objects.filter(
                    status=ArchiveManageEntry.StatusChoices.NORMAL
                ).select_related("mark_user"),
                to_attr="indexed_entries",
            )
        )

    paginator = Paginator(results, size)
    try:
        results_page = paginator.page(page)
    except (InvalidPage, EmptyPage):
        results_page = paginator.page(paginator.num_pages)

    if json_request:
        response = json.dumps(
            {
                "results": archive_manage_results_to_json(
                    request, results_page, authenticated, can_view_recycle_info=can_view_recycled
                ),
                "has_previous": results_page.has_previous(),
                "has_next": results_page.has_next(),
                "num_pages": paginator.num_pages,
                "count": paginator.count,
                "number": results_page.number,
            },
            # indent=2,
            sort_keys=True,
            ensure_ascii=False,
        )
        return HttpResponse(response, content_type="application/json; charset=utf-8")

    # Compute gallery_has_newer_version only for the current page's archives, never inside Paginator.count.
    page_archives = list(results_page.object_list)
    page_with_gallery_pks = [a.pk for a in page_archives if a.gallery_id is not None]
    if page_with_gallery_pks:
        outdated_pks = set(
            Archive.objects.filter(pk__in=page_with_gallery_pks)
            .filter(gallery_has_newer_version())
            .values_list("pk", flat=True)
        )
    else:
        outdated_pks = set()
    for archive in page_archives:
        setattr(archive, "gallery_has_newer_version", archive.pk in outdated_pks)
    results_page.object_list = page_archives

    if "clear" in get:
        form = ArchiveSearchForm()
    else:
        form = ArchiveSearchForm(initial={"title": title, "tags": tags})

    mark_form_simple = ArchiveManageEntrySimpleForm(get)
    extra_file_form_simple = ArchiveExtraFileSimpleForm(get)
    search_form = ArchiveManageSearchSimpleForm(get)

    raw_counts = Archive.objects.aggregate(
        n_total=Count("id", filter=Q(binned=False, file_deleted=False)),
        n_public=Count("id", filter=Q(public=True, binned=False, file_deleted=False)),
        n_private=Count("id", filter=Q(public=False, binned=False, file_deleted=False)),
        n_recycled=Count("id", filter=Q(binned=True)),
    )
    archive_counts = {key.removeprefix("n_"): value for key, value in raw_counts.items()}

    archive_presets = visible_presets(actual_user, SavedFilterPreset.Target.ARCHIVE)
    preset_items = [preset_to_json(preset, actual_user) for preset in archive_presets]

    d: dict[str, Any] = {
        "results": results_page,
        "form": form,
        "stats": archive_counts,
        "can_view_recycled": can_view_recycled,
        "size": size,
        "per_page_options": MANAGE_ARCHIVES_PAGE_SIZES,
        "mark_filters": mark_filters,
        "extra_file_filters": extra_file_filters,
        "mark_form_simple": mark_form_simple,
        "extra_file_form_simple": extra_file_form_simple,
        "search_form": search_form,
        "fg": get,
        "active_preset": active_preset,
        "preset_items": preset_items,
        "can_create_presets": can_create_preset(actual_user, SavedFilterPreset.Target.ARCHIVE),
        "can_share_presets": can_share_preset(actual_user, SavedFilterPreset.Target.ARCHIVE),
        "can_edit_active_preset": active_preset is not None and can_edit_preset(active_preset, actual_user),
        "manga_extractor_enabled": bool(
            getattr(crawler_settings, "manga_extractor", None) and crawler_settings.manga_extractor.enable
        ),
    }

    if actual_user.has_perm("viewer.change_archivegroup"):
        group_form = ArchiveGroupSelectForm()
        d.update(group_form=group_form)

    return render(request, "viewer/collaborators/manage_archives.html", d)


def manga_extractor_info(can_extract: bool) -> dict[str, Any]:
    """Whether "Extract Context" is available, with its profiles; same rules as the archive page."""
    manga_extractor = getattr(crawler_settings, "manga_extractor", None)
    enabled = bool(manga_extractor and manga_extractor.enable)
    if not (enabled and can_extract and manga_extractor):
        return {"enabled": enabled, "profiles": [], "default_profile": ""}
    return {
        "enabled": True,
        "profiles": [{"key": key, "label": label} for key, label in manga_extractor.get_profile_choices().items()],
        "default_profile": manga_extractor.default_profile,
    }


def cold_storage_info(user: Any) -> dict[str, Any]:
    """Whether the cold storage tools (offload/restore actions, storage filter and badge) are available: the cold
    storage is enabled and configured, and the user is staff."""
    return {"enabled": bool(user.is_staff and cold_storage.is_available())}


@permission_required("viewer.manage_archive")
def archive_manager(request: HttpRequest) -> HttpResponse:
    authenticated, actual_user = double_check_auth(request)

    if not actual_user or not actual_user.has_perm("viewer.manage_archive"):
        return HttpResponse(status=403)

    json_request = request.GET.get("json", "")

    if json_request:
        response = manage_archives(request)
        if response.status_code == 200 and response.headers.get("Content-Type", "").startswith("application/json"):
            try:
                # Decodes legacy json and injects groups list & permissions mapping
                body = response.content.decode("utf-8")
                if not body:
                    return response
                data = json.loads(body)
                if isinstance(data, dict) and "results" in data:
                    # For the "Archive group" filter, and the "Add to Group" action (change_archivegroup).
                    groups_list = list(
                        ArchiveGroup.objects.all().order_by("title").values("id", "title", "group_type")
                    )

                    permissions = {
                        "publish_archive": actual_user.has_perm("viewer.publish_archive"),
                        "delete_archive": actual_user.has_perm("viewer.delete_archive"),
                        "change_archive": actual_user.has_perm("viewer.change_archive"),
                        "recycle_archive": actual_user.has_perm("viewer.recycle_archive"),
                        "expand_archive": actual_user.has_perm("viewer.expand_archive"),
                        "update_metadata": actual_user.has_perm("viewer.update_metadata"),
                        "recalc_fileinfo": actual_user.has_perm("viewer.recalc_fileinfo"),
                        "extract_contextual_info": actual_user.is_staff
                        or actual_user.has_perm("viewer.extract_contextual_info"),
                        "mark_similar_archive": actual_user.has_perm("viewer.mark_similar_archive"),
                        "change_archivegroup": actual_user.has_perm("viewer.change_archivegroup"),
                        "match_archive": actual_user.has_perm("viewer.match_archive"),
                        "view_marks": actual_user.has_perm("viewer.view_marks"),
                        "is_staff": actual_user.is_staff,
                    }
                    data["groups"] = groups_list
                    data["permissions"] = permissions
                    data["manga_extractor"] = manga_extractor_info(permissions["extract_contextual_info"])
                    data["cold_storage"] = cold_storage_info(actual_user)
                    data["autocomplete"] = {
                        key: reverse(url_name) for key, url_name in AUTOCOMPLETE_URL_NAMES.items()
                    }
                    active_preset = get_usable_preset(
                        request.GET.get("preset"), actual_user, SavedFilterPreset.Target.ARCHIVE
                    )
                    data["presets"] = [
                        preset_to_json(preset, actual_user)
                        for preset in visible_presets(actual_user, SavedFilterPreset.Target.ARCHIVE)
                    ]
                    data["active_preset"] = preset_to_json(active_preset, actual_user) if active_preset else None
                    data["presets_api_url"] = reverse("viewer:api-filter-presets")

                new_content = json.dumps(data, ensure_ascii=False)
                return HttpResponse(new_content, content_type="application/json; charset=utf-8")
            except Exception as e:
                logger.error(f"Error parsing legacy json response in archive_manager: {e}")
                return response
        return response

    return render(request, "viewer/collaborators/archive_manager.html")


@permission_required("viewer.manage_archive")
def archives_similar_by_fields(request: HttpRequest) -> HttpResponse:
    p = request.POST
    get = request.GET

    title = get.get("title", "")
    tags = get.get("tags", "")

    if "clear" in get:
        form = ArchiveSearchForm()
    else:
        form = ArchiveSearchForm(initial={"title": title, "tags": tags})

    if p:
        pks = []
        groups = defaultdict(list)
        group_mains = defaultdict(list)
        for k, v in p.items():
            if isinstance(v, str):
                if k.startswith("del-"):
                    # k, pk = k.split('-')
                    # results[pk][k] = v
                    _, pk = k.split("-")
                    pks.append(int(pk))
                    groups[int(pk)].append(int(v))
                if k.startswith("main-"):
                    # k, pk = k.split('-')
                    # results[pk][k] = v
                    _, pk = k.split("-")
                    group_mains[int(v)].append(int(pk))

        archives = Archive.objects.filter(id__in=pks).order_by("-create_date")

        user_reason = p.get("reason", "")

        if ("delete_archives" in p or "delete_objects" in p) and request.user.has_perm("viewer.delete_archive"):
            delete_files = "delete_archives" in p
            archive_pks = list(archives.values_list("pk", flat=True))
            if archive_pks:
                client.enqueue(
                    args=archive_pks,
                    task_type="archive_batch_worker",
                    override_options={
                        "operation": "delete_similar_archives",
                        "delete_files": delete_files,
                        "groups": {str(k): v for k, v in groups.items()},
                        "group_mains": {str(k): v for k, v in group_mains.items()},
                    },
                    user=request.user,
                    reason=user_reason,
                    event_action="DELETE_ARCHIVE",
                )
                message = "Queued deleting {} archive(s) ({})".format(
                    len(archive_pks), "deleting files" if delete_files else "keeping files"
                )
                logger.info("User %s: %s", request.user.username, message)
                messages.success(request, message)

        return safe_redirect_back(request, request.get_full_path())

    params = {
        "sort": "create_date",
        "asc_desc": "desc",
    }

    for k, v in get.items():
        if isinstance(v, str):
            params[k] = v

    for k in archive_filter_keys:
        if k not in params:
            params[k] = ""

    after_source_type = params["source_type"]
    after_reason = params["reason"]

    def source_lambda(x):
        return x.source_type == after_source_type

    def reason_lambda(x):
        return x.reason == after_reason

    if "clear-title" in get:

        def clear_archive_title(x: Archive):
            return (
                re.sub(r"[^A-Za-z0-9 ]+", "", re.sub(r"\s+\(.+?\)", r"", re.sub(r"\[.+?\]\s*", r"", x.best_title)))
                .lower()
                .strip()
            )

    else:

        def clear_archive_title(x: Archive):
            return x.best_title

    if "filter-after" in get:
        params["source_type"] = ""
        params["reason"] = ""

    results = filter_archives_simple(params, request.user.is_authenticated)

    if "no-custom-tags" in get:
        results = results.annotate(
            num_custom_tags=Count("tags", filter=Q(archivetag__origin=ArchiveTag.ORIGIN_USER))
        ).filter(num_custom_tags=0)

    by_size_count = {}
    by_crc32 = {}
    by_title = {}
    group_count = 1
    hard_limit_groups = 400

    if "filter-fileinfo" in get:
        for k_filesize, v_filesize in groupby(
            results.exclude(filesize__isnull=True)
            .exclude(filecount__isnull=True)
            .order_by("filesize", "filecount")
            .distinct(),
            lambda x: (x.filesize, x.filecount),
        ):
            objects = list(v_filesize)
            if len(objects) > 1:
                if "filter-after" in get:
                    if after_source_type and len(list(filter(source_lambda, objects))) < 1:
                        continue
                    if after_reason and len(list(filter(reason_lambda, objects))) < 1:
                        continue

                by_size_count[group_count] = objects
                group_count += 1
                if "limit-groups" in get and len(by_size_count.keys()) >= hard_limit_groups:
                    break

    if "filter-crc32" in get:
        for k_crc32, v_crc32 in groupby(
            results.exclude(crc32__isnull=True).exclude(crc32="").order_by("crc32").distinct(), lambda x: x.crc32
        ):
            objects = list(v_crc32)
            if len(objects) > 1:
                if "filter-after" in get:
                    if after_source_type and len(list(filter(source_lambda, objects))) < 1:
                        continue
                    if after_reason and len(list(filter(reason_lambda, objects))) < 1:
                        continue
                by_crc32[group_count] = objects
                group_count += 1
                if "limit-groups" in get and len(by_crc32.keys()) >= hard_limit_groups:
                    break

    if "filter-title" in get:
        query_result = results.exclude(title__isnull=True).exclude(title="").order_by("title").distinct()
        for k_title, v_title in groupby(sorted(query_result, key=clear_archive_title), clear_archive_title):
            objects = list(v_title)
            if len(objects) > 1:
                if "filter-after" in get:
                    if after_source_type and len(list(filter(source_lambda, objects))) < 1:
                        continue
                    if after_reason and len(list(filter(reason_lambda, objects))) < 1:
                        continue
                by_title[group_count] = objects
                group_count += 1
                if "limit-groups" in get and len(by_title.keys()) >= hard_limit_groups:
                    break

    d = {
        "by_size_count": by_size_count,
        "by_crc32": by_crc32,
        "by_title": by_title,
        "form": form,
        "has_grouping": any(k in get for k in ("filter-fileinfo", "filter-crc32", "filter-title")),
        "total_groups": len(by_size_count) + len(by_crc32) + len(by_title),
    }
    return render(request, "viewer/archives_similar_by_fields.html", d)


