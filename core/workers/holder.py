import logging
import typing
from datetime import timedelta
from time import sleep

import django.utils.timezone as django_tz

from core.base import setup
from core.base.setup_utilities import check_for_running_threads

logger = logging.getLogger(__name__)

if typing.TYPE_CHECKING:
    from core.workers.download_progress import DownloadProgressChecker
    from core.workers.archive_download_queue import ArchiveDownloadQueue
    from core.workers.retention import TimedDatabasePruner
    from core.workers.admin_report import TimedAdminReporter
    from core.workers.notifications import NotificationDispatcher
    from core.workers.autoupdate import TimedAutoUpdater
    from core.workers.auto_wanted import TimedAutoWanted
    from core.workers.schedulers import BaseScheduler
    from core.workers.webqueue import WebQueue
    from core.workers.link_monitor import LinkMonitor
    from core.workers.archive_work import ArchiveWorker
    from core.local.foldercrawlerthread import FolderCrawlerThread
    from viewer.models import MonitoredLink


class WorkerContext:
    crawler_settings: "setup.Settings | None" = None
    web_queue: "WebQueue | None" = None
    archive_worker: "ArchiveWorker | None" = None
    folder_crawler: "FolderCrawlerThread | None" = None
    timed_auto_wanted: "TimedAutoWanted | None" = None
    download_progress_checker: "DownloadProgressChecker | None" = None
    archive_download_queue: "ArchiveDownloadQueue | None" = None
    timed_database_pruner: "TimedDatabasePruner | None" = None
    timed_admin_reporter: "TimedAdminReporter | None" = None
    notification_dispatcher: "NotificationDispatcher | None" = None
    timed_auto_updater: "TimedAutoUpdater | None" = None
    timed_link_monitors: list["LinkMonitor"] = []

    def get_active_initialized_workers(self) -> list["BaseScheduler"]:
        workers: list[BaseScheduler] = []
        if self.timed_auto_wanted:
            workers.append(self.timed_auto_wanted)
        if self.download_progress_checker:
            workers.append(self.download_progress_checker)
        if self.archive_download_queue:
            workers.append(self.archive_download_queue)
        if self.timed_database_pruner:
            workers.append(self.timed_database_pruner)
        if self.timed_admin_reporter:
            workers.append(self.timed_admin_reporter)
        if self.notification_dispatcher:
            workers.append(self.notification_dispatcher)
        if self.timed_auto_updater:
            workers.append(self.timed_auto_updater)
        workers.extend(self.timed_link_monitors)
        return workers

    def get_active_initialized_workers_from_db(self):
        """Query SchedulerState objects from the database for webserver status display,
        falling back to in-memory workers if not yet synced in DB.
        """
        try:
            from workers.models import SchedulerState
            states_by_name = {s.name: s for s in SchedulerState.schedulers()}
            if states_by_name:
                workers: list[SchedulerState | BaseScheduler] = []
                initialized = self.get_active_initialized_workers()
                seen_names = set()
                for w in initialized:
                    tname = getattr(w, "thread_name", "")
                    s = states_by_name.get(tname)
                    if s:
                        workers.append(s)
                        seen_names.add(s.name)
                    else:
                        workers.append(w)
                    seen_names.add(tname)
                for name, s in states_by_name.items():
                    if name not in seen_names:
                        workers.append(s)
                        seen_names.add(name)
                return workers
        except Exception:
            pass
        return self.get_active_initialized_workers()

    get_schedulers_from_db = get_active_initialized_workers_from_db

    def add_new_link_monitor(
        self, crawler_settings: "setup.Settings", monitored_link: "MonitoredLink", start_thread: bool = False
    ) -> "LinkMonitor":

        from workers.models import SchedulerState
        from core.workers.link_monitor import LinkMonitor

        for existing in self.timed_link_monitors:
            if existing.monitored_link.pk == monitored_link.pk:
                existing.monitored_link = monitored_link
                existing.timer = monitored_link.frequency.total_seconds()
                existing.original_timer = monitored_link.frequency
                existing.link_name = monitored_link.name
                if start_thread and not existing.is_running_locally() and monitored_link.enabled and monitored_link.auto_start:
                    existing.start_running(timer=existing.timer, force_local=True)
                return existing

        setup.GlobalInfo.worker_threads.append(
            (
                "link_monitor_" + str(monitored_link.pk),
                "Used as input for WantedGalleries to match against. Name: {}".format(monitored_link.name),
                "scheduler",
            ),
        )
        link_monitor = LinkMonitor(
            crawler_settings,
            monitored_link.pk,
            monitored_link.name,
            monitored_link.frequency,
            monitored_link,
            web_queue=self.web_queue,
        )
        self.timed_link_monitors.append(link_monitor)
        obj, _ = SchedulerState.objects.get_or_create(
            name=link_monitor.thread_name,
            defaults={"schedule_type": "scheduler"},
        )
        link_monitor.last_run = obj.last_run
        link_monitor.pk = obj.name
        if start_thread and link_monitor.monitored_link.auto_start and link_monitor.monitored_link.enabled:
            link_monitor.start_running(timer=link_monitor.original_timer, force_local=True)
        return link_monitor

    def remove_link_monitor(self, link_pk: int) -> None:
        for lm in list(self.timed_link_monitors):
            if lm.monitored_link.pk == link_pk:
                lm.stop_running(force_local=True)
                self.timed_link_monitors.remove(lm)

    def start_workers(self, crawler_settings: "setup.Settings", start_threads: bool = False) -> None:

        self.crawler_settings = crawler_settings

        from core.workers.autoupdate import TimedAutoUpdater
        from core.workers.download_progress import DownloadProgressChecker
        from core.workers.auto_wanted import TimedAutoWanted
        from core.workers.link_monitor import LinkMonitor
        from core.workers.webqueue import WebQueue
        from core.workers.archive_work import ArchiveWorker
        from core.local.foldercrawlerthread import FolderCrawlerThread
        from viewer.models import MonitoredLink
        from workers.models import SchedulerState

        self.web_queue = WebQueue(crawler_settings)
        self.archive_worker = ArchiveWorker(crawler_settings, 4)
        self.folder_crawler = FolderCrawlerThread(crawler_settings, [])
        self.timed_auto_wanted = TimedAutoWanted(crawler_settings, timer=crawler_settings.auto_wanted.cycle_timer)

        self.timed_auto_updater = TimedAutoUpdater(crawler_settings, web_queue=self.web_queue)

        if crawler_settings.monitored_links.enable:
            monitored_links = MonitoredLink.objects.all()

            for monitored_link in monitored_links:
                setup.GlobalInfo.worker_threads.append(
                    (
                        "link_monitor_" + str(monitored_link.pk),
                        "Used as input for WantedGalleries to match against. Name: {}".format(monitored_link.name),
                        "scheduler",
                    ),
                )
                link_monitor = LinkMonitor(
                    crawler_settings,
                    monitored_link.pk,
                    monitored_link.name,
                    monitored_link.frequency,
                    monitored_link,
                    web_queue=self.web_queue,
                )
                self.timed_link_monitors.append(link_monitor)

        obj, _ = SchedulerState.objects.get_or_create(
            name=self.timed_auto_wanted.thread_name,
            defaults={"schedule_type": "scheduler"},
        )
        self.timed_auto_wanted.last_run = obj.last_run
        self.timed_auto_wanted.pk = obj.name
        if start_threads and crawler_settings.auto_wanted.startup:
            self.timed_auto_wanted.start_running(timer=crawler_settings.auto_wanted.cycle_timer)

        # The auto updater used to run a scheduler per provider (auto_updater_<provider>).
        try:
            SchedulerState.objects.filter(name__startswith="auto_updater_").delete()
        except Exception:
            logger.debug("Could not remove the old auto_updater_<provider> scheduler states", exc_info=True)
        obj, _ = SchedulerState.objects.get_or_create(
            name=self.timed_auto_updater.thread_name,
            defaults={"schedule_type": "scheduler"},
        )
        self.timed_auto_updater.last_run = obj.last_run
        self.timed_auto_updater.pk = obj.name
        if start_threads and crawler_settings.autoupdater.startup:
            self.timed_auto_updater.start_running(timer=self.timed_auto_updater.original_timer)

        for link_monitor in self.timed_link_monitors:
            obj, _ = SchedulerState.objects.get_or_create(
                name=link_monitor.thread_name,
                defaults={"schedule_type": "scheduler"},
            )
            link_monitor.last_run = obj.last_run
            link_monitor.pk = obj.name
            if start_threads and link_monitor.monitored_link.auto_start and link_monitor.monitored_link.enabled:
                link_monitor.start_running(timer=link_monitor.original_timer)

        self.download_progress_checker = DownloadProgressChecker(
            crawler_settings,
            web_queue=self.web_queue,
            timer=crawler_settings.download_progress_checker_cycle_timer,
            parallel_transfers=crawler_settings.parallel_post_downloaders,
        )

        obj, _ = SchedulerState.objects.get_or_create(
            name=self.download_progress_checker.thread_name,
            defaults={"schedule_type": "scheduler"},
        )
        self.download_progress_checker.last_run = obj.last_run
        self.download_progress_checker.pk = obj.name
        if start_threads and crawler_settings.download_progress_checker_startup:
            self.download_progress_checker.start_running(timer=crawler_settings.download_progress_checker_cycle_timer)

        from core.workers.archive_download_queue import ArchiveDownloadQueue

        self.archive_download_queue = ArchiveDownloadQueue(
            crawler_settings,
            web_queue=self.web_queue,
            timer=crawler_settings.archive_download_queue_cycle_timer,
        )

        obj, _ = SchedulerState.objects.get_or_create(
            name=self.archive_download_queue.thread_name,
            defaults={"schedule_type": "scheduler"},
        )
        self.archive_download_queue.last_run = obj.last_run
        self.archive_download_queue.pk = obj.name
        archive_queue_enabled = bool(
            crawler_settings.queue_archive_downloads
            or any(
                getattr(prov, "queue_archive_downloads", False)
                for prov in getattr(crawler_settings, "providers", {}).values()
            )
        )
        if start_threads and crawler_settings.archive_download_queue_startup and archive_queue_enabled:
            self.archive_download_queue.start_running(timer=crawler_settings.archive_download_queue_cycle_timer)

        from core.workers.retention import TimedDatabasePruner

        retention_cfg = getattr(crawler_settings, "retention", None)
        prune_timer = getattr(retention_cfg, "schedule_interval_hours", 24.0) if retention_cfg else 24.0
        self.timed_database_pruner = TimedDatabasePruner(
            crawler_settings,
            timer=prune_timer,
        )

        obj, _ = SchedulerState.objects.get_or_create(
            name=self.timed_database_pruner.thread_name,
            defaults={
                "display_name": "Database Pruner",
                "schedule_type": "scheduler",
                "cycle_timer": self.timed_database_pruner.timer,
            },
        )
        self.timed_database_pruner.last_run = obj.last_run
        self.timed_database_pruner.pk = obj.name
        if start_threads and retention_cfg and retention_cfg.enabled:
            self.timed_database_pruner.start_running(timer=prune_timer)

        from core.workers.admin_report import TimedAdminReporter

        admin_report_cfg = crawler_settings.admin_report
        self.timed_admin_reporter = TimedAdminReporter(
            crawler_settings,
            timer=admin_report_cfg.check_interval_minutes,
        )

        obj, _ = SchedulerState.objects.get_or_create(
            name=self.timed_admin_reporter.thread_name,
            defaults={
                "display_name": "Admin Report Emails",
                "schedule_type": "scheduler",
                "cycle_timer": self.timed_admin_reporter.timer,
            },
        )
        self.timed_admin_reporter.last_run = obj.last_run
        self.timed_admin_reporter.pk = obj.name
        if start_threads and admin_report_cfg.enable:
            self.timed_admin_reporter.start_running(timer=admin_report_cfg.check_interval_minutes)

        from core.workers.notifications import NotificationDispatcher

        notifications_cfg = crawler_settings.notifications
        self.notification_dispatcher = NotificationDispatcher(
            crawler_settings,
            timer=notifications_cfg.dispatch_interval_seconds,
        )

        obj, _ = SchedulerState.objects.get_or_create(
            name=self.notification_dispatcher.thread_name,
            defaults={
                "display_name": "Notification Dispatcher",
                "schedule_type": "scheduler",
                "cycle_timer": self.notification_dispatcher.timer,
            },
        )
        self.notification_dispatcher.last_run = obj.last_run
        self.notification_dispatcher.pk = obj.name
        if start_threads and notifications_cfg.enable:
            self.notification_dispatcher.start_running(timer=notifications_cfg.dispatch_interval_seconds)

        if start_threads and self.is_worker_process:
            self.prune_stale_scheduler_states()

    def prune_stale_scheduler_states(self) -> int:
        """Remove obsolete SchedulerState rows that no longer match any active scheduler."""
        initialized_workers = list(self.get_active_initialized_workers())
        if not initialized_workers:
            return 0
        try:
            from workers.models import SchedulerState

            known_names = {s.thread_name for s in initialized_workers}
            try:
                from viewer.models import MonitoredLink

                known_names.update(
                    f"link_monitor_{pk}" for pk in MonitoredLink.objects.values_list("pk", flat=True)
                )
            except Exception:
                pass

            cutoff = django_tz.now() - timedelta(seconds=30)
            stale_qs = (
                SchedulerState.schedulers()
                .exclude(name__in=known_names)
                .exclude(
                    is_running=True,
                    last_heartbeat__gte=cutoff,
                    worker_pid__isnull=False,
                )
            )
            deleted, _ = stale_qs.delete()
            if deleted:
                logger.info("Pruned %d stale SchedulerState row(s)", deleted)
            return deleted
        except Exception as e:
            logger.warning("Failed to prune stale scheduler states: %s", e)
            return 0

    @property
    def is_worker_process(self) -> bool:
        return bool(self.crawler_settings and getattr(self.crawler_settings, "is_worker_process", False))

    def command_workers_to_stop(self, force_local: bool = False) -> None:
        if not (force_local or self.is_worker_process):
            return

        if self.download_progress_checker:
            self.download_progress_checker.stop_running(force_local=True)
        if self.archive_download_queue:
            self.archive_download_queue.stop_running(force_local=True)
        if self.timed_database_pruner:
            self.timed_database_pruner.stop_running(force_local=True)
        if self.timed_admin_reporter:
            self.timed_admin_reporter.stop_running(force_local=True)
        if self.notification_dispatcher:
            self.notification_dispatcher.stop_running(force_local=True)
        if self.timed_auto_wanted:
            self.timed_auto_wanted.stop_running(force_local=True)
        if self.timed_auto_updater:
            self.timed_auto_updater.stop_running(force_local=True)
        for link_monitor in self.timed_link_monitors:
            link_monitor.stop_running(force_local=True)

    def stop_workers_and_wait(self, force_local: bool = False) -> None:
        if not (force_local or self.is_worker_process):
            return

        self.command_workers_to_stop(force_local=force_local)

        while check_for_running_threads():
            sleep(1)
