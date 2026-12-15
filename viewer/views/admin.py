import datetime
import json
import logging
import os.path
import typing
import uuid

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator, InvalidPage, EmptyPage
from django.urls import reverse
from django.db.models import Avg, Max, Min, Sum, Count, Q
from django.http import HttpResponseRedirect, HttpRequest, HttpResponse, HttpResponseNotAllowed, JsonResponse
from django.shortcuts import render
from django.utils import timezone
from django.utils.dateparse import parse_date, parse_datetime
from django.views.decorators.http import require_POST

from viewer.utils.actions import event_log
from viewer.services.retention import configured_chunk_size, delete_in_batches

from core.base.utilities import split_crawler_options, timestamp_or_zero

from viewer.models import Archive, Tag, Gallery, ArchiveMatches, WantedGallery, FoundGallery, DownloadEvent, ServerLog
from viewer.utils.general import safe_redirect_back
from viewer.utils.types import AuthenticatedHttpRequest
from django.conf import settings
from viewer.views.head import render_error
from workers import client
from workers.models import TaskQueue

MAIN_LOGGER = settings.MAIN_LOGGER
crawler_settings = settings.CRAWLER_SETTINGS
logger = logging.getLogger(__name__)


@login_required
def stats_workers(request: HttpRequest) -> HttpResponse:
    """Display workers stats."""

    if not request.user.is_staff:
        return render_error(request, "You need to be an admin to view workers' status.")

    if (
        request.GET.get("json")
        or request.headers.get("x-requested-with") == "XMLHttpRequest"
        or request.headers.get("accept", "").startswith("application/json")
    ):
        from viewer.views.workers_dashboard import workers_status_api

        return workers_status_api(request)

    from viewer.views.workers_dashboard import get_workers_dashboard_snapshot, get_list_limits_from_request

    d = {
        "dashboard": get_workers_dashboard_snapshot(**get_list_limits_from_request(request)),
    }

    return render(request, "viewer/stats_workers.html", d)


@login_required
def stats_collection(request: HttpRequest) -> HttpResponse:
    """Display galleries and archives stats."""

    if not request.user.has_perm("viewer.read_private_stats"):
        return render_error(request, "You don't have the permissions to read this page.")

    # General
    stats_dict = {
        "n_archives": Archive.objects.count(),
        "n_expanded_archives": Archive.objects.filter(extracted=True).count(),
        "n_to_download_archives": DownloadEvent.objects.in_progress(
            method__in=["torrent", "torrent_api", "hath"]
        ).count(),
        "n_galleries": Gallery.objects.count(),
        "archive": Archive.objects.filter(filesize__gt=0).aggregate(
            Avg("filesize"), Max("filesize"), Min("filesize"), Sum("filesize"), Avg("filecount"), Sum("filecount")
        ),
        "gallery": Gallery.objects.filter(filesize__gt=0).aggregate(
            Avg("filesize"), Max("filesize"), Min("filesize"), Sum("filesize"), Avg("filecount"), Sum("filecount")
        ),
        "hidden_galleries": Gallery.objects.filter(hidden=True).count(),
        "hidden_galleries_size": Gallery.objects.filter(filesize__gt=0, hidden=True).aggregate(Sum("filesize")),
        "fjord_galleries": Gallery.objects.filter(fjord=True).count(),
        "expunged_galleries": Gallery.objects.filter(expunged=True).count(),
        "disowned_galleries": Gallery.objects.filter(disowned=True).count(),
        "n_tags": Tag.objects.count(),
        "n_tag_scopes": Tag.objects.values("scope").distinct().count(),
        "n_custom_tags": Tag.objects.are_custom().count(),
        "top_10_tags": Tag.objects.annotate(num_archive=Count("archive_tags")).order_by("-num_archive")[:10],
        "top_10_parody_tags": Tag.objects.filter(scope="parody")
        .annotate(num_archive=Count("archive_tags"))
        .order_by("-num_archive")[:10],
        "top_10_artist_tags": Tag.objects.filter(scope="artist")
        .annotate(num_archive=Count("archive_tags"))
        .order_by("-num_archive")[:10],
        "wanted_galleries": {
            "total": WantedGallery.objects.all().count(),
            "found": WantedGallery.objects.filter(found=True).count(),
            "total_galleries_found": FoundGallery.objects.all().count(),
            "user_created": WantedGallery.objects.filter(book_type="user").count(),
        },
    }

    # Per provider
    gallery_counts = {
        row["provider"]: row["count"]
        for row in Gallery.objects.order_by("provider").values("provider").annotate(count=Count("id"))
    }
    archive_counts = {
        row["gallery__provider"]: row["count"]
        for row in Archive.objects.filter(gallery__provider__isnull=False)
        .order_by()
        .values("gallery__provider")
        .annotate(count=Count("id"))
    }
    wanted_counts = {
        row["wanted_providers__slug"]: row["count"]
        for row in WantedGallery.objects.filter(wanted_providers__slug__isnull=False)
        .order_by()
        .values("wanted_providers__slug")
        .annotate(count=Count("id", distinct=True))
    }

    providers_dict = {
        provider: {
            "galleries": count,
            "archives": archive_counts.get(provider, 0),
            "wanted_galleries": wanted_counts.get(provider, 0),
        }
        for provider, count in gallery_counts.items()
    }

    # Per category
    category_stats = (
        Gallery.objects.order_by("category")
        .values("category")
        .annotate(
            n_galleries=Count("id"),
            filesize__avg=Avg("filesize", filter=Q(filesize__gt=0)),
            filesize__max=Max("filesize", filter=Q(filesize__gt=0)),
            filesize__min=Min("filesize", filter=Q(filesize__gt=0)),
            filesize__sum=Sum("filesize", filter=Q(filesize__gt=0)),
            filecount__avg=Avg("filecount", filter=Q(filesize__gt=0)),
            filecount__sum=Sum("filecount", filter=Q(filesize__gt=0)),
        )
    )

    categories_dict = {
        row["category"]: {
            "n_galleries": row["n_galleries"],
            "gallery": {
                "filesize__avg": row["filesize__avg"],
                "filesize__max": row["filesize__max"],
                "filesize__min": row["filesize__min"],
                "filesize__sum": row["filesize__sum"],
                "filecount__avg": row["filecount__avg"],
                "filecount__sum": row["filecount__sum"],
            },
        }
        for row in category_stats
    }

    # Per reason
    reason_stats = (
        Archive.objects.order_by("reason")
        .values("reason")
        .annotate(
            n_archives=Count("id"),
            filesize__avg=Avg("filesize", filter=Q(filesize__gt=0)),
            filesize__max=Max("filesize", filter=Q(filesize__gt=0)),
            filesize__min=Min("filesize", filter=Q(filesize__gt=0)),
            filesize__sum=Sum("filesize", filter=Q(filesize__gt=0)),
            filecount__avg=Avg("filecount", filter=Q(filesize__gt=0)),
            filecount__sum=Sum("filecount", filter=Q(filesize__gt=0)),
        )
    )

    reasons_dict = {
        row["reason"]: {
            "n_archives": row["n_archives"],
            "archive": {
                "filesize__avg": row["filesize__avg"],
                "filesize__max": row["filesize__max"],
                "filesize__min": row["filesize__min"],
                "filesize__sum": row["filesize__sum"],
                "filecount__avg": row["filecount__avg"],
                "filecount__sum": row["filecount__sum"],
            },
        }
        for row in reason_stats
    }

    # Per language tag
    untranslated_stats = Gallery.objects.exclude(tags__scope="language").aggregate(
        n_galleries=Count("id", distinct=True),
        filesize__avg=Avg("filesize", filter=Q(filesize__gt=0)),
        filesize__max=Max("filesize", filter=Q(filesize__gt=0)),
        filesize__min=Min("filesize", filter=Q(filesize__gt=0)),
        filesize__sum=Sum("filesize", filter=Q(filesize__gt=0)),
        filecount__avg=Avg("filecount", filter=Q(filesize__gt=0)),
        filecount__sum=Sum("filecount", filter=Q(filesize__gt=0)),
    )

    languages_dict = {
        "untranslated": {
            "n_galleries": untranslated_stats["n_galleries"],
            "gallery": {
                "filesize__avg": untranslated_stats["filesize__avg"],
                "filesize__max": untranslated_stats["filesize__max"],
                "filesize__min": untranslated_stats["filesize__min"],
                "filesize__sum": untranslated_stats["filesize__sum"],
                "filecount__avg": untranslated_stats["filecount__avg"],
                "filecount__sum": untranslated_stats["filecount__sum"],
            },
        }
    }

    language_stats = (
        Tag.objects.filter(scope="language")
        .exclude(name="translated")
        .order_by()
        .values("name")
        .annotate(
            n_galleries=Count("gallery", distinct=True),
            filesize__avg=Avg("gallery__filesize", filter=Q(gallery__filesize__gt=0)),
            filesize__max=Max("gallery__filesize", filter=Q(gallery__filesize__gt=0)),
            filesize__min=Min("gallery__filesize", filter=Q(gallery__filesize__gt=0)),
            filesize__sum=Sum("gallery__filesize", filter=Q(gallery__filesize__gt=0)),
            filecount__avg=Avg("gallery__filecount", filter=Q(gallery__filesize__gt=0)),
            filecount__sum=Sum("gallery__filecount", filter=Q(gallery__filesize__gt=0)),
        )
        .order_by("-n_galleries", "name")
    )

    for row in language_stats:
        languages_dict[str(row["name"])] = {
            "n_galleries": row["n_galleries"],
            "gallery": {
                "filesize__avg": row["filesize__avg"],
                "filesize__max": row["filesize__max"],
                "filesize__min": row["filesize__min"],
                "filesize__sum": row["filesize__sum"],
                "filecount__avg": row["filecount__avg"],
                "filecount__sum": row["filecount__sum"],
            },
        }

    d = {
        "stats": stats_dict,
        "providers": providers_dict,
        "gallery_categories": categories_dict,
        "gallery_languages": languages_dict,
        "archive_reasons": reasons_dict,
    }

    return render(request, "viewer/stats_collection.html", d)


