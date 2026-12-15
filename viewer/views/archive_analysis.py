"""Archive quality / bloat / upscale analysis: run external analyzers in background workers and review results."""

import json
import logging
import typing
from urllib.parse import urlencode

from django.conf import settings
from django.contrib import messages
from django.contrib.admin.views.decorators import staff_member_required
from django.core.paginator import EmptyPage, InvalidPage, Paginator
from django.db.models import Count, Prefetch, QuerySet, Sum
from django.http import Http404, HttpRequest, HttpResponse, HttpResponseRedirect, JsonResponse
from django.shortcuts import render
from django.urls import reverse

from viewer.models import Archive, ArchiveAnalysisResult, ArchiveAnalysisRun, ArchiveRecreation, SavedFilterPreset
from viewer.services.archive_analysis import (
    TASK_TYPE,
    apply_marks_for_results,
    create_analysis_run,
    get_analysis_settings,
)
from viewer.services.archive_file_check import MAX_ARCHIVE_IDS, normalize_folder, parse_archive_ids
from viewer.services.archive_recreation import enqueue_recreation, get_recreation_settings, known_actions
from viewer.services.archive_selection import can_use_archive_picker, clean_filter
from viewer.services.filter_presets import (
    can_use_preset,
    describe_preset_filter,
    filter_params_for_background_job,
    get_usable_preset,
    visible_presets,
)
from workers import client

logger = logging.getLogger(__name__)

# Result actions that recreate the archives, and their recreation mode.
RECREATE_ACTIONS = {
    "recreate_review": ArchiveRecreation.Mode.REVIEW,
    "recreate_replace": ArchiveRecreation.Mode.REPLACE,
    "recreate_in_place": ArchiveRecreation.Mode.IN_PLACE,
}

RESULTS_PER_PAGE = 50
RECENT_RUNS = 15

SORT_OPTIONS: dict[str, tuple[str, tuple[str, ...]]] = {
    "savings": ("Reclaimable bytes ↓", ("-estimated_savings_bytes", "-severity", "-archive_id")),
    "savings_pct": ("Savings % ↓", ("-estimated_savings_pct", "-estimated_savings_bytes", "-archive_id")),
    "severity": ("Severity ↓", ("-severity", "-estimated_savings_bytes", "-archive_id")),
    "size": ("Current size ↓", ("-current_size", "-estimated_savings_bytes", "-archive_id")),
    "archive": ("Archive ID ↓", ("-archive_id",)),
}


def _redirect_to(run: ArchiveAnalysisRun | None, extra: dict[str, str] | None = None) -> HttpResponseRedirect:
    params: dict[str, str] = {}
    if run is not None:
        params["run"] = str(run.pk)
    params.update(extra or {})
    url = reverse("viewer:archive-analysis")
    return HttpResponseRedirect(f"{url}?{urlencode(params)}" if params else url)


def _get_run(value: str | None) -> ArchiveAnalysisRun | None:
    if value and value.isdigit():
        run = ArchiveAnalysisRun.objects.select_related("task", "user", "filter_preset").filter(pk=int(value)).first()
        if run is None:
            raise Http404("Archive analysis run not found.")
        return run
    return ArchiveAnalysisRun.objects.select_related("task", "user", "filter_preset").first()


def _result_filters(params: typing.Mapping[str, str]) -> dict[str, str]:
    filters: dict[str, str] = {}
    if params.get("category", "") in ArchiveAnalysisResult.Category.values:
        filters["category"] = params["category"]
    rec = (params.get("rec", "") or "").strip()
    if rec:
        filters["recommended_action"] = rec[:60]
    sort = (params.get("sort", "") or "").strip()
    if sort in SORT_OPTIONS:
        filters["sort"] = sort
    return filters


