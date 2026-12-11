import logging
import os
import re
import time
from datetime import datetime, timezone, timedelta
from typing import Any
import html
from urllib.parse import urljoin
import zipfile

import requests
from bs4 import BeautifulSoup

from core.base.types import DataDict
from core.base.utilities import (
    calc_crc32,
    get_base_filename_string_from_gallery_data,
    get_zip_fileinfo_for_gallery,
    construct_request_dict,
    request_by_provider,
)
from core.downloaders.handlers import BaseDownloader, BaseInfoDownloader, BaseFakeDownloader, BaseTorrentDownloader
from core.downloaders.torrent import get_torrent_client
from .utilities import PandaTorrent, get_archive_link_from_html_page, get_torrents_from_html_page
from viewer.models import Archive
from core.base.utilities import available_filename, replace_illegal_name

import typing
if typing.TYPE_CHECKING:
    from core.providers.panda.settings import OwnSettings as PandaSettings
else:
    PandaSettings = typing.Any
from . import constants

logger = logging.getLogger(__name__)

class CostTracker:
    _instance = None

    def __init__(self) -> None:
        self.costs_per_gid_method: dict[str, dict[str, float]] = {}

    def add_cost(self, gid: str, method: str, cost: float) -> None:
        if gid not in self.costs_per_gid_method:
            self.costs_per_gid_method[gid] = {}
        self.costs_per_gid_method[gid][method] = cost

    def get_cost(self, gid: str, method: str) -> float | None:
        if gid not in self.costs_per_gid_method:
            return None
        if method not in self.costs_per_gid_method[gid]:
            return None
        return self.costs_per_gid_method[gid][method]

    def check_method_cost(
            self, root: str, gid: str, token: str, method_name: str,
            downloader : 'ArchiveDownloader | HathDownloader'
    ) -> float | None:

        found_cost = self.get_cost(gid, method_name)

        if found_cost is not None:
            return found_cost

        url = root + "/archiver.php"

        params = {"gid": gid, "token": token}

        request_dict = construct_request_dict(downloader.settings, downloader.own_settings)
        request_dict["params"] = params

        for attempt in range(3):
            response = downloader.web_request_function(
                url,
                request_dict,
                post=False,
            )

            if not response or response.status_code != 200:
                logger.warning(
                    "Cost check attempt {} of 3 for gid {} failed (status: {}). Retrying in 2s...".format(
                        attempt + 1, gid, getattr(response, "status_code", "None")
                    )
                )
                if attempt < 2:
                    time.sleep(2)
                continue

            response.encoding = "utf-8"
            soup = BeautifulSoup(response.text, "html.parser")

            # <input type="hidden" name="dltype" value="org" />
            input_org_dl_archive = soup.find("input", attrs={'type': "hidden", 'name': "dltype", 'value': "org"})

            if input_org_dl_archive:
                if input_org_dl_archive.parent is not None:
                    if input_org_dl_archive.parent.parent is not None:
                        div_container = input_org_dl_archive.parent.parent
                        cost_div = div_container.find("strong")
                        if cost_div is not None:
                            cost_text = cost_div.get_text()
                            # Look for: 2,853 GP or Free!
                            if 'Free' in cost_text:
                                self.add_cost(gid, 'archive', 0)
                            else:
                                cleaned_cost_text = cost_text.strip().replace("GP", "").replace(",", "")
                                cost_number = float(cleaned_cost_text)
                                self.add_cost(gid, 'archive', cost_number)

            # <a href="#" onclick="return do_hathdl('org')">Original</a>

            a_org_dl_hath = soup.find("a", attrs={'href': "#", 'onclick': "return do_hathdl('org')"}, string="Original")

            if a_org_dl_hath:
                if a_org_dl_hath.parent is not None:
                    if a_org_dl_hath.parent.parent is not None:
                        div_container = a_org_dl_hath.parent.parent
                        cost_ps = div_container.find_all("p")
                        for cost_p in cost_ps:
                            cost_text = cost_p.get_text()
                            if 'Free' in cost_text or ' GP' in cost_text:
                                # Look for: 2,853 GP or Free!
                                if 'Free' in cost_text:
                                    self.add_cost(gid, 'hath', 0)
                                else:
                                    cleaned_cost_text = cost_text.strip().replace("GP", "").replace(",", "")
                                    cost_number = float(cleaned_cost_text)
                                    self.add_cost(gid, 'hath', cost_number)
                                break

            found_cost = self.get_cost(gid, method_name)

            if found_cost is not None:
                return found_cost

            if attempt < 2:
                logger.warning(
                    "Cost check attempt {} of 3 for gid {} could not find cost in HTML response. Retrying in 2s...".format(
                        attempt + 1, gid
                    )
                )
                time.sleep(2)

        return None

