"""Review archive recreations: accept or reject the archives recreated for review, retry skipped or failed ones, and
see what ingestion optimized (viewer.services.archive_recreation)."""

import logging
import typing
from urllib.parse import urlencode

from django.contrib import messages
from django.contrib.admin.views.decorators import staff_member_required
from django.core.paginator import EmptyPage, InvalidPage, Paginator
from django.db.models import Count, QuerySet, Sum
from django.http import HttpRequest, HttpResponse, HttpResponseRedirect
from django.shortcuts import render
from django.urls import reverse

from viewer.models import ArchiveRecreation

if typing.TYPE_CHECKING:
    from django.contrib.auth.models import User
from viewer.services.archive_recreation import (
    accept_recreation,
    enqueue_recreation,
    get_recreation_settings,
    known_actions,
    reject_recreation,
)

logger = logging.getLogger(__name__)

# Actions that recreate skipped or failed recreations again, and their recreation mode.
RETRY_ACTIONS = {
    "retry_review": ArchiveRecreation.Mode.REVIEW,
    "retry_replace": ArchiveRecreation.Mode.REPLACE,
    "retry_in_place": ArchiveRecreation.Mode.IN_PLACE,
}

PER_PAGE = 50


def _filters(params: typing.Mapping[str, str]) -> dict[str, str]:
    filters: dict[str, str] = {}
    if params.get("status", "") in ArchiveRecreation.Status.values:
        filters["status"] = params["status"]
    if params.get("mode", "") in ArchiveRecreation.Mode.values:
        filters["mode"] = params["mode"]
    action = (params.get("rec_action", "") or "").strip()[:60]
    if action:
        filters["action"] = action
    return filters


def _filtered(filters: dict[str, str]) -> QuerySet[ArchiveRecreation]:
    return (
        ArchiveRecreation.objects.filter(**filters)
        .select_related("archive", "original_archive", "user", "analysis_result", "analysis_result__run")
        .order_by("-created_at", "-pk")
    )


def _redirect(filters: dict[str, str]) -> HttpResponseRedirect:
    params = {("rec_action" if k == "action" else k): v for k, v in filters.items()}
    url = reverse("viewer:archive-recreations")
    return HttpResponseRedirect(f"{url}?{urlencode(params)}" if params else url)


def _post(request: HttpRequest) -> HttpResponse:
    p = request.POST
    filters = _filters(p)
    action = p.get("recreation_action", "")
    if p.get("apply_to_all_filtered") in ("1", "on", "true"):
        recreations = _filtered(filters)
    else:
        selected = [int(v) for v in p.getlist("recreation") if v.isdigit()]
        recreations = _filtered({}).filter(pk__in=selected)
    if not recreations.exists():
        messages.warning(request, "No recreations selected.")
        return _redirect(filters)

    if action in ("accept", "reject"):
        done = 0
        problems: list[str] = []
        user = typing.cast("User", request.user)
        for recreation in recreations.filter(status=ArchiveRecreation.Status.REVIEW):
            error = (accept_recreation if action == "accept" else reject_recreation)(recreation, user=user)
            if error:
                problems.append(error)
            else:
                done += 1
        verb = "Accepted" if action == "accept" else "Rejected"
        if done:
            messages.success(request, f"{verb} {done} recreated archive(s).")
            logger.info("User %s: %s %d recreated archive(s)", request.user, verb.lower(), done)
        if problems:
            messages.error(request, "; ".join(problems[:5]), extra_tags="danger")
        if not done and not problems:
            messages.warning(request, "None of the selected recreations is waiting for review.")
    elif action in RETRY_ACTIONS:
        retry = recreations.filter(
            status__in=(ArchiveRecreation.Status.SKIPPED, ArchiveRecreation.Status.FAILED),
            original_archive__isnull=False,
        )
        recreation_ids: dict[int, int] = {}
        for recreation in retry.order_by("pk"):
            assert recreation.original_archive_id is not None
            recreation_ids[recreation.original_archive_id] = recreation.pk
        if not recreation_ids:
            messages.warning(request, "Only skipped or failed recreations can be retried.")
            return _redirect(filters)
        try:
            task = enqueue_recreation(
                list(recreation_ids),
                mode=RETRY_ACTIONS[action],
                action=(p.get("retry_action", "") or "").strip()[:60],
                recreation_ids=recreation_ids,
                user=request.user,
            )
        except ValueError as e:
            messages.error(request, f"Could not recreate: {e}", extra_tags="danger")
            return _redirect(filters)
        messages.success(request, f"Queued recreating {len(recreation_ids)} archive(s) (task #{task.pk}).")
    elif action == "delete":
        deleted, _ = recreations.exclude(status=ArchiveRecreation.Status.REVIEW).delete()
        messages.success(request, f"Deleted {deleted} record(s). Archives waiting for review are kept.")
    else:
        messages.error(request, f"Unknown action '{action}'.", extra_tags="danger")
    return _redirect(filters)


@staff_member_required(login_url="viewer:login")
def archive_recreations(request: HttpRequest) -> HttpResponse:
    if request.method == "POST":
        return _post(request)

    filters = _filters(request.GET)
    qs = _filtered(filters)
    paginator = Paginator(qs, PER_PAGE)
    try:
        page = paginator.page(int(request.GET.get("page", "1") or 1))
    except (ValueError, InvalidPage, EmptyPage):
        page = paginator.page(paginator.num_pages)

    status_counts = {row["status"]: row["c"] for row in ArchiveRecreation.objects.values("status").annotate(c=Count("id"))}
    applied = ArchiveRecreation.objects.filter(status__in=ArchiveRecreation.APPLIED_STATUSES).exclude(after_size=None)
    totals = applied.aggregate(before=Sum("before_size"), after=Sum("after_size"))
    cfg = get_recreation_settings()
    query = {("rec_action" if k == "action" else k): v for k, v in filters.items()}
    d = {
        "results": page,
        "filters": filters,
        "page_query": urlencode(query),
        "status_choices": [
            (value, label, status_counts.get(value, 0)) for value, label in ArchiveRecreation.Status.choices
        ],
        "mode_choices": ArchiveRecreation.Mode.choices,
        "total_count": sum(status_counts.values()),
        "saved_bytes": (totals["before"] or 0) - (totals["after"] or 0),
        "recreation_enabled": bool(cfg.enabled_tools()),
        "ingest_enabled": cfg.enable and cfg.ingest.enable,
        "ingest_actions": cfg.ingest.actions,
        "recreation_actions": known_actions(cfg),
    }
    return render(request, "viewer/archive_recreations.html", d)
