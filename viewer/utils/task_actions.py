"""Background task actions that the page follows by polling, without a full reload.

An action view enqueues a worker task and answers an HTMX request with the task status fragment
(``viewer/include/task_status.html``) instead of a redirect. While the task is pending or processing, the fragment
asks the task status endpoint for a new copy of itself after a short delay, so the button shows the progress and
``js/task_actions.js`` reloads the page once the task is done. Requests without HTMX keep the old behavior (a flash
message and a redirect back).
"""

from typing import Any

from django.contrib import messages
from django.http import HttpRequest, HttpResponse, HttpResponseRedirect
from django.shortcuts import render
from django.urls import reverse
import django.utils.timezone as django_tz

from workers import client
from workers.models import TaskQueue
from workers.result_summary import summarize_task

TASK_STATUS_TEMPLATE = "viewer/include/task_status.html"
VALID_VARIANTS = ("button", "block")

# Labels shown while a task runs and once it finishes, keyed by task_type (any alias of the queue works).
TASK_LABELS: dict[str, tuple[str, str]] = {
    "extract_worker": ("Extracting", "Extracted"),
    "reduce_worker": ("Reducing", "Reduced"),
    "publish_worker": ("Publishing", "Published"),
    "contextual_extractor_worker": ("Extracting context", "Context extracted"),
    "fileinfo_worker": ("Recalculating", "Recalculated"),
    "thumbnails_worker": ("Generating thumbnails", "Thumbnails generated"),
    "gallery_thumbnail_worker": ("Refetching thumbnail", "Thumbnail refetched"),
    "calculate_sha1_worker": ("Calculating SHA1", "SHA1 calculated"),
    "fill_image_data_worker": ("Filling image data", "Image data filled"),
    "flatten_nested_worker": ("Flattening nested zips", "Nested zips flattened"),
    "recreate_archive_worker": ("Recreating", "Recreated"),
    "archive_ingest_optimize": ("Optimizing", "Optimized"),
    "fix_page_order_worker": ("Fixing page order", "Page order fixed"),
    "zip_members_backfill_worker": ("Storing zip entries", "Zip entries stored"),
    "image_sizes_backfill_worker": ("Storing image sizes", "Image sizes stored"),
    "mark_similar_worker": ("Marking similar", "Similar marked"),
    "convert_archive_worker": ("Converting", "Converted"),
    "clone_archive_worker": ("Cloning", "Cloned"),
    "split_archive_worker": ("Splitting", "Split"),
    "match_unmatched_worker": ("Matching", "Matched"),
    "web_search_worker": ("Searching wanted", "Wanted search done"),
    "wanted_local_search_worker": ("Matching wanted", "Wanted matched"),
    "auto_wanted_worker": ("Running auto wanted", "Auto wanted done"),
    "gallery_updater": ("Updating metadata", "Metadata updated"),
    "folder_crawler": ("Rematching", "Rematched"),
    "delete_archive_worker": ("Deleting", "Deleted"),
    "web_crawler": ("Downloading", "Downloaded"),
    "cold_storage_offload_worker": ("Offloading", "Offloaded"),
    "cold_storage_restore_worker": ("Restoring", "Restored"),
    "archive_batch_worker": ("Updating archives", "Archives updated"),
    "gallery_batch_worker": ("Updating galleries", "Galleries updated"),
    "reconcile_downloads_worker": ("Reconciling downloads", "Downloads reconciled"),
    "media_cleanup_worker": ("Cleaning folders", "Folders cleaned"),
    "update_provider_wanted_worker": ("Creating wanted galleries", "Wanted galleries created"),
    "send_email_worker": ("Sending emails", "Emails sent"),
    "database_prune": ("Pruning database", "Database pruned"),
    "elasticsearch_maintenance": ("Updating index", "Index updated"),
    "web_match_worker": ("Web matching", "Web match done"),
}


def task_labels(task_type: str, task: TaskQueue | None = None) -> tuple[str, str]:
    aliases = client.get_task_type_aliases(task_type)
    if "web_crawler" in aliases and task is not None:
        opts = task.options if isinstance(task.options, dict) else {}
        raw_crawl_req = opts.get("crawl_request")
        crawl_req: dict[str, Any] = raw_crawl_req if isinstance(raw_crawl_req, dict) else {}
        args = task.args if isinstance(task.args, list) else []
        if crawl_req.get("retry_failed") or "--retry-failed" in args:
            return ("Retrying failed", "Failed retried")
        if crawl_req.get("update_newer_than") or "-unt" in args:
            return ("Updating galleries", "Galleries updated")
        if crawl_req.get("update_missing_thumbnails") is not None or "-umt" in args:
            return ("Updating thumbnails", "Thumbnails updated")
    if task_type == "elasticsearch_maintenance" and task is not None and isinstance(task.options, dict):
        verbs = {str(op).partition("_")[0] for op in task.options.get("es_operations") or []}
        if verbs == {"recreate", "push"}:
            return ("Rebuilding index", "Index rebuilt")
        if verbs == {"recreate"}:
            return ("Recreating index", "Index recreated")
        if verbs == {"push"}:
            return ("Pushing to index", "Index updated")
    for alias in aliases:
        if alias in TASK_LABELS:
            return TASK_LABELS[alias]
    readable = task_type.replace("_", " ").capitalize()
    return readable, f"{readable} done"


def normalize_variant(variant: str | None) -> str:
    if variant in VALID_VARIANTS:
        return variant
    return "button"


def request_variant(request: HttpRequest, variant: str | None = None) -> str:
    if variant is not None:
        return normalize_variant(variant)
    raw = (
        request.GET.get("variant")
        or request.POST.get("_task_variant")
        or request.headers.get("X-Task-Status-Variant")
    )
    return normalize_variant(raw)