cost_tracker = CostTracker()

class ArchiveDownloader(BaseDownloader[PandaSettings]):

    type = "archive"
    provider = constants.provider_name

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.web_request_function = request_by_provider(
            self.provider + "_web", 1, self.own_settings.wait_timer
        )

    def request_archive_download(self, root: str, gid: str, token: str) -> requests.models.Response | None:

        url = root + "/archiver.php"

        params = {"gid": gid, "token": token}

        request_dict = construct_request_dict(self.settings, self.own_settings)
        request_dict["params"] = params
        request_dict["data"] = constants.archive_download_data

        response = self.web_request_function(
            url,
            request_dict,
            post=True,
        )

        return response

    def start_download(self) -> None:

        if not self.gallery:
            return

        to_use_filename = get_base_filename_string_from_gallery_data(self.gallery)

        to_use_filename = replace_illegal_name(to_use_filename)

        self.gallery.filename = available_filename(
            self.settings.MEDIA_ROOT, os.path.join(self.own_settings.archive_dl_folder, to_use_filename + ".zip")
        )

        if not (self.gallery.root and self.gallery.gid and self.gallery.token and self.gallery):
            logger.error(
                "Missing required data -> root: {}, gid: {}, token: {}.".format(
                    self.gallery.root, self.gallery.gid, self.gallery.token
                )
            )
            self.return_code = 0
            return

        if self.own_settings.maximum_gp_cost_for_dls is not None:
            logger.info("Checking for download cost.")
            cost = cost_tracker.check_method_cost(self.gallery.root, self.gallery.gid, self.gallery.token, self.type, self)
            if cost is None:
                logger.warning("Could not retrieve cost, skipping download.")
                self.return_code = 0
                return
            if cost > self.own_settings.maximum_gp_cost_for_dls:
                logger.info("Download cost: {} for gallery: {} using method: {} is higher than the limit: {}, skipping download.".format(cost, self.gallery.link, self.type, self.own_settings.maximum_gp_cost_for_dls))
                self.return_code = 0
                return
            logger.info("Download cost: {} for gallery: {} using method: {} is below the limit: {}, continuing download.".format(cost, self.gallery.link, self.type, self.own_settings.maximum_gp_cost_for_dls))

        if self.own_settings.maximum_gp_mb_ratio_for_dls is not None and self.gallery.filesize is not None:

            mb_filesize = self.gallery.filesize/(1024.0 * 1024.0)

            logger.info("Checking for download ratio cost.")
            cost = cost_tracker.check_method_cost(self.gallery.root, self.gallery.gid, self.gallery.token, self.type, self)
            if cost is None:
                logger.warning("Could not retrieve cost, skipping download.")
                self.return_code = 0
                return
            if cost / mb_filesize > self.own_settings.maximum_gp_mb_ratio_for_dls:
                logger.info("Download ratio cost: {} for gallery: {} using method: {} is higher than the limit: {}, skipping download.".format(cost / mb_filesize, self.gallery.link, self.type, self.own_settings.maximum_gp_mb_ratio_for_dls))
                self.return_code = 0
                return
            logger.info("Download ratio cost: {} for gallery: {} using method: {} is below the limit: {}, continuing download.".format(cost / mb_filesize, self.gallery.link, self.type, self.own_settings.maximum_gp_mb_ratio_for_dls))

        if self.own_settings.proceed_with_download_if_lowest_cost:
            logger.info("Checking for lowest download cost.")
            cost = cost_tracker.check_method_cost(self.gallery.root, self.gallery.gid, self.gallery.token, self.type, self)
            other_type = 'hath' if self.type == 'archive' else 'archive'
            other_cost = cost_tracker.check_method_cost(self.gallery.root, self.gallery.gid, self.gallery.token, other_type, self)
            if cost is None:
                logger.warning("Could not retrieve cost for method: {}, skipping download.".format(self.type))
                self.return_code = 0
                return
            if other_cost is not None and cost > other_cost:
                logger.info("Download cost: {} for gallery: {} using method: {} is higher than the alternative method {}: {}, skipping download.".format(
                    cost, self.gallery.link, self.type, other_type, other_cost))
                self.return_code = 0
                return
            logger.info("Download cost: {} for gallery: {} using method: {} is the lowest or equal to alternative {}, continuing download.".format(cost, self.gallery.link, self.type, other_type))

        r = None
        archive_link = ""
        for attempt in range(3):
            r = self.request_archive_download(self.gallery.root, self.gallery.gid, self.gallery.token)

            if not r or r.status_code != 200:
                # 404 means removed gallery.
                if r and r.status_code == 404:
                    break
                logger.warning(
                    "Archive request attempt {} of 3 for gid {} failed (status: {}). Retrying in 2s...".format(
                        attempt + 1, self.gallery.gid, getattr(r, "status_code", "None")
                    )
                )
            else:
                r.encoding = "utf-8"
                if "Invalid archiver key" in r.text:
                    logger.error("Invalid archiver key received.")
                    self.return_code = 0
                    return
                archive_link = get_archive_link_from_html_page(r.text)
                if archive_link:
                    break
                logger.warning(
                    "Archive request attempt {} of 3 for gid {} returned no archive link (text: {}). Retrying in 2s...".format(
                        attempt + 1, self.gallery.gid, r.text.strip()[:150]
                    )
                )
            if attempt < 2:
                time.sleep(2)

        if not r or archive_link == "":
            if not r:
                logger.warning("Could not get download link.")
            else:
                logger.warning("Could not find archive link, page text: {}".format(r.text.strip()[:300]))
            self.return_code = 0
            return

        m = re.match(r"(.*?)(\?.*?)", archive_link)
        if m:
            archive_link = m.group(1)

        logger.info("Got link: {}, from url: {}".format(archive_link, r.url))

        request_dict = construct_request_dict(self.settings, self.own_settings)
        filepath = os.path.join(self.settings.MEDIA_ROOT, self.gallery.filename)
        download_url = archive_link + "?start=1"

        if self.should_queue_archive_download():
            self.enqueue_archive_download(
                download_url,
                filepath,
                request_dict=request_dict,
                rate_limit_provider=self.provider,
                rate_limit_period=self.own_settings.wait_timer,
            )
            return

        request_dict['stream'] = True

        for attempt in range(3):
            try:
                request_file = self.web_request_function(download_url, request_dict)

                if request_file is None or request_file.status_code != 200:
                    logger.warning(
                        "Archive download request failed (attempt %d/3): %s",
                        attempt + 1,
                        request_file.status_code if request_file is not None else "no response",
                    )
                    if attempt < 2:
                        time.sleep(2)
                    continue

                content_type = (request_file.headers.get("Content-Type") or "").lower()
                if "text/html" in content_type:
                    html_text = ""
                    try:
                        html_text = request_file.text or ""
                    except Exception:
                        pass
                    if "already being processed" in html_text or "is already being processed" in html_text:
                        if attempt < 2:
                            # Back off: 20s, then 40s.
                            processing_wait = 20 * 2**attempt
                            logger.info(
                                "Archive is still being processed by Hath (attempt %d/3), waiting %ds...",
                                attempt + 1,
                                processing_wait,
                            )
                            time.sleep(processing_wait)
                        else:
                            logger.warning("Archive is still being processed by Hath after 3 attempts, giving up")
                        continue
                    logger.warning("Download returned HTML instead of archive (attempt %d/3)", attempt + 1)
                    if attempt < 2:
                        time.sleep(2)
                    continue

                logger.info("Downloading gallery: {}.zip (Attempt {}/3)".format(to_use_filename, attempt + 1))
                total_size = int(request_file.headers.get("Content-Length", 0))
                self.download_event = self.create_download_event(
                    self.gallery.link, self.type, filepath, total_size=total_size
                )
                with open(filepath, "wb") as fo:
                    for chunk in request_file.iter_content(4096):
                        fo.write(chunk)

                if not zipfile.is_zipfile(filepath):
                    logger.warning("Downloaded file is not a valid zip file (attempt %d/3)", attempt + 1)
                    if os.path.exists(filepath):
                        try:
                            os.remove(filepath)
                        except Exception:
                            pass
                    if self.download_event:
                        self.download_event.set_as_failed("Downloaded file is not a valid zip file")
                        self.download_event.save()
                        self.download_event = None
                    if attempt < 2:
                        time.sleep(2)
                    continue

                self.gallery.filesize, self.gallery.filecount = get_zip_fileinfo_for_gallery(filepath)
                if self.gallery.filesize > 0:
                    self.crc32 = calc_crc32(filepath)

                    self.fileDownloaded = 1
                    self.return_code = 1
                    break
                if self.download_event:
                    self.download_event.set_as_failed("Downloaded archive file is empty or invalid")
                    self.download_event.save()
                    self.download_event = None
                if os.path.exists(filepath):
                    try:
                        os.remove(filepath)
                    except Exception:
                        pass

            except Exception as e:
                logger.warning("Download failed on attempt {}/3 with error: {}".format(attempt + 1, str(e)))
                if os.path.exists(filepath):
                    try:
                        os.remove(filepath)
                    except Exception:
                        pass
                if self.download_event:
                    self.download_event.set_as_failed(str(e))
                    self.download_event.save()
                    self.download_event = None

        if self.return_code != 1:
            logger.warning("Could not download archive")
            self.return_code = 0

    def update_archive_db(self, default_values: DataDict) -> "Archive | None":

        if not self.gallery:
            return None

        values = {
            "title": self.gallery.title,
            "title_jpn": self.gallery.title_jpn,
            "zipped": self.gallery.filename,
            "crc32": self.crc32,
            "filesize": self.gallery.filesize,
            "filecount": self.gallery.filecount,
        }
        default_values.update(values)
        return Archive.objects.update_or_create_by_values_and_gid(
            default_values, (self.gallery.gid, self.gallery.provider), zipped=self.gallery.filename
        )


