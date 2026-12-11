"""Live tracking and management helpers for web_crawler and folder_crawler TaskQueue runs."""

from __future__ import annotations

from collections import defaultdict
from datetime import timedelta
from typing import Any

import django.utils.timezone as django_tz
from django.utils.dateparse import parse_datetime

from workers import client as worker_client
from workers.crawl_batch import (
    MAX_BATCH_PRIORITY,
    MIN_BATCH_PRIORITY,
    aggregate_tasks_provider_stats,
    enrich_provider_stats,
    extract_crawl_batch_meta,
    summarize_provider_stats,
)
from workers.models import TaskQueue

STATUS_DISPLAY_MAP: dict[str, str] = {
    "pending": "Queued",
    "delayed": "Delayed",
    "processing": "Running",
    "completed": "Completed",
    "failed": "Failed",
    "cancelled": "Cancelled",
    "partial": "Partial",
}

ACTIVE_STATUSES = (TaskQueue.Status.PENDING, TaskQueue.Status.PROCESSING)
FINISHED_STATUSES = (TaskQueue.Status.COMPLETED, TaskQueue.Status.FAILED, TaskQueue.Status.CANCELLED)


def format_timespan(seconds: float | int | None) -> str:
    """Format seconds into a compact human-readable duration."""
    if seconds is None:
        return "-"
    sec = max(0, int(seconds))
    if sec < 60:
        return f"{sec}s"
    minutes, rem_sec = divmod(sec, 60)
    if minutes < 60:
        return f"{minutes}m {rem_sec}s" if rem_sec else f"{minutes}m"
    hours, rem_min = divmod(minutes, 60)
    if hours < 24:
        return f"{hours}h {rem_min}m"
    days, rem_hours = divmod(hours, 24)
    return f"{days}d {rem_hours}h"


def _iso_sort_ts(iso_str: str | None) -> float:
    if not iso_str:
        return 0.0
    try:
        parsed = parse_datetime(iso_str)
        return parsed.timestamp() if parsed is not None else 0.0
    except Exception:
        return 0.0


def _split_args(
    task_args: Any, task_options: Any = None, task_type: str = "web_crawler"
) -> tuple[list[str], list[str]]:
    str_args = [str(a) for a in task_args] if isinstance(task_args, list) else []
    opts = task_options if isinstance(task_options, dict) else {}
    crawl_req = opts.get("crawl_request")
    if isinstance(crawl_req, dict):
        if task_type in ("folder_crawler", "foldercrawler"):
            from core.base.crawl_requests import FolderCrawlRequest

            flags = FolderCrawlRequest.from_payload(crawl_req, folders=str_args).summary_flags()
        else:
            from core.base.crawl_requests import WebCrawlRequest

            flags = WebCrawlRequest.from_payload(crawl_req, urls=str_args).summary_flags()
        return str_args, flags
    flags = [a for a in str_args if a.startswith("-")]
    links = [a for a in str_args if not a.startswith("-")]
    return links, flags


