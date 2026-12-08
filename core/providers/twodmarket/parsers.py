# -*- coding: utf-8 -*-
import logging
import re
from datetime import datetime

import bs4
from bs4 import BeautifulSoup

from core.base.parsers import BaseParser
from core.base.utilities import construct_request_dict
from core.base.types import GalleryData
from core.base.utilities import translate_tag
from . import constants

logger = logging.getLogger(__name__)


class Parser(BaseParser):
    name = constants.provider_name
    accepted_urls = [constants.comic_no_scheme_url]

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
        soup = BeautifulSoup(response.text, "html.parser")
        gallery_container_head = soup.find("head")

        if isinstance(gallery_container_head, bs4.element.Tag):
            gid_container = gallery_container_head.find("meta", property="og:url")

            if isinstance(gid_container, bs4.element.Tag) and isinstance(gid_container["content"], str):
                url_parts = gid_container["content"].split("/")
                gid = url_parts[-1]
                gallery = GalleryData(gid, self.name)
                gallery.link = link
                gallery.tags = []
                gallery.category = "Doujinshi"

                title_container = gallery_container_head.find("meta", property="og:title")
                image_url_container = gallery_container_head.find("meta", property="og:image")
                tags_containers = gallery_container_head.find_all("meta", property="book:tag")
                page_count_container = gallery_container_head.find("meta", property="books:page_count")
                description_container = gallery_container_head.find("meta", property="og:description")
                author_container = soup.find("span", itemprop="author")
                section_container = soup.find("section", class_="showcase_comic_single_description")
                gallery_container_titles = soup.find("hgroup", class_="showcase_comic_single_main_titles")

                if isinstance(title_container, bs4.element.Tag) and isinstance(title_container["content"], str):
                    gallery.title = title_container["content"]
                if isinstance(gallery_container_titles, bs4.element.Tag):
                    title_jpn_container = gallery_container_titles.find("span", lang="ja")
                    if title_jpn_container:
                        gallery.title_jpn = title_jpn_container.get_text()
                if isinstance(image_url_container, bs4.element.Tag) and isinstance(image_url_container["content"], str):
                    gallery.thumbnail_url = image_url_container["content"]
                if isinstance(description_container, bs4.element.Tag) and isinstance(
                    description_container["content"], str
                ):
                    gallery.comment = description_container["content"]
                if isinstance(page_count_container, bs4.element.Tag) and isinstance(
                    page_count_container["content"], str
                ):
                    gallery.filecount = int(page_count_container["content"])
                if isinstance(author_container, bs4.element.Tag):
                    group_name = author_container.find("meta", itemprop="name")
                    if isinstance(group_name, bs4.element.Tag) and isinstance(group_name["content"], str):
                        gallery.tags.append(translate_tag("group:" + group_name["content"]))
                if isinstance(section_container, bs4.element.Tag):
                    time_container = section_container.find("time", itemprop="datePublished")
                    if isinstance(time_container, bs4.element.Tag) and isinstance(time_container["datetime"], str):
                        gallery.posted = datetime.fromisoformat(time_container["datetime"] + "+00:00")
                    p_containers = section_container.find_all("p")
                    for ps in p_containers:
                        p_text = ps.get_text()
                        if "Source:" in p_text:
                            parody_name = p_text.replace("Source: ", "").rstrip()
                            gallery.tags.append(translate_tag("parody:" + parody_name))

                for tag_container in tags_containers:
                    if isinstance(tag_container, bs4.element.Tag) and isinstance(tag_container["content"], str):
                        tag = translate_tag(tag_container["content"])
                        gallery.tags.append(tag)

                gallery.tags.append(translate_tag("language:english"))

            else:
                return None
        else:
            return None
        return gallery

    def fetch_gallery_data(self, url: str) -> GalleryData | None:
        return self.get_values_from_gallery_link(url)

    @staticmethod
    def id_from_url(url: str) -> str | None:
        m = re.search(constants.no_scheme_url + r"/Comic/(\d+)", url)
        if m and m.group(1):
            return m.group(1)
        else:
            return None


API = (Parser,)
