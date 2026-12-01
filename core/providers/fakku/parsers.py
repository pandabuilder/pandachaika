# -*- coding: utf-8 -*-
import json
import logging
import re
import typing
from collections import defaultdict
from datetime import datetime

import bs4
import feedparser
from bs4 import BeautifulSoup
from django.db.models import QuerySet
from dateutil import parser as date_parser

from core.base.parsers import BaseParser
from core.base.utilities import construct_request_dict, get_oldest_entry_from_wayback
from core.base.types import GalleryData
from core.base.utilities import translate_tag
from . import constants, utilities

if typing.TYPE_CHECKING:
    from viewer.models import WantedGallery

logger = logging.getLogger(__name__)


class Parser(BaseParser):
    name = constants.provider_name
    accepted_urls = [constants.no_scheme_url]

    def get_values_from_gallery_link(self, link: str) -> GalleryData | None:

        request_dict = construct_request_dict(self.settings, self.own_settings)

        response = self.web_request(
            link,
            request_dict,
            post=False,
        )

        if response is None:
            logger.error("Could not get a valid response for link: {}".format(link))
            return None
        elif not response:
            logger.error("Could not get a valid response for link: {}, status code: {}, text: {}".format(link, response.status_code, response.text))
            return None

        response.encoding = "utf-8"
        new_text = re.sub(r'(<div class="right">\d+?)</b>', r"\1", response.text)

        if constants.main_url + "/magazines/" in link:
            gallery_data = self.process_magazine_page(link, new_text)
        else:
            gallery_data = self.process_regular_gallery_page(link, new_text)
        if gallery_data is None:
            logger.error("Could not parse link: {} into GalleryData, status code: {}, text: {}".format(link, response.status_code, response.text))
        return gallery_data

    # This is the next best thing, since we don't have a different way to get the posted date.
    # Will only work if we crawl the gallery early.
    def parse_posted_date_from_feed(self, link: str, gid: str) -> datetime | None:
        request_dict = construct_request_dict(self.settings, self.own_settings)

        response = self.web_request(
            link,
            request_dict,
            post=False,
        )

        if not response:
            return None

        response.encoding = "utf-8"

        feed = feedparser.parse(response.text)

        for item in feed["items"]:
            if gid in item["id"]:
                return date_parser.parse(item["published"], tzinfos=constants.extra_feed_url_timezone)
        return None

    def process_magazine_page(self, link: str, response_text: str) -> GalleryData | None:
        soup = BeautifulSoup(response_text, "html.parser")
        magazine_container = soup.select_one("div.grid-container.w-full")

        comic_regex = re.compile("col-comic")

        if isinstance(magazine_container, bs4.element.Tag):
            gid = link.replace(constants.main_url + "/", "")
            gallery = GalleryData(gid, self.name)
            if self.own_settings.get_posted_date_from_feed:
                gallery.posted = self.parse_posted_date_from_feed(constants.aux_feed_url, gallery.gid)
            if self.own_settings.get_posted_date_from_wayback and gallery.posted is None:
                gallery.posted = get_oldest_entry_from_wayback(link)
            gallery.link = link
            gallery.provider_metadata = response_text
            gallery.tags = []
            gallery.magazine_chapters_gids = []
            gallery_title_container = magazine_container.find("ol", itemtype="https://schema.org/BreadcrumbList")
            if isinstance(gallery_title_container, bs4.element.Tag):
                possible_titles = list(gallery_title_container.find_all("li", itemprop="itemListElement"))
                if possible_titles and isinstance(possible_titles[-1], bs4.element.Tag):
                    last_possible_title = possible_titles[-1].find("span", itemprop="name")
                    if isinstance(last_possible_title, bs4.element.Tag):
                        gallery.title = last_possible_title.get_text()
            gallery.category = "Manga"  # We assume every magazine is commercial, and we keep using panda definition

            thumbnail_container = magazine_container.find("img", class_="object-cover")
            if isinstance(thumbnail_container, bs4.element.Tag):
                thumbnail_src = thumbnail_container.get("src")
                if isinstance(thumbnail_src, str):
                    gallery.thumbnail_url = thumbnail_src
                    if gallery.thumbnail_url and gallery.thumbnail_url.startswith("//"):
                        gallery.thumbnail_url = "https:" + gallery.thumbnail_url

            description_container = soup.find("div", class_=re.compile("align-top space-y-4 text-left"))

            if isinstance(description_container, bs4.element.Tag):
                comment_text = description_container.decode_contents().replace("\n", "").replace("<br/>", "\n")
                comment_soup = BeautifulSoup(comment_text, "html.parser")
                gallery.comment = comment_soup.get_text()

            chapters_container = magazine_container.find_all("div", class_=comic_regex)

            # tags_set = set()
            artists_set = set()

            for chapter_container in chapters_container:
                if not isinstance(chapter_container, bs4.element.Tag):
                    continue
                chapter_title_container = chapter_container.find(
                    "a", class_=re.compile("text-brand-light font-semibold")
                )
                if isinstance(chapter_title_container, bs4.element.Tag):
                    chapter_href = chapter_title_container.get("href")
                    if isinstance(chapter_href, str):
                        chapter_link = chapter_href.replace(constants.main_url + "/", "")
                        chapter_gid = chapter_link[1:] if chapter_link[0] == "/" else chapter_link
                        gallery.magazine_chapters_gids.append(chapter_gid)

                # Note: They removed tags per chapter, so we can't aggregate this info.
                # tags_container = chapter_container.find("div", {"class": "tags"})
                # if tags_container:
                #
                #     for tag_a in tags_container.find_all("a", href=lambda x: x and '/tags/' in x):
                #         tags_set.add(
                #             translate_tag(tag_a.get_text().strip()))

                artist = chapter_container.find("a", href=lambda x: x and "/artists/" in x)

                if artist:
                    artists_set.add("artist:" + translate_tag(artist.get_text().strip()))

            # gallery.tags = list(tags_set)
            gallery.tags.extend(list(artists_set))

            return gallery
        else:
            return None

    def process_regular_gallery_page(self, link: str, response_text: str) -> GalleryData | None:

        soup = BeautifulSoup(response_text, "html.parser")
        gallery_container = soup.find("div", class_=re.compile("relative w-full table"))
        if isinstance(gallery_container, bs4.element.Tag):
            gallery = GalleryData(link.replace(constants.main_url + "/", "").replace("manga/", "hentai/"), self.name)
            gallery.link = link
            gallery.provider_metadata = response_text
            gallery.tags = []
            if self.own_settings.get_posted_date_from_feed:
                gallery.posted = self.parse_posted_date_from_feed(constants.aux_feed_url, gallery.gid)
            if self.own_settings.get_posted_date_from_wayback and gallery.posted is None:
                gallery.posted = get_oldest_entry_from_wayback(link)
            title_h1 = gallery_container.find("h1", class_=re.compile("block col-span-full"))
            if isinstance(title_h1, bs4.element.Tag):
                gallery.title = title_h1.get_text()

            description_container = soup.find("meta", attrs={'name': 'description'})
            if isinstance(description_container, bs4.element.Tag) and isinstance(description_container["content"], str):
                gallery.comment = description_container["content"].strip()
            thumbnail_container = gallery_container.find("img", class_="max-w-full")
            if isinstance(thumbnail_container, bs4.element.Tag):
                element_src = thumbnail_container.get("src")
                if isinstance(element_src, str):
                    gallery.thumbnail_url = element_src
                    if gallery.thumbnail_url and gallery.thumbnail_url.startswith("//"):
                        gallery.thumbnail_url = "https:" + gallery.thumbnail_url

            gallery.category = "Manga"
            # We first check for category using this span, since the tags might not be set when the gallery is new
            category_container = soup.find("span", itemprop="name")
            if isinstance(category_container, bs4.element.Tag):
                if category_container.get_text() == "Hentai Doujin":
                    gallery.category = "Doujinshi"
                if category_container.get_text() == "Hentai Games":
                    gallery.category = "Game"

            is_doujinshi = False
            is_game = False
            for gallery_row in gallery_container.find_all("div", {"class": "table text-sm w-full"}):
                if not isinstance(gallery_row, bs4.element.Tag):
                    continue
                left_container = gallery_row.find("div", class_=re.compile("inline-block w-24 text-left"))
                if left_container:
                    left_text = left_container.get_text()
                else:
                    left_text = ""
                right_div = gallery_row.find("div", class_=re.compile("table-cell w-full"))
                if not isinstance(right_div, bs4.element.Tag):
                    if left_text == "":
                        right_div_for_tags = gallery_row.find("div", class_=re.compile("flex flex-wrap gap-2 w-full"))
                        if isinstance(right_div_for_tags, bs4.element.Tag):
                            for tag_a in right_div_for_tags.find_all("a", href=lambda x: x and "/tags/" in x):
                                translated_tag = translate_tag(tag_a.get_text().strip())
                                if translated_tag == "doujin":
                                    is_doujinshi = True
                                elif translated_tag == "game":
                                    is_game = True
                                gallery.tags.append(translated_tag)
                            if right_div_for_tags.find_all("a", href=lambda x: x and "/unlimited" == x):
                                gallery.tags.append(translate_tag("unlimited"))
                    continue
                if left_text == "Series" or left_text == "Parody":
                    for parody in right_div.find_all("a"):
                        gallery.tags.append(translate_tag("parody:" + parody.get_text().strip()))
                elif left_text == "Artist":
                    for artist in right_div.find_all("a"):
                        gallery.tags.append(translate_tag("artist:" + artist.get_text().strip()))
                elif left_text == "Author":
                    for author in right_div.find_all("a"):
                        gallery.tags.append(translate_tag("author:" + author.get_text().strip()))
                elif left_text == "Magazine":
                    for magazine in right_div.find_all("a"):
                        if not isinstance(magazine, bs4.element.Tag):
                            continue
                        gallery.tags.append(translate_tag("magazine:" + magazine.get_text().strip()))
                        found_href = magazine.get("href")
                        if isinstance(found_href, str):
                            gallery.magazine_gid = found_href[1:]
                elif left_text == "Publisher":
                    for current_tag in right_div.find_all("a"):
                        gallery.tags.append(translate_tag("publisher:" + current_tag.get_text().strip()))
                elif left_text == "Circle":
                    for group_tag in right_div.find_all("a"):
                        gallery.tags.append(translate_tag("group:" + group_tag.get_text().strip()))
                elif left_text == "Event":
                    for current_tag in right_div.find_all("a"):
                        gallery.tags.append(translate_tag("event:" + current_tag.get_text().strip()))
                elif left_text == "Book":
                    belongs_to_container = right_div.find("a")
                    if isinstance(belongs_to_container, bs4.element.Tag):
                        found_href = belongs_to_container.get("href")
                        if isinstance(found_href, str):
                            gallery.gallery_container_gid = found_href[1:]
                elif left_text == "Language":
                    gallery.tags.append(translate_tag("language:" + right_div.get_text().strip()))
                elif left_text == "Pages":
                    right_text = right_div.get_text().strip()
                    m = re.search(r"^(\d+)", right_text)
                    if m:
                        gallery.filecount = int(m.group(1))
                elif left_text == "Uploader":
                    gallery.uploader, right_date_text = right_div.get_text().strip().split(" on ")
                    right_date_text = re.sub(r"(\d+)(st|nd|rd|th)", r"\1", right_date_text)
                    gallery.posted = datetime.strptime(right_date_text, "%B %d, %Y")
            if is_doujinshi:
                gallery.category = "Doujinshi"
            elif is_game:
                gallery.category = "Game"

            all_js = soup.find_all("script", type="application/ld+json")

            for js_block in all_js:
                try:
                    json_data = json.loads(js_block.text)
                    if "workExample" in json_data:
                        for work in json_data["workExample"]:
                            if "inLanguage" in work:
                                if work["inLanguage"] == "en":
                                    work_lang_tag = translate_tag("language:english")
                                    if not work_lang_tag in gallery.tags:
                                        gallery.tags.append(work_lang_tag)
                except json.JSONDecodeError:
                    continue

            return gallery
        else:
            return None

    # Even if we just call the single method, it allows to upgrade this easily in case group calls are supported
    # afterward. Requests are paced by the provider's rate limit.
    def get_values_from_gallery_link_list(self, links: list[str]) -> list[GalleryData]:
        response = []
        for i, element in enumerate(links):
            logger.info(
                "Calling API ({}). "
                "Gallery URL: {}, count: {}, total galleries: {}".format(self.name, element, i + 1, len(links))
            )

            values = self.fetch_gallery_data(element)
            if values:
                response.append(values)
            else:
                logger.error("Failed fetching: {}, gallery might not exist".format(element))
                continue
        return response

    # We disable FAKKU json here (single point) until it's enabled again.
    def fetch_gallery_data(self, url) -> GalleryData | None:
        return self.get_values_from_gallery_link(url)

    def fetch_multiple_gallery_data(self, url_list: list[str]) -> list[GalleryData] | None:
        return self.get_values_from_gallery_link_list(url_list)

    @staticmethod
    def id_from_url(url: str) -> str | None:
        m = re.search(constants.main_url + "/(.+)", url)
        if m and m.group(1):
            return m.group(1)
        else:
            return None

    def crawl_urls(
        self,
        urls: list[str],
        wanted_filters: QuerySet | None = None,
        wanted_only: bool = False,
        preselected_wanted_matches: dict[str, list["WantedGallery"]] | None = None,
    ) -> None:

        unique_urls = set()
        gallery_data_list = []
        fetch_format_galleries = []
        gallery_wanted_lists: dict[str, list["WantedGallery"]] = preselected_wanted_matches or defaultdict(list)

        if not self.downloaders:
            logger.warning("No downloaders enabled, returning.")
            return

        for url in urls:

            if constants.no_scheme_url not in url:
                logger.warning("Invalid URL, skipping: {}".format(url))
                continue
            url = url.replace("/manga/", "/hentai/")

            if utilities.detect_gallery_or_magazine_url(url):
                unique_urls.add(url)
            else:
                logger.warning(
                    "Assuming page is a general URL container, will process to get gallery pages: {}".format(url)
                )
                found_urls = self.get_galleries_from_general_page_link(url)
                if found_urls is not None:
                    logger.warning("Found {} gallery pages".format(len(found_urls)))
                    unique_urls.update(found_urls)

        discarded_count = 0
        for gallery in unique_urls:
            gid = self.id_from_url(gallery)
            if not gid:
                continue

            discard_approved, discard_message = self.discard_gallery_by_internal_checks(gallery_id=gid, link=gallery)

            if discard_approved:
                discarded_count += 1
                if not self.settings.silent_processing:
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

        banned_count = 0
        unmatched_wanted_count = 0
        matched_wanted_count = 0

        for internal_gallery_data in galleries_data:

            if not internal_gallery_data.link:
                continue

            banned_result, banned_reasons = self.general_utils.discard_by_gallery_data(
                internal_gallery_data.tags, internal_gallery_data.uploader, gallery_data=internal_gallery_data
            )

            if banned_result:
                banned_count += 1
                if self.gallery_callback:
                    self.gallery_callback(None, internal_gallery_data.link, "banned_data")

                if not self.settings.silent_processing:
                    logger.info(
                        "Skipping gallery link {}, discarded reasons: {}".format(
                            internal_gallery_data.link, banned_reasons
                        )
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
            total_evaluated=len(fetch_format_galleries),
            accepted=len(gallery_data_list),
            matched_wanted=matched_wanted_count,
            unmatched_wanted=unmatched_wanted_count,
            banned=banned_count,
            errors=0,
            wanted_filters=bool(wanted_filters),
            wanted_only=wanted_only,
        )

        self.pass_gallery_data_to_downloaders(gallery_data_list, gallery_wanted_lists)

    def get_galleries_from_general_page_link(self, url: str) -> set[str] | None:
        request_dict = construct_request_dict(self.settings, self.own_settings)

        response = self.web_request(
            url,
            request_dict,
            post=False,
        )

        if not response:
            return None

        found_urls = set()

        response.encoding = "utf-8"
        response_text = response.text
        soup = BeautifulSoup(response_text, "html.parser")
        all_hrefs = soup.find_all("a", href=True)
        for href in all_hrefs:
            if isinstance(href, bs4.element.Tag):
                href_url = href["href"]
                if isinstance(href_url, str) and (
                    utilities.detect_gallery_or_magazine_url(href_url)
                ):
                    found_urls.add(href_url)

        return found_urls


API = (Parser,)
