"""Shared admin tools registry powering both HTML/HTMX ``/tools/`` and JSON ``/tools-api/``."""

from __future__ import annotations

import json
import logging
import os
import signal
import socket
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any

import django.utils.timezone as django_tz
import yaml
from django.conf import settings
from django.contrib import messages
from django.http import HttpRequest, HttpResponse, HttpResponseRedirect
from django.shortcuts import render
from django.urls import reverse
from django.utils.dateparse import parse_date

from core.base.crawl_requests import WebCrawlRequest
from core.base.setup_utilities import get_thread_status_bool
from core.workers.archive_work import ArchiveWorker
from viewer.models import Archive, ArchiveMatches, WantedGallery
from viewer.utils.general import get_safe_referer, safe_redirect_back
from viewer.utils.task_actions import task_action_response
from viewer.utils.webserver import WebServerRestartError, restart_web_server
from viewer.views.head import render_error
from workers import client
from workers.models import SchedulerState, TaskQueue, WorkerProcess

crawler_settings = settings.CRAWLER_SETTINGS
logger = logging.getLogger(__name__)


def _find_yaml_node_mark(root_node: Any, loc: tuple[str | int, ...]) -> tuple[int, int]:
    """Locate the starting line and column (0-indexed) of a field path in a PyYAML AST node."""
    if not root_node:
        return (0, 0)
    curr = root_node
    target_node = root_node
    for part in loc:
        if isinstance(curr, yaml.MappingNode):
            found = False
            for k_node, v_node in curr.value:
                if k_node.value == str(part):
                    target_node = k_node
                    curr = v_node
                    found = True
                    break
            if not found:
                break
        elif isinstance(curr, yaml.SequenceNode):
            try:
                idx = int(part)
                if 0 <= idx < len(curr.value):
                    curr = curr.value[idx]
                    target_node = curr
                else:
                    break
            except (ValueError, IndexError):
                break
        else:
            break
    if target_node and hasattr(target_node, "start_mark"):
        return (target_node.start_mark.line, target_node.start_mark.column)
    return (0, 0)


def validate_yaml_settings(settings_text: str) -> dict[str, Any]:
    """Validate settings YAML text against PandaGalleryConfig."""
    from pydantic import ValidationError
    from core.base.config_models import PandaGalleryConfig

    if not settings_text.strip():
        return {
            "valid": True,
            "annotations": [],
            "errors": [],
            "message": "Configuration is empty (defaults will be used)",
        }

    try:
        parsed_data = yaml.safe_load(settings_text)
        node_tree = yaml.compose(settings_text)
    except yaml.MarkedYAMLError as exc:
        line = exc.problem_mark.line if exc.problem_mark else 0
        col = exc.problem_mark.column if exc.problem_mark else 0
        msg = f"YAML Syntax Error: {exc.problem or exc}"
        return {
            "valid": False,
            "annotations": [{"row": line, "column": col, "text": msg, "type": "error"}],
            "errors": [{"loc": "syntax", "msg": msg, "row": line, "col": col}],
            "message": msg,
        }
    except yaml.YAMLError as exc:
        msg = f"YAML Error: {exc}"
        return {
            "valid": False,
            "annotations": [{"row": 0, "column": 0, "text": msg, "type": "error"}],
            "errors": [{"loc": "syntax", "msg": msg, "row": 0, "col": 0}],
            "message": msg,
        }

    if parsed_data is None:
        return {
            "valid": True,
            "annotations": [],
            "errors": [],
            "message": "Configuration is empty (defaults will be used)",
        }

    if not isinstance(parsed_data, dict):
        msg = "Configuration root must be a YAML mapping/dictionary"
        return {
            "valid": False,
            "annotations": [{"row": 0, "column": 0, "text": msg, "type": "error"}],
            "errors": [{"loc": "root", "msg": msg, "row": 0, "col": 0}],
            "message": msg,
        }

    try:
        PandaGalleryConfig.model_validate(parsed_data)
    except ValidationError as val_err:
        annotations = []
        errors = []
        for err in val_err.errors():
            loc_tuple = err["loc"]
            line, col = _find_yaml_node_mark(node_tree, loc_tuple)
            loc_str = " -> ".join(str(p) for p in loc_tuple)
            err_msg = f"{loc_str}: {err['msg']}"
            annotations.append({"row": line, "column": col, "text": err_msg, "type": "error"})
            errors.append({"loc": loc_str, "msg": err["msg"], "row": line, "col": col})
        return {
            "valid": False,
            "annotations": annotations,
            "errors": errors,
            "message": f"Validation failed with {len(errors)} error(s)",
        }

    return {
        "valid": True,
        "annotations": [],
        "errors": [],
        "message": "Configuration schema is valid",
    }


