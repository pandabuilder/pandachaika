import copy
import json
import sys
import typing
from datetime import datetime, timedelta, timezone
import time

import django.utils.timezone as django_tz
import logging

import traceback

from collections import defaultdict
from collections.abc import Iterable, Iterator
from contextlib import contextmanager, nullcontext

from django.db import close_old_connections
from django.db.models import QuerySet, F

from core.base import setup_utilities
from core.base.cancellation import TaskCancelledError, ping_activity
from core.base.errors import ProviderBannedError
from core.base.utilities import chunks, provider_web_request
from core.base.types import GalleryData, ProviderSettings
from viewer.signals import wanted_gallery_found
from viewer.models import Gallery, WantedGallery, FoundGallery, MonitoredLinkRun
from viewer.services.wanted_matching import GalleryMatchFields, GalleryTags, WantedMatchingService

if typing.TYPE_CHECKING:
    import requests
    from core.downloaders.handlers import BaseDownloader
    from core.base.setup import Settings
    from viewer.models import Archive, Provider

logger = logging.getLogger(__name__)


def aggregate_wanted_time_taken(func):
    def wrapper_save_time_taken(*args, **kwargs):
        start = time.perf_counter()
        func(*args, **kwargs)
        end = time.perf_counter()
        args[0].time_taken_wanted += end - start

    return wrapper_save_time_taken


# Seen links that fail to be processed this many times are marked as failed, instead of being retried forever.
MAX_LINK_PROCESS_ATTEMPTS = 5


