import atexit
from dataclasses import dataclass
import datetime
import logging
import os
import queue
import sys
import threading
import time
import weakref

from core.base.log_context import get_log_context

SERVER_LOG_NOTIFY_CHANNEL = "panda_server_log"
_DEFAULT_FORMATTER = logging.Formatter()

_active_handlers: "weakref.WeakSet[BatchedDatabaseLogHandler]" = weakref.WeakSet()
_handlers_lock = threading.Lock()


@dataclass(frozen=True, slots=True)
class _PendingLogEntry:
    logger_name: str
    level: int
    msg: str
    trace: str | None
    create_datetime: datetime.datetime
    source: str
    task_id: int | None
    batch_id: str
    scheduler_name: str
    request_id: str
    pid: int


def _is_testing_env() -> bool:
    try:
        from django.conf import settings as django_settings

        return bool(getattr(django_settings, "TESTING", False))
    except Exception:
        return False


class BatchedDatabaseLogHandler(logging.Handler):
    """Non-blocking, fork-safe logging handler that batch-writes to ``viewer.ServerLog``.

    ``emit()`` only enqueues an in-memory record (safe in sync views, async views,
    worker threads, and inside rolled-back ``transaction.atomic()`` blocks). A single
    per-process daemon flusher thread drains batches via ``bulk_create()`` and emits
    one ``pg_notify`` per flushed batch.
    """

    def __init__(
        self,
        *,
        batch_size: int = 50,
        flush_interval_ms: int = 250,
        max_queue_size: int = 5000,
        synchronous_commit: bool = False,
        notify_channel: str = SERVER_LOG_NOTIFY_CHANNEL,
        idle_close_seconds: float = 30.0,
        enabled_in_tests: bool = False,
        sync_mode: bool = False,
    ) -> None:
        super().__init__()
        self.batch_size = max(1, int(batch_size))
        self.flush_interval_seconds = max(0.01, float(flush_interval_ms) / 1000.0)
        self.max_queue_size = max(10, int(max_queue_size))
        self.synchronous_commit = bool(synchronous_commit)
        self.notify_channel = str(notify_channel or "").strip()
        self.idle_close_seconds = max(1.0, float(idle_close_seconds))
        self.enabled_in_tests = bool(enabled_in_tests)
        self.sync_mode = bool(sync_mode)

        self._state_lock = threading.Lock()
        self._flush_cond = threading.Condition(self._state_lock)
        self._queue: queue.Queue[_PendingLogEntry] = queue.Queue(maxsize=self.max_queue_size)
        self._wake_event = threading.Event()
        self._stop_event = threading.Event()
        self._flusher_thread: threading.Thread | None = None
        self._flusher_pid: int | None = None
        self._inflight = False
        self._closed = False
        self._dropped_count = 0
        self._last_drop_warn_monotonic = 0.0

        with _handlers_lock:
            _active_handlers.add(self)

    @property
    def dropped_count(self) -> int:
        with self._state_lock:
            return self._dropped_count

    def _build_entry(self, record: logging.LogRecord) -> _PendingLogEntry:
        from django.utils import timezone

        try:
            msg = record.getMessage()
        except Exception:
            msg = str(record.msg)

        trace: str | None = None
        if record.exc_info:
            formatter = self.formatter or _DEFAULT_FORMATTER
            trace = formatter.formatException(record.exc_info)
        elif record.exc_text:
            trace = record.exc_text

        ctx = get_log_context()
        return _PendingLogEntry(
            logger_name=(record.name or "")[:128],
            level=int(record.levelno),
            msg=msg,
            trace=trace,
            create_datetime=timezone.now(),
            source=(ctx.source or "")[:16],
            task_id=ctx.task_id,
            batch_id=(ctx.batch_id or "")[:64],
            scheduler_name=(ctx.scheduler_name or "")[:64],
            request_id=(ctx.request_id or "")[:32],
            pid=os.getpid(),
        )

    def _ensure_flusher_started(self) -> None:
        current_pid = os.getpid()
        with self._state_lock:
            if self._closed:
                return
            if self._flusher_pid != current_pid:
                # Fresh process (initial start or post-fork child): reset synchronization primitives.
                self._queue = queue.Queue(maxsize=self.max_queue_size)
                self._wake_event = threading.Event()
                self._stop_event = threading.Event()
                self._inflight = False
                self._flusher_pid = current_pid
                self._flusher_thread = None

            if self._flusher_thread is None or not self._flusher_thread.is_alive():
                if self._stop_event.is_set():
                    return
                thread = threading.Thread(
                    target=self._flusher_loop,
                    name=f"db-log-flusher-{current_pid}",
                    daemon=True,
                )
                self._flusher_thread = thread
                thread.start()

    def emit(self, record: logging.LogRecord) -> None:
        if self._closed:
            return
        if not self.enabled_in_tests and _is_testing_env():
            return

        try:
            entry = self._build_entry(record)
        except Exception:
            self.handleError(record)
            return

        if self.sync_mode:
            try:
                self._write_batch([entry])
            except Exception as exc:
                self._stderr_warn(f"BatchedDatabaseLogHandler sync write failed: {exc}")
            return

        self._ensure_flusher_started()
        try:
            self._queue.put_nowait(entry)
        except queue.Full:
            now = time.monotonic()
            should_warn = False
            with self._state_lock:
                self._dropped_count += 1
                dropped = self._dropped_count
                if now - self._last_drop_warn_monotonic >= 30.0:
                    self._last_drop_warn_monotonic = now
                    should_warn = True
            if should_warn:
                self._stderr_warn(
                    f"BatchedDatabaseLogHandler queue full ({self.max_queue_size}); dropped {dropped} log record(s)."
                )
            return

        if record.levelno >= logging.ERROR or self._queue.qsize() >= self.batch_size:
            self._wake_event.set()

    def _drain_batch(self, max_items: int) -> list[_PendingLogEntry]:
        items: list[_PendingLogEntry] = []
        while len(items) < max_items:
            try:
                items.append(self._queue.get_nowait())
            except queue.Empty:
                break
        return items

    def _write_batch(self, batch: list[_PendingLogEntry]) -> int:
        if not batch:
            return 0
        from django.apps import apps
        from django.db import connection, transaction

        if not apps.ready:
            return 0

        from viewer.models.logs import ServerLog

        objs = [
            ServerLog(
                logger_name=e.logger_name,
                level=e.level,
                msg=e.msg,
                trace=e.trace,
                create_datetime=e.create_datetime,
                source=e.source,
                task_id=e.task_id,
                batch_id=e.batch_id,
                scheduler_name=e.scheduler_name,
                request_id=e.request_id,
                pid=e.pid,
            )
            for e in batch
        ]

        with transaction.atomic():
            if not self.synchronous_commit:
                with connection.cursor() as cursor:
                    cursor.execute("SET LOCAL synchronous_commit = off")
            created = ServerLog.objects.bulk_create(objs)
            if self.notify_channel and created:
                first_id = created[0].pk
                last_id = created[-1].pk
                if first_id is not None and last_id is not None:
                    with connection.cursor() as cursor:
                        cursor.execute("SELECT pg_notify(%s, %s)", [self.notify_channel, f"{first_id}:{last_id}"])
        return len(created)

    def _close_thread_connections(self) -> None:
        try:
            from django.db import connections

            connections.close_all()
        except Exception:
            pass

    @staticmethod
    def _stderr_warn(message: str) -> None:
        try:
            sys.stderr.write(f"[db_log] {message}\n")
        except Exception:
            pass

    def _flusher_loop(self) -> None:
        max_drain = max(self.batch_size * 4, 500)
        backoff = 1.0
        last_activity = time.monotonic()
        conn_active = False

        try:
            while True:
                if not self._stop_event.is_set() and self._queue.empty():
                    self._wake_event.wait(timeout=self.flush_interval_seconds)
                self._wake_event.clear()

                with self._state_lock:
                    batch = self._drain_batch(max_drain)
                    if batch:
                        self._inflight = True

                if batch:
                    try:
                        self._write_batch(batch)
                        backoff = 1.0
                        last_activity = time.monotonic()
                        conn_active = True
                    except Exception as exc:
                        self._stderr_warn(f"Failed to flush {len(batch)} log entries: {exc}")
                        self._close_thread_connections()
                        conn_active = False
                        if not self._stop_event.is_set():
                            self._stop_event.wait(timeout=min(backoff, 30.0))
                            backoff = min(backoff * 2.0, 30.0)
                    finally:
                        with self._flush_cond:
                            self._inflight = False
                            if self._queue.empty():
                                self._flush_cond.notify_all()
                else:
                    if conn_active and (time.monotonic() - last_activity) >= self.idle_close_seconds:
                        self._close_thread_connections()
                        conn_active = False
                    if self._stop_event.is_set():
                        with self._flush_cond:
                            if self._queue.empty():
                                self._flush_cond.notify_all()
                                break
        finally:
            with self._flush_cond:
                self._inflight = False
                self._flush_cond.notify_all()
            self._close_thread_connections()

    def flush(self, timeout: float = 5.0) -> None:
        if self.sync_mode:
            return
        with self._state_lock:
            thread = self._flusher_thread
            if thread is None or not thread.is_alive():
                return
        self._wake_event.set()
        deadline = time.monotonic() + max(0.0, float(timeout))
        with self._flush_cond:
            while not (self._queue.empty() and not self._inflight):
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                if self._flusher_thread is None or not self._flusher_thread.is_alive():
                    break
                self._flush_cond.wait(timeout=min(remaining, 0.1))

    def close(self) -> None:
        with self._state_lock:
            if self._closed:
                return
            self._closed = True
            self._stop_event.set()
            self._wake_event.set()
            thread = self._flusher_thread
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=5.0)
        super().close()


def flush_all_db_log_handlers(timeout: float = 5.0) -> None:
    """Flush all active BatchedDatabaseLogHandler instances (safe for shutdown hooks)."""
    with _handlers_lock:
        handlers = list(_active_handlers)
    for handler in handlers:
        try:
            handler.flush(timeout=timeout)
        except Exception:
            pass


def close_all_db_log_handlers() -> None:
    """Flush and stop all active BatchedDatabaseLogHandler instances on process exit."""
    with _handlers_lock:
        handlers = list(_active_handlers)
    for handler in handlers:
        try:
            handler.close()
        except Exception:
            pass


atexit.register(close_all_db_log_handlers)
