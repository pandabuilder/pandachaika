import base64
import logging
import threading
import typing
from typing import Any

import requests

from core.base import setup

if typing.TYPE_CHECKING:
    from core.base.types import GalleryData

logger = logging.getLogger(__name__)


# The idea of this class is to contain certain methods, to not have to pass arguments that are global.
class GeneralUtils:

    def __init__(self, global_settings: "setup.Settings") -> None:
        self.settings = global_settings

    def discard_by_gallery_data(
        self,
        tag_list: list[str] | None,
        uploader: str | None = None,
        force_check: bool = False,
        gallery_data: "GalleryData | None" = None,
    ) -> tuple[bool, list[str]]:

        from viewer.utils.elasticsearch import (
            add_gallery_data_to_match_index,
            match_expression_to_wanted_index,
            remove_gallery_from_match_index,
        )

        discarded = False
        reasons: list[str] = []

        if getattr(self.settings, "ignore_global_filters", False):
            return discarded, reasons

        if not force_check and self.settings.update_metadata_mode:
            return discarded, reasons
        if tag_list is not None and self.settings.banned_tags:
            found_tags = set(self.settings.banned_tags).intersection(tag_list)
            if found_tags:
                discarded = True
                reasons.append("Banned tags: {}".format(", ".join(found_tags)))
        if uploader is not None and uploader != "" and self.settings.banned_uploaders:
            found_uploader = uploader in set(self.settings.banned_uploaders)
            if found_uploader:
                discarded = True
                reasons.append("Banned uploader: {}".format(uploader))

        if not discarded and gallery_data is not None and self.settings.banned_search_queries:
            index_uuid = add_gallery_data_to_match_index(gallery_data)
            if index_uuid:
                for banned_query in self.settings.banned_search_queries:
                    match_result = match_expression_to_wanted_index(banned_query, index_uuid)
                    if match_result:
                        discarded = True
                        reasons.append("Banned search query: {}".format(banned_query))
                        break

                remove_gallery_from_match_index(index_uuid)

        return discarded, reasons

    def get_torrent(
        self, torrent_url: str, cookies: dict[str, Any], convert_to_base64: bool = False
    ) -> str | bytes:

        r = requests.get(
            torrent_url, cookies=cookies, headers=self.settings.requests_headers, timeout=self.settings.timeout_timer
        )

        if not convert_to_base64:
            return r.content
        else:
            return base64.encodebytes(r.content).decode("utf-8")


KNOWN_WORKERS: tuple[tuple[str, str, str], ...] = (
    ("match_unmatched_worker", "Matches unmatched galleries", "processor"),
    ("web_search_worker", "Matches unmatched galleries with web providers", "processor"),
    ("wanted_local_search_worker", "Matches unmatched wanted galleries with the internal database", "processor"),
    ("thumbnails_worker", "Generates thumbnails for every gallery", "processor"),
    ("fileinfo_worker", "Generates file information for every gallery", "processor"),
    ("extract_worker", "Extracts images from archives in the background", "processor"),
    ("publish_worker", "Publishes archives in the background", "processor"),
    ("contextual_extractor_worker", "Extracts contextual metrics from archives via manga-extractor", "processor"),
    ("web_queue", "Queue that processes gallery links, one at a time", "queue"),
    ("webcrawler", "Processes gallery links, can coexist with web_queue", "processor"),
    ("foldercrawler", "Processes galleries on the filesystem", "processor"),
    (
        "download_progress_checker",
        "Follows download progress, and transfers archives downloaded with other programs (torrent, hath)",
        "processor",
    ),
    ("archive_download_queue", "Downloads queued archives in background", "scheduler"),
    ("auto_wanted", "Parses providers for new galleries to create wanted galleries entries", "scheduler"),
    ("auto_updater", "Queues metadata updates of galleries, on each provider's auto updater schedule", "scheduler"),
    ("timed_database_pruner", "Prunes old logs and transient records on schedule", "scheduler"),
    ("timed_admin_reporter", "Emails the admin report to the staff users who enabled it", "scheduler"),
    ("notification_dispatcher", "Sends the queued notifications (Pushover, webhooks, email)", "scheduler"),
)


def _known_worker_descriptors() -> list[tuple[str, str, str]]:
    descriptors = list(KNOWN_WORKERS)
    try:
        from viewer.models import MonitoredLink

        for pk, name in MonitoredLink.objects.values_list("pk", "name").order_by("pk"):
            descriptors.append(
                (
                    f"link_monitor_{pk}",
                    f"Used as input for WantedGalleries to match against. Name: {name}",
                    "scheduler",
                )
            )
    except Exception:
        pass
    return descriptors


def _collect_worker_statuses() -> tuple[list[tuple[tuple[str, str, str], bool]], list[threading.Thread]]:
    thread_list = threading.enumerate()
    live_local_names = {t.name for t in thread_list if t.is_alive()}
    scheduler_statuses: dict[str, bool] = {}
    active_tasks: set[str] = set()
    worker_running = False
    get_aliases = lambda name: {name}  # noqa: E731
    try:
        from workers.client import get_task_type_aliases
        from workers.models import SchedulerState, TaskQueue, WorkerProcess

        get_aliases = get_task_type_aliases
        scheduler_statuses = SchedulerState.get_all_statuses()
        active_tasks = set(
            TaskQueue.objects.filter(status=TaskQueue.Status.PROCESSING).values_list("task_type", flat=True)
        )
        worker_running = WorkerProcess.is_any_worker_running()
    except Exception:
        pass

    statuses: list[tuple[tuple[str, str, str], bool]] = []
    for worker_info in _known_worker_descriptors():
        name = worker_info[0]
        names = get_aliases(name)
        is_active = (
            name in live_local_names
            or any(scheduler_statuses.get(n, False) for n in names)
            or (name == "web_queue" and worker_running)
            or bool(names & active_tasks)
        )
        statuses.append((worker_info, is_active))
    return statuses, thread_list


def get_thread_status_bool() -> dict[str, bool]:
    info_list, _ = _collect_worker_statuses()
    return {worker_info[0]: is_active for worker_info, is_active in info_list}