@dataclass
class ToolResult:
    """Normalized outcome returned by an admin tool handler for both HTML/HTMX and JSON API dispatchers."""

    task: TaskQueue | None = None
    message: str | None = None
    api_message: str | None = None
    error: str | None = None
    level: int = messages.SUCCESS
    api_status: int = 200
    extra_json: dict[str, Any] = field(default_factory=dict)
    json_payload: dict[str, Any] | None = None
    raw_response: HttpResponse | None = None
    is_task_action: bool = False
    render_error_on_fail: bool = False
    api_omit_message: bool = False
    api_missing_params: bool = False


@dataclass(frozen=True)
class AdminTool:
    """Declarative descriptor for one admin tool entry."""

    name: str
    handler: Callable[[HttpRequest], ToolResult]
    surfaces: frozenset[str] = frozenset({"view", "api"})
    methods: frozenset[str] = frozenset({"POST"})
    superuser_only: bool = False
    superuser_error: str = "You need to be a superuser to perform this action."


def _archive_worker() -> ArchiveWorker:
    return crawler_settings.workers.archive_worker or ArchiveWorker(crawler_settings)


def _request_params(request: HttpRequest) -> Any:
    return request.POST if request.POST else request.GET


def _handle_reconcile_downloads(request: HttpRequest) -> ToolResult:
    active_task = client.get_active_task_by_type("reconcile_downloads_worker")
    if active_task is not None:
        return ToolResult(
            task=active_task,
            error="Reconcile downloads worker is already running.",
            level=messages.ERROR,
            is_task_action=True,
        )
    task = client.enqueue(
        args=[],
        task_type="reconcile_downloads_worker",
        override_options=crawler_settings,
        user=request.user,
        event_action="RECONCILE_DOWNLOADS",
    )
    return ToolResult(
        task=task,
        message="Queued download reconciliation.",
        api_message="Reconcile downloads worker started in background.",
        extra_json={"task_id": task.pk},
        is_task_action=True,
    )


def _handle_cleanup_media_dirs(request: HttpRequest) -> ToolResult:
    active_task = client.get_active_task_by_type("media_cleanup_worker")
    if active_task is not None:
        return ToolResult(
            task=active_task,
            error="Media folder cleanup is already running.",
            level=messages.ERROR,
            is_task_action=True,
        )
    task = client.enqueue(
        args=[],
        task_type="media_cleanup_worker",
        override_options=crawler_settings,
        user=request.user,
        event_action="CLEANUP_MEDIA_DIRS",
    )
    return ToolResult(
        task=task,
        message="Queued media folder cleanup.",
        api_message="Media folder cleanup started in background.",
        extra_json={"task_id": task.pk},
        is_task_action=True,
    )


def _handle_backfill_zip_members(request: HttpRequest) -> ToolResult:
    active_task = client.get_active_task_by_type("zip_members_backfill_worker")
    if active_task is not None:
        return ToolResult(
            task=active_task,
            error="Storing the zip entry of pages is already running.",
            level=messages.ERROR,
            is_task_action=True,
        )
    task = client.enqueue(
        args=[],
        task_type="zip_members_backfill_worker",
        override_options=crawler_settings,
        user=request.user,
        event_action="BACKFILL_ZIP_MEMBERS",
    )
    return ToolResult(
        task=task,
        message="Queued storing the zip entry of pages.",
        api_message="Storing the zip entry of pages started in background.",
        extra_json={"task_id": task.pk},
        is_task_action=True,
    )


