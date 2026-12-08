# -*- coding: utf-8 -*-
import json
import logging
import re
from urllib.parse import urlparse, urljoin

import bs4
from bs4 import BeautifulSoup
from dateutil import parser as date_parser

from core.base.parsers import BaseParser
from core.base.utilities import construct_request_dict
from core.base.types import GalleryData
from core.base.utilities import translate_tag
from . import constants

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

        if not response:
            return None

        response.encoding = "utf-8"

        return self.process_regular_gallery_page_v2(link, response.text)

    PAGES_REGEX = re.compile(r"Pages:\s+(\d+)", re.IGNORECASE)
    JP_TITLE_REGEX = re.compile(r"Japanese Title:\s+(.+)", re.IGNORECASE)
    DATE_CONVENTION_REGEX = re.compile(r"Date/Convention:\s+(.+)", re.IGNORECASE)
    OTHER_LANGUAGE_REGEX = re.compile(r"\*This work is in (\w+). For the English version", re.IGNORECASE)
    ID_NUM_REGEX = re.compile(r"product/product/cattags&product_id=(\d+)", re.IGNORECASE)

    def process_regular_gallery_page_v2(self, link: str, response_text: str) -> GalleryData | None:

        soup = BeautifulSoup(response_text, "html.parser")
        gallery = GalleryData(link.replace(constants.main_url + "/", ""), self.name)
        gallery.link = link
        gallery.tags = []
        title_container = soup.find("meta", property="og:title")
        if isinstance(title_container, bs4.element.Tag) and isinstance(title_container["content"], str):
            gallery.title = title_container["content"]
        else:
            gallery.title = ""

        # Defaulting to Doujinshi (might need to change later)
        gallery.category = "Doujinshi"

        # gallery.title = parsed_json.get('title', '')
        # gallery.posted = date_parser.parse(parsed_json.get('published_at', None))

        img_container = soup.find("div", class_="product-left")

        if isinstance(img_container, bs4.element.Tag):
            img_link_container_0 = img_container.find("div", {"class": "main-image"})
            if isinstance(img_link_container_0, bs4.element.Tag):
                img_link_container_1 = img_link_container_0.find("div", {"data-index": "0"})
                if isinstance(img_link_container_1, bs4.element.Tag):
                    img_link_container_2 = img_link_container_1.find("img")
                    if isinstance(img_link_container_2, bs4.element.Tag):
                        img_big_link_line = img_link_container_2["data-largeimg"]
                        if isinstance(img_big_link_line, str) and img_big_link_line:
                            gallery.thumbnail_url = img_big_link_line
                        else:
                            img_link_line = img_link_container_2["srcset"]
                            if isinstance(img_link_line, str):
                                img_entries = img_link_line.split(", ")
                                for img_entry in img_entries:
                                    img_links = img_entry.split(" ")
                                    for img in img_links:
                                        if img.startswith("https://"):
                                            gallery.thumbnail_url = img

        product_container = soup.find("div", id="product", class_="product-details")

        if isinstance(product_container, bs4.element.Tag):

            description_text = product_container.find("div", class_="block-content")
            if description_text:
                gallery.comment = description_text.get_text().strip()

            stats_container = product_container.find("div", class_="product-stats")
            if isinstance(stats_container, bs4.element.Tag):
                artist_container = stats_container.find("li", class_="product-manufacturer")
                if isinstance(artist_container, bs4.element.Tag):
                    name_container = artist_container.find("a")
                    if isinstance(name_container, bs4.element.Tag):
                        gallery.tags.append(translate_tag("artist:" + name_container.get_text()))
                pages_container = stats_container.find("li", class_="product-upc")
                if isinstance(pages_container, bs4.element.Tag):
                    int_container = pages_container.find("span")
                    if isinstance(int_container, bs4.element.Tag):
                        gallery.filecount = int(int_container.get_text())
                jpn_title_container = stats_container.find("li", class_="product-mpn")
                if isinstance(jpn_title_container, bs4.element.Tag):
                    text_container = jpn_title_container.find("span")
                    if isinstance(text_container, bs4.element.Tag):
                        gallery.title_jpn = text_container.get_text()

        tags_container = soup.find("meta", {"name": "keywords"})

        if isinstance(tags_container, bs4.element.Tag):
            tags_text = tags_container['content']
            if isinstance(tags_text, str):
                tags = tags_text.split(",")
                for tag in tags:
                    gallery.tags.append(translate_tag(tag.strip()))

        all_js = soup.find_all("script", type="application/ld+json")

        for js_block in all_js:
            try:
                json_data = json.loads(js_block.text)
                if "image" in json_data:
                    gallery.thumbnail_url = json_data.get("image")
                if "mpn" in json_data:
                    gallery.title_jpn = json_data.get("mpn")
                if "aggregateRating" in json_data:
                    if "ratingValue" in json_data["aggregateRating"]:
                        gallery.rating = json_data["aggregateRating"]["ratingValue"]
            except json.JSONDecodeError:
                continue

        return gallery

    def process_regular_gallery_page(self, link: str, response_text: str) -> GalleryData | None:

        soup = BeautifulSoup(response_text, "html.parser")
        gallery = GalleryData(link.replace(constants.main_url + "/", ""), self.name)
        gallery.link = link
        gallery.tags = []
        title_container = soup.find("meta", property="og:title")
        if isinstance(title_container, bs4.element.Tag) and isinstance(title_container["content"], str):
            gallery.title = title_container["content"]
        else:
            gallery.title = ""

        # Defaulting to Doujinshi (might need to change later)
        gallery.category = "Doujinshi"

        description_container = soup.find("script", id="ProductJson-product-template")

        if not isinstance(description_container, bs4.element.Tag) or not description_container.string:
            return gallery

        # We can get most data from this object
        parsed_json = json.loads(description_container.string)

        # gallery.title = parsed_json.get('title', '')
        gallery.posted = date_parser.parse(parsed_json.get("published_at", None))

        thumbnail_url = parsed_json.get("featured_image", None)
        if thumbnail_url:
            gallery.thumbnail_url = urljoin(thumbnail_url, urlparse(thumbnail_url).path)
            if gallery.thumbnail_url and gallery.thumbnail_url.startswith("//"):
                gallery.thumbnail_url = "https:" + gallery.thumbnail_url

        if "vendor" in parsed_json:
            gallery.tags.append(translate_tag("artist:" + parsed_json["vendor"]))

        if "tags" in parsed_json:
            for tag in parsed_json["tags"]:
                gallery.tags.append(translate_tag(tag))

        if "description" in parsed_json:
            description_soup = BeautifulSoup(parsed_json["description"], "html.parser")

            description_text = description_soup.get_text().replace("Synopsis:", "")
            description_text_newline = description_soup.get_text("\n").replace("Synopsis:", "")

            description_text_remove = description_text

            description_text_remove = self.PAGES_REGEX.sub("", description_text_remove)
            description_text_remove = self.JP_TITLE_REGEX.sub("", description_text_remove)
            description_text_remove = self.DATE_CONVENTION_REGEX.sub("", description_text_remove)

            other_language_found = self.OTHER_LANGUAGE_REGEX.search(description_text_newline)
            if other_language_found:
                gallery.tags.append(translate_tag("language:" + other_language_found.group(1)))
            else:
                gallery.tags.append(translate_tag("language:english"))

            pages_text_found = self.PAGES_REGEX.search(description_text_newline)
            if pages_text_found:
                gallery.filecount = int(pages_text_found.group(1))

            jp_text_found = self.JP_TITLE_REGEX.search(description_text_newline)
            if jp_text_found:
                gallery.title_jpn = jp_text_found.group(1)

            convention_text_found = self.DATE_CONVENTION_REGEX.search(description_text_newline)
            if convention_text_found:
                gallery.tags.append(translate_tag("event:" + convention_text_found.group(1)))

            reparsed_text = ""

            # roundabout way to remove all after the used regexs.
            for char_count, char in enumerate(description_text_remove):
                if description_text_remove[char_count] == description_text[char_count]:
                    reparsed_text += char
                else:
                    break

            gallery.comment = reparsed_text.strip()

        return gallery

    def fetch_gallery_data(self, url: str) -> GalleryData | None:
        return self.get_values_from_gallery_link(url)

    @staticmethod
    def id_from_url(url: str) -> str | None:
        m = re.search(constants.main_url + "/(.+)", url)
        if m and m.group(1):
            return m.group(1)
        else:
            return None


API = (Parser,)