class BaseParser[T_ProviderSettings: ProviderSettings]:
    name = ""
    ignore = False
    accepted_urls: list[str] = []
    empty_list: list[str] = []
    # Whether the parser can store the links found on index/feed pages for later (see MonitoredLink's separate
    # frequencies). Parsers without it always crawl and process in a single run.
    supports_link_capture: bool = False

    __SKIP_WAIT_TIME_DOWNLOADER_TYPES = ("info", "submit")

    def __init__(self, settings: "Settings") -> None:
        self.settings = settings
        self.own_settings: T_ProviderSettings = (
            typing.cast(T_ProviderSettings, settings.providers[self.name])
            if hasattr(settings, "providers") and isinstance(settings.providers, dict) and self.name in settings.providers
            else typing.cast(T_ProviderSettings, None)
        )
        self.general_utils = setup_utilities.GeneralUtils(self.settings)
        self.downloaders: list[tuple["BaseDownloader", int]] = self.settings.provider_context.get_downloaders(
            self.settings, self.general_utils, filter_provider=self.name
        )
        self.last_used_downloader: "BaseDownloader | None" = None
        self.time_taken_wanted: float = 0
        self.wanted_matches_count: int = 0
        # Stats of the monitored link run being crawled, None when not crawling a monitored link's URL.
        self.link_run: MonitoredLinkRun | None = None
        # Source ids of the seen links recorded as new by the current crawl.
        self._recorded_links: set[str] = set()
        # Seen links (source id -> ProcessedLinks pk) this crawl must mark as processed when it ends, for parsers
        # without link capture: they are stored as pending until then, so a crawl that dies doesn't lose them.
        self._links_to_finish: dict[str, int] = {}
        # Set when the last crawl stopped because the provider is banning requests for longer than a task waits.
        # Crawls run in their own thread, so the web crawler raises it again for the worker to delay the task.
        self.provider_ban: ProviderBannedError | None = None

    def web_request(
        self, url: str, request_dict: dict[str, typing.Any], post: bool = False
    ) -> "requests.models.Response | None":
        """Request to the provider's website, rate limited in the shared "<provider>_web" bucket.

        Raises ProviderBannedError if the provider is in a long cooldown."""
        return provider_web_request(self.name, self.own_settings.wait_timer)(url, request_dict, post=post)

    def notify_archive(self, archive: "Archive | None", crawled_url: str | None, result: str) -> None:
        if archive:
            if getattr(self.settings, "preserve_user_favorites", None):
                try:
                    from viewer.models import UserArchivePrefs
                    for fav in self.settings.preserve_user_favorites:
                        user_val = fav.get("user") or fav.get("user_id")
                        if user_val:
                            fav_grp = fav.get("favorite_group", 1)
                            UserArchivePrefs.objects.get_or_create(
                                archive=archive,
                                user_id=int(user_val),
                                favorite_group=int(fav_grp) if fav_grp is not None else 1,
                            )
                except Exception:
                    logger.critical(traceback.format_exc())

            if getattr(self.settings, "preserve_extracted", False) and not archive.extracted and archive.crc32:
                try:
                    archive.extract()
                except Exception:
                    logger.critical(traceback.format_exc())

        if getattr(self.settings, "archive_user", None):
            try:
                from viewer.utils.actions import event_log
                action = getattr(self.settings, "event_action", None) or (
                    "DOWNLOAD_ARCHIVE" if getattr(self.settings, "redownload", False) else "ADD_ARCHIVE"
                )
                reason = getattr(self.settings, "archive_reason", "") or getattr(self.settings, "gallery_reason", "") or None
                event_log(
                    self.settings.archive_user,
                    action,
                    reason=reason,
                    content_object=archive,
                    result=result,
                    data=crawled_url,
                )
            except Exception:
                logger.critical(traceback.format_exc())

    def notify_gallery(self, gallery: "Gallery | None", crawled_url: str | None, result: str) -> None:
        if getattr(self.settings, "submit_group_uuid", None):
            try:
                from viewer.models import GallerySubmitEntry
                entries = GallerySubmitEntry.objects.filter(submit_group=self.settings.submit_group_uuid)
                if crawled_url:
                    entries.filter(submit_url=crawled_url).update(submit_result=result)
                if gallery:
                    entries.filter(submit_url=gallery.get_link()).update(gallery=gallery)
                    if getattr(gallery, "gid", None):
                        for entry in entries:
                            if entry.submit_url and str(gallery.gid) in entry.submit_url:
                                entry.gallery = gallery
                                entry.save()
            except Exception:
                logger.critical(traceback.format_exc())

        if getattr(self.settings, "archive_user", None):
            try:
                from viewer.utils.actions import event_log
                action = getattr(self.settings, "event_action", None) or (
                    "DOWNLOAD_GALLERY" if getattr(self.settings, "redownload", False) else "ADD_GALLERY"
                )
                reason = getattr(self.settings, "gallery_reason", "") or getattr(self.settings, "archive_reason", "") or None
                event_log(
                    self.settings.archive_user,
                    action,
                    reason=reason,
                    content_object=gallery,
                    result=result,
                    data=crawled_url,
                )
            except Exception:
                logger.critical(traceback.format_exc())

    # We need this dispatcher because some provider have multiple ways of getting data (single, multiple),
    # or some have priorities (json fetch, crawl gallery page).
    # Each provider should set in this method how it needs to call everything, and could even check against a setting
    # to decide (cookie is set, page is available, etc).
    # It should at least check for str (URL) and list (list of URLs).
    def fetch_gallery_data(self, url: str) -> GalleryData | None:
        return None

    def fetch_multiple_gallery_data(self, url_list: list[str]) -> list[GalleryData] | None:
        if type(self).fetch_gallery_data is BaseParser.fetch_gallery_data:
            return None
        response: list[GalleryData] = []
        for i, element in enumerate(url_list):
            logger.info("Calling API (%s). Gallery: %d, total galleries: %d", self.name, i + 1, len(url_list))
            values = self.fetch_gallery_data(element)
            if values:
                response.append(values)
            else:
                logger.error("Failed fetching: %s, gallery might not exist", element)
        return response

    @classmethod
    def accepts_url(cls, url: str, settings: "Settings | None" = None) -> bool:
        """Stateless check for whether ``url`` belongs to this parser."""
        return any(word in url for word in cls.accepted_urls)

    def filter_accepted_urls(self, urls: Iterable[str]) -> list[str]:
        return [x for x in urls if self.accepts_url(x, self.settings)]

    def links_from_search_page(self, url: str) -> list[str]:
        """Gallery links on the first page of a search URL, without recording or crawling them.

        Empty when the provider has no search pages. Used to preview backlog searches."""
        return []

    @classmethod
    def search_page_implemented(cls) -> bool:
        return cls.links_from_search_page is not BaseParser.links_from_search_page

    # Hooks for core.web.gallery_updater.GalleryMetadataUpdater, which refreshes the metadata of already known
    # galleries by link, without going through crawl_urls (no feeds, wanted filters or downloaders involved).

    # How many links are fetched before the results are written to the database.
    update_fetch_chunk_size: int = 25

    def supports_gallery_update(self) -> bool:
        return (
            type(self).fetch_gallery_data is not BaseParser.fetch_gallery_data
            or type(self).fetch_multiple_gallery_data is not BaseParser.fetch_multiple_gallery_data
            or type(self).fetch_gallery_data_for_update is not BaseParser.fetch_gallery_data_for_update
        )

    def filter_update_urls(self, urls: Iterable[str]) -> list[str]:
        """Links that this parser can refresh. Providers should restrict this to single gallery links."""
        return self.filter_accepted_urls(urls)

    def fetch_gallery_data_for_update(self, url_list: list[str]) -> list[GalleryData]:
        """Fetch fresh metadata for the given gallery links. This is the only step that does network requests."""
        return self.fetch_multiple_gallery_data(url_list) or []

    def after_gallery_update(self, gallery: "Gallery", gallery_data: GalleryData) -> None:
        """Provider specific work to do after the Gallery was updated in the database."""
        return None

    # The idea here is: if it failed and 'retry_failed is not set, don't process
    # If it has at least 1 archive, to force redownload, 'redownload' must be set
    # If it has no archives, to force processing, 'replace_metadata' must be set
    # Skipped galleries are not processed again.
    # We don't log directly here because some methods would spam otherwise (feed crawling)
    def discard_gallery_by_internal_checks(
        self, gallery_id: str | None = None, link: str = "", gallery: "Gallery | None" = None
    ) -> tuple[bool, str]:

        discarded, reason = self.do_get_gallery_discard_reason(gallery_id, link, gallery)

        return discarded, reason

    def do_get_gallery_discard_reason(self, gallery_id: str | None = None, link: str = "", gallery: "Gallery | None" = None) -> tuple[bool, str]:
        if self.settings.update_metadata_mode:
            return False, "Gallery link {ext_link} running in update metadata mode, processing.".format(
                ext_link=link,
            )
        if not gallery and gallery_id:
            gallery = Gallery.objects.filter_first(gid=gallery_id, provider=self.name)
        if not gallery:
            return False, "Gallery link {ext_link} has not been added, processing.".format(
                ext_link=link,
            )
        if self.settings.add_as_deleted:
            message = "Gallery {title}, {ext_link} already added: {link}, skipping (setting: add_as_deleted).".format(
                ext_link=gallery.get_link(),
                link=gallery.get_absolute_url(),
                title=gallery.title,
            )
            return True, message
        if gallery.is_submitted():
            message = "Gallery {title}, {ext_link} marked as submitted: {link}, reprocessing.".format(
                ext_link=gallery.get_link(),
                link=gallery.get_absolute_url(),
                title=gallery.title,
            )
            return False, message
        if not self.settings.retry_failed and ("failed" in gallery.dl_type):
            message = (
                "Gallery {title}, {ext_link} failed in previous "
                "run: {link}, skipping (setting: retry_failed).".format(
                    ext_link=gallery.get_link(),
                    link=gallery.get_absolute_url(),
                    title=gallery.title,
                )
            )
            return True, message
        if gallery.archive_set.all() and not self.settings.redownload:
            message = (
                "Gallery {title}, {ext_link} already added, dl_type: {dl_type} "
                "and has at least 1 archive: {link}, skipping (setting: redownload).".format(
                    ext_link=gallery.get_link(),
                    link=gallery.get_absolute_url(),
                    title=gallery.title,
                    dl_type=gallery.dl_type,
                )
            )
            return True, message
        if not gallery.archive_set.all() and not self.settings.replace_metadata:
            message = "Gallery {title}, {ext_link} already added: {link}, skipping (setting: replace_metadata).".format(
                ext_link=gallery.get_link(),
                link=gallery.get_absolute_url(),
                title=gallery.title,
            )
            return True, message
        if "skipped" in gallery.dl_type:
            message = "Gallery {title}, {ext_link} marked as skipped: {link}, skipping.".format(
                ext_link=gallery.get_link(),
                link=gallery.get_absolute_url(),
                title=gallery.title,
            )
            return True, message
        if gallery.is_deleted():
            message = "Gallery {title}, {ext_link} marked as deleted: {link}, skipping.".format(
                ext_link=gallery.get_link(),
                link=gallery.get_absolute_url(),
                title=gallery.title,
            )
            return True, message
        message = "Gallery {title}, {ext_link} already added, but was not discarded: {link}, processing.".format(
            ext_link=gallery.get_link(),
            link=gallery.get_absolute_url(),
            title=gallery.title,
        )
        return False, message

    @contextmanager
    def _prefetch_found_galleries(self, gids: Iterable[str]) -> Iterator[None]:
        """Pre-load non-submitted FoundGallery wanted_gallery IDs for a batch of gids in one query."""
        gid_list = list(dict.fromkeys(str(gid) for gid in gids if gid))
        prev = getattr(self, "_prefetched_found_by_gid", None)
        if not gid_list:
            self._prefetched_found_by_gid: dict[str, set[int]] | None = {}
            try:
                yield
            finally:
                self._prefetched_found_by_gid = prev
            return

        found_map: dict[str, set[int]] = {gid: set() for gid in gid_list}
        submitted_cache: dict[int, bool] = {}
        qs = (
            FoundGallery.objects.filter(
                gallery__provider=self.name,
                gallery__gid__in=gid_list,
            )
            .select_related("gallery")
            .only("wanted_gallery_id", "gallery__id", "gallery__gid", "gallery__origin", "gallery__status")
        )
        for fg in qs:
            g = fg.gallery
            is_sub = submitted_cache.get(g.pk)
            if is_sub is None:
                is_sub = g.is_submitted()
                submitted_cache[g.pk] = is_sub
            if not is_sub:
                found_map[g.gid].add(fg.wanted_gallery_id)

        self._prefetched_found_by_gid = found_map
        try:
            yield
        finally:
            self._prefetched_found_by_gid = prev

    # Priorities are: title, tags then file count.
    @aggregate_wanted_time_taken
    def compare_gallery_with_wanted_filters(
        self,
        gallery: GalleryData,
        link: str,
        wanted_filters: QuerySet,
        gallery_wanted_lists: dict[str, list["WantedGallery"]],
    ) -> None:

        filtered_wanted_list = list(
            WantedMatchingService.filter_wanted_for_gallery(
                wanted_filters, GalleryMatchFields.from_gallery_data(gallery, provider=self.name)
            )
        )
        if not filtered_wanted_list:
            return

        prefetched = getattr(self, "_prefetched_found_by_gid", None)
        if prefetched is not None and gallery.gid in prefetched:
            already_found_wanted_ids = prefetched[gallery.gid]
        else:
            already_found_wanted_ids = set()
            submitted_cache: dict[int, bool] = {}
            found_qs = (
                FoundGallery.objects.filter(
                    wanted_gallery_id__in=[w.pk for w in filtered_wanted_list],
                    gallery__gid=gallery.gid,
                    gallery__provider=self.name,
                )
                .select_related("gallery")
                .only("wanted_gallery_id", "gallery__id", "gallery__origin", "gallery__status")
            )
            for fg in found_qs:
                g = fg.gallery
                is_sub = submitted_cache.get(g.pk)
                if is_sub is None:
                    is_sub = g.is_submitted()
                    submitted_cache[g.pk] = is_sub
                if not is_sub:
                    already_found_wanted_ids.add(fg.wanted_gallery_id)

        gallery_tags = GalleryTags(gallery.tags)

        for wanted_filter in filtered_wanted_list:
            # Skip already found unless it's a submitted gallery.
            if wanted_filter.pk in already_found_wanted_ids:
                continue

            if not WantedMatchingService.accepts(wanted_filter, gallery_tags, gallery):
                continue

            gallery_wanted_lists[gallery.gid].append(wanted_filter)

        if len(gallery_wanted_lists[gallery.gid]) > 0:
            WantedGallery.objects.filter(
                id__in=[x.pk for x in gallery_wanted_lists[gallery.gid]]
            ).update(found=True, date_found=django_tz.now())

            self.wanted_matches_count = getattr(self, "wanted_matches_count", 0) + 1

            if not self.settings.silent_processing:
                if self.wanted_matches_count <= 50:
                    logger.info(
                        "Gallery link: {}, title: {}, matched filters: {}.".format(
                            link,
                            gallery.title,
                            ", ".join([x.get_absolute_url() for x in gallery_wanted_lists[gallery.gid]]),
                        )
                    )
                elif self.wanted_matches_count == 51:
                    logger.info(
                        "Matched 50 WantedGallery filters so far. Suppressing further per-match log entries for this batch (summary will be logged upon completion)."
                    )

    @staticmethod
    def id_from_url(url: str) -> str | None:
        pass

    @staticmethod
    def token_from_url(url: str) -> str | None:
        pass

    @classmethod
    def id_from_url_implemented(cls) -> bool:
        if cls.id_from_url is not BaseParser.id_from_url:
            return True
        return False

    def get_feed_urls(self) -> list[str]:
        return self.empty_list

    def crawl_feed(self, feed_url: str = "") -> list[typing.Any]:
        return self.empty_list

    def feed_urls_implemented(self) -> bool:
        if (
            type(self).crawl_feed is not BaseParser.crawl_feed
            and type(self).get_feed_urls is not BaseParser.get_feed_urls
        ):
            return True
        return False

    def crawl_urls_caller(
        self,
        urls: list[str],
        wanted_filters: QuerySet | None = None,
        wanted_only: bool = False,
        preselected_wanted_matches: dict[str, list["WantedGallery"]] | None = None,
    ):
        self.wanted_matches_count = 0
        self.link_run = self._start_link_run(urls)
        self._recorded_links = set()
        self._links_to_finish = {}
        self.provider_ban = None
        error = ""
        try:
            self.crawl_urls(
                urls,
                wanted_filters=wanted_filters,
                wanted_only=wanted_only,
                preselected_wanted_matches=preselected_wanted_matches,
            )
        except ProviderBannedError as e:
            self.provider_ban = e
            error = str(e)
            logger.warning("Provider %s stopped crawling: %s", self.name, e)
        except BaseException:
            error = traceback.format_exc()
            logger.critical(error)
        # A ban isn't the links' fault: they are left pending for the delayed task, without counting an attempt.
        self._finish_recorded_links(succeeded=not error, count_attempt=self.provider_ban is None)
        self._finish_link_run(error)
        close_old_connections()

    def _finish_recorded_links(self, succeeded: bool, count_attempt: bool = True) -> None:
        """Mark the seen links this crawl took as processed, or count a failed attempt so the next run retries them
        (up to MAX_LINK_PROCESS_ATTEMPTS). Only for parsers without link capture, the others finish their own."""
        links_to_finish = list(self._links_to_finish.values())
        self._links_to_finish = {}
        if not links_to_finish:
            return
        from viewer.models import ProcessedLinks

        try:
            for group in chunks(links_to_finish, 900):
                pending = ProcessedLinks.objects.filter(pk__in=group, status=ProcessedLinks.Status.PENDING)
                if succeeded:
                    pending.update(status=ProcessedLinks.Status.PROCESSED, processed_date=django_tz.now())
                elif count_attempt:
                    pending.update(process_attempts=F("process_attempts") + 1)
                    ProcessedLinks.objects.filter(
                        pk__in=group,
                        status=ProcessedLinks.Status.PENDING,
                        process_attempts__gte=MAX_LINK_PROCESS_ATTEMPTS,
                    ).update(status=ProcessedLinks.Status.FAILED)
            if not succeeded:
                logger.warning(
                    "The crawl failed, %d seen links are left pending to be retried by the next run.",
                    len(links_to_finish),
                )
        except Exception as e:
            logger.warning("Could not update the status of the seen links: %s", e)

    def current_monitored_link(self) -> typing.Any | None:
        return getattr(self.own_settings, "monitored_link", None) or getattr(self.settings, "monitored_link", None)

    def _start_link_run(self, urls: list[str]) -> MonitoredLinkRun | None:
        """Start recording the stats of a monitored link run. Only for the crawl of the monitored link's own URL:
        tasks chained from it (e.g. newer versions of a gallery) carry its settings, but aren't runs."""
        monitored_link = self.current_monitored_link()
        if monitored_link is None or not getattr(monitored_link, "pk", None) or monitored_link.url not in urls:
            return None
        if self.supports_link_capture and getattr(self.settings, "capture_links_only", False):
            kind = MonitoredLinkRun.Kind.CAPTURE
        elif self.supports_link_capture and getattr(self.settings, "skip_link_capture", False):
            kind = MonitoredLinkRun.Kind.PROCESS
        else:
            kind = MonitoredLinkRun.Kind.FULL
        try:
            from viewer.models import Provider

            return MonitoredLinkRun.objects.create(
                monitored_link_id=monitored_link.pk,
                provider=Provider.objects.filter(slug=self.name).first(),
                kind=kind,
            )
        except Exception as e:
            logger.warning("Could not record the run of monitored link %s: %s", monitored_link.pk, e)
            return None

    def _finish_link_run(self, error: str = "") -> None:
        link_run = self.link_run
        self.link_run = None
        if link_run is None:
            return
        link_run.finished = django_tz.now()
        link_run.wanted_matches = self.wanted_matches_count
        link_run.error = error[-2000:]
        try:
            link_run.save()
        except Exception as e:
            logger.warning("Could not save the run of monitored link %s: %s", link_run.monitored_link_id, e)

    def _note_run_stop(self, reason: str) -> None:
        """Why the monitored link run stopped reading the index/feed pages."""
        if self.link_run is not None:
            self.link_run.stop_reason = reason

    def _get_provider(self) -> "Provider":
        from viewer.models import Provider

        provider = Provider.objects.filter(slug=self.name).first()
        if not provider:
            provider, _ = Provider.objects.get_or_create(slug=self.name, defaults={"name": self.name.capitalize()})
        return provider

    def _stop_on_seen_enabled(self, monitored_link: typing.Any) -> bool:
        stop_on_seen_val = getattr(monitored_link, "stop_on_seen_link", None)
        if stop_on_seen_val in ("on", "ON", True):
            return True
        if stop_on_seen_val in ("off", "OFF", False):
            return False
        return bool(
            getattr(self.own_settings, "stop_on_seen_links", False)
            or getattr(self.own_settings, "stop_on_seen_link", False)
            or getattr(self.settings, "stop_on_seen_links", False)
            or getattr(self.settings, "stop_on_seen_link", False)
        )

    def _capturing_links_only(self) -> bool:
        """Separate frequencies capture run: found links are stored as pending for the process run. Parsers that
        can't capture separately crawl and process in a single run, even if asked to only capture."""
        return self.supports_link_capture and bool(getattr(self.settings, "capture_links_only", False))

    def _record_seen_links(self, links: Iterable[tuple[str, str]]) -> tuple[list[tuple[str, str]], bool]:
        """Record the (source id, url) links read from an index/feed page, in page order, as seen by the current
        monitored link, and count them in its run as new or already known.

        Returns the links to process and whether to stop reading more pages: with stop on seen links, the links
        from the first one seen by an earlier run onwards are left out. Crawls that aren't of a monitored link
        (on-demand) don't record anything nor stop.

        New links are stored as pending, and only marked as processed once they were: by the process step of
        parsers with link capture (``_load_pending_links``), or at the end of a successful crawl for the others
        (``_finish_recorded_links``). For the latter, links left pending by a failed crawl don't count as seen,
        so the next run processes them again instead of stopping on them."""
        link_list = list(links)
        monitored_link = self.current_monitored_link()
        if monitored_link is None:
            return link_list, False

        stop_on_seen = self._stop_on_seen_enabled(monitored_link)
        finishes_in_crawl = not self.supports_link_capture

        try:
            from viewer.models import ProcessedLinks

            provider = self._get_provider()
        except Exception as e:
            logger.warning("Could not access Provider or ProcessedLinks: %s", e)
            return link_list, False

        known_rows = ProcessedLinks.objects.filter(
            provider=provider,
            source_id__in=[source_id for source_id, _ in link_list],
            monitored_link=monitored_link,
        ).values_list("pk", "source_id", "status")
        retry_pks: dict[str, int] = {}
        seen_source_ids: set[str] = set()
        for pk, source_id, status in known_rows:
            if finishes_in_crawl and status == ProcessedLinks.Status.PENDING:
                retry_pks[source_id] = pk
            else:
                seen_source_ids.add(source_id)

        to_process: list[tuple[str, str]] = []
        to_create: list[ProcessedLinks] = []
        should_stop = False
        known_count = 0

        for source_id, url in link_list:
            if source_id in retry_pks:
                # Left pending by a failed crawl: processed again, not a reason to stop.
                known_count += 1
                to_process.append((source_id, url))
                self._links_to_finish[source_id] = retry_pks.pop(source_id)
            elif source_id in seen_source_ids:
                known_count += 1
                if stop_on_seen:
                    logger.info(
                        "Encountered previously processed link %s (source_id: %s) for monitored link %s, stopping (setting: stop_on_seen_links).",
                        url,
                        source_id,
                        getattr(monitored_link, "name", monitored_link),
                    )
                    should_stop = True
                    break
                to_process.append((source_id, url))
            else:
                to_process.append((source_id, url))
                to_create.append(
                    ProcessedLinks(
                        provider=provider,
                        monitored_link=monitored_link,
                        source_id=source_id,
                        url=url,
                        status=ProcessedLinks.Status.PENDING,
                    )
                )
                seen_source_ids.add(source_id)

        if to_create:
            try:
                ProcessedLinks.objects.bulk_create(to_create, ignore_conflicts=True)
                self._recorded_links.update(link.source_id for link in to_create)
                if finishes_in_crawl:
                    self._links_to_finish.update(
                        ProcessedLinks.objects.filter(
                            provider=provider,
                            monitored_link=monitored_link,
                            source_id__in=[link.source_id for link in to_create],
                            status=ProcessedLinks.Status.PENDING,
                        ).values_list("source_id", "pk")
                    )
            except Exception as e:
                logger.warning("Could not bulk create ProcessedLinks: %s", e)

        if self.link_run is not None:
            self.link_run.links_found += known_count + len(to_create)
            self.link_run.links_new += len(to_create)
            self.link_run.links_known += known_count
            if should_stop:
                self.link_run.stop_reason = MonitoredLinkRun.StopReason.SEEN_LINK

        return to_process, should_stop

    def _recent_seen_links(self, monitored_link: typing.Any, provider: "Provider") -> dict[str, str]:
        """Links (source id -> url) seen within the monitored link's "how long after already seen" window, if it's
        configured to use them."""
        from viewer.models import ProcessedLinks
        from viewer.models.events import MonitoredLink as MLModel

        already_seen_mode = (
            getattr(monitored_link, "already_seen_links_mode", None)
            or getattr(self.own_settings, "already_seen_links_mode", None)
            or getattr(self.settings, "already_seen_links_mode", None)
            or "dont_use"
        )
        if already_seen_mode not in (MLModel.AlreadySeenLinksMode.USE_BEFORE_NOW, "use_before_now", "use_x_time_before"):
            return {}
        window_duration = (
            getattr(monitored_link, "how_long_after_already_seen", None)
            or getattr(self.own_settings, "how_long_after_already_seen", None)
            or getattr(self.settings, "how_long_after_already_seen", None)
        )
        if isinstance(window_duration, (int, float)):
            window_duration = timedelta(seconds=window_duration)
        if not window_duration or window_duration.total_seconds() <= 0:
            return {}
        cutoff = django_tz.now() - window_duration
        recent_links = {
            source_id: url
            for source_id, url in ProcessedLinks.objects.filter(
                provider=provider,
                monitored_link=monitored_link,
                create_date__gte=cutoff,
            ).values_list("source_id", "url")
            if url
        }
        logger.info(
            "Found %d links seen within the last %s for monitored link %s.",
            len(recent_links),
            window_duration,
            getattr(monitored_link, "name", monitored_link),
        )
        return recent_links

    def extract_gallery_urls(self, urls: list[str]) -> set[str]:
        """Filter and expand input URLs into unique gallery URLs for :meth:`crawl_urls`.

        Subclasses that support feeds or index/container pages override this hook while reusing
        the shared database check, metadata evaluation, wanted matching, and downloader dispatch.
        """
        unique_urls: set[str] = set()
        for url in urls:
            if not self.accepts_url(url, self.settings):
                logger.warning("Invalid URL, skipping: %s", url)
                continue
            unique_urls.add(url)
        return unique_urls

    def evaluate_and_dispatch_galleries(
        self,
        galleries_data: Iterable[GalleryData | None],
        gallery_wanted_lists: dict[str, list["WantedGallery"]],
        *,
        total_evaluated: int,
        wanted_filters: QuerySet | None = None,
        wanted_only: bool = False,
    ) -> None:
        """Apply ban checks and wanted filters to fetched ``GalleryData`` and dispatch to downloaders."""
        gallery_data_list: list[GalleryData] = []
        banned_count = 0
        unmatched_wanted_count = 0
        matched_wanted_count = 0
        errors = 0

        for internal_gallery_data in galleries_data:
            if internal_gallery_data is None or not internal_gallery_data.link:
                errors += 1
                continue

            banned_result, banned_reasons = self.general_utils.discard_by_gallery_data(
                internal_gallery_data.tags, internal_gallery_data.uploader, gallery_data=internal_gallery_data
            )

            if banned_result:
                banned_count += 1
                if not self.settings.silent_processing:
                    logger.info(
                        "Skipping gallery link %s, discarded reasons: %s",
                        internal_gallery_data.link,
                        banned_reasons,
                    )
                continue

            if wanted_filters:
                self.compare_gallery_with_wanted_filters(
                    internal_gallery_data, internal_gallery_data.link, wanted_filters, gallery_wanted_lists
                )
                if wanted_only and not gallery_wanted_lists[internal_gallery_data.gid]:
                    unmatched_wanted_count += 1
                    continue

            if len(gallery_wanted_lists.get(internal_gallery_data.gid, [])) > 0:
                matched_wanted_count += 1

            gallery_data_list.append(internal_gallery_data)

        self.log_metadata_evaluation_summary(
            total_evaluated=total_evaluated,
            accepted=len(gallery_data_list),
            matched_wanted=matched_wanted_count,
            unmatched_wanted=unmatched_wanted_count,
            banned=banned_count,
            errors=errors,
            wanted_filters=bool(wanted_filters),
            wanted_only=wanted_only,
        )

        self.pass_gallery_data_to_downloaders(gallery_data_list, gallery_wanted_lists)

    def crawl_urls(
        self,
        urls: list[str],
        wanted_filters: QuerySet | None = None,
        wanted_only: bool = False,
        preselected_wanted_matches: dict[str, list["WantedGallery"]] | None = None,
    ) -> None:
        gallery_wanted_lists: dict[str, list["WantedGallery"]] = preselected_wanted_matches or defaultdict(list)

        if not self.downloaders:
            logger.warning("No downloaders enabled, returning.")
            return

        unique_urls = self.extract_gallery_urls(urls)

        fetch_format_galleries: list[str] = []
        is_bulk_unique = len(unique_urls) > 50 or self.settings.silent_processing
        discarded_count = 0
        for gallery in unique_urls:
            gid = self.id_from_url(gallery)
            if not gid:
                continue

            discard_approved, discard_message = self.discard_gallery_by_internal_checks(gallery_id=gid, link=gallery)

            if discard_approved:
                discarded_count += 1
                if not is_bulk_unique and not self.settings.silent_processing:
                    logger.info(discard_message)
                continue

            fetch_format_galleries.append(gallery)

        self.log_database_check_summary(
            total=len(unique_urls),
            existing=discarded_count,
            discarded=discarded_count,
            to_update=0,
        )

        collector = getattr(self.settings, "crawl_batch_collector", None)
        summary_log = (
            logger.debug if (collector is not None and getattr(collector, "suppress_summary_logs", True)) else logger.info
        )

        if len(fetch_format_galleries) == 0:
            summary_log("No galleries need downloading, returning.")
            return

        summary_log(
            "Queued %d galleries to fetch metadata (out of %d total).",
            len(fetch_format_galleries),
            len(unique_urls),
        )

        galleries_data = self.fetch_multiple_gallery_data(fetch_format_galleries)
        if not galleries_data:
            return

        self.evaluate_and_dispatch_galleries(
            galleries_data,
            gallery_wanted_lists,
            total_evaluated=len(fetch_format_galleries),
            wanted_filters=wanted_filters,
            wanted_only=wanted_only,
        )

    def post_gallery_processing(self, gallery_entry: "Gallery", gallery_data: "GalleryData"):
        pass

    def is_current_link_non_current(self, gallery_data: "GalleryData") -> bool:
        return False

    def log_database_check_summary(
        self,
        total: int,
        existing: int,
        discarded: int,
        to_update: int = 0,
        logger_override: logging.Logger | None = None,
    ) -> None:
        if total == 0:
            return
        link_run = getattr(self, "link_run", None)
        if link_run is not None:
            link_run.links_in_database += existing
        collector = getattr(self.settings, "crawl_batch_collector", None)
        if collector is not None:
            collector.record_db_check(
                provider=self.name,
                total=total,
                existing=existing,
                discarded=discarded,
                to_update=to_update,
            )
        log = logger_override or getattr(sys.modules.get(self.__module__), "logger", None) or logging.getLogger(self.__module__)
        emit = log.debug if (collector is not None and getattr(collector, "suppress_summary_logs", True)) else log.info
        new_count = total - existing
        if existing > 0:
            emit(
                "Database check for %d galleries: %d existing (%d discarded, %d to update), %d new.",
                total,
                existing,
                discarded,
                to_update,
                new_count,
            )
        else:
            emit(
                "Database check for %d galleries: 0 existing in database (all %d new).",
                total,
                total,
            )

    def log_metadata_evaluation_summary(
        self,
        total_evaluated: int,
        accepted: int,
        matched_wanted: int = 0,
        unmatched_wanted: int = 0,
        banned: int = 0,
        errors: int = 0,
        wanted_filters: bool = False,
        wanted_only: bool = False,
        logger_override: logging.Logger | None = None,
    ) -> None:
        if total_evaluated == 0:
            return
        link_run = getattr(self, "link_run", None)
        if link_run is not None:
            link_run.links_evaluated += total_evaluated
            link_run.links_accepted += accepted
            link_run.links_banned += banned
            link_run.api_errors += errors
        collector = getattr(self.settings, "crawl_batch_collector", None)
        if collector is not None:
            collector.record_metadata_check(
                provider=self.name,
                total_evaluated=total_evaluated,
                accepted=accepted,
                matched_wanted=matched_wanted,
                unmatched_wanted=unmatched_wanted,
                banned=banned,
                errors=errors,
                wanted_filters=wanted_filters,
                wanted_only=wanted_only,
            )
        log = logger_override or getattr(sys.modules.get(self.__module__), "logger", None) or logging.getLogger(self.__module__)
        emit = log.debug if (collector is not None and getattr(collector, "suppress_summary_logs", True)) else log.info
        extra_banned = f", {banned} discarded (banned data)" if banned else ""
        extra_errors = f", {errors} API/network errors" if errors else ""
        if wanted_filters:
            if wanted_only:
                emit(
                    "Metadata check for %d galleries: %d matched wanted filters, %d skipped as non-matching (wanted-only mode)%s%s.",
                    total_evaluated,
                    matched_wanted,
                    unmatched_wanted,
                    extra_banned,
                    extra_errors,
                )
            else:
                emit(
                    "Metadata check for %d galleries: %d to process (%d matched wanted filters)%s%s.",
                    total_evaluated,
                    accepted,
                    matched_wanted,
                    extra_banned,
                    extra_errors,
                )
        else:
            emit(
                "Metadata check for %d galleries: %d to process%s%s.",
                total_evaluated,
                accepted,
                extra_banned,
                extra_errors,
            )

    def pass_gallery_data_to_downloaders(
        self,
        gallery_data_list: list[GalleryData],
        gallery_wanted_lists: dict[str, list["WantedGallery"]],
        force_provider: bool = False,
    ):
        gallery_count = len(gallery_data_list)
        collector = getattr(self.settings, "crawl_batch_collector", None)
        summary_log = (
            logger.debug if (collector is not None and getattr(collector, "suppress_summary_logs", True)) else logger.info
        )

        total_matched_galleries = len(gallery_wanted_lists)
        total_filter_matches = sum(len(flist) for flist in gallery_wanted_lists.values()) if total_matched_galleries > 0 else 0
        if total_matched_galleries > 0:
            summary_log(
                "WantedGallery matching complete: %d galleries matched (%d total filter matches).",
                total_matched_galleries,
                total_filter_matches,
            )

        if self.time_taken_wanted:
            summary_log(
                "Time taken to compare with WantedGallery: {} seconds.".format(int(self.time_taken_wanted + 0.5))
            )

        should_dispatch = (
            getattr(self.settings, "is_worker_process", False)
            and getattr(self.settings, "current_task_type", "") in ("web_crawler", "webcrawler")
            and getattr(self.settings, "dispatch_gallery_creation", True)
            and gallery_count > 0
        )

        if collector is not None:
            collector.record_download_dispatch(
                provider=self.name,
                gallery_count=gallery_count,
                wanted_galleries_matched=total_matched_galleries,
                wanted_filter_matches=total_filter_matches,
                dispatched=should_dispatch,
            )

        if gallery_count == 0:
            summary_log("No galleries need downloading, returning.")
            return
        else:
            summary_log("{} galleries for downloaders to work with.".format(gallery_count))

        if should_dispatch:
            from workers import client as worker_client
            from workers.serialization import serialize_settings_options

            links = [g.link for g in gallery_data_list if g.link] or [f"{g.provider}:{g.gid}" for g in gallery_data_list]
            base_settings = getattr(self.settings, "_base_settings", None)
            task_options = serialize_settings_options(self.settings, base_settings=base_settings)
            task_options["provider"] = self.name
            task_options["force_provider"] = force_provider
            task_options["galleries_data"] = [g.to_dict() for g in gallery_data_list]
            task_options["gallery_wanted_lists"] = {
                gid: [wg.pk for wg in wg_list if hasattr(wg, "pk")]
                for gid, wg_list in gallery_wanted_lists.items()
            }

            task = worker_client.enqueue(
                args=links,
                task_type="gallery_creator",
                override_options=task_options,
                user=getattr(self.settings, "archive_user", None),
                reason=getattr(self.settings, "archive_reason", "") or "",
                event_action=getattr(self.settings, "event_action", "") or "CRAWL",
                priority=getattr(self.settings, "current_task_priority", 10),
            )
            summary_log(
                "Dispatched %d galleries to 'gallery_creator' task #%d to unlock web_crawler queue.",
                gallery_count,
                task.pk,
            )
            return

        if not self.settings.update_metadata_mode:
            downloaders_msg = "Downloaders (name, priority):"

            for downloader in self.downloaders:
                downloaders_msg += " ({}, {})".format(downloader[0], downloader[1])
            logger.info(downloaders_msg)

        activity_cb = getattr(self.settings, "activity_callback", None)
        is_cancelled = getattr(self.settings, "is_cancelled", None)

        for i, gallery in enumerate(gallery_data_list, start=1):
            if callable(is_cancelled) and is_cancelled():
                raise TaskCancelledError(f"Task cancelled while processing gallery {i} of {gallery_count}")
            ping_activity(activity_cb)

            if (
                self.last_used_downloader is not None
                and self.last_used_downloader.type not in self.__SKIP_WAIT_TIME_DOWNLOADER_TYPES
                and getattr(self.last_used_downloader, "queued_download_data", None) is None
            ):
                # We can't assume that every parser has its own downloader,
                # could be from another provider, so we can't directly use self.own_settings
                last_used_provider = self.last_used_downloader.provider
                if last_used_provider in self.settings.providers:
                    time.sleep(self.settings.providers[last_used_provider].wait_timer)
                elif self.own_settings:
                    time.sleep(self.own_settings.wait_timer)
                else:
                    time.sleep(self.settings.wait_timer)

            if not self.settings.silent_processing:
                logger.info("Working with gallery {} of {}".format(i, gallery_count))
            elif i % 500 == 0 or i == gallery_count:
                logger.info("Processing gallery %d of %d (%.1f%%)", i, gallery_count, (i / gallery_count) * 100)

            if self.settings.add_as_public:
                gallery.public = True
            self.work_gallery_data(gallery, gallery_wanted_lists, force_provider)

        if gallery_count > 50:
            logger.info("Finished processing all %d galleries for provider %s.", gallery_count, self.name)

    def work_gallery_data(
        self, gallery: GalleryData, gallery_wanted_lists: dict[str, list["WantedGallery"]], force_provider: bool = False
    ) -> None:

        if not self.settings.silent_processing:
            if gallery.title is not None:
                logger.info("Title: {}. Link: {}".format(gallery.title, gallery.link))
            else:
                logger.info("Link: {}".format(gallery.link))

        if self.settings.add_as_deleted:
            # Created with this status, instead of marked afterwards, so that it's never seen as a normal gallery.
            gallery.status = Gallery.StatusChoices.DELETED
            gallery.public = False
            to_use_downloaders = self.settings.provider_context.get_downloaders(
                self.settings, self.general_utils, filter_provider=self.name, filter_type="info", force=True
            )
            if not to_use_downloaders:
                logger.error(
                    "Link: {} can't be added as deleted, provider {} has no info downloader.".format(
                        gallery.link, self.name
                    )
                )
                self.notify_gallery(None, gallery.link, "failed")
                return
            logger.info("Link: {} will be added as deleted.".format(gallery.link))
        # If there's a WG match, and we are processing submitted galleries, revert the downloaders to default.
        elif (
            len(gallery_wanted_lists[gallery.gid]) > 0
            and len(self.downloaders) == 1
            and self.downloaders[0][0].type == "submit"
        ):
            to_use_downloaders = self.settings.provider_context.get_downloaders(
                self.settings, self.general_utils, filter_provider=self.name, priorities=self.settings.back_up_downloaders
            )
            downloaders_msg = "WantedGallery match, reverting to default downloaders (name, priority):"
            for downloader in to_use_downloaders:
                downloaders_msg += " ({}, {})".format(downloader[0], downloader[1])
            logger.info(downloaders_msg)
        elif force_provider:
            to_use_downloaders = self.settings.provider_context.get_downloaders(
                self.settings, self.general_utils, filter_provider=gallery.provider
            )
            downloaders_msg = "Forcing downloaders to Gallery provider: {}. Downloaders (name, priority):".format(
                gallery.provider
            )
            for downloader in to_use_downloaders:
                downloaders_msg += " ({}, {})".format(downloader[0], downloader[1])
            logger.info(downloaders_msg)
        else:
            to_use_downloaders = self.downloaders

        is_link_non_current = False

        if self.settings.non_current_links_as_deleted:
            is_link_non_current = self.is_current_link_non_current(gallery)
            if is_link_non_current:
                to_use_downloaders = self.settings.provider_context.get_downloaders(
                    self.settings, self.general_utils, filter_provider=self.name, filter_type="info", force=True
                )
                logger.info("Link: {} detected as non-current, it will be added as deleted.".format(gallery.link))

        for cnt, downloader in enumerate(to_use_downloaders):
            downloader[0].init_download(copy.deepcopy(gallery), wanted_gallery_list=gallery_wanted_lists[gallery.gid])

            if downloader[0].return_code == 1:

                if (cnt + 1) == len(to_use_downloaders) and downloader[0].mark_hidden_if_last:
                    if downloader[0].gallery_db_entry:
                        downloader[0].gallery_db_entry.hidden = True
                        downloader[0].gallery_db_entry.simple_save()

                self.last_used_downloader = downloader[0]
                if not downloader[0].archive_only:
                    for wanted_gallery in gallery_wanted_lists[gallery.gid]:
                        FoundGallery.objects.get_or_create(
                            wanted_gallery=wanted_gallery, gallery=downloader[0].gallery_db_entry
                        )

                    if len(gallery_wanted_lists[gallery.gid]) > 0:
                        wanted_gallery_found.send(
                            sender=Gallery,
                            gallery=downloader[0].gallery_db_entry,
                            archive=downloader[0].archive_db_entry,
                            wanted_gallery_list=gallery_wanted_lists[gallery.gid],
                        )
                if downloader[0].archive_db_entry:
                    if not downloader[0].archive_only and downloader[0].gallery_db_entry:
                        logger.info(
                            "Download complete, using downloader: {}. Archive link: {}. Gallery link: {}".format(
                                downloader[0],
                                downloader[0].archive_db_entry.get_absolute_url(),
                                downloader[0].gallery_db_entry.get_absolute_url(),
                            )
                        )
                        self.notify_gallery(downloader[0].gallery_db_entry, gallery.link, "success")
                        self.notify_archive(downloader[0].archive_db_entry, gallery.link, "success")
                    else:
                        logger.info(
                            "Download complete, using downloader: {}. Archive link: {}. No gallery associated".format(
                                downloader[0],
                                downloader[0].archive_db_entry.get_absolute_url(),
                            )
                        )
                        self.notify_archive(downloader[0].archive_db_entry, gallery.link, "success")
                elif downloader[0].gallery_db_entry:
                    if not self.settings.silent_processing:
                        logger.info(
                            "Download completed successfully (gallery only), using downloader: {}. Gallery link: {}".format(
                                downloader[0], downloader[0].gallery_db_entry.get_absolute_url()
                            )
                        )
                    self.notify_gallery(downloader[0].gallery_db_entry, gallery.link, "success")

                    # Process possible nested galleries (contained, magazine)
                    # To avoid downloading extra Archives, it will only be possible to auto add Gallery only downloads
                    # Second, to avoid keeping check of already processed galleries, considering they could be
                    # downloaded from different queues, it will only work with 1 level deep, so that no infinite
                    # nesting happens
                    # Note that we have a filter here to not add galleries that already exist.
                    # If the gallery already exists, the relationship will be set backwards, without
                    # needing to process the Gallery directly
                    # Also, don't auto download related galleries when check submissions
                    if (
                        not self.settings.stop_nested
                        and self.settings.auto_download_nested
                        and self.settings.workers.web_queue
                        and self.downloaders[0][0].type != "submit"
                    ):
                        from core.base.crawl_requests import WebCrawlRequest

                        if gallery.gallery_contains_gids:
                            existing_gids = Gallery.objects.filter(
                                gid__in=gallery.gallery_contains_gids, provider=gallery.provider
                            ).values_list("gid", flat=True)

                            gallery_urls = [
                                Gallery(gid=x, provider=gallery.provider).get_link()
                                for x in gallery.gallery_contains_gids
                                if x not in existing_gids
                            ]
                            if gallery_urls:
                                logger.info(
                                    "Gallery: {} contains galleries: {}, adding to queue".format(
                                        downloader[0].gallery_db_entry.get_absolute_url(), gallery_urls
                                    )
                                )
                                self.settings.workers.web_queue.enqueue_request(
                                    WebCrawlRequest(urls=gallery_urls, stop_nested=True),
                                    override_options=self.settings,
                                )

                        if gallery.magazine_chapters_gids:
                            existing_gids = Gallery.objects.filter(
                                gid__in=gallery.magazine_chapters_gids, provider=gallery.provider
                            ).values_list("gid", flat=True)

                            gallery_urls = [
                                Gallery(gid=x, provider=gallery.provider).get_link()
                                for x in gallery.magazine_chapters_gids
                                if x not in existing_gids
                            ]

                            if gallery_urls:
                                logger.info(
                                    "Gallery: {} is a magazine and contains galleries: {}, adding to queue".format(
                                        downloader[0].gallery_db_entry.get_absolute_url(), gallery_urls
                                    )
                                )
                                self.settings.workers.web_queue.enqueue_request(
                                    WebCrawlRequest(urls=gallery_urls, stop_nested=True),
                                    override_options=self.settings,
                                )

                        if gallery.magazine_gid and not Gallery.objects.filter(
                            gid=gallery.magazine_gid, provider=gallery.provider
                        ):
                            gallery_url = Gallery(
                                gid=gallery.magazine_gid, provider=gallery.provider
                            ).get_link()
                            logger.info(
                                "Gallery: {} is in magazine: {}, adding to queue".format(
                                    downloader[0].gallery_db_entry.get_absolute_url(), gallery_url
                                )
                            )
                            self.settings.workers.web_queue.enqueue_request(
                                WebCrawlRequest(urls=[gallery_url], stop_nested=True),
                                override_options=self.settings,
                            )

                        if gallery.gallery_container_gid and not Gallery.objects.filter(
                            gid=gallery.gallery_container_gid, provider=gallery.provider
                        ):
                            gallery_url = Gallery(
                                gid=gallery.gallery_container_gid, provider=gallery.provider
                            ).get_link()
                            logger.info(
                                "Gallery: {} is contained in: {}, adding to queue".format(
                                    downloader[0].gallery_db_entry.get_absolute_url(), gallery_url
                                )
                            )
                            self.settings.workers.web_queue.enqueue_request(
                                WebCrawlRequest(urls=[gallery_url], stop_nested=True),
                                override_options=self.settings,
                            )

                    self.post_gallery_processing(downloader[0].gallery_db_entry, gallery)

                    if self.settings.non_current_links_as_deleted:
                        if is_link_non_current:
                            downloader[0].gallery_db_entry.mark_as_deleted()

                return
            elif downloader[0].return_code == 0 and (cnt + 1) == len(to_use_downloaders):
                self.last_used_downloader = None
                if not downloader[0].archive_only:
                    downloader[0].original_gallery = gallery
                    downloader[0].original_gallery.dl_type = "failed"
                    downloader[0].original_gallery.hidden = True
                    downloader[0].update_gallery_db()
                    if downloader[0].gallery_db_entry:
                        logger.error(
                            "Download completed unsuccessfully using downloader: {},"
                            " set as failed as it's the last one. Gallery link: {}".format(
                                downloader[0], downloader[0].gallery_db_entry.get_absolute_url()
                            )
                        )
                        self.notify_gallery(downloader[0].gallery_db_entry, gallery.link, "failed")
                        for wanted_gallery in gallery_wanted_lists[gallery.gid]:
                            FoundGallery.objects.get_or_create(
                                wanted_gallery=wanted_gallery, gallery=downloader[0].gallery_db_entry
                            )

                        self.post_gallery_processing(downloader[0].gallery_db_entry, gallery)

                        if self.settings.non_current_links_as_deleted:
                            if self.is_current_link_non_current(gallery):
                                downloader[0].gallery_db_entry.mark_as_deleted()

                    else:
                        logger.error(
                            "Download completed unsuccessfully using downloader: {},"
                            " could not set as failed, no entry was updated on the database".format(downloader[0])
                        )
                else:
                    logger.error(
                        "Download completed unsuccessfully using downloader: {},"
                        " no entry was updated on the database".format(downloader[0])
                    )
                    self.notify_gallery(None, gallery.link, "failed")
            else:
                logger.info(
                    "Download was unsuccessful, using downloader {}. Trying with the next downloader.".format(
                        downloader[0],
                    )
                )