def _handle_backfill_image_sizes(request: HttpRequest) -> ToolResult:
    active_task = client.get_active_task_by_type("image_sizes_backfill_worker")
    if active_task is not None:
        return ToolResult(
            task=active_task,
            error="Storing missing image sizes is already running.",
            level=messages.ERROR,
            is_task_action=True,
        )
    task = client.enqueue(
        args=[],
        task_type="image_sizes_backfill_worker",
        override_options=crawler_settings,
        user=request.user,
        event_action="BACKFILL_IMAGE_SIZES",
    )
    return ToolResult(
        task=task,
        message="Queued storing missing image sizes.",
        api_message="Storing missing image sizes started in background.",
        extra_json={"task_id": task.pk},
        is_task_action=True,
    )


def _handle_retry_failed(request: HttpRequest) -> ToolResult:
    task = client.enqueue_web_crawler(WebCrawlRequest(retry_failed=True), user=request.user)
    return ToolResult(
        task=task,
        message="Queued retry of failed downloads.",
        api_omit_message=True,
        is_task_action=True,
    )


def _handle_update_newer_than(request: HttpRequest) -> ToolResult:
    p = _request_params(request)
    if not p or "newer_than" not in p:
        return ToolResult(
            error="Please enter a date.",
            level=messages.ERROR,
            is_task_action=True,
            api_missing_params=True,
        )
    newer_than_date = p["newer_than"]
    try:
        if parse_date(newer_than_date) is None:
            return ToolResult(
                error="Invalid date format.",
                level=messages.ERROR,
                api_status=401,
                is_task_action=True,
            )
    except ValueError:
        return ToolResult(
            error="Invalid date.",
            level=messages.ERROR,
            api_status=401,
            is_task_action=True,
        )
    task = client.enqueue_web_crawler(
        WebCrawlRequest(update_newer_than=newer_than_date),
        user=request.user,
    )
    return ToolResult(
        task=task,
        message="Updating galleries posted after " + newer_than_date,
        api_omit_message=True,
        is_task_action=True,
    )


def _handle_update_missing_thumbnails(request: HttpRequest) -> ToolResult:
    p = _request_params(request)
    if not p or "limit_number" not in p:
        return ToolResult(
            error="Invalid limit.",
            level=messages.ERROR,
            is_task_action=True,
            api_missing_params=True,
        )
    try:
        limit_number = int(p["limit_number"])
    except ValueError:
        return ToolResult(
            error="Invalid limit.",
            level=messages.ERROR,
            api_status=401,
            is_task_action=True,
        )
    provider = p.get("provider", "")
    task = client.enqueue_web_crawler(
        WebCrawlRequest(
            update_missing_thumbnails=limit_number,
            include_providers=[provider] if provider else [],
        ),
        user=request.user,
    )
    return ToolResult(
        task=task,
        message="Updating galleries missing thumbnails, limiting to older {}".format(limit_number),
        api_omit_message=True,
        is_task_action=True,
    )


def _handle_generate_missing_thumbs(request: HttpRequest) -> ToolResult:
    active_task = client.get_active_task_by_type("thumbnails_worker")
    if active_task is not None:
        return ToolResult(
            task=active_task,
            error="Thumbnails worker is already running.",
            level=messages.ERROR,
            is_task_action=True,
        )
    archive_pks = list(Archive.objects.filter_by_missing_thumbnails().values_list("pk", flat=True))
    if not archive_pks:
        return ToolResult(
            message="No archives missing thumbnails found.",
            level=messages.INFO,
            is_task_action=True,
        )
    logger.info("Generating thumbs for %d archives missing thumbnails", len(archive_pks))
    task = _archive_worker().regenerate_all_thumbs(archives=archive_pks, user=request.user)
    return ToolResult(
        task=task,
        message=f"Thumbnails worker started in background for {len(archive_pks)} archives.",
        is_task_action=True,
    )


