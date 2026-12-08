# -*- coding: utf-8 -*-
import logging
import re

import bs4
from bs4 import BeautifulSoup

from core.base.parsers import BaseParser
from core.base.utilities import translate_tag_list, construct_request_dict
from core.base.types import GalleryData
from . import constants
from viewer.models import Gallery

logger = logging.getLogger(__name__)


class Parser(BaseParser):
    name = constants.provider_name
    accepted_urls = [constants.main_page, constants.rss_url]

    def get_values_from_gallery_link(self, link: str) -> GalleryData | None:

        request_dict = construct_request_dict(self.settings, self.own_settings)

        response = self.web_request(
            link,
            request_dict,
            post=False,
        )

        if not response:
            logger.error("Got no response from: {}".format(link))
            return None

        response.encoding = "utf-8"

        match_string = re.compile(constants.main_page + r"/view/(\d+)/*$")

        tags = []

        soup = BeautifulSoup(response.text, "html.parser")

        content_containers = soup.find_all("div", class_="container")

        if not content_containers:
            logger.error("Could not find content containers")
            return None

        content_container = None

        for box_container in content_containers:
            if not isinstance(box_container, bs4.element.Tag):
                continue
            content_container = box_container.find("div", class_="box")
            if content_container:
                break

        if not isinstance(content_container, bs4.element.Tag):
            logger.error("Could not find content container")
            return None

        is_doujinshi = False

        artists_container = content_container.find_all("a", href=re.compile("/?q=artist:.*$"))

        for artist in artists_container:
            tags.append("artist:{}".format(artist.get_text()))

        language_container = content_container.find_all("a", href=re.compile("/?q=language:.*$"))

        for language in language_container:
            tags.append("language:{}".format(language.get_text()))

        magazine_container = content_container.find_all("a", href=re.compile("/?q=magazine:.*$"))

        for magazine in magazine_container:
            tags.append("magazine:{}".format(magazine.get_text()))

        parody_container = content_container.find_all("a", href=re.compile("/?q=parody:.*$"))

        for parody in parody_container:
            tags.append("parody:{}".format(parody.get_text()))

        publisher_container = content_container.find_all("a", href=re.compile("/?q=publisher:.*$"))

        for publisher in publisher_container:
            tags.append("publisher:{}".format(publisher.get_text()))

        tags_container = content_container.find_all("a", href=re.compile("/?q=tag:.*$"))

        for tag in tags_container:
            tag_cleaned = tag.get_text().replace("\t", "").replace("\n", "")
            tags.append(tag_cleaned)

            if tag_cleaned == "doujin":
                is_doujinshi = True

        thumbnail_url_container = soup.find("meta", property="og:image")

        thumbnail_url = None

        if isinstance(thumbnail_url_container, bs4.element.Tag):
            thumbnail_content = thumbnail_url_container.get("content")
            if isinstance(thumbnail_content, str):
                thumbnail_url = thumbnail_content

        url_container = soup.find("meta", property="og:url")

        if not isinstance(url_container, bs4.element.Tag):
            logger.error("Could not find gallery info container")
            return None

        url_content = url_container.get("content")

        if not isinstance(url_content, str):
            logger.error("Could not find gallery info container")
            return None

        match_result = match_string.match(url_content)
        if not match_result:
            logger.error("Could not find gallery info container")
            return None

        gallery_id = match_result.group(1)

        gallery_title_container = content_container.find("h1", class_="title")

        if gallery_title_container:
            gallery_title = gallery_title_container.get_text()
        else:
            gallery_title = ""

        gallery = GalleryData(
            gallery_id,
            self.name,
            link=link,
            title=gallery_title,
            thumbnail_url=thumbnail_url,
            posted=None,
            filesize=0,
            expunged=False,
            tags=translate_tag_list(tags),
        )

        table_container = content_container.find("table", class_="view-page-details")

        if isinstance(table_container, bs4.element.Tag):
            tr_container = table_container.find_all("tr")

            for tr in tr_container:

                if isinstance(tr, bs4.element.Tag):

                    td_container = tr.find_all("td")

                    is_description = False
                    is_pages = False

                    for td in td_container:
                        if is_description:
                            gallery.comment = td.get_text().replace("\t", "").replace("\n", "")
                            is_description = False
                        if isinstance(td, bs4.element.Tag) and td.get_text() == "Description":
                            is_description = True

                        if is_pages:
                            right_text = td.get_text().replace("\t", "").replace("\n", "")
                            m = re.search(r"(\d+)", right_text)
                            if m:
                                gallery.filecount = int(m.group(1))
                            is_pages = False
                        if isinstance(td, bs4.element.Tag) and td.get_text() == "Pages":
                            is_pages = True

        gallery.archiver_key = "{}/zip/{}".format(constants.main_page, gallery_id)

        if is_doujinshi:
            gallery.category = "Doujinshi"
        else:
            gallery.category = "Manga"

        return gallery

    def get_feed_urls(self) -> list[str]:
        return [
            constants.rss_url,
        ]

    def crawl_feed(self, feed_url: str = "") -> list[str]:

        urls: list[str] = []

        if not feed_url:
            feed_url = constants.rss_url

        current_page = 1

        m = re.search(r".*?/page/(\d+)", feed_url)
        if m and m.group(1):
            current_page = int(m.group(1))
            feed_url = constants.rss_url

        while True:

            paged_feed_url = "{}/page/{}".format(feed_url, current_page)

            request_dict = construct_request_dict(self.settings, self.own_settings)

            response = self.web_request(
                paged_feed_url,
                request_dict,
                post=False,
            )

            if not response:
                logger.error("No response from URL: {}, returning".format(paged_feed_url))
                return urls

            response.encoding = "utf-8"

            match_string = re.compile(r"/view/(\d+)/*$")

            soup = BeautifulSoup(response.text, "html.parser")

            content_container = soup.find("div", class_="columns")

            if not isinstance(content_container, bs4.element.Tag):
                logger.error("Content container not found, returning")
                return urls

            url_containers = content_container.find_all("a", href=match_string)

            current_gids: list[str] = []

            for url_container in url_containers:

                if not isinstance(url_container, bs4.element.Tag):
                    continue

                url_link = url_container.get("href")

                complete_url = "{}{}".format(constants.main_page, url_link)

                gid = self.id_from_url(complete_url)

                if gid:
                    current_gids.append(gid)

            if len(current_gids) < 1:
                logger.info(
                    "Got to page {}, and we got less than 1 gallery, "
                    "meaning there is no more pages, stopping".format(current_page)
                )
                break

            used = Gallery.objects.filter(gid__in=current_gids, provider=constants.provider_name)

            if used.count() == len(current_gids):
                logger.info("Got to page {}, it has already been processed entirely, stopping".format(current_page))
                break

            used_gids = used.values_list("gid", flat=True)

            current_urls: list[str] = [
                "{}/view/{}".format(constants.main_page, x) for x in list(set(current_gids).difference(used_gids))
            ]

            urls.extend(current_urls)

            current_page += 1

        return urls

    def fetch_gallery_data(self, url: str) -> GalleryData | None:
        return self.get_values_from_gallery_link(url)

    @staticmethod
    def id_from_url(url: str) -> str | None:
        m = re.search(constants.main_page + r"/view/(\d+)/*$", url)
        if m and m.group(1):
            return m.group(1)
        else:
            return None

    def extract_gallery_urls(self, urls: list[str]) -> set[str]:
        unique_urls: set[str] = set()
        is_bulk = len(urls) > 50 or self.settings.silent_processing
        if is_bulk and not self.settings.silent_processing:
            logger.info("Classifying %d URLs for provider %s...", len(urls), self.name)

        skipped_invalid = 0
        for url in urls:
            if constants.main_page not in url:
                skipped_invalid += 1
                if not is_bulk:
                    logger.warning("Invalid URL, skipping: {}".format(url))
                continue

            if "/view/" in url or "/read/" in url or "/zip/" in url:
                if not is_bulk and not self.settings.silent_processing:
                    logger.info("Provided URL {} is a gallery link, adding".format(url))
                unique_urls.add(url)
                continue

            if constants.rss_url in url:
                feed_links = self.crawl_feed(url)
                unique_urls.update(feed_links)
                logger.info(
                    "Provided RSS URL for provider ({}), adding {} found links".format(self.name, len(feed_links))
                )
                continue

        if is_bulk and not self.settings.silent_processing:
            logger.info(
                "Extracted %d unique gallery links%s from %d URLs for provider %s.",
                len(unique_urls),
                f" ({skipped_invalid} invalid skipped)" if skipped_invalid else "",
                len(urls),
                self.name,
            )
        return unique_urls


API = (Parser,)
