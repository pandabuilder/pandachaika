import asyncio
import importlib
import logging
import os
import threading
from unittest.mock import patch

from django.apps import apps
from django.db import connection, transaction
from django.http import HttpResponse
from django.test import RequestFactory, SimpleTestCase, TestCase, TransactionTestCase

from core.base.db_log_handler import BatchedDatabaseLogHandler, SERVER_LOG_NOTIFY_CHANNEL
from core.base.log_context import get_log_context, log_context
from core.workers.schedulers import BaseScheduler
from viewer.middleware import LogContextMiddleware
from viewer.models import ServerLog
from viewer.tests.support import make_runner
from workers.models import TaskQueue


class LogContextTests(SimpleTestCase):
    def test_nested_context_restores_previous_values(self) -> None:
        base = get_log_context()
        with log_context(source="worker", task_id=10, batch_id="b1"):
            outer = get_log_context()
            self.assertEqual(outer.source, "worker")
            self.assertEqual(outer.task_id, 10)
            self.assertEqual(outer.batch_id, "b1")
            with log_context(task_id=20, scheduler_name="auto_updater"):
                inner = get_log_context()
                self.assertEqual(inner.source, "worker")
                self.assertEqual(inner.task_id, 20)
                self.assertEqual(inner.batch_id, "b1")
                self.assertEqual(inner.scheduler_name, "auto_updater")
            after_inner = get_log_context()
            self.assertEqual(after_inner.task_id, 10)
            self.assertEqual(after_inner.scheduler_name, "")
        self.assertEqual(get_log_context(), base)

    def test_context_isolated_across_asyncio_tasks(self) -> None:
        seen: dict[str, tuple[str, str]] = {}

        async def worker(name: str, req_id: str) -> None:
            with log_context(source="web", request_id=req_id):
                await asyncio.sleep(0.01)
                snap = get_log_context()
                seen[name] = (snap.source, snap.request_id)

        async def run_both() -> None:
            await asyncio.gather(worker("a", "aaa111"), worker("b", "bbb222"))

        asyncio.run(run_both())
        self.assertEqual(seen, {"a": ("web", "aaa111"), "b": ("web", "bbb222")})


class LogContextMiddlewareTests(SimpleTestCase):
    def setUp(self) -> None:
        self.rf = RequestFactory()

    def test_sync_middleware_generates_and_echoes_request_id(self) -> None:
        captured: dict[str, str] = {}

        def view(request):
            snap = get_log_context()
            captured["source"] = snap.source
            captured["request_id"] = snap.request_id
            captured["attr"] = getattr(request, "request_id", "")
            return HttpResponse("ok")

        mw = LogContextMiddleware(view)
        resp = mw(self.rf.get("/"))
        self.assertEqual(captured["source"], "web")
        self.assertEqual(len(captured["request_id"]), 12)
        self.assertEqual(captured["attr"], captured["request_id"])
        self.assertEqual(resp["X-Request-ID"], captured["request_id"])

    def test_sync_middleware_honors_safe_incoming_header_and_rejects_unsafe(self) -> None:
        mw = LogContextMiddleware(lambda req: HttpResponse("ok"))

        resp_ok = mw(self.rf.get("/", HTTP_X_REQUEST_ID="trace_123-abc"))
        self.assertEqual(resp_ok["X-Request-ID"], "trace_123-abc")

        resp_bad = mw(self.rf.get("/", HTTP_X_REQUEST_ID="bad header\r\nvalue"))
        self.assertNotEqual(resp_bad["X-Request-ID"], "bad header\r\nvalue")
        self.assertEqual(len(resp_bad["X-Request-ID"]), 12)

    def test_async_middleware_binds_context(self) -> None:
        captured: dict[str, str] = {}

        async def async_view(request):
            await asyncio.sleep(0)
            snap = get_log_context()
            captured["source"] = snap.source
            captured["request_id"] = snap.request_id
            return HttpResponse("ok")

        mw = LogContextMiddleware(async_view)
        resp = asyncio.run(mw(self.rf.get("/", HTTP_X_REQUEST_ID="async-req-1")))
        self.assertEqual(captured["source"], "web")
        self.assertEqual(captured["request_id"], "async-req-1")
        self.assertEqual(resp["X-Request-ID"], "async-req-1")