def _serialize_single_task(
    task: TaskQueue,
    now: Any,
    *,
    detailed: bool = False,
    include_staff_fields: bool = False,
    can_reprioritize: bool = False,
) -> dict[str, Any]:
    links, flags = _split_args(task.args, task.options, task.task_type)
    is_active = task.status in ACTIVE_STATUSES
    is_delayed = bool(task.status == TaskQueue.Status.PENDING and task.not_before and task.not_before > now)

    elapsed_sec: float | None = None
    if task.status == TaskQueue.Status.PROCESSING and task.started_at:
        elapsed_sec = max(0.0, round((now - task.started_at).total_seconds(), 1))
    elif task.finished_at and task.started_at:
        elapsed_sec = max(0.0, round((task.finished_at - task.started_at).total_seconds(), 2))
    elif task.status == TaskQueue.Status.PENDING and task.created_at:
        elapsed_sec = max(0.0, round((now - task.created_at).total_seconds(), 0))

    providers_raw = aggregate_tasks_provider_stats([task])
    providers_enriched = {name: enrich_provider_stats(vals) for name, vals in providers_raw.items()}
    totals = summarize_provider_stats(providers_raw) if providers_raw else None

    ahead = worker_client.tasks_ahead(task) if (detailed and task.status == TaskQueue.Status.PENDING) else None
    status_key = "delayed" if is_delayed else task.status

    data: dict[str, Any] = {
        "kind": "task",
        "key": f"task:{task.pk}",
        "task_id": task.pk,
        "batch_id": None,
        "task_type": task.task_type,
        "status": task.status,
        "status_key": status_key,
        "status_display": STATUS_DISPLAY_MAP.get(status_key, task.get_status_display()),
        "is_active": is_active,
        "is_finished": not is_active,
        "is_delayed": is_delayed,
        "not_before": task.not_before.isoformat() if task.not_before else None,
        "ahead": ahead,
        "priority": task.priority,
        "user": task.user.username if task.user else "System",
        "reason": task.reason or "",
        "event_action": task.event_action or "",
        "total_links": len(links),
        "args_count": len(links) + len(flags),
        "args_preview": links[: (100 if detailed else 3)],
        "flags": flags[:20],
        "created_at": task.created_at.isoformat() if task.created_at else None,
        "started_at": task.started_at.isoformat() if task.started_at else None,
        "finished_at": task.finished_at.isoformat() if task.finished_at else None,
        "elapsed_seconds": elapsed_sec,
        "elapsed_formatted": format_timespan(elapsed_sec),
        "error_message": task.error_message or "",
        "has_traceback": bool(task.traceback) if include_staff_fields else False,
        "traceback": (task.traceback or "") if (detailed and include_staff_fields) else "",
        "worker_pid": task.worker_pid if include_staff_fields else None,
        "totals": totals,
        "providers": providers_enriched if detailed else {},
        "can_cancel": is_active,
        "can_reprioritize": bool(can_reprioritize and task.status == TaskQueue.Status.PENDING),
    }
    return data