# This assumes we got the data in the format that the API uses ("gc" format).
class InternalParser(BaseParser):
    name = ""
    ignore = True

    def crawl_json(
        self, json_string: str, wanted_filters: QuerySet | None = None, wanted_only: bool = False
    ) -> None:

        dict_list = []
        json_decoded = json.loads(json_string)

        if isinstance(json_decoded, dict):
            dict_list.append(json_decoded)
        elif isinstance(json_decoded, list):
            dict_list = json_decoded

        galleries_gids = []
        found_galleries = set()
        total_galleries_filtered: list[GalleryData] = []
        gallery_wanted_lists: dict[str, list["WantedGallery"]] = defaultdict(list)

        for gallery in dict_list:
            galleries_gids.append(gallery["gid"])
            gallery["posted"] = datetime.fromtimestamp(int(gallery["posted"]), timezone.utc)
            gallery_data = GalleryData(**gallery)
            total_galleries_filtered.append(gallery_data)

        existing_galleries_in_db = set()
        discarded_count = 0
        for galleries_gid_group in list(chunks(galleries_gids, 900)):
            for found_gallery in Gallery.objects.filter(gid__in=galleries_gid_group):
                existing_galleries_in_db.add(found_gallery.gid)
                discard_approved, discard_message = self.discard_gallery_by_internal_checks(
                    gallery=found_gallery, link=found_gallery.get_link()
                )

                if discard_approved:
                    discarded_count += 1
                    logger.info(discard_message)
                    found_galleries.add(found_gallery.gid)

        self.log_database_check_summary(
            total=len(galleries_gids),
            existing=len(existing_galleries_in_db),
            discarded=discarded_count,
            to_update=len(existing_galleries_in_db) - discarded_count,
        )

        banned_count = 0
        unmatched_wanted_count = 0
        matched_wanted_count = 0
        processed_count = 0

        feed_gids = [g.gid for g in total_galleries_filtered if g.gid not in found_galleries]
        with self._prefetch_found_galleries(feed_gids) if wanted_filters else nullcontext():
            for count, gallery_data in enumerate(total_galleries_filtered):

                if gallery_data.gid in found_galleries:
                    continue

                banned_result, banned_reasons = self.general_utils.discard_by_gallery_data(
                    gallery_data.tags, gallery_data.uploader
                )

                if banned_result:
                    banned_count += 1
                    self.notify_gallery(None, gallery_data.link, "banned_data")
                    logger.info(
                        "Gallery {} of {}: Skipping gallery link {}, discarded reasons: {}".format(
                            count, len(total_galleries_filtered), gallery_data.title, banned_reasons
                        )
                    )
                    continue

                if wanted_filters:
                    self.compare_gallery_with_wanted_filters(
                        gallery_data, gallery_data.link, wanted_filters, gallery_wanted_lists
                    )
                    if wanted_only and not gallery_wanted_lists[gallery_data.gid]:
                        unmatched_wanted_count += 1
                        continue

                if len(gallery_wanted_lists.get(gallery_data.gid, [])) > 0:
                    matched_wanted_count += 1

                processed_count += 1
                logger.info(
                    "Gallery {} of {}:  Gallery {} will be processed.".format(
                        count, len(total_galleries_filtered), gallery_data.title
                    )
                )

                if gallery_data.thumbnail:
                    original_thumbnail_url = gallery_data.thumbnail_url

                    gallery_data.thumbnail_url = gallery_data.thumbnail

                    gallery_instance = Gallery.objects.update_or_create_from_values(gallery_data)

                    gallery_instance.thumbnail_url = original_thumbnail_url or ""

                    gallery_instance.save()
                else:
                    Gallery.objects.update_or_create_from_values(gallery_data)

        self.log_metadata_evaluation_summary(
            total_evaluated=len(total_galleries_filtered) - len(found_galleries),
            accepted=processed_count,
            matched_wanted=matched_wanted_count,
            unmatched_wanted=unmatched_wanted_count,
            banned=banned_count,
            errors=0,
            wanted_filters=bool(wanted_filters),
            wanted_only=wanted_only,
        )