class TorrentDownloader(BaseTorrentDownloader):

    provider = constants.provider_name

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.web_request_function = request_by_provider(
            self.provider + "_web", 1, self.own_settings.wait_timer
        )

    def request_torrent_download(self, root: str, gid: str, token: str) -> requests.models.Response | None:

        url = root + "/gallerytorrents.php"

        params = {"gid": gid, "t": token}

        request_dict = construct_request_dict(self.settings, self.own_settings)
        request_dict["params"] = params

        response = self.web_request_function(
            url,
            request_dict,
            post=True,
        )

        return response

    @staticmethod
    def validate_torrent(torrent: PandaTorrent, gallery_posted_date: datetime | None) -> tuple[bool, list[str]]:
        reasons = []
        if not torrent.link:
            reasons.append("Invalid URL.")
        else:
            if torrent.seeds <= 0:
                reasons.append("Less than 1 seed.")
            if not torrent.posted or not gallery_posted_date:
                reasons.append("Did not get a correct posted time.")
            elif torrent.posted < gallery_posted_date:
                reasons.append("Posted before gallery posted time.")
        return not reasons, reasons

    @classmethod
    def choose_torrent(
        cls, torrents: list[PandaTorrent], gallery_posted_date: datetime | None
    ) -> tuple[PandaTorrent | None, list[str]]:
        """The largest torrent that passes validation (resampled torrents are smaller than the original),
        then the one with more seeds. Without one, the reasons each torrent was rejected."""
        valid = []
        rejections = []
        for torrent in torrents:
            validated, reasons = cls.validate_torrent(torrent, gallery_posted_date)
            if validated:
                valid.append(torrent)
            else:
                rejections.append("{}: {}".format(torrent.link, " ".join(reasons)))
        if not valid:
            return None, rejections
        return max(valid, key=lambda torrent: (torrent.size or 0, torrent.seeds)), []

    def start_download(self) -> None:

        if not self.gallery:
            return

        client = get_torrent_client(self.settings.torrent)
        if not client:
            self.return_code = 0
            logger.error("No torrent client was found")
            return

        if not (self.gallery.root and self.gallery.gid and self.gallery.token):
            logger.error(
                "Missing required data -> root: {}, gid: {}, token: {}.".format(
                    self.gallery.root,
                    self.gallery.gid,
                    self.gallery.token,
                )
            )
            self.return_code = 0
            return

        r = self.request_torrent_download(self.gallery.root, self.gallery.gid, self.gallery.token)

        if not r:
            logger.warning("Could not get download link.")
            self.return_code = 0
            return

        torrents = get_torrents_from_html_page(r.text)

        if not torrents:
            logger.info("Could not get torrent link.")
            self.return_code = 0
            return

        torrent, rejections = self.choose_torrent(torrents, self.gallery.posted)

        if not torrent:
            logger.info(
                "No torrent for gallery: {} passed validation, reasons: {}"
                ", skipping.".format(self.gallery.link, " ".join(rejections))
            )
            self.return_code = 0
            return

        torrent_link = torrent.link
        m = re.match(r"(.*?)(\?p=\d+)", torrent_link)
        if m and m.group(1):
            torrent_link = m.group(1)

        logger.info("Adding torrent to client, seeds: {}".format(torrent.seeds))
        self.connect_and_download(client, torrent_link)

    def update_archive_db(self, default_values: DataDict) -> "Archive | None":

        if not self.gallery:
            return None

        values = {
            "title": self.gallery.title,
            "title_jpn": self.gallery.title_jpn,
            "zipped": self.gallery.filename,
            "crc32": self.crc32,
            "filesize": self.gallery.filesize,
            "filecount": self.gallery.filecount,
        }
        default_values.update(values)
        return Archive.objects.update_or_create_by_values_and_gid(
            default_values, (self.gallery.gid, self.gallery.provider), zipped=self.gallery.filename
        )