def _handle_calculate_missing_info(request: HttpRequest) -> ToolResult:
    active_task = client.get_active_task_by_type("fileinfo_worker")
    if active_task is not None:
        return ToolResult(
            task=active_task,
            error="File info worker is already running.",
            level=messages.ERROR,
            is_task_action=True,
        )
    archive_pks = list(Archive.objects.filter_by_missing_file_info().values_list("pk", flat=True))
    if not archive_pks:
        return ToolResult(
            message="No archives with missing file info found.",
            api_message="No archives missing file info found.",
            level=messages.INFO,
            is_task_action=True,
        )
    logger.info("Calculating file info for %d archives missing info", len(archive_pks))
    task = _archive_worker().recalc_all_file_info(archives=archive_pks, user=request.user)
    return ToolResult(
        task=task,
        message=f"File info worker started in background for {len(archive_pks)} archives.",
        is_task_action=True,
    )


def _handle_recalc_all_file_info(request: HttpRequest) -> ToolResult:
    active_task = client.get_active_task_by_type("fileinfo_worker")
    if active_task is not None:
        return ToolResult(
            task=active_task,
            error="File info worker is already running.",
            level=messages.ERROR,
            is_task_action=True,
        )
    logger.info("Recalculating file info for all archives")
    task = _archive_worker().recalc_all_file_info(user=request.user)
    return ToolResult(
        task=task,
        message="File info worker started in background.",
        is_task_action=True,
    )


def _handle_set_all_hidden_as_public(request: HttpRequest) -> ToolResult:
    active_task = client.get_active_task_by_type("publish_worker")
    if active_task is not None:
        return ToolResult(
            task=active_task,
            error="Publish worker is already running.",
            level=messages.ERROR,
            is_task_action=True,
        )
    archive_pks = list(Archive.objects.filter(gallery__hidden=True).values_list("pk", flat=True))
    if not archive_pks:
        return ToolResult(
            message="No archives with hidden galleries found.",
            api_message="No archives of hidden galleries found.",
            level=messages.INFO,
            is_task_action=True,
        )
    logger.info("Publishing %d archives with hidden galleries", len(archive_pks))
    task = _archive_worker().publish_archives(archives=archive_pks, user=request.user)
    return ToolResult(
        task=task,
        message=f"Publish worker started in background for {len(archive_pks)} archives.",
        is_task_action=True,
    )


def _handle_regenerate_wide_thumbs(request: HttpRequest) -> ToolResult:
    active_task = client.get_active_task_by_type("thumbnails_worker")
    if active_task is not None:
        return ToolResult(
            task=active_task,
            error="Thumbnails worker is already running.",
            level=messages.ERROR,
            is_task_action=True,
        )
    archive_pks = list(Archive.objects.filter_by_small_wide_thumbnails().values_list("pk", flat=True))
    if not archive_pks:
        return ToolResult(
            message="No archives with small wide thumbnails found.",
            level=messages.INFO,
            is_task_action=True,
        )
    logger.info("Regenerating the thumbnails of %d archives with small wide thumbnails", len(archive_pks))
    task = _archive_worker().regenerate_all_thumbs(
        archives=archive_pks, user=request.user, extra_options={"wide": True}
    )
    return ToolResult(
        task=task,
        message=f"Thumbnails worker started in background for {len(archive_pks)} archives.",
        is_task_action=True,
    )


def _handle_regenerate_all_thumbs(request: HttpRequest) -> ToolResult:
    active_task = client.get_active_task_by_type("thumbnails_worker")
    if active_task is not None:
        return ToolResult(
            task=active_task,
            error="Thumbnails worker is already running.",
            level=messages.ERROR,
            is_task_action=True,
        )
    logger.info("Generating thumbs for all archives")
    task = _archive_worker().regenerate_all_thumbs(user=request.user)
    return ToolResult(
        task=task,
        message="Thumbnails worker started in background.",
        is_task_action=True,
    )