def _filtered_results(run: ArchiveAnalysisRun, filters: dict[str, str]) -> QuerySet[ArchiveAnalysisResult]:
    qs = run.results.select_related("archive", "archive__gallery").prefetch_related(
        Prefetch(
            "recreations",
            queryset=ArchiveRecreation.objects.select_related("archive").order_by("-created_at", "-pk"),
            to_attr="recreation_list",
        )
    )
    if "category" in filters:
        qs = qs.filter(category=filters["category"])
    if "recommended_action" in filters:
        qs = qs.filter(recommended_action=filters["recommended_action"])
    order_by = SORT_OPTIONS.get(filters.get("sort", "savings"), SORT_OPTIONS["savings"])[1]
    return qs.order_by(*order_by)


def _parse_archive_selection(request: HttpRequest) -> tuple[str, list[int], dict[str, str]]:
    p = request.POST
    raw = p.get("archive_selection", "").strip()
    if not raw:
        archive_ids = parse_archive_ids(p.get("archive_ids", ""))
        if not archive_ids:
            raise ValueError("Select at least one archive.")
        return ArchiveAnalysisRun.Scope.ARCHIVES, archive_ids, {}
    try:
        selection = json.loads(raw)
    except ValueError:
        raise ValueError("Invalid archive selection.")
    if not isinstance(selection, dict):
        raise ValueError("Invalid archive selection.")
    if selection.get("mode") == "filter":
        filter_params = selection.get("filter")
        if not isinstance(filter_params, dict):
            raise ValueError("Invalid archive filter.")
        if not can_use_archive_picker(request.user):
            raise ValueError("You can't select archives by filter.")
        return ArchiveAnalysisRun.Scope.FILTER, [], clean_filter(filter_params, request.user)
    ids = selection.get("ids")
    if not isinstance(ids, list):
        raise ValueError("Invalid archive selection.")
    archive_ids = list(dict.fromkeys(int(x) for x in ids if isinstance(x, int) or (isinstance(x, str) and x.isdigit())))
    if not archive_ids:
        raise ValueError("Select at least one archive.")
    if len(archive_ids) > MAX_ARCHIVE_IDS:
        raise ValueError(f"Too many archives selected (max {MAX_ARCHIVE_IDS}), select them with a filter instead.")
    return ArchiveAnalysisRun.Scope.ARCHIVES, archive_ids, {}


def _prefill_archive_ids(value: str) -> list[int]:
    try:
        return parse_archive_ids(value)[:1000]
    except ValueError:
        return []


def _queue_run(request: HttpRequest, **kwargs: typing.Any) -> HttpResponse:
    try:
        run = create_analysis_run(user=request.user, **kwargs)
    except ValueError as e:
        messages.error(request, f"Could not start the analysis: {e}", extra_tags="danger")
        return _redirect_to(None)
    messages.success(request, f"Queued archive analysis #{run.pk} ({run.display_tool_name}, task #{run.task_id}).")
    logger.info("User %s queued archive analysis #%d (%s): %s", request.user, run.pk, run.tool_key, run.scope_description)
    return _redirect_to(run)


def _start_run(request: HttpRequest) -> HttpResponse:
    p = request.POST
    analysis_cfg = get_analysis_settings()
    tool_key = (p.get("tool_key", "") or "").strip() or analysis_cfg.resolve_default_tool_key()
    scope = p.get("scope", ArchiveAnalysisRun.Scope.ALL)
    archive_ids: list[int] = []
    folders: list[str] = []
    filter_params: dict[str, str] = {}
    filter_preset: SavedFilterPreset | None = None
    try:
        if not tool_key:
            raise ValueError("No archive analysis tool is enabled in settings.")
        if scope == "preset":
            preset = get_usable_preset(p.get("preset_id"), request.user, SavedFilterPreset.Target.ARCHIVE)
            if preset is None:
                raise ValueError("Select a valid saved filter preset.")
            raw_filter = filter_params_for_background_job(preset)
            filter_params = clean_filter(raw_filter, request.user)
            scope = ArchiveAnalysisRun.Scope.FILTER
            filter_preset = preset
        elif scope == ArchiveAnalysisRun.Scope.ARCHIVES:
            scope, archive_ids, filter_params = _parse_archive_selection(request)
        elif scope == ArchiveAnalysisRun.Scope.FOLDERS:
            raw = [line for line in p.get("folders", "").splitlines() if line.strip()]
            folders = list(dict.fromkeys(normalize_folder(f, settings.MEDIA_ROOT) for f in raw))
            if not folders:
                raise ValueError("Select at least one folder.")
        elif scope != ArchiveAnalysisRun.Scope.ALL:
            raise ValueError(f"Unknown scope '{scope}'.")
    except ValueError as e:
        messages.error(request, f"Could not start the analysis: {e}", extra_tags="danger")
        return _redirect_to(None)
    return _queue_run(
        request,
        tool_key=tool_key,
        scope=scope,
        archive_ids=archive_ids,
        folders=folders,
        filter_params=filter_params,
        filter_preset=filter_preset,
        include_binned=p.get("include_binned") in ("1", "on", "true"),
        write_marks=p.get("write_marks") in ("1", "on", "true"),
    )