def _active_admin_tools_tasks() -> dict[str, TaskQueue]:
    """Return active background tasks corresponding to /tools/ actions, keyed by tool name."""
    thumb_aliases = client.get_task_type_aliases("thumbnails_worker")
    fileinfo_aliases = client.get_task_type_aliases("fileinfo_worker")
    publish_aliases = client.get_task_type_aliases("publish_worker")
    match_aliases = client.get_task_type_aliases("match_unmatched_worker")
    web_search_aliases = client.get_task_type_aliases("web_search_worker")
    wanted_local_aliases = client.get_task_type_aliases("wanted_local_search_worker")
    crawler_aliases = client.get_task_type_aliases("web_crawler")
    reconcile_aliases = client.get_task_type_aliases("reconcile_downloads_worker")
    media_cleanup_aliases = client.get_task_type_aliases("media_cleanup_worker")
    zip_members_aliases = client.get_task_type_aliases("zip_members_backfill_worker")
    image_sizes_aliases = client.get_task_type_aliases("image_sizes_backfill_worker")

    active_tasks = client.get_active_tasks_by_types(
        (
            "thumbnails_worker",
            "fileinfo_worker",
            "publish_worker",
            "match_unmatched_worker",
            "web_search_worker",
            "wanted_local_search_worker",
            "web_crawler",
            "reconcile_downloads_worker",
            "media_cleanup_worker",
            "zip_members_backfill_worker",
            "image_sizes_backfill_worker",
        )
    )
    found: dict[str, TaskQueue] = {}

    def _record(key: str, task: TaskQueue) -> None:
        current = found.get(key)
        if current is None or (
            current.status != TaskQueue.Status.PROCESSING and task.status == TaskQueue.Status.PROCESSING
        ):
            found[key] = task

    for task in active_tasks:
        opts = task.options if isinstance(task.options, dict) else {}
        args = task.args if isinstance(task.args, list) else []
        if task.task_type in thumb_aliases:
            if opts.get("all") or task.task_type == "regenerate_all_thumbs":
                key = "regenerate_all_thumbs"
            elif opts.get("wide"):
                key = "regenerate_wide_thumbs"
            else:
                key = "generate_missing_thumbs"
            _record(key, task)
        elif task.task_type in fileinfo_aliases:
            key = (
                "recalc_all_file_info"
                if (opts.get("all") or task.task_type == "recalc_all_file_info")
                else "calculate_missing_info"
            )
            _record(key, task)
        elif task.task_type in publish_aliases:
            _record("set_all_hidden_as_public", task)
        elif task.task_type in match_aliases:
            _record("generate_possible_matches_internally", task)
        elif task.task_type in web_search_aliases:
            _record("search_wanted_galleries_provider_titles", task)
        elif task.task_type in wanted_local_aliases:
            _record("wanted_galleries_possible_matches", task)
        elif task.task_type in crawler_aliases:
            raw_crawl_req = opts.get("crawl_request")
            crawl_req: dict[str, typing.Any] = raw_crawl_req if isinstance(raw_crawl_req, dict) else {}
            if crawl_req.get("retry_failed") or "--retry-failed" in args:
                _record("retry_failed", task)
            elif crawl_req.get("update_newer_than") or "-unt" in args:
                _record("update_newer_than", task)
            elif crawl_req.get("update_missing_thumbnails") is not None or "-umt" in args:
                _record("update_missing_thumbnails", task)
        elif task.task_type in reconcile_aliases:
            _record("reconcile_downloads", task)
        elif task.task_type in media_cleanup_aliases:
            _record("cleanup_media_dirs", task)
        elif task.task_type in zip_members_aliases:
            _record("backfill_zip_members", task)
        elif task.task_type in image_sizes_aliases:
            _record("backfill_image_sizes", task)
    return found


@login_required
def tools(request: HttpRequest, tool: str = "main", tool_arg: str = "") -> HttpResponse:
    """Admin tools dashboard and HTMX/POST action dispatcher (backed by ``viewer.views.admin_tools``)."""
    from viewer.views.admin_tools import ADMIN_TOOLS, render_view_tool_result

    if not request.user.is_staff:
        return render_error(request, "You need to be an admin to use the tools.")
    spec = ADMIN_TOOLS.get(tool)
    if spec is not None and "view" in spec.surfaces:
        if request.method not in spec.methods:
            return HttpResponseNotAllowed(sorted(spec.methods))
        if spec.superuser_only and not request.user.is_superuser:
            return render_error(request, spec.superuser_error)
        return render_view_tool_result(request, spec.handler(request))

    if tool != "main" and request.method != "POST":
        return HttpResponseNotAllowed(["POST"])

    context: dict[str, typing.Any] = {"tool": tool}
    if tool == "main":
        active_tasks = _active_admin_tools_tasks()
        context["active_tasks"] = active_tasks
        context["active_task_count"] = len({task.pk for task in active_tasks.values()})
        context["worker_running"] = client.is_worker_running()
        context["pending_tasks"] = TaskQueue.objects.filter(status=TaskQueue.Status.PENDING).count()
        # What each tool would act on, shown next to it.
        context["counts"] = {
            "missing_thumbs": Archive.objects.filter_by_missing_thumbnails().count(),
            "small_wide_thumbs": Archive.objects.filter_by_small_wide_thumbnails().count(),
            "missing_info": Archive.objects.filter_by_missing_file_info().count(),
            "hidden_gallery_archives": Archive.objects.filter(gallery__hidden=True).count(),
            "unmatched_archives": Archive.objects.filter(gallery__isnull=True).count(),
            "possible_matches": ArchiveMatches.objects.count(),
            "wanted_eligible": WantedGallery.objects.eligible_to_search().count(),
        }
    return render(request, "viewer/tools.html", context)


def _delete_status_logs(qs: typing.Any) -> int:
    """Delete server logs in short keyset batches, so a large delete neither holds one long transaction nor loads
    the rows."""
    return delete_in_batches(ServerLog, qs, configured_chunk_size(), label="Server logs")


