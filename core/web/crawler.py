import argparse
import logging
import os
import threading
import typing
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from typing import Any

import requests
from django.db.models import QuerySet, Q

from core.base.crawl_requests import (
    ArgumentParserError,
    WebCrawlRequest,
    YieldingArgumentParser,
    add_web_crawler_arguments,
    isolate_crawl_settings,
)
from core.base.parsers import BaseParser, InternalParser
from viewer.models import Gallery, WantedGallery

if typing.TYPE_CHECKING:
    from core.base.setup import Settings

logger = logging.getLogger(__name__)


def raise_provider_ban(parsers: "Iterable[BaseParser]") -> None:
    """Raise the ban that stopped a provider's crawl thread (the longest one, if several did), so the worker puts the
    task back in the queue to start after it, instead of marking it as done. The other providers' work is kept: a
    delayed task finds their galleries already added."""
    bans = [parser.provider_ban for parser in parsers if parser.provider_ban is not None]
    if bans:
        raise max(bans, key=lambda ban: ban.retry_after)


class WebCrawler:

    def __init__(self, settings: "Settings") -> None:
        self.settings = settings
        self.parse_error = False

    def get_args(self, arg_line: Sequence[str]) -> argparse.Namespace | ArgumentParserError:
        """Thin CLI argparse adapter retained for CLI callers and tests."""
        parser = YieldingArgumentParser(prog="PandaBackupLinks")
        add_web_crawler_arguments(parser)

        try:
            args = parser.parse_args(list(arg_line))
            self.parse_error = False
        except ArgumentParserError as e:
            self.parse_error = True
            return e

        if args.file:
            with open(args.file, "r", encoding="utf-8") as handle:
                args.url.extend([line.rstrip("\r\n") for line in handle if line.rstrip("\r\n")])

        return args

    def start_crawling(
        self,
        arg_line: Sequence[str] | WebCrawlRequest,
        override_options: "Settings | Mapping[str, Any] | None" = None,
        use_argparser: bool = True,
        user: Any = None,
        reason: str | None = None,
        event_action: str | None = None,
    ) -> None:
        if isinstance(arg_line, WebCrawlRequest):
            self.crawl(
                arg_line,
                override_options=override_options,
                user=user,
                reason=reason,
                event_action=event_action,
            )
            return

        if use_argparser:
            self.start_crawling_parse_args(
                list(arg_line),
                override_options=override_options,
                user=user,
                reason=reason,
                event_action=event_action,
            )
        else:
            self.crawl(
                WebCrawlRequest(urls=list(arg_line)),
                override_options=override_options,
                user=user,
                reason=reason,
                event_action=event_action,
            )

    def start_crawling_parse_args(
        self,
        arg_line: list[str],
        override_options: "Settings | Mapping[str, Any] | None" = None,
        user: Any = None,
        reason: str | None = None,
        event_action: str | None = None,
    ) -> None:
        try:
            request = WebCrawlRequest.from_argv(arg_line)
            self.parse_error = False
        except ArgumentParserError as e:
            self.parse_error = True
            logger.info(str(e))
            return

        self.crawl(
            request,
            override_options=override_options,
            user=user,
            reason=reason,
            event_action=event_action,
        )

    def _resolve_settings(self, override_options: "Settings | Mapping[str, Any] | None") -> "Settings":
        if override_options is None:
            return isolate_crawl_settings(self.settings)
        if isinstance(override_options, Mapping):
            from workers.serialization import deserialize_settings_options

            return deserialize_settings_options(self.settings, dict(override_options))
        return isolate_crawl_settings(override_options)

    def crawl_json_source(
        self,
        request: WebCrawlRequest,
        current_settings: "Settings",
        wanted_filters: QuerySet | None,
    ) -> None:
        assert request.json_source is not None
        if os.path.isfile(request.json_source):
            with open(request.json_source, "r", encoding="utf8") as f:
                json_string = f.read()
                logger.info("Crawling a Panda Backup JSON string from a file.")
        else:
            proxies = getattr(current_settings, "proxies", None)
            if not proxies and getattr(current_settings, "proxy", None):
                proxies = {"http": current_settings.proxy, "https": current_settings.proxy}
            response = requests.get(request.json_source, timeout=current_settings.timeout_timer, proxies=proxies)
            json_string = response.text
            logger.info("Crawling a Panda Backup JSON string from a URL.")
        crawler = InternalParser(current_settings)
        crawler.crawl_json(json_string, wanted_filters=wanted_filters, wanted_only=request.wanted_only)

    def crawl(
        self,
        request: WebCrawlRequest,
        override_options: "Settings | Mapping[str, Any] | None" = None,
        user: Any = None,
        reason: str | None = None,
        event_action: str | None = None,
    ) -> None:
        """Execute a typed ``WebCrawlRequest`` without mutating ``self.settings`` in place."""
        current_settings = self._resolve_settings(override_options)

        if user:
            current_settings.archive_user = user
        if reason:
            current_settings.archive_reason = reason
        if event_action:
            current_settings.event_action = event_action

        if request.ignore_global_filters or getattr(current_settings, "ignore_global_filters", False):
            current_settings.ignore_global_filters = True

        if request.wait_timer is not None:
            current_settings.wait_timer = request.wait_timer

        if request.queue_archive_downloads is not None:
            current_settings.queue_archive_downloads = bool(request.queue_archive_downloads)

        if request.dispatch_gallery_creation is not None:
            current_settings.dispatch_gallery_creation = bool(request.dispatch_gallery_creation)

        urls_to_crawl = list(request.urls)

        if request.retry_failed:
            current_settings.retry_failed = True
            current_settings.replace_metadata = True
            if request.retry_failed_provider:
                found_galleries = Gallery.objects.filter_dl_type("failed", provider=request.retry_failed_provider)
            else:
                found_galleries = Gallery.objects.filter_dl_type("failed")
            for gallery in found_galleries:
                urls_to_crawl.append(gallery.get_link())

        if request.retry_dl_type:
            current_settings.retry_failed = True
            current_settings.replace_metadata = True
            found_galleries = Gallery.objects.filter_dl_type(request.retry_dl_type)
            for gallery in found_galleries:
                urls_to_crawl.append(gallery.get_link())

        if request.retry_wrong_filesize:
            current_settings.retry_failed = True
            current_settings.replace_metadata = True
            all_galleries = Gallery.objects.different_filesize_archive()
            for gallery in all_galleries:
                urls_to_crawl.append(gallery.get_link())

        if request.update_newer_than:
            self.update_galleries_newer_than(request, current_settings)

        if request.update_missing_thumbnails is not None:
            self.update_galleries_missing_thumbnails(request, current_settings)

        if request.reason:
            current_settings.archive_reason = request.reason
            current_settings.gallery_reason = request.reason

        if request.details:
            current_settings.archive_details = request.details

        if request.stop_nested:
            current_settings.stop_nested = True

        current_settings.link_child = request.link_child or None
        current_settings.link_newer = request.link_newer or None

        current_settings.capture_links_only = bool(request.capture_links_only)
        current_settings.skip_link_capture = bool(request.skip_link_capture)

        preselected_wanted_matches: dict[str, list["WantedGallery"]] | None = None
        if request.preselect_wanted_matches:
            logger.info("Note: Preselected WantedGallery matches were provided.")
            preselected_wanted_matches = defaultdict(list)
            for preselected_gid, preselected_wg_id in request.preselect_wanted_matches:
                wg = WantedGallery.objects.filter(pk=int(preselected_wg_id)).first()
                if wg:
                    preselected_wanted_matches[preselected_gid].append(wg)

        provider_filter_list = list(request.include_providers)
        parsers = current_settings.provider_context.get_parsers(current_settings, filter_names=provider_filter_list)

        if request.crawl_from_feed:
            for parser in parsers:
                if parser.feed_urls_implemented():
                    urls_to_crawl.extend(parser.get_feed_urls())

        if len(urls_to_crawl) == 0 and not request.json_source:
            logger.info("No urls to crawl, Web Crawler done.")
            return

        to_use_urls = set(urls_to_crawl)

        if request.update_mode or current_settings.update_metadata_mode:
            wanted_filters: QuerySet | None = None
            current_settings.update_metadata_mode = True
        elif request.no_wanted_check or current_settings.add_as_deleted:
            wanted_filters = None
        elif request.restrict_wanted_gallery_ids:
            wanted_filters = WantedGallery.objects.filter(pk__in=request.restrict_wanted_gallery_ids)
        else:
            wanted_filters = WantedGallery.objects.eligible_to_search()

        if request.wanted_only and not wanted_filters:
            logger.info("Started wanted galleries only mode, but no eligible filter was found.")
            return

        if request.force_replace_metadata:
            current_settings.replace_metadata = True

        if request.force_failed:
            current_settings.retry_failed = True

        # This parser gets imported directly since it's for JSON data, not for crawling URLs yet.
        if request.json_source:
            self.crawl_json_source(request, current_settings, wanted_filters)

        provider_threads = []

        for parser in parsers:
            urls = parser.filter_accepted_urls(to_use_urls)
            if urls and not parser.supports_link_capture:
                if current_settings.skip_link_capture:
                    logger.info(
                        "Provider {} can't capture links separately, nothing to process apart from its "
                        "capture run, skipping.".format(parser.name)
                    )
                    to_use_urls.difference_update(urls)
                    continue
                if current_settings.capture_links_only:
                    logger.warning(
                        "Provider {} can't capture links separately, crawling and processing in a single run.".format(
                            parser.name
                        )
                    )
            if urls:
                to_use_urls.difference_update(urls)
                logger.info(
                    "Crawling {} links from provider {}. Wanted galleries to check: {}".format(
                        len(urls), parser.name, wanted_filters.count() if wanted_filters else 0
                    )
                )
                provider_thread = threading.Thread(
                    name="provider_{}_thread".format(parser.name),
                    target=parser.crawl_urls_caller,
                    args=(urls,),
                    kwargs={
                        "wanted_filters": wanted_filters,
                        "wanted_only": request.wanted_only,
                        "preselected_wanted_matches": preselected_wanted_matches,
                    },
                )
                provider_thread.daemon = True
                provider_thread.start()
                provider_threads.append(provider_thread)

        for provider_thread in provider_threads:
            provider_thread.join()

        raise_provider_ban(parsers)
        logger.info("Web Crawler links crawling done.")

    def update_galleries_newer_than(self, request: WebCrawlRequest, current_settings: "Settings") -> None:
        galleries = Gallery.objects.filter(posted__gte=request.update_newer_than)
        if request.include_providers:
            galleries = galleries.filter(provider__in=request.include_providers)
        if request.exclude_providers:
            galleries = galleries.exclude(provider__in=request.exclude_providers)
        if galleries:
            logger.info(
                "Updating metadata for {} galleries posted after {}".format(
                    galleries.count(), request.update_newer_than
                )
            )

            gallery_links = [gallery.get_link() for gallery in galleries]
            parsers = current_settings.provider_context.get_parsers(current_settings)

            for parser in parsers:
                urls = parser.filter_accepted_urls(gallery_links)
                galleries_data = parser.fetch_multiple_gallery_data(urls)
                if galleries_data:
                    for gallery_data in galleries_data:
                        single_gallery = Gallery.objects.update_or_create_from_values(gallery_data)
                        for archive in single_gallery.archive_set.all():
                            archive.set_titles_from_gallery(single_gallery)
                            archive.set_tags_from_gallery(single_gallery)

    def update_galleries_missing_thumbnails(self, request: WebCrawlRequest, current_settings: "Settings") -> None:
        galleries = Gallery.objects.filter(Q(thumbnail_url="") | Q(thumbnail="")).order_by("id")

        if request.include_providers:
            galleries = galleries.filter(provider__in=request.include_providers)
        if request.exclude_providers:
            galleries = galleries.exclude(provider__in=request.exclude_providers)

        if request.update_missing_thumbnails:
            galleries = galleries[: request.update_missing_thumbnails]

        if galleries:
            logger.info("Updating metadata for {} galleries with missing thumbnail".format(galleries.count()))

            gallery_links = [gallery.get_link() for gallery in galleries]
            parsers = current_settings.provider_context.get_parsers(current_settings)

            for parser in parsers:
                urls = parser.filter_accepted_urls(gallery_links)
                galleries_data = parser.fetch_multiple_gallery_data(urls)
                if galleries_data:
                    for gallery_data in galleries_data:
                        gallery = Gallery.objects.update_or_create_from_values(gallery_data)
                        for archive in gallery.archive_set.all():
                            archive.set_titles_from_gallery(gallery)
                            archive.set_tags_from_gallery(gallery)
        else:
            logger.info("No galleries with missing thumbnail after applying filters")