def _rerun(request: HttpRequest, run: ArchiveAnalysisRun) -> HttpResponse:
    filter_params: dict[str, str] = {}
    filter_preset: SavedFilterPreset | None = None
    if run.scope == ArchiveAnalysisRun.Scope.FILTER:
        try:
            if run.filter_preset is not None and can_use_preset(run.filter_preset, request.user):
                filter_preset = run.filter_preset
                filter_params = clean_filter(filter_params_for_background_job(filter_preset), request.user)
            else:
                filter_params = clean_filter(run.filter_params or {}, request.user)
        except ValueError as e:
            messages.error(request, f"Could not re-run the analysis: {e}", extra_tags="danger")
            return _redirect_to(run)
    return _queue_run(
        request,
        tool_key=run.tool_key,
        scope=run.scope,
        archive_ids=list(run.archive_ids or []),
        folders=list(run.folders or []),
        filter_params=filter_params,
        filter_preset=filter_preset,
        include_binned=run.include_binned,
        write_marks=run.write_marks,
    )


def _result_action(request: HttpRequest, run: ArchiveAnalysisRun) -> HttpResponse:
    p = request.POST
    action = p.get("result_action", "")
    filters = _result_filters(p)
    redirect_extra = {
        k: v
        for k, v in (
            ("category", filters.get("category", "")),
            ("rec", filters.get("recommended_action", "")),
            ("sort", filters.get("sort", "")),
        )
        if v
    }
    if p.get("apply_to_all_filtered") in ("1", "on", "true"):
        results = _filtered_results(run, filters)
    else:
        selected = [int(v) for v in p.getlist("result") if v.isdigit()]
        results = run.results.filter(pk__in=selected)

    archive_ids = list(results.values_list("archive_id", flat=True))
    if not archive_ids:
        messages.warning(request, "No results selected.")
        return _redirect_to(run, redirect_extra)

    if action == "write_marks":
        tool = get_analysis_settings().get_tool(run.tool_key)
        default_reason = tool.default_mark_reason if tool is not None else "bloated_archive"
        written = apply_marks_for_results(results, default_reason=default_reason)
        if written:
            messages.success(request, f"Wrote/updated system marks for {written} archive(s).")
        else:
            messages.warning(request, "No flagged non-error results in selection to mark.")
    elif action == "reanalyze":
        try:
            new_run = create_analysis_run(
                tool_key=run.tool_key,
                scope=ArchiveAnalysisRun.Scope.ARCHIVES,
                archive_ids=archive_ids,
                write_marks=run.write_marks,
                user=request.user,
            )
            messages.success(request, f"Queued archive analysis #{new_run.pk} for {len(archive_ids)} archive(s).")
            return _redirect_to(new_run)
        except ValueError as e:
            messages.error(request, f"Could not re-analyze: {e}", extra_tags="danger")
    elif action in RECREATE_ACTIONS:
        result_ids = dict(
            results.exclude(category=ArchiveAnalysisResult.Category.ERROR).values_list("archive_id", "pk")
        )
        if not result_ids:
            messages.warning(request, "No flagged non-error results in selection to recreate.")
            return _redirect_to(run, redirect_extra)
        try:
            task = enqueue_recreation(
                list(result_ids),
                mode=RECREATE_ACTIONS[action],
                action=(p.get("recreate_action", "") or "").strip()[:60],
                result_ids=result_ids,
                user=request.user,
                reason=f"Recreate archives from analysis #{run.pk}",
            )
        except ValueError as e:
            messages.error(request, f"Could not recreate: {e}", extra_tags="danger")
            return _redirect_to(run, redirect_extra)
        mode = {
            "recreate_review": "for review",
            "recreate_replace": "replacing the originals",
            "recreate_in_place": "replacing their files in place",
        }[action]
        messages.success(
            request, f"Queued recreating {len(result_ids)} archive(s), {mode} (task #{task.pk}). See archive recreations."
        )
    elif action == "dismiss":
        dismissed, _ = results.delete()
        messages.success(request, f"Dismissed {dismissed} result(s).")
    else:
        messages.error(request, f"Unknown action '{action}'.", extra_tags="danger")
    return _redirect_to(run, redirect_extra)