class TorrentAPIDownloader(BaseTorrentDownloader):

    type = "torrent_api"
    provider = constants.provider_name
    mark_hidden_if_last = True

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)

    def choose_torrent(self, torrents: list[dict]) -> dict | None:

        if not self.gallery:
            return None

        chosen_torrent_date: dict | None = None
        chosen_torrent_size: dict | None = None
        chosen_size_difference: int = -1
        chosen_date_difference: timedelta = timedelta.max

        for torrent_info in torrents:
            if torrent_info["added"] and self.gallery.posted is not None:
                if datetime.fromtimestamp(int(torrent_info["added"]), timezone.utc) < self.gallery.posted:
                    continue
                date_difference = datetime.fromtimestamp(int(torrent_info["added"]), timezone.utc) - self.gallery.posted
                if date_difference < chosen_date_difference:
                    chosen_torrent_date = torrent_info
                    chosen_date_difference = date_difference
            if torrent_info["fsize"] and self.gallery.filesize is not None:
                size_different = abs(int(torrent_info["fsize"]) - self.gallery.filesize)
                if chosen_size_difference == -1 or size_different < chosen_size_difference:
                    chosen_torrent_size = torrent_info
                    chosen_size_difference = size_different

        if chosen_torrent_size is not None and chosen_torrent_date is not None:
            if chosen_torrent_size["hash"] == chosen_torrent_date["hash"]:
                return chosen_torrent_size
            else:
                return chosen_torrent_size
        elif chosen_torrent_size is not None:
            return chosen_torrent_size
        else:
            return chosen_torrent_date

    @staticmethod
    def format_torrent_magnet_url(torrent_hash: str) -> str:
        torrent_magnet = "magnet:?xt=urn:btih:{}&tr={}".format(torrent_hash, constants.ge_torrent_tracker_announce)
        return torrent_magnet

    def start_download(self) -> None:

        if not self.gallery:
            return

        if "torrentcount" not in self.gallery.extra_data or "torrents" not in self.gallery.extra_data:
            logger.warning("Missing required extra data -> torrentcount, torrents.")
            self.return_code = 0
            return

        if int(self.gallery.extra_data["torrentcount"]) <= 0:
            logger.info("No torrents reported in API response.")
            self.return_code = 0
            return

        client = get_torrent_client(self.settings.torrent)
        if not client:
            self.return_code = 0
            logger.error("No torrent client was found")
            return

        chosen_torrent = self.choose_torrent(self.gallery.extra_data["torrents"])

        if not chosen_torrent:
            self.return_code = 0
            logger.info(
                "Could not find a suitable torrent from {}.".format(str(len(self.gallery.extra_data["torrents"])))
            )
            return

        client.send_url = True
        client.set_expected = False

        torrent_magnet_url = self.format_torrent_magnet_url(chosen_torrent["hash"])
        client.expected_torrent_name = html.unescape(chosen_torrent["name"])

        logger.info(
            "Adding torrent to client, magnet link: {}, filesize: {}, date: {}, expected name: {}".format(
                torrent_magnet_url,
                chosen_torrent["fsize"],
                datetime.fromtimestamp(int(chosen_torrent["added"]), timezone.utc),
                html.unescape(chosen_torrent["name"]),
            )
        )
        self.connect_and_download(client, torrent_magnet_url)

    def update_archive_db(self, default_values: DataDict) -> "Archive | None":

        if not self.gallery:
            return None

        values = {
            "title": self.gallery.title,
            "title_jpn": self.gallery.title_jpn,
            "zipped": self.gallery.filename,
            "crc32": self.crc32,
            "filesize": self.gallery.filesize,
            "filecount": self.gallery.filecount,
        }
        default_values.update(values)
        return Archive.objects.update_or_create_by_values_and_gid(
            default_values, (self.gallery.gid, self.gallery.provider), zipped=self.gallery.filename
        )