class BatchedDatabaseLogHandlerSyncTests(TestCase):
    def test_disabled_by_default_during_tests(self) -> None:
        handler = BatchedDatabaseLogHandler(sync_mode=True)
        self.addCleanup(handler.close)
        record = logging.LogRecord("test.logger", logging.INFO, __file__, 1, "ignored in tests", (), None)
        handler.emit(record)
        self.assertEqual(ServerLog.objects.count(), 0)

    def test_captures_context_trace_and_truncates_safely(self) -> None:
        handler = BatchedDatabaseLogHandler(enabled_in_tests=True, sync_mode=True)
        self.addCleanup(handler.close)

        try:
            raise ValueError("kaboom")
        except ValueError:
            import sys

            exc_info = sys.exc_info()

        with log_context(
            source="worker",
            task_id=777,
            batch_id="b" * 100,
            scheduler_name="s" * 100,
            request_id="r" * 100,
        ):
            record = logging.LogRecord(
                "n" * 200,
                logging.ERROR,
                __file__,
                1,
                "Failed item %d",
                (42,),
                exc_info,
            )
            handler.emit(record)

        entry = ServerLog.objects.get()
        self.assertEqual(entry.logger_name, "n" * 128)
        self.assertEqual(entry.level, logging.ERROR)
        self.assertEqual(entry.msg, "Failed item 42")
        self.assertIn("ValueError: kaboom", entry.trace or "")
        self.assertEqual(entry.source, "worker")
        self.assertEqual(entry.task_id, 777)
        self.assertEqual(entry.batch_id, "b" * 64)
        self.assertEqual(entry.scheduler_name, "s" * 64)
        self.assertEqual(entry.request_id, "r" * 32)
        self.assertEqual(entry.pid, os.getpid())


class BatchedDatabaseLogHandlerAsyncAndThreadTests(TransactionTestCase):
    def test_batches_writes_survives_rollback_and_works_in_async(self) -> None:
        handler = BatchedDatabaseLogHandler(
            batch_size=10,
            flush_interval_ms=50,
            max_queue_size=100,
            synchronous_commit=False,
            enabled_in_tests=True,
        )
        self.addCleanup(handler.close)

        # 1. Emit inside a rolled-back transaction: log must still persist because it writes out-of-band.
        try:
            with transaction.atomic():
                with log_context(source="web", request_id="rollback-1"):
                    handler.emit(
                        logging.LogRecord("viewer.test", logging.ERROR, __file__, 1, "before rollback", (), None)
                    )
                raise RuntimeError("trigger rollback")
        except RuntimeError:
            pass

        # 2. Emit inside an active asyncio event loop (must NOT raise SynchronousOnlyOperation).
        async def log_from_async() -> None:
            with log_context(source="web", request_id="async-ok-1"):
                for idx in range(5):
                    handler.emit(
                        logging.LogRecord("viewer.async", logging.INFO, __file__, 1, "async line %d", (idx,), None)
                    )

        asyncio.run(log_from_async())

        handler.flush(timeout=5.0)

        self.assertTrue(ServerLog.objects.filter(request_id="rollback-1", msg="before rollback").exists())
        self.assertEqual(ServerLog.objects.filter(request_id="async-ok-1").count(), 5)

    def test_emits_pg_notify_on_flushed_batch(self) -> None:
        handler = BatchedDatabaseLogHandler(
            batch_size=5,
            flush_interval_ms=50,
            notify_channel=SERVER_LOG_NOTIFY_CHANNEL,
            enabled_in_tests=True,
        )
        self.addCleanup(handler.close)

        connection.ensure_connection()
        raw_conn = connection.connection
        prev_autocommit = raw_conn.autocommit
        raw_conn.autocommit = True
        try:
            with raw_conn.cursor() as cur:
                cur.execute(f"LISTEN {SERVER_LOG_NOTIFY_CHANNEL}")

            handler.emit(logging.LogRecord("viewer.notify", logging.INFO, __file__, 1, "notify-1", (), None))
            handler.emit(logging.LogRecord("viewer.notify", logging.INFO, __file__, 1, "notify-2", (), None))
            handler.flush(timeout=5.0)

            notifies = list(raw_conn.notifies(timeout=2.0, stop_after=1))
            self.assertGreaterEqual(len(notifies), 1)
            self.assertEqual(notifies[0].channel, SERVER_LOG_NOTIFY_CHANNEL)
            first_str, last_str = notifies[0].payload.split(":")
            self.assertLessEqual(int(first_str), int(last_str))
        finally:
            with raw_conn.cursor() as cur:
                cur.execute(f"UNLISTEN {SERVER_LOG_NOTIFY_CHANNEL}")
            raw_conn.autocommit = prev_autocommit

    def test_bounded_queue_drops_when_full_without_blocking(self) -> None:
        handler = BatchedDatabaseLogHandler(
            batch_size=100,
            flush_interval_ms=60000,
            max_queue_size=10,
            enabled_in_tests=True,
        )
        # Prevent background flusher from draining so we can deterministically fill the queue.
        handler._flusher_pid = os.getpid()
        handler._flusher_thread = threading.current_thread()
        self.addCleanup(lambda: setattr(handler, "_flusher_thread", None))

        with patch.object(BatchedDatabaseLogHandler, "_stderr_warn"):
            for idx in range(15):
                handler.emit(logging.LogRecord("viewer.flood", logging.INFO, __file__, 1, "msg %d", (idx,), None))

        self.assertEqual(handler._queue.qsize(), 10)
        self.assertEqual(handler.dropped_count, 5)