def _handle_generate_possible_matches_internally(request: HttpRequest) -> ToolResult:
    active_task = client.get_active_task_by_type("match_unmatched_worker")
    if active_task is not None:
        return ToolResult(
            task=active_task,
            error="Matching worker is already running.",
            level=messages.ERROR,
            api_status=401,
            is_task_action=True,
        )
    p = _request_params(request)
    provider = p.get("provider", "")
    try:
        cutoff = float(p.get("cutoff", "0.4"))
    except ValueError:
        cutoff = 0.4
    try:
        max_matches = int(p.get("max-matches", p.get("max_matches", "10")))
    except ValueError:
        max_matches = 10
    logger.info(
        "Looking for possible matches in gallery database "
        "for non-matched archives (cutoff: {}, max matches: {}) "
        'using provider filter "{}"'.format(cutoff, max_matches, provider)
    )
    task = client.enqueue_matching_task(
        task_type="match_unmatched_worker",
        args=None,
        matching_kwargs={
            "cutoff": cutoff,
            "max_matches": max_matches,
            "filters": (provider,),
            "match_local": True,
            "match_web": False,
            "auto_link": bool(p.get("auto_link")),
        },
        user=request.user,
    )
    return ToolResult(
        task=task,
        message="Looking for possible matches, filtering providers: {}, cutoff: {}.".format(provider, cutoff),
        is_task_action=True,
    )


def _handle_clear_all_archive_possible_matches(request: HttpRequest) -> ToolResult:
    ArchiveMatches.objects.all().delete()
    logger.info("Clearing all possible matches for archives.")
    return ToolResult(message="Clearing all possible matches for archives.")


def _handle_search_wanted_galleries_provider_titles(request: HttpRequest) -> ToolResult:
    active_task = client.get_active_task_by_type("web_search_worker")
    if active_task is not None:
        return ToolResult(
            task=active_task,
            error="Web search worker is already running.",
            level=messages.ERROR,
            api_status=401,
            is_task_action=True,
        )
    results = WantedGallery.objects.eligible_to_search()
    if not results:
        logger.info("No wanted galleries eligible to search.")
        return ToolResult(message="No wanted galleries eligible to search.", is_task_action=True)

    p = _request_params(request)
    provider = p.get("provider", "")
    logger.info("Searching for gallery matches in panda for wanted galleries, starting thread.")
    task = client.enqueue_matching_task(
        task_type="web_search_worker",
        args=results,
        provider=provider,
        user=request.user,
    )
    return ToolResult(
        task=task,
        message="Searching for gallery matches in panda for wanted galleries, starting thread.",
        is_task_action=True,
    )


def _handle_wanted_galleries_possible_matches(request: HttpRequest) -> ToolResult:
    active_task = client.get_active_task_by_type("wanted_local_search_worker")
    if active_task is not None:
        return ToolResult(
            task=active_task,
            error="Wanted local matching worker is already running.",
            level=messages.ERROR,
            api_status=401,
            is_task_action=True,
        )
    non_match_wanted = WantedGallery.objects.eligible_to_search()
    if not non_match_wanted:
        logger.info("No wanted galleries eligible to search.")
        return ToolResult(message="No wanted galleries eligible to search.", is_task_action=True)

    logger.info("Looking for possible matches in gallery database for wanted galleries (fixed 0.4 cutoff)")
    p = _request_params(request)
    provider = p.get("provider", "")
    try:
        cutoff = float(p.get("cutoff", "0.4"))
    except ValueError:
        cutoff = 0.4
    try:
        max_matches = int(p.get("max-matches", p.get("max_matches", "10")))
    except ValueError:
        max_matches = 10

    task = client.enqueue_matching_task(
        task_type="wanted_local_search_worker",
        args=non_match_wanted,
        matching_kwargs={"provider_filter": provider, "cutoff": cutoff, "max_matches": max_matches},
        user=request.user,
    )
    return ToolResult(
        task=task,
        message="Queued wanted galleries local matching.",
        api_omit_message=True,
        is_task_action=True,
    )


def _handle_restart_viewer(request: HttpRequest) -> ToolResult:
    try:
        msg = restart_web_server(request)
    except WebServerRestartError as exc:
        return ToolResult(error=str(exc), api_status=401, render_error_on_fail=True)
    return ToolResult(message=msg)