class HathDownloader(BaseDownloader):

    type = "hath"
    provider = constants.provider_name
    direct_downloader = False

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.web_request_function = request_by_provider(
            self.provider + "_web", 1, self.own_settings.wait_timer
        )

    def start_download(self) -> None:

        if not self.gallery:
            return

        if not (self.gallery.root and self.gallery.gid and self.gallery.token):
            logger.error(
                "Missing required data -> root: {}, gid: {}, token: {}.".format(
                    self.gallery.root, self.gallery.gid, self.gallery.token
                )
            )
            self.return_code = 0
            return

        if self.own_settings.maximum_gp_cost_for_dls is not None:
            logger.info("Checking for download cost.")
            cost = cost_tracker.check_method_cost(self.gallery.root, self.gallery.gid, self.gallery.token, self.type, self)
            if cost is None:
                logger.warning("Could not retrieve cost, skipping download.")
                self.return_code = 0
                return
            if cost > self.own_settings.maximum_gp_cost_for_dls:
                logger.info("Download cost: {} for gallery: {} using method: {} is higher than the limit: {}, skipping download.".format(cost, self.gallery.link, self.type, self.own_settings.maximum_gp_cost_for_dls))
                self.return_code = 0
                return
            logger.info("Download cost: {} for gallery: {} using method: {} is below the limit: {}, continuing download.".format(cost, self.gallery.link, self.type, self.own_settings.maximum_gp_cost_for_dls))

        if self.own_settings.proceed_with_download_if_lowest_cost:
            logger.info("Checking for lowest download cost.")
            cost = cost_tracker.check_method_cost(self.gallery.root, self.gallery.gid, self.gallery.token, self.type, self)
            other_type = 'hath' if self.type == 'archive' else 'archive'
            other_cost = cost_tracker.check_method_cost(self.gallery.root, self.gallery.gid, self.gallery.token, other_type, self)
            if cost is None:
                logger.warning("Could not retrieve cost for method: {}, skipping download.".format(self.type))
                self.return_code = 0
                return
            if other_cost is not None and cost > other_cost:
                logger.info("Download cost: {} for gallery: {} using method: {} is higher than the alternative method {}: {}, skipping download.".format(
                    cost, self.gallery.link, self.type, other_type, other_cost))
                self.return_code = 0
                return
            logger.info("Download cost: {} for gallery: {} using method: {} is the lowest or equal to alternative {}, continuing download.".format(cost, self.gallery.link, self.type, other_type))

        r = None
        container = None
        for attempt in range(3):
            r = self.request_hath_download(self.gallery.root, self.gallery.gid, self.gallery.token)

            if r and r.status_code == 200:
                r.encoding = "utf-8"
                soup = BeautifulSoup(r.content, "html.parser")
                container = soup.find(string=re.compile("An original resolution download has been queued for client"))
                if container:
                    break
                logger.warning(
                    "Hath request attempt {} of 3 for gid {} did not return confirmation (text: {}). Retrying in 2s...".format(
                        attempt + 1, self.gallery.gid, r.text.strip()[:150]
                    )
                )
            else:
                status = getattr(r, "status_code", "No response")
                logger.warning(
                    "Hath request attempt {} of 3 for gid {} failed with status {}. Retrying in 2s...".format(
                        attempt + 1, self.gallery.gid, status
                    )
                )
            if attempt < 2:
                time.sleep(2)

        if not container:
            if r and r.status_code == 200:
                logger.warning("Could not find expected text in response, text: {}".format(r.text.strip()[:300]))
            elif r:
                logger.warning("Did not get a 200 response, text: {}".format(r.text.strip()[:300]))
            else:
                logger.warning("Did not get a response")
            self.return_code = 0
            return

        client_parent = container.parent
        if not client_parent:
            logger.warning("Could not find expected HTML structure.")
            self.return_code = 0
            return
        client_id = client_parent.find("strong")
        if client_id:
            logger.info("Queued download to client: {}".format(client_id.get_text()))

        to_use_filename = get_base_filename_string_from_gallery_data(self.gallery)
        gid_suffix = f" [{self.gallery.gid}]" if getattr(self.gallery, "gid", None) else ""
        max_title_bytes = max(10, 240 - len(gid_suffix.encode("utf-8")))
        cleaned_title = replace_illegal_name(to_use_filename, max_bytes=max_title_bytes)
        filename_tail = f"{cleaned_title}{gid_suffix}.zip"

        self.gallery.filename = available_filename(
            self.settings.MEDIA_ROOT,
            os.path.join(self.own_settings.hath_dl_folder, filename_tail),
        )

        self.download_id = self.gallery.gid
        self.fileDownloaded = 1
        self.return_code = 1

    def request_hath_download(self, root: str, gid: str, token: str) -> requests.models.Response | None:

        url = root + "/archiver.php"

        params = {"gid": gid, "token": token}

        # logger.info("Requesting hath download to URL: {}".format(url))

        request_dict = construct_request_dict(self.settings, self.own_settings)
        request_dict["params"] = params
        request_dict["data"] = {"hathdl_xres": "org"}

        response = self.web_request_function(
            url,
            request_dict,
            post=True,
        )
        
        return response

    def update_archive_db(self, default_values: DataDict) -> "Archive | None":

        if not self.gallery:
            return None

        values = {
            "title": self.gallery.title,
            "title_jpn": self.gallery.title_jpn,
            "zipped": self.gallery.filename,
            "crc32": self.crc32,
            "filesize": self.gallery.filesize,
            "filecount": self.gallery.filecount,
        }
        default_values.update(values)
        return Archive.objects.update_or_create_by_values_and_gid(
            default_values, (self.gallery.gid, self.gallery.provider), zipped=self.gallery.filename
        )