def _serialize_batch(
    batch_id: str,
    tasks: list[TaskQueue],
    now: Any,
    *,
    detailed: bool = False,
    include_staff_fields: bool = False,
    can_reprioritize: bool = False,
) -> dict[str, Any]:
    def _block_sort_key(t: TaskQueue) -> tuple[int, int]:
        m = extract_crawl_batch_meta(t.options)
        raw_idx = m.get("index") if m else None
        try:
            idx_val = int(raw_idx) if raw_idx is not None else t.pk
        except (TypeError, ValueError):
            idx_val = t.pk
        return (idx_val, t.pk)

    ordered = sorted(tasks, key=_block_sort_key)

    completed_blocks = 0
    processing_blocks = 0
    pending_blocks = 0
    failed_blocks = 0
    cancelled_blocks = 0
    total_blocks = len(ordered)
    total_links = 0
    counted_links = 0
    pending_priorities: set[int] = set()
    all_priorities: set[int] = set()
    username = "System"
    reason = ""
    earliest_created = None
    earliest_started = None
    latest_finished = None
    preview_links: list[str] = []
    blocks_list: list[dict[str, Any]] = []

    for pos, task in enumerate(ordered, start=1):
        meta = extract_crawl_batch_meta(task.options) or {}
        meta_total = int(meta.get("total") or 0)
        if meta_total > total_blocks:
            total_blocks = meta_total
        meta_links = int(meta.get("total_links") or 0)
        if meta_links > total_links:
            total_links = meta_links

        raw_index = meta.get("index")
        try:
            block_index = int(raw_index) if raw_index is not None else pos
        except (TypeError, ValueError):
            block_index = pos

        if task.user and username == "System":
            username = task.user.username
        if task.reason and not reason:
            reason = task.reason

        all_priorities.add(task.priority)
        if task.status == TaskQueue.Status.COMPLETED:
            completed_blocks += 1
        elif task.status == TaskQueue.Status.PROCESSING:
            processing_blocks += 1
        elif task.status == TaskQueue.Status.PENDING:
            pending_blocks += 1
            pending_priorities.add(task.priority)
        elif task.status == TaskQueue.Status.FAILED:
            failed_blocks += 1
        elif task.status == TaskQueue.Status.CANCELLED:
            cancelled_blocks += 1

        if task.created_at and (earliest_created is None or task.created_at < earliest_created):
            earliest_created = task.created_at
        if task.started_at and (earliest_started is None or task.started_at < earliest_started):
            earliest_started = task.started_at
        if task.finished_at and (latest_finished is None or task.finished_at > latest_finished):
            latest_finished = task.finished_at

        links, flags = _split_args(task.args, task.options, task.task_type)
        counted_links += len(links)
        if len(preview_links) < (100 if detailed else 3):
            remaining_preview = (100 if detailed else 3) - len(preview_links)
            preview_links.extend(links[:remaining_preview])

        if detailed:
            elapsed_sec: float | None = None
            if task.status == TaskQueue.Status.PROCESSING and task.started_at:
                elapsed_sec = max(0.0, round((now - task.started_at).total_seconds(), 1))
            elif task.finished_at and task.started_at:
                elapsed_sec = max(0.0, round((task.finished_at - task.started_at).total_seconds(), 2))
            elif task.status == TaskQueue.Status.PENDING and task.created_at:
                elapsed_sec = max(0.0, round((now - task.created_at).total_seconds(), 0))
            is_delayed = bool(task.status == TaskQueue.Status.PENDING and task.not_before and task.not_before > now)
            blocks_list.append(
                {
                    "id": task.pk,
                    "index": block_index,
                    "total": total_blocks,
                    "status": task.status,
                    "status_display": STATUS_DISPLAY_MAP.get(
                        "delayed" if is_delayed else task.status, task.get_status_display()
                    ),
                    "is_delayed": is_delayed,
                    "priority": task.priority,
                    "links_count": len(links),
                    "args_preview": links[:5],
                    "flags": flags[:10],
                    "worker_pid": task.worker_pid if include_staff_fields else None,
                    "elapsed_formatted": format_timespan(elapsed_sec),
                    "error_message": task.error_message or "",
                    "has_traceback": bool(task.traceback) if include_staff_fields else False,
                    "traceback": (task.traceback or "") if include_staff_fields else "",
                }
            )

    for blk in blocks_list:
        blk["total"] = total_blocks

    if total_links == 0:
        total_links = counted_links

    remaining_blocks = pending_blocks + processing_blocks
    done_blocks = completed_blocks + failed_blocks + cancelled_blocks
    is_active = remaining_blocks > 0

    if processing_blocks > 0:
        batch_status = "processing"
    elif pending_blocks > 0:
        batch_status = "pending"
    elif completed_blocks > 0 and failed_blocks == 0 and cancelled_blocks == 0:
        batch_status = "completed"
    elif failed_blocks > 0 and completed_blocks == 0 and cancelled_blocks == 0:
        batch_status = "failed"
    elif cancelled_blocks > 0 and completed_blocks == 0 and failed_blocks == 0:
        batch_status = "cancelled"
    else:
        batch_status = "partial"

    progress_percent = round((completed_blocks / total_blocks) * 100.0, 1) if total_blocks > 0 else 0.0
    done_percent = round((done_blocks / total_blocks) * 100.0, 1) if total_blocks > 0 else 0.0

    providers_raw = aggregate_tasks_provider_stats(ordered)
    providers_enriched = {name: enrich_provider_stats(vals) for name, vals in providers_raw.items()}
    totals = summarize_provider_stats(providers_raw) if providers_raw else None

    effective_priorities = sorted(pending_priorities) or sorted(all_priorities)
    effective_priority = effective_priorities[0] if effective_priorities else 10

    batch_elapsed: float | None = None
    if earliest_started is not None:
        end_dt = latest_finished if (not is_active and latest_finished is not None) else now
        batch_elapsed = max(0.0, round((end_dt - earliest_started).total_seconds(), 1))
    elif earliest_created is not None:
        batch_elapsed = max(0.0, round((now - earliest_created).total_seconds(), 0))

    return {
        "kind": "batch",
        "key": f"batch:{batch_id}",
        "task_id": None,
        "batch_id": batch_id,
        "task_type": "web_crawler",
        "status": batch_status,
        "status_key": batch_status,
        "status_display": STATUS_DISPLAY_MAP.get(batch_status, batch_status.capitalize()),
        "is_active": is_active,
        "is_finished": not is_active,
        "total_blocks": total_blocks,
        "completed_blocks": completed_blocks,
        "processing_blocks": processing_blocks,
        "pending_blocks": pending_blocks,
        "failed_blocks": failed_blocks,
        "cancelled_blocks": cancelled_blocks,
        "done_blocks": done_blocks,
        "remaining_blocks": remaining_blocks,
        "progress_percent": progress_percent,
        "done_percent": done_percent,
        "total_links": total_links,
        "args_preview": preview_links,
        "priority": effective_priority,
        "priorities": effective_priorities,
        "user": username,
        "reason": reason,
        "created_at": earliest_created.isoformat() if earliest_created else None,
        "started_at": earliest_started.isoformat() if earliest_started else None,
        "finished_at": (latest_finished.isoformat() if (not is_active and latest_finished) else None),
        "elapsed_seconds": batch_elapsed,
        "elapsed_formatted": format_timespan(batch_elapsed),
        "totals": totals,
        "providers": providers_enriched if detailed else {},
        "blocks": blocks_list,
        "can_cancel": is_active,
        "can_reprioritize": bool(can_reprioritize and pending_blocks > 0),
    }