@login_required
def logs(request: HttpRequest, tool: str = "all") -> HttpResponse:
    """Logs listing."""

    if not request.user.is_staff:
        return render_error(request, "You need to be an admin to see logs.")

    if request.method == "POST":
        action = request.POST.get("action", "")
        delete_type = request.POST.get("delete_type", "") or request.POST.get("range", "")
        custom_date_str = request.POST.get("custom_date", "").strip()

        if action in ("delete_logs", "delete") or delete_type or custom_date_str:
            deleted_count = 0
            success = False
            msg = ""

            if delete_type == "all":
                deleted_count = _delete_status_logs(ServerLog.objects.all())
                msg = f"Successfully deleted all server logs ({deleted_count} removed)."
                success = True
            elif delete_type in ("1_day", "1"):
                cutoff = timezone.now() - datetime.timedelta(days=1)
                deleted_count = _delete_status_logs(ServerLog.objects.filter(create_datetime__lt=cutoff))
                msg = f"Successfully deleted {deleted_count} logs older than 1 day."
                success = True
            elif delete_type in ("7_days", "1_week", "7"):
                cutoff = timezone.now() - datetime.timedelta(days=7)
                deleted_count = _delete_status_logs(ServerLog.objects.filter(create_datetime__lt=cutoff))
                msg = f"Successfully deleted {deleted_count} logs older than 7 days (1 week)."
                success = True
            elif delete_type in ("14_days", "2_weeks", "14"):
                cutoff = timezone.now() - datetime.timedelta(days=14)
                deleted_count = _delete_status_logs(ServerLog.objects.filter(create_datetime__lt=cutoff))
                msg = f"Successfully deleted {deleted_count} logs older than 14 days."
                success = True
            elif delete_type in ("30_days", "1_month", "30"):
                cutoff = timezone.now() - datetime.timedelta(days=30)
                deleted_count = _delete_status_logs(ServerLog.objects.filter(create_datetime__lt=cutoff))
                msg = f"Successfully deleted {deleted_count} logs older than 30 days."
                success = True
            elif delete_type.isdigit():
                days = int(delete_type)
                cutoff = timezone.now() - datetime.timedelta(days=days)
                deleted_count = _delete_status_logs(ServerLog.objects.filter(create_datetime__lt=cutoff))
                msg = f"Successfully deleted {deleted_count} logs older than {days} days."
                success = True
            elif delete_type == "custom" or custom_date_str:
                dt = None
                if custom_date_str:
                    dt = parse_datetime(custom_date_str)
                    if dt is None:
                        parsed_date = parse_date(custom_date_str)
                        if parsed_date is not None:
                            dt = datetime.datetime.combine(parsed_date, datetime.time.min)
                    if dt is None:
                        for fmt in ("%Y-%m-%d %H:%M", "%Y/%m/%d", "%d/%m/%Y", "%m/%d/%Y"):
                            try:
                                dt = datetime.datetime.strptime(custom_date_str, fmt)
                                break
                            except ValueError:
                                pass

                if dt is not None:
                    if timezone.is_naive(dt):
                        dt = timezone.make_aware(dt, timezone.get_current_timezone())
                    deleted_count = _delete_status_logs(ServerLog.objects.filter(create_datetime__lt=dt))
                    date_display = (
                        dt.strftime("%Y-%m-%d %H:%M:%S") if dt.time() != datetime.time.min else dt.strftime("%Y-%m-%d")
                    )
                    msg = f"Successfully deleted {deleted_count} logs older than {date_display}."
                    success = True
                else:
                    msg = f"Invalid date specified: '{custom_date_str}'"
                    messages.error(request, msg, extra_tags="danger")
            else:
                msg = "No valid delete option specified."
                messages.error(request, msg, extra_tags="danger")

            if success:
                messages.success(request, msg)
                try:
                    event_log(
                        request.user,
                        "DELETE_STATUS_LOGS",
                        data=f"delete_type={delete_type}, count={deleted_count}",
                        result="success",
                    )
                except Exception:
                    pass

            if request.POST.get("json") or request.headers.get("x-requested-with") == "XMLHttpRequest":
                return HttpResponse(
                    json.dumps({"success": success, "deleted": deleted_count, "message": msg}),
                    content_type="application/json; charset=utf-8",
                )

            return safe_redirect_back(request, reverse("viewer:logs"))

    status_logs = ServerLog.objects.order_by("-create_datetime", "-id")

    json_request = request.GET.get("json", "")

    log_filter_text = request.GET.get("filter", "")
    log_filter_level = request.GET.get("log-level", "")
    log_filter_logger = request.GET.get("logger-name", "")
    log_filter_time_range = request.GET.get("time-range", "").strip()
    log_filter_date_from = request.GET.get("date-from", "").strip()
    log_filter_date_to = request.GET.get("date-to", "").strip()
    log_filter_source = request.GET.get("source", "").strip().lower()
    log_filter_task_id_str = request.GET.get("task-id", "").strip()
    log_filter_batch_id = request.GET.get("batch-id", "").strip()
    log_filter_scheduler = request.GET.get("scheduler", "").strip()
    log_filter_request_id = request.GET.get("request-id", "").strip()

    if log_filter_text:
        status_logs = status_logs.filter(msg__icontains=log_filter_text)

    if log_filter_logger:
        status_logs = status_logs.filter(logger_name__icontains=log_filter_logger)

    if log_filter_level:
        int_level = logging.getLevelNamesMapping().get(log_filter_level)
        if int_level is not None:
            status_logs = status_logs.filter(level__gte=int_level)

    valid_sources = {choice for choice, _label in ServerLog.Source.choices if choice}
    if log_filter_source in valid_sources:
        status_logs = status_logs.filter(source=log_filter_source)
    else:
        log_filter_source = ""

    time_filter_errors: list[str] = []

    if log_filter_task_id_str:
        raw_task_id = log_filter_task_id_str.lstrip("#")
        if raw_task_id.isdigit():
            status_logs = status_logs.filter(task_id=int(raw_task_id))
        else:
            time_filter_errors.append(f"Invalid task ID: {log_filter_task_id_str}")
            status_logs = status_logs.none()

    if log_filter_batch_id:
        status_logs = status_logs.filter(batch_id=log_filter_batch_id)

    if log_filter_scheduler:
        status_logs = status_logs.filter(scheduler_name=log_filter_scheduler)

    if log_filter_request_id:
        status_logs = status_logs.filter(request_id=log_filter_request_id)

    has_time_filter = False
    has_upper_time_bound = False

    if log_filter_date_from:
        from_dt, _ = _parse_log_datetime(log_filter_date_from, end_of_unit=False)
        if from_dt is not None:
            status_logs = status_logs.filter(create_datetime__gte=from_dt)
            has_time_filter = True
        else:
            time_filter_errors.append(f"Invalid 'From' date/time: {log_filter_date_from}")
    elif log_filter_time_range:
        delta = _LOG_TIME_RANGE_MAP.get(log_filter_time_range)
        if delta is not None:
            status_logs = status_logs.filter(create_datetime__gte=timezone.now() - delta)
            has_time_filter = True
        else:
            time_filter_errors.append(f"Unknown time range: {log_filter_time_range}")

    if log_filter_date_to:
        to_dt, is_exclusive = _parse_log_datetime(log_filter_date_to, end_of_unit=True)
        if to_dt is not None:
            if is_exclusive:
                status_logs = status_logs.filter(create_datetime__lt=to_dt)
            else:
                status_logs = status_logs.filter(create_datetime__lte=to_dt)
            has_time_filter = True
            has_upper_time_bound = True
        else:
            time_filter_errors.append(f"Invalid 'To' date/time: {log_filter_date_to}")

    log_filter_context_str = request.GET.get("context", "0")
    try:
        log_filter_context = max(0, min(100, int(log_filter_context_str)))
    except ValueError:
        log_filter_context = 0

    focus_id_str = request.GET.get("focus", "").strip()
    focus_id: int | None = None
    if focus_id_str:
        try:
            parsed_focus_id = int(focus_id_str)
            if parsed_focus_id > 0:
                focus_id = parsed_focus_id
        except ValueError:
            focus_id = None

    has_context_filters = bool(
        log_filter_source
        or log_filter_task_id_str
        or log_filter_batch_id
        or log_filter_scheduler
        or log_filter_request_id
    )
    has_filters = bool(
        log_filter_text or log_filter_logger or log_filter_level or has_time_filter or has_context_filters
    )

    matched_ids: set[int] = set()
    is_context_view = has_filters and log_filter_context > 0
    page_size = 25 if is_context_view else 100

    focused_log: ServerLog | None = None
    focus_status = ""
    focused_page: int | None = None

    if focus_id is not None:
        focused_log = ServerLog.objects.filter(id=focus_id).first()
        if focused_log is None:
            focus_status = "not_found"
        elif has_filters and not status_logs.filter(id=focused_log.id).exists():
            focus_status = "filtered_out"
        else:
            focus_status = "found"
            entries_ahead = status_logs.filter(
                Q(create_datetime__gt=focused_log.create_datetime)
                | Q(create_datetime=focused_log.create_datetime, id__gt=focused_log.id)
            ).count()
            focused_page = (entries_ahead // page_size) + 1

    page_str = request.GET.get("page", "").strip()
    if page_str:
        try:
            page = int(page_str)
        except ValueError:
            page = focused_page or 1
    elif focused_page is not None:
        page = focused_page
    else:
        page = 1

    if is_context_view:
        # Paginate the matching entries (fewer per page because each match expands by up to 2*context)
        paginator = Paginator(status_logs, page_size)

        try:
            matching_page = paginator.page(page)
        except (InvalidPage, EmptyPage):
            matching_page = paginator.page(paginator.num_pages)

        matched_list_ids = [m.id for m in matching_page]
        matched_ids = set(matched_list_ids)

        all_ids: set[int] = set(matched_ids)
        for match_id in matched_list_ids:
            before_ids = list(
                ServerLog.objects.filter(id__lt=match_id)
                .order_by("-id")
                .values_list("id", flat=True)[:log_filter_context]
            )
            after_ids = list(
                ServerLog.objects.filter(id__gt=match_id)
                .order_by("id")
                .values_list("id", flat=True)[:log_filter_context]
            )
            all_ids.update(before_ids)
            all_ids.update(after_ids)

        if all_ids:
            display_logs = list(ServerLog.objects.filter(id__in=all_ids).order_by("-id"))
        else:
            display_logs = []

        log_lines_paginated = matching_page
    else:
        paginator = Paginator(status_logs, page_size)

        try:
            log_lines_paginated = paginator.page(page)
        except (InvalidPage, EmptyPage):
            log_lines_paginated = paginator.page(paginator.num_pages)

        display_logs = list(log_lines_paginated)

    # Attach is_match and is_focus flags to each log item
    focused_on_page = False
    for log_item in display_logs:
        is_focus = focused_log is not None and log_item.id == focused_log.id
        if is_focus:
            focused_on_page = True
        setattr(log_item, "is_match", (not is_context_view) or (log_item.id in matched_ids))
        setattr(log_item, "is_focus", is_focus)

    if json_request:
        response = json.dumps(
            {
                "results": [
                    {
                        "id": x.id,
                        "logger_name": x.logger_name,
                        "level": x.get_level_display(),
                        "msg": x.msg,
                        "trace": x.trace,
                        "source": x.source,
                        "task_id": x.task_id,
                        "batch_id": x.batch_id,
                        "scheduler_name": x.scheduler_name,
                        "request_id": x.request_id,
                        "pid": x.pid,
                        "create_datetime_timestamp": int(timestamp_or_zero(x.create_datetime)),
                        "create_datetime": x.create_datetime.strftime("%Y-%m-%d %H:%M:%S.%f"),
                        "is_match": getattr(x, "is_match", True),
                        "is_focus": getattr(x, "is_focus", False),
                    }
                    for x in display_logs
                ],
                "has_previous": log_lines_paginated.has_previous(),
                "has_next": log_lines_paginated.has_next(),
                "num_pages": paginator.num_pages,
                "count": paginator.count,
                "number": log_lines_paginated.number,
                "focus_id": focus_id,
                "focus_page": focused_page,
                "focus_status": focus_status,
            },
            # indent=2,
            sort_keys=True,
            ensure_ascii=False,
        )
        return HttpResponse(response, content_type="application/json; charset=utf-8")

    d = {
        "log_lines": log_lines_paginated,
        "display_logs": display_logs,
        "is_context_view": is_context_view,
        "log_context": log_filter_context,
        "level_counts": _recent_log_level_counts(),
        "log_level_filter": log_filter_level,
        "has_filters": has_filters,
        "has_context_filters": has_context_filters,
        "has_upper_time_bound": has_upper_time_bound,
        "time_range_choices": [(key, label) for key, label, _ in LOG_TIME_RANGES],
        "source_choices": [(choice, label) for choice, label in ServerLog.Source.choices if choice],
        "log_source": log_filter_source,
        "log_task_id": log_filter_task_id_str,
        "log_batch_id": log_filter_batch_id,
        "log_scheduler": log_filter_scheduler,
        "log_request_id": log_filter_request_id,
        "log_time_range": log_filter_time_range if not log_filter_date_from else "",
        "log_date_from": log_filter_date_from,
        "log_date_to": log_filter_date_to,
        "time_filter_errors": time_filter_errors,
        "focus_id": focus_id,
        "focused_log": focused_log,
        "focus_status": focus_status,
        "focused_page": focused_page,
        "focused_on_page": focused_on_page,
    }
    return render(request, "viewer/logs.html", d)


LOG_TIME_RANGES: tuple[tuple[str, str, datetime.timedelta], ...] = (
    ("15m", "Last 15 minutes", datetime.timedelta(minutes=15)),
    ("1h", "Last 1 hour", datetime.timedelta(hours=1)),
    ("6h", "Last 6 hours", datetime.timedelta(hours=6)),
    ("24h", "Last 24 hours", datetime.timedelta(hours=24)),
    ("7d", "Last 7 days", datetime.timedelta(days=7)),
    ("30d", "Last 30 days", datetime.timedelta(days=30)),
)
_LOG_TIME_RANGE_MAP: dict[str, datetime.timedelta] = {key: delta for key, _label, delta in LOG_TIME_RANGES}


def _parse_log_datetime(value: str, *, end_of_unit: bool = False) -> tuple[datetime.datetime | None, bool]:
    """Parse a date or datetime string for log filtering.

    Returns ``(dt, is_exclusive)``. When ``end_of_unit`` is True, coarser inputs (date only,
    ``HH:MM``, or ``HH:MM:SS`` without fractional seconds) expand to an exclusive upper bound
    covering the full day/minute/second so logs within that unit are included.
    """
    raw = value.strip()
    if not raw:
        return None, False

    parsed_date = parse_date(raw)
    if parsed_date is not None:
        day_dt = datetime.datetime.combine(parsed_date, datetime.time.min)
        if timezone.is_naive(day_dt):
            day_dt = timezone.make_aware(day_dt, timezone.get_current_timezone())
        if end_of_unit:
            return day_dt + datetime.timedelta(days=1), True
        return day_dt, False

    dt = parse_datetime(raw)
    if dt is not None:
        if timezone.is_naive(dt):
            dt = timezone.make_aware(dt, timezone.get_current_timezone())
        if not end_of_unit:
            return dt, False
        sep = "T" if "T" in raw else ("t" if "t" in raw else " ")
        time_part = raw.split(sep, 1)[1] if sep in raw else ""
        time_core = time_part.rstrip("Zz")
        for sign in ("+", "-"):
            if sign in time_core:
                time_core = time_core.split(sign, 1)[0]
        if "." in time_core:
            return dt, False
        colon_count = time_core.count(":")
        if colon_count >= 2:
            return dt + datetime.timedelta(seconds=1), True
        return dt + datetime.timedelta(minutes=1), True

    return None, False


def _recent_log_level_counts(hours: int = 24) -> dict[str, int]:
    """Log entries per level in the last hours, using the (create_datetime, id) index."""
    since = timezone.now() - datetime.timedelta(hours=hours)
    by_level = dict(
        ServerLog.objects.filter(create_datetime__gte=since)
        .order_by()
        .values_list("level")
        .annotate(c=Count("id"))
        .values_list("level", "c")
    )
    return {
        "error": sum(c for level, c in by_level.items() if level >= logging.ERROR),
        "warning": by_level.get(logging.WARNING, 0),
        "info": by_level.get(logging.INFO, 0),
        "debug": sum(c for level, c in by_level.items() if level < logging.INFO),
        "total": sum(by_level.values()),
    }


def _record_user_crawler_url_results(
    request: HttpRequest,
    urls: list[str],
    *,
    user_reason: str,
    add_as_deleted: bool,
    is_ajax: bool,
) -> list[dict[str, typing.Any]]:
    """Log CRAWL_URL events and build per-URL DB status feedback for collaborator crawler submissions."""
    parsers = crawler_settings.provider_context.get_parsers(crawler_settings)
    found_valid_urls: list[str] = []
    url_results: list[dict[str, typing.Any]] = []

    for parser in parsers:
        if not parser.id_from_url_implemented():
            continue
        urls_filtered = parser.filter_accepted_urls(urls)
        found_valid_urls.extend(urls_filtered)
        for url_filtered in urls_filtered:
            gid = parser.id_from_url(url_filtered)
            gallery = Gallery.objects.filter(gid=gid, provider=parser.name).first()
            if not gallery:
                if add_as_deleted:
                    if not is_ajax:
                        messages.warning(request, "{}: New URL, will be added as deleted".format(url_filtered))
                    url_results.append(
                        {
                            "url": url_filtered,
                            "provider": parser.name,
                            "status": "new_deleted",
                            "message": "New URL, will be added as deleted",
                            "gallery_url": None,
                            "gallery_title": None,
                            "states": [],
                            "reason": "",
                        }
                    )
                else:
                    if not is_ajax:
                        messages.success(request, "{}: New URL, will be processed".format(url_filtered))
                    url_results.append(
                        {
                            "url": url_filtered,
                            "provider": parser.name,
                            "status": "new",
                            "message": "New URL, will be processed",
                            "gallery_url": None,
                            "gallery_title": None,
                            "states": [],
                            "reason": "",
                        }
                    )
                event_log(request.user, "CRAWL_URL", reason=user_reason, data=url_filtered, result="queued")
                continue

            found_states: list[str] = []
            if gallery.is_submitted():
                found_states.append("submitted")
            if gallery.is_deleted():
                found_states.append("deleted")
            if gallery.is_denied():
                found_states.append("denied")
            if gallery.public:
                found_states.append("public")
            else:
                found_states.append("private")
            if "failed" in gallery.dl_type:
                found_states.append("failed_download")

            gallery_rel_url = gallery.get_absolute_url()
            if not is_ajax:
                messages.info(
                    request,
                    "{}: Gallery present: {}, found states: [{}], reason: {}".format(
                        url_filtered,
                        request.build_absolute_uri(gallery_rel_url),
                        ",".join(found_states),
                        gallery.reason,
                    ),
                )
            url_results.append(
                {
                    "url": url_filtered,
                    "provider": parser.name,
                    "status": "present",
                    "message": "Gallery already present",
                    "gallery_url": gallery_rel_url,
                    "gallery_title": gallery.best_title,
                    "states": found_states,
                    "reason": gallery.reason or "",
                }
            )

            if gallery.is_submitted():
                log_result = "already_submitted"
            elif gallery.public:
                log_result = "already_public"
            elif gallery.is_deleted():
                log_result = "already_deleted"
            elif gallery.is_denied():
                log_result = "already_denied"
            else:
                log_result = "already_private"
            event_log(request.user, "CRAWL_URL", reason=user_reason, data=url_filtered, result=log_result)

    for extra_url in (x for x in urls if x not in found_valid_urls):
        if not is_ajax:
            messages.info(request, "{}: Extra non-provider URLs".format(extra_url))
        url_results.append(
            {
                "url": extra_url,
                "provider": "",
                "status": "extra",
                "message": "Extra non-provider URL",
                "gallery_url": None,
                "gallery_title": None,
                "states": [],
                "reason": "",
            }
        )
        event_log(request.user, "CRAWL_URL", reason=user_reason, data=extra_url, result="queued")

    return url_results


@login_required
def crawler(request: HttpRequest) -> HttpResponse:
    """Crawl given URLs. Accessible to staff and collaborators with ``viewer.crawler_adder``."""
    is_staff = request.user.is_staff
    if not (is_staff or request.user.has_perm("viewer.crawler_adder")):
        return render_error(request, "You need to be an admin or have crawler permissions to crawl a link.")

    from urllib.parse import urlencode
    from viewer.services.crawler_tasks import build_crawler_tracker_snapshot

    can_add_deleted = is_staff or request.user.has_perm("viewer.add_deleted_gallery")
    generic_downloaders = [
        x[0]
        for x in crawler_settings.provider_context.get_downloaders_name_priority(
            crawler_settings, filter_type="generic"
        )
    ]

    d: dict[str, typing.Any] = {}
    p = request.POST
    is_ajax = request.headers.get("x-requested-with") == "XMLHttpRequest"

    if p or (is_staff and request.FILES):
        from core.base.crawl_requests import ArgumentParserError, WebCrawlRequest

        saved_settings = is_staff and ("keep_this_settings" in p)
        url_dict: dict[str, bool] = {}
        rejected: list[str] = []
        overrides: dict[str, typing.Any] = {}
        dl_overrides: dict[str, int] = {}

        if is_staff:
            replace_metadata_val = "replace_metadata" in p
            skip_non_current_val = "skip-non-current" in p and p.get("skip-non-current", "") not in ("0", "false")

            for k, v in p.items():
                if isinstance(v, str):
                    if k.startswith("downloaders-"):
                        dl = k.split("-", 1)[1]
                        try:
                            dl_overrides[dl] = int(v)
                        except (ValueError, TypeError):
                            pass
                    elif k == "urls":
                        for item in v.split("\n"):
                            cleaned = item.rstrip("\r").strip()
                            if cleaned:
                                url_dict[cleaned] = True

            for file_key in ("urls_file", "file"):
                if file_key in request.FILES:
                    for uploaded_file in request.FILES.getlist(file_key):
                        try:
                            content = uploaded_file.read().decode("utf-8-sig", errors="replace")
                            for line in content.splitlines():
                                cleaned = line.strip()
                                if cleaned:
                                    url_dict[cleaned] = True
                        except Exception as e:
                            logger.warning(
                                "Error reading uploaded URLs file %s: %s",
                                getattr(uploaded_file, "name", file_key),
                                e,
                            )

            urls = list(url_dict.keys())

            if saved_settings:
                if "allowed" not in crawler_settings.config or not isinstance(crawler_settings.config["allowed"], dict):
                    crawler_settings.config["allowed"] = {}
                if "downloaders" not in crawler_settings.config or not isinstance(
                    crawler_settings.config["downloaders"], dict
                ):
                    crawler_settings.config["downloaders"] = {}
                crawler_settings.replace_metadata = replace_metadata_val
                crawler_settings.config["allowed"]["replace_metadata"] = replace_metadata_val
                crawler_settings.non_current_links_as_deleted = skip_non_current_val
                crawler_settings.config["allowed"]["non_current_links_as_deleted"] = skip_non_current_val
                if "general" in crawler_settings.config and isinstance(crawler_settings.config["general"], dict):
                    if "non_current_links_as_deleted" in crawler_settings.config["general"]:
                        crawler_settings.config["general"]["non_current_links_as_deleted"] = skip_non_current_val
                for dl, dl_priority in dl_overrides.items():
                    crawler_settings.config["downloaders"][dl] = dl_priority
                    crawler_settings.downloaders[dl] = dl_priority
                crawler_settings.write()
                crawler_settings.load_config_from_file()
                if not is_ajax:
                    messages.info(
                        request,
                        "Settings saved to settings.yaml (note: these settings will only be applied to background workers when restarted).",
                    )
            elif dl_overrides:
                changed_dls = {
                    dl: prio for dl, prio in dl_overrides.items() if crawler_settings.downloaders.get(dl) != prio
                }
                if changed_dls:
                    overrides["downloaders"] = changed_dls
        else:
            overrides["replace_metadata"] = False
            # Allow collaborators to re-add a gallery if it failed previously.
            overrides["retry_failed"] = True

            url_set: set[str] = set()
            for k, v in p.items():
                if isinstance(v, str):
                    if k == "downloader":
                        if v != "no-generic" and v in generic_downloaders:
                            overrides["enable_downloader_only"] = v
                    elif k == "urls":
                        for item in v.split("\n"):
                            url_set.add(item.rstrip("\r"))

            urls, rejected = split_crawler_options(url_set)
            if rejected and not is_ajax:
                messages.error(request, "Ignored entries that aren't links: {}".format(", ".join(rejected)))

        if not urls:
            if saved_settings:
                saved_msg = (
                    "Settings saved to settings.yaml (note: these settings will only be applied to background workers when restarted)."
                )
                if is_ajax:
                    return JsonResponse({"success": True, "saved_settings": True, "task_count": 0, "message": saved_msg})
                return HttpResponseRedirect(reverse("viewer:crawler"))
            if is_staff:
                err_msg = "Please enter at least one URL/command or upload a URL file."
            else:
                err_msg = (
                    f"No valid links submitted (ignored: {', '.join(rejected)})."
                    if rejected
                    else "Submission is empty."
                )
            if is_ajax:
                payload_err: dict[str, typing.Any] = {"success": False, "error": err_msg}
                if rejected:
                    payload_err["rejected"] = rejected
                return JsonResponse(payload_err, status=400)
            messages.error(request, err_msg, extra_tags="danger")
            return (
                HttpResponseRedirect(reverse("viewer:crawler"))
                if is_staff
                else safe_redirect_back(request, request.get_full_path())
            )

        user_reason = p.get("reason", "")
        if user_reason:
            overrides["archive_reason"] = user_reason[:200]
            overrides["gallery_reason"] = user_reason[:200]

        user_source = p.get("source", "")
        if user_source:
            overrides["archive_source"] = user_source[:50]

        add_as_deleted = can_add_deleted and p.get("as-deleted") in ("1", "true", "on")
        process_parents_first = p.get("process-parents-first") in ("1", "true", "on")
        skip_non_current = "skip-non-current" in p and p.get("skip-non-current", "") not in ("0", "false")

        event_action = "ADD"
        if add_as_deleted:
            overrides["add_as_deleted"] = True
            event_action = "ADD_DELETED_GALLERY"

        if process_parents_first and "panda" in crawler_settings.providers:
            overrides.setdefault("providers", {})["panda"] = {
                "auto_process_parent": True,
                "auto_process_first": True,
            }

        overrides["archive_user"] = request.user
        overrides["archive_origin"] = Archive.ORIGIN_ADD_URL
        overrides["event_action"] = event_action

        if is_staff:
            if "gallery_only" in p:
                overrides["allow_type_downloaders_only"] = "info"
            overrides["non_current_links_as_deleted"] = skip_non_current
            overrides["replace_metadata"] = "replace_metadata" in p
            if "silent_processing" in p:
                overrides["silent_processing"] = True
            try:
                parsed_req = WebCrawlRequest.from_argv(urls)
            except ArgumentParserError as exc:
                err_msg = f"Invalid crawler command: {exc}"
                if is_ajax:
                    return JsonResponse({"success": False, "error": err_msg}, status=400)
                messages.error(request, err_msg, extra_tags="danger")
                return HttpResponseRedirect(reverse("viewer:crawler"))
            raw_links = list(parsed_req.urls)
        else:
            if skip_non_current:
                overrides["non_current_links_as_deleted"] = True
            parsed_req = WebCrawlRequest(urls=list(urls))
            raw_links = list(urls)

        ignore_global_filters = any(
            p.get(k) in ("1", "true", "on") for k in ("ignore_global_filters", "ignore-global-filters")
        ) or (is_staff and ("ignore_global_filters" in p or "ignore-global-filters" in p))
        if ignore_global_filters:
            overrides["ignore_global_filters"] = True
            parsed_req.ignore_global_filters = True

        if is_staff and "wanted_only" in p:
            parsed_req.wanted_only = True

        priority = 10
        split_size: int | None = None
        if is_staff:
            if "priority" in p:
                try:
                    priority = int(p["priority"])
                    if not 1 <= priority <= 10:
                        priority = 10
                except (ValueError, TypeError):
                    priority = 10
            elif "run_separate" in p:
                priority = 5

            for split_key in ("split_size", "group_size", "batch_size"):
                if split_key in p and p[split_key]:
                    try:
                        val = int(p[split_key])
                        if val > 0:
                            split_size = val
                            break
                    except (ValueError, TypeError):
                        pass

        if split_size and raw_links:
            link_chunks = [raw_links[i : i + split_size] for i in range(0, len(raw_links), split_size)]
        else:
            link_chunks = [raw_links]

        chunk_requests: list[WebCrawlRequest] = []
        base_payload = parsed_req.to_payload()
        for chunk in link_chunks:
            chunk_requests.append(WebCrawlRequest.from_payload(base_payload, urls=chunk))

        batch_id = uuid.uuid4().hex[:12] if len(chunk_requests) > 1 else None
        batch_created_at = timezone.now().isoformat() if len(chunk_requests) > 1 else None

        created_task_ids: list[int] = []
        for idx, chunk_req in enumerate(chunk_requests, start=1):
            extra_options: dict[str, typing.Any] | None = None
            if batch_id is not None:
                extra_options = {
                    "crawl_batch": {
                        "id": batch_id,
                        "index": idx,
                        "total": len(chunk_requests),
                        "total_links": len(raw_links),
                        "created_at": batch_created_at,
                    }
                }
            queued_task = client.enqueue_web_crawler(
                chunk_req,
                override_options=overrides,
                user=request.user,
                priority=priority,
                reason=user_reason or None,
                event_action=event_action,
                extra_options=extra_options,
            )
            queued_pk = getattr(queued_task, "pk", None)
            if isinstance(queued_pk, int):
                created_task_ids.append(queued_pk)

        first_task_id = created_task_ids[0] if created_task_ids else None
        url_results: list[dict[str, typing.Any]] = []
        if not is_staff:
            for url in urls:
                logger.info("User {}: queued link: {}".format(request.user.username, url))
            url_results = _record_user_crawler_url_results(
                request,
                urls,
                user_reason=user_reason,
                add_as_deleted=add_as_deleted,
                is_ajax=is_ajax,
            )

        if len(chunk_requests) > 1:
            success_msg = (
                f"Queued {len(chunk_requests)} web crawler tasks (batch {batch_id}, split into groups of {split_size}) "
                f"for {len(raw_links)} link(s)."
            )
        elif first_task_id is not None:
            success_msg = f"Queued web crawler task #{first_task_id} for {len(raw_links) or len(urls)} item(s)."
        else:
            success_msg = "Starting Crawler, check the logs for a report."

        if is_ajax:
            payload: dict[str, typing.Any] = {
                "success": True,
                "message": success_msg,
                "task_id": first_task_id,
                "task_ids": created_task_ids,
                "batch_id": batch_id,
                "task_count": len(chunk_requests),
                "links_count": len(raw_links),
                "saved_settings": saved_settings,
            }
            if not is_staff:
                payload["rejected"] = rejected
                payload["url_results"] = url_results
            if saved_settings:
                payload["settings_note"] = (
                    "Settings saved to settings.yaml (will apply to background workers on restart)."
                )
            return JsonResponse(payload)

        messages.success(request, success_msg)
        if not is_staff:
            return safe_redirect_back(request, request.get_full_path())
        params: dict[str, str] = {}
        if batch_id:
            params["batch"] = batch_id
        elif first_task_id is not None:
            params["task"] = str(first_task_id)
        target_url = reverse("viewer:crawler")
        return HttpResponseRedirect(f"{target_url}?{urlencode(params)}" if params else target_url)

    raw_task = request.GET.get("task", "").strip()
    selected_task_id = int(raw_task) if raw_task.isdigit() else None
    selected_batch_id = request.GET.get("batch", "").strip() or None if is_staff else None
    scope_filter = request.GET.get("scope", "all").strip().lower() if is_staff else "mine"
    if scope_filter not in ("all", "active", "mine"):
        scope_filter = "all"

    initial_snapshot = build_crawler_tracker_snapshot(
        task_type="web_crawler",
        user=request.user,
        scope_user_only=not is_staff,
        scope_filter=scope_filter,
        selected_task_id=selected_task_id,
        selected_batch_id=selected_batch_id,
        include_staff_fields=is_staff,
        allow_batches=is_staff,
    )

    d.update(
        {
            "is_staff": is_staff,
            "can_add_deleted": can_add_deleted,
            "settings": crawler_settings if is_staff else None,
            "downloaders": (
                crawler_settings.provider_context.get_downloaders_name_priority(crawler_settings)
                if is_staff
                else generic_downloaders
            ),
            "generic_downloaders": generic_downloaders,
            "worker_running": initial_snapshot["worker_running"],
            "initial_snapshot": initial_snapshot,
            "initial_snapshot_json": json.dumps(initial_snapshot),
            "selected_task_id": selected_task_id,
            "selected_batch_id": selected_batch_id or "",
            "scope_filter": scope_filter,
        }
    )

    return render(request, "viewer/crawler.html", d)


@login_required
def crawler_status_api(request: HttpRequest) -> JsonResponse:
    """JSON live status snapshot for web/folder crawler task tracking.

    Staff can view all web_crawler and folder_crawler tasks and split batches.
    Collaborators with ``viewer.crawler_adder`` are strictly scoped to their own ``web_crawler`` tasks.
    """
    is_staff = request.user.is_staff
    if not (is_staff or request.user.has_perm("viewer.crawler_adder")):
        return JsonResponse({"error": "Crawler permission required."}, status=403)

    from viewer.services.crawler_tasks import build_crawler_tracker_snapshot

    task_type = request.GET.get("type", "web_crawler").strip().lower()
    if task_type not in ("web_crawler", "folder_crawler"):
        return JsonResponse({"error": "Invalid crawler task type."}, status=400)
    if task_type == "folder_crawler" and not is_staff:
        return JsonResponse({"error": "Staff privileges required."}, status=403)

    raw_task = request.GET.get("task", "").strip()
    selected_task_id = int(raw_task) if raw_task.isdigit() else None
    selected_batch_id = (request.GET.get("batch", "").strip() or None) if is_staff else None
    scope_filter = request.GET.get("scope", "all").strip().lower() if is_staff else "mine"
    if scope_filter not in ("all", "active", "mine"):
        scope_filter = "all"
    max_limit = 100 if is_staff else 50
    default_limit = "25" if is_staff else "20"
    try:
        limit = max(1, min(max_limit, int(request.GET.get("limit", default_limit) or default_limit)))
    except ValueError:
        limit = int(default_limit)

    snapshot = build_crawler_tracker_snapshot(
        task_type=task_type,
        user=request.user,
        scope_user_only=not is_staff,
        scope_filter=scope_filter,
        selected_task_id=selected_task_id,
        selected_batch_id=selected_batch_id,
        limit=limit,
        include_staff_fields=is_staff,
        allow_batches=is_staff and (task_type == "web_crawler"),
    )
    return JsonResponse(snapshot)


@login_required
@require_POST
def crawler_action_api(request: AuthenticatedHttpRequest) -> JsonResponse:
    """Actions on tracked crawler tasks or split batches.

    Staff can cancel or reprioritize any task or split batch.
    Collaborators with ``viewer.crawler_adder`` can only cancel their own active ``web_crawler`` tasks.
    """
    is_staff = request.user.is_staff
    if not (is_staff or request.user.has_perm("viewer.crawler_adder")):
        return JsonResponse({"error": "Crawler permission required."}, status=403)

    from viewer.services.crawler_tasks import validate_priority

    try:
        payload = json.loads(request.body.decode("utf-8")) if request.body else {}
    except (ValueError, UnicodeDecodeError):
        payload = request.POST.dict()

    action = str(payload.get("action", "")).strip()
    if action == "cancel_task":
        raw_id = payload.get("task_id")
        if raw_id is None:
            return JsonResponse({"error": "Valid task_id is required."}, status=400)
        try:
            task_id = int(raw_id)
        except (TypeError, ValueError):
            return JsonResponse({"error": "Valid task_id is required."}, status=400)
        if not is_staff:
            aliases = client.get_task_type_aliases("web_crawler")
            task = TaskQueue.objects.filter(pk=task_id, task_type__in=aliases, user=request.user).first()
            if task is None:
                return JsonResponse({"error": "Task not found."}, status=404)
        cancelled = client.cancel_by_id(task_id)
        if not cancelled:
            return JsonResponse({"success": False, "error": f"Task #{task_id} could not be cancelled."}, status=400)
        logger.info("User %s cancelled crawler task #%d", request.user, task_id)
        return JsonResponse({"success": True, "message": f"Task #{task_id} cancelled."})

    if action in ("cancel_batch", "reprioritize_task", "reprioritize_batch") and not is_staff:
        return JsonResponse({"error": "Staff privileges required."}, status=403)

    if action == "cancel_batch":
        batch_id = str(payload.get("batch_id", "")).strip()
        if not batch_id:
            return JsonResponse({"error": "Valid batch_id is required."}, status=400)
        result = client.cancel_crawl_batch(batch_id, include_processing=True)
        if not result["exists"]:
            return JsonResponse({"error": f"Crawl batch '{batch_id}' not found."}, status=404)
        cancelled_count = int(result["cancelled"])
        if cancelled_count == 0:
            return JsonResponse(
                {"success": False, "error": f"No active blocks to cancel in batch '{batch_id}'."}, status=400
            )
        logger.info("Admin %s cancelled %d block(s) in crawl batch %s", request.user, cancelled_count, batch_id)
        return JsonResponse(
            {"success": True, "message": f"Cancelled {cancelled_count} remaining block(s) in batch {batch_id}."}
        )

    if action == "reprioritize_task":
        raw_id = payload.get("task_id")
        if raw_id is None:
            return JsonResponse({"error": "Valid task_id is required."}, status=400)
        try:
            task_id = int(raw_id)
            priority = validate_priority(payload.get("priority"))
        except (TypeError, ValueError) as exc:
            return JsonResponse({"error": str(exc)}, status=400)
        updated = TaskQueue.objects.filter(pk=task_id, status=TaskQueue.Status.PENDING).update(priority=priority)
        if not updated:
            return JsonResponse(
                {"success": False, "error": f"Task #{task_id} is not pending and cannot be reprioritized."}, status=400
            )
        logger.info("Admin %s reprioritized task #%d to priority %d", request.user, task_id, priority)
        return JsonResponse({"success": True, "message": f"Updated task #{task_id} priority to {priority}."})

    if action == "reprioritize_batch":
        batch_id = str(payload.get("batch_id", "")).strip()
        if not batch_id:
            return JsonResponse({"error": "Valid batch_id is required."}, status=400)
        try:
            priority = validate_priority(payload.get("priority"))
        except ValueError as exc:
            return JsonResponse({"error": str(exc)}, status=400)
        result = client.reprioritize_crawl_batch(batch_id, priority)
        if not result["exists"]:
            return JsonResponse({"error": f"Crawl batch '{batch_id}' not found."}, status=404)
        updated_count = int(result["updated"])
        if updated_count == 0:
            return JsonResponse(
                {"success": False, "error": f"No pending blocks to reprioritize in batch '{batch_id}'."}, status=400
            )
        logger.info("Admin %s reprioritized %d block(s) in batch %s to %d", request.user, updated_count, batch_id, priority)
        return JsonResponse(
            {"success": True, "message": f"Updated priority to {priority} for {updated_count} pending block(s)."}
        )

    return JsonResponse({"error": f"Unknown action '{action}'."}, status=400)


@login_required
def foldercrawler(request: HttpRequest) -> HttpResponse:
    """Folder crawler."""
    if not request.user.is_staff:
        return render_error(request, "You need to be an admin to use the tools.")

    from urllib.parse import urlencode
    from viewer.services.crawler_tasks import build_crawler_tracker_snapshot

    d: dict[str, typing.Any] = {"media_root": os.path.realpath(crawler_settings.MEDIA_ROOT)}
    p = request.POST
    is_ajax = request.headers.get("x-requested-with") == "XMLHttpRequest"

    if p:
        from core.base.crawl_requests import ArgumentParserError, FolderCrawlRequest

        saved_settings = "keep_this_settings" in p
        commands_list: list[str] = []
        seen_commands: set[str] = set()
        matcher_overrides: dict[str, int] = {}
        overrides: dict[str, typing.Any] = {}

        for k, v in p.items():
            if isinstance(v, str):
                if k.startswith("matchers-"):
                    _, matcher = k.split("-", 1)
                    try:
                        matcher_overrides[matcher] = int(v)
                    except (ValueError, TypeError):
                        pass
                elif k == "commands":
                    for item in v.split("\n"):
                        cleaned = item.rstrip("\r").strip()
                        if cleaned and cleaned not in seen_commands:
                            seen_commands.add(cleaned)
                            commands_list.append(cleaned)
                elif k == "internal_matches":
                    overrides["internal_matches_for_non_matches"] = True

        if "reason" in p and p["reason"] != "":
            reason = p["reason"][:200]
            overrides["archive_reason"] = reason
            overrides["gallery_reason"] = reason

        if "source" in p and p["source"] != "":
            overrides["archive_source"] = p["source"][:50]

        if saved_settings:
            for matcher, matcher_priority in matcher_overrides.items():
                crawler_settings.config["matchers"][matcher] = matcher_priority
                crawler_settings.matchers[matcher] = matcher_priority
            crawler_settings.write()
            crawler_settings.load_config_from_file()
        elif matcher_overrides:
            changed_matchers = {
                m: prio for m, prio in matcher_overrides.items() if crawler_settings.matchers.get(m) != prio
            }
            if changed_matchers:
                overrides["matchers"] = changed_matchers

        if not commands_list:
            if saved_settings:
                saved_msg = "Matcher settings saved to settings.yaml."
                if is_ajax:
                    return JsonResponse({"success": True, "saved_settings": True, "task_count": 0, "message": saved_msg})
                messages.info(request, saved_msg)
                return HttpResponseRedirect(reverse("viewer:folder-crawler"))
            err_msg = "Please enter at least one folder or command to crawl."
            if is_ajax:
                return JsonResponse({"success": False, "error": err_msg}, status=400)
            messages.error(request, err_msg, extra_tags="danger")
            return HttpResponseRedirect(reverse("viewer:folder-crawler"))

        try:
            folder_request = FolderCrawlRequest.from_argv(commands_list)
        except ArgumentParserError as exc:
            err_msg = f"Invalid folder crawler command: {exc}"
            if is_ajax:
                return JsonResponse({"success": False, "error": err_msg}, status=400)
            messages.error(request, err_msg, extra_tags="danger")
            return HttpResponseRedirect(reverse("viewer:folder-crawler"))

        queued_task = client.enqueue_folder_crawler(
            folder_request,
            override_options=overrides or None,
            user=request.user,
            reason=p.get("reason", "")[:200],
        )
        queued_pk = getattr(queued_task, "pk", None)
        task_id = queued_pk if isinstance(queued_pk, int) else None
        success_msg = (
            f"Queued folder crawler task #{task_id} for {len(commands_list)} item(s)."
            if task_id is not None
            else "Starting Folder Crawler, check the logs for a report."
        )
        if is_ajax:
            return JsonResponse(
                {
                    "success": True,
                    "message": success_msg,
                    "task_id": task_id,
                    "task_count": 1,
                    "links_count": len(commands_list),
                    "saved_settings": saved_settings,
                }
            )
        messages.success(request, success_msg)
        target_url = reverse("viewer:folder-crawler")
        return HttpResponseRedirect(f"{target_url}?{urlencode({'task': str(task_id)})}" if task_id else target_url)

    raw_task = request.GET.get("task", "").strip()
    selected_task_id = int(raw_task) if raw_task.isdigit() else None
    scope_filter = request.GET.get("scope", "all").strip().lower()
    if scope_filter not in ("all", "active", "mine"):
        scope_filter = "all"

    initial_snapshot = build_crawler_tracker_snapshot(
        task_type="folder_crawler",
        user=request.user,
        scope_user_only=False,
        scope_filter=scope_filter,
        selected_task_id=selected_task_id,
        include_staff_fields=True,
        allow_batches=False,
    )

    d.update(
        {
            "settings": crawler_settings,
            "matchers": crawler_settings.provider_context.get_matchers_name_priority(crawler_settings),
            "worker_running": initial_snapshot["worker_running"],
            "initial_snapshot": initial_snapshot,
            "selected_task_id": selected_task_id,
            "scope_filter": scope_filter,
        }
    )

    return render(request, "viewer/foldercrawler.html", d)


@login_required
def database_maintenance(request: HttpRequest) -> HttpResponse:
    """Database metrics, retention settings, and maintenance trigger dashboard."""
    if not request.user.is_staff:
        return render_error(request, "You need to be an admin to view database maintenance.")

    from viewer.services.retention import (
        get_database_info,
        get_retention_counts,
        validate_prune_request,
    )
    from workers.models import SchedulerState, TaskQueue

    if request.method == "POST":
        action = request.POST.get("action", "prune_background")
        entity = request.POST.get("entity", "all")
        days_str = request.POST.get("days", "").strip()
        dry_run = request.POST.get("dry_run") in ("1", "true", "True", True)
        days = int(days_str) if days_str.isdigit() else None
        wants_json = request.headers.get("x-requested-with") == "XMLHttpRequest" or request.POST.get("json")

        if action != "scheduler_control":
            if not request.user.is_superuser:
                msg = "You need to be a superuser to prune the database."
                messages.error(request, msg, extra_tags="danger")
                if wants_json:
                    return JsonResponse({"success": False, "error": msg}, status=403)
                return HttpResponseRedirect(reverse("viewer:database-maintenance"))
            try:
                validate_prune_request(entity, days)
            except ValueError as e:
                messages.error(request, str(e), extra_tags="danger")
                if wants_json:
                    return JsonResponse({"success": False, "error": str(e)}, status=400)
                return HttpResponseRedirect(reverse("viewer:database-maintenance"))

        if action == "scheduler_control":
            cmd = request.POST.get("command", "")
            timer_str = request.POST.get("timer", "")
            if cmd in ("start", "stop", "force_run", "reload"):
                SchedulerState.request_command("timed_database_pruner", cmd, timer_str)
                messages.success(request, f"Sent '{cmd}' command to Database Pruner scheduler.")
                if wants_json:
                    return JsonResponse({"success": True, "message": f"Command '{cmd}' dispatched."})
            else:
                messages.error(request, f"Unknown scheduler command '{cmd}'.", extra_tags="danger")

        else:
            # Always enqueue database pruning to the background worker (high priority for legacy prune_immediate).
            priority = 5 if action == "prune_immediate" else 10
            try:
                task = client.enqueue(
                    args=[],
                    task_type="database_prune",
                    override_options={
                        "entity": entity,
                        "days": days,
                        "dry_run": dry_run,
                    },
                    user=request.user,
                    reason=f"Database maintenance prune ({entity})",
                    event_action="DATABASE_PRUNE",
                    priority=priority,
                )
                mode_str = " (dry-run)" if dry_run else ""
                msg = (
                    f"Enqueued background task #{task.pk} to prune {entity}{mode_str}. Worker will process it shortly."
                )
                messages.success(request, msg)
                if wants_json:
                    return JsonResponse({"success": True, "task_id": task.pk, "message": msg})
            except Exception:
                logger.exception("Failed to enqueue database pruning task")
                err_msg = "Failed to enqueue database pruning task, see the server logs."
                messages.error(request, err_msg, extra_tags="danger")
                if wants_json:
                    return JsonResponse({"success": False, "error": err_msg}, status=500)

        return HttpResponseRedirect(reverse("viewer:database-maintenance"))

    db_info = get_database_info()
    entity_metrics = get_retention_counts(crawler_settings)
    retention_cfg = getattr(crawler_settings, "retention", None)
    scheduler_state = SchedulerState.objects.filter(name="timed_database_pruner").first()
    recent_tasks = TaskQueue.objects.filter(task_type__in=["database_prune", "prune_database"]).order_by("-created_at")[
        :10
    ]

    total_prunable = sum(m["prunable_count"] for m in entity_metrics)
    total_rows = sum(m["total_count"] for m in entity_metrics)

    d = {
        "db_info": db_info,
        "entities": entity_metrics,
        "retention": retention_cfg,
        "scheduler_state": scheduler_state,
        "recent_tasks": recent_tasks,
        "total_prunable": total_prunable,
        "total_rows": total_rows,
    }

    return render(request, "viewer/database_maintenance.html", d)