def _handle_restart_workers(request: HttpRequest) -> ToolResult:
    heartbeat_cutoff = django_tz.now() - timedelta(seconds=60)
    active_workers = list(WorkerProcess.objects.filter(status="running", last_heartbeat__gte=heartbeat_cutoff))
    current_host = socket.gethostname()
    signaled_pids: list[int] = []
    for wp in active_workers:
        if hasattr(signal, "SIGHUP") and (not wp.hostname or wp.hostname == current_host):
            try:
                os.kill(wp.pid, signal.SIGHUP)
                signaled_pids.append(wp.pid)
            except (OSError, ProcessLookupError, PermissionError) as exc:
                logger.warning("Could not send SIGHUP to worker PID %d: %s", wp.pid, exc)

    SchedulerState.request_command("worker_runner", "restart", schedule_type=SchedulerState.TYPE_CONTROL)
    logger.info("Requested worker restart (active: %d, signaled: %s)", len(active_workers), signaled_pids)
    if active_workers:
        msg = f"Restart requested for {len(active_workers)} running worker process(es)."
        return ToolResult(message=msg, extra_json={"worker_pids": [wp.pid for wp in active_workers]})
    return ToolResult(
        message="Restart command queued, but no running worker processes were found.",
        api_message="Restart command queued. No actively running workers detected.",
        level=messages.WARNING,
        extra_json={"worker_pids": []},
    )


def _handle_reload_settings(request: HttpRequest) -> ToolResult:
    """Apply settings.yaml: every process (web server workers and worker runners) reloads it within seconds."""
    from viewer.services import config_reload

    path = config_reload.settings_file_path(crawler_settings)
    try:
        with open(path, "r", encoding="utf-8-sig") as handle:
            settings_text = handle.read()
    except OSError as exc:
        return ToolResult(error=f"Could not read {path}: {exc}", api_status=500, render_error_on_fail=True)
    validation = validate_yaml_settings(settings_text)
    if not validation["valid"]:
        return ToolResult(
            error=f"settings.yaml isn't valid, nothing was reloaded: {validation['message']}",
            api_status=400,
            extra_json={"validation": validation},
            render_error_on_fail=True,
        )

    result = config_reload.request_config_reload(crawler_settings, user=request.user)
    parts = [f"Applied settings.yaml (generation {result.generation}): every process reloads it within seconds."]
    if not result.changed:
        parts.append("Nothing changed from the settings loaded.")
    for scope, keys in result.restart_needed.items():
        parts.append(
            f"Restart the {config_reload.RESTART_LABELS.get(scope, scope)} to apply: {', '.join(keys)}."
        )
    return ToolResult(
        message=" ".join(parts),
        level=messages.WARNING if result.restart_needed else messages.SUCCESS,
        extra_json={
            "generation": result.generation,
            "changed": result.changed,
            "restart_needed": result.restart_needed,
        },
    )


def _handle_config_reload_status(request: HttpRequest) -> ToolResult:
    from viewer.services.config_reload import reload_status

    return ToolResult(json_payload=reload_status())


def _handle_modify_settings(request: HttpRequest) -> ToolResult:
    return ToolResult(raw_response=HttpResponseRedirect(reverse("viewer:tools-id", args=["modify_settings_editor"])))


def _handle_modify_settings_editor(request: HttpRequest) -> ToolResult:
    return ToolResult(raw_response=render(request, "viewer/settings.html"))


def _handle_validate_settings(request: HttpRequest) -> ToolResult:
    try:
        data = json.loads(request.body.decode("utf-8")) if request.body else {}
    except (json.JSONDecodeError, UnicodeDecodeError):
        return ToolResult(error="Invalid JSON body", api_status=400)
    settings_text = data.get("data", "")
    return ToolResult(json_payload=validate_yaml_settings(settings_text))


