# -*- coding: utf-8 -*-
import copy
import logging
import typing
import urllib.parse
from collections import defaultdict
from collections.abc import Iterable, Iterator
from datetime import datetime, timezone
import re
from urllib.parse import urljoin

from core.base.parsers import BaseParser
from core.base.types import GalleryData
from viewer.models import Gallery, MonitoredLinkRun
from core.base.utilities import chunks, request_by_provider, construct_request_dict

from .utilities import ChaikaGalleryData
from . import constants

if typing.TYPE_CHECKING:
    from viewer.models import WantedGallery
    from core.base.setup import Settings

logger = logging.getLogger(__name__)


def without_aggregations(feed_url: str) -> str:
    """The es-gallery-json URL with ``no_agg``: the crawler only reads the hits and the paginator, and counting the
    facets takes the server longer than the hits (seconds on a large index)."""
    parsed = urllib.parse.urlparse(feed_url)
    query = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
    if "no_agg" in query:
        return feed_url
    query["no_agg"] = ["1"]
    return urllib.parse.urlunparse(parsed._replace(query=urllib.parse.urlencode(query, doseq=True)))


# Generic parser, meaning that only downloads archives, no metadata.
class Parser(BaseParser):
    name = constants.provider_name
    ignore = False
    accepted_urls = ["gs=", "as=", "gsp=", "gd=", "/archive/", "/gallery/", "/es-gallery-json/"]

    def __init__(self, settings: "Settings") -> None:
        super().__init__(settings)
        self.web_request_function = request_by_provider(
            self.name + "_web", 1, self.own_settings.wait_timer
        )
        # gid -> (chaika thumbnail url, original thumbnail url), used by the metadata updater.
        self.pending_thumbnails: dict[str, tuple[str, str | None]] = {}

    @classmethod
    def accepts_url(cls, url: str, settings: "Settings | None" = None) -> bool:
        if not any(word in url for word in cls.accepted_urls):
            return False
        own_settings = settings.providers.get(cls.name) if settings is not None else None
        base_url = getattr(own_settings, "url", constants.base_url)
        return base_url in url

    def filter_accepted_urls(self, urls: Iterable[str]) -> list[str]:
        return [x for x in urls if any(word in x for word in self.accepted_urls) and self.own_settings.url in x]

    def get_feed_urls(self) -> list[str]:
        return [
            self.own_settings.feed_url,
        ]

    def crawl_feed(self, feed_url: str = "") -> list[ChaikaGalleryData]:

        request_dict = construct_request_dict(self.settings, self.own_settings)

        response = self.web_request_function(
            feed_url,
            request_dict,
            post=False,
        )

        dict_list = []

        if not response:
            return []

        try:
            json_decoded = response.json()
        except (ValueError, KeyError):
            logger.error("Could not parse response to JSON: {}".format(response.text))
            return []

        if isinstance(json_decoded, dict):
            if "galleries" in json_decoded:
                dict_list = json_decoded["galleries"]
            else:
                dict_list.append(json_decoded)
        elif isinstance(json_decoded, list):
            dict_list = json_decoded

        total_galleries_filtered: list[ChaikaGalleryData] = []

        for gallery in dict_list:
            if "result" in gallery:
                continue
            gallery["posted"] = datetime.fromtimestamp(int(gallery["posted"]), timezone.utc)
            gallery_data = ChaikaGalleryData(**gallery)
            total_galleries_filtered.append(gallery_data)

        return total_galleries_filtered

    def crawl_elastic_json_paginated(self, feed_url: str = "") -> list[ChaikaGalleryData]:
        """Read every page of an es-gallery-json search. When crawling a monitored link, the galleries found are
        recorded as its seen links and, with stop on seen links, the crawl ends at the first one seen before."""

        unique_urls: dict[str, ChaikaGalleryData] = dict()
        feed_url = without_aggregations(feed_url)

        while True:

            parsed = urllib.parse.urlparse(feed_url)
            query = urllib.parse.parse_qs(parsed.query)
            if "page" in query:
                current_page = int(query["page"][0])
            else:
                params = {"page": ["1"]}
                query.update(params)
                new_query = urllib.parse.urlencode(query, doseq=True)
                feed_url = urllib.parse.urlunparse(list(parsed[0:4]) + [new_query] + list(parsed[5:]))
                current_page = 1

            request_dict = construct_request_dict(self.settings, self.own_settings)

            response = self.web_request_function(
                feed_url,
                request_dict,
                post=False,
            )

            if not response:
                self._note_run_stop(MonitoredLinkRun.StopReason.NO_RESPONSE)
                break

            try:
                json_decoded = response.json()
            except (ValueError, KeyError):
                logger.error("Could not parse response to JSON: {}".format(response.text))
                self._note_run_stop(MonitoredLinkRun.StopReason.NO_RESPONSE)
                break

            dict_list = json_decoded["hits"]
            limit_page = json_decoded["paginator"]["num_pages"]

            if self.link_run is not None:
                self.link_run.pages_crawled += 1

            # (seen link id, gallery) of this page, in page order.
            page_galleries: list[tuple[str, ChaikaGalleryData]] = []

            for gallery in dict_list:
                gallery["posted"] = datetime.fromisoformat(gallery["posted_date"].replace("+0000", "+00:00"))
                gallery["link"] = gallery["source_url"]
                parser = self.settings.provider_context.get_parsers(self.settings, filter_name=gallery["provider"])[0]
                gid = parser.id_from_url(gallery["source_url"])
                if gid:
                    token = parser.token_from_url(gallery["source_url"])
                    gallery["token"] = token
                    gallery["tags"] = [x["full"] for x in gallery["tags"]]
                    if "gid" in gallery:
                        del gallery["gid"]
                    gallery_data = ChaikaGalleryData(gid, **gallery)
                    if "source_thumbnail" in gallery:
                        gallery_data.thumbnail_url = gallery["source_thumbnail"]
                    if gallery["source_url"] not in unique_urls:
                        page_galleries.append((self.seen_link_id(gallery_data), gallery_data))

            if not dict_list:
                logger.info("Empty page found, ending")
                self._note_run_stop(MonitoredLinkRun.StopReason.END_OF_RESULTS)
                break

            to_process, should_stop = self._record_seen_links(
                [(seen_id, str(gallery_data.link)) for seen_id, gallery_data in page_galleries]
            )
            to_process_ids = {seen_id for seen_id, _ in to_process}
            if should_stop:
                # The seen links within the "already seen" window are processed again. Chaika needs the gallery
                # data to process a link, so only the ones on this page can be.
                monitored_link = self.current_monitored_link()
                to_process_ids.update(self._recent_seen_links(monitored_link, self._get_provider()).keys())
            for seen_id, gallery_data in page_galleries:
                if seen_id in to_process_ids:
                    unique_urls[str(gallery_data.link)] = gallery_data

            if should_stop:
                break

            if self.own_settings.stop_page_number is not None:
                if current_page >= self.own_settings.stop_page_number:
                    logger.info(
                        "Got to stop page number: {}, "
                        "ending (setting: provider.stop_page_number).".format(self.own_settings.stop_page_number)
                    )
                    self._note_run_stop(MonitoredLinkRun.StopReason.STOP_PAGE)
                    break

            if current_page >= limit_page:
                logger.info(
                    "Got to last page: {}.".format(
                        limit_page
                    )
                )
                self._note_run_stop(MonitoredLinkRun.StopReason.END_OF_RESULTS)
                break

            current_page += 1
            params = {"page": [str(current_page)]}
            query.update(params)
            new_query = urllib.parse.urlencode(query, doseq=True)
            feed_url = urllib.parse.urlunparse(list(parsed[0:4]) + [new_query] + list(parsed[5:]))

        total_galleries_filtered: list[ChaikaGalleryData] = list(unique_urls.values())

        return total_galleries_filtered

    @staticmethod
    def seen_link_id(gallery_data: GalleryData) -> str:
        """Chaika keeps its own seen links, of galleries from several real providers: the gid alone could repeat."""
        return "{}:{}".format(gallery_data.provider, gallery_data.gid)

    def crawl_elastic_json(self, feed_url: str = "") -> list[ChaikaGalleryData]:

        # Since this source only has metadata, we re-enable other downloaders

        request_dict = construct_request_dict(self.settings, self.own_settings)

        response = self.web_request_function(
            without_aggregations(feed_url),
            request_dict,
            post=False,
        )

        if not response:
            return []

        try:
            json_decoded = response.json()
        except (ValueError, KeyError):
            logger.error("Could not parse response to JSON: {}".format(response.text))
            return []

        dict_list = json_decoded["hits"]

        total_galleries_filtered: list[ChaikaGalleryData] = []

        for gallery in dict_list:
            gallery["posted"] = datetime.fromisoformat(gallery["posted_date"].replace("+0000", "+00:00"))
            gallery["link"] = gallery["source_url"]
            parser = self.settings.provider_context.get_parsers(self.settings, filter_name=gallery["provider"])[0]
            gid = parser.id_from_url(gallery["source_url"])
            if gid:
                token = (parser.token_from_url(gallery["source_url"]),)
                gallery["token"] = token
                gallery["tags"] = [x["full"] for x in gallery["tags"]]
                if "gid" in gallery:
                    del gallery["gid"]
                gallery_data = ChaikaGalleryData(gid, **gallery)
                total_galleries_filtered.append(gallery_data)

        return total_galleries_filtered

    def fetch_gallery_dicts_from_link(
        self, url: str, request_dict: dict[str, typing.Any] | None = None
    ) -> list[dict[str, typing.Any]] | None:
        """Get the gallery data, as returned by the API, for a single /archive/<pk>/ or /gallery/<pk>/ link.

        Returns None if the request failed, or an empty list if the link does not point to a gallery.
        """
        if request_dict is None:
            request_dict = construct_request_dict(self.settings, self.own_settings)

        dict_list: list[dict[str, typing.Any]] = []
        api_url = urljoin(self.own_settings.url, constants.api_path)

        if "/archive/" in url:
            match_archive_pk = re.search(r"/archive/(\d+)/", url)
            if match_archive_pk:
                request_dict["params"] = {"archive": match_archive_pk.group(1)}
                archive_response = self.web_request_function(
                    api_url,
                    request_dict,
                    post=False,
                )
                if not archive_response:
                    logger.error("Did not get a response from URL: {}".format(api_url))
                    return None
                try:
                    json_decoded = archive_response.json()
                except (ValueError, KeyError):
                    logger.error("Could not parse response to JSON: {}".format(archive_response.text))
                    return None
                if json_decoded["gallery"]:
                    request_dict["params"] = {"gd": json_decoded["gallery"]}
                    gallery_response = self.web_request_function(
                        api_url,
                        request_dict,
                        post=False,
                    )
                    if not gallery_response:
                        logger.error("Did not get a response from URL: {}".format(api_url))
                        return None
                    try:
                        json_decoded = gallery_response.json()
                        dict_list.append(json_decoded)
                    except (ValueError, KeyError):
                        logger.error("Could not parse response to JSON: {}".format(gallery_response.text))
                        return None
                else:
                    logger.error("Archive: {} does not have an associated Gallery".format(url))
                    return None
        elif "/gallery/" in url:
            match_gallery_pk = re.search(r"/gallery/(\d+)/", url)
            if match_gallery_pk:
                request_dict["params"] = {"gd": match_gallery_pk.group(1)}
                gallery_response = self.web_request_function(
                    api_url,
                    request_dict,
                    post=False,
                )
                if not gallery_response:
                    logger.error("Did not get a response from URL: {}".format(api_url))
                    return None
                try:
                    json_decoded = gallery_response.json()
                    dict_list.append(json_decoded)
                except (ValueError, KeyError):
                    logger.error("Could not parse response to JSON: {}".format(gallery_response.text))
                    return None

        return dict_list

    # Support for core.web.gallery_updater.GalleryMetadataUpdater
    update_fetch_chunk_size = 10

    def filter_update_urls(self, urls: Iterable[str]) -> list[str]:
        return [
            x
            for x in super().filter_update_urls(urls)
            if re.search(r"/(gallery|archive)/\d+/", x)
        ]

    def fetch_gallery_data_for_update(self, url_list: list[str]) -> list[GalleryData]:
        galleries_data: list[GalleryData] = []
        request_dict = construct_request_dict(self.settings, self.own_settings)

        for url in url_list:
            api_dicts = self.fetch_gallery_dicts_from_link(url, dict(request_dict))
            if not api_dicts:
                continue
            for gallery in api_dicts:
                if "result" in gallery:
                    continue
                gallery["posted"] = datetime.fromtimestamp(int(gallery["posted"]), timezone.utc)
                gallery_data = ChaikaGalleryData(**gallery)
                # An update keeps this instance's status (deleted, denied), it's only copied when creating a gallery.
                gallery_data.status = None
                # Chaika serves its own copy of the thumbnail. As in crawl_urls, don't store its local path/URL
                # in the Gallery, the thumbnail is downloaded from there in after_gallery_update.
                if gallery_data.thumbnail:
                    self.pending_thumbnails[gallery_data.gid] = (str(gallery_data.thumbnail), gallery_data.thumbnail_url)
                    gallery_data.thumbnail = ""
                    gallery_data.thumbnail_url = ""
                galleries_data.append(gallery_data)

        return galleries_data

    def after_gallery_update(self, gallery: "Gallery", gallery_data: GalleryData) -> None:
        pending = self.pending_thumbnails.pop(gallery_data.gid, None)
        if not pending:
            return
        chaika_thumbnail_url, original_thumbnail_url = pending

        gallery.thumbnail_url = chaika_thumbnail_url
        gallery.fetch_thumbnail(force_provider=self.name)
        gallery.thumbnail_url = original_thumbnail_url or ""
        gallery.save()

    def do_get_gallery_discard_reason(
        self, gallery_id: str | None = None, link: str = "", gallery: "Gallery | None" = None
    ) -> tuple[bool, str]:
        if (
            not gallery
            and gallery_id
            and getattr(self.settings, "current_task_type", "")
            in ("gallery_creator", "gallery_worker", "create_galleries")
        ):
            gallery = Gallery.objects.filter_first(gid=gallery_id, provider=self.name)
            if gallery and not gallery.archive_set.all() and not self.settings.replace_metadata:
                return False, "Gallery {title}, {ext_link} pre-created by chaika crawl without archives, processing.".format(
                    ext_link=gallery.get_link(),
                    title=gallery.title,
                )
        return super().do_get_gallery_discard_reason(gallery_id=gallery_id, link=link, gallery=gallery)

    @staticmethod
    def _gallery_data_from_api_dicts(dict_list: Iterable[dict[str, typing.Any]]) -> list[ChaikaGalleryData]:
        """Gallery data from the galleries returned by the API (gd, gs, gsp)."""
        galleries_data: list[ChaikaGalleryData] = []
        for gal_dict in dict_list:
            if "result" in gal_dict:
                continue
            gal_dict["posted"] = datetime.fromtimestamp(int(gal_dict["posted"]), timezone.utc)
            galleries_data.append(ChaikaGalleryData(**gal_dict))
        return galleries_data

    @staticmethod
    def _is_paginated_api_search(url: str) -> bool:
        query = urllib.parse.parse_qs(urllib.parse.urlparse(url).query, keep_blank_values=True)
        return "gsp" in query

    def _api_search_pages(self, url: str) -> Iterator[list[ChaikaGalleryData]]:
        """The galleries of each page of a paginated API search (gsp), from the page in the URL (the first one if
        it isn't set) to the last one, or to provider.stop_page_number. Pages are read as they are processed, to
        copy a whole instance without keeping all its galleries in memory."""
        parsed = urllib.parse.urlparse(url)
        query = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
        try:
            current_page = max(1, int(query.get("page", ["1"])[0]))
        except ValueError:
            current_page = 1

        while True:
            query["page"] = [str(current_page)]
            page_url = urllib.parse.urlunparse(parsed._replace(query=urllib.parse.urlencode(query, doseq=True)))

            response = self.web_request_function(
                page_url,
                construct_request_dict(self.settings, self.own_settings),
                post=False,
            )
            if not response:
                logger.error("Did not get a response from URL: {}".format(page_url))
                self._note_run_stop(MonitoredLinkRun.StopReason.NO_RESPONSE)
                return
            try:
                json_decoded = response.json()
            except (ValueError, KeyError):
                logger.error("Could not parse response to JSON: {}".format(response.text))
                self._note_run_stop(MonitoredLinkRun.StopReason.NO_RESPONSE)
                return
            if not isinstance(json_decoded, dict) or "galleries" not in json_decoded:
                logger.error("Unexpected response from paginated search URL: {}".format(page_url))
                self._note_run_stop(MonitoredLinkRun.StopReason.NO_RESPONSE)
                return

            if self.link_run is not None:
                self.link_run.pages_crawled += 1
            logger.info(
                "Paginated search page {} of {} ({} galleries in total).".format(
                    json_decoded.get("number", current_page),
                    json_decoded.get("num_pages", "?"),
                    json_decoded.get("count", "?"),
                )
            )

            yield self._gallery_data_from_api_dicts(json_decoded["galleries"])

            if not json_decoded.get("has_next"):
                logger.info("Got to last page: {}.".format(current_page))
                self._note_run_stop(MonitoredLinkRun.StopReason.END_OF_RESULTS)
                return
            if self.own_settings.stop_page_number is not None and current_page >= self.own_settings.stop_page_number:
                logger.info(
                    "Got to stop page number: {}, "
                    "ending (setting: provider.stop_page_number).".format(self.own_settings.stop_page_number)
                )
                self._note_run_stop(MonitoredLinkRun.StopReason.STOP_PAGE)
                return
            current_page += 1

    def crawl_urls(
        self,
        urls: list[str],
        wanted_filters=None,
        wanted_only: bool = False,
        preselected_wanted_matches: dict[str, list["WantedGallery"]] | None = None,
    ) -> None:

        # If we are crawling an url from a Wanted source (MonitoredLinks), force download using default downloaders
        # from each gallery's original provider, instead of just downloading the archive from chaika
        # This helps in providing a way of having a high frequency crawler that captures most links, then having
        # another instance that parses the results from that one.

        for url in urls:

            request_dict = construct_request_dict(self.settings, self.own_settings)
            pages: Iterable[list[ChaikaGalleryData]]

            if "/archive/" in url or "/gallery/" in url:
                api_dicts = self.fetch_gallery_dicts_from_link(url, request_dict)
                if api_dicts is None:
                    continue
                pages = [self._gallery_data_from_api_dicts(api_dicts)]
            elif "/es-gallery-json/" in url:
                parse_results = self.crawl_elastic_json_paginated(url)
                if parse_results:
                    logger.info(
                        "Provided JSON URL for provider ({}), found {} links".format(self.name, len(parse_results))
                    )
                pages = [parse_results]
            elif self._is_paginated_api_search(url):
                pages = self._api_search_pages(url)
            else:
                response = self.web_request_function(
                    url,
                    request_dict,
                    post=False,
                )

                if not response:
                    logger.error("Did not get a response from URL: {}".format(url))
                    continue

                try:
                    json_decoded = response.json()
                except (ValueError, KeyError):
                    logger.error("Could not parse response to JSON: {}".format(response.text))
                    continue

                dict_list = []
                if isinstance(json_decoded, dict):
                    if "galleries" in json_decoded:
                        dict_list = json_decoded["galleries"]
                    else:
                        dict_list.append(json_decoded)
                elif isinstance(json_decoded, list):
                    dict_list = json_decoded
                pages = [self._gallery_data_from_api_dicts(dict_list)]

            gallery_wanted_lists: dict[str, list["WantedGallery"]] = preselected_wanted_matches or defaultdict(list)
            gallery_data_list: list[ChaikaGalleryData] = []

            for page_galleries in pages:
                gallery_data_list.extend(
                    self._process_crawled_galleries(page_galleries, wanted_filters, wanted_only, gallery_wanted_lists)
                )

            if wanted_only:
                from core.base.crawl_requests import WebCrawlRequest

                gallery_links = [x.link for x in gallery_data_list if x.link]
                preselected_pairs: list[tuple[str, int]] = []
                for matched_gallery_id, matched_gallery_wgs in gallery_wanted_lists.items():
                    for gallery_wg in matched_gallery_wgs:
                        if gallery_wg.pk is not None:
                            preselected_pairs.append((str(matched_gallery_id), int(gallery_wg.pk)))

                if self.settings.workers.web_queue and gallery_links:
                    self.settings.workers.web_queue.enqueue_request(
                        WebCrawlRequest(
                            urls=gallery_links,
                            no_wanted_check=True,
                            preselect_wanted_matches=preselected_pairs,
                        ),
                        override_options=self.settings,
                    )

    def _process_crawled_galleries(
        self,
        total_galleries_filtered: list[ChaikaGalleryData],
        wanted_filters,
        wanted_only: bool,
        gallery_wanted_lists: dict[str, list["WantedGallery"]],
    ) -> list[ChaikaGalleryData]:
        """Create the galleries read from chaika that aren't in the database, and pass their archives to the
        downloaders. Returns the galleries to enqueue by their own link, when wanted_only."""

        # (provider, gid): galleries from several real providers could share a gid.
        gids_by_provider: dict[str, list[str]] = defaultdict(list)
        for gallery in total_galleries_filtered:
            gids_by_provider[gallery.provider].append(gallery.gid)

        found_galleries: set[tuple[str, str]] = set()
        in_database_count = 0
        for provider, provider_gids in gids_by_provider.items():
            for galleries_gid_group in list(chunks(provider_gids, 900)):
                for found_gallery in Gallery.objects.filter(provider=provider, gid__in=galleries_gid_group):
                    in_database_count += 1
                    discard_approved, discard_message = self.discard_gallery_by_internal_checks(
                        gallery=found_gallery, link=found_gallery.get_link()
                    )

                    if discard_approved:
                        if not self.settings.silent_processing:
                            logger.info("{} Real GID: {}".format(discard_message, found_gallery.gid))
                        found_galleries.add((found_gallery.provider, found_gallery.gid))

        gallery_data_list: list[ChaikaGalleryData] = []

        logger.info("Already found galleries: {}".format(len(found_galleries)))

        evaluated_count = 0
        banned_count = 0
        accepted_count = 0
        for count, gallery in enumerate(total_galleries_filtered, start=1):

            if (gallery.provider, gallery.gid) in found_galleries:
                continue
            evaluated_count += 1

            banned_result, banned_reasons = self.general_utils.discard_by_gallery_data(
                gallery.tags, gallery.uploader, gallery_data=gallery
            )

            if banned_result:
                banned_count += 1
                if not self.settings.silent_processing:
                    logger.info("Skipping gallery link {}, discarded reasons: {}".format(gallery.title, banned_reasons))
                continue

            if wanted_filters:
                self.compare_gallery_with_wanted_filters(gallery, gallery.link, wanted_filters, gallery_wanted_lists)

                if wanted_only and not gallery_wanted_lists[gallery.gid]:
                    continue

            accepted_count += 1
            logger.info(
                "Gallery {} of {}: Gallery {} (Real GID: {}) will be processed.".format(
                    count, len(total_galleries_filtered), gallery.title, gallery.gid
                )
            )

            if not self.own_settings.keep_source_status:
                # Created with the default status (normal), not the one in the crawled instance.
                gallery.status = None

            if self.settings.add_as_deleted:
                gallery.status = Gallery.StatusChoices.DELETED
                gallery.public = False
                gallery.dl_type = "info"
                if self.settings.gallery_reason:
                    gallery.reason = self.settings.gallery_reason

            # We predownload the thumbnail for not wanted to avoid adding
            # too much code to parsers to deal with an existing Gallery
            if not wanted_only:

                if gallery.thumbnail:
                    original_thumbnail_url = gallery.thumbnail_url
                    chaika_thumbnail_url = gallery.thumbnail

                    gallery.thumbnail_url = ""
                    gallery.thumbnail = ""

                    gallery_obj = Gallery.objects.update_or_create_from_values(gallery)

                    gallery_obj.thumbnail_url = chaika_thumbnail_url

                    gallery_obj.fetch_thumbnail(force_provider=self.name)

                    gallery_obj.thumbnail_url = original_thumbnail_url or ""

                    gallery_obj.save()
                else:
                    gallery_obj = Gallery.objects.update_or_create_from_values(gallery)

                # Already created with all its metadata, there's nothing left for the downloaders to do: added as
                # deleted, deleted in the crawled instance (with keep_source_status), or metadata only.
                if (
                    self.settings.add_as_deleted
                    or gallery.status == Gallery.StatusChoices.DELETED
                    or self.own_settings.metadata_only
                ):
                    self.notify_gallery(gallery_obj, gallery.link, "success")
                    continue

            if wanted_only:
                gallery_data_list.append(gallery)
            else:
                # we don't force providers if the link already has an own archive to download
                if gallery.archives:
                    archive_galleries: list[GalleryData] = []
                    for archive in gallery.archives:
                        archive_gallery = copy.copy(gallery)
                        archive_gallery.temp_archive = archive
                        archive_galleries.append(archive_gallery)
                    self.pass_gallery_data_to_downloaders(archive_galleries, gallery_wanted_lists)

        if self.link_run is not None:
            # Chaika already returns the metadata, every gallery not discarded by the database check is evaluated.
            self.link_run.links_to_process += len(total_galleries_filtered)
            self.link_run.links_in_database += in_database_count
            self.link_run.links_evaluated += evaluated_count
            self.link_run.links_banned += banned_count
            self.link_run.links_accepted += accepted_count

        return gallery_data_list


API = (Parser,)
