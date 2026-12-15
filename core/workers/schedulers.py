import threading
import logging
import weakref

import datetime
import traceback

import django.utils.timezone as django_tz

from core.base.log_context import log_context
from core.base.setup import Settings
logger = logging.getLogger(__name__)


class BaseScheduler:

    thread_name = "task"

    def __init__(self, settings: Settings, web_queue=None, timer=1, pk=None) -> None:
        self.settings = settings
        # Each job thread gets its own stop event (see ``stop``), so a thread that was asked to stop keeps seeing
        # its event set even after a new thread was started (force run, restart).
        self._stop_event = threading.Event()
        self._thread_stop_events: "weakref.WeakKeyDictionary[threading.Thread, threading.Event]" = (
            weakref.WeakKeyDictionary()
        )
        self._start_lock = threading.Lock()
        self.web_queue = web_queue
        self.original_timer = timer
        self.timer = self.timer_to_seconds(timer)
        self.job_thread: threading.Thread | None = None
        self.last_run: datetime.datetime | None = None
        self.force_run_once: bool = False
        self.pk = pk

    @property
    def stop(self) -> threading.Event:
        """The stop event of the calling job thread; from any other thread, the one of the newest job thread."""
        return self._thread_stop_events.get(threading.current_thread(), self._stop_event)

    @stop.setter
    def stop(self, event: threading.Event) -> None:
        self._stop_event = event

    @staticmethod
    def timer_to_seconds(timer: float) -> float:
        return timer * 60 * 60

    def wait_until_next_run(self) -> float:
        if self.force_run_once:
            self.force_run_once = False
            return 0
        if self.last_run:
            seconds_until = (
                self.last_run + datetime.timedelta(seconds=int(self.timer)) - django_tz.now()
            ).total_seconds()
        else:
            seconds_until = 0
        if seconds_until < 0:
            seconds_until = 0
        return seconds_until

    def update_last_run(self, last_run: datetime.datetime, persist: bool = True) -> None:
        self.last_run = last_run
        if not persist:
            return
        try:
            from workers.models import SchedulerState
            next_run = last_run + datetime.timedelta(seconds=self.timer)
            SchedulerState.objects.filter(name=self.thread_name).update(last_run=last_run, next_run=next_run)
        except Exception:
            pass

    def report_error(self, error: BaseException | str) -> None:
        """Tell the rest of the app (notifications) that a run of this scheduler failed. Never raises."""
        if isinstance(error, BaseException):
            error = "{}: {}".format(type(error).__name__, error)
        try:
            from viewer.signals import scheduler_error

            scheduler_error.send(sender=type(self), name=self.thread_name, error=error)
        except Exception:
            logger.warning("Could not send the scheduler error signal for %s", self.thread_name, exc_info=True)

    def job_container(
        self, previous_thread: threading.Thread | None = None, stop_event: threading.Event | None = None
    ) -> None:
        # A previous job thread that was asked to stop may still be in the middle of a run: wait for it, so two
        # runs of the same scheduler never overlap.
        with log_context(source="scheduler", scheduler_name=self.thread_name):
            if previous_thread is not None and previous_thread is not threading.current_thread():
                if previous_thread.is_alive():
                    logger.info("Scheduler %s: waiting for the previous run to finish", self.thread_name)
                while previous_thread.is_alive():
                    previous_thread.join(timeout=1)
                    if stop_event is not None and stop_event.is_set():
                        return
            try:
                self.job()
            except BaseException as e:
                logger.critical(traceback.format_exc())
                if isinstance(e, Exception):
                    self.report_error("The scheduler stopped: {}: {}".format(type(e).__name__, e))
            finally:
                from django.db import connections
                connections.close_all()

    def job(self) -> None:
        raise NotImplementedError

    def _is_local_worker(self, force_local: bool) -> bool:
        return force_local or bool(getattr(self.settings, "is_worker_process", False))

    def is_running_locally(self) -> bool:
        """Check if this scheduler's thread is alive in the current process."""
        return bool(self.job_thread is not None and self.job_thread.is_alive() and not self.stop.is_set())

    def is_running(self) -> bool:
        """Check if scheduler is running locally or in a background worker process."""
        if self.is_running_locally():
            return True
        try:
            from workers.models import SchedulerState
            return SchedulerState.is_scheduler_running(self.thread_name)
        except Exception:
            return False

    def start_running(self, timer=None, force_local: bool = False) -> None:
        """Start running the scheduler. If in web process, requests the worker process to start it."""
        if self._is_local_worker(force_local):
            # The runner can process commands from two threads (main loop and heartbeat): check and start together.
            with self._start_lock:
                if self.is_running_locally():
                    return

                try:
                    from workers.models import SchedulerState
                    state = SchedulerState.objects.filter(name=self.thread_name).first()
                    if state and state.last_run:
                        self.last_run = state.last_run
                except Exception:
                    pass

                if timer:
                    self.timer = self.timer_to_seconds(timer)
                previous_thread = self.job_thread
                stop_event = threading.Event()
                job_thread = threading.Thread(
                    name=self.thread_name,
                    target=self.job_container,
                    args=(previous_thread if previous_thread is not None and previous_thread.is_alive() else None,
                          stop_event),
                )
                job_thread.daemon = True
                self._thread_stop_events[job_thread] = stop_event
                self._stop_event = stop_event
                self.job_thread = job_thread
                job_thread.start()

            try:
                from workers.models import SchedulerState
                SchedulerState.objects.update_or_create(
                    name=self.thread_name,
                    defaults={
                        "is_running": True,
                        "cycle_timer": self.timer,
                        "last_heartbeat": django_tz.now(),
                        "command_requested": "",
                    },
                )
            except Exception:
                pass
        else:
            try:
                from workers.models import SchedulerState
                timer_arg = str(timer) if timer else ""
                SchedulerState.request_command(self.thread_name, "start", timer_arg)
                logger.info("Requested worker process to start scheduler '%s'", self.thread_name)
            except Exception as e:
                logger.warning("Failed to dispatch scheduler start command: %s", e)

    def stop_running(self, force_local: bool = False) -> None:
        """Stop running the scheduler. If in web process, requests the worker process to stop it."""
        if self._is_local_worker(force_local):
            self._stop_event.set()
            try:
                from workers.models import SchedulerState
                SchedulerState.objects.filter(name=self.thread_name).update(is_running=False, command_requested="")
            except Exception:
                pass
        else:
            try:
                from workers.models import SchedulerState
                SchedulerState.request_command(self.thread_name, "stop")
                logger.info("Requested worker process to stop scheduler '%s'", self.thread_name)
            except Exception as e:
                logger.warning("Failed to dispatch scheduler stop command: %s", e)

    def force_run(self, force_local: bool = False) -> None:
        """Force immediate run of the scheduler."""
        if self._is_local_worker(force_local):
            self.stop_running(force_local=True)
            self.force_run_once = True
            self.start_running(force_local=True)
        else:
            try:
                from workers.models import SchedulerState
                SchedulerState.request_command(self.thread_name, "force_run")
                logger.info("Requested worker process to force-run scheduler '%s'", self.thread_name)
            except Exception as e:
                logger.warning("Failed to dispatch scheduler force_run command: %s", e)

    @property
    def current_last_run(self) -> datetime.datetime | None:
        try:
            from workers.models import SchedulerState
            state = SchedulerState.objects.filter(name=self.thread_name).first()
            if state and state.last_run:
                return state.last_run
        except Exception:
            pass
        return self.last_run

