import logging
from datetime import datetime, timedelta
from typing import Any

import django.utils.timezone as django_tz
from django.db import close_old_connections

from core.base.setup import Settings
from core.workers.schedulers import BaseScheduler
from viewer.models import Archive, MonitoredLink

logger = logging.getLogger(__name__)


class LinkMonitor(BaseScheduler):

    thread_name = "link_monitor"

    def __init__(
        self,
        settings: Settings,
        link_monitor_id: int,
        name: str,
        timer: timedelta,
        monitored_link: MonitoredLink,
        web_queue=None,
        pk=None,
    ):
        self.thread_name = "link_monitor_" + str(link_monitor_id)
        self.link_name = name
        self.monitored_link = monitored_link
        self.last_capture_run: datetime | None = monitored_link.last_capture_run
        self.last_process_run: datetime | None = monitored_link.last_process_run
        self._forced_cycle = False
        super().__init__(settings, web_queue, timer.total_seconds(), pk)

    @staticmethod
    def timer_to_seconds(timer: float) -> float:
        return timer

    # Seconds to wait when a phase has never run. Zero means "run as soon as the scheduler starts".
    def _seconds_until(self, last: datetime | None, interval: timedelta) -> float:
        if last is None:
            return 0
        return max((last + interval - django_tz.now()).total_seconds(), 0)

    def wait_until_next_run(self) -> float:
        if self.force_run_once:
            self.force_run_once = False
            self._forced_cycle = True
            return 0
        link = self.monitored_link
        if not link.uses_separate_frequencies:
            return super().wait_until_next_run()
        return min(self.seconds_until_capture(), self.seconds_until_process())

    def seconds_until_capture(self) -> float:
        link = self.monitored_link
        return self._seconds_until(self.last_capture_run or self.last_run, link.capture_frequency or link.frequency)

    def seconds_until_process(self) -> float:
        link = self.monitored_link
        return self._seconds_until(self.last_process_run or self.last_run, link.frequency)

    def update_last_run(self, last_run: datetime, persist: bool = True) -> None:
        self.last_run = last_run
        if not persist:
            return
        if self.monitored_link.uses_separate_frequencies:
            next_in = min(self.seconds_until_capture(), self.seconds_until_process())
        else:
            next_in = self.timer
        try:
            from workers.models import SchedulerState

            SchedulerState.objects.filter(name=self.thread_name).update(
                last_run=last_run, next_run=last_run + timedelta(seconds=next_in)
            )
        except Exception:
            pass

    def _build_options(self, monitored_link: MonitoredLink) -> dict[str, Any]:
        options: dict[str, Any] = {
            "silent_processing": True,
            "replace_metadata": True,
            "archive_origin": Archive.ORIGIN_WANTED_GALLERY,
            "monitored_link_id": monitored_link.pk,
            "already_seen_links_mode": monitored_link.already_seen_links_mode,
        }
        provider_overrides: dict[str, Any] = {
            "already_seen_links_mode": monitored_link.already_seen_links_mode,
        }
        if monitored_link.how_long_after_already_seen is not None:
            secs = monitored_link.how_long_after_already_seen.total_seconds()
            options["how_long_after_already_seen"] = secs
            provider_overrides["how_long_after_already_seen"] = secs
        if monitored_link.proxy:
            logger.info("Using proxy: {}".format(monitored_link.proxy))
            options["proxy"] = monitored_link.proxy
            provider_overrides["proxy"] = monitored_link.proxy
        if monitored_link.stop_page is not None:
            logger.info("Using stop page: {}".format(monitored_link.stop_page))
            provider_overrides["stop_page_number"] = monitored_link.stop_page
        stop_on_seen_val = getattr(monitored_link, "stop_on_seen_link", None)
        if stop_on_seen_val == MonitoredLink.StopOnSeenChoices.ON or stop_on_seen_val in ("on", "ON", True):
            logger.info("Using stop on seen links: on for monitored link: {}".format(monitored_link.name))
            options["stop_on_seen_links"] = True
            provider_overrides["stop_on_seen_links"] = True
        elif stop_on_seen_val == MonitoredLink.StopOnSeenChoices.OFF or stop_on_seen_val in ("off", "OFF", False):
            logger.info("Using stop on seen links: off for monitored link: {}".format(monitored_link.name))
            options["stop_on_seen_links"] = False
            provider_overrides["stop_on_seen_links"] = False
        options["all_providers"] = provider_overrides
        return options

    def _enqueue_crawl(
        self,
        monitored_link: MonitoredLink,
        *,
        capture_links_only: bool = False,
        skip_link_capture: bool = False,
    ) -> None:
        """Queue the crawler for this link using a typed ``WebCrawlRequest``."""
        from core.base.crawl_requests import WebCrawlRequest

        include_providers = [monitored_link.provider.slug] if monitored_link.provider else []
        restrict_wg_ids = (
            list(monitored_link.limited_wanted_galleries.values_list("pk", flat=True))
            if monitored_link.use_limited_wanted_galleries
            else []
        )
        request = WebCrawlRequest(
            urls=[monitored_link.url],
            wanted_only=True,
            include_providers=include_providers,
            restrict_wanted_gallery_ids=restrict_wg_ids,
            capture_links_only=capture_links_only,
            skip_link_capture=skip_link_capture,
        )
        if self.web_queue is None:
            logger.warning("No web_queue configured for link monitor %s", self.link_name)
            return
        self.web_queue.enqueue_request(
            request,
            override_options=self._build_options(monitored_link),
            priority=monitored_link.priority,
        )

    def _seed_missing_phase_runs(self) -> dict[str, datetime]:
        """Anchor a phase that never ran on its own (the link was just switched from combined mode) to the last
        combined run, which did both phases. The anchor must be stored: falling back to last_run on every cycle
        would push the idle phase back each time the other phase runs, so it would never come due."""
        fields: dict[str, datetime] = {}
        if self.last_run is None:
            return fields
        if self.last_capture_run is None:
            self.last_capture_run = self.last_run
            fields["last_capture_run"] = self.last_run
        if self.last_process_run is None:
            self.last_process_run = self.last_run
            fields["last_process_run"] = self.last_run
        return fields

    def _record_phase_runs(
        self, now: datetime, capture: bool, process: bool, seeded: dict[str, datetime] | None = None
    ) -> None:
        fields: dict[str, datetime] = dict(seeded or {})
        if capture:
            self.last_capture_run = now
            fields["last_capture_run"] = now
        if process:
            self.last_process_run = now
            fields["last_process_run"] = now
        if fields:
            # update() so we don't trigger MonitoredLink.save(), which would reload this very scheduler.
            MonitoredLink.objects.filter(pk=self.monitored_link.pk).update(**fields)

    def job(self) -> None:
        while not self.stop.is_set():
            seconds_to_wait = self.wait_until_next_run()
            if self.stop.wait(timeout=seconds_to_wait):
                return
            forced = self._forced_cycle
            self._forced_cycle = False
            close_old_connections()
            try:
                monitored_link: MonitoredLink = MonitoredLink.objects.get(pk=self.monitored_link.pk)
            except MonitoredLink.DoesNotExist:
                logger.error(
                    "Did not find the expected MonitoredLink: {}, id: {}".format(self.link_name, self.monitored_link.pk)
                )
                return
            self.monitored_link = monitored_link
            if not monitored_link.enabled:
                return
            now = django_tz.now()
            if monitored_link.uses_separate_frequencies:
                seeded = self._seed_missing_phase_runs()
                # Capture first, so a process run due at the same time already sees the new links.
                run_capture = forced or self.seconds_until_capture() < 1
                run_process = forced or self.seconds_until_process() < 1
                if run_capture:
                    logger.info("Starting link capture for URL: {}".format(monitored_link.url))
                    self._enqueue_crawl(monitored_link, capture_links_only=True)
                if run_process:
                    logger.info("Starting captured links processing for URL: {}".format(monitored_link.url))
                    self._enqueue_crawl(monitored_link, skip_link_capture=True)
                self._record_phase_runs(now, run_capture, run_process, seeded)
                self.timer = monitored_link.shortest_interval.total_seconds()
            else:
                logger.info("Starting link monitor for URL: {}".format(monitored_link.url))
                self._enqueue_crawl(monitored_link)
                self.timer = monitored_link.frequency.total_seconds()

            self.update_last_run(now)
            try:
                close_old_connections()
            except Exception:
                pass
