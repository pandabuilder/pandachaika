import json
import typing
from datetime import datetime, timezone

import re
from dataclasses import dataclass

import bs4
from bs4 import BeautifulSoup

from core.base.types import DataDict, GalleryData
from core.base.utilities import unescape, translate_tag_list
from . import constants

if typing.TYPE_CHECKING:
    from viewer.models import Gallery


def map_external_gallery_data_to_internal(gallery_data: DataDict) -> GalleryData:
    internal_gallery_data = GalleryData(
        str(gallery_data["gid"]),
        constants.provider_name,
        token=gallery_data["token"],
        title=unescape(gallery_data["title"]),
        title_jpn=unescape(gallery_data["title_jpn"]),
        thumbnail_url=gallery_data["thumb"],
        category=gallery_data["category"],
        uploader=unescape(gallery_data["uploader"]),
        posted=datetime.fromtimestamp(int(gallery_data["posted"]), timezone.utc),
        filecount=int(gallery_data["filecount"]) if gallery_data.get("filecount") not in (None, "") else None,
        filesize=int(gallery_data["filesize"]) if gallery_data.get("filesize") not in (None, "") else None,
        expunged=gallery_data["expunged"],
        rating=gallery_data["rating"],
        tags=translate_tag_list(gallery_data["tags"]),
    )

    if gallery_data["uploader"] == "(Disowned)":
        internal_gallery_data.disowned = True
        internal_gallery_data.uploader = None

    internal_gallery_data.provider_metadata = json.dumps(gallery_data)

    possible_extra_keys = ("parent_gid", "parent_key", "first_gid", "first_key", "current_gid", "current_key")

    internal_gallery_data.extra_data["torrents"] = gallery_data["torrents"]
    internal_gallery_data.extra_data["torrentcount"] = gallery_data["torrentcount"]

    for possible_key in possible_extra_keys:
        if possible_key in gallery_data:
            internal_gallery_data.extra_data[possible_key] = gallery_data[possible_key]

    internal_gallery_data.extra_provider_data = list()

    if "parent_gid" in gallery_data:
        internal_gallery_data.parent_gallery_gid = str(gallery_data["parent_gid"])
        if "parent_key" in gallery_data:
            parent_link = link_from_gid_token_fjord(gallery_data["parent_gid"], gallery_data["parent_key"])
            internal_gallery_data.extra_provider_data.append(("parent", "text", parent_link))

    if "first_gid" in gallery_data:
        internal_gallery_data.first_gallery_gid = str(gallery_data["first_gid"])
        if "first_key" in gallery_data:
            parent_link = link_from_gid_token_fjord(gallery_data["first_gid"], gallery_data["first_key"])
            internal_gallery_data.extra_provider_data.append(("first", "text", parent_link))

    if "current_gid" in gallery_data and "current_key" in gallery_data:
        current_link = link_from_gid_token_fjord(gallery_data["current_gid"], gallery_data["current_key"])
        internal_gallery_data.extra_provider_data.append(("current", "text", current_link))

    internal_gallery_data.root = constants.ge_page

    m = re.search(constants.default_fjord_tags, ",".join(internal_gallery_data.tags))
    if m:
        internal_gallery_data.fjord = True
    else:
        internal_gallery_data.fjord = False

    if internal_gallery_data.thumbnail_url and constants.ex_thumb_url in internal_gallery_data.thumbnail_url:
        internal_gallery_data.thumbnail_url = internal_gallery_data.thumbnail_url.replace(
            constants.ex_thumb_url, constants.ge_thumb_url
        )
    return internal_gallery_data


def link_from_gid_token_fjord(gid: str, token: str, fjord: bool = False) -> str:
    if fjord:
        return "{}/g/{}/{}/".format(constants.ex_page, gid, token)
    else:
        return "{}/g/{}/{}/".format(constants.ge_page, gid, token)
    # return '{}/g/{}/{}/'.format(constants.ge_page, gid, token)


