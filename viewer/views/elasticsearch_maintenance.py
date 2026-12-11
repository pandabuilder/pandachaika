"""Elasticsearch Maintenance page: index health and the push_to_index operations, run in the background workers."""

import logging

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.http import HttpRequest, HttpResponse
from django.shortcuts import render
from django.urls import reverse
import django.utils.timezone as django_tz
from django.views.decorators.http import require_POST

from core.base.types import DataDict
from viewer.services import elasticsearch_maintenance as es_maintenance
from viewer.utils.task_actions import task_action_response
from viewer.views.head import render_error
from workers import client
from workers.models import TaskQueue

logger = logging.getLogger(__name__)

crawler_settings = settings.CRAWLER_SETTINGS

RECENT_TASKS_LIMIT = 10
TASKS_TEMPLATE = "viewer/include/es_maintenance_tasks.html"


def _task_operations(task: TaskQueue) -> list[str]:
    options = task.options if isinstance(task.options, dict) else {}
    return [op for op in options.get("es_operations") or [] if op in es_maintenance.OPERATION_ORDER]


def _task_row(task: TaskQueue) -> DataDict:
    operations = _task_operations(task)
    result = task.result if isinstance(task.result, dict) else {}
    current = result.get("current") if task.status == TaskQueue.Status.PROCESSING else None
    percent = None
    if current and current.get("total"):
        percent = min(100, round(100 * current.get("done", 0) / current["total"]))
    end = task.finished_at or (django_tz.now() if task.started_at else None)
    seconds = (end - task.started_at).total_seconds() if task.started_at and end else None
    options = task.options if isinstance(task.options, dict) else {}
    return {
        "task": task,
        "description": es_maintenance.describe_operations(operations) if operations else task.reason,
        "operations": [es_maintenance.operation_label(op) for op in operations],
        "bulk_size": options.get("es_bulk_size") if any(op.startswith("push_") for op in operations) else None,
        "steps": result.get("steps") or [],
        "current": current,
        "percent": percent,
        "done_steps": len(result.get("steps") or []),
        "total_steps": len(operations),
        "seconds": seconds,
    }


def tasks_context() -> DataDict:
    tasks = list(
        TaskQueue.objects.filter(task_type=es_maintenance.TASK_TYPE)
        .select_related("user")
        .order_by("-created_at", "-id")[:RECENT_TASKS_LIMIT]
    )
    rows = [_task_row(task) for task in tasks]
    return {
        "task_rows": rows,
        "tasks_active": any(
            row["task"].status in (TaskQueue.Status.PENDING, TaskQueue.Status.PROCESSING) for row in rows
        ),
    }


def _active_tasks_by_index() -> dict[str, TaskQueue]:
    """The queued or running maintenance task touching each index (the running one first)."""
    found: dict[str, TaskQueue] = {}
    active = TaskQueue.objects.filter(
        task_type=es_maintenance.TASK_TYPE,
        status__in=[TaskQueue.Status.PENDING, TaskQueue.Status.PROCESSING],
    ).order_by("created_at", "id")
    for task in active:
        for op in _task_operations(task):
            key = op.partition("_")[2]
            current = found.get(key)
            if current is None or (
                current.status != TaskQueue.Status.PROCESSING and task.status == TaskQueue.Status.PROCESSING
            ):
                found[key] = task
    return found


@login_required
def elasticsearch_maintenance(request: HttpRequest) -> HttpResponse:
    """Cluster and index health, with the actions that recreate and fill each index."""
    if not request.user.is_staff:
        return render_error(request, "You need to be an admin to view Elasticsearch maintenance.")

    if request.GET.get("fragment") == "tasks":
        return render(request, TASKS_TEMPLATE, tasks_context())

    overview = es_maintenance.get_overview()
    active_by_index = _active_tasks_by_index()
    for row in overview["indices"]:
        row["active_task"] = active_by_index.get(row["key"])

    context: DataDict = {
        "overview": overview,
        "rebuild_all_task": next(
            (
                task
                for task in active_by_index.values()
                if set(_task_operations(task)) == set(es_maintenance.OPERATION_ORDER)
            ),
            None,
        ),
        "default_bulk_size": es_maintenance.DEFAULT_BULK_SIZE,
        "max_bulk_size": es_maintenance.MAX_BULK_SIZE,
        "worker_running": client.is_worker_running(),
        **tasks_context(),
    }
    return render(request, "viewer/elasticsearch_maintenance.html", context)


@login_required
@require_POST
def elasticsearch_maintenance_run(request: HttpRequest) -> HttpResponse:
    """Queue the selected operations (``preset``, or a list of ``operations``) as one worker task."""
    if not request.user.is_staff:
        return render_error(request, "You need to be an admin to run Elasticsearch maintenance.")

    target_url = reverse("viewer:elasticsearch-maintenance")
    if not es_maintenance.is_configured():
        return task_action_response(
            request,
            None,
            target_url,
            "Elasticsearch isn't enabled: set elasticsearch.enable (or enable_match / enable_content) and restart.",
            messages.ERROR,
        )
    preset = request.POST.get("preset", "").strip()
    try:
        operations = es_maintenance.normalize_operations(
            es_maintenance.operations_for_preset(preset) if preset else request.POST.getlist("operations")
        )
    except ValueError as e:
        return task_action_response(request, None, target_url, str(e), messages.ERROR)

    bulk_size = es_maintenance.parse_bulk_size(request.POST.get("bulk_size"))
    description = es_maintenance.describe_operations(operations)
    try:
        task = client.enqueue(
            args=[],
            task_type=es_maintenance.TASK_TYPE,
            override_options=crawler_settings,
            user=request.user,
            reason=description,
            event_action="ELASTICSEARCH_MAINTENANCE",
            extra_options={"es_operations": operations, "es_bulk_size": bulk_size},
        )
    except Exception:
        logger.exception("Failed to enqueue the Elasticsearch maintenance task")
        return task_action_response(
            request, None, target_url, "Failed to queue the task, see the server logs.", messages.ERROR
        )
    return task_action_response(request, task, target_url, "Queued task #{}: {}.".format(task.pk, description))