def is_htmx(request: HttpRequest) -> bool:
    return request.headers.get("HX-Request") == "true"


def htmx_redirect(url: str) -> HttpResponse:
    """Make HTMX navigate the whole page to ``url``, so flash messages show on that page.

    A plain redirect would be followed by the XMLHttpRequest itself, which renders (and consumes) the messages in a
    page that is never shown.
    """
    response = HttpResponse(status=200)
    response["HX-Redirect"] = url
    return response


def poll_delay_ms(task: TaskQueue) -> int:
    """Milliseconds until the next status poll: quick at first, slower for tasks that wait or run for long."""
    now = django_tz.now()
    if task.status == TaskQueue.Status.PENDING and task.not_before and task.not_before > now:
        return 15000
    since = task.started_at or task.created_at
    elapsed = (now - since).total_seconds() if since else 0.0
    if elapsed < 30:
        return 1500
    if elapsed < 300:
        return 3000
    return 10000


def task_status_context(task: TaskQueue | None, variant: str = "button") -> dict[str, Any]:
    resolved_variant = normalize_variant(variant)
    if task is None:
        return {"task": None, "state": "missing", "active": False, "variant": resolved_variant}
    running_label, done_label = task_labels(task.task_type, task=task)
    active = task.status in (TaskQueue.Status.PENDING, TaskQueue.Status.PROCESSING)
    status_url = reverse("viewer:task-status", args=[task.pk])
    if resolved_variant != "button":
        status_url = f"{status_url}?variant={resolved_variant}"
    context: dict[str, Any] = {
        "task": task,
        "state": task.status,
        "active": active,
        "label": running_label,
        "done_label": done_label,
        "status_url": status_url,
        "variant": resolved_variant,
    }
    summary = summarize_task(task)
    if summary is not None:
        context["summary"] = summary
    if active:
        context["poll_delay_ms"] = poll_delay_ms(task)
        context["worker_running"] = client.is_worker_running()
        if task.status == TaskQueue.Status.PENDING:
            context["ahead"] = client.tasks_ahead(task)
            if task.not_before and task.not_before > django_tz.now():
                context["not_before"] = task.not_before
    return context


def render_task_status(request: HttpRequest, task: TaskQueue | None, variant: str | None = None) -> HttpResponse:
    return render(request, TASK_STATUS_TEMPLATE, task_status_context(task, variant=request_variant(request, variant)))


def task_action_response(
    request: HttpRequest,
    task: TaskQueue | None,
    target_url: str,
    message: str,
    level: int = messages.SUCCESS,
    variant: str | None = None,
) -> HttpResponse:
    """Answer an action that queued (or found already queued) a task.

    HTMX requests get the polling status fragment, others get ``message`` and a redirect to ``target_url``.
    """
    if task is not None and is_htmx(request):
        return render_task_status(request, task, variant=variant)
    extra_tags = "danger" if level == messages.ERROR else ""
    messages.add_message(request, level, message, extra_tags=extra_tags)
    if is_htmx(request):
        return htmx_redirect(target_url)
    return HttpResponseRedirect(target_url)


def can_view_task_user(user: Any, task: TaskQueue) -> bool:
    return bool(
        user is not None
        and getattr(user, "is_authenticated", False)
        and (user.is_staff or (task.user_id is not None and task.user_id == user.pk))
    )


def can_view_task(request: HttpRequest, task: TaskQueue) -> bool:
    return can_view_task_user(request.user, task)


def task_batch_status_summary(task_ids: list[int], user: Any) -> dict[str, Any]:
    """Summarize the live status of a batch of queued tasks (for Archive Manager and bulk actions)."""
    unique_ids = list(dict.fromkeys(task_ids))
    tasks_by_id = {t.pk: t for t in TaskQueue.objects.filter(pk__in=unique_ids)}

    counts = {
        "pending": 0,
        "processing": 0,
        "completed": 0,
        "failed": 0,
        "cancelled": 0,
        "missing": 0,
    }
    items: list[dict[str, Any]] = []
    active_delays: list[int] = []

    for tid in unique_ids:
        task = tasks_by_id.get(tid)
        if task is None or not can_view_task_user(user, task):
            counts["missing"] += 1
            items.append(
                {
                    "id": tid,
                    "task_type": "",
                    "status": "missing",
                    "label": "Task",
                    "done_label": "Done",
                    "error_message": "",
                }
            )
            continue

        running_label, done_label = task_labels(task.task_type, task=task)
        state = task.status
        if state in counts:
            counts[state] += 1
        if state in (TaskQueue.Status.PENDING, TaskQueue.Status.PROCESSING):
            active_delays.append(poll_delay_ms(task))
        item = {
            "id": task.pk,
            "task_type": task.task_type,
            "status": state,
            "label": running_label,
            "done_label": done_label,
            "error_message": task.error_message or "",
        }
        summary = summarize_task(task)
        if summary is not None:
            item["summary"] = summary.as_dict()
        items.append(item)

    active = (counts["pending"] + counts["processing"]) > 0
    done = counts["completed"] + counts["failed"] + counts["cancelled"] + counts["missing"]
    return {
        "total": len(unique_ids),
        "pending": counts["pending"],
        "processing": counts["processing"],
        "completed": counts["completed"],
        "failed": counts["failed"],
        "cancelled": counts["cancelled"],
        "missing": counts["missing"],
        "done": done,
        "active": active,
        "worker_running": client.is_worker_running() if active else True,
        "poll_delay_ms": min(active_delays) if active_delays else 0,
        "tasks": items,
    }