def get_gid_token_from_link(link: str) -> tuple[str, str]:
    m = re.search(r".*?/g/(\w+)/(\w+)", link)

    if m:
        return m.group(1), m.group(2)
    else:
        return "", ""


def root_gid_token_from_link(link: str) -> tuple[str | None, str | None, str | None]:
    m = re.search(r"(.+)/g/(\d+)/(\w+)", link)
    if m:
        return m.group(1), m.group(2), m.group(3)
    else:
        return None, None, None


def resolve_url(gallery: "Gallery") -> str:
    return "{}/g/{}/{}/".format(constants.ge_page, gallery.gid, gallery.token)


def request_data_from_gid_token_iterable(api_token_iterable: typing.Iterable[tuple[str, str]]) -> dict[str, typing.Any]:
    return {"method": "gdata", "namespace": "1", "gidlist": api_token_iterable}


GALLERY_LINK_ROOTS = (constants.ex_page + "/g/", constants.ge_page + "/g/")


def is_gallery_link(href: str | None) -> bool:
    return href is not None and any(root in href for root in GALLERY_LINK_ROOTS)


def get_gallery_links_from_search_page(page_text: str) -> list[str]:
    """Gallery links of a search results page, in page order and without duplicates."""
    soup = BeautifulSoup(page_text, "html.parser")
    links = (str(anchor["href"]) for anchor in soup.find_all("a", href=is_gallery_link))
    return list(dict.fromkeys(links))


TORRENT_ROOT_URL = "/ehtracker.org/"
SIZE_UNITS = {"B": 1, "KiB": 1024, "MiB": 1024**2, "GiB": 1024**3, "TiB": 1024**4}


@dataclass(frozen=True)
class PandaTorrent:
    link: str
    posted: datetime | None
    size: int | None
    seeds: int


def contains_torrent_root(href: str | None) -> bool:
    return href is not None and TORRENT_ROOT_URL in href


def _labelled_value(block: bs4.element.Tag, label: str) -> str:
    """Text next to a bold label like ``<span>Seeds:</span> 7``, from the label's cell."""
    label_tag = block.find("span", string=label)
    if label_tag is None or label_tag.parent is None:
        return ""
    return label_tag.parent.get_text(" ", strip=True).removeprefix(label).strip()


def _parse_torrent_posted(value: str) -> datetime | None:
    try:
        return datetime.strptime(value, "%Y-%m-%d %H:%M").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _parse_torrent_size(value: str) -> int | None:
    m = re.match(r"([\d.]+)\s*([KMGT]?i?B)$", value)
    if not m or m.group(2) not in SIZE_UNITS:
        return None
    return int(float(m.group(1)) * SIZE_UNITS[m.group(2)])


def _parse_torrent_seeds(value: str) -> int:
    m = re.search(r"\d+", value)
    return int(m.group()) if m else 0


def get_torrents_from_html_page(page_text: str) -> list[PandaTorrent]:
    """Every torrent listed on a gallerytorrents.php page, each one read from its own block."""
    soup = BeautifulSoup(page_text, "html.parser")
    torrents = []
    for block in soup.find_all("form"):
        link = block.find("a", href=contains_torrent_root)
        if not isinstance(link, bs4.element.Tag):
            continue
        torrents.append(
            PandaTorrent(
                link=str(link["href"]),
                posted=_parse_torrent_posted(_labelled_value(block, "Posted:")),
                size=_parse_torrent_size(_labelled_value(block, "Size:")),
                seeds=_parse_torrent_seeds(_labelled_value(block, "Seeds:")),
            )
        )
    return torrents


ARCHIVE_ROOT_URL = "/archive/"


def contains_archive_root(href: str | None) -> bool:
    if href is None:
        return False
    return ARCHIVE_ROOT_URL in href


def get_archive_link_from_html_page(page_text: str) -> str:
    soup = BeautifulSoup(page_text, "html.parser")
    archive_link = soup.find("a", href=contains_archive_root)

    if not isinstance(archive_link, bs4.element.Tag):
        return ""

    return str(archive_link.get("href"))