class WorkerAndSchedulerLogContextTests(TestCase):
    def test_worker_runner_binds_task_and_batch_context(self) -> None:
        captured: dict[str, object] = {}

        task = TaskQueue.objects.create(
            task_type="custom_test_unknown_type",
            args=[],
            options={"crawl_batch": {"id": "crawl-batch-99"}},
            status=TaskQueue.Status.PROCESSING,
        )
        runner = make_runner()

        original_mark_failed = TaskQueue.mark_failed

        def spy_mark_failed(self_job, *args, **kwargs):
            snap = get_log_context()
            captured["source"] = snap.source
            captured["task_id"] = snap.task_id
            captured["batch_id"] = snap.batch_id
            return original_mark_failed(self_job, *args, **kwargs)

        with patch.object(TaskQueue, "mark_failed", spy_mark_failed):
            runner.execute_job(task)

        self.assertEqual(captured["source"], "worker")
        self.assertEqual(captured["task_id"], task.pk)
        self.assertEqual(captured["batch_id"], "crawl-batch-99")

    def test_scheduler_job_container_binds_scheduler_context(self) -> None:
        captured: dict[str, object] = {}

        class _DummyScheduler(BaseScheduler):
            thread_name = "dummy_scheduler_test"

            def job(self) -> None:
                snap = get_log_context()
                captured["source"] = snap.source
                captured["scheduler_name"] = snap.scheduler_name

        from core.base.setup import Settings

        sched = _DummyScheduler(Settings(load_from_disk=False))
        # BaseScheduler.job_container() closes its thread's DB connection on exit,
        # so run it on a worker thread just as in production.
        thread = threading.Thread(target=sched.job_container)
        thread.start()
        thread.join(timeout=5.0)
        self.assertFalse(thread.is_alive())

        self.assertEqual(captured["source"], "scheduler")
        self.assertEqual(captured["scheduler_name"], "dummy_scheduler_test")


class LegacyStatusLogUpgradeMigrationTests(TransactionTestCase):
    def test_0270_migrates_legacy_django_db_logger_table_preserving_rows(self) -> None:
        migration_mod = importlib.import_module("viewer.migrations.0270_server_log")

        # Simulate an existing deployment that still has django_db_logger_statuslog (int4 PK),
        # plus a django_admin_log entry referencing django_db_logger's ContentType row.
        from django.contrib.admin.models import ADDITION, LogEntry
        from django.contrib.auth.models import User
        from django.contrib.contenttypes.models import ContentType

        admin_user = User.objects.create_superuser("mig_admin", "mig@example.com", "pw")
        legacy_ct, _ = ContentType.objects.get_or_create(app_label="django_db_logger", model="statuslog")
        LogEntry.objects.create(
            user=admin_user,
            content_type=legacy_ct,
            object_id="1",
            object_repr="legacy status log",
            action_flag=ADDITION,
        )

        with connection.cursor() as cursor:
            cursor.execute("DROP TABLE IF EXISTS viewer_serverlog CASCADE;")
            cursor.execute("DROP TABLE IF EXISTS django_db_logger_statuslog CASCADE;")
            cursor.execute(
                """
                CREATE TABLE django_db_logger_statuslog (
                    id integer GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
                    logger_name varchar(100) NOT NULL,
                    level smallint NOT NULL,
                    msg text NOT NULL,
                    trace text NULL,
                    create_datetime timestamptz NOT NULL
                );
                """
            )
            cursor.execute(
                "CREATE INDEX statuslog_create_dt_idx ON django_db_logger_statuslog (create_datetime DESC);"
            )
            cursor.execute(
                "CREATE INDEX statuslog_create_datetime_id_idx ON django_db_logger_statuslog (create_datetime, id);"
            )
            cursor.execute(
                """
                INSERT INTO django_db_logger_statuslog (logger_name, level, msg, trace, create_datetime)
                VALUES ('legacy.logger', 40, 'historical error', 'Traceback...', NOW());
                """
            )

        with connection.schema_editor() as schema_editor:
            migration_mod.create_or_migrate_server_log(apps, schema_editor)

        tables = set(connection.introspection.table_names())
        self.assertNotIn("django_db_logger_statuslog", tables)
        self.assertIn("viewer_serverlog", tables)

        # Historical row preserved with defaults for new fields.
        row = ServerLog.objects.get()
        self.assertEqual(row.logger_name, "legacy.logger")
        self.assertEqual(row.level, 40)
        self.assertEqual(row.msg, "historical error")
        self.assertEqual(row.trace, "Traceback...")
        self.assertEqual(row.source, "")
        self.assertIsNone(row.task_id)

        # PK upgraded to bigint, redundant index dropped, new indexes created.
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT data_type FROM information_schema.columns "
                "WHERE table_name = 'viewer_serverlog' AND column_name = 'id';"
            )
            self.assertEqual(cursor.fetchone()[0], "bigint")

            cursor.execute("SELECT indexname FROM pg_indexes WHERE tablename = 'viewer_serverlog';")
            index_names = {r[0] for r in cursor.fetchall()}

        self.assertNotIn("statuslog_create_dt_idx", index_names)
        self.assertIn("serverlog_create_dt_id_idx", index_names)
        self.assertIn("serverlog_task_id_idx", index_names)
        self.assertIn("serverlog_batch_id_idx", index_names)
        self.assertIn("serverlog_scheduler_idx", index_names)
        self.assertIn("serverlog_warn_err_dt_idx", index_names)
        self.assertIn("serverlog_request_id_idx", index_names)