def _item_sort_key(item: dict[str, Any]) -> tuple[int, int, int, float]:
    if item["is_active"]:
        state_rank = 0 if item["status"] == "processing" else 1
        return (0, state_rank, int(item.get("priority", 10)), -_iso_sort_ts(item.get("created_at")))
    ts = item.get("finished_at") or item.get("created_at")
    return (1, 0, 0, -_iso_sort_ts(ts))


def build_crawler_tracker_snapshot(
    *,
    task_type: str = "web_crawler",
    user: Any = None,
    scope_user_only: bool = False,
    scope_filter: str = "all",
    selected_task_id: int | None = None,
    selected_batch_id: str | None = None,
    limit: int = 25,
    include_staff_fields: bool = False,
    allow_batches: bool = True,
) -> dict[str, Any]:
    """Build a JSON-ready live tracking snapshot for web_crawler or folder_crawler tasks."""
    now = django_tz.now()
    last_24h = now - timedelta(hours=24)
    aliases = worker_client.get_task_type_aliases(task_type)

    base_qs = TaskQueue.objects.filter(task_type__in=aliases)
    if scope_user_only:
        if user is not None and getattr(user, "is_authenticated", False):
            base_qs = base_qs.filter(user=user)
        else:
            base_qs = base_qs.none()

    # Summary KPIs over the full (scoped) queue
    pending_tasks_count = base_qs.filter(status=TaskQueue.Status.PENDING).count()
    processing_tasks_count = base_qs.filter(status=TaskQueue.Status.PROCESSING).count()
    completed_24h = base_qs.filter(status=TaskQueue.Status.COMPLETED, finished_at__gte=last_24h).count()
    failed_24h = base_qs.filter(status=TaskQueue.Status.FAILED, finished_at__gte=last_24h).count()

    # Filtered queryset for the items table
    filtered_qs = base_qs
    if not scope_user_only and scope_filter == "mine" and user is not None and getattr(user, "is_authenticated", False):
        filtered_qs = filtered_qs.filter(user=user)

    active_qs = filtered_qs.filter(status__in=ACTIVE_STATUSES).select_related("user").order_by("priority", "created_at", "id")
    active_tasks = list(active_qs[:100])

    recent_tasks: list[TaskQueue] = []
    if scope_filter != "active":
        recent_qs = (
            filtered_qs.filter(status__in=FINISHED_STATUSES)
            .select_related("user")
            .order_by("-finished_at", "-id")[: max(limit * 2, 40)]
        )
        recent_tasks = list(recent_qs)

    batch_ids: list[str] = []
    seen_batches: set[str] = set()
    single_tasks: list[TaskQueue] = []

    for task in active_tasks + recent_tasks:
        meta = extract_crawl_batch_meta(task.options) if allow_batches else None
        if meta:
            bid = str(meta["id"])
            if bid not in seen_batches:
                seen_batches.add(bid)
                batch_ids.append(bid)
        else:
            single_tasks.append(task)

    # Fetch full block sets for discovered batches so counts and stats are accurate
    grouped_batches: dict[str, list[TaskQueue]] = defaultdict(list)
    if allow_batches and batch_ids:
        for bt in (
            filtered_qs.filter(options__crawl_batch__id__in=batch_ids)
            .select_related("user")
            .order_by("created_at", "id")
        ):
            meta = extract_crawl_batch_meta(bt.options)
            if meta:
                grouped_batches[str(meta["id"])].append(bt)

    items: list[dict[str, Any]] = []
    active_batches_count = 0
    for bid, btasks in grouped_batches.items():
        if not btasks:
            continue
        serialized_batch = _serialize_batch(
            bid,
            btasks,
            now,
            detailed=False,
            include_staff_fields=include_staff_fields,
            can_reprioritize=include_staff_fields,
        )
        if serialized_batch["is_active"]:
            active_batches_count += 1
        if scope_filter == "active" and not serialized_batch["is_active"]:
            continue
        items.append(serialized_batch)

    for task in single_tasks:
        items.append(
            _serialize_single_task(
                task,
                now,
                detailed=False,
                include_staff_fields=include_staff_fields,
                can_reprioritize=include_staff_fields,
            )
        )

    items.sort(key=_item_sort_key)
    items = items[:limit]

    # Resolve selected item with full details
    selected: dict[str, Any] | None = None
    if allow_batches and selected_batch_id:
        sel_btasks = list(
            base_qs.filter(options__crawl_batch__id=selected_batch_id)
            .select_related("user")
            .order_by("created_at", "id")
        )
        if sel_btasks:
            selected = _serialize_batch(
                selected_batch_id,
                sel_btasks,
                now,
                detailed=True,
                include_staff_fields=include_staff_fields,
                can_reprioritize=include_staff_fields,
            )
    elif selected_task_id is not None:
        sel_task = base_qs.select_related("user").filter(pk=selected_task_id).first()
        if sel_task is not None:
            meta = extract_crawl_batch_meta(sel_task.options) if allow_batches else None
            if meta:
                bid = str(meta["id"])
                sel_btasks = list(
                    base_qs.filter(options__crawl_batch__id=bid).select_related("user").order_by("created_at", "id")
                )
                if sel_btasks:
                    selected = _serialize_batch(
                        bid,
                        sel_btasks,
                        now,
                        detailed=True,
                        include_staff_fields=include_staff_fields,
                        can_reprioritize=include_staff_fields,
                    )
            else:
                selected = _serialize_single_task(
                    sel_task,
                    now,
                    detailed=True,
                    include_staff_fields=include_staff_fields,
                    can_reprioritize=include_staff_fields,
                )

    if selected is None and items:
        first = items[0]
        if first["kind"] == "batch" and first["batch_id"]:
            btasks = grouped_batches.get(first["batch_id"], [])
            if btasks:
                selected = _serialize_batch(
                    first["batch_id"],
                    btasks,
                    now,
                    detailed=True,
                    include_staff_fields=include_staff_fields,
                    can_reprioritize=include_staff_fields,
                )
        elif first["kind"] == "task" and first["task_id"]:
            sel_task = next((t for t in single_tasks if t.pk == first["task_id"]), None)
            if sel_task is not None:
                selected = _serialize_single_task(
                    sel_task,
                    now,
                    detailed=True,
                    include_staff_fields=include_staff_fields,
                    can_reprioritize=include_staff_fields,
                )

    return {
        "worker_running": worker_client.is_worker_running(),
        "summary": {
            "pending_tasks": pending_tasks_count,
            "processing_tasks": processing_tasks_count,
            "active_tasks": pending_tasks_count + processing_tasks_count,
            "active_batches": active_batches_count,
            "completed_24h": completed_24h,
            "failed_24h": failed_24h,
        },
        "selected": selected,
        "items": items,
    }


def validate_priority(raw_priority: Any) -> int:
    if isinstance(raw_priority, (bool, float)) or raw_priority is None or str(raw_priority).strip() == "":
        raise ValueError(f"Priority must be an integer between {MIN_BATCH_PRIORITY} and {MAX_BATCH_PRIORITY}.")
    try:
        priority = int(raw_priority)
    except (TypeError, ValueError) as exc:
        raise ValueError(
            f"Priority must be an integer between {MIN_BATCH_PRIORITY} and {MAX_BATCH_PRIORITY}."
        ) from exc
    if not (MIN_BATCH_PRIORITY <= priority <= MAX_BATCH_PRIORITY):
        raise ValueError(f"Priority must be an integer between {MIN_BATCH_PRIORITY} and {MAX_BATCH_PRIORITY}.")
    return priority
