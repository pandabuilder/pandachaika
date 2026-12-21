import dataclasses
from datetime import timedelta
import logging
import os
import signal
import socket
import sys
import threading
import time
import traceback
from typing import TYPE_CHECKING, Any

import django.utils.timezone as django_tz
from django import db
from django.db import transaction
from django.db.models import F
from django.db.models.functions import Greatest

from core.base.cancellation import TaskCancelledError, clear_task_hooks, set_task_hooks
from core.base.db_log_handler import flush_all_db_log_handlers
from core.base.errors import ProviderBannedError, TaskFailedError
from core.base.log_context import log_context
from core.base.setup import Settings
from core.base.utilities import get_part_filepath
from core.web.crawler import WebCrawler
from workers.client import expand_task_type_aliases
from workers.models import TaskQueue, WorkerProcess, SchedulerState
from workers.serialization import deserialize_settings_options

if TYPE_CHECKING:
    from viewer.models import ArchiveAnalysisRun, ArchiveFileCheck

logger = logging.getLogger(__name__)


__all__ = ["TaskCancelledError", "WorkerRunner"]


def _safe_close_old_connections() -> None:
    try:
        if not db.connection.in_atomic_block:
            db.close_old_connections()
    except Exception:
        pass


def file_check_result(check: "ArchiveFileCheck") -> dict[str, Any]:
    """TaskQueue.result of an archive_file_check task: the check's counters."""
    return {
        "check_id": check.pk,
        "status": check.status,
        "total": check.total,
        "checked": check.checked,
        "ok": check.ok_count,
        "missing": check.missing_count,
        "size_mismatch": check.size_mismatch_count,
        "crc32_mismatch": check.crc32_mismatch_count,
        "errors": check.error_count,
        "no_crc32": check.no_crc32_count,
    }


def archive_analysis_result(run: "ArchiveAnalysisRun") -> dict[str, Any]:
    """TaskQueue.result of an archive_analysis task: the run's counters."""
    return {
        "run_id": run.pk,
        "tool_key": run.tool_key,
        "status": run.status,
        "total": run.total,
        "checked": run.checked,
        "ok": run.ok_count,
        "flagged": run.flagged_count,
        "errors": run.error_count,
        "skipped": run.skipped_count,
        "estimated_savings_bytes": run.total_estimated_savings_bytes,
    }


