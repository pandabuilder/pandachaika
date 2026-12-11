"""Typed crawl request dataclasses and thin CLI argparse adapters for WebCrawler and FolderCrawler."""

from __future__ import annotations

import argparse
import copy
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, NoReturn

from core.matching.types import MatchingMode


def isolate_crawl_settings(base: Any) -> Any:
    """Return a per-crawl copy of ``Settings`` whose config section models are isolated from ``base``
    while preserving shared runtime hooks (``cancel_event``, ``activity_callback``, ``crawl_batch_collector``).
    """
    cloned = copy.copy(base)
    for attr_name, val in list(vars(base).items()):
        if attr_name.endswith("_model") and hasattr(val, "model_copy"):
            setattr(cloned, attr_name, val.model_copy(deep=True))
    if isinstance(getattr(base, "rematch_file_list", None), list):
        cloned.rematch_file_list = list(base.rematch_file_list)
    return cloned


class ArgumentParserError(Exception):
    """Raised when CLI-style crawler arguments fail to parse."""


class YieldingArgumentParser(argparse.ArgumentParser):
    """ArgumentParser subclass that raises ArgumentParserError instead of exiting the process."""

    def error(self, message: str) -> NoReturn:
        raise ArgumentParserError(message)


def add_web_crawler_arguments(parser: argparse.ArgumentParser) -> None:
    """Register WebCrawler CLI arguments on ``parser`` (shared by CLI adapter and management command)."""
    parser.add_argument(
        "url", nargs="*", default=[], help="URLs to crawl. Check the providers folder to see supported links"
    )
    parser.add_argument("-f", "--file", required=False, action="store", help="Read links to crawl from a text file")
    parser.add_argument(
        "-rf",
        "--retry-failed",
        required=False,
        nargs="?",
        const="",
        default=None,
        help="Retry download of galleries marked as failed. Optionally filter by provider",
    )
    parser.add_argument(
        "-rwf",
        "--retry-wrong-filesize",
        required=False,
        action="store_true",
        help="Retry download of galleries that differ in filesize, gallery versus archive (unpacked)",
    )
    parser.add_argument(
        "-rd",
        "--retry-dl-type",
        required=False,
        action="store",
        help="Retry download of galleries by a certain dl_type",
    )
    parser.add_argument(
        "-unt",
        "--update-newer-than",
        required=False,
        action="store",
        help="Update metadata for galleries newer than a created date",
    )
    parser.add_argument(
        "-umt",
        "--update-missing-thumbnails",
        type=int,
        required=False,
        action="store",
        help="Update metadata for galleries with missing thumbnails, limiting by older ones",
    )
    parser.add_argument(
        "-json",
        "--json-source",
        required=False,
        action="store",
        help='Obtain gallery metadata from a JSON file or URL (own API "gc" type format)',
    )
    parser.add_argument(
        "-feed",
        "--crawl-from-feed",
        required=False,
        action="store_true",
        help="Tell each provider to crawl their feed source for new galleries",
    )
    parser.add_argument(
        "-reason",
        "--set-reason",
        required=False,
        action="store",
        help="User-defined reason set when crawling",
    )
    parser.add_argument(
        "-details",
        "--set-details",
        required=False,
        action="store",
        help="User-defined details set when crawling",
    )
    parser.add_argument(
        "-wanted",
        "--wanted-only",
        required=False,
        action="store_true",
        help="Accept only links that match any of the wanted gallery filters",
    )
    parser.add_argument(
        "-nwc",
        "--no-wanted-check",
        required=False,
        action="store_true",
        help="Crawl galleries without checking against wanted galleries",
    )
    parser.add_argument(
        "-frm",
        "--force-replace-metadata",
        required=False,
        action="store_true",
        help="Force processing galleries with no archives associated",
    )
    parser.add_argument(
        "-ff",
        "--force-failed",
        required=False,
        action="store_true",
        help="Force processing galleries with retry failed as status",
    )
    parser.add_argument(
        "-um",
        "--update-mode",
        required=False,
        action="store_true",
        help="Mode set when updating existing galleries, so that filters are not applied",
    )
    parser.add_argument(
        "-ip",
        "--include-providers",
        required=False,
        action="extend",
        nargs="*",
        default=[],
        help="List of provider names to include (exclusively)",
    )
    parser.add_argument(
        "-ep",
        "--exclude-providers",
        required=False,
        action="extend",
        nargs="*",
        default=[],
        help="List of provider names to exclude",
    )
    parser.add_argument("-wt", "--wait-timer", type=int, required=False, action="store", help="Override the wait timer")
    parser.add_argument(
        "-sn",
        "--stop-nested",
        required=False,
        action="store_true",
        help="Do not process nested links inside parsers",
    )
    parser.add_argument(
        "-lp", "--link-child", required=False, action="store", help="Link backwards a child gallery with its parent"
    )
    parser.add_argument(
        "-ln", "--link-newer", required=False, action="store", help="Link backwards a newer gallery with its first"
    )
    parser.add_argument(
        "--capture-links-only",
        required=False,
        action="store_true",
        default=False,
        help="Monitored link mode: only crawl index/feed pages and store new links as pending",
    )
    parser.add_argument(
        "--skip-link-capture",
        required=False,
        action="store_true",
        default=False,
        help="Monitored link mode: skip index/feed pages and process previously captured pending links",
    )
    parser.add_argument(
        "-pwm",
        "--preselect-wanted-match",
        required=False,
        action="extend",
        nargs="*",
        default=[],
        help="List of gid,WantedGallery_id pairs pre-matched to store in the database",
    )
    parser.add_argument(
        "-rwg",
        "--restrict-wanted-galleries",
        required=False,
        action="extend",
        nargs="*",
        default=[],
        help="Only compare wanted galleries specified by their ID",
    )
    parser.add_argument(
        "-qad",
        "--queue-archive-downloads",
        dest="queue_archive_downloads",
        required=False,
        action="store_true",
        default=None,
        help="Queue archive HTTP downloads to the background download queue",
    )
    parser.add_argument(
        "-nqad",
        "--no-queue-archive-downloads",
        dest="queue_archive_downloads",
        required=False,
        action="store_false",
        help="Download archives synchronously inline instead of queueing",
    )
    parser.add_argument(
        "-dgc",
        "--dispatch-gallery-creation",
        dest="dispatch_gallery_creation",
        required=False,
        action="store_true",
        default=None,
        help="Dispatch gallery creation to the gallery_creator task queue",
    )
    parser.add_argument(
        "-ndgc",
        "--no-dispatch-gallery-creation",
        dest="dispatch_gallery_creation",
        required=False,
        action="store_false",
        help="Create galleries inline in the web_crawler task",
    )
    parser.add_argument(
        "-igf",
        "--ignore-global-filters",
        required=False,
        action="store_true",
        help="Ignore global filters (banned tags, uploaders, search queries) when crawling",
    )


