# -*- coding: utf-8 -*-
import logging
import re

import bs4
import dateutil.parser
from bs4 import BeautifulSoup

from core.base.parsers import BaseParser
from core.base.utilities import translate_tag, construct_request_dict
from core.base.types import GalleryData
from . import constants

logger = logging.getLogger(__name__)


class Parser(BaseParser):
    name = constants.provider_name
    accepted_urls = [constants.gallery_container_url]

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

        if soup:
            jpn_title_container = soup.find("div", id=re.compile("info"))
            if isinstance(jpn_title_container, bs4.element.Tag):
                title_jpn_match = jpn_title_container.h2
            else:
                title_jpn_match = None

            gallery_id_match = re.search(r"{}(\d+)".format(constants.gallery_container_url), link)

            if not gallery_id_match:
                return None
            gallery_id = "nh-" + gallery_id_match.group(1)

            gallery = GalleryData(gallery_id, self.name)
            title_h1 = soup.h1
            if title_h1:
                gallery.title = title_h1.get_text()
            gallery.title_jpn = title_jpn_match.get_text() if title_jpn_match else ""
            gallery_filecount_match = re.search(r"<div>(\d+) page(s*)</div>", response.text)
            if gallery_filecount_match:
                gallery.filecount = int(gallery_filecount_match.group(1))
            else:
                gallery.filecount = 0
            gallery.tags = []
            gallery.link = link
            posted_container = soup.find("time")
            if isinstance(posted_container, bs4.element.Tag) and isinstance(posted_container["datetime"], str):
                gallery.posted = dateutil.parser.parse(posted_container["datetime"])

            for tag_container in soup.find_all("a", {"class": "tag"}):
                tag_name = [text for text in tag_container.stripped_strings][0]
                tag_name = tag_name.split(" | ")[0]
                if tag_container.parent:
                    tag_ext = tag_container.parent.get_text()
                    if tag_container.parent.parent:
                        tag_scope = tag_container.parent.parent.get_text()
                    else:
                        tag_scope = "tags"
                else:
                    tag_scope = "tags"
                    tag_ext = ""

                tag_scope = tag_scope.replace(tag_ext, "").replace("\t", "").replace("\n", "").replace(":", "").lower()
                if tag_scope == "tags":
                    gallery.tags.append(translate_tag(tag_name))
                elif tag_scope == "categories":
                    gallery.category = tag_name.capitalize()
                else:
                    gallery.tags.append(translate_tag(tag_scope + ":" + tag_name))

        else:
            return None
        return gallery

    def fetch_gallery_data(self, url: str) -> GalleryData | None:
        return self.get_values_from_gallery_link(url)

    @staticmethod
    def id_from_url(url: str) -> str | None:
        m = re.search(r"(.+)/g/(\d+)/*(\d*)", url)
        if m and m.group(2):
            return "nh-" + m.group(2)
        else:
            return None


API = (Parser,)