class WorkerRunner:

    def __init__(
        self,
        settings: Settings,
        poll_interval: float = 1.0,
        heartbeat_interval: float = 10.0,
        enable_schedulers: bool = True,
        force_start_schedulers: bool = False,
        schedulers_to_start: list[str] | None = None,
    ) -> None:
        self.settings = settings
        self.poll_interval = poll_interval
        self.heartbeat_interval = heartbeat_interval
        self.enable_schedulers = enable_schedulers
        self.force_start_schedulers = force_start_schedulers
        self.schedulers_to_start = schedulers_to_start or []
        self.running = False
        self.pid = os.getpid()
        self.hostname = socket.gethostname()
        self.last_heartbeat_time = 0.0
        self.current_job: TaskQueue | None = None
        self.active_jobs: dict[int, TaskQueue] = {}
        self.active_threads: dict[int, threading.Thread] = {}
        self.active_job_activity: dict[int, float] = {}
        self.active_cancel_events: dict[int, threading.Event] = {}
        self._jobs_lock = threading.Lock()
        self._job_finished_event = threading.Event()
        self.settings.is_worker_process = True
        try:
            from pandabackup.settings import configure_database

            configure_database(self.settings)
        except Exception:
            pass
        if self.settings.workers.web_queue is None:
            from core.workers.webqueue import WebQueue
            self.settings.workers.web_queue = WebQueue(self.settings)
        self.heartbeat_thread: threading.Thread | None = None
        self.heartbeat_stop_event = threading.Event()
        self.should_restart = False

    def get_task_stall_timeout(self) -> float:
        """Return stall/inactivity timeout in seconds for TaskQueue jobs (0 disables)."""
        val = getattr(self.settings, "worker_task_stall_timeout", 1800.0)
        try:
            return max(0.0, float(val if val is not None else 1800.0))
        except (TypeError, ValueError):
            return 1800.0

    def prune_inactive_jobs(self) -> list[int]:
        """Prune jobs from active_jobs that are no longer PROCESSING in the database."""
        with self._jobs_lock:
            active_pks = list(self.active_jobs.keys())
        if not active_pks:
            return []

        try:
            still_processing_pks = set(
                TaskQueue.objects.filter(
                    pk__in=active_pks, status=TaskQueue.Status.PROCESSING
                ).values_list("pk", flat=True)
            )
        except Exception:
            return []

        cancelled_pks = [pk for pk in active_pks if pk not in still_processing_pks]
        if cancelled_pks:
            with self._jobs_lock:
                for pk in cancelled_pks:
                    logger.info("Active task #%d is no longer PROCESSING in DB; releasing from active_jobs", pk)
                    self.active_jobs.pop(pk, None)
                    self.active_threads.pop(pk, None)
                    self.active_job_activity.pop(pk, None)
                    cancel_ev = self.active_cancel_events.get(pk)
                    if cancel_ev:
                        cancel_ev.set()
                self.current_job = next(iter(self.active_jobs.values()), None)
            self._job_finished_event.set()
        return cancelled_pks

    def touch_job_activity(self, job_pk: int | None = None) -> None:
        """Update activity timestamp for a running TaskQueue job (or all active jobs if job_pk is None)."""
        now_mono = time.monotonic()
        with self._jobs_lock:
            if job_pk is not None:
                cancel_ev = self.active_cancel_events.get(job_pk)
                if (cancel_ev and cancel_ev.is_set()) or (job_pk not in self.active_jobs):
                    raise TaskCancelledError(f"Task #{job_pk} was cancelled or is no longer active")
                self.active_job_activity[job_pk] = now_mono
            else:
                for pk in self.active_jobs:
                    self.active_job_activity[pk] = now_mono

    def check_stuck_jobs(self) -> list[int]:
        """Check active TaskQueue jobs for inactivity timeouts while respecting active slow downloads."""
        self.prune_inactive_jobs()
        stall_timeout = self.get_task_stall_timeout()
        if stall_timeout <= 0:
            return []

        with self._jobs_lock:
            if not self.active_jobs:
                return []

        now_mono = time.monotonic()
        now_wall = time.time()

        # If any inline/synchronous download file on disk was modified recently, refresh web_crawler activity
        try:
            from viewer.models import DownloadEvent

            inline_dls = list(
                DownloadEvent.objects.filter(
                    status=DownloadEvent.Status.IN_PROGRESS,
                    download_url="",
                ).exclude(download_id="")[:20]
            )
            for ev in inline_dls:
                for candidate_path in (ev.download_id, get_part_filepath(ev.download_id)):
                    if candidate_path and os.path.exists(candidate_path):
                        try:
                            mtime = os.path.getmtime(candidate_path)
                            if (now_wall - mtime) < min(stall_timeout, 60.0):
                                with self._jobs_lock:
                                    for pk, j in self.active_jobs.items():
                                        if j.task_type in (
                                            "web_crawler",
                                            "webcrawler",
                                            "gallery_creator",
                                            "gallery_worker",
                                            "create_galleries",
                                        ):
                                            self.active_job_activity[pk] = now_mono
                                break
                        except OSError:
                            pass
        except Exception:
            pass

        timed_out_jobs: list[TaskQueue] = []
        with self._jobs_lock:
            for pk, job in list(self.active_jobs.items()):
                last_act = self.active_job_activity.get(pk, now_mono)
                if (now_mono - last_act) > stall_timeout:
                    self.active_jobs.pop(pk, None)
                    self.active_threads.pop(pk, None)
                    self.active_job_activity.pop(pk, None)
                    # The thread can't be killed. Make it stop at its next cancellation check.
                    cancel_ev = self.active_cancel_events.get(pk)
                    if cancel_ev:
                        cancel_ev.set()
                    timed_out_jobs.append(job)
            if timed_out_jobs:
                self.current_job = next(iter(self.active_jobs.values()), None)

        timed_out_pks: list[int] = []
        for job in timed_out_jobs:
            timed_out_pks.append(job.pk)
            err_msg = f"FAILED (timeout): Task timed out after {stall_timeout:.0f}s of inactivity"
            logger.error("Task #%d (%s) stalled for >%.1fs; marking as FAILED (timeout)", job.pk, job.task_type, stall_timeout)
            try:
                job.mark_failed(err_msg)
            except Exception as e:
                logger.error("Failed to mark timed-out Task #%d as FAILED: %s", job.pk, e)

        if timed_out_pks:
            self._job_finished_event.set()

        return timed_out_pks

    def setup_signals(self) -> None:
        signal.signal(signal.SIGINT, self._handle_shutdown)
        signal.signal(signal.SIGTERM, self._handle_shutdown)
        if hasattr(signal, "SIGHUP"):
            signal.signal(signal.SIGHUP, self._handle_restart)

    def _handle_shutdown(self, signum: int, frame: object) -> None:
        logger.info("Received shutdown signal (%d). Shutting down worker...", signum)
        self.running = False
        self._job_finished_event.set()
        try:
            from core.base.process_pool import shutdown_process_pool

            shutdown_process_pool(wait=False, cancel_futures=True)
        except Exception:
            pass

    def _handle_restart(self, signum: int, frame: object) -> None:
        logger.info("Received restart signal (%d). Shutting down worker for restart...", signum)
        self.should_restart = True
        self.running = False
        self._job_finished_event.set()
        try:
            from core.base.process_pool import shutdown_process_pool

            shutdown_process_pool(wait=False, cancel_futures=True)
        except Exception:
            pass

    def sync_schedulers_state(self) -> None:
        """Sync live running status and heartbeats of local schedulers to SchedulerState in a single batch."""
        if not self.enable_schedulers:
            return
        try:
            workers = list(self.settings.workers.get_active_initialized_workers())
            if not workers:
                return

            now = django_tz.now()
            snapshots: list[dict[str, Any]] = []
            names: list[str] = []
            for s in workers:
                name = s.thread_name
                names.append(name)
                is_running = s.is_running_locally()
                local_last_run = getattr(s, "last_run", None)
                extra_data: dict[str, Any] = {}
                if (
                    name in ("download_progress_checker", "archive_download_queue")
                    and hasattr(s, "current_download")
                ):
                    try:
                        downloads = s.current_download()
                        extra_data["current_download"] = [
                            {
                                "filename": getattr(d, "filename", ""),
                                "speed": getattr(d, "speed", 0.0),
                                "index": getattr(d, "index", 0),
                                "total": getattr(d, "total", 0),
                                "downloaded": getattr(d, "downloaded", 0),
                                "filesize": getattr(d, "filesize", 0),
                            }
                            for d in (downloads or [])
                            if getattr(d, "filename", "")
                        ]
                    except Exception:
                        pass

                snapshots.append(
                    {
                        "name": name,
                        "display_name": name,
                        "is_running": is_running,
                        "local_last_run": local_last_run,
                        "cycle_timer": s.timer,
                        "extra_data": extra_data,
                    }
                )

            with transaction.atomic():
                existing_by_name = SchedulerState.objects.in_bulk(names)
                to_create: list[SchedulerState] = []
                to_update: list[SchedulerState] = []

                for snap in snapshots:
                    name = snap["name"]
                    existing = existing_by_name.get(name)
                    last_run = (
                        snap["local_last_run"]
                        if snap["local_last_run"] is not None
                        else (existing.last_run if existing is not None else None)
                    )
                    is_running = snap["is_running"]
                    next_run = (
                        (last_run + timedelta(seconds=snap["cycle_timer"]))
                        if (last_run and is_running)
                        else None
                    )

                    if existing is None:
                        to_create.append(
                            SchedulerState(
                                name=name,
                                display_name=snap["display_name"],
                                is_running=is_running,
                                last_run=last_run,
                                next_run=next_run,
                                cycle_timer=snap["cycle_timer"],
                                worker_pid=self.pid,
                                last_heartbeat=now,
                                extra_data=snap["extra_data"],
                            )
                        )
                        continue

                    # Running schedulers must refresh last_heartbeat so liveness checks stay fresh.
                    # Stopped schedulers only need a DB write when their persisted state actually changed.
                    state_changed = (
                        existing.display_name != snap["display_name"]
                        or existing.is_running != is_running
                        or existing.last_run != last_run
                        or existing.next_run != next_run
                        or existing.cycle_timer != snap["cycle_timer"]
                        or existing.worker_pid != self.pid
                        or existing.extra_data != snap["extra_data"]
                    )
                    if not is_running and not state_changed:
                        continue

                    existing.display_name = snap["display_name"]
                    existing.is_running = is_running
                    existing.last_run = last_run
                    existing.next_run = next_run
                    existing.cycle_timer = snap["cycle_timer"]
                    existing.worker_pid = self.pid
                    existing.last_heartbeat = now
                    existing.extra_data = snap["extra_data"]
                    to_update.append(existing)

                if to_create:
                    SchedulerState.objects.bulk_create(to_create, ignore_conflicts=True)
                if to_update:
                    SchedulerState.objects.bulk_update(
                        to_update,
                        fields=[
                            "display_name",
                            "is_running",
                            "last_run",
                            "next_run",
                            "cycle_timer",
                            "worker_pid",
                            "last_heartbeat",
                            "extra_data",
                        ],
                    )
        except Exception as e:
            logger.warning("Failed to sync schedulers state: %s", e)

    def sync_monitored_links(self) -> None:
        """Keep timed_link_monitors in sync with the database, stopping and pruning deleted links."""
        if not self.enable_schedulers or not self.settings.workers.timed_link_monitors:
            return
        try:
            from viewer.models import MonitoredLink
            existing_pks = set(MonitoredLink.objects.values_list("pk", flat=True))
            for lm in list(self.settings.workers.timed_link_monitors):
                if lm.monitored_link.pk not in existing_pks:
                    lm.stop_running(force_local=True)
                    self.settings.workers.timed_link_monitors.remove(lm)
                    SchedulerState.objects.filter(name=lm.thread_name).delete()
        except Exception as e:
            logger.warning("Error syncing monitored links: %s", e)

    def check_scheduler_commands(self) -> None:
        """Check and process pending start/stop/force_run/restart commands from SchedulerState."""
        try:
            pending_commands = list(SchedulerState.objects.exclude(command_requested=""))
            if not pending_commands:
                return

            # Check for worker-runner level commands (e.g. restart) regardless of enable_schedulers
            for state in pending_commands:
                cmd = state.command_requested
                name = state.name
                if name in SchedulerState.CONTROL_NAMES and cmd == "restart":
                    logger.info("Executing requested 'restart' for %s via IPC", name)
                    state.command_requested = ""
                    state.command_arg = ""
                    state.last_heartbeat = django_tz.now()
                    state.save(update_fields=["command_requested", "command_arg", "last_heartbeat"])
                    self.should_restart = True
                    self.running = False
                    self._job_finished_event.set()
                    try:
                        from core.base.process_pool import shutdown_process_pool

                        shutdown_process_pool(wait=False, cancel_futures=True)
                    except Exception:
                        pass
                    return

            if not self.enable_schedulers:
                return

            schedulers_by_name = {
                s.thread_name: s for s in self.settings.workers.get_active_initialized_workers()
            }

            for state in pending_commands:
                cmd = state.command_requested
                name = state.name
                # Claim the command first: this runs from both the main loop and the heartbeat thread, and only one
                # of them may execute it (two "force_run"s would start the scheduler twice).
                if not SchedulerState.objects.filter(
                    name=name, command_requested=cmd, command_arg=state.command_arg
                ).update(command_requested="", command_arg=""):
                    continue
                scheduler = schedulers_by_name.get(name)

                # Special handling for MonitoredLink dynamic schedulers
                if name.startswith("link_monitor_"):
                    try:
                        link_pk = int(name.replace("link_monitor_", ""))
                    except ValueError:
                        link_pk = None

                    if cmd == "delete":
                        logger.info("Executing requested 'delete' for link monitor '%s'", name)
                        if scheduler:
                            scheduler.stop_running(force_local=True)
                            if link_pk is not None:
                                self.settings.workers.remove_link_monitor(link_pk)
                        state.delete()
                        continue

                    if link_pk is not None:
                        from viewer.models import MonitoredLink
                        link = MonitoredLink.objects.filter(pk=link_pk).first()
                        if not link:
                            # Link was removed from database
                            if scheduler:
                                scheduler.stop_running(force_local=True)
                                self.settings.workers.remove_link_monitor(link_pk)
                            state.delete()
                            continue

                        if not scheduler:
                            scheduler = self.settings.workers.add_new_link_monitor(self.settings, link)
                            schedulers_by_name[name] = scheduler
                        else:
                            from core.workers.link_monitor import LinkMonitor

                            if isinstance(scheduler, LinkMonitor):
                                scheduler.monitored_link = link
                                scheduler.link_name = link.name
                            scheduler.timer = link.frequency.total_seconds()
                            scheduler.original_timer = link.frequency

                        if cmd == "reload":
                            logger.info("Executing requested 'reload' for link monitor '%s'", name)
                            if not link.enabled:
                                if scheduler.is_running_locally():
                                    scheduler.stop_running(force_local=True)
                            elif scheduler.is_running_locally():
                                scheduler.stop_running(force_local=True)
                                timer = float(state.command_arg) if state.command_arg else link.frequency.total_seconds()
                                scheduler.start_running(timer=timer, force_local=True)
                            elif link.auto_start:
                                timer = float(state.command_arg) if state.command_arg else link.frequency.total_seconds()
                                scheduler.start_running(timer=timer, force_local=True)

                if scheduler:
                    if cmd == "start":
                        logger.info("Executing requested 'start' for scheduler '%s'", name)
                        start_timer: float | None = float(state.command_arg) if state.command_arg else None
                        scheduler.start_running(timer=start_timer, force_local=True)
                    elif cmd == "stop":
                        logger.info("Executing requested 'stop' for scheduler '%s'", name)
                        scheduler.stop_running(force_local=True)
                    elif cmd == "force_run":
                        logger.info("Executing requested 'force_run' for scheduler '%s'", name)
                        scheduler.force_run(force_local=True)

                # The command was cleared when it was claimed: a newer one requested meanwhile must not be erased.
                state.command_requested = ""
                state.command_arg = ""
                state.is_running = scheduler.is_running_locally() if scheduler else False
                state.last_heartbeat = django_tz.now()
                state.save(update_fields=["is_running", "last_heartbeat"])

        except Exception as e:
            logger.warning("Error processing scheduler commands: %s", e)

    def update_heartbeat(self, force: bool = False) -> None:
        now = time.time()
        if force or (now - self.last_heartbeat_time >= self.heartbeat_interval):
            try:
                _safe_close_old_connections()
                self.sync_monitored_links()
                heartbeat_dt = django_tz.now()
                # Batch WorkerProcess heartbeat and SchedulerState sync in a single transaction (1 WAL fsync).
                with transaction.atomic():
                    updated = WorkerProcess.objects.filter(pid=self.pid).update(
                        hostname=self.hostname,
                        worker_type="general",
                        status="running",
                        last_heartbeat=heartbeat_dt,
                        config_generation=self._loaded_config_generation(),
                    )
                    if not updated:
                        WorkerProcess.objects.update_or_create(
                            pid=self.pid,
                            defaults={
                                "hostname": self.hostname,
                                "worker_type": "general",
                                "status": "running",
                                "last_heartbeat": heartbeat_dt,
                                "config_generation": self._loaded_config_generation(),
                            },
                        )
                    self.sync_schedulers_state()
                WorkerProcess.cleanup_dead_workers()
                self.check_stuck_jobs()
                self.last_heartbeat_time = now
            except Exception as e:
                logger.warning("Failed to update worker heartbeat: %s", e)

    def start_heartbeat_thread(self) -> None:
        if self.heartbeat_thread is not None and self.heartbeat_thread.is_alive():
            return
        self.heartbeat_stop_event.clear()
        self.heartbeat_thread = threading.Thread(
            name="worker_heartbeat",
            target=self._heartbeat_loop,
            daemon=True,
        )
        self.heartbeat_thread.start()

    def stop_heartbeat_thread(self) -> None:
        if self.heartbeat_thread is not None:
            self.heartbeat_stop_event.set()
            self.heartbeat_thread.join(timeout=3.0)
            self.heartbeat_thread = None

    def _heartbeat_loop(self) -> None:
        check_interval = min(self.heartbeat_interval / 2, 2.0)
        try:
            while not self.heartbeat_stop_event.is_set():
                try:
                    _safe_close_old_connections()
                    self.check_scheduler_commands()
                    self.update_heartbeat()
                except Exception as e:
                    logger.warning("Error in heartbeat loop: %s", e)
                finally:
                    _safe_close_old_connections()
                self.heartbeat_stop_event.wait(timeout=check_interval)
        finally:
            try:
                if not db.connection.in_atomic_block:
                    db.connections.close_all()
            except Exception:
                pass

    def warn_on_pid_collision(self) -> None:
        """Workers are identified by PID only, so two hosts/containers sharing a PID would overwrite each other."""
        other = WorkerProcess.objects.filter(
            pid=self.pid,
            status="running",
            last_heartbeat__gte=django_tz.now() - timedelta(seconds=60),
        ).exclude(hostname=self.hostname)
        for row in other:
            logger.critical(
                "Another live worker on host %r uses the same PID (%d). Workers are tracked by PID, so their tasks "
                "and heartbeats will get mixed up. Run workers with distinct PIDs (e.g. `pid: host`/different "
                "PID namespaces).",
                row.hostname,
                self.pid,
            )

    def register_start(self) -> None:
        _safe_close_old_connections()
        self.warn_on_pid_collision()
        WorkerProcess.objects.update_or_create(
            pid=self.pid,
            defaults={
                "hostname": self.hostname,
                "worker_type": "general",
                "status": "running",
                "started_at": django_tz.now(),
                "last_heartbeat": django_tz.now(),
            },
        )
        WorkerProcess.cleanup_dead_workers()
        running_pids = list(WorkerProcess.objects.filter(status="running").values_list("pid", flat=True))
        other_running_pids = [p for p in running_pids if p != self.pid]
        stale_qs = TaskQueue.objects.filter(status=TaskQueue.Status.PROCESSING).exclude(
            worker_pid__in=other_running_pids
        )
        requeued, failed = TaskQueue.release_interrupted(
            stale_qs, reason="Worker stopped unexpectedly while running this task too many times."
        )
        if requeued or failed:
            logger.warning(
                "Found %d task(s) interrupted by a worker crash: %d re-queued, %d failed (too many attempts).",
                requeued + failed,
                requeued,
                failed,
            )
        try:
            from viewer.models import DownloadEvent

            stale_dl_qs = (
                DownloadEvent.objects.filter(
                    status=DownloadEvent.Status.IN_PROGRESS,
                )
                .exclude(download_url="")
                .exclude(worker_pid__in=other_running_pids)
            )
            stale_dl_qs.update(
                status=DownloadEvent.Status.QUEUED,
                worker_pid=None,
                progress=0.0,
                attempts=Greatest(F("attempts") - 1, 0),
            )
        except Exception as e:
            logger.warning("Failed to reset stale in-progress download events on start: %s", e)
        self.last_heartbeat_time = time.time()
        logger.info("Worker process registered with PID %d on %s", self.pid, self.hostname)

    def register_stop(self) -> None:
        try:
            from core.base.process_pool import shutdown_process_pool

            shutdown_process_pool(wait=True)
        except Exception:
            pass
        try:
            SchedulerState.objects.filter(worker_pid=self.pid).update(is_running=False)
        except Exception:
            pass
        try:
            _safe_close_old_connections()
            WorkerProcess.objects.filter(pid=self.pid).update(status="stopped", last_heartbeat=django_tz.now())
            logger.info("Worker process unregistered with PID %d", self.pid)
        except Exception as e:
            logger.warning("Failed to mark worker process as stopped: %s", e)

    TASK_CLAIM_LOCK_ID = 7_283_104_551

    def _lock_task_claims(self) -> None:
        """Take a transaction-scoped lock that serializes task claims across all workers."""
        if db.connection.vendor != "postgresql":
            return
        with db.connection.cursor() as cursor:
            cursor.execute("SELECT pg_advisory_xact_lock(%s)", [self.TASK_CLAIM_LOCK_ID])

    def claim_next_job(self) -> TaskQueue | None:
        try:
            self.prune_inactive_jobs()
            with transaction.atomic():
                # Only one worker at a time may decide which task types are busy and claim a task, otherwise two
                # workers can both see "not busy" and start two tasks of the same type.
                self._lock_task_claims()
                processing_types = set(
                    TaskQueue.objects.filter(status=TaskQueue.Status.PROCESSING).values_list("task_type", flat=True)
                )
                with self._jobs_lock:
                    processing_types.update(j.task_type for j in self.active_jobs.values())
                busy_types = expand_task_type_aliases(processing_types)

                qs = TaskQueue.startable().select_for_update(skip_locked=True)
                if busy_types:
                    qs = qs.exclude(task_type__in=busy_types)

                job = qs.order_by("priority", "created_at", "id").first()
                if job:
                    job.status = TaskQueue.Status.PROCESSING
                    job.started_at = django_tz.now()
                    job.worker_pid = self.pid
                    job.attempts += 1
                    job.save(update_fields=["status", "started_at", "worker_pid", "attempts"])
                    return job
        except Exception:
            logger.critical("Error while claiming next job:\n%s", traceback.format_exc())
        return None

    def start_job_thread(self, job: TaskQueue) -> threading.Thread:
        cancel_event = threading.Event()
        with self._jobs_lock:
            self.active_jobs[job.pk] = job
            self.active_job_activity[job.pk] = time.monotonic()
            self.active_cancel_events[job.pk] = cancel_event
            self.current_job = job
        thread = threading.Thread(
            name=f"worker_task_{job.task_type}_{job.pk}",
            target=self._run_job_thread,
            args=(job,),
            daemon=True,
        )
        with self._jobs_lock:
            self.active_threads[job.pk] = thread
        thread.start()
        return thread

    def _run_job_thread(self, job: TaskQueue) -> None:
        try:
            _safe_close_old_connections()
            self.execute_job(job)
        finally:
            with self._jobs_lock:
                self.active_threads.pop(job.pk, None)
                self.active_job_activity.pop(job.pk, None)
                self.active_cancel_events.pop(job.pk, None)
            self._job_finished_event.set()
            if not db.connection.in_atomic_block:
                try:
                    db.connections.close_all()
                except Exception:
                    pass

    def execute_job(self, job: TaskQueue) -> None:
        crawl_batch = job.options.get("crawl_batch") if isinstance(job.options, dict) else None
        batch_id = str(crawl_batch["id"]) if isinstance(crawl_batch, dict) and crawl_batch.get("id") else ""
        with log_context(source="worker", task_id=job.pk, batch_id=batch_id):
            self._execute_job_inner(job)

    def _execute_job_inner(self, job: TaskQueue) -> None:
        crawl_batch = job.options.get("crawl_batch") if isinstance(job.options, dict) else None
        batch_id = str(crawl_batch["id"]) if isinstance(crawl_batch, dict) and crawl_batch.get("id") else None
        batch_created_at = (
            str(crawl_batch["created_at"]) if isinstance(crawl_batch, dict) and crawl_batch.get("created_at") else None
        )
        if batch_id and isinstance(crawl_batch, dict):
            logger.info(
                "Starting execution of Task #%d (%s) [batch %s, block %s/%s], args: %s",
                job.pk,
                job.task_type,
                batch_id,
                crawl_batch.get("index", "?"),
                crawl_batch.get("total", "?"),
                job.args,
            )
        else:
            logger.info("Starting execution of Task #%d (%s), args: %s", job.pk, job.task_type, job.args)
        job.refresh_from_db()
        if job.status == TaskQueue.Status.CANCELLED:
            logger.info("Task #%d was cancelled before execution started; skipping.", job.pk)
            if batch_id:
                from workers.crawl_batch import finalize_crawl_batch_if_done

                finalize_crawl_batch_if_done(batch_id, batch_created_at)
            with self._jobs_lock:
                self.active_jobs.pop(job.pk, None)
                self.active_job_activity.pop(job.pk, None)
                self.active_threads.pop(job.pk, None)
                self.active_cancel_events.pop(job.pk, None)
                self.current_job = next(iter(self.active_jobs.values()), None)
            return

        cancel_ev = None
        with self._jobs_lock:
            self.active_jobs[job.pk] = job
            self.active_job_activity[job.pk] = time.monotonic()
            if job.pk not in self.active_cancel_events:
                self.active_cancel_events[job.pk] = threading.Event()
            cancel_ev = self.active_cancel_events[job.pk]
            self.current_job = job
        start_time = time.time()
        set_task_hooks(lambda: self.touch_job_activity(job.pk), lambda: cancel_ev is not None and cancel_ev.is_set())

        batch_collector = None
        delayed_for_ban = False
        # Saved to TaskQueue.result when the task completes; branches that know what they did set it.
        job_result: dict[str, Any] | None = None
        try:
            current_settings = deserialize_settings_options(self.settings, job.options)
            current_settings.activity_callback = lambda: self.touch_job_activity(job.pk)
            current_settings.cancel_event = cancel_ev
            current_settings.is_cancelled = lambda: (cancel_ev is not None and cancel_ev.is_set())
            current_settings.is_worker_process = True
            current_settings.current_task_type = job.task_type
            current_settings.current_task_id = job.pk
            current_settings.current_task_priority = job.priority
            if job.user:
                current_settings.archive_user = job.user
            if job.reason:
                current_settings.archive_reason = job.reason
            if job.event_action:
                current_settings.event_action = job.event_action

            if job.task_type in ("web_crawler", "webcrawler"):
                opts = job.options if isinstance(job.options, dict) else {}
                replace_parent_id = opts.get("replace_parent_archive_id")
                if replace_parent_id:
                    from core.workers.archive_work import ArchiveWorker

                    ArchiveWorker(current_settings, 4).delete_archive(
                        archive_id=int(replace_parent_id),
                        delete_archive=True,
                        delete_file=True,
                        mark_gallery_deleted=True,
                        user_reason=job.reason or "",
                        user=job.user,
                        force_local=True,
                    )
                from workers.crawl_batch import CrawlBatchCollector

                if batch_id:
                    batch_collector = CrawlBatchCollector(batch_id, task_pk=job.pk, suppress_summary_logs=True)
                else:
                    batch_collector = CrawlBatchCollector(
                        f"task-{job.pk}", task_pk=job.pk, suppress_summary_logs=False
                    )
                current_settings.crawl_batch_collector = batch_collector
                crawler = WebCrawler(current_settings)
                crawl_req_data = opts.get("crawl_request")
                if isinstance(crawl_req_data, dict):
                    from core.base.crawl_requests import WebCrawlRequest

                    web_request = WebCrawlRequest.from_payload(crawl_req_data, urls=job.args)
                    crawler.start_crawling(web_request)
                else:
                    crawler.start_crawling(job.args)
                from workers.crawl_batch import crawl_task_result

                job_result = crawl_task_result(job.args, batch_collector)
            elif job.task_type in ("gallery_creator", "gallery_worker", "create_galleries"):
                self.execute_gallery_creator(job, current_settings)
            elif job.task_type in ("gallery_updater", "update_galleries"):
                from core.web.gallery_updater import GalleryMetadataUpdater

                job_result = dataclasses.asdict(GalleryMetadataUpdater(current_settings).update(job.args))
            elif job.task_type in ("folder_crawler", "foldercrawler"):
                from core.local.foldercrawler import FolderCrawler

                folder_crawler = FolderCrawler(current_settings)
                opts = job.options if isinstance(job.options, dict) else {}
                crawl_req_data = opts.get("crawl_request")
                if isinstance(crawl_req_data, dict):
                    from core.base.crawl_requests import FolderCrawlRequest

                    folder_request = FolderCrawlRequest.from_payload(crawl_req_data, folders=job.args)
                    job_result = folder_crawler.start_crawling(folder_request)
                else:
                    job_result = folder_crawler.start_crawling(job.args)
            elif job.task_type in ("fileinfo_worker", "recalc_all_file_info", "calculate_missing_info", "recalc_info"):
                from core.workers.archive_work import ArchiveWorker
                from viewer.models import Archive
                if job.args:
                    archives = Archive.objects.filter(pk__in=job.args)
                elif job.task_type == "calculate_missing_info":
                    archives = Archive.objects.filter_by_missing_file_info()
                elif self.runs_on_all_archives(job, "recalc_all_file_info"):
                    archives = Archive.objects.all()
                else:
                    logger.warning("Task #%d (%s) has no archives and is not an 'all' task, nothing to do.", job.pk, job.task_type)
                    archives = Archive.objects.none()
                archive_worker = ArchiveWorker(current_settings, 4)
                full = bool(job.options.get("full", False)) if isinstance(job.options, dict) else False
                job_result = archive_worker.recalc_all_file_info(archives, force_local=True, full=full)
            elif job.task_type in ("thumbnails_worker", "regenerate_all_thumbs", "generate_missing_thumbs"):
                from core.workers.archive_work import ArchiveWorker
                from viewer.models import Archive
                if job.args:
                    archives = Archive.objects.filter(pk__in=job.args)
                elif job.task_type == "generate_missing_thumbs":
                    archives = Archive.objects.filter_by_missing_thumbnails()
                elif self.runs_on_all_archives(job, "regenerate_all_thumbs"):
                    archives = Archive.objects.all()
                else:
                    logger.warning("Task #%d (%s) has no archives and is not an 'all' task, nothing to do.", job.pk, job.task_type)
                    archives = Archive.objects.none()
                archive_worker = ArchiveWorker(current_settings, 4)
                job_result = archive_worker.regenerate_all_thumbs(archives, force_local=True)
            elif job.task_type in ("gallery_thumbnail_worker", "refetch_gallery_thumbnail"):
                from viewer.models import Gallery
                from viewer.utils.actions import event_log

                gallery_pks = [int(pk) for pk in job.args] if job.args else []
                fetched_count = 0
                failed_pks: list[int] = []
                for gallery in Gallery.objects.filter(pk__in=gallery_pks).order_by("pk"):
                    if current_settings.is_cancelled():
                        raise TaskCancelledError("Gallery thumbnail refetch cancelled")
                    current_settings.activity_callback()
                    if not gallery.thumbnail_url:
                        continue
                    success = gallery.fetch_thumbnail(force_redownload=True)
                    if success:
                        fetched_count += 1
                    else:
                        failed_pks.append(gallery.pk)
                    if job.user:
                        event_log(
                            job.user,
                            "REFETCH_THUMBNAIL",
                            content_object=gallery,
                            reason=job.reason or None,
                            result="success" if success else "failed",
                            data=gallery.get_thumbnail_url(),
                        )
                    logger.info(
                        "Refetching gallery: %s thumbnail from url: %s (success=%s)",
                        gallery.get_absolute_url(),
                        gallery.get_thumbnail_url(),
                        success,
                    )
                job_result = {
                    "fetched": fetched_count,
                    "failed": len(failed_pks),
                    "failed_gallery_ids": failed_pks[:200],
                }
            elif job.task_type in ("extract_worker", "extract_archives"):
                from core.workers.archive_work import ArchiveWorker
                from viewer.models import Archive
                extract_archives_qs = Archive.objects.filter(pk__in=job.args) if job.args else Archive.objects.none()
                resized = bool(job.options.get("resized", False)) if isinstance(job.options, dict) else False
                archive_worker = ArchiveWorker(current_settings, 4)
                job_result = archive_worker.extract_archives(
                    extract_archives_qs, resized=resized, user=job.user, force_local=True
                )
            elif job.task_type in ("reduce_worker", "reduce_archives", "reduce_archive"):
                from core.workers.archive_work import ArchiveWorker
                from viewer.models import Archive
                reduce_archives_qs = Archive.objects.filter(pk__in=job.args) if job.args else Archive.objects.none()
                archive_worker = ArchiveWorker(current_settings, 4)
                job_result = archive_worker.reduce_archives(reduce_archives_qs, user=job.user, force_local=True)
            elif job.task_type in ("calculate_sha1_worker", "calculate_images_sha1"):
                from core.workers.archive_work import ArchiveWorker
                from viewer.models import Archive
                sha1_archives_qs = Archive.objects.filter(pk__in=job.args) if job.args else Archive.objects.none()
                archive_worker = ArchiveWorker(current_settings, 4)
                job_result = archive_worker.calculate_images_sha1(sha1_archives_qs, user=job.user, force_local=True)
            elif job.task_type == "fill_image_data_worker":
                from core.workers.archive_work import ArchiveWorker
                from viewer.models import Archive
                fill_archives_qs = Archive.objects.filter(pk__in=job.args) if job.args else Archive.objects.none()
                archive_worker = ArchiveWorker(current_settings, 4)
                job_result = archive_worker.fill_missing_image_data(fill_archives_qs, user=job.user, force_local=True)
            elif job.task_type == "flatten_nested_worker":
                from core.workers.archive_work import ArchiveWorker
                from viewer.models import Archive
                flatten_qs = Archive.objects.filter(pk__in=job.args) if job.args else Archive.objects.none()
                archive_worker = ArchiveWorker(current_settings, 4)
                job_result = archive_worker.flatten_nested_archives(flatten_qs, user=job.user, force_local=True)
            elif job.task_type == "fix_page_order_worker":
                from core.workers.archive_work import ArchiveWorker
                from viewer.models import Archive
                order_qs = Archive.objects.filter(pk__in=job.args) if job.args else Archive.objects.none()
                archive_worker = ArchiveWorker(current_settings, 4)
                job_result = archive_worker.fix_page_order(order_qs, user=job.user, force_local=True)
            elif job.task_type in ("convert_archive_worker", "check_and_convert_filetype", "convert_archive"):
                from core.workers.archive_work import ArchiveWorker
                from viewer.models import Archive
                convert_archives_qs = Archive.objects.filter(pk__in=job.args) if job.args else Archive.objects.none()
                archive_worker = ArchiveWorker(current_settings, 4)
                job_result = archive_worker.check_and_convert_filetype(
                    convert_archives_qs, user=job.user, force_local=True
                )
            elif job.task_type in ("clone_archive_worker", "clone_plus", "clone_archive"):
                from core.workers.archive_work import ArchiveWorker
                opts = job.options if isinstance(job.options, dict) else {}
                archive_id = self.required_archive_id(job)
                archive_worker = ArchiveWorker(current_settings, 4)
                job_result = archive_worker.clone_archive(
                    archive_id=archive_id,
                    sha1_list=opts.get("sha1_list"),
                    run_image_tool=bool(opts.get("run_image_tool", False)),
                    bin_original=bool(opts.get("bin_original", False)),
                    user_reason=opts.get("user_reason", "") or job.reason or "",
                    user=job.user,
                    force_local=True,
                )
            elif job.task_type in ("split_archive_worker", "split_archive", "split_archives"):
                from core.workers.archive_work import ArchiveWorker
                opts = job.options if isinstance(job.options, dict) else {}
                archive_id = self.required_archive_id(job)
                archive_worker = ArchiveWorker(current_settings, 4)
                job_result = archive_worker.split_archive(
                    archive_id=archive_id,
                    cleaned_data=opts.get("cleaned_data"),
                    split_nested=bool(opts.get("split_nested", False)),
                    bin_original=bool(opts.get("bin_original", False)),
                    user_reason=opts.get("user_reason", "") or job.reason or "",
                    user=job.user,
                    force_local=True,
                )
            elif job.task_type in ("mark_similar_worker", "mark_similar_archives", "mark_similar"):
                from core.workers.archive_work import ArchiveWorker
                from viewer.models import Archive
                opts = job.options if isinstance(job.options, dict) else {}
                use_recycled = bool(opts.get("use_recycled", False))
                archives_qs = Archive.objects.filter(pk__in=job.args) if job.args else Archive.objects.none()
                archive_worker = ArchiveWorker(current_settings, 4)
                job_result = archive_worker.mark_similar_archives(
                    archives_qs, use_recycled=use_recycled, user=job.user, force_local=True
                )
            elif job.task_type in ("delete_archive_worker", "delete_archive", "delete_archives"):
                from core.workers.archive_work import ArchiveWorker
                opts = job.options if isinstance(job.options, dict) else {}
                archive_ids = [int(pk) for pk in job.args] if job.args else []
                if not archive_ids:
                    self.required_archive_id(job)
                archive_worker = ArchiveWorker(current_settings, 4)
                for archive_id in archive_ids:
                    if current_settings.is_cancelled():
                        raise TaskCancelledError("Delete archive task cancelled")
                    archive_worker.delete_archive(
                        archive_id=archive_id,
                        delete_zipped=bool(opts.get("delete_zipped", False)),
                        delete_archive=bool(opts.get("delete_archive", False)),
                        delete_file=bool(opts.get("delete_file", False)),
                        delete_gallery=bool(opts.get("delete_gallery", False)),
                        mark_gallery_deleted=bool(opts.get("mark_gallery_deleted", False)),
                        mark_gallery_denied=bool(opts.get("mark_gallery_denied", False)),
                        user_reason=opts.get("user_reason", "") or job.reason or "",
                        user=job.user,
                        force_local=True,
                    )
                job_result = {"deleted": len(archive_ids)}
            elif job.task_type in ("cold_storage_offload_worker", "cold_storage_restore_worker"):
                from viewer.services.cold_storage import RESTORE_TASK, run_transfer_task, transfer_task_result

                transfer_archive_id = self.required_archive_id(job)
                transfer = run_transfer_task(
                    transfer_archive_id,
                    restore=job.task_type == RESTORE_TASK,
                    user=job.user,
                    reason=job.reason or "",
                    activity_cb=current_settings.activity_callback,
                )
                job_result = transfer_task_result(transfer_archive_id, transfer)
            elif job.task_type in ("publish_worker", "publish_archives", "set_all_hidden_as_public"):
                from core.workers.archive_work import ArchiveWorker
                from viewer.models import Archive
                if job.args:
                    publish_archives_qs = Archive.objects.filter(pk__in=job.args)
                elif job.task_type == "set_all_hidden_as_public":
                    publish_archives_qs = Archive.objects.filter(gallery__hidden=True)
                else:
                    publish_archives_qs = Archive.objects.none()
                archive_worker = ArchiveWorker(current_settings, 4)
                job_result = archive_worker.publish_archives(
                    publish_archives_qs,
                    reason=job.reason or "",
                    user=job.user,
                    force_local=True,
                )
            elif job.task_type in ("contextual_extractor_worker", "extract_contextual_info"):
                from core.workers.archive_work import ArchiveWorker
                from viewer.models import Archive
                ctx_archives_qs = Archive.objects.filter(pk__in=job.args) if job.args else Archive.objects.none()
                archive_worker = ArchiveWorker(current_settings, 4)
                job_result = archive_worker.extract_contextual_info(
                    ctx_archives_qs,
                    reason=job.reason or "",
                    user=job.user,
                    force_local=True,
                )
                if current_settings.is_cancelled():
                    raise TaskCancelledError("Contextual extraction task cancelled")
            elif job.task_type in ("match_unmatched_worker", "web_match_worker", "generate_possible_matches_internally", "generate_matches"):
                opts = job.options if isinstance(job.options, dict) else {}
                if "cutoff" in opts or "max_matches" in opts or "clear_title" in opts or "provider_filter" in opts:
                    from core.workers.archive_work import ArchiveWorker
                    from viewer.models import Archive
                    match_archives = Archive.objects.filter(pk__in=job.args) if job.args else Archive.objects.none()
                    archive_worker = ArchiveWorker(current_settings, 4)
                    archive_worker.generate_matches(
                        archives=match_archives,
                        clear_title=bool(opts.get("clear_title", False)),
                        provider_filter=opts.get("provider_filter", ""),
                        cutoff=float(opts.get("cutoff", 0.4)),
                        max_matches=int(opts.get("max_matches", 10)),
                        user=job.user,
                        force_local=True,
                        auto_link=bool(opts.get("auto_link", False)),
                        auto_link_cutoff=(
                            float(opts["auto_link_cutoff"]) if opts.get("auto_link_cutoff") is not None else None
                        ),
                    )
                else:
                    from viewer.utils.matching import generate_possible_matches_for_archives
                    from viewer.models import Archive
                    legacy_archives = Archive.objects.filter(pk__in=job.args) if job.args else None
                    kwargs = opts.get("matching_kwargs", {})
                    generate_possible_matches_for_archives(legacy_archives, **kwargs)
            elif job.task_type in ("web_search_worker", "search_wanted_galleries_provider_titles"):
                from viewer.utils.matching import create_matches_wanted_galleries_from_providers
                from viewer.models import WantedGallery
                results = WantedGallery.objects.filter(pk__in=job.args) if job.args else WantedGallery.objects.eligible_to_search()
                provider = job.options.get("provider", "")
                kwargs = job.options.get("matching_kwargs", {})
                create_matches_wanted_galleries_from_providers(results, provider, **kwargs)
            elif job.task_type in ("wanted_local_search_worker", "wanted_galleries_possible_matches"):
                from viewer.models import WantedGallery
                opts = job.options if isinstance(job.options, dict) else {}
                mode = opts.get("mode", "possible_matches")
                if mode == "rule_matches":
                    provider_filter = str(opts.get("provider_filter", ""))
                    wanted_qs = WantedGallery.objects.filter(pk__in=job.args) if job.args else WantedGallery.objects.none()
                    matched_total = 0
                    for wg in wanted_qs:
                        if current_settings.is_cancelled():
                            raise TaskCancelledError("Wanted rule match task cancelled")
                        current_settings.activity_callback()
                        wg.create_gallery_matches_internally(provider_filter=provider_filter)
                        matched_total += wg.possible_matches.count()
                    job_result = {"mode": mode, "wanted_count": wanted_qs.count(), "possible_matches": matched_total}
                elif mode == "found_matches":
                    wanted_qs = WantedGallery.objects.filter(pk__in=job.args) if job.args else WantedGallery.objects.none()
                    found_total = 0
                    for wg in wanted_qs:
                        if current_settings.is_cancelled():
                            raise TaskCancelledError("Wanted found match task cancelled")
                        current_settings.activity_callback()
                        wg.create_found_galleries_internally()
                        found_total += wg.found_galleries.count()
                    job_result = {"mode": mode, "wanted_count": wanted_qs.count(), "found_galleries": found_total}
                else:
                    from viewer.utils.matching import create_matches_wanted_galleries_from_providers_internal
                    results = WantedGallery.objects.filter(pk__in=job.args) if job.args else WantedGallery.objects.eligible_to_search()
                    kwargs = opts.get("matching_kwargs", {})
                    create_matches_wanted_galleries_from_providers_internal(results, **kwargs)
            elif job.task_type in ("match_unmatched_gallery_groups_worker",):
                from viewer.utils.matching import generate_possible_matches_for_gallery_match_groups
                from viewer.models import GalleryMatchGroup
                groups = GalleryMatchGroup.objects.filter(pk__in=job.args) if job.args else GalleryMatchGroup.objects.all()
                kwargs = job.options.get("matching_kwargs", {})
                generate_possible_matches_for_gallery_match_groups(groups, **kwargs)
            elif job.task_type in ("database_prune", "prune_database"):
                from viewer.services.retention import prune_database
                options = job.options if isinstance(job.options, dict) else {}
                entity = options.get("entity", "all")
                days_override = options.get("days")
                dry_run = bool(options.get("dry_run", False))
                chunk_size = options.get("chunk_size")
                res = prune_database(
                    settings_obj=current_settings,
                    entity=entity,
                    days_override=days_override,
                    dry_run=dry_run,
                    chunk_size=chunk_size,
                    user=job.user,
                )
                logger.info("Task #%d pruned database: %s", job.pk, res)
                job_result = res
            elif job.task_type in ("auto_wanted_worker",):
                from viewer.models import AutoWantedSource
                from viewer.services.auto_wanted import run_sources

                pks = [int(pk) for pk in job.args] if job.args else []
                by_pk = AutoWantedSource.objects.in_bulk(pks)
                job_result = run_sources(
                    current_settings,
                    [by_pk[pk] for pk in pks if pk in by_pk],
                    is_cancelled=current_settings.is_cancelled,
                    activity_cb=current_settings.activity_callback,
                )
            elif job.task_type in ("archive_file_check",):
                from viewer.services.archive_file_check import run_file_check
                options = job.options if isinstance(job.options, dict) else {}
                check_id = options.get("check_id") or (job.args[0] if job.args else None)
                if not check_id:
                    raise ValueError("archive_file_check task has no check id")
                check = run_file_check(
                    int(check_id),
                    activity_cb=current_settings.activity_callback,
                    is_cancelled=current_settings.is_cancelled,
                )
                job_result = file_check_result(check)
            elif job.task_type in ("archive_analysis",):
                from viewer.services.archive_analysis import run_analysis
                options = job.options if isinstance(job.options, dict) else {}
                run_id = options.get("run_id") or (job.args[0] if job.args else None)
                if not run_id:
                    raise ValueError("archive_analysis task has no run id")
                analysis_run = run_analysis(
                    int(run_id),
                    activity_cb=current_settings.activity_callback,
                    is_cancelled=current_settings.is_cancelled,
                    settings_override=current_settings,
                )
                job_result = archive_analysis_result(analysis_run)
            elif job.task_type in ("recreate_archive_worker",):
                from viewer.services.archive_recreation import run_recreation_task

                options = job.options if isinstance(job.options, dict) else {}
                job_result = run_recreation_task(
                    [int(pk) for pk in job.args] if job.args else [],
                    options,
                    user=job.user,
                    task=job,
                    activity_cb=current_settings.activity_callback,
                    is_cancelled=current_settings.is_cancelled,
                    settings_override=current_settings,
                )
            elif job.task_type in ("archive_ingest_optimize",):
                from viewer.services.archive_recreation import run_ingest_task

                options = job.options if isinstance(job.options, dict) else {}
                job_result = run_ingest_task(
                    [int(pk) for pk in job.args] if job.args else [],
                    source=str(options.get("source") or ""),
                    task=job,
                    activity_cb=current_settings.activity_callback,
                    settings_override=current_settings,
                )
            elif job.task_type in ("archive_batch_worker",):
                from workers.batch_tasks import run_archive_batch_task

                options = job.options if isinstance(job.options, dict) else {}
                job_result = run_archive_batch_task(
                    archive_pks=[int(pk) for pk in job.args] if job.args else [],
                    options=options,
                    settings_obj=current_settings,
                    user=job.user,
                    reason=job.reason or "",
                )
            elif job.task_type in ("gallery_batch_worker",):
                from workers.batch_tasks import run_gallery_batch_task

                options = job.options if isinstance(job.options, dict) else {}
                job_result = run_gallery_batch_task(
                    gallery_pks=[int(pk) for pk in job.args] if job.args else [],
                    options=options,
                    settings_obj=current_settings,
                    user=job.user,
                    reason=job.reason or "",
                )
            elif job.task_type in ("reconcile_downloads_worker", "reconcile_downloads"):
                from viewer.utils.downloads import reconcile_downloads

                options = job.options if isinstance(job.options, dict) else {}
                job_result = reconcile_downloads(
                    dry_run=bool(options.get("dry_run", False)),
                    requeue_failed=bool(options.get("requeue_failed", True)),
                    recycle_orphaned=bool(options.get("recycle_orphaned", True)),
                    recycle_failed=bool(options.get("recycle_failed", True)),
                    check_disk=bool(options.get("check_disk", True)),
                    settings=current_settings,
                )
            elif job.task_type in ("media_cleanup_worker", "cleanup_media_dirs"):
                from viewer.services.media_cleanup import DEFAULT_MIN_AGE_SECONDS, cleanup_empty_media_dirs

                options = job.options if isinstance(job.options, dict) else {}
                job_result = cleanup_empty_media_dirs(
                    dry_run=bool(options.get("dry_run", False)),
                    min_age_seconds=float(options.get("min_age_seconds", DEFAULT_MIN_AGE_SECONDS)),
                    activity_cb=current_settings.activity_callback,
                    is_cancelled=current_settings.is_cancelled,
                )
            elif job.task_type == "zip_members_backfill_worker":
                from viewer.services.archive_page_order import ArchivePageOrderService

                job_result = ArchivePageOrderService.backfill_all(
                    activity_cb=current_settings.activity_callback,
                    is_cancelled=current_settings.is_cancelled,
                )
            elif job.task_type == "image_sizes_backfill_worker":
                from viewer.services.image_sizes import backfill_image_sizes

                job_result = backfill_image_sizes(
                    activity_cb=current_settings.activity_callback,
                    is_cancelled=current_settings.is_cancelled,
                )
            elif job.task_type in ("elasticsearch_maintenance",):
                from viewer.services.elasticsearch_maintenance import run_task as run_elasticsearch_maintenance

                options = job.options if isinstance(job.options, dict) else {}
                job_result = run_elasticsearch_maintenance(job.pk, options, current_settings)
            elif job.task_type in ("update_provider_wanted_worker",):
                from workers.batch_tasks import run_update_provider_wanted_task

                options = job.options if isinstance(job.options, dict) else {}
                job_result = run_update_provider_wanted_task(
                    options=options,
                    settings_obj=current_settings,
                    user=job.user,
                )
            elif job.task_type in ("send_email_worker",):
                from workers.batch_tasks import run_send_email_task

                options = job.options if isinstance(job.options, dict) else {}
                job_result = run_send_email_task(options=options, settings_obj=current_settings)
            else:
                raise ValueError(f"Unknown task_type: {job.task_type!r}")

            job.refresh_from_db()
            if job.status == TaskQueue.Status.PROCESSING:
                job.status = TaskQueue.Status.COMPLETED
                job.finished_at = django_tz.now()
                # Handlers return plain dicts. Anything else (a mocked handler, a model instance...) isn't a summary.
                job.result = job_result if isinstance(job_result, dict) else None
                job.save(update_fields=["status", "finished_at", "result"])
                duration = time.time() - start_time
                logger.info("Finished Task #%d successfully in %.2fs", job.pk, duration)

        except TaskCancelledError as e:
            duration = time.time() - start_time
            logger.info("Task #%d stopped promptly due to cancellation (%.2fs): %s", job.pk, duration, e)
        except ProviderBannedError as e:
            delayed_for_ban = True
            self.delay_banned_job(job, e)
        except TaskFailedError as e:
            duration = time.time() - start_time
            logger.warning("Task #%d failed after %.2fs: %s", job.pk, duration, e)
            try:
                job.mark_failed(str(e))
            except Exception:
                logger.critical("Failed to save error state for Task #%d", job.pk)
        except Exception as e:
            duration = time.time() - start_time
            logger.critical("Error executing Task #%d:\n%s", job.pk, traceback.format_exc())
            try:
                job.mark_failed(str(e), traceback.format_exc())
            except Exception:
                logger.critical("Failed to save error state for Task #%d", job.pk)
        finally:
            if batch_id and not delayed_for_ban:
                try:
                    from workers.crawl_batch import finalize_crawl_batch_if_done, record_task_batch_stats

                    if batch_collector is not None:
                        record_task_batch_stats(job.pk, batch_collector)
                    finalize_crawl_batch_if_done(batch_id, batch_created_at)
                except Exception:
                    logger.warning("Failed to finalize crawl batch %s after Task #%d", batch_id, job.pk, exc_info=True)
            clear_task_hooks()
            with self._jobs_lock:
                self.active_jobs.pop(job.pk, None)
                self.active_job_activity.pop(job.pk, None)
                self.active_cancel_events.pop(job.pk, None)
                self.current_job = next(iter(self.active_jobs.values()), None)

    def delay_banned_job(self, job: TaskQueue, error: ProviderBannedError) -> None:
        """Put a task that hit a long provider ban back in the queue, to start after the ban.

        Waiting for the ban isn't the task's fault, so it doesn't use up one of its attempts.
        """
        not_before = django_tz.now() + timedelta(seconds=error.retry_after)
        logger.warning("Task #%d (%s) delayed until %s: %s", job.pk, job.task_type, not_before.isoformat(), error)
        try:
            TaskQueue.objects.filter(pk=job.pk, status=TaskQueue.Status.PROCESSING).update(
                status=TaskQueue.Status.PENDING,
                worker_pid=None,
                not_before=not_before,
                error_message=str(error),
                attempts=Greatest(F("attempts") - 1, 0),
            )
        except Exception:
            logger.critical("Failed to delay banned Task #%d", job.pk, exc_info=True)

    @staticmethod
    def runs_on_all_archives(job: TaskQueue, all_task_type: str) -> bool:
        """An archive task without archive ids only means "every archive" if it says so explicitly."""
        opts = job.options if isinstance(job.options, dict) else {}
        return bool(opts.get("all")) or job.task_type == all_task_type

    @staticmethod
    def required_archive_id(job: TaskQueue) -> int:
        if not job.args:
            raise ValueError(f"Task {job.task_type!r} requires an archive id in its arguments")
        return int(job.args[0])

    def execute_gallery_creator(self, job: TaskQueue, current_settings: Settings) -> None:
        from collections import defaultdict
        from core.base.types import GalleryData
        from viewer.models import WantedGallery

        current_settings.is_worker_process = True
        current_settings.current_task_type = "gallery_creator"
        current_settings.current_task_id = job.pk
        current_settings.dispatch_gallery_creation = False

        provider_name = job.options.get("provider", "panda") if isinstance(job.options, dict) else "panda"
        force_provider = bool(job.options.get("force_provider", False)) if isinstance(job.options, dict) else False
        raw_galleries = job.options.get("galleries_data", []) if isinstance(job.options, dict) else []
        raw_wanted = job.options.get("gallery_wanted_lists", {}) if isinstance(job.options, dict) else {}

        gallery_data_list = [GalleryData.from_dict(d) for d in raw_galleries]

        all_wanted_ids = {wg_id for id_list in raw_wanted.values() for wg_id in id_list if isinstance(wg_id, int)}
        wanted_map = {}
        if all_wanted_ids:
            wanted_map = {wg.pk: wg for wg in WantedGallery.objects.filter(pk__in=all_wanted_ids)}

        gallery_wanted_lists: dict[str, list[WantedGallery]] = defaultdict(list)
        for gid, id_list in raw_wanted.items():
            gallery_wanted_lists[gid] = [wanted_map[wg_id] for wg_id in id_list if wg_id in wanted_map]

        parsers = current_settings.provider_context.get_parsers(current_settings, filter_names=[provider_name])
        if not parsers:
            all_parsers = current_settings.provider_context.get_parsers(current_settings)
            parsers = [p for p in all_parsers if p.name == provider_name]

        if not parsers:
            raise ValueError(f"No parser found for provider '{provider_name}' in gallery_creator task #{job.pk}")

        parser = parsers[0]

        if gallery_data_list:
            valid_galleries = []
            for g in gallery_data_list:
                discarded = False
                if hasattr(parser, "discard_gallery_by_internal_checks"):
                    try:
                        discard_approved, discard_message = parser.discard_gallery_by_internal_checks(
                            gallery_id=g.gid, link=g.link or ""
                        )
                        if isinstance(discard_approved, bool) and discard_approved:
                            logger.info("gallery_creator Task #%d: %s", job.pk, discard_message)
                            discarded = True
                    except Exception as e:
                        logger.warning("Error checking discard status for gallery %s (GID: %s): %s", g.title, g.gid, e)
                if not discarded:
                    valid_galleries.append(g)

            if not valid_galleries:
                logger.info(
                    "gallery_creator Task #%d: All %d galleries already exist or were discarded, skipping execution.",
                    job.pk,
                    len(gallery_data_list),
                )
                return
            gallery_data_list = valid_galleries

        logger.info(
            "Executing gallery_creator for %d galleries (provider: %s) in Task #%d",
            len(gallery_data_list),
            provider_name,
            job.pk,
        )
        parser.pass_gallery_data_to_downloaders(
            gallery_data_list,
            gallery_wanted_lists,
            force_provider=force_provider,
        )

    def start_schedulers_if_enabled(self) -> None:
        if not self.enable_schedulers:
            return
        logger.info("Initializing schedulers in worker process...")
        self.settings.is_worker_process = True
        self.settings.workers.start_workers(self.settings, start_threads=True)

        # Clear any lingering / stale commands from previous dead worker sessions
        try:
            SchedulerState.objects.exclude(command_requested="").update(command_requested="", command_arg="")
        except Exception as e:
            logger.warning("Failed to clear stale scheduler commands: %s", e)

        if self.force_start_schedulers:
            logger.info("Force-starting all schedulers on worker startup (--all-schedulers)...")
            for s in self.settings.workers.get_active_initialized_workers():
                if not s.is_running_locally():
                    s.start_running(force_local=True)
                    logger.info("Started scheduler '%s' (timer: %.1fs)", s.thread_name, s.timer)
        elif self.schedulers_to_start:
            for s in self.settings.workers.get_active_initialized_workers():
                if s.thread_name in self.schedulers_to_start and not s.is_running_locally():
                    s.start_running(force_local=True)
                    logger.info("Started scheduler '%s' (timer: %.1fs)", s.thread_name, s.timer)

        self.sync_schedulers_state()

    def stop_schedulers_if_enabled(self) -> None:
        if not self.enable_schedulers:
            return
        logger.info("Stopping schedulers in worker process...")
        self.settings.workers.command_workers_to_stop()
        try:
            SchedulerState.objects.filter(worker_pid=self.pid).update(is_running=False)
        except Exception:
            pass

    def revert_interrupted_jobs(self, jobs: list[TaskQueue]) -> None:
        """Hand back tasks that were still running at a clean shutdown. This doesn't count as an attempt."""
        for active_job in jobs:
            try:
                _safe_close_old_connections()
                reverted = TaskQueue.objects.filter(pk=active_job.pk, status=TaskQueue.Status.PROCESSING).update(
                    status=TaskQueue.Status.PENDING,
                    worker_pid=None,
                    attempts=Greatest(F("attempts") - 1, 0),
                )
                if reverted:
                    logger.info("Reverted interrupted Task #%d back to PENDING", active_job.pk)
            except Exception:
                logger.warning("Could not revert interrupted Task #%s", active_job.pk, exc_info=True)

    def _loaded_config_generation(self) -> int | None:
        generation = getattr(self.settings, "config_generation", None)
        return generation if isinstance(generation, int) else None

    def refresh_settings(self, force: bool = False) -> None:
        """Reload settings.yaml if it was applied from the web UI (``ConfigGeneration``), and apply the crawler
        defaults saved there (``CrawlerDefaults``). Only from the main loop: job threads copy these settings."""
        try:
            from viewer.services.config_reload import check_config_reload
            from viewer.services.crawler_defaults import refresh_crawler_defaults

            check_config_reload(self.settings, force=force)
            if refresh_crawler_defaults(self.settings, force=force):
                logger.info("Applied the crawler defaults saved from the web UI.")
        except Exception:
            logger.exception("Could not refresh the settings")

    def run(self) -> None:
        self.setup_signals()
        self.register_start()
        self.running = True

        if self.enable_schedulers:
            self.start_schedulers_if_enabled()

        self.start_heartbeat_thread()
        logger.info("Worker loop started. Waiting for tasks...")

        try:
            while self.running:
                self.update_heartbeat()
                self.check_scheduler_commands()
                # The schedulers running in this process read the same settings object.
                self.refresh_settings()
                while self.running:
                    job = self.claim_next_job()
                    if job:
                        # The task options are the differences from the web server's base settings: use the same base.
                        self.refresh_settings(force=True)
                        self.start_job_thread(job)
                    else:
                        break
                if not self.running:
                    break
                _safe_close_old_connections()
                self._job_finished_event.wait(timeout=self.poll_interval)
                self._job_finished_event.clear()
        finally:
            self.stop_heartbeat_thread()
            with self._jobs_lock:
                interrupted_jobs = list(self.active_jobs.values())
            if self.current_job and all(j.pk != self.current_job.pk for j in interrupted_jobs):
                interrupted_jobs.append(self.current_job)
            self.revert_interrupted_jobs(interrupted_jobs)

            if self.enable_schedulers:
                self.stop_schedulers_if_enabled()

            self.register_stop()
            logger.info("Worker loop ended.")
            flush_all_db_log_handlers(timeout=5.0)
            try:
                if not db.connection.in_atomic_block:
                    for conn in db.connections.all(initialized_only=False):
                        if hasattr(conn, "close_pool"):
                            try:
                                conn.close_pool()
                            except Exception:
                                pass
                    db.connections.close_all()
            except Exception:
                pass

        if getattr(self, "should_restart", False):
            self._restart_process()

    def _restart_process(self) -> None:
        logger.info("Restarting worker runner process (PID %d) via execv...", os.getpid())
        try:
            for conn in db.connections.all(initialized_only=False):
                if hasattr(conn, "close_pool"):
                    try:
                        conn.close_pool()
                    except Exception:
                        pass
            db.connections.close_all()
        except Exception:
            pass
        try:
            os.execv(sys.executable, [sys.executable] + sys.argv)
        except Exception as e:
            logger.error("Failed to execv on restart: %s. Exiting cleanly.", e)
            sys.exit(0)