def _parse_preselected_pairs(raw_pairs: Sequence[Any]) -> list[tuple[str, int]]:
    pairs: list[tuple[str, int]] = []
    for item in raw_pairs:
        if isinstance(item, (list, tuple)) and len(item) == 2:
            try:
                pairs.append((str(item[0]), int(item[1])))
            except (TypeError, ValueError):
                continue
        elif isinstance(item, str) and "," in item:
            gid, wg_id = item.rsplit(",", maxsplit=1)
            try:
                pairs.append((gid, int(wg_id)))
            except ValueError:
                continue
    return pairs


def _parse_int_list(raw_values: Sequence[Any]) -> list[int]:
    result: list[int] = []
    for value in raw_values:
        try:
            result.append(int(value))
        except (TypeError, ValueError):
            continue
    return result


@dataclass
class WebCrawlRequest:
    """Typed request for ``WebCrawler.crawl()`` and ``TaskQueue`` web_crawler jobs."""

    urls: list[str] = field(default_factory=list)
    retry_failed: bool = False
    retry_failed_provider: str | None = None
    retry_wrong_filesize: bool = False
    retry_dl_type: str | None = None
    update_newer_than: str | None = None
    update_missing_thumbnails: int | None = None
    json_source: str | None = None
    crawl_from_feed: bool = False
    reason: str | None = None
    details: str | None = None
    wanted_only: bool = False
    no_wanted_check: bool = False
    force_replace_metadata: bool = False
    force_failed: bool = False
    update_mode: bool = False
    include_providers: list[str] = field(default_factory=list)
    exclude_providers: list[str] = field(default_factory=list)
    wait_timer: int | None = None
    stop_nested: bool = False
    link_child: str | None = None
    link_newer: str | None = None
    capture_links_only: bool = False
    skip_link_capture: bool = False
    preselect_wanted_matches: list[tuple[str, int]] = field(default_factory=list)
    restrict_wanted_gallery_ids: list[int] = field(default_factory=list)
    queue_archive_downloads: bool | None = None
    dispatch_gallery_creation: bool | None = None
    ignore_global_filters: bool = False

    def to_payload(self) -> dict[str, Any]:
        """Serialize non-default fields (excluding ``urls``, stored in ``TaskQueue.args``) for JSON storage."""
        payload: dict[str, Any] = {}
        if self.retry_failed:
            payload["retry_failed"] = True
        if self.retry_failed_provider:
            payload["retry_failed_provider"] = self.retry_failed_provider
        if self.retry_wrong_filesize:
            payload["retry_wrong_filesize"] = True
        if self.retry_dl_type:
            payload["retry_dl_type"] = self.retry_dl_type
        if self.update_newer_than:
            payload["update_newer_than"] = self.update_newer_than
        if self.update_missing_thumbnails is not None:
            payload["update_missing_thumbnails"] = int(self.update_missing_thumbnails)
        if self.json_source:
            payload["json_source"] = self.json_source
        if self.crawl_from_feed:
            payload["crawl_from_feed"] = True
        if self.reason:
            payload["reason"] = self.reason
        if self.details:
            payload["details"] = self.details
        if self.wanted_only:
            payload["wanted_only"] = True
        if self.no_wanted_check:
            payload["no_wanted_check"] = True
        if self.force_replace_metadata:
            payload["force_replace_metadata"] = True
        if self.force_failed:
            payload["force_failed"] = True
        if self.update_mode:
            payload["update_mode"] = True
        if self.include_providers:
            payload["include_providers"] = list(self.include_providers)
        if self.exclude_providers:
            payload["exclude_providers"] = list(self.exclude_providers)
        if self.wait_timer is not None:
            payload["wait_timer"] = int(self.wait_timer)
        if self.stop_nested:
            payload["stop_nested"] = True
        if self.link_child:
            payload["link_child"] = self.link_child
        if self.link_newer:
            payload["link_newer"] = self.link_newer
        if self.capture_links_only:
            payload["capture_links_only"] = True
        if self.skip_link_capture:
            payload["skip_link_capture"] = True
        if self.preselect_wanted_matches:
            payload["preselect_wanted_matches"] = [[gid, int(wg_id)] for gid, wg_id in self.preselect_wanted_matches]
        if self.restrict_wanted_gallery_ids:
            payload["restrict_wanted_gallery_ids"] = [int(pk) for pk in self.restrict_wanted_gallery_ids]
        if self.queue_archive_downloads is not None:
            payload["queue_archive_downloads"] = bool(self.queue_archive_downloads)
        if self.dispatch_gallery_creation is not None:
            payload["dispatch_gallery_creation"] = bool(self.dispatch_gallery_creation)
        if self.ignore_global_filters:
            payload["ignore_global_filters"] = True
        return payload

    @classmethod
    def from_payload(cls, data: Mapping[str, Any], urls: Sequence[str] | None = None) -> WebCrawlRequest:
        """Reconstruct a ``WebCrawlRequest`` from ``TaskQueue.options['crawl_request']`` + ``TaskQueue.args``."""
        raw_urls = list(urls) if urls is not None else [str(u) for u in data.get("urls", [])]
        raw_umt = data.get("update_missing_thumbnails")
        raw_wt = data.get("wait_timer")
        return cls(
            urls=[str(u) for u in raw_urls],
            retry_failed=bool(data.get("retry_failed", False)) or bool(data.get("retry_failed_provider")),
            retry_failed_provider=data.get("retry_failed_provider") or None,
            retry_wrong_filesize=bool(data.get("retry_wrong_filesize", False)),
            retry_dl_type=data.get("retry_dl_type") or None,
            update_newer_than=data.get("update_newer_than") or None,
            update_missing_thumbnails=int(raw_umt) if raw_umt is not None else None,
            json_source=data.get("json_source") or None,
            crawl_from_feed=bool(data.get("crawl_from_feed", False)),
            reason=data.get("reason") or None,
            details=data.get("details") or None,
            wanted_only=bool(data.get("wanted_only", False)),
            no_wanted_check=bool(data.get("no_wanted_check", False)),
            force_replace_metadata=bool(data.get("force_replace_metadata", False)),
            force_failed=bool(data.get("force_failed", False)),
            update_mode=bool(data.get("update_mode", False)),
            include_providers=[str(p) for p in data.get("include_providers", [])],
            exclude_providers=[str(p) for p in data.get("exclude_providers", [])],
            wait_timer=int(raw_wt) if raw_wt is not None else None,
            stop_nested=bool(data.get("stop_nested", False)),
            link_child=data.get("link_child") or None,
            link_newer=data.get("link_newer") or None,
            capture_links_only=bool(data.get("capture_links_only", False)),
            skip_link_capture=bool(data.get("skip_link_capture", False)),
            preselect_wanted_matches=_parse_preselected_pairs(data.get("preselect_wanted_matches", [])),
            restrict_wanted_gallery_ids=_parse_int_list(data.get("restrict_wanted_gallery_ids", [])),
            queue_archive_downloads=(
                bool(data["queue_archive_downloads"])
                if data.get("queue_archive_downloads") is not None
                else None
            ),
            dispatch_gallery_creation=(
                bool(data["dispatch_gallery_creation"])
                if data.get("dispatch_gallery_creation") is not None
                else None
            ),
            ignore_global_filters=bool(data.get("ignore_global_filters", False)),
        )

    @classmethod
    def from_namespace(cls, ns: argparse.Namespace) -> WebCrawlRequest:
        """Convert an ``argparse.Namespace`` (from CLI or management command) to ``WebCrawlRequest``."""
        urls = [str(u) for u in (getattr(ns, "url", None) or [])]
        file_path = getattr(ns, "file", None)
        if file_path:
            with open(file_path, "r", encoding="utf-8") as handle:
                urls.extend(line.rstrip("\r\n") for line in handle if line.rstrip("\r\n"))

        raw_rf = getattr(ns, "retry_failed", None)
        retry_failed = raw_rf is not None
        retry_failed_provider = raw_rf if isinstance(raw_rf, str) and raw_rf else None

        return cls(
            urls=urls,
            retry_failed=retry_failed,
            retry_failed_provider=retry_failed_provider,
            retry_wrong_filesize=bool(getattr(ns, "retry_wrong_filesize", False)),
            retry_dl_type=getattr(ns, "retry_dl_type", None) or None,
            update_newer_than=getattr(ns, "update_newer_than", None) or None,
            update_missing_thumbnails=getattr(ns, "update_missing_thumbnails", None),
            json_source=getattr(ns, "json_source", None) or None,
            crawl_from_feed=bool(getattr(ns, "crawl_from_feed", False)),
            reason=getattr(ns, "set_reason", None) or None,
            details=getattr(ns, "set_details", None) or None,
            wanted_only=bool(getattr(ns, "wanted_only", False)),
            no_wanted_check=bool(getattr(ns, "no_wanted_check", False)),
            force_replace_metadata=bool(getattr(ns, "force_replace_metadata", False)),
            force_failed=bool(getattr(ns, "force_failed", False)),
            update_mode=bool(getattr(ns, "update_mode", False)),
            include_providers=list(getattr(ns, "include_providers", None) or []),
            exclude_providers=list(getattr(ns, "exclude_providers", None) or []),
            wait_timer=getattr(ns, "wait_timer", None),
            stop_nested=bool(getattr(ns, "stop_nested", False)),
            link_child=getattr(ns, "link_child", None) or None,
            link_newer=getattr(ns, "link_newer", None) or None,
            capture_links_only=bool(getattr(ns, "capture_links_only", False)),
            skip_link_capture=bool(getattr(ns, "skip_link_capture", False)),
            preselect_wanted_matches=_parse_preselected_pairs(getattr(ns, "preselect_wanted_match", None) or []),
            restrict_wanted_gallery_ids=_parse_int_list(getattr(ns, "restrict_wanted_galleries", None) or []),
            queue_archive_downloads=getattr(ns, "queue_archive_downloads", None),
            dispatch_gallery_creation=getattr(ns, "dispatch_gallery_creation", None),
            ignore_global_filters=bool(getattr(ns, "ignore_global_filters", False)),
        )

    @classmethod
    def from_argv(cls, argv: Sequence[str]) -> WebCrawlRequest:
        """Thin CLI adapter: parse argv tokens into a typed ``WebCrawlRequest``."""
        parser = YieldingArgumentParser(prog="PandaBackupLinks")
        add_web_crawler_arguments(parser)
        ns = parser.parse_args(list(argv))
        return cls.from_namespace(ns)

    def summary_flags(self) -> list[str]:
        """Return compact human-readable flag chips representing active request modes (for UI/logs)."""
        flags: list[str] = []
        if self.wanted_only:
            flags.append("--wanted-only")
        if self.no_wanted_check:
            flags.append("--no-wanted-check")
        if self.ignore_global_filters:
            flags.append("--ignore-global-filters")
        if self.retry_failed:
            flags.append(f"--retry-failed={self.retry_failed_provider}" if self.retry_failed_provider else "--retry-failed")
        if self.retry_wrong_filesize:
            flags.append("--retry-wrong-filesize")
        if self.retry_dl_type:
            flags.append(f"--retry-dl-type={self.retry_dl_type}")
        if self.update_newer_than:
            flags.append(f"--update-newer-than={self.update_newer_than}")
        if self.update_missing_thumbnails is not None:
            flags.append(f"--update-missing-thumbnails={self.update_missing_thumbnails}")
        if self.json_source:
            flags.append(f"--json-source={self.json_source}")
        if self.crawl_from_feed:
            flags.append("--crawl-from-feed")
        if self.force_replace_metadata:
            flags.append("--force-replace-metadata")
        if self.force_failed:
            flags.append("--force-failed")
        if self.update_mode:
            flags.append("--update-mode")
        if self.include_providers:
            flags.append(f"--include-providers={','.join(self.include_providers)}")
        if self.exclude_providers:
            flags.append(f"--exclude-providers={','.join(self.exclude_providers)}")
        if self.stop_nested:
            flags.append("--stop-nested")
        if self.link_child:
            flags.append(f"--link-child={self.link_child}")
        if self.link_newer:
            flags.append(f"--link-newer={self.link_newer}")
        if self.capture_links_only:
            flags.append("--capture-links-only")
        if self.skip_link_capture:
            flags.append("--skip-link-capture")
        if self.restrict_wanted_gallery_ids:
            flags.append(f"--restrict-wanted-galleries={','.join(str(i) for i in self.restrict_wanted_gallery_ids)}")
        if self.queue_archive_downloads is True:
            flags.append("--queue-archive-downloads")
        elif self.queue_archive_downloads is False:
            flags.append("--no-queue-archive-downloads")
        if self.dispatch_gallery_creation is True:
            flags.append("--dispatch-gallery-creation")
        elif self.dispatch_gallery_creation is False:
            flags.append("--no-dispatch-gallery-creation")
        return flags