class InfoDownloader(BaseInfoDownloader):

    provider = constants.provider_name


class FakeDownloader(BaseFakeDownloader):

    provider = constants.provider_name


class UrlSubmitDownloader(BaseDownloader):

    type = "submit"
    provider = constants.provider_name

    def start_download(self) -> None:

        if not self.original_gallery:
            return

        logger.info("Adding gallery submission info to database")

        self.return_code = 1


class PandaChaikaDownloader(BaseDownloader):

    type = "chaika"
    provider = constants.provider_name

    def start_download(self) -> None:

        if not self.gallery:
            return

        chaika_provider_settings = self.settings.providers["chaika"] if "chaika" in self.settings.providers else None
        if not chaika_provider_settings:
            logger.error("Chaika provider settings not found.")
            self.return_code = 0
            return

        api_url = urljoin(chaika_provider_settings.url, "api/")
        chaika_web_request = request_by_provider(
            "chaika_web", 1, chaika_provider_settings.wait_timer
        )

        request_dict = construct_request_dict(self.settings, chaika_provider_settings)
        request_dict["params"] = {"gid": self.gallery.gid, "provider": self.provider}

        response = chaika_web_request(
            api_url,
            request_dict,
            post=False,
        )

        if response is None:
            logger.warning("Did not get a response from Chaika API.")
            self.return_code = 0
            return

        if response.status_code == 404:
            logger.info("Gallery gid: {} not found in Chaika API.".format(self.gallery.gid))
            self.return_code = 0
            return

        if not response.ok:
            logger.warning(
                "Chaika API returned status {}, text: {}".format(response.status_code, response.text.strip()[:300])
            )
            self.return_code = 0
            return

        try:
            json_decoded = response.json()
        except (ValueError, KeyError):
            logger.warning("Could not parse Chaika API response to JSON.")
            self.return_code = 0
            return

        if "archives" not in json_decoded or not json_decoded["archives"]:
            logger.info("No archives found in Chaika API response.")
            self.return_code = 0
            return

        archive_data = json_decoded["archives"][0]
        if "download" not in archive_data:
            logger.warning("Download link not found in Chaika API response.")
            self.return_code = 0
            return

        download_url = urljoin(chaika_provider_settings.url, archive_data["download"])

        logger.info(
            "Downloading an archive: {} from Chaika: {}".format(
                self.gallery.title, download_url
            )
        )

        to_use_filename = get_base_filename_string_from_gallery_data(self.gallery)
        to_use_filename = replace_illegal_name(to_use_filename)

        self.gallery.filename = available_filename(
            self.settings.MEDIA_ROOT, os.path.join(chaika_provider_settings.archive_dl_folder, to_use_filename + ".zip")
        )

        filepath = os.path.join(self.settings.MEDIA_ROOT, self.gallery.filename)
        download_request_dict = construct_request_dict(self.settings, chaika_provider_settings)

        if self.should_queue_archive_download(provider_settings=chaika_provider_settings) or self.should_queue_archive_download():
            self.enqueue_archive_download(
                download_url,
                filepath,
                request_dict=download_request_dict,
                rate_limit_provider="chaika",
                rate_limit_period=chaika_provider_settings.wait_timer,
            )
            return

        download_request_dict["stream"] = True

        for attempt in range(3):
            try:
                request_file = chaika_web_request(
                    download_url,
                    download_request_dict,
                )
                if not request_file:
                    logger.warning("Could not download archive (Attempt {}/3)".format(attempt + 1))
                    continue

                total_size = int(request_file.headers.get("Content-Length", 0))
                self.download_event = self.create_download_event(
                    self.gallery.link, self.type, filepath, total_size=total_size, download_url=download_url
                )

                with open(filepath, "wb") as fo:
                    for chunk in request_file.iter_content(4096):
                        fo.write(chunk)

                self.gallery.filesize, self.gallery.filecount = get_zip_fileinfo_for_gallery(filepath)
                if self.gallery.filesize > 0:
                    self.crc32 = calc_crc32(filepath)

                    self.fileDownloaded = 1
                    self.return_code = 1
                    break
                if self.download_event:
                    self.download_event.set_as_failed("Downloaded archive file is empty or invalid")
                    self.download_event.save()
                    self.download_event = None

            except Exception as e:
                logger.warning("Download failed on attempt {}/3 with error: {}".format(attempt + 1, str(e)))
                if self.download_event:
                    self.download_event.set_as_failed(str(e))
                    self.download_event.save()
                    self.download_event = None

        if self.return_code != 1:
            logger.warning("Could not download archive")
            self.return_code = 0

    def update_archive_db(self, default_values: DataDict) -> "Archive | None":

        if not self.gallery:
            return None

        values = {
            "title": self.gallery.title,
            "title_jpn": self.gallery.title_jpn,
            "zipped": self.gallery.filename,
            "crc32": self.crc32,
            "filesize": self.gallery.filesize,
            "filecount": self.gallery.filecount,
        }
        default_values.update(values)
        return Archive.objects.update_or_create_by_values_and_gid(
            default_values, (self.gallery.gid, self.gallery.provider), zipped=self.gallery.filename
        )

    def init_download(
        self, gallery: Any, wanted_gallery_list: list[Any] | None = None
    ) -> None:
        super().init_download(gallery, wanted_gallery_list=wanted_gallery_list)
        if self.fileDownloaded == 1 and self.archive_db_entry and self.queued_download_data is None:
            panda_settings = self.settings.providers.get("panda") if hasattr(self.settings, "providers") else None
            if panda_settings and getattr(panda_settings, "confirm_files_after_download", False):
                from core.downloaders.postdownload import PostDownloader
                post_downloader = PostDownloader(
                    self.settings, web_queue=getattr(self.settings.workers, "web_queue", None)
                )
                success = post_downloader.process_downloaded_archive(self.archive_db_entry)
                if not success:
                    self.return_code = 0


API = (
    ArchiveDownloader,
    TorrentDownloader,
    TorrentAPIDownloader,
    HathDownloader,
    InfoDownloader,
    FakeDownloader,
    UrlSubmitDownloader,
    PandaChaikaDownloader,
)