def _handle_settings(request: HttpRequest) -> ToolResult:
    settings_path = os.path.join(crawler_settings.default_dir, "settings.yaml")
    if request.method == "POST":
        if not request.body:
            return ToolResult(error="Empty body", api_status=400)
        try:
            data = json.loads(request.body.decode("utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError):
            return ToolResult(error="Invalid JSON body", api_status=400)
        if "data" not in data:
            return ToolResult(error="Missing data", api_status=400)
        settings_text = data["data"]
        force_save = bool(data.get("force", False))
        val_result = validate_yaml_settings(settings_text)
        if not val_result["valid"] and not force_save:
            return ToolResult(
                error=val_result["message"],
                api_status=400,
                extra_json={"validation": val_result},
            )
        with open(settings_path, "w", encoding="utf-8") as handle:
            handle.write(settings_text)
        logger.info("Modified settings file for Panda Backup")
        return ToolResult(
            message="Modified settings file for Panda Backup",
            extra_json={"validation": val_result},
        )

    if os.path.isfile(settings_path):
        with open(settings_path, "r", encoding="utf-8") as handle:
            first = handle.read(1)
            if first != "\ufeff":
                handle.seek(0)
            settings_text = handle.read()
    else:
        settings_text = ""
    return ToolResult(json_payload={"data": settings_text})


def _handle_config_schema(request: HttpRequest) -> ToolResult:
    from core.base.config_models import get_config_schema

    schema = get_config_schema()
    return ToolResult(
        raw_response=HttpResponse(json.dumps(schema, indent=2), content_type="application/json; charset=utf-8")
    )


def _handle_default_config(request: HttpRequest) -> ToolResult:
    from core.base.config_models import generate_default_yaml_content

    return ToolResult(raw_response=HttpResponse(generate_default_yaml_content(), content_type="text/yaml; charset=utf-8"))


def _handle_threads_status(request: HttpRequest) -> ToolResult:
    return ToolResult(json_payload={"data": get_thread_status_bool()})


_BOTH = frozenset({"view", "api"})
_VIEW_ONLY = frozenset({"view"})
_API_ONLY = frozenset({"api"})
_GET_POST = frozenset({"GET", "POST"})
_POST_ONLY = frozenset({"POST"})

ADMIN_TOOLS: dict[str, AdminTool] = {
    tool.name: tool
    for tool in (
        AdminTool("reconcile_downloads", _handle_reconcile_downloads, _BOTH, _POST_ONLY),
        AdminTool("cleanup_media_dirs", _handle_cleanup_media_dirs, _BOTH, _POST_ONLY),
        AdminTool("backfill_zip_members", _handle_backfill_zip_members, _BOTH, _POST_ONLY),
        AdminTool("backfill_image_sizes", _handle_backfill_image_sizes, _BOTH, _POST_ONLY),
        AdminTool("retry_failed", _handle_retry_failed, _BOTH, _POST_ONLY),
        AdminTool("update_newer_than", _handle_update_newer_than, _BOTH, _POST_ONLY),
        AdminTool("update_missing_thumbnails", _handle_update_missing_thumbnails, _BOTH, _POST_ONLY),
        AdminTool("generate_missing_thumbs", _handle_generate_missing_thumbs, _BOTH, _POST_ONLY),
        AdminTool("calculate_missing_info", _handle_calculate_missing_info, _BOTH, _POST_ONLY),
        AdminTool("recalc_all_file_info", _handle_recalc_all_file_info, _BOTH, _POST_ONLY),
        AdminTool("set_all_hidden_as_public", _handle_set_all_hidden_as_public, _BOTH, _POST_ONLY),
        AdminTool("regenerate_all_thumbs", _handle_regenerate_all_thumbs, _BOTH, _POST_ONLY),
        AdminTool("regenerate_wide_thumbs", _handle_regenerate_wide_thumbs, _BOTH, _POST_ONLY),
        AdminTool(
            "generate_possible_matches_internally",
            _handle_generate_possible_matches_internally,
            _BOTH,
            _POST_ONLY,
        ),
        AdminTool("clear_all_archive_possible_matches", _handle_clear_all_archive_possible_matches, _BOTH, _POST_ONLY),
        AdminTool(
            "search_wanted_galleries_provider_titles",
            _handle_search_wanted_galleries_provider_titles,
            _BOTH,
            _POST_ONLY,
        ),
        AdminTool("wanted_galleries_possible_matches", _handle_wanted_galleries_possible_matches, _BOTH, _POST_ONLY),
        AdminTool("restart_viewer", _handle_restart_viewer, _BOTH, _POST_ONLY),
        AdminTool("restart_workers", _handle_restart_workers, _BOTH, _POST_ONLY),
        AdminTool(
            "reload_settings",
            _handle_reload_settings,
            _BOTH,
            _POST_ONLY,
            superuser_only=True,
            superuser_error="You need to be a superuser to reload the config.",
        ),
        AdminTool(
            "config_reload_status",
            _handle_config_reload_status,
            _API_ONLY,
            frozenset({"GET"}),
            superuser_only=True,
        ),
        AdminTool("modify_settings", _handle_modify_settings, _VIEW_ONLY, _GET_POST),
        AdminTool(
            "modify_settings_editor",
            _handle_modify_settings_editor,
            _VIEW_ONLY,
            _GET_POST,
            superuser_only=True,
            superuser_error="You need to be a superuser to modify the settings file.",
        ),
        AdminTool("validate_settings", _handle_validate_settings, _API_ONLY, _POST_ONLY, superuser_only=True),
        AdminTool("settings", _handle_settings, _API_ONLY, _GET_POST, superuser_only=True),
        AdminTool("config_schema", _handle_config_schema, _API_ONLY, _GET_POST),
        AdminTool("settings_schema", _handle_config_schema, _API_ONLY, _GET_POST),
        AdminTool("default_config", _handle_default_config, _API_ONLY, _GET_POST),
        AdminTool("threads_status", _handle_threads_status, _API_ONLY, _GET_POST),
    )
}

SUPERUSER_ONLY_API_TOOLS: frozenset[str] = frozenset(
    name for name, spec in ADMIN_TOOLS.items() if "api" in spec.surfaces and spec.superuser_only
)
READ_ONLY_API_TOOLS: frozenset[str] = frozenset(
    name
    for name, spec in ADMIN_TOOLS.items()
    if "api" in spec.surfaces and "GET" in spec.methods and name != "settings"
)


def render_view_tool_result(request: HttpRequest, result: ToolResult) -> HttpResponse:
    """Translate a ``ToolResult`` into an HTML/HTMX response for ``/tools/<tool>/``."""
    if result.raw_response is not None:
        return result.raw_response
    target_url = get_safe_referer(request, reverse("viewer:tools"))
    if result.is_task_action:
        text = result.error if result.error is not None else (result.message or "")
        level = messages.ERROR if result.error is not None else result.level
        return task_action_response(request, result.task, target_url, text, level)
    if result.error is not None:
        if result.render_error_on_fail:
            return render_error(request, result.error)
        messages.error(request, result.error)
        return safe_redirect_back(request, reverse("viewer:tools"))
    if result.message:
        messages.add_message(request, result.level, result.message)
    return safe_redirect_back(request, reverse("viewer:tools"))


def render_api_tool_result(result: ToolResult) -> HttpResponse:
    """Translate a ``ToolResult`` into a JSON/raw HTTP response for ``/tools-api/<tool>/``."""
    if result.raw_response is not None:
        return result.raw_response
    if result.api_missing_params:
        return HttpResponse(
            json.dumps({"error": "Missing parameters"}),
            content_type="application/json; charset=utf-8",
        )
    if result.json_payload is not None:
        return HttpResponse(
            json.dumps(result.json_payload),
            content_type="application/json; charset=utf-8",
            status=result.api_status,
        )
    payload: dict[str, Any] = dict(result.extra_json)
    if result.error is not None:
        payload["error"] = result.error
    elif not result.api_omit_message:
        msg = result.api_message if result.api_message is not None else result.message
        if msg:
            payload["message"] = msg
    return HttpResponse(
        json.dumps(payload),
        content_type="application/json; charset=utf-8",
        status=result.api_status,
    )