def add_folder_crawler_arguments(parser: argparse.ArgumentParser) -> None:
    """Register FolderCrawler CLI arguments on ``parser`` (shared by CLI adapter and management command)."""
    parser.add_argument(
        "folder",
        nargs="*",
        default=[],
        help="Folders or files to crawl (relative to MEDIA_ROOT)",
    )
    parser.add_argument(
        "-reason",
        "--set-reason",
        required=False,
        action="store",
        help="User-defined reason set when crawling new files",
    )
    parser.add_argument(
        "-source",
        "--set-source",
        required=False,
        action="store",
        help="Override the default source_type for archives added from the filesystem (default: folder)",
    )
    parser.add_argument(
        "-dmf",
        "--display-missing-files",
        required=False,
        action="store_true",
        help="Display archives missing from the filesystem",
    )
    parser.add_argument(
        "-rmf",
        "--remove-missing-files",
        required=False,
        action="store_true",
        help="Remove from the database archives missing from the filesystem",
    )
    parser.add_argument(
        "-frm",
        "--force-rematch",
        required=False,
        action="store_true",
        help="Force rematch of files, disregarding the match_type",
    )
    parser.add_argument(
        "-rnm",
        "--rematch-non-matches",
        required=False,
        action="store_true",
        help="Rematch archives that could not be matched",
    )
    parser.add_argument(
        "-rtt",
        "--rename-to-title",
        required=False,
        action="store",
        nargs="+",
        metavar="action/paths",
        help=(
            "Rename archives in the filesystem to their title. "
            'If the first option is "rename", the rename will be effective. '
            "Otherwise, it will just display the possible rename."
        ),
    )
    parser.add_argument(
        "-aftt",
        "--all-filenames-to-title",
        required=False,
        action="store",
        metavar="action",
        help=(
            'Rename all archives whose basename does not match their title. '
            'If action is "rename", the rename will be effective; otherwise dry-run.'
        ),
    )
    parser.add_argument(
        "-dmfigt",
        "--display-match-from-internal-gallery-titles",
        required=False,
        action="store",
        type=float,
        metavar="cutoff",
        help="Dry-run offline matching of non-match archives against local gallery titles",
    )
    parser.add_argument(
        "-rfigt",
        "--rematch-from-internal-gallery-titles",
        required=False,
        action="store",
        type=float,
        metavar="cutoff",
        help="Offline matching of non-match archives against local gallery titles (applies links)",
    )
    parser.add_argument(
        "-mm",
        "--match-mode",
        required=False,
        choices=[mode.value for mode in MatchingMode],
        default=MatchingMode.ONLINE.value,
        help="How files are matched: online (default) or offline",
    )
    parser.add_argument(
        "-rmc",
        "--recalc-missing-crc32",
        required=False,
        action="store_true",
        help="Recalculate file info for archives with missing CRC32",
    )
    parser.add_argument(
        "-rbm",
        "--rematch-by-match-type",
        required=False,
        action="store",
        metavar="match_type",
        help="Rematch archives that have a certain match_type",
    )
    parser.add_argument(
        "-rwf",
        "--rematch-wrong-filesize",
        required=False,
        action="store_true",
        help="Rematch archives whose filesize differs from their gallery filesize (unpacked)",
    )


