# -*- coding: utf-8 -*-
import logging
from urllib.parse import urljoin

from dateutil import parser

from core.base.parsers import BaseParser
from core.base.utilities import construct_request_dict
from core.base.types import GalleryData
from core.base.utilities import translate_tag
from . import constants

logger = logging.getLogger(__name__)


class Parser(BaseParser):
    name = constants.provider_name
    accepted_urls = [constants.manga_no_scheme_url]

    def get_values_from_gallery_link(self, link: str) -> GalleryData | None:

        request_dict = construct_request_dict(self.settings, self.own_settings)

        id_slug = self.id_from_url(link)
        if id_slug is None:
            return None
        id_slug_parts = id_slug.split("/")
        if len(id_slug_parts) < 2:
            return None

        response = self.web_request(
            urljoin(constants.main_url, "{}/{}".format(constants.gallery_data_path, id_slug_parts[0])),
            request_dict,
            post=False,
        )

        if not response:
            return None

        try:
            response_data = response.json()
        except (ValueError, KeyError):
            logger.warning("Error parsing response from server: {}".format(response.text))
            return None

        gallery_response = response_data["data"]

        gallery = GalleryData(id_slug, self.name)
        gallery.link = link
        gallery.tags = [translate_tag(x["name"]) for x in gallery_response["tags"]]

        gallery.title = gallery_response["title"]
        gallery.comment = gallery_response["description"]
        gallery.posted = parser.parse(gallery_response["published_at"])

        if "creator_name" in gallery_response:
            gallery.tags.append(translate_tag("artist:" + gallery_response["creator_name"]))

        gallery.category = "Doujinshi"

        gallery.thumbnail_url = gallery_response["thumb"]

        gallery.tags.append(translate_tag("language:english"))

        gallery.provider_metadata = gallery_response

        return gallery

    def fetch_gallery_data(self, url: str) -> GalleryData | None:
        return self.get_values_from_gallery_link(url)

    @staticmethod
    def id_from_url(url: str) -> str | None:
        return url.replace(constants.main_url, "").replace("/manga/", "")


API = (Parser,)