@staff_member_required(login_url="viewer:login")
def archive_analysis(request: HttpRequest) -> HttpResponse:
    """Start external archive bloat/upscale analysis runs and review structured findings."""
    if request.method == "POST":
        action = request.POST.get("action", "")
        if action == "start":
            return _start_run(request)
        run = _get_run(request.POST.get("run"))
        if run is None:
            return _redirect_to(None)
        if action == "cancel":
            if run.task_id and client.cancel_by_id(run.task_id):
                messages.success(request, f"Cancelling archive analysis #{run.pk}.")
            elif not run.is_finished:
                run.status = ArchiveAnalysisRun.Status.CANCELLED
                run.save(update_fields=["status", "updated_at"])
                messages.success(request, f"Archive analysis #{run.pk} cancelled.")
            else:
                messages.warning(request, f"Archive analysis #{run.pk} already finished.")
            run.refresh_from_db()
            run.sync_with_task()
            return _redirect_to(run)
        if action == "rerun":
            return _rerun(request, run)
        if action == "delete_run":
            if not run.is_finished:
                messages.error(request, "Cancel the analysis before deleting it.", extra_tags="danger")
                return _redirect_to(run)
            pk = run.pk
            run.delete()
            messages.success(request, f"Deleted archive analysis #{pk} and its results.")
            return _redirect_to(None)
        if action == "results":
            return _result_action(request, run)
        messages.error(request, f"Unknown action '{action}'.", extra_tags="danger")
        return _redirect_to(run)

    run = _get_run(request.GET.get("run"))
    if run is not None:
        run.sync_with_task()

    filters = _result_filters(request.GET)
    results_page = None
    category_counts: dict[str, tuple[int, int]] = {}
    rec_choices: list[tuple[str, int, int]] = []
    filtered_savings_bytes = 0
    if run is not None:
        filtered_qs = _filtered_results(run, filters)
        filtered_savings_bytes = (
            filtered_qs.aggregate(total=Sum("estimated_savings_bytes"))["total"] or 0
        )
        paginator = Paginator(filtered_qs, RESULTS_PER_PAGE)
        try:
            page = int(request.GET.get("page", "1"))
        except ValueError:
            page = 1
        try:
            results_page = paginator.page(page)
        except (InvalidPage, EmptyPage):
            results_page = paginator.page(paginator.num_pages)

        for row in run.results.values("category").annotate(c=Count("id"), sav=Sum("estimated_savings_bytes")):
            category_counts[row["category"]] = (row["c"], row["sav"] or 0)

        for rec_row in (
            run.results.exclude(recommended_action="")
            .values("recommended_action")
            .annotate(c=Count("id"), sav=Sum("estimated_savings_bytes"))
            .order_by("-sav", "-c")
        ):
            rec_choices.append((rec_row["recommended_action"], rec_row["c"], rec_row["sav"] or 0))

    active_sort = filters.get("sort", "savings")
    query_params: dict[str, str] = {}
    if run is not None:
        query_params["run"] = str(run.pk)
    if "category" in filters:
        query_params["category"] = filters["category"]
    if "recommended_action" in filters:
        query_params["rec"] = filters["recommended_action"]
    if active_sort != "savings":
        query_params["sort"] = active_sort

    d: dict[str, typing.Any] = {
        "run": run,
        "results": results_page,
        "category": filters.get("category", ""),
        "rec": filters.get("recommended_action", ""),
        "sort": active_sort,
        "sort_options": [(key, label) for key, (label, _) in SORT_OPTIONS.items()],
        "page_query": urlencode(query_params),
        "filtered_savings_bytes": filtered_savings_bytes,
        "category_choices": [
            (value, label, category_counts[value][0], category_counts[value][1])
            for value, label in ArchiveAnalysisResult.Category.choices
            if value in category_counts
        ],
        "rec_choices": rec_choices,
    }

    recreation_cfg = get_recreation_settings()
    d["recreation_enabled"] = bool(recreation_cfg.enabled_tools())
    d["recreation_actions"] = known_actions(recreation_cfg)
    d["recreation_review_default"] = recreation_cfg.review_by_default

    if request.GET.get("partial") == "results":
        return render(request, "viewer/include/archive_analysis_results.html", d)

    recent_runs = list(ArchiveAnalysisRun.objects.select_related("task", "user", "filter_preset")[:RECENT_RUNS])
    for recent in recent_runs:
        recent.sync_with_task()

    analysis_cfg = get_analysis_settings()
    enabled_tools = [
        {
            "key": key,
            "name": tool.get_label(key),
            "description": tool.description,
            "default_mark_reason": tool.default_mark_reason,
            "timeout": tool.timeout,
        }
        for key, tool in analysis_cfg.enabled_tools().items()
    ]
    default_tool_key = analysis_cfg.resolve_default_tool_key()

    collection = Archive.objects.filter(file_deleted=False, binned=False).aggregate(
        count=Count("id"), size=Sum("filesize")
    )
    archive_presets = [
        {
            "id": preset.pk,
            "name": preset.name,
            "slug": preset.slug,
            "description": preset.description,
            "filter_description": describe_preset_filter(preset.target, filter_params_for_background_job(preset)),
        }
        for preset in visible_presets(request.user, SavedFilterPreset.Target.ARCHIVE)
    ]
    prefill_preset = get_usable_preset(request.GET.get("preset"), request.user, SavedFilterPreset.Target.ARCHIVE)
    d.update(
        {
            "recent_runs": recent_runs,
            "enabled_tools": enabled_tools,
            "default_tool_key": default_tool_key,
            "analysis_enabled": analysis_cfg.enable,
            "collection_count": collection["count"] or 0,
            "collection_size": collection["size"] or 0,
            "media_root": settings.MEDIA_ROOT,
            "worker_running": client.is_worker_running(),
            "prefill_archive_ids": _prefill_archive_ids(request.GET.get("archives", "")),
            "archive_presets": archive_presets,
            "prefill_preset": prefill_preset,
            "queued_ahead": (
                client.queue_size(TASK_TYPE) if run is not None and run.status == "queued" else 0
            ),
        }
    )
    return render(request, "viewer/archive_analysis.html", d)


@staff_member_required(login_url="viewer:login")
def archive_analysis_status_api(request: HttpRequest, pk: int) -> JsonResponse:
    run = ArchiveAnalysisRun.objects.select_related("task", "user", "filter_preset").filter(pk=pk).first()
    if run is None:
        return JsonResponse({"error": "Not found"}, status=404)
    run.sync_with_task()
    data = run.progress_dict()
    data["worker_running"] = client.is_worker_running()
    return JsonResponse(data)
