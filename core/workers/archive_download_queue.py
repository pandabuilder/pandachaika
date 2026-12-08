import logging
import os
import threading
import time
import uuid
from typing import Any
import zipfile

import django.utils.timezone as django_tz
import requests
from django.db import close_old_connections, connection, models, transaction
from django.db.models import F, Q
from django.db.models.functions import Greatest

from core.base.setup import Settings
from core.base.utilities import get_part_filepath, request_by_provider
from core.downloaders.postdownload import CurrentDownload, PostDownloader
from core.workers.schedulers import BaseScheduler
from viewer.models import DownloadEvent

logger = logging.getLogger(__name__)

# Minimum bytes or transfer rate (bytes/sec) required to reset the stall watchdog timer
STALL_MIN_WINDOW_BYTES = 16384
STALL_MIN_SPEED_BPS = 512.0


def _safe_close_old_connections() -> None:
    if threading.current_thread() is not threading.main_thread() and not connection.in_atomic_block:
        close_old_connections()


class DownloadedFileRejected(ValueError):
    """The downloaded file was removed because its contents are unusable, so downloading it again makes sense."""


class ArchiveDownloadQueue(BaseScheduler):
    """Background scheduler that processes queued archive HTTP downloads asynchronously."""

    thread_name = "archive_download_queue"

    def __init__(
        self,
        settings: Settings,
        web_queue: Any = None,
        timer: float = 2.0,
        pk: Any = None,
    ) -> None:
        super().__init__(settings, web_queue=web_queue, timer=timer, pk=pk)
        self._lock = threading.Lock()
        self._active_downloads: dict[int, CurrentDownload] = {}
        self._active_threads: dict[int, threading.Thread] = {}
        self._download_activity: dict[int, float] = {}
        self._download_cancel_events: dict[int, threading.Event] = {}
        self._download_responses: dict[int, requests.models.Response] = {}
        self._download_part_files: dict[int, str] = {}
        # Serializes process_queue(), which can be called from the scheduler thread and from force_run().
        self._process_lock = threading.Lock()
        self._wake_event = threading.Event()
        self._idle_cycles: int = 0
        self._last_reconcile_mono: float = 0.0
        self._reconcile_interval: float = 60.0
        self._max_idle_poll_interval: float = 30.0

    def wake(self) -> None:
        """Reset idle backoff and wake the scheduler loop promptly when new downloads are queued."""
        self._idle_cycles = 0
        self._wake_event.set()

    @staticmethod
    def timer_to_seconds(timer: float) -> float:
        return max(0.5, float(timer))

    def get_stall_timeout(self) -> float:
        """Return stall/inactivity timeout in seconds (0 disables)."""
        val = getattr(self.settings, "archive_download_stall_timeout", 180.0)
        try:
            return max(0.0, float(val if val is not None else 180.0))
        except (TypeError, ValueError):
            return 180.0

    def touch_activity(self, event_id: int) -> None:
        """Record progress/activity for an active download so the stall watchdog does not fire."""
        with self._lock:
            self._download_activity[event_id] = time.monotonic()

    def current_download(self) -> list[CurrentDownload]:
        """Return list of active downloads, falling back to DB SchedulerState if running in worker."""
        if self.is_running_locally():
            with self._lock:
                return list(self._active_downloads.values())

        try:
            from workers.models import SchedulerState

            state = SchedulerState.objects.filter(name=self.thread_name).first()
            if not state or not state.is_running:
                return []

            # If there are no queued downloads currently in progress in DB, return empty
            if not DownloadEvent.objects.downloading().exclude(download_url="").exists():
                return []

            if state.extra_data and "current_download" in state.extra_data:
                return [
                    CurrentDownload(
                        filename=item.get("filename", ""),
                        speed=float(item.get("speed", 0.0)),
                        index=int(item.get("index", 0)),
                        total=int(item.get("total", 0)),
                        downloaded=int(item.get("downloaded", 0)),
                        filesize=int(item.get("filesize", 0)),
                    )
                    for item in state.extra_data["current_download"]
                    if item.get("filename")
                ]
        except Exception:
            pass

        return []

    def get_provider_max_concurrency(self, provider_name: str) -> int:
        """Get the maximum concurrent archive downloads allowed for a given provider."""
        if hasattr(self.settings, "providers") and provider_name in self.settings.providers:
            prov_settings = self.settings.providers[provider_name]
            max_p = getattr(prov_settings, "max_parallel_archive_downloads", 1)
            if max_p is not None:
                return max(1, int(max_p))
        return 1

    def claim_next_events(self, max_to_claim: int) -> list[int]:
        """Atomically claim up to max_to_claim queued DownloadEvent records using row-level locking."""
        if max_to_claim <= 0:
            return []

        supports_skip_locked = getattr(connection.features, "has_select_for_update_skip_locked", False)
        claimed_ids: list[int] = []

        try:
            # Fast non-locking check so idle ticks avoid opening a transaction or scanning IN_PROGRESS rows.
            has_queued = (
                DownloadEvent.objects.filter(
                    status=DownloadEvent.Status.QUEUED,
                    completed=False,
                    failed=False,
                )
                .exclude(download_url="")
                .exists()
            )
            if not has_queued:
                return []

            with transaction.atomic():
                in_progress_counts = dict(
                    DownloadEvent.objects.filter(
                        status=DownloadEvent.Status.IN_PROGRESS,
                        completed=False,
                    )
                    .exclude(download_url="")
                    .values("provider")
                    .annotate(count=models.Count("id"))
                    .values_list("provider", "count")
                )

                blocked_providers = [
                    prov
                    for prov, count in in_progress_counts.items()
                    if count >= self.get_provider_max_concurrency(prov or "unknown")
                ]

                qs = DownloadEvent.objects.filter(
                    status=DownloadEvent.Status.QUEUED,
                    completed=False,
                    failed=False,
                ).exclude(download_url="")

                if blocked_providers:
                    qs = qs.exclude(provider__in=blocked_providers)

                if supports_skip_locked:
                    qs = qs.select_for_update(skip_locked=True)
                else:
                    qs = qs.select_for_update()

                candidates = list(qs.order_by("-priority", "create_date")[: max_to_claim * 5])

                now = django_tz.now()
                pid = os.getpid()

                for event in candidates:
                    if len(claimed_ids) >= max_to_claim:
                        break

                    provider = event.provider or "unknown"
                    max_for_prov = self.get_provider_max_concurrency(provider)
                    current_prov_count = in_progress_counts.get(provider, 0)
                    if current_prov_count >= max_for_prov:
                        continue

                    event.status = DownloadEvent.Status.IN_PROGRESS
                    event.started_date = now
                    event.worker_pid = pid
                    event.attempts += 1
                    event.save(update_fields=["status", "started_date", "worker_pid", "attempts"])

                    in_progress_counts[provider] = current_prov_count + 1
                    claimed_ids.append(event.id)

        except Exception as e:
            logger.error("Failed to claim queued download events: %s", e, exc_info=True)

        return claimed_ids

    def _abort_stalled_event(self, event_id: int, stall_timeout: float, part_path: str | None = None) -> None:
        """Update database and clean up partial files for an event aborted due to stall timeout."""
        try:
            event = DownloadEvent.objects.filter(pk=event_id).first()
            if not event:
                return
            for candidate in (part_path, get_part_filepath(event.download_id) if event.download_id else None):
                if candidate and os.path.exists(candidate):
                    try:
                        os.remove(candidate)
                    except Exception:
                        pass
            if event.status == DownloadEvent.Status.IN_PROGRESS and not event.completed:
                err_msg = f"Download timed out (stalled with no progress for {stall_timeout:.0f}s)"
                if event.attempts >= event.max_attempts:
                    event.set_as_failed(error_message=err_msg)
                    event.save()
                else:
                    event.status = DownloadEvent.Status.QUEUED
                    event.error_message = err_msg
                    event.worker_pid = None
                    event.save(update_fields=["status", "error_message", "worker_pid"])
        except Exception as e:
            logger.warning("Failed to update stalled download event #%s: %s", event_id, e)

    def check_stalled_downloads(self) -> list[int]:
        """Inspect active download threads and abort any that have made no progress within stall_timeout."""
        stall_timeout = self.get_stall_timeout()
        if stall_timeout <= 0:
            return []

        now_mono = time.monotonic()
        stalled_items: list[tuple[int, requests.models.Response | None, str | None]] = []

        with self._lock:
            for eid, th in list(self._active_threads.items()):
                if not th.is_alive():
                    continue
                last_act = self._download_activity.get(eid, now_mono)
                if (now_mono - last_act) > stall_timeout:
                    cancel_ev = self._download_cancel_events.get(eid)
                    if cancel_ev:
                        cancel_ev.set()
                    resp = self._download_responses.pop(eid, None)
                    self._active_threads.pop(eid, None)
                    self._active_downloads.pop(eid, None)
                    self._download_activity.pop(eid, None)
                    stalled_items.append((eid, resp, self._download_part_files.pop(eid, None)))

        stalled_ids: list[int] = []
        for eid, resp, part_path in stalled_items:
            stalled_ids.append(eid)
            logger.warning(
                "Download event #%s stalled (no activity for >%.1fs); aborting and releasing queue slot",
                eid,
                stall_timeout,
            )
            if resp is not None:
                try:
                    resp.close()
                except Exception:
                    pass
            self._abort_stalled_event(eid, stall_timeout, part_path)

        return stalled_ids

    def reconcile_orphaned_events(self) -> int:
        """Reset any IN_PROGRESS DownloadEvent in DB belonging to this worker (or with no PID) that has no live thread."""
        with self._lock:
            active_local_ids = set(self._active_threads.keys()) | set(self._active_downloads.keys())

        pid = os.getpid()
        try:
            qs = (
                DownloadEvent.objects.filter(
                    status=DownloadEvent.Status.IN_PROGRESS,
                    completed=False,
                )
                .exclude(download_url="")
                .filter(Q(worker_pid=pid) | Q(worker_pid__isnull=True))
            )
            if active_local_ids:
                qs = qs.exclude(id__in=active_local_ids)
            return qs.update(
                status=DownloadEvent.Status.QUEUED,
                worker_pid=None,
                progress=0.0,
                attempts=Greatest(F("attempts") - 1, 0),
            )
        except Exception as e:
            logger.warning("Failed to reconcile orphaned download events: %s", e)
            return 0

    def process_queue(self) -> bool:
        """Scan active threads, clean up finished/stalled ones, reconcile orphans, and dispatch free download slots.

        Serialized, because it can run from the scheduler thread and from ``force_run``. Without the lock,
        ``reconcile_orphaned_events`` could re-queue events that another call just claimed but has not registered yet.

        Returns True when any download activity occurred (or remains active), False when completely idle.
        """
        with self._process_lock:
            return self._process_queue_locked()

    def _process_queue_locked(self) -> bool:
        with self._lock:
            finished = [eid for eid, th in self._active_threads.items() if not th.is_alive()]
            for eid in finished:
                self._active_threads.pop(eid, None)
                self._download_activity.pop(eid, None)
                self._download_cancel_events.pop(eid, None)
                self._download_responses.pop(eid, None)
                self._download_part_files.pop(eid, None)
            has_active_threads = bool(self._active_threads)

        stalled_ids = self.check_stalled_downloads() if has_active_threads else []

        with self._lock:
            active_count = len(self._active_threads)

        max_concurrency = int(getattr(self.settings, "parallel_archive_downloaders", 0) or 0)
        if max_concurrency <= 0 and getattr(self.settings, "queue_archive_downloads", False):
            max_concurrency = 1

        now_mono = time.monotonic()
        reconciled = 0
        should_reconcile = (
            (max_concurrency > 0 or active_count > 0)
            and (
                self._last_reconcile_mono == 0.0
                or bool(finished)
                or bool(stalled_ids)
                or (now_mono - self._last_reconcile_mono) >= self._reconcile_interval
            )
        )
        if should_reconcile:
            reconciled = self.reconcile_orphaned_events()
            self._last_reconcile_mono = now_mono

        did_work = bool(finished or stalled_ids or reconciled or active_count > 0)

        free_slots = max(0, max_concurrency - active_count)
        if free_slots <= 0:
            return did_work

        claimed_ids = self.claim_next_events(free_slots)
        if not claimed_ids:
            return did_work

        now_mono = time.monotonic()
        for event_id in claimed_ids:
            cancel_ev = threading.Event()
            th = threading.Thread(
                name=f"archive_downloader_{event_id}",
                target=self._download_worker,
                args=(event_id, cancel_ev),
                daemon=True,
            )
            with self._lock:
                self._download_activity[event_id] = now_mono
                self._download_cancel_events[event_id] = cancel_ev
                self._active_threads[event_id] = th
            th.start()
        return True

    def _download_worker(self, event_id: int, cancel_event: threading.Event | None = None) -> None:
        """Execute the HTTP download for a single claimed DownloadEvent."""
        _safe_close_old_connections()
        event: DownloadEvent | None = None
        part_filepath: str = ""
        filepath: str = ""
        response: requests.models.Response | None = None
        cur_dl: CurrentDownload | None = None
        claim_started = None
        file_in_place = False
        post_process_error = ""

        if cancel_event is None:
            with self._lock:
                cancel_event = self._download_cancel_events.get(event_id)
                if cancel_event is None:
                    cancel_event = threading.Event()
                    self._download_cancel_events[event_id] = cancel_event

        self.touch_activity(event_id)

        try:
            try:
                event = DownloadEvent.objects.select_related("archive", "gallery").get(pk=event_id)
            except DownloadEvent.DoesNotExist:
                return

            # Identifies this claim. A new claim of the same event (after a stall abort) gets a different value.
            claim_started = event.started_date
            filepath = event.download_id
            if not filepath:
                logger.error("DownloadEvent #%s has no filepath (download_id)", event_id)
                event.set_as_failed("No filepath specified")
                event.save()
                return

            req_opts = dict(event.request_options or {})
            rate_limit_name = req_opts.get("rate_limit_name") or f"{event.provider}_web"
            rate_limit_calls = int(req_opts.get("rate_limit_calls", 1))
            rate_limit_period = float(req_opts.get("rate_limit_period", 1.0))

            web_request = request_by_provider(rate_limit_name, rate_limit_calls, rate_limit_period)

            req_dict: dict[str, Any] = {}
            for k in ("headers", "cookies", "proxies", "timeout", "params", "data"):
                if k in req_opts and req_opts[k] is not None:
                    req_dict[k] = req_opts[k]
            default_timeout = getattr(self.settings, "timeout_timer", 25) or 25
            if "timeout" not in req_dict or not req_dict["timeout"]:
                req_dict["timeout"] = default_timeout
            req_dict["stream"] = True

            filename = os.path.basename(filepath)
            cur_dl = CurrentDownload(
                filename=filename,
                speed=0.0,
                index=1,
                total=1,
                downloaded=0,
                filesize=event.total_size or 0,
            )
            with self._lock:
                self._active_downloads[event_id] = cur_dl
                self._download_activity[event_id] = time.monotonic()

            os.makedirs(os.path.dirname(filepath), exist_ok=True)
            # Unique per attempt, so an aborted (stalled) thread can't write to or delete the file of its replacement.
            part_filepath = get_part_filepath(filepath, token=uuid.uuid4().hex[:8])
            with self._lock:
                self._download_part_files[event_id] = part_filepath

            logger.info(
                "Starting download for event #%s (archive %s, provider %s) from %s",
                event_id,
                getattr(event.archive, "pk", None),
                event.provider,
                event.download_url,
            )

            self.touch_activity(event_id)
            response = web_request(event.download_url, req_dict)
            if not response or response.status_code >= 400:
                code = getattr(response, "status_code", "None")
                raise requests.exceptions.RequestException(f"HTTP error {code} fetching {event.download_url}")

            content_type = (response.headers.get("Content-Type") or "").lower()
            if "text/html" in content_type:
                html_text = ""
                try:
                    html_text = response.text or ""
                except Exception:
                    try:
                        html_text = response.content.decode("utf-8", errors="ignore")
                    except Exception:
                        pass

                if "already being processed" in html_text or "is already being processed" in html_text:
                    max_hath_waits = 3
                    hath_waited = 0
                    while hath_waited < max_hath_waits:
                        hath_waited += 1
                        logger.info(
                            "Archive for event #%s is still being processed by the server; waiting 20s before retry (%d/%d)...",
                            event_id,
                            hath_waited,
                            max_hath_waits,
                        )
                        for _ in range(20):
                            if self.stop.is_set() or cancel_event.is_set():
                                break
                            time.sleep(1.0)
                            self.touch_activity(event_id)

                        if self.stop.is_set() or cancel_event.is_set():
                            break

                        response = web_request(event.download_url, req_dict)
                        if not response or response.status_code >= 400:
                            code = getattr(response, "status_code", "None")
                            raise requests.exceptions.RequestException(
                                f"HTTP error {code} fetching {event.download_url}"
                            )

                        new_content_type = (response.headers.get("Content-Type") or "").lower()
                        if "text/html" not in new_content_type:
                            break
                        try:
                            html_text = response.text or ""
                        except Exception:
                            html_text = ""
                        if (
                            "already being processed" not in html_text
                            and "is already being processed" not in html_text
                        ):
                            break

                    new_content_type = (response.headers.get("Content-Type") or "").lower()
                    if "text/html" in new_content_type:
                        if (
                            "already being processed" in html_text
                            or "is already being processed" in html_text
                        ):
                            raise ValueError(
                                f"Archive for event #{event_id} is still being processed by the server"
                            )
                        raise ValueError(
                            f"Server returned HTML instead of archive for event #{event_id} (Content-Type: {new_content_type})"
                        )
                else:
                    raise ValueError(
                        f"Server returned HTML instead of archive for event #{event_id} (Content-Type: {content_type})"
                    )

            with self._lock:
                self._download_responses[event_id] = response
                self._download_activity[event_id] = time.monotonic()

            stall_timeout = self.get_stall_timeout()
            if cancel_event.is_set():
                raise TimeoutError(f"Download timed out (stalled with no progress for {stall_timeout:.0f}s)")

            content_length = int(response.headers.get("Content-Length", 0))
            if content_length > 0:
                cur_dl.filesize = content_length
                if event.total_size != content_length:
                    event.total_size = content_length
                    event.save(update_fields=["total_size"])
            elif cur_dl.filesize <= 0 and event.total_size > 0:
                cur_dl.filesize = event.total_size

            downloaded = 0
            start_time = time.time()
            last_progress_save = 0.0
            window_start_mono = time.monotonic()
            window_bytes = 0

            with open(part_filepath, "wb") as fo:
                for chunk in response.iter_content(chunk_size=65536):
                    if self.stop.is_set():
                        logger.info("Download of event #%s stopped due to scheduler shutdown", event_id)
                        fo.close()
                        if os.path.exists(part_filepath):
                            try:
                                os.remove(part_filepath)
                            except Exception:
                                pass
                        DownloadEvent.objects.filter(
                            pk=event_id, status=DownloadEvent.Status.IN_PROGRESS
                        ).update(
                            status=DownloadEvent.Status.QUEUED,
                            worker_pid=None,
                            attempts=Greatest(F("attempts") - 1, 0),
                        )
                        return

                    if cancel_event.is_set():
                        fo.close()
                        raise TimeoutError(
                            f"Download timed out (stalled with no progress for {stall_timeout:.0f}s)"
                        )

                    now_mono = time.monotonic()
                    if chunk:
                        fo.write(chunk)
                        chunk_len = len(chunk)
                        downloaded += chunk_len
                        window_bytes += chunk_len
                        cur_dl.downloaded = downloaded
                        now = time.time()
                        elapsed = now - start_time
                        if elapsed > 0:
                            cur_dl.speed = downloaded / elapsed

                        window_elapsed = now_mono - window_start_mono
                        if (
                            window_bytes >= STALL_MIN_WINDOW_BYTES
                            or (cur_dl.filesize > 0 and downloaded >= cur_dl.filesize)
                            or (window_elapsed >= 1.0 and (window_bytes / window_elapsed) >= STALL_MIN_SPEED_BPS)
                        ):
                            self.touch_activity(event_id)
                            window_start_mono = now_mono
                            window_bytes = 0

                        if (now - last_progress_save >= 1.0 or last_progress_save == 0.0) and cur_dl.filesize > 0:
                            last_progress_save = now
                            progress = min(99.0, (downloaded / cur_dl.filesize) * 100.0)
                            event.progress = round(progress, 1)
                            event.save(update_fields=["progress"])

                    if stall_timeout > 0:
                        with self._lock:
                            last_act = self._download_activity.get(event_id, now_mono)
                        if (now_mono - last_act) > stall_timeout:
                            fo.close()
                            raise TimeoutError(
                                f"Download timed out (stalled with insufficient progress for {stall_timeout:.0f}s)"
                            )

            if cancel_event.is_set():
                raise TimeoutError(f"Download timed out (stalled with no progress for {stall_timeout:.0f}s)")

            if not os.path.exists(part_filepath) or os.path.getsize(part_filepath) == 0:
                raise ValueError(f"Downloaded file for event #{event_id} is empty or missing")

            if (
                content_length > 0
                and not response.headers.get("Content-Encoding")
                and downloaded != content_length
            ):
                raise ValueError(
                    f"Incomplete download for event #{event_id}: received {downloaded} of {content_length} bytes"
                )

            # Validate zip archive integrity before moving into place
            if filepath.lower().endswith((".zip", ".cbz")):
                if not zipfile.is_zipfile(part_filepath):
                    error_detail = ""
                    try:
                        with open(part_filepath, "r", encoding="utf-8", errors="ignore") as f:
                            sample = f.read(2048)
                            if "already being processed" in sample:
                                error_detail = ": server reported archive is still being processed"
                            elif "<html" in sample.lower() or "<!doctype" in sample.lower():
                                error_detail = ": server returned an HTML page instead of a zip file"
                    except Exception:
                        pass
                    raise zipfile.BadZipFile(
                        f"Downloaded file for event #{event_id} is not a valid zip archive{error_detail}"
                    )

            if not self._is_current_claim(event_id, claim_started):
                raise TimeoutError(f"Download event #{event_id} was taken over by a newer attempt")
            os.replace(part_filepath, filepath)
            file_in_place = True
            self.touch_activity(event_id)

            # From here on the file is downloaded. Failures below are post-processing failures and must not
            # trigger another download of the same file (which can cost GP on some providers).
            archive = event.archive
            if archive:
                try:
                    post_process_error = self._post_process_archive(event, archive, filepath, req_opts)
                except DownloadedFileRejected:
                    file_in_place = False
                    raise
                except Exception as post_err:
                    logger.exception(
                        "Post-processing failed for downloaded event #%s (archive %s)", event_id, archive.pk
                    )
                    post_process_error = f"Downloaded, but post-processing failed: {post_err}"
                if post_process_error == self._SHA1_MISMATCH:
                    event.set_as_failed(error_message="SHA1 mismatch on downloaded zipfile")
                    event.save()
                    return

            event.finish_download()
            if post_process_error:
                event.error_message = post_process_error
            event.save()
            logger.info("Successfully downloaded queued archive for event #%s -> %s", event_id, filepath)

        except Exception as e:
            logger.warning(
                "Failed download for event #%s (attempt %s/%s): %s",
                event_id,
                getattr(event, "attempts", 1),
                getattr(event, "max_attempts", 3),
                e,
            )
            if part_filepath and os.path.exists(part_filepath):
                try:
                    os.remove(part_filepath)
                except Exception:
                    pass

            current_claim = self._is_current_claim(event_id, claim_started)

            if current_claim and filepath and os.path.exists(filepath) and not file_in_place:
                try:
                    if filepath.lower().endswith((".zip", ".cbz")) and not zipfile.is_zipfile(filepath):
                        os.remove(filepath)
                except Exception:
                    pass

            if event and not self.stop.is_set() and current_claim:
                self._record_download_failure(event, event_id, e)
            elif event and not current_claim:
                logger.info("Download event #%s was taken over by a newer attempt; leaving its state untouched.", event_id)

        finally:
            if response is not None:
                try:
                    response.close()
                except Exception:
                    pass
            with self._lock:
                # Only clean up the bookkeeping that belongs to this thread, a newer attempt may have replaced it.
                if self._download_cancel_events.get(event_id) is cancel_event:
                    self._download_cancel_events.pop(event_id, None)
                    self._download_activity.pop(event_id, None)
                    self._download_part_files.pop(event_id, None)
                if cur_dl is not None and self._active_downloads.get(event_id) is cur_dl:
                    self._active_downloads.pop(event_id, None)
                if response is not None and self._download_responses.get(event_id) is response:
                    self._download_responses.pop(event_id, None)
                remaining_dls = [
                    {
                        "filename": getattr(d, "filename", ""),
                        "speed": getattr(d, "speed", 0.0),
                        "index": getattr(d, "index", 0),
                        "total": getattr(d, "total", 0),
                        "downloaded": getattr(d, "downloaded", 0),
                        "filesize": getattr(d, "filesize", 0),
                    }
                    for d in self._active_downloads.values()
                    if getattr(d, "filename", "")
                ]
            try:
                from workers.models import SchedulerState

                st = SchedulerState.objects.filter(name=self.thread_name).first()
                if st:
                    extra = dict(st.extra_data or {})
                    extra["current_download"] = remaining_dls
                    st.extra_data = extra
                    st.save(update_fields=["extra_data"])
            except Exception:
                pass
            try:
                if not connection.in_atomic_block:
                    from django.db import connections

                    connections.close_all()
            except Exception:
                pass

    _SHA1_MISMATCH = "sha1-mismatch"

    @staticmethod
    def _is_current_claim(event_id: int, claim_started: Any) -> bool:
        """Whether the event is still in progress under the claim identified by ``claim_started``."""
        return DownloadEvent.objects.filter(
            pk=event_id, status=DownloadEvent.Status.IN_PROGRESS, started_date=claim_started, completed=False
        ).exists()

    def _record_download_failure(self, event: DownloadEvent, event_id: int, error: Exception) -> None:
        try:
            event.refresh_from_db()
            if event.status == DownloadEvent.Status.IN_PROGRESS and not event.completed:
                is_server_processing = "still being processed" in str(error).lower()
                if is_server_processing:
                    event.status = DownloadEvent.Status.QUEUED
                    event.error_message = str(error)
                    event.worker_pid = None
                    event.attempts = max(0, event.attempts - 1)
                    event.save(update_fields=["status", "error_message", "worker_pid", "attempts"])
                elif event.attempts >= event.max_attempts:
                    event.set_as_failed(error_message=str(error))
                    event.save()
                else:
                    event.status = DownloadEvent.Status.QUEUED
                    event.error_message = str(error)
                    event.worker_pid = None
                    event.save(update_fields=["status", "error_message", "worker_pid"])
        except Exception as save_err:
            logger.error("Failed to update status for failed event #%s: %s", event_id, save_err)

    def _post_process_archive(
        self, event: DownloadEvent, archive: Any, filepath: str, req_opts: dict[str, Any]
    ) -> str:
        """Update the archive after its file is in place.

        Returns "" on success, ``_SHA1_MISMATCH`` if the post downloader rejected the file, or a message for
        non-fatal problems. Raises ``DownloadedFileRejected`` if the file is unusable and was removed.
        """
        event_id = event.pk
        archive.refresh_from_db()
        self.touch_activity(event_id)
        archive.recalc_fileinfo()
        archive.refresh_from_db()
        if archive.filesize is not None and archive.filesize < 0:
            if os.path.exists(filepath):
                try:
                    os.remove(filepath)
                except Exception:
                    pass
            raise DownloadedFileRejected(
                f"Downloaded archive for event #{event_id} contains no valid files or failed fileinfo extraction"
            )
        archive.ingest()
        if not archive.thumbnail:
            try:
                self.touch_activity(event_id)
                archive.generate_thumbnails(skip_zip_check=True)
            except Exception as e:
                logger.warning("Failed to generate thumbnails for archive #%s: %s", archive.pk, e)
        if req_opts.get("mark_similar_new_archives"):
            try:
                self.touch_activity(event_id)
                archive.create_marks_for_similar_archives()
            except Exception as e:
                logger.warning("Failed to create marks for similar archives for #%s: %s", archive.pk, e)

        if req_opts.get("preserve_extracted") and not archive.extracted and archive.crc32:
            try:
                self.touch_activity(event_id)
                archive.extract()
            except Exception as e:
                logger.warning("Failed to extract archive #%s: %s", archive.pk, e)

        user_id = req_opts.get("archive_user_id")
        if user_id:
            try:
                from django.contrib.auth import get_user_model
                from viewer.utils.actions import event_log

                user_cls = get_user_model()
                user = user_cls.objects.filter(pk=user_id).first()
                if user:
                    action = req_opts.get("event_action") or "DOWNLOAD_ARCHIVE"
                    reason = req_opts.get("archive_reason") or None
                    gallery = event.gallery or archive.gallery
                    event_log(
                        user,
                        action,
                        reason=reason,
                        content_object=archive,
                        result="success",
                        data=gallery.get_link() if gallery else event.download_url,
                    )
            except Exception as e:
                logger.warning("Failed to log download action for archive #%s: %s", archive.pk, e)

        panda_settings = self.settings.providers.get("panda") if hasattr(self.settings, "providers") else None
        if (
            panda_settings
            and getattr(panda_settings, "confirm_files_after_download", False)
            and archive.match_type
            and ("chaika" in archive.match_type or archive.match_type == "panda_chaika")
        ):
            self.touch_activity(event_id)
            post_downloader = PostDownloader(self.settings, web_queue=self.web_queue)
            success = post_downloader.process_downloaded_archive(archive)
            if not success:
                return self._SHA1_MISMATCH
        return ""

    def _idle_wait_seconds(self) -> float:
        """Compute delay before the next queue poll, backing off exponentially while idle."""
        if self.force_run_once:
            self.force_run_once = False
            return 0.0
        if self._idle_cycles <= 0:
            return self.wait_until_next_run()
        max_interval = max(self.timer, self._max_idle_poll_interval)
        return min(max_interval, self.timer * (2 ** min(self._idle_cycles, 5)))

    def _wait_for_next_tick(self, seconds_to_wait: float) -> bool:
        """Wait up to ``seconds_to_wait``; returns True if stop was requested, False if woken or timed out."""
        deadline = time.monotonic() + max(0.0, seconds_to_wait)
        while not self.stop.is_set():
            if self._wake_event.is_set():
                self._wake_event.clear()
                return self.stop.is_set()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return self.stop.is_set()
            # Sleep in <=1s slices on _wake_event so both wake() and raw stop.set() return promptly.
            if self._wake_event.wait(timeout=min(remaining, 1.0)):
                self._wake_event.clear()
                return self.stop.is_set()
        return True

    def job(self) -> None:
        """Main scheduler loop."""
        self._idle_cycles = 0
        self._last_reconcile_mono = 0.0
        self._wake_event.clear()
        while not self.stop.is_set():
            seconds_to_wait = self._idle_wait_seconds()
            if self._wait_for_next_tick(seconds_to_wait):
                return

            _safe_close_old_connections()
            did_work = False
            try:
                did_work = bool(self.process_queue())
            except Exception as e:
                logger.error("Error processing archive download queue: %s", e, exc_info=True)
                self.report_error(e)

            if did_work:
                self._idle_cycles = 0
            else:
                self._idle_cycles += 1

            # Keep last_run in memory; WorkerRunner.sync_schedulers_state() batches it into SchedulerState.
            self.update_last_run(django_tz.now(), persist=False)
            _safe_close_old_connections()

    def stop_running(self, force_local: bool = False) -> None:
        """Stop running scheduler and reset any locally active downloads to QUEUED."""
        super().stop_running(force_local=force_local)
        self._wake_event.set()
        is_worker = force_local or getattr(self.settings, "is_worker_process", False)
        if is_worker:
            try:
                from workers.models import SchedulerState

                with self._lock:
                    active_ids = list(set(self._active_downloads.keys()) | set(self._active_threads.keys()))
                    cancel_events = list(self._download_cancel_events.values())
                    responses = list(self._download_responses.values())
                    threads = list(self._active_threads.values())
                    self._active_downloads.clear()
                    self._active_threads.clear()
                    self._download_activity.clear()
                    self._download_cancel_events.clear()
                    self._download_responses.clear()

                for cancel_ev in cancel_events:
                    cancel_ev.set()
                for resp in responses:
                    try:
                        resp.close()
                    except Exception:
                        pass

                pid = os.getpid()
                filter_q = Q(worker_pid=pid)
                if active_ids:
                    filter_q = filter_q | Q(id__in=active_ids)

                DownloadEvent.objects.filter(
                    status=DownloadEvent.Status.IN_PROGRESS,
                    completed=False,
                ).exclude(download_url="").filter(filter_q).update(
                    status=DownloadEvent.Status.QUEUED,
                    worker_pid=None,
                    attempts=Greatest(F("attempts") - 1, 0),
                )

                for th in threads:
                    if th.is_alive() and th is not threading.current_thread():
                        th.join(timeout=0.5)

                st = SchedulerState.objects.filter(name=self.thread_name).first()
                if st:
                    extra = dict(st.extra_data or {})
                    extra["current_download"] = []
                    st.extra_data = extra
                    st.save(update_fields=["extra_data"])
            except Exception as e:
                logger.warning("Error resetting active download events on stop: %s", e)

    def force_run(self, force_local: bool = False) -> None:
        """Force immediate queue check without aborting currently active download threads."""
        is_worker = force_local or getattr(self.settings, "is_worker_process", False)
        if is_worker:
            if self.is_running_locally():
                self.force_run_once = True
                self.wake()
                try:
                    self.process_queue()
                except Exception as e:
                    logger.error("Error in force_run of archive download queue: %s", e, exc_info=True)
                return
            self.force_run_once = True
            self.start_running(force_local=True)
        else:
            super().force_run(force_local=False)