@dataclass
class FolderCrawlRequest:
    """Typed request for ``FolderCrawler.crawl()`` and ``TaskQueue`` folder_crawler jobs."""

    folders: list[str] = field(default_factory=list)
    reason: str | None = None
    source: str | None = None
    display_missing_files: bool = False
    remove_missing_files: bool = False
    force_rematch: bool = False
    rematch_non_matches: bool = False
    rename_to_title: bool = False
    rename_to_title_apply: bool = False
    all_filenames_to_title: bool = False
    all_filenames_to_title_apply: bool = False
    display_match_from_internal_gallery_titles: float | None = None
    rematch_from_internal_gallery_titles: float | None = None
    match_mode: str = MatchingMode.ONLINE.value
    recalc_missing_crc32: bool = False
    rematch_by_match_type: str | None = None
    rematch_wrong_filesize: bool = False

    def to_payload(self) -> dict[str, Any]:
        """Serialize non-default fields (excluding ``folders``, stored in ``TaskQueue.args``) for JSON storage."""
        payload: dict[str, Any] = {}
        if self.reason:
            payload["reason"] = self.reason
        if self.source:
            payload["source"] = self.source
        if self.display_missing_files:
            payload["display_missing_files"] = True
        if self.remove_missing_files:
            payload["remove_missing_files"] = True
        if self.force_rematch:
            payload["force_rematch"] = True
        if self.rematch_non_matches:
            payload["rematch_non_matches"] = True
        if self.rename_to_title:
            payload["rename_to_title"] = True
        if self.rename_to_title_apply:
            payload["rename_to_title_apply"] = True
        if self.all_filenames_to_title:
            payload["all_filenames_to_title"] = True
        if self.all_filenames_to_title_apply:
            payload["all_filenames_to_title_apply"] = True
        if self.display_match_from_internal_gallery_titles is not None:
            payload["display_match_from_internal_gallery_titles"] = float(
                self.display_match_from_internal_gallery_titles
            )
        if self.rematch_from_internal_gallery_titles is not None:
            payload["rematch_from_internal_gallery_titles"] = float(self.rematch_from_internal_gallery_titles)
        if self.match_mode != MatchingMode.ONLINE.value:
            payload["match_mode"] = self.match_mode
        if self.recalc_missing_crc32:
            payload["recalc_missing_crc32"] = True
        if self.rematch_by_match_type:
            payload["rematch_by_match_type"] = self.rematch_by_match_type
        if self.rematch_wrong_filesize:
            payload["rematch_wrong_filesize"] = True
        return payload

    @classmethod
    def from_payload(cls, data: Mapping[str, Any], folders: Sequence[str] | None = None) -> FolderCrawlRequest:
        """Reconstruct a ``FolderCrawlRequest`` from ``TaskQueue.options['crawl_request']`` + ``TaskQueue.args``."""
        raw_folders = list(folders) if folders is not None else [str(f) for f in data.get("folders", [])]
        raw_dmfigt = data.get("display_match_from_internal_gallery_titles")
        raw_rfigt = data.get("rematch_from_internal_gallery_titles")
        return cls(
            folders=[str(f) for f in raw_folders],
            reason=data.get("reason") or None,
            source=data.get("source") or None,
            display_missing_files=bool(data.get("display_missing_files", False)),
            remove_missing_files=bool(data.get("remove_missing_files", False)),
            force_rematch=bool(data.get("force_rematch", False)),
            rematch_non_matches=bool(data.get("rematch_non_matches", False)),
            rename_to_title=bool(data.get("rename_to_title", False)) or bool(data.get("rename_to_title_apply", False)),
            rename_to_title_apply=bool(data.get("rename_to_title_apply", False)),
            all_filenames_to_title=bool(data.get("all_filenames_to_title", False))
            or bool(data.get("all_filenames_to_title_apply", False)),
            all_filenames_to_title_apply=bool(data.get("all_filenames_to_title_apply", False)),
            display_match_from_internal_gallery_titles=float(raw_dmfigt) if raw_dmfigt is not None else None,
            rematch_from_internal_gallery_titles=float(raw_rfigt) if raw_rfigt is not None else None,
            match_mode=str(data.get("match_mode") or MatchingMode.ONLINE.value),
            recalc_missing_crc32=bool(data.get("recalc_missing_crc32", False)),
            rematch_by_match_type=data.get("rematch_by_match_type") or None,
            rematch_wrong_filesize=bool(data.get("rematch_wrong_filesize", False)),
        )

    @classmethod
    def from_namespace(cls, ns: argparse.Namespace) -> FolderCrawlRequest:
        """Convert an ``argparse.Namespace`` to ``FolderCrawlRequest``."""
        folders = [str(f) for f in (getattr(ns, "folder", None) or [])]
        rename_to_title = False
        rename_to_title_apply = False
        raw_rtt = getattr(ns, "rename_to_title", None)
        if raw_rtt:
            rename_to_title = True
            if raw_rtt[0] == "rename":
                rename_to_title_apply = True
                folders = [str(f) for f in raw_rtt[1:]]
            else:
                folders = [str(f) for f in raw_rtt]

        raw_aftt = getattr(ns, "all_filenames_to_title", None)
        all_filenames_to_title = bool(raw_aftt)
        all_filenames_to_title_apply = raw_aftt == "rename"

        return cls(
            folders=folders,
            reason=getattr(ns, "set_reason", None) or None,
            source=getattr(ns, "set_source", None) or None,
            display_missing_files=bool(getattr(ns, "display_missing_files", False)),
            remove_missing_files=bool(getattr(ns, "remove_missing_files", False)),
            force_rematch=bool(getattr(ns, "force_rematch", False)),
            rematch_non_matches=bool(getattr(ns, "rematch_non_matches", False)),
            rename_to_title=rename_to_title,
            rename_to_title_apply=rename_to_title_apply,
            all_filenames_to_title=all_filenames_to_title,
            all_filenames_to_title_apply=all_filenames_to_title_apply,
            display_match_from_internal_gallery_titles=getattr(ns, "display_match_from_internal_gallery_titles", None),
            rematch_from_internal_gallery_titles=getattr(ns, "rematch_from_internal_gallery_titles", None),
            match_mode=str(getattr(ns, "match_mode", None) or MatchingMode.ONLINE.value),
            recalc_missing_crc32=bool(getattr(ns, "recalc_missing_crc32", False)),
            rematch_by_match_type=getattr(ns, "rematch_by_match_type", None) or None,
            rematch_wrong_filesize=bool(getattr(ns, "rematch_wrong_filesize", False)),
        )

    @classmethod
    def from_argv(cls, argv: Sequence[str]) -> FolderCrawlRequest:
        """Thin CLI adapter: parse argv tokens into a typed ``FolderCrawlRequest``."""
        parser = YieldingArgumentParser(prog="PandaBackupFolder")
        add_folder_crawler_arguments(parser)
        ns = parser.parse_args(list(argv))
        return cls.from_namespace(ns)

    def summary_flags(self) -> list[str]:
        """Return compact human-readable flag chips representing active request modes (for UI/logs)."""
        flags: list[str] = []
        if self.force_rematch:
            flags.append("--force-rematch")
        if self.rematch_non_matches:
            flags.append("--rematch-non-matches")
        if self.rematch_by_match_type:
            flags.append(f"--rematch-by-match-type={self.rematch_by_match_type}")
        if self.rematch_wrong_filesize:
            flags.append("--rematch-wrong-filesize")
        if self.display_missing_files:
            flags.append("--display-missing-files")
        if self.remove_missing_files:
            flags.append("--remove-missing-files")
        if self.recalc_missing_crc32:
            flags.append("--recalc-missing-crc32")
        if self.rename_to_title:
            flags.append("--rename-to-title=rename" if self.rename_to_title_apply else "--rename-to-title")
        if self.all_filenames_to_title:
            flags.append(
                "--all-filenames-to-title=rename" if self.all_filenames_to_title_apply else "--all-filenames-to-title"
            )
        if self.display_match_from_internal_gallery_titles is not None:
            flags.append(
                f"--display-match-from-internal-gallery-titles={self.display_match_from_internal_gallery_titles}"
            )
        if self.rematch_from_internal_gallery_titles is not None:
            flags.append(f"--rematch-from-internal-gallery-titles={self.rematch_from_internal_gallery_titles}")
        if self.match_mode != MatchingMode.ONLINE.value:
            flags.append(f"--match-mode={self.match_mode}")
        return flags
